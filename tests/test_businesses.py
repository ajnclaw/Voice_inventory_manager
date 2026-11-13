"""
Tests for several businesses sharing one inventory database: the one-time
migration of the original single-shop file, tenant isolation, registration and
approval, and managing a business's operators.

Everything runs on throwaway SQLite files (see _isolation.py); the real
inventory.db is never opened.

Run from a scratch directory with the project on PYTHONPATH:
    PYTHONPATH=/path/to/project python3 -m unittest discover -s tests -v
"""

import shutil
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

from _isolation import data_patches
from agent import billing, business, config, inventory_db

OWNER = "owner@example.com"
OPERATOR = "operator@example.com"
STRANGER = "stranger@example.com"


def old_shape_database(path):
    """The inventory.db exactly as it was before businesses existed."""
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(
            """
            CREATE TABLE items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                category TEXT,
                unit TEXT NOT NULL DEFAULT 'each',
                current_quantity REAL NOT NULL DEFAULT 0,
                reorder_threshold REAL,
                cost_price REAL,
                sale_price REAL,
                created_at TEXT NOT NULL,
                image_path TEXT
            );
            CREATE TABLE transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER NOT NULL REFERENCES items(id),
                type TEXT NOT NULL CHECK(type IN ('sale', 'restock', 'adjustment')),
                quantity_delta REAL NOT NULL,
                unit_price REAL,
                note TEXT,
                created_at TEXT NOT NULL
            );
            INSERT INTO items VALUES (1, 'Oil Filter', 'Filters', 'each', 7, 3, 80, 150, '2026-01-01T00:00:00+00:00', 'product_images/a.jpg');
            INSERT INTO items VALUES (2, 'Air Cleaner', NULL, 'each', 2.5, NULL, 380, NULL, '2026-01-02T00:00:00+00:00', NULL);
            INSERT INTO items VALUES (5, 'Clutch Wire', 'Cables', 'each', 0, NULL, NULL, 140, '2026-01-03T00:00:00+00:00', NULL);
            INSERT INTO transactions (item_id, type, quantity_delta, unit_price, note, created_at)
                VALUES (1, 'restock', 10, 80, 'Initial stock', '2026-01-01T00:00:00+00:00');
            INSERT INTO transactions (item_id, type, quantity_delta, unit_price, note, created_at)
                VALUES (1, 'sale', -3, 150, NULL, '2026-01-05T00:00:00+00:00');
            INSERT INTO transactions (item_id, type, quantity_delta, unit_price, note, created_at)
                VALUES (2, 'restock', 2.5, 380, NULL, '2026-01-02T00:00:00+00:00');
            """
        )
        conn.commit()


def rows(path, sql, params=()):
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, params)]


class DatabaseCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="shop-test-"))
        self.patches = data_patches(self.tmp)
        for patch in self.patches:
            patch.start()
        self.db = self.tmp / "inventory.db"

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def active_business(self, email="biz-admin@example.com", name="Green Valley Tractors"):
        made = business.register_business(email, {
            "name": name, "street": "Plot 5", "city": "Nashik", "phone": "+91 99000 11122",
            "email": email,
        })
        business.decide_business(made["id"], "approve", actor="system@example.com")
        return made["id"]


class MigrationTests(DatabaseCase):
    def test_existing_shop_becomes_business_one_without_losing_anything(self):
        old_shape_database(self.db)
        before_items = rows(self.db, "SELECT * FROM items ORDER BY id")
        before_ledger = rows(self.db, "SELECT * FROM transactions ORDER BY id")

        with inventory_db.business_scope(1):
            items = {i["name"]: i for i in inventory_db.list_inventory()}

        self.assertEqual(sorted(items), ["Air Cleaner", "Clutch Wire", "Oil Filter"])
        after_items = rows(self.db, "SELECT * FROM items ORDER BY id")

        for old, new in zip(before_items, after_items):
            self.assertEqual(new["business_id"], 1)
            for column, value in old.items():
                self.assertEqual(new[column], value, f"{old['name']}.{column}")

        # Ids are kept (the ledger points at them), including a gap in the sequence.
        self.assertEqual([r["id"] for r in after_items], [1, 2, 5])

        # The ledger rows are untouched; only default-valued columns appear.
        after_ledger = rows(self.db, "SELECT * FROM transactions ORDER BY id")

        for old, new in zip(before_ledger, after_ledger):
            for column, value in old.items():
                self.assertEqual(new[column], value)
            self.assertEqual(new["business_id"], 1)
            self.assertIsNone(new["user_email"])
            self.assertIsNone(new["bill_id"])

    def test_the_original_rows_are_kept_as_a_snapshot_and_a_file_backup_is_written(self):
        old_shape_database(self.db)
        before_items = rows(self.db, "SELECT * FROM items ORDER BY id")

        with inventory_db.business_scope(1):
            inventory_db.list_inventory()

        self.assertEqual(rows(self.db, "SELECT * FROM items_premultibusiness ORDER BY id"), before_items)
        backups = list(self.tmp.glob("inventory.db.pre-multibusiness-*.bak"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(rows(backups[0], "SELECT * FROM items ORDER BY id"), before_items)
        self.assertNotIn("business_id", rows(backups[0], "SELECT * FROM items LIMIT 1")[0])

    def test_migration_runs_once(self):
        old_shape_database(self.db)

        with inventory_db.business_scope(1):
            inventory_db.list_inventory()
            inventory_db.record_sale("Oil Filter", 1)
            inventory_db.list_inventory()

        self.assertEqual(len(list(self.tmp.glob("inventory.db.pre-multibusiness-*.bak"))), 1)
        self.assertEqual(rows(self.db, "SELECT COUNT(*) AS n FROM items_premultibusiness")[0]["n"], 3)

    def test_a_failed_check_rolls_everything_back(self):
        old_shape_database(self.db)
        before = rows(self.db, "SELECT * FROM items ORDER BY id")

        # Make the copy come out wrong: a trigger-free way is to patch the verification input.
        real = inventory_db.ITEM_COLUMNS
        with mock.patch.object(inventory_db, "ITEM_COLUMNS", real + ("no_such_column",)):
            with self.assertRaises(sqlite3.Error):
                with inventory_db.business_scope(1):
                    inventory_db.list_inventory()

        # Still the original single-shop table, untouched, no leftovers.
        self.assertEqual(rows(self.db, "SELECT * FROM items ORDER BY id"), before)
        self.assertFalse(rows(self.db, "SELECT name FROM sqlite_master WHERE name IN ('items_new', 'items_premultibusiness')"))

    def test_two_businesses_can_stock_the_same_item_name(self):
        old_shape_database(self.db)
        second = self.active_business()

        with inventory_db.business_scope(second):
            inventory_db.add_item("Oil Filter", initial_quantity=4, sale_price=99)
            self.assertEqual(inventory_db.check_stock("Oil Filter")["current_quantity"], 4)

        with inventory_db.business_scope(1):
            self.assertEqual(inventory_db.check_stock("Oil Filter")["current_quantity"], 7)

        with inventory_db.business_scope(second):
            with self.assertRaises(inventory_db.DuplicateItem):
                inventory_db.add_item("Oil Filter")

    def test_new_item_ids_never_reuse_an_old_one(self):
        old_shape_database(self.db)

        with inventory_db.business_scope(1):
            new_id = inventory_db.add_item("Brand New")["id"]

        self.assertGreater(new_id, 5)

    def test_revert_restores_the_single_shop_layout_and_keeps_the_data(self):
        old_shape_database(self.db)
        before = rows(self.db, "SELECT * FROM items ORDER BY id")

        with inventory_db.business_scope(1):
            inventory_db.record_sale("Oil Filter", 2)
            inventory_db.add_item("Added Later", initial_quantity=3)

        inventory_db.revert_to_single_shop(self.db)

        columns = [r["name"] for r in rows(self.db, "PRAGMA table_info(items)")]
        self.assertNotIn("business_id", columns)
        reverted = {r["name"]: r for r in rows(self.db, "SELECT * FROM items")}
        self.assertEqual(reverted["Oil Filter"]["current_quantity"], 5)
        self.assertEqual(reverted["Added Later"]["current_quantity"], 3)
        self.assertEqual(reverted["Air Cleaner"]["id"], before[1]["id"])

        with closing(sqlite3.connect(self.db)) as conn:
            with self.assertRaises(sqlite3.IntegrityError):  # name is UNIQUE again
                conn.execute(
                    "INSERT INTO items (name, created_at) VALUES ('Oil Filter', 'x')"
                )

    def test_revert_refuses_when_another_business_has_items(self):
        old_shape_database(self.db)
        second = self.active_business()

        with inventory_db.business_scope(second):
            inventory_db.add_item("Only Mine")

        with self.assertRaises(RuntimeError):
            inventory_db.revert_to_single_shop(self.db)

        self.assertIn("business_id", [r["name"] for r in rows(self.db, "PRAGMA table_info(items)")])

    def test_a_brand_new_database_gets_the_new_layout_and_business_one(self):
        with inventory_db.business_scope(1):
            inventory_db.add_item("First")

        self.assertEqual(rows(self.db, "SELECT id, status FROM businesses"), [{"id": 1, "status": "active"}])
        self.assertFalse(list(self.tmp.glob("*.bak")))


class IsolationTests(DatabaseCase):
    def setUp(self):
        super().setUp()
        self.a = self.active_business("a@example.com", "Shop A")
        self.b = self.active_business("b@example.com", "Shop B")

        with inventory_db.business_scope(self.a, actor="a@example.com"):
            inventory_db.add_item("Oil Filter", category="Filters", initial_quantity=10, sale_price=100)
            inventory_db.add_item("Only In A", initial_quantity=1)

        with inventory_db.business_scope(self.b, actor="b@example.com"):
            inventory_db.add_item("Oil Filter", category="Filters", initial_quantity=3, sale_price=250)

    def test_no_business_selected_means_no_access(self):
        inventory_db.clear_business()

        for call in (
            inventory_db.list_inventory,
            lambda: inventory_db.search_items("oil"),
            lambda: inventory_db.check_stock("Oil Filter"),
            lambda: inventory_db.add_item("X"),
            lambda: inventory_db.record_sale("Oil Filter", 1),
            lambda: inventory_db.sales_report("2000-01-01"),
            billing.list_bills,
        ):
            with self.assertRaises(inventory_db.NoBusinessContext):
                call()

    def test_each_business_sees_only_its_own_items(self):
        with inventory_db.business_scope(self.a):
            self.assertEqual({i["name"] for i in inventory_db.list_inventory()}, {"Oil Filter", "Only In A"})
            self.assertEqual(inventory_db.search_items("only")[0]["name"], "Only In A")
            self.assertEqual(inventory_db.suggest_items("oil")[0]["sale_price"], 100)

        with inventory_db.business_scope(self.b):
            self.assertEqual([i["name"] for i in inventory_db.list_inventory()], ["Oil Filter"])
            self.assertEqual(inventory_db.search_items("only"), [])
            self.assertEqual(inventory_db.suggest_items("only"), [])

            with self.assertRaises(inventory_db.ItemNotFound):
                inventory_db.check_stock("Only In A")

    def test_writes_land_in_the_current_business_only(self):
        with inventory_db.business_scope(self.b, actor="b@example.com"):
            inventory_db.record_sale("Oil Filter", 2, unit_price=250)
            inventory_db.record_restock("Oil Filter", 5)
            inventory_db.set_price("Oil Filter", sale_price=300)
            inventory_db.adjust_stock("Oil Filter", 9, "count")

        with inventory_db.business_scope(self.a):
            item = inventory_db.check_stock("Oil Filter")
            self.assertEqual((item["current_quantity"], item["sale_price"]), (10, 100))
            self.assertEqual(len(item["recent_transactions"]), 1)

        ledger = rows(self.db, "SELECT business_id, user_email FROM transactions WHERE type != 'restock' OR note IS NULL")
        self.assertTrue(all(r["business_id"] == self.b for r in ledger))
        self.assertTrue(all(r["user_email"] == "b@example.com" for r in ledger))

    def test_sales_report_and_stock_refresh_are_per_business(self):
        with inventory_db.business_scope(self.a):
            inventory_db.record_sale("Oil Filter", 1, unit_price=100)

        with inventory_db.business_scope(self.b):
            inventory_db.record_sale("Oil Filter", 2, unit_price=250)
            report = inventory_db.sales_report("2000-01-01T00:00:00+00:00")
            self.assertEqual(report["total_revenue"], 500)
            a_id = rows(self.db, "SELECT id FROM items WHERE business_id = ? AND name = 'Only In A'", (self.a,))[0]["id"]
            # An id from another business is simply not found, not returned.
            self.assertEqual(inventory_db.refresh_items([{"id": a_id, "name": "x"}]), [{"id": a_id, "name": "x"}])

    def test_pictures_belong_to_one_business(self):
        with inventory_db.business_scope(self.a):
            inventory_db.set_image("Oil Filter", "product_images/abc123.jpg")
            self.assertTrue(inventory_db.image_belongs_to_current_business("abc123.jpg"))

        with inventory_db.business_scope(self.b):
            self.assertFalse(inventory_db.image_belongs_to_current_business("abc123.jpg"))

    def test_a_business_id_must_be_a_real_integer(self):
        for bad in (0, -1, "1", None, True, 1.5):
            with self.assertRaises(ValueError):
                inventory_db.set_business(bad)


class RegistrationTests(DatabaseCase):
    FORM = {
        "name": "Green Valley Tractors", "street": "Plot 5, MIDC Road", "city": "Nashik",
        "state": "Maharashtra", "postal_code": "422010", "phone": "+91 99000 11122",
        "email": "shop@greenvalley.example",
    }

    def test_registration_creates_a_pending_business_with_its_registrant_as_admin(self):
        made = business.register_business(OWNER, self.FORM)

        self.assertEqual(made["status"], "pending")
        self.assertGreater(made["id"], 1)
        member = business.membership_for(OWNER)
        self.assertEqual((member["business_id"], member["role"], member["status"]), (made["id"], "admin", "pending"))

    def test_required_fields_and_shapes_are_checked(self):
        for field in ("name", "street", "city", "phone", "email"):
            with self.assertRaises(business.BusinessError, msg=field):
                business.register_business(OWNER, {**self.FORM, field: " "})

        for bad_phone in ("abc", "12", "<script>"):
            with self.assertRaises(business.BusinessError):
                business.register_business(OWNER, {**self.FORM, "phone": bad_phone})

        for bad_email in ("not-an-email", "a@b", "a b@c.com", "x@y.com, z@y.com"):
            with self.assertRaises(business.BusinessError):
                business.register_business(OWNER, {**self.FORM, "email": bad_email})

        with self.assertRaises(business.BusinessError):
            business.register_business(OWNER, {**self.FORM, "name": "x" * 500})

    def test_one_pending_registration_per_person_and_no_second_business_for_a_member(self):
        business.register_business(OWNER, self.FORM)

        with self.assertRaises(business.BusinessError):
            business.register_business(OWNER, self.FORM)  # already belongs to a business

        with self.assertRaises(business.BusinessError):
            business.register_business("legacy@example.com", self.FORM, env_allowed={"legacy@example.com"})

    def test_pending_business_can_not_make_a_bill_until_approved(self):
        made = business.register_business(OWNER, self.FORM)

        with inventory_db.business_scope(made["id"]):
            item = inventory_db.add_item("Bolt", initial_quantity=5, sale_price=10)
            with self.assertRaisesRegex(billing.BillingError, "isn't active"):
                billing.finalize_sale([{"item_id": item["id"], "quantity": 1}])

            business.decide_business(made["id"], "approve", actor="system@example.com")
            self.assertEqual(billing.finalize_sale([{"item_id": item["id"], "quantity": 1}])["bill_number"], "INV-00001")

    def test_decisions_follow_the_allowed_transitions_and_are_audited(self):
        made = business.register_business(OWNER, self.FORM)
        bid = made["id"]

        with self.assertRaises(business.BusinessError):
            business.decide_business(bid, "suspend", actor="s")  # not active yet

        with self.assertRaises(business.BusinessError):
            business.decide_business(bid, "explode", actor="s")

        with self.assertRaises(business.BusinessError):
            business.decide_business(1, "suspend", actor="s")  # the original shop is not up for decision

        self.assertEqual(business.decide_business(bid, "approve", actor="s")["status"], "active")
        self.assertEqual(business.decide_business(bid, "suspend", actor="s")["status"], "suspended")
        self.assertEqual(business.decide_business(bid, "reactivate", actor="s")["status"], "active")

        actions = [r["action"] for r in rows(self.db, "SELECT action FROM business_audit WHERE business_id = ? ORDER BY id", (bid,))]
        self.assertEqual(actions, ["registered", "approve", "suspend", "reactivate"])

    def test_the_audit_trail_cannot_be_edited_or_deleted(self):
        business.register_business(OWNER, self.FORM)

        with closing(sqlite3.connect(self.db)) as conn:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE business_audit SET actor = 'x'")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM business_audit")

    def test_membership_resolution_order(self):
        # A server-allowlisted address is business 1 (admin if listed as admin) ...
        legacy = business.membership_for("legacy@example.com", {"legacy@example.com"}, {"legacy@example.com"})
        self.assertEqual((legacy["business_id"], legacy["role"], legacy["source"]), (1, "admin", "server"))
        self.assertEqual(business.membership_for("op@example.com", {"op@example.com"}, set())["role"], "operator")
        # ... and nobody else has a business.
        self.assertIsNone(business.membership_for(STRANGER, {"legacy@example.com"}, set()))
        self.assertIsNone(business.membership_for("", set()))


class TeamTests(DatabaseCase):
    def setUp(self):
        super().setUp()
        self.bid = self.active_business(OWNER)

    def test_admin_adds_and_removes_operators(self):
        business.add_member(self.bid, "  Operator@Example.com ", "operator", actor=OWNER)
        member = business.membership_for(OPERATOR)
        self.assertEqual((member["business_id"], member["role"], member["status"]), (self.bid, "operator", "active"))

        emails = [m["email"] for m in business.list_members(self.bid)]
        self.assertEqual(emails, [OWNER, OPERATOR])

        business.remove_member(self.bid, OPERATOR, actor=OWNER)
        self.assertIsNone(business.membership_for(OPERATOR))
        self.assertEqual([m["email"] for m in business.list_members(self.bid)], [OWNER])

    def test_removal_keeps_history_and_the_person_can_be_added_again(self):
        business.add_member(self.bid, OPERATOR, "operator", actor=OWNER)
        business.remove_member(self.bid, OPERATOR, actor=OWNER)
        business.add_member(self.bid, OPERATOR, "operator", actor=OWNER)

        history = rows(self.db, "SELECT removed_at, removed_by FROM business_members WHERE email = ? ORDER BY id", (OPERATOR,))
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]["removed_by"], OWNER)
        self.assertIsNone(history[1]["removed_at"])
        self.assertEqual(business.membership_for(OPERATOR)["business_id"], self.bid)

    def test_the_last_admin_cannot_be_removed(self):
        with self.assertRaisesRegex(business.BusinessError, "last admin"):
            business.remove_member(self.bid, OWNER, actor=OWNER)

        business.add_member(self.bid, "second@example.com", "admin", actor=OWNER)
        business.remove_member(self.bid, OWNER, actor="second@example.com")
        self.assertIsNone(business.membership_for(OWNER))

    def test_a_person_belongs_to_one_business_at_a_time(self):
        other = self.active_business("other-admin@example.com", "Other Shop")
        business.add_member(self.bid, OPERATOR, "operator", actor=OWNER)

        with self.assertRaisesRegex(business.BusinessError, "already"):
            business.add_member(other, OPERATOR, "operator", actor="other-admin@example.com")

        with self.assertRaisesRegex(business.BusinessError, "already"):
            business.add_member(self.bid, OPERATOR, "operator", actor=OWNER)

    def test_removing_from_one_business_never_touches_another(self):
        other = self.active_business("other-admin@example.com", "Other Shop")
        business.add_member(other, OPERATOR, "operator", actor="other-admin@example.com")

        with self.assertRaisesRegex(business.BusinessError, "isn't on your team"):
            business.remove_member(self.bid, OPERATOR, actor=OWNER)

        self.assertEqual(business.membership_for(OPERATOR)["business_id"], other)

    def test_server_managed_accounts_cannot_be_added_to_a_business(self):
        with self.assertRaisesRegex(business.BusinessError, "server"):
            business.add_member(self.bid, "legacy@example.com", "operator", actor=OWNER, env_allowed={"legacy@example.com"})

    def test_bad_input_is_refused(self):
        for email in ("", "nope", "a@b", None):
            with self.assertRaises(business.BusinessError):
                business.add_member(self.bid, email, "operator", actor=OWNER)

        with self.assertRaises(business.BusinessError):
            business.add_member(self.bid, OPERATOR, "superuser", actor=OWNER)

    def test_team_changes_are_audited(self):
        business.add_member(self.bid, OPERATOR, "operator", actor=OWNER)
        business.remove_member(self.bid, OPERATOR, actor=OWNER)
        audit = rows(self.db, "SELECT actor, action, detail FROM business_audit WHERE business_id = ? ORDER BY id", (self.bid,))
        self.assertEqual([a["action"] for a in audit][-2:], ["member_added", "member_removed"])
        self.assertTrue(all(a["actor"] == OWNER for a in audit[-2:]))

    def test_the_original_shops_server_list_is_shown_but_not_removable(self):
        business.add_member(1, "added@example.com", "operator", actor="legacy-admin@example.com")
        members = business.list_members(1, {"legacy-admin@example.com", "legacy-op@example.com"}, {"legacy-admin@example.com"})
        by_email = {m["email"]: m for m in members}

        self.assertTrue(by_email["added@example.com"]["removable"])
        self.assertFalse(by_email["legacy-admin@example.com"]["removable"])
        self.assertEqual(by_email["legacy-admin@example.com"]["role"], "admin")
        self.assertEqual(by_email["legacy-op@example.com"]["role"], "operator")

    def test_profile_edits_are_validated_and_only_for_the_given_business(self):
        other = self.active_business("other-admin@example.com", "Other Shop")
        business.update_business(self.bid, {"phone": "+91 88888 77777", "default_tax_rate": "18", "bill_prefix": "gv"}, actor=OWNER)
        mine = business.get_business(self.bid)
        self.assertEqual((mine["phone"], mine["default_tax_rate"], mine["bill_prefix"]), ("+91 88888 77777", 18, "GV"))
        self.assertEqual(business.get_business(other)["bill_prefix"], "INV")

        for bad in ({"default_tax_rate": 150}, {"default_tax_rate": "x"}, {"bill_prefix": "too long prefix"}, {"name": ""}, {}):
            with self.assertRaises(business.BusinessError):
                business.update_business(self.bid, bad, actor=OWNER)


if __name__ == "__main__":
    unittest.main()
