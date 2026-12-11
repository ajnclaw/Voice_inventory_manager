"""
End-to-end tests over HTTP for the business features: who may sign in and what
they can reach, registration and approval, managing operators, the guided sale
and its bill, tenant isolation, and keeping buyer details out of every log.

The server runs for real on a local port against throwaway databases (see
_isolation.py); the LLM is replaced where a chat turn is needed.

Run from a scratch directory with the project on PYTHONPATH:
    PYTHONPATH=/path/to/project python3 -m unittest discover -s tests -v
"""

import contextlib
import http.client
import io
import json
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

from _isolation import data_patches
from agent import billing, business, google_auth, inventory_db
from agent import responder as responder_module
from agent import tools

OWNER = "owner@example.com"          # on the server's allowlist and admin list (the original shop)
LEGACY_OP = "helper@example.com"     # on the server's allowlist only
NEWBIZ = "newbiz@example.com"
OPERATOR = "operator@example.com"
OTHER = "other@example.com"
STRANGER = "stranger@example.com"
SECRET = "test-secret-not-used-anywhere-real"
TOKEN = "test-bearer-token"

SELLER = {
    "name": "Nikki Hansi Spares", "street": "12 Market Road", "city": "Pune",
    "state": "Maharashtra", "postal_code": "411001", "phone": "+91 98765 43210",
    "email": "shop@example.com",
}
FORM = {
    "name": "Green Valley Tractors", "street": "Plot 5, MIDC Road", "city": "Nashik",
    "state": "Maharashtra", "postal_code": "422010", "phone": "+91 99000 11122",
    "email": "shop@greenvalley.example",
}

BUYER = {"name": "Zzyzx Qwertyuiop", "phone": "9001122334", "address": "Plot Xylophone-77, Quuxville"}


class HttpCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import agent_server

        cls.agent_server = agent_server
        cls.tmp = Path(tempfile.mkdtemp(prefix="shop-test-"))
        cls.patches = data_patches(cls.tmp) + [
            mock.patch.object(agent_server, "AGENT_API_TOKEN", TOKEN),
            mock.patch.object(agent_server, "GOOGLE_AUTH_ENABLED", True),
            mock.patch.object(agent_server, "GOOGLE_CLIENT_ID", "client-id.apps.googleusercontent.com"),
            mock.patch.object(agent_server, "ALLOWED_GOOGLE_EMAILS", {OWNER, LEGACY_OP}),
            mock.patch.object(agent_server, "ADMIN_GOOGLE_EMAILS", {OWNER}),
            mock.patch.object(agent_server, "SESSION_SECRET", SECRET),
            mock.patch.object(agent_server, "IMAGE_DIR", cls.tmp / "product_images"),
        ]
        for patch in cls.patches:
            patch.start()

        cls.server = agent_server.create_server("127.0.0.1", 0)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        for patch in reversed(cls.patches):
            patch.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.agent_server.histories.clear()

        for name in ("inventory.db", "monitoring.db", "usage.db", "transcripts.jsonl"):
            (self.tmp / name).unlink(missing_ok=True)

        for trace in (self.tmp / "logs").glob("*.json"):
            trace.unlink()

        shutil.rmtree(self.tmp / "product_images", ignore_errors=True)
        business.update_business(1, {**SELLER, "default_tax_rate": 5}, actor=OWNER)

        with inventory_db.business_scope(1):
            self.oil = inventory_db.add_item("Oil Filter", category="Filters", initial_quantity=10, sale_price=150)
            self.wire = inventory_db.add_item("Clutch Wire", initial_quantity=3, sale_price=140)

    # -- helpers ------------------------------------------------------------

    def open_registration(self):
        patch = mock.patch.object(self.agent_server, "ALLOW_BUSINESS_REGISTRATION", True)
        patch.start()
        self.addCleanup(patch.stop)

    def cookie(self, email):
        return {"Cookie": f"shop_session={google_auth.make_session(email, SECRET, 3600)}"}

    def request(self, method, path, body=None, headers=None, raw=False):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, body=json.dumps(body).encode() if body is not None else None, headers=headers or {})
        response = conn.getresponse()
        data = response.read()
        conn.close()

        if raw:
            return response, data

        try:
            return response, json.loads(data) if data else None
        except ValueError:
            return response, data.decode("utf-8", "replace")

    def get(self, path, email=None, raw=False):
        return self.request("GET", path, headers=self.cookie(email) if email else {"Authorization": f"Bearer {TOKEN}"}, raw=raw)

    def post(self, path, email, body=None, csrf=True):
        headers = {"Content-Type": "application/json", **(self.cookie(email) if email else {"Authorization": f"Bearer {TOKEN}"})}

        if csrf:
            headers["X-Requested-With"] = "shop-ui"

        return self.request("POST", path, body if body is not None else {}, headers)

    def make_business(self, email, name="Green Valley Tractors", approve=True):
        made = business.register_business(email, {**FORM, "name": name, "email": email})

        if approve:
            business.decide_business(made["id"], "approve", actor=OWNER)

        return made["id"]

    def stock_in(self, business_id, name, quantity, price):
        with inventory_db.business_scope(business_id):
            return inventory_db.add_item(name, initial_quantity=quantity, sale_price=price)

    def sale(self, email, item, quantity=1, **extra):
        return self.post("/sale/finalize", email, {"lines": [{"item_id": item["id"], "quantity": quantity}], **extra})


class SignInAndAccessTests(HttpCase):
    def test_with_registration_closed_only_known_accounts_have_a_session(self):
        for path in ("/inventory", "/business/me", "/bills", "/sale/config"):
            response, _ = self.get(path, STRANGER)
            self.assertEqual(response.status, 401, path)

        response, _ = self.post("/business/register", STRANGER, FORM)
        self.assertEqual(response.status, 401)

        self.assertFalse(self.agent_server.Handler._sign_in_allowed(STRANGER))
        self.assertTrue(self.agent_server.Handler._sign_in_allowed(OWNER))

    def test_registration_open_lets_a_stranger_sign_in_but_reach_no_data(self):
        self.open_registration()
        self.assertTrue(self.agent_server.Handler._sign_in_allowed(STRANGER))

        response, me = self.get("/business/me", STRANGER)
        self.assertEqual((response.status, me["business"], me["can_register"]), (200, None, True))

        for path in ("/inventory", "/bills", "/sale/search?q=oil", "/sale/config", "/business/members", "/health", "/bills/1"):
            response, body = self.get(path, STRANGER)
            self.assertEqual((response.status, body["error"]), (403, "no_business"), path)

        for path, body in (("/chat", {"message": "hi"}), ("/sale/finalize", {"lines": []}), ("/inventory/adjust-stock", {"item": "Oil Filter", "new_quantity": 1, "reason": "x"})):
            response, data = self.post(path, STRANGER, body)
            self.assertEqual((response.status, data["error"]), (403, "no_business"), path)

        with inventory_db.business_scope(1):
            self.assertEqual(inventory_db.check_stock("Oil Filter")["current_quantity"], 10)

    def test_legacy_users_and_the_shared_token_are_the_original_shop(self):
        for email in (OWNER, LEGACY_OP):
            response, me = self.get("/business/me", email)
            self.assertEqual((response.status, me["business"]["id"], me["business"]["status"]), (200, 1, "active"))

        _, owner = self.get("/business/me", OWNER)
        _, helper = self.get("/business/me", LEGACY_OP)
        self.assertEqual((owner["business"]["role"], helper["business"]["role"]), ("admin", "operator"))
        self.assertIn("details", owner["business"])
        self.assertNotIn("details", helper["business"])

        response, me = self.get("/business/me")  # bearer token
        self.assertEqual((response.status, me["business"]["id"]), (200, 1))
        response, inventory = self.get("/inventory")
        self.assertEqual(len(inventory["items"]), 2)

    def test_an_unauthenticated_request_is_refused(self):
        for method, path in (("GET", "/inventory"), ("GET", "/bills"), ("POST", "/sale/finalize"), ("GET", "/bills/1/pdf"), ("POST", "/business/register")):
            response, _ = self.request(method, path, {} if method == "POST" else None)
            self.assertEqual(response.status, 401, path)

    def test_every_new_cookie_write_needs_the_csrf_header(self):
        self.open_registration()

        for path, body in (
            ("/sale/finalize", {"lines": [{"item_id": self.oil["id"], "quantity": 1}]}),
            ("/business/register", FORM),
            ("/business/update", {"phone": "+91 11111 22222"}),
            ("/business/members/add", {"email": OPERATOR, "role": "operator"}),
            ("/business/members/remove", {"email": OPERATOR}),
            ("/admin/api/business/decide", {"business_id": 2, "decision": "approve"}),
        ):
            email = STRANGER if path == "/business/register" else OWNER
            response, _ = self.post(path, email, body, csrf=False)
            self.assertEqual(response.status, 401, path)

        with inventory_db.business_scope(1):
            self.assertEqual(inventory_db.check_stock("Oil Filter")["current_quantity"], 10)

        self.assertEqual(len(business.list_businesses()), 1)

    def test_registration_endpoint_is_closed_unless_enabled(self):
        # A session exists (the person is on the server list) but registration is off.
        response, body = self.post("/business/register", LEGACY_OP, FORM)
        self.assertEqual(response.status, 403)

    def test_a_member_cannot_register_another_business(self):
        self.open_registration()
        response, body = self.post("/business/register", LEGACY_OP, FORM)
        self.assertEqual(response.status, 400)
        self.assertIn("already belongs", body["error"])

    def test_the_shared_token_is_not_a_person_and_cannot_register(self):
        self.open_registration()
        response, _ = self.post("/business/register", None, FORM)
        self.assertEqual(response.status, 403)


class RegistrationAndApprovalTests(HttpCase):
    def test_register_wait_for_approval_then_use_the_app(self):
        self.open_registration()

        response, body = self.post("/business/register", NEWBIZ, FORM)
        self.assertEqual((response.status, body["business"]["status"]), (201, "pending"))

        response, me = self.get("/business/me", NEWBIZ)
        self.assertEqual((me["business"]["status"], me["business"]["role"]), ("pending", "admin"))

        response, body = self.get("/inventory", NEWBIZ)
        self.assertEqual((response.status, body), (403, {"error": "business_not_active", "status": "pending"}))

        # A second submission while waiting is refused.
        response, _ = self.post("/business/register", NEWBIZ, FORM)
        self.assertEqual(response.status, 400)

        new_id = me["business"]["id"]
        response, body = self.post("/admin/api/business/decide", OWNER, {"business_id": new_id, "decision": "approve"})
        self.assertEqual((response.status, body["business"]["status"]), (200, "active"))

        response, inventory = self.get("/inventory", NEWBIZ)
        self.assertEqual((response.status, inventory["items"]), (200, []))

    def test_registration_input_is_validated_and_size_limited(self):
        self.open_registration()
        response, body = self.post("/business/register", NEWBIZ, {**FORM, "phone": "call me"})
        self.assertEqual(response.status, 400)
        response, _ = self.post("/business/register", NEWBIZ, {})
        self.assertEqual(response.status, 400)
        response, _ = self.request("POST", "/business/register", b"not json".decode(), {**self.cookie(NEWBIZ), "X-Requested-With": "shop-ui", "Content-Type": "application/json"})
        self.assertEqual(response.status, 400)

        headers = {**self.cookie(NEWBIZ), "X-Requested-With": "shop-ui", "Content-Length": "99999"}
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("POST", "/business/register", body=b"{}", headers=headers)
        # Declares far more than it sends; the server must answer 413 without waiting for it.
        self.assertEqual(conn.getresponse().status, 413)
        conn.close()

    def test_only_a_system_admin_decides_and_a_rejected_business_stays_shut(self):
        self.open_registration()
        _, body = self.post("/business/register", NEWBIZ, FORM)
        new_id = body["business"]["id"]

        for email in (LEGACY_OP, NEWBIZ):  # a member of the shop, and the registrant themself
            response, _ = self.post("/admin/api/business/decide", email, {"business_id": new_id, "decision": "approve"})
            self.assertEqual(response.status, 403)

        response, _ = self.post("/admin/api/business/decide", None, {"business_id": new_id, "decision": "approve"})
        self.assertEqual(response.status, 403)  # the shared token is never an admin

        response, _ = self.get("/admin/api/businesses", LEGACY_OP)
        self.assertEqual(response.status, 403)

        response, body = self.post("/admin/api/business/decide", OWNER, {"business_id": new_id, "decision": "reject"})
        self.assertEqual(body["business"]["status"], "rejected")
        response, body = self.get("/inventory", NEWBIZ)
        self.assertEqual((response.status, body["status"]), (403, "rejected"))

        for bad in ({"business_id": "2", "decision": "approve"}, {"business_id": 999, "decision": "approve"}, {"business_id": 1, "decision": "suspend"}, {"business_id": new_id, "decision": "nonsense"}):
            response, _ = self.post("/admin/api/business/decide", OWNER, bad)
            self.assertEqual(response.status, 400, bad)

    def test_suspending_a_business_cuts_access_at_once(self):
        biz = self.make_business(NEWBIZ)
        self.assertEqual(self.get("/inventory", NEWBIZ)[0].status, 200)

        self.post("/admin/api/business/decide", OWNER, {"business_id": biz, "decision": "suspend"})
        response, body = self.get("/inventory", NEWBIZ)
        self.assertEqual((response.status, body["status"]), (403, "suspended"))

        self.post("/admin/api/business/decide", OWNER, {"business_id": biz, "decision": "reactivate"})
        self.assertEqual(self.get("/inventory", NEWBIZ)[0].status, 200)

    def test_the_admin_list_shows_pending_businesses_first_with_counts(self):
        self.make_business(NEWBIZ, approve=False)
        self.make_business(OTHER, name="Other Shop")
        _, body = self.get("/admin/api/businesses", OWNER)

        self.assertEqual([b["status"] for b in body["businesses"]], ["pending", "active", "active"])
        original = next(b for b in body["businesses"] if b["id"] == 1)
        self.assertEqual((original["items"], original["bills"]), (2, 0))
        self.assertIn("registration_open", body)

    def test_the_admin_user_table_names_each_users_business(self):
        self.make_business(NEWBIZ)
        self.get("/inventory", OWNER)
        self.get("/inventory", NEWBIZ)
        _, overview = self.get("/admin/api/overview?days=1", OWNER)
        by_email = {u["email"]: u for u in overview["users"]}

        self.assertEqual(by_email[OWNER]["business"], "Nikki Hansi Spares")
        self.assertEqual(by_email[NEWBIZ]["business"], "Green Valley Tractors")


class OperatorTests(HttpCase):
    def setUp(self):
        super().setUp()
        self.biz = self.make_business(NEWBIZ)

    def test_the_business_admin_adds_an_operator_who_can_sell_but_not_manage(self):
        response, body = self.post("/business/members/add", NEWBIZ, {"email": OPERATOR, "role": "operator"})
        self.assertEqual((response.status, body), (200, {"email": OPERATOR, "role": "operator"}))

        response, me = self.get("/business/me", NEWBIZ)  # unchanged for the admin
        self.assertEqual(me["business"]["role"], "admin")

        # Signing in is closed to strangers, but this person is now on a team, so a session works.
        item = self.stock_in(self.biz, "Bolt", 20, 5)
        response, body = self.sale(OPERATOR, item, 4)
        self.assertEqual(response.status, 201)

        with inventory_db.business_scope(self.biz):
            self.assertEqual(inventory_db.check_stock("Bolt")["current_quantity"], 16)

        for method, path, body in (
            ("GET", "/business/members", None),
            ("POST", "/business/members/add", {"email": "x@example.com", "role": "admin"}),
            ("POST", "/business/members/remove", {"email": NEWBIZ}),
            ("POST", "/business/update", {"name": "Hijacked"}),
        ):
            if method == "GET":
                response, _ = self.get(path, OPERATOR)
            else:
                response, _ = self.post(path, OPERATOR, body)
            self.assertEqual(response.status, 403, path)

        self.assertEqual(business.get_business(self.biz)["name"], "Green Valley Tractors")

    def test_a_removed_operator_loses_access_immediately(self):
        self.post("/business/members/add", NEWBIZ, {"email": OPERATOR, "role": "operator"})
        self.assertEqual(self.get("/inventory", OPERATOR)[0].status, 200)

        response, _ = self.post("/business/members/remove", NEWBIZ, {"email": OPERATOR})
        self.assertEqual(response.status, 200)

        response, _ = self.get("/inventory", OPERATOR)
        self.assertEqual(response.status, 401)          # registration is closed: no session at all
        response, _ = self.sale(OPERATOR, self.oil)
        self.assertEqual(response.status, 401)

    def test_member_management_errors_are_reported_not_hidden(self):
        for body in ({"email": "nope"}, {"email": OPERATOR, "role": "root"}, {"email": LEGACY_OP, "role": "operator"}):
            response, data = self.post("/business/members/add", NEWBIZ, body)
            self.assertEqual(response.status, 400, body)
            self.assertTrue(data["error"])

        response, data = self.post("/business/members/remove", NEWBIZ, {"email": NEWBIZ})
        self.assertEqual((response.status, "last admin" in data["error"]), (400, True))

        response, data = self.get("/business/members", NEWBIZ)
        self.assertEqual([m["email"] for m in data["members"]], [NEWBIZ])

    def test_an_admin_cannot_reach_into_another_business(self):
        other = self.make_business(OTHER, name="Other Shop")
        self.post("/business/members/add", OTHER, {"email": OPERATOR, "role": "operator"})

        # NEWBIZ's admin can't remove OTHER's operator, can't re-add them, and a body
        # that names a business is ignored: the business always comes from who is signed in.
        response, _ = self.post("/business/members/remove", NEWBIZ, {"email": OPERATOR, "business_id": other})
        self.assertEqual(response.status, 400)
        response, _ = self.post("/business/members/add", NEWBIZ, {"email": OPERATOR, "role": "admin", "business_id": other})
        self.assertEqual(response.status, 400)
        response, _ = self.post("/business/update", NEWBIZ, {"name": "Renamed", "business_id": other, "id": other})
        self.assertEqual(response.status, 200)

        self.assertEqual(business.get_business(other)["name"], "Other Shop")
        self.assertEqual(business.get_business(self.biz)["name"], "Renamed")
        self.assertEqual(business.membership_for(OPERATOR)["business_id"], other)

    def test_details_can_be_edited_by_the_admin_and_bills_use_them(self):
        response, data = self.post("/business/update", NEWBIZ, {"phone": "+91 77777 66666", "default_tax_rate": 12, "bill_prefix": "gv", "terms": "Pay in 7 days"})
        self.assertEqual((response.status, data["business"]["bill_prefix"]), (200, "GV"))

        item = self.stock_in(self.biz, "Bolt", 20, 100)
        _, made = self.sale(NEWBIZ, item, 1)
        self.assertEqual((made["bill"]["bill_number"], made["bill"]["tax_rate"], made["bill"]["total"]), ("GV-00001", 12, 112))

        _, page = self.get(made["view_url"], NEWBIZ, raw=True)
        self.assertIn(b"+91 77777 66666", page)
        self.assertIn(b"Pay in 7 days", page)


class SaleFlowTests(HttpCase):
    def test_search_lists_similar_products_with_price_and_stock(self):
        response, body = self.get("/sale/search?q=filter", OWNER)
        self.assertEqual(response.status, 200)
        self.assertEqual([(i["name"], i["current_quantity"], i["sale_price"]) for i in body["items"]], [("Oil Filter", 10, 150)])

        self.assertEqual(self.get("/sale/search?q=", OWNER)[1]["items"], [])
        self.assertEqual(self.get("/sale/search?q=" + "x" * 500, OWNER)[1]["items"], [])
        response, body = self.get("/sale/search?q=oil%20wire", OWNER)   # each word on its own
        self.assertEqual({i["name"] for i in body["items"]}, {"Oil Filter", "Clutch Wire"})

    def test_finalizing_makes_a_bill_saves_the_sale_and_reduces_stock(self):
        response, body = self.post("/sale/finalize", OWNER, {
            "request_id": "req-0123456789abcdef",
            "tax_rate": 18,
            "lines": [
                {"item_id": self.oil["id"], "quantity": 2, "unit_price": 150, "discount_type": "percent", "discount_value": 10},
                {"item_id": self.wire["id"], "quantity": 1, "discount_type": "amount", "discount_value": 15},
            ],
            "buyer": BUYER,
        })

        self.assertEqual(response.status, 201)
        bill = body["bill"]
        # 300 - 30 (10%) + 140 - 15 = 395; 18% tax = 71.10
        self.assertEqual((bill["bill_number"], bill["total"], bill["line_count"]), ("INV-00001", 466.1, 2))
        self.assertEqual((body["view_url"], body["pdf_url"]), ("/bills/1/view", "/bills/1/pdf"))
        self.assertNotIn(BUYER["name"], json.dumps(body))

        with inventory_db.business_scope(1):
            self.assertEqual((inventory_db.check_stock("Oil Filter")["current_quantity"], inventory_db.check_stock("Clutch Wire")["current_quantity"]), (8, 2))

        response, listing = self.get("/bills", OWNER)
        self.assertEqual([(b["bill_number"], b["total"], b["created_by"]) for b in listing["bills"]], [("INV-00001", 466.1, OWNER)])

        response, detail = self.get("/bills/1", OWNER)
        self.assertEqual((detail["buyer"]["name"], len(detail["lines"]), detail["tax_paise"]), (BUYER["name"], 2, 7110))

        response, html = self.get("/bills/1/view", OWNER, raw=True)
        self.assertEqual(response.status, 200)
        self.assertIn("text/html", response.getheader("Content-Type"))
        self.assertIn("default-src 'none'", response.getheader("Content-Security-Policy"))
        for text in (b"INV-00001", b"Nikki Hansi Spares", BUYER["name"].encode(), b"Oil Filter", b"TOTAL"):
            self.assertIn(text, html)

        response, pdf = self.get("/bills/1/pdf", OWNER, raw=True)
        self.assertEqual((response.status, response.getheader("Content-Type")), (200, "application/pdf"))
        self.assertTrue(pdf.startswith(b"%PDF"))
        self.assertIn("INV-00001.pdf", response.getheader("Content-Disposition"))

    def test_a_refused_sale_says_why_and_changes_nothing(self):
        for lines, expected in (
            ([{"item_id": self.wire["id"], "quantity": 4}], "Only 3"),
            ([{"item_id": 99999, "quantity": 1}], "isn't in your inventory"),
            ([], "at least one product"),
            ([{"item_id": self.oil["id"], "quantity": 0}], "quantity"),
        ):
            response, body = self.post("/sale/finalize", OWNER, {"lines": lines})
            self.assertEqual(response.status, 400, lines)
            self.assertIn(expected, body["error"])

        self.assertEqual(self.get("/bills", OWNER)[1]["bills"], [])
        with inventory_db.business_scope(1):
            self.assertEqual(inventory_db.check_stock("Clutch Wire")["current_quantity"], 3)

    def test_repeating_the_same_request_does_not_make_a_second_bill(self):
        body = {"request_id": "req-repeat-0123456", "lines": [{"item_id": self.oil["id"], "quantity": 2}]}
        first = self.post("/sale/finalize", OWNER, body)
        again = self.post("/sale/finalize", OWNER, body)

        self.assertEqual((first[0].status, again[0].status), (201, 200))
        self.assertEqual(first[1]["bill"]["bill_id"], again[1]["bill"]["bill_id"])
        self.assertEqual(len(self.get("/bills", OWNER)[1]["bills"]), 1)
        with inventory_db.business_scope(1):
            self.assertEqual(inventory_db.check_stock("Oil Filter")["current_quantity"], 8)

    def test_the_shared_token_sells_for_the_original_shop(self):
        response, body = self.post("/sale/finalize", None, {"lines": [{"item_id": self.oil["id"], "quantity": 1}]})
        self.assertEqual((response.status, body["bill"]["bill_number"]), (201, "INV-00001"))

    def test_the_sale_is_attributed_to_the_person_and_their_business(self):
        import sqlite3
        from contextlib import closing

        self.sale(LEGACY_OP, self.oil, 1)

        with closing(sqlite3.connect(self.tmp / "inventory.db")) as conn:
            self.assertEqual(conn.execute("SELECT created_by, business_id FROM bills").fetchone(), (LEGACY_OP, 1))
            self.assertEqual(conn.execute("SELECT user_email, business_id, bill_id FROM transactions WHERE bill_id IS NOT NULL").fetchone(), (LEGACY_OP, 1, 1))

        with closing(sqlite3.connect(self.tmp / "monitoring.db")) as conn:
            self.assertEqual(conn.execute("SELECT business_id FROM sessions WHERE user_email = ?", (LEGACY_OP,)).fetchone(), (1,))
            self.assertEqual(conn.execute("SELECT user_email, business_id, endpoint, success FROM tool_calls WHERE tool_name = 'finalize_sale'").fetchone(), (LEGACY_OP, 1, "sale_finalize", 1))
            self.assertEqual(conn.execute("SELECT business_id, status FROM request_outcomes WHERE endpoint = 'sale_finalize'").fetchone(), (1, "completed"))


class TenantIsolationOverHttpTests(HttpCase):
    def setUp(self):
        super().setUp()
        self.biz = self.make_business(NEWBIZ)
        self.bolt = self.stock_in(self.biz, "Bolt", 50, 5)
        self.shop_sale = self.sale(OWNER, self.oil, 2)[1]
        self.biz_sale = self.sale(NEWBIZ, self.bolt, 3)[1]

    def test_each_business_has_its_own_numbers_lists_and_inventory(self):
        self.assertEqual(self.shop_sale["bill"]["bill_number"], "INV-00001")
        self.assertEqual(self.biz_sale["bill"]["bill_number"], "INV-00001")

        self.assertEqual({i["name"] for i in self.get("/inventory", OWNER)[1]["items"]}, {"Oil Filter", "Clutch Wire"})
        self.assertEqual([i["name"] for i in self.get("/inventory", NEWBIZ)[1]["items"]], ["Bolt"])
        self.assertEqual(len(self.get("/bills", OWNER)[1]["bills"]), 1)
        self.assertEqual(len(self.get("/bills", NEWBIZ)[1]["bills"]), 1)
        self.assertEqual(self.get("/sale/search?q=oil", NEWBIZ)[1]["items"], [])
        self.assertEqual(self.get("/sale/search?q=bolt", OWNER)[1]["items"], [])

    def test_a_business_cannot_read_another_businesss_bill_in_any_form(self):
        other_bill = self.biz_sale["bill"]["bill_id"]
        shop_bill = self.shop_sale["bill"]["bill_id"]
        # Ids are per table, so with one bill each both are id 1 and 2; read the other's.
        self.assertNotEqual(other_bill, shop_bill)

        for suffix in ("", "/view", "/pdf"):
            self.assertEqual(self.get(f"/bills/{other_bill}{suffix}", OWNER, raw=True)[0].status, 404, suffix)
            self.assertEqual(self.get(f"/bills/{shop_bill}{suffix}", NEWBIZ, raw=True)[0].status, 404, suffix)
            self.assertEqual(self.get(f"/bills/{shop_bill}{suffix}", OWNER, raw=True)[0].status, 200, suffix)

        # Same answer for a bill that doesn't exist at all: nothing to tell them apart.
        _, missing = self.get("/bills/99999", OWNER)
        _, foreign = self.get(f"/bills/{other_bill}", OWNER)
        self.assertEqual(missing, foreign)

    def test_a_business_cannot_sell_or_change_another_businesss_stock(self):
        response, body = self.sale(NEWBIZ, self.oil, 1)
        self.assertEqual((response.status, "isn't in your inventory" in body["error"]), (400, True))

        response, body = self.post("/inventory/adjust-stock", NEWBIZ, {"item": "Oil Filter", "new_quantity": 0, "reason": "x"})
        self.assertEqual(response.status, 400)
        response, _ = self.post("/inventory/set-price", NEWBIZ, {"item": "Oil Filter", "sale_price": 1})
        self.assertEqual(response.status, 400)

        with inventory_db.business_scope(1):
            item = inventory_db.check_stock("Oil Filter")
            self.assertEqual((item["current_quantity"], item["sale_price"]), (8, 150))

    def test_pictures_are_only_served_to_the_business_that_owns_them(self):
        (self.tmp / "product_images").mkdir(exist_ok=True)
        (self.tmp / "product_images" / "deadbeef.jpg").write_bytes(b"\xff\xd8\xff\xe0 fake")

        with inventory_db.business_scope(1):
            inventory_db.set_image("Oil Filter", "product_images/deadbeef.jpg")

        self.assertEqual(self.get("/product_images/deadbeef.jpg", OWNER, raw=True)[0].status, 200)
        self.assertEqual(self.get("/product_images/deadbeef.jpg", NEWBIZ, raw=True)[0].status, 404)

    def test_chat_history_is_per_person(self):
        histories = self.agent_server.histories
        histories[OWNER] = [{"user_input": "secret shop talk", "reply": "ok"}]
        self.assertNotIn(NEWBIZ, histories)


class TaxNumberHttpTests(HttpCase):
    GSTIN = "27ABCDE1234F1Z5"
    PAN = "ABCDE1234F"

    def test_register_with_tax_numbers_and_a_bad_one_is_refused(self):
        self.open_registration()

        response, body = self.post("/business/register", NEWBIZ, {**FORM, "gstin": "nope"})
        self.assertEqual(response.status, 400)
        self.assertIn("GSTIN", body["error"])
        self.assertEqual(len(business.list_businesses()), 1)

        response, body = self.post("/business/register", NEWBIZ, {**FORM, "gstin": self.GSTIN.lower(), "pan": self.PAN})
        self.assertEqual(response.status, 201)
        stored = business.get_business(body["business"]["id"])
        self.assertEqual((stored["gstin"], stored["pan"]), (self.GSTIN, self.PAN))

    def test_the_numbers_are_edited_in_the_form_and_printed_on_the_next_bill(self):
        response, body = self.post("/business/update", OWNER, {"gstin": self.GSTIN, "pan": self.PAN})
        self.assertEqual(response.status, 200)
        self.assertEqual((body["business"]["gstin"], body["business"]["pan"]), (self.GSTIN, self.PAN))

        response, me = self.get("/business/me", OWNER)
        self.assertEqual(me["business"]["details"]["gstin"], self.GSTIN)

        self.assertEqual(self.sale(OWNER, self.oil)[0].status, 201)
        response, html = self.get("/bills/1/view", OWNER, raw=True)
        self.assertIn(f"GSTIN: {self.GSTIN}".encode(), html)
        self.assertIn(f"PAN: {self.PAN}".encode(), html)

        # Cleared again: the next bill has neither line.
        self.assertEqual(self.post("/business/update", OWNER, {"gstin": "", "pan": ""})[0].status, 200)
        self.assertEqual(self.sale(OWNER, self.oil)[0].status, 201)
        response, html = self.get("/bills/2/view", OWNER, raw=True)
        self.assertNotIn(b"GSTIN", html)
        self.assertNotIn(b"PAN:", html)

        response, html = self.get("/bills/1/view", OWNER, raw=True)    # the first bill is unchanged
        self.assertIn(self.GSTIN.encode(), html)


class RedactionTests(HttpCase):
    def test_buyer_details_reach_the_bill_and_nowhere_else(self):
        out = io.StringIO()

        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            response, body = self.post("/sale/finalize", OWNER, {"lines": [{"item_id": self.oil["id"], "quantity": 1}], "buyer": BUYER})

        self.assertEqual(response.status, 201)
        needles = [value.encode() for value in BUYER.values()]

        # Console/log output of the request.
        for needle in needles:
            self.assertNotIn(needle, out.getvalue().encode())

        # Every stored file except the bill itself.
        checked = 0

        for path in self.tmp.rglob("*"):
            if not path.is_file() or path.name.startswith("inventory.db") or path.suffix == ".bak":
                continue

            data = path.read_bytes()
            checked += 1

            for needle in needles:
                self.assertNotIn(needle, data, f"{path.name} contains buyer details")

        self.assertGreaterEqual(checked, 2)   # at least the run trace and the monitoring/usage databases

        trace = next((self.tmp / "logs").glob("*.json"))
        recorded = json.loads(trace.read_text())
        call = next(e for e in recorded["events"] if e["type"] == "tool_call")
        self.assertEqual((call["tool_name"], call["arguments"]["buyer"]), ("finalize_sale", "[redacted]"))
        self.assertEqual(recorded["business_id"], 1)

        # ...and they ARE on the bill.
        self.assertEqual(self.get("/bills/1", OWNER)[1]["buyer"]["name"], BUYER["name"])

    def test_a_failed_sale_does_not_leak_the_buyer_either(self):
        out = io.StringIO()

        with contextlib.redirect_stdout(out):
            response, body = self.post("/sale/finalize", OWNER, {"lines": [{"item_id": self.wire["id"], "quantity": 50}], "buyer": BUYER})

        self.assertEqual(response.status, 400)
        blob = out.getvalue() + json.dumps(body) + "".join(p.read_text() for p in (self.tmp / "logs").glob("*.json"))

        for value in BUYER.values():
            self.assertNotIn(value, blob)

    def test_redact_arguments_only_touches_the_buyer(self):
        args = {"lines": [1], "buyer": {"name": "x"}, "tax_rate": 5, "request_id": "r"}
        self.assertEqual(tools.redact_arguments("finalize_sale", args), {**args, "buyer": "[redacted]"})
        self.assertEqual(args["buyer"], {"name": "x"})                           # the tool still gets the real one
        self.assertEqual(tools.redact_arguments("finalize_sale", {"lines": []}), {"lines": []})
        self.assertEqual(tools.redact_arguments("record_sale", {"buyer": "kept"}), {"buyer": "kept"})


def tool_call(name, **arguments):
    return SimpleNamespace(function=SimpleNamespace(name=name, arguments=arguments))


def llm_turn(*calls, content=None):
    return SimpleNamespace(message=SimpleNamespace(content=content, tool_calls=list(calls) or None))


class ChatCannotMakeBillsTests(HttpCase):
    def chat(self, email, *turns):
        with mock.patch.object(responder_module, "chat", side_effect=list(turns) + [llm_turn(content="done")]):
            return self.post("/chat", email, {"message": "record a sale"})

    def bill_count(self):
        return len(self.get("/bills", OWNER)[1]["bills"])

    def test_record_a_sale_only_opens_the_panel(self):
        response, body = self.chat(OWNER, llm_turn(tool_call("start_sale")))

        self.assertEqual(response.status, 200)
        self.assertEqual(body["ui_action"], {"type": "open_sale", "query": None})
        self.assertIn("Sale panel", body["reply"])
        self.assertNotIn("INV-", body["reply"])
        self.assertEqual(self.bill_count(), 0)
        with inventory_db.business_scope(1):
            self.assertEqual(inventory_db.check_stock("Oil Filter")["current_quantity"], 10)

    def test_the_product_hint_prefills_the_search_and_is_cleaned(self):
        _, body = self.chat(OWNER, llm_turn(tool_call("start_sale", product_hint="  oil filter  ")))
        self.assertEqual(body["ui_action"]["query"], "oil filter")
        _, body = self.chat(OWNER, llm_turn(tool_call("start_sale", product_hint="x" * 500)))
        self.assertEqual(len(body["ui_action"]["query"]), 80)

    def test_the_model_can_not_finalize_a_bill_even_if_it_names_the_tool(self):
        schema_names = {s["function"]["name"] for s in tools.TOOL_SCHEMAS}
        self.assertIn("start_sale", schema_names)
        self.assertNotIn("finalize_sale", schema_names)

        args = {"lines": [{"item_id": self.oil["id"], "quantity": 1}], "buyer": {"name": "x"}}
        response, body = self.chat(OWNER, llm_turn(tool_call("finalize_sale", **args)))

        self.assertEqual(response.status, 200)
        self.assertEqual(self.bill_count(), 0)
        with inventory_db.business_scope(1):
            self.assertEqual(inventory_db.check_stock("Oil Filter")["current_quantity"], 10)

    def test_the_model_can_not_run_the_photo_only_tool_either(self):
        self.chat(OWNER, llm_turn(tool_call("set_image", item="Oil Filter", image_path="product_images/x.jpg")))

        with inventory_db.business_scope(1):
            self.assertIsNone(inventory_db.check_stock("Oil Filter")["image_path"])

    def confirm(self, email, body):
        return self.post("/actions/confirm", email, {"id": body["pending_actions"]["id"]})

    def test_a_plain_one_line_sale_works_once_confirmed(self):
        _, body = self.chat(OWNER, llm_turn(tool_call("record_sale", item="Oil Filter", quantity=2)))

        with inventory_db.business_scope(1):
            self.assertEqual(inventory_db.check_stock("Oil Filter")["current_quantity"], 10)

        response, _ = self.confirm(OWNER, body)
        self.assertEqual(response.status, 200)

        with inventory_db.business_scope(1):
            self.assertEqual(inventory_db.check_stock("Oil Filter")["current_quantity"], 8)

        self.assertEqual(self.bill_count(), 0)

    def test_chat_tools_work_on_the_signed_in_businesss_stock_only(self):
        biz = self.make_business(NEWBIZ)
        self.stock_in(biz, "Bolt", 20, 5)
        # A chat from the new business that tries to sell the shop's item by name finds nothing.
        _, body = self.chat(NEWBIZ, llm_turn(tool_call("record_sale", item="Oil Filter", quantity=2)))
        self.assertIsNone(body["pending_actions"])

        with inventory_db.business_scope(1):
            self.assertEqual(inventory_db.check_stock("Oil Filter")["current_quantity"], 10)

        _, body = self.chat(NEWBIZ, llm_turn(tool_call("record_sale", item="Bolt", quantity=2)))
        self.confirm(NEWBIZ, body)

        with inventory_db.business_scope(biz):
            self.assertEqual(inventory_db.check_stock("Bolt")["current_quantity"], 18)

    def test_the_system_prompt_tells_the_model_it_cannot_make_bills(self):
        self.assertIn("start_sale", responder_module.SYSTEM_PROMPT)
        self.assertIn("cannot create or finalize a bill", responder_module.SYSTEM_PROMPT)


class OpenToEveryShopTests(HttpCase):
    def limits(self, **values):
        for name, value in values.items():
            patch = mock.patch.object(self.agent_server, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def say(self, email, text="hello"):
        return self.post("/chat", email, {"message": text})[1]

    def test_messages_stop_at_the_daily_limit_without_calling_the_ai(self):
        self.limits(AI_MESSAGES_PER_DAY=2)
        with mock.patch.object(responder_module, "chat", side_effect=lambda *a, **k: llm_turn(content="ok")) as ai:
            replies = [self.say(OWNER)["status"] for _ in range(4)]
        self.assertEqual(replies, ["completed", "completed", "limited", "limited"])
        self.assertEqual(ai.call_count, 2)

    def test_a_team_shares_one_limit_but_shops_do_not(self):
        self.limits(AI_MESSAGES_PER_DAY=1)
        self.make_business(NEWBIZ)
        with mock.patch.object(responder_module, "chat", side_effect=lambda *a, **k: llm_turn(content="ok")):
            self.assertEqual(self.say(OWNER)["status"], "completed")
            self.assertEqual(self.say(LEGACY_OP)["status"], "limited")
            self.assertEqual(self.say(NEWBIZ)["status"], "completed")

    def test_the_limit_starts_again_the_next_day_and_zero_means_none(self):
        from agent import usage_tracker

        with mock.patch.object(usage_tracker, "_today", return_value="2026-01-01"):
            self.assertTrue(usage_tracker.reserve_ai_use(7, "message", 1))
            self.assertFalse(usage_tracker.reserve_ai_use(7, "message", 1))
            self.assertTrue(usage_tracker.reserve_ai_use(7, "scan", 1))
            self.assertTrue(usage_tracker.reserve_ai_use(7, "message", 0))
        with mock.patch.object(usage_tracker, "_today", return_value="2026-01-02"):
            self.assertTrue(usage_tracker.reserve_ai_use(7, "message", 1))

    def test_requests_arriving_together_cannot_pass_the_limit(self):
        from agent import usage_tracker

        allowed = []
        threads = [threading.Thread(target=lambda: allowed.append(usage_tracker.reserve_ai_use(7, "message", 5))) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((len(allowed), sum(allowed)), (20, 5))

    def test_scans_have_their_own_limit(self):
        self.limits(AI_SCANS_PER_DAY=1)
        body = {"filename": "a.csv", "mime_type": "text/csv", "content_base64": "YQ=="}
        with mock.patch.object(self.agent_server, "extract_from_text", return_value={"items": [], "summary": ""}) as ai:
            self.assertEqual(self.post("/upload", OWNER, body)[0].status, 200)
            response, data = self.post("/upload", OWNER, body)
        self.assertEqual((response.status, ai.call_count), (429, 1))
        self.assertIn("1 scans", data["error"])

    def test_an_enormous_message_never_reaches_the_ai(self):
        with mock.patch.object(responder_module, "chat") as ai:
            self.assertEqual(self.say(OWNER, "a" * 2001)["status"], "too_long")
        ai.assert_not_called()

    def test_only_an_admin_is_told_how_many_shops_wait(self):
        self.make_business(NEWBIZ, approve=False)
        self.assertEqual(self.get("/auth/me", OWNER)[1]["shops_waiting"], 1)
        self.assertNotIn("shops_waiting", self.get("/auth/me", LEGACY_OP)[1])
        self.assertIn("ai_used_today", self.get("/admin/api/businesses", OWNER)[1])

    def test_privacy_and_terms_are_public(self):
        for path in ("/privacy", "/terms"):
            response, data = self.request("GET", path, raw=True)
            self.assertEqual(response.status, 200)
            self.assertIn(b"Bolnabro", data)

    def test_the_ai_is_not_told_what_kind_of_shop_it_is(self):
        self.assertNotIn("farm", responder_module.SYSTEM_PROMPT)


if __name__ == "__main__":
    unittest.main()
