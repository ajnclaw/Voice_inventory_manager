"""
The item table under a chat reply must show the stock AFTER a change made in
the same turn. The assistant looks the item up first (search_items) and then
records the sale; the table used to keep the lookup's pre-sale snapshot, so
the owner saw the old stock until their next lookup.

The LLM is scripted; the inventory tools run for real against a throwaway
database (see _isolation.py), never the shop's inventory.db.

Run from the project root:
    .venv/bin/python3 -m unittest discover -s tests -v
"""

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from _isolation import data_patches, use_business
from agent import inventory_db
from agent import responder as responder_module


def tool_call(name, **arguments):
    return SimpleNamespace(function=SimpleNamespace(name=name, arguments=arguments))


def llm_turn(*calls, content=None):
    return SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=list(calls) or None))


class ChatTableRefreshTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="shop-test-"))
        self.patches = data_patches(self.tmp) + [
            mock.patch.dict(os.environ, {"AGENT_AUTO_APPROVE": "1"}),
        ]
        for patch in self.patches:
            patch.start()

        use_business(self)
        inventory_db.add_item("Oil Filter", category="Filters", initial_quantity=5, sale_price=150)
        inventory_db.add_item("Air Cleaner", category="Filters", initial_quantity=9)

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def respond(self, *turns):
        responder = responder_module.Responder()

        with mock.patch.object(responder_module, "chat", side_effect=list(turns) + [llm_turn(content="done")]):
            return responder.respond("sold 2 oil filters")

    def quantities(self, result):
        return {i["name"]: i["current_quantity"] for i in result["items"]}

    def test_table_shows_stock_after_a_sale_in_the_same_turn(self):
        result = self.respond(
            llm_turn(tool_call("search_items", query="oil filter")),
            llm_turn(tool_call("record_sale", item="Oil Filter", quantity=2)),
        )

        self.assertEqual(self.quantities(result), {"Oil Filter": 3})

    def test_restock_and_stock_correction_refresh_too(self):
        restocked = self.respond(
            llm_turn(tool_call("search_items", query="oil filter")),
            llm_turn(tool_call("record_restock", item="Oil Filter", quantity=10)),
        )
        self.assertEqual(self.quantities(restocked), {"Oil Filter": 15})

        corrected = self.respond(
            llm_turn(tool_call("check_stock", item="Oil Filter")),
            llm_turn(tool_call("adjust_stock", item="Oil Filter", new_quantity=4, reason="miscount")),
        )
        self.assertEqual(self.quantities(corrected), {"Oil Filter": 4})

    def test_price_and_name_changes_refresh_too(self):
        result = self.respond(
            llm_turn(tool_call("search_items", query="oil filter")),
            llm_turn(tool_call("set_price", item="Oil Filter", sale_price=175)),
            llm_turn(tool_call("rename_item", item="Oil Filter", new_name="Oil Filter 12mm")),
        )

        self.assertEqual([(i["name"], i["sale_price"]) for i in result["items"]], [("Oil Filter 12mm", 175)])

    def test_only_the_shown_items_are_refreshed_and_order_is_kept(self):
        result = self.respond(
            llm_turn(tool_call("search_items", query="filter")),  # matches both, by name and category
            llm_turn(tool_call("record_sale", item="Air Cleaner", quantity=1)),
        )

        self.assertEqual(len(result["items"]), 2)
        self.assertEqual(self.quantities(result), {"Oil Filter": 5, "Air Cleaner": 8})

    def test_a_failed_sale_leaves_the_table_as_looked_up(self):
        result = self.respond(
            llm_turn(tool_call("search_items", query="oil filter")),
            llm_turn(tool_call("record_sale", item="Oil Filter", quantity=0)),  # rejected: must be positive
        )

        self.assertEqual(self.quantities(result), {"Oil Filter": 5})

    def test_refresh_items_tolerates_missing_ids_and_deleted_rows(self):
        no_id = [{"name": "x", "current_quantity": 1}]
        self.assertEqual(inventory_db.refresh_items(no_id), no_id)
        self.assertEqual(inventory_db.refresh_items([]), [])

        gone = [{"id": 999, "name": "ghost", "current_quantity": 7}]
        self.assertEqual(inventory_db.refresh_items(gone), gone)


if __name__ == "__main__":
    unittest.main()
