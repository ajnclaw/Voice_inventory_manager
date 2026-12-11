"""
Nothing the chat does changes the inventory until the person confirms it, and
confirming runs exactly what was shown, once, for the person it was shown to.

The LLM is scripted; everything else is the real server on throwaway
databases (see _isolation.py).
"""

import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import test_sale_flow_http as flow
from agent import inventory_db, pending_actions
from agent import responder as responder_module
from test_sale_flow_http import LEGACY_OP, OWNER, llm_turn, tool_call


class ConfirmTests(flow.HttpCase):
    def setUp(self):
        super().setUp()
        pending_actions._entries.clear()

    def chat(self, *calls, email=OWNER, said="done"):
        turns = [llm_turn(*calls), llm_turn(content=said)]
        with mock.patch.object(responder_module, "chat", side_effect=turns):
            return self.post("/chat", email, {"message": "..."})[1]

    def confirm(self, body, email=OWNER, **extra):
        return self.post("/actions/confirm", email, {"id": body["pending_actions"]["id"], **extra})

    def item(self, name="Oil Filter"):
        with inventory_db.business_scope(1):
            return inventory_db.check_stock(name)

    def stock(self, name="Oil Filter"):
        return self.item(name)["current_quantity"]

    def test_no_kind_of_change_happens_before_confirming(self):
        before = self.item()
        for call in (
            tool_call("record_sale", item="Oil Filter", quantity=2),
            tool_call("record_restock", item="Oil Filter", quantity=2),
            tool_call("adjust_stock", item="Oil Filter", new_quantity=1, reason="miscount"),
            tool_call("set_price", item="Oil Filter", sale_price=175),
            tool_call("set_category", item="Oil Filter", category="Other"),
            tool_call("rename_item", item="Oil Filter", new_name="Filter"),
        ):
            body = self.chat(call, said="Sale record kar di!")
            self.assertEqual(len(body["pending_actions"]["actions"]), 1, call)
            self.assertIn("Confirm", body["reply"])
            self.assertNotIn("record kar di", body["reply"])  # never the model's own claim
            self.assertEqual(self.item(), before)

    def test_every_tool_the_model_has_is_either_read_only_or_confirmed(self):
        handled = set(pending_actions.LABELS) | {"add_item", "start_sale"}
        for name in responder_module.MODEL_TOOL_NAMES:
            if pending_actions.needs_confirmation(name):
                self.assertIn(name, handled)

    def test_a_sale_with_no_price_uses_the_saved_sale_price(self):
        body = self.chat(tool_call("record_sale", item="Oil Filter", quantity=3))
        action = body["pending_actions"]["actions"][0]
        self.assertEqual((action["unit_price"], action["price_source"]), (150, "saved"))
        self.assertEqual((action["stock_before"], action["stock_after"]), (10, 7))
        self.assertIn("saved sale price Rs 150", body["reply"])

        response, data = self.confirm(body)
        self.assertEqual(response.status, 200)
        self.assertEqual(data["items"][0]["current_quantity"], 7)
        with inventory_db.business_scope(1):
            report = inventory_db.sales_report("2020-01-01")
        self.assertEqual((report["total_revenue"], report["quantity_without_price"]), (450, 0))

    def test_a_price_that_was_said_or_typed_on_the_card_wins(self):
        body = self.chat(tool_call("record_sale", item="Oil Filter", quantity=1, unit_price=140))
        self.assertEqual(body["pending_actions"]["actions"][0]["price_source"], "given")
        self.confirm(body)
        self.assertEqual(self.item()["recent_transactions"][0]["unit_price"], 140)

        body = self.chat(tool_call("record_sale", item="Oil Filter", quantity=1))
        self.confirm(body, prices={"0": "125.50"})
        self.assertEqual(self.item()["recent_transactions"][0]["unit_price"], 125.5)

    def test_a_bad_typed_price_changes_nothing(self):
        body = self.chat(tool_call("record_sale", item="Oil Filter", quantity=1))
        for prices in ({"0": "-5"}, {"0": "abc"}, {"0": "nan"}, [1]):
            self.assertEqual(self.confirm(body, prices=prices)[0].status, 409)
        self.assertEqual(self.stock(), 10)

    def test_confirming_twice_sells_once(self):
        body = self.chat(tool_call("record_sale", item="Oil Filter", quantity=2))
        first, second = self.confirm(body), self.confirm(body)
        self.assertEqual((first[0].status, second[0].status), (200, 200))
        self.assertEqual(first[1]["results"], second[1]["results"])
        self.assertEqual(self.stock(), 8)

    def test_two_confirms_at_the_same_instant_sell_once(self):
        body = self.chat(tool_call("record_sale", item="Oil Filter", quantity=2))
        threads = [threading.Thread(target=self.confirm, args=(body,)) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(30)
        self.assertEqual(self.stock(), 8)

    def test_cancelled_expired_or_someone_elses_can_not_be_confirmed(self):
        body = self.chat(tool_call("record_sale", item="Oil Filter", quantity=2))
        self.assertEqual(self.confirm(body, email=LEGACY_OP)[0].status, 409)

        with mock.patch.object(pending_actions.time, "time", return_value=time.time() + 3600):
            self.assertEqual(self.confirm(body)[0].status, 409)

        self.assertEqual(self.post("/actions/cancel", OWNER, {"id": body["pending_actions"]["id"]})[0].status, 200)
        self.assertEqual(self.confirm(body)[0].status, 409)

        for bad in (None, "nope", 5, {}):
            self.assertEqual(self.post("/actions/confirm", OWNER, {"id": bad})[0].status, 409)
        self.assertEqual(self.stock(), 10)

    def test_several_changes_in_one_message_are_confirmed_together(self):
        sell = tool_call("record_sale", item="Oil Filter", quantity=2)
        body = self.chat(sell, tool_call("record_sale", item="Clutch Wire", quantity=1), sell)
        self.assertEqual(len(body["pending_actions"]["actions"]), 2)  # the repeated call isn't added twice
        self.confirm(body)
        self.assertEqual((self.stock(), self.stock("Clutch Wire")), (8, 2))

    def test_two_sales_of_one_item_are_checked_against_its_stock_together(self):
        body = self.chat(tool_call("record_sale", item="Oil Filter", quantity=6),
                         tool_call("record_sale", item="Oil Filter", quantity=5))
        self.assertEqual([a["stock_after"] for a in body["pending_actions"]["actions"]], [4])

    def test_impossible_requests_are_never_offered(self):
        for call in (tool_call("record_sale", item="Oil Filter", quantity=99),
                     tool_call("record_sale", item="Oil Filter", quantity=0),
                     tool_call("record_sale", item="No Such Thing", quantity=1),
                     tool_call("record_sale", item="Oil Filter", quantity=1, surprise=1),
                     tool_call("adjust_stock", item="Oil Filter", new_quantity=-1, reason="x")):
            self.assertIsNone(self.chat(call)["pending_actions"])

    def test_stock_that_ran_out_meanwhile_is_reported_not_oversold(self):
        body = self.chat(tool_call("record_sale", item="Oil Filter", quantity=8))
        with inventory_db.business_scope(1):
            inventory_db.record_sale("Oil Filter", 5)
        result = self.confirm(body)[1]["results"][0]
        self.assertFalse(result["ok"])
        self.assertIn("in stock", result["error"])
        self.assertEqual(self.stock(), 5)

    def test_a_correction_does_not_wipe_out_a_sale_made_meanwhile(self):
        body = self.chat(tool_call("adjust_stock", item="Oil Filter", new_quantity=20, reason="found more"))
        with inventory_db.business_scope(1):
            inventory_db.record_sale("Oil Filter", 1)
        self.assertFalse(self.confirm(body)[1]["results"][0]["ok"])
        self.assertEqual(self.stock(), 9)

    def test_the_assistant_remembers_the_answer(self):
        self.confirm(self.chat(tool_call("record_sale", item="Oil Filter", quantity=2)))
        for _ in range(50):
            if len(self.agent_server.histories[OWNER]) == 2:
                break
            time.sleep(0.05)
        self.assertIn("saved", self.agent_server.histories[OWNER][-1]["reply"])


if __name__ == "__main__":
    unittest.main()
