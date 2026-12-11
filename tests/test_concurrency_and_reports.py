"""
Tests that one slow request doesn't hold up the others, that simultaneous
sales can't lose or oversell stock, and that the sales report is right about
timezones and about sales with no price.

Throwaway databases only (see _isolation.py).
"""

import http.client
import json
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

from _isolation import data_patches, use_business
from agent import config, inventory_db, sessions

TOKEN = "concurrency-test-token"


class IsolatedCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="shop-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

        for patch in data_patches(self.tmp):
            patch.start()
            self.addCleanup(patch.stop)

    def run_together(self, count, work):
        """Runs work(i) in `count` threads released at the same instant."""
        barrier = threading.Barrier(count)
        results = [None] * count

        def runner(i):
            barrier.wait()
            try:
                results[i] = ("ok", work(i))
            except Exception as exc:
                results[i] = ("error", str(exc))

        threads = [threading.Thread(target=runner, args=(i,)) for i in range(count)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)

        return results


class SlowRequestTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        import agent_server

        self.agent_server = agent_server
        patch = mock.patch.object(agent_server, "AGENT_API_TOKEN", TOKEN)
        patch.start()
        self.addCleanup(patch.stop)
        agent_server.histories.clear()

        self.server = agent_server.create_server("127.0.0.1", 0)
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def request(self, method, path, body=None, timeout=10):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=timeout)
        try:
            conn.request(method, path, json.dumps(body) if body else None,
                         {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def reply(self, text):
        return {"reply": text, "image_path": None, "items": None, "pending_new_item": None}

    def test_the_health_check_answers_while_a_chat_is_still_thinking(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def slow(responder, user_input, history=None, **_):
            started.set()
            release.wait(30)
            return self.reply("done")

        with mock.patch.object(self.agent_server.Responder, "respond", new=slow):
            chat = threading.Thread(target=self.request, args=("POST", "/chat", {"message": "hi"}, 40))
            chat.start()
            self.assertTrue(started.wait(10))

            status, body = self.request("GET", "/health", timeout=3)
            self.assertEqual((status, body["status"]), (200, "ok"))

            release.set()
            chat.join(30)

    def test_one_persons_messages_are_answered_in_order(self):
        active, most, seen = [], [], []

        def respond(responder, user_input, history=None, **_):
            active.append(1)
            most.append(len(active))
            seen.append(len(history))
            time.sleep(0.1)
            active.pop()
            return self.reply("ok")

        with mock.patch.object(self.agent_server.Responder, "respond", new=respond):
            self.run_together(4, lambda i: self.request("POST", "/chat", {"message": f"m{i}"}, 30))

        self.assertEqual(max(most), 1)
        self.assertEqual(seen, [0, 1, 2, 3])

    def test_a_failed_summary_does_not_lose_the_reply(self):
        with mock.patch.object(self.agent_server.Responder, "respond",
                               new=lambda *a, **k: self.reply("sale recorded")), \
                mock.patch.object(self.agent_server, "compact_history", side_effect=RuntimeError("LLM down")):
            status, body = self.request("POST", "/chat", {"message": "sold 1"})

        self.assertEqual((status, body["reply"]), (200, "sale recorded"))


class SimultaneousWriteTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        # Widen the gap between reading the stock and changing it, so a
        # missing lock fails every time rather than once in a while.
        read_item, new_token = inventory_db._get_item_row, sessions.secrets.token_hex

        def slow_read(*args):
            row = read_item(*args)
            time.sleep(0.05)
            return row

        def slow_token(*args):
            time.sleep(0.05)
            return new_token(*args)

        for patch in (mock.patch.object(inventory_db, "_get_item_row", slow_read),
                      mock.patch.object(sessions.secrets, "token_hex", slow_token)):
            patch.start()
            self.addCleanup(patch.stop)

    def in_shop(self, work):
        def inner(i):
            with inventory_db.business_scope(1):
                return work(i)
        return inner

    def test_the_last_pieces_are_not_sold_twice(self):
        with inventory_db.business_scope(1):
            inventory_db.add_item("Oil Filter", initial_quantity=5)

        results = self.run_together(12, self.in_shop(lambda i: inventory_db.record_sale("Oil Filter", 1)))

        self.assertEqual(sum(r[0] == "ok" for r in results), 5, results)
        self.assertTrue(all("in stock" in r[1] for r in results if r[0] == "error"), results)
        with inventory_db.business_scope(1):
            self.assertEqual(inventory_db.check_stock("Oil Filter")["current_quantity"], 0)

    def test_no_restock_is_lost(self):
        with inventory_db.business_scope(1):
            inventory_db.add_item("Oil Filter")

        results = self.run_together(12, self.in_shop(lambda i: inventory_db.record_restock("Oil Filter", 1)))

        self.assertEqual([r[0] for r in results], ["ok"] * 12, results)
        with inventory_db.business_scope(1):
            self.assertEqual(inventory_db.check_stock("Oil Filter")["current_quantity"], 12)

    def test_simultaneous_first_requests_share_one_session(self):
        results = self.run_together(8, lambda i: sessions.touch("a@example.com"))
        self.assertEqual(len({r for r in results}), 1, results)

    def test_connections_close_when_their_block_ends(self):
        with inventory_db._connect() as conn:
            pass
        with self.assertRaises(Exception):
            conn.execute("SELECT 1")


class SalesReportTests(IsolatedCase):
    def setUp(self):
        super().setUp()
        use_business(self)
        inventory_db.add_item("Oil Filter", initial_quantity=50, sale_price=150)

        for now, quantity in (("2026-12-10T18:00:00+00:00", 1),    # 10 Dec, 23:30 in India
                              ("2026-12-10T19:00:00+00:00", 2)):   # 11 Dec, 00:30 in India
            with mock.patch.object(inventory_db, "_now", return_value=now):
                inventory_db.record_sale("Oil Filter", quantity, unit_price=150)

    def sold_since(self, since):
        return inventory_db.sales_report(since)["total_quantity_sold"]

    def test_the_day_starts_at_the_shops_midnight(self):
        self.assertEqual(config.ADMIN_TIMEZONE, "Asia/Kolkata")

        for since in ("2026-12-11T00:00:00+05:30", "2026-12-11T00:00:00", "2026-12-11",
                      "2026-12-10T18:30:00Z", "2026-12-10T18:30:00+00:00"):
            with self.subTest(since):
                self.assertEqual(self.sold_since(since), 2)

        self.assertEqual(self.sold_since("2026-12-10T00:00:00+05:30"), 3)

    def test_a_date_that_is_not_a_date_is_refused(self):
        with self.assertRaises(ValueError):
            inventory_db.sales_report("this week")

    def test_sales_without_a_price_are_called_out(self):
        self.assertEqual(inventory_db.sales_report("2026-01-01")["quantity_without_price"], 0)

        inventory_db.record_sale("Oil Filter", 4)
        report = inventory_db.sales_report("2026-01-01")

        self.assertEqual(report["total_revenue"], 450)
        self.assertEqual(report["quantity_without_price"], 4)
        self.assertEqual(report["by_item"]["Oil Filter"]["quantity_without_price"], 4)


if __name__ == "__main__":
    unittest.main()
