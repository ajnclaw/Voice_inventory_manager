"""
Tests for turning a sale into a bill: totals and rounding, per-item discounts,
bill numbering, the all-or-nothing transaction, immutability, and the printable
HTML / PDF.

Throwaway databases only (see _isolation.py).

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
from agent import bill_render, billing, business, inventory_db

SELLER = {
    "name": "Nikki Hansi Spares", "street": "12 Market Road", "city": "Pune",
    "state": "Maharashtra", "postal_code": "411001", "phone": "+91 98765 43210",
    "email": "shop@example.com",
}


def rows(path, sql, params=()):
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, params)]


class BillingCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="shop-test-"))
        self.patches = data_patches(self.tmp)
        for patch in self.patches:
            patch.start()
        self.db = self.tmp / "inventory.db"

        self.scope = inventory_db.business_scope(1, actor="owner@example.com")
        self.scope.__enter__()
        business.update_business(1, {**SELLER, "default_tax_rate": 5, "terms": "No returns on electricals."}, actor="owner@example.com")

        self.filter = inventory_db.add_item("Oil Filter", category="Filters", initial_quantity=10, cost_price=80, sale_price=150)
        self.wire = inventory_db.add_item("Clutch Wire", initial_quantity=4, cost_price=90, sale_price=140)
        self.bolt = inventory_db.add_item("Loose Bolt", unit="kg", initial_quantity=2.5, sale_price=33.33)
        self.nameless = inventory_db.add_item("No Price Item", initial_quantity=5)

    def tearDown(self):
        self.scope.__exit__(None, None, None)
        for patch in reversed(self.patches):
            patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def stock(self, name):
        return inventory_db.check_stock(name)["current_quantity"]

    def counts(self):
        return {
            "bills": rows(self.db, "SELECT COUNT(*) AS n FROM bills")[0]["n"],
            "lines": rows(self.db, "SELECT COUNT(*) AS n FROM bill_lines")[0]["n"],
            "ledger": rows(self.db, "SELECT COUNT(*) AS n FROM transactions")[0]["n"],
            "sequence": rows(self.db, "SELECT COALESCE(MAX(last_number), 0) AS n FROM bill_sequences")[0]["n"],
        }

    def line(self, item, quantity, **extra):
        return {"item_id": item["id"], "quantity": quantity, **extra}


class TotalsTests(BillingCase):
    def test_a_simple_bill_uses_the_sale_price_and_the_business_tax_rate(self):
        result = billing.finalize_sale([self.line(self.filter, 2)])

        self.assertEqual(result["bill_number"], "INV-00001")
        self.assertEqual((result["gross"], result["discount"], result["subtotal"]), (300, 0, 300))
        self.assertEqual((result["tax_rate"], result["tax"], result["total"]), (5, 15, 315))
        self.assertEqual(self.stock("Oil Filter"), 8)

    def test_per_item_discounts_percent_and_amount_then_tax_on_the_discounted_subtotal(self):
        result = billing.finalize_sale(
            [
                self.line(self.filter, 2, discount_type="percent", discount_value=10),   # 300 - 30
                self.line(self.wire, 1, discount_type="amount", discount_value=15),      # 140 - 15
            ],
            tax_rate=18,
        )

        self.assertEqual((result["gross"], result["discount"], result["subtotal"]), (440, 45, 395))
        self.assertEqual(result["tax"], 71.1)
        self.assertEqual(result["total"], 466.1)

        bill = billing.get_bill(result["bill_id"])
        first, second = bill["lines"]
        self.assertEqual((first["unit_price_paise"], first["discount_paise"], first["amount_paise"]), (15000, 3000, 27000))
        self.assertEqual((second["discount_type"], second["discount_paise"], second["amount_paise"]), ("amount", 1500, 12500))

    def test_a_typed_price_overrides_the_sale_price_and_fills_in_a_missing_one(self):
        result = billing.finalize_sale([
            self.line(self.filter, 1, unit_price=120),
            self.line(self.nameless, 2, unit_price=10.5),
        ], tax_rate=0)

        self.assertEqual(result["total"], 141)

    def test_money_is_rounded_half_up_to_the_paisa_at_each_step(self):
        # 2.5 x 33.33 = 83.325 -> 83.33; 15% off = 12.4995 -> 12.50; net 70.83;
        # tax 12.5% of 70.83 = 8.85375 -> 8.85
        result = billing.finalize_sale(
            [self.line(self.bolt, 2.5, unit_price=33.33, discount_type="percent", discount_value=15)],
            tax_rate=12.5,
        )
        bill = billing.get_bill(result["bill_id"])

        self.assertEqual(bill["lines"][0]["amount_paise"], 7083)   # 83.325 -> 83.33 gross, 12.50 off
        self.assertEqual(bill["gross_paise"], 8333)
        self.assertEqual(bill["discount_paise"], 1250)
        self.assertEqual(bill["tax_paise"], 885)
        self.assertEqual(bill["total_paise"], bill["subtotal_paise"] + bill["tax_paise"])
        self.assertEqual(self.stock("Loose Bolt"), 0)

    def test_totals_always_add_up(self):
        result = billing.finalize_sale([
            self.line(self.filter, 3, discount_type="percent", discount_value=7.5),
            self.line(self.wire, 2, unit_price=139.99, discount_type="amount", discount_value=0.5),
        ], tax_rate=18)
        bill = billing.get_bill(result["bill_id"])

        self.assertEqual(sum(l["amount_paise"] for l in bill["lines"]), bill["subtotal_paise"])
        self.assertEqual(bill["gross_paise"] - bill["discount_paise"], bill["subtotal_paise"])
        self.assertEqual(bill["subtotal_paise"] + bill["tax_paise"], bill["total_paise"])

    def test_the_ledger_records_what_the_customer_paid_so_the_sales_report_matches(self):
        billing.finalize_sale(
            [self.line(self.filter, 2, discount_type="percent", discount_value=10)], tax_rate=18
        )
        report = inventory_db.sales_report("2000-01-01T00:00:00+00:00")

        self.assertEqual(report["total_quantity_sold"], 2)
        self.assertEqual(report["total_revenue"], 270)        # after discount, before tax

    def test_bad_numbers_are_refused(self):
        cases = [
            ({"quantity": 0}, "quantity"),
            ({"quantity": -1}, "quantity"),
            ({"quantity": "abc"}, "quantity"),
            ({"quantity": float("nan")}, "quantity"),
            ({"quantity": 1, "unit_price": -5}, "price"),
            ({"quantity": 1, "discount_type": "percent", "discount_value": 101}, "100%"),
            ({"quantity": 1, "discount_type": "amount", "discount_value": -1}, "negative"),
            ({"quantity": 1, "discount_type": "amount", "discount_value": 9999}, "more than the line total"),
            ({"quantity": 1, "discount_type": "bogus", "discount_value": 5}, "percent or an amount"),
        ]
        before = self.counts()

        for extra, message in cases:
            with self.assertRaisesRegex(billing.BillingError, message, msg=str(extra)):
                billing.finalize_sale([{"item_id": self.filter["id"], **extra}])

        for rate in (-1, 101, "x"):
            with self.assertRaises(billing.BillingError):
                billing.finalize_sale([self.line(self.filter, 1)], tax_rate=rate)

        self.assertEqual(self.counts(), before)
        self.assertEqual(self.stock("Oil Filter"), 10)

    def test_empty_and_malformed_bills_are_refused(self):
        for lines in (None, [], "x", [None], [{"quantity": 1}], [{"item_id": "1", "quantity": 1}], [{"item_id": True, "quantity": 1}]):
            with self.assertRaises(billing.BillingError):
                billing.finalize_sale(lines)

        with self.assertRaises(billing.BillingError):
            billing.finalize_sale([self.line(self.filter, 1)] * (billing.MAX_LINES + 1))

    def test_a_product_with_no_price_anywhere_is_refused(self):
        with self.assertRaisesRegex(billing.BillingError, "no sale price"):
            billing.finalize_sale([self.line(self.nameless, 1)])


class StockAndAtomicityTests(BillingCase):
    def test_a_sale_that_would_make_stock_negative_is_refused_and_writes_nothing(self):
        before = self.counts()

        with self.assertRaisesRegex(billing.BillingError, "Only 4 .* of 'Clutch Wire'"):
            billing.finalize_sale([self.line(self.filter, 1), self.line(self.wire, 5)])

        self.assertEqual(self.counts(), before)
        self.assertEqual((self.stock("Oil Filter"), self.stock("Clutch Wire")), (10, 4))

    def test_selling_exactly_what_is_left_is_fine(self):
        billing.finalize_sale([self.line(self.wire, 4)])
        self.assertEqual(self.stock("Clutch Wire"), 0)

        with self.assertRaises(billing.BillingError):
            billing.finalize_sale([self.line(self.wire, 1)])

    def test_the_same_product_on_two_lines_is_checked_together(self):
        before = self.counts()

        with self.assertRaisesRegex(billing.BillingError, "Only 4"):
            billing.finalize_sale([self.line(self.wire, 3), self.line(self.wire, 2, unit_price=100)])

        self.assertEqual(self.counts(), before)

        billing.finalize_sale([self.line(self.wire, 3), self.line(self.wire, 1, unit_price=100)])
        self.assertEqual(self.stock("Clutch Wire"), 0)
        ledger = rows(self.db, "SELECT quantity_delta FROM transactions WHERE bill_id IS NOT NULL ORDER BY id")
        self.assertEqual([r["quantity_delta"] for r in ledger], [-3, -1])

    def test_a_failure_part_way_through_rolls_the_whole_bill_back(self):
        """Bill header, lines, ledger entries and stock move together or not at all."""
        before = self.counts()
        real = inventory_db._apply_transaction
        calls = []

        def fail_on_second_line(*args, **kwargs):
            calls.append(1)

            if len(calls) == 2:
                raise sqlite3.OperationalError("disk I/O error (simulated)")

            return real(*args, **kwargs)

        with mock.patch.object(inventory_db, "_apply_transaction", side_effect=fail_on_second_line):
            with self.assertRaises(sqlite3.OperationalError):
                billing.finalize_sale([self.line(self.filter, 2), self.line(self.wire, 1)])

        self.assertEqual(len(calls), 2)                       # the first line really was applied before the failure
        self.assertEqual(self.counts(), before)               # ...yet nothing of it is left
        self.assertEqual((self.stock("Oil Filter"), self.stock("Clutch Wire")), (10, 4))

        # The number was not consumed either: the next bill is still the first.
        self.assertEqual(billing.finalize_sale([self.line(self.filter, 1)])["bill_number"], "INV-00001")

    def test_a_failure_while_writing_a_bill_line_rolls_back_too(self):
        before = self.counts()

        # Make inserting a bill line fail, which happens AFTER the bill header and the
        # ledger entry for that line have already been written inside the transaction.
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute(
                "CREATE TRIGGER fail_lines BEFORE INSERT ON bill_lines "
                "BEGIN SELECT RAISE(ABORT, 'simulated failure'); END"
            )
            conn.commit()

        with self.assertRaisesRegex(sqlite3.IntegrityError, "simulated failure"):
            billing.finalize_sale([self.line(self.filter, 2)])

        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DROP TRIGGER fail_lines")
            conn.commit()

        self.assertEqual(self.counts(), before)
        self.assertEqual(self.stock("Oil Filter"), 10)

    def test_a_successful_sale_writes_bill_lines_ledger_and_stock_together(self):
        result = billing.finalize_sale([self.line(self.filter, 2), self.line(self.wire, 1)], buyer={"name": "Ramesh"})

        self.assertEqual(self.counts(), {"bills": 1, "lines": 2, "ledger": 4 + 2, "sequence": 1})
        ledger = rows(self.db, "SELECT * FROM transactions WHERE bill_id = ? ORDER BY id", (result["bill_id"],))
        self.assertEqual(
            [(r["type"], r["quantity_delta"], r["note"], r["user_email"], r["business_id"]) for r in ledger],
            [
                ("sale", -2, "Bill INV-00001", "owner@example.com", 1),
                ("sale", -1, "Bill INV-00001", "owner@example.com", 1),
            ],
        )
        lines = rows(self.db, "SELECT ledger_transaction_id FROM bill_lines ORDER BY line_no")
        self.assertEqual([l["ledger_transaction_id"] for l in lines], [r["id"] for r in ledger])
        self.assertEqual((self.stock("Oil Filter"), self.stock("Clutch Wire")), (8, 3))


class NumberingAndRepeatTests(BillingCase):
    def test_numbers_are_sequential_with_the_business_prefix(self):
        numbers = [billing.finalize_sale([self.line(self.filter, 1)])["bill_number"] for _ in range(3)]
        self.assertEqual(numbers, ["INV-00001", "INV-00002", "INV-00003"])

        business.update_business(1, {"bill_prefix": "nh"}, actor="owner@example.com")
        self.assertEqual(billing.finalize_sale([self.line(self.filter, 1)])["bill_number"], "NH-00004")

    def test_a_refused_sale_does_not_use_up_a_number(self):
        billing.finalize_sale([self.line(self.filter, 1)])

        with self.assertRaises(billing.BillingError):
            billing.finalize_sale([self.line(self.wire, 99)])

        self.assertEqual(billing.finalize_sale([self.line(self.filter, 1)])["bill_number"], "INV-00002")

    def test_each_business_has_its_own_sequence(self):
        other = business.register_business("other@example.com", {**SELLER, "name": "Other Shop", "email": "other@example.com"})
        business.decide_business(other["id"], "approve", actor="s")
        billing.finalize_sale([self.line(self.filter, 1)])

        with inventory_db.business_scope(other["id"]):
            item = inventory_db.add_item("Bolt", initial_quantity=9, sale_price=5)
            first = billing.finalize_sale([{"item_id": item["id"], "quantity": 1}])
            self.assertEqual(first["bill_number"], "INV-00001")
            self.assertEqual(len(billing.list_bills()), 1)

        self.assertEqual(len(billing.list_bills()), 1)
        self.assertEqual(billing.finalize_sale([self.line(self.filter, 1)])["bill_number"], "INV-00002")

    def test_the_same_request_id_returns_the_same_bill_instead_of_a_second_one(self):
        first = billing.finalize_sale([self.line(self.filter, 2)], request_id="req-abcdef123456")
        again = billing.finalize_sale([self.line(self.filter, 2)], request_id="req-abcdef123456")

        self.assertEqual(again["bill_id"], first["bill_id"])
        self.assertTrue(again["already_created"])
        self.assertFalse(first["already_created"])
        self.assertEqual(self.stock("Oil Filter"), 8)          # reduced once, not twice
        self.assertEqual(self.counts()["bills"], 1)

        with self.assertRaises(billing.BillingError):
            billing.finalize_sale([self.line(self.filter, 1)], request_id="short")

    def test_two_businesses_can_use_the_same_request_id(self):
        other = business.register_business("other@example.com", {**SELLER, "name": "Other Shop", "email": "other@example.com"})
        business.decide_business(other["id"], "approve", actor="s")
        mine = billing.finalize_sale([self.line(self.filter, 1)], request_id="req-same-12345678")

        with inventory_db.business_scope(other["id"]):
            item = inventory_db.add_item("Bolt", initial_quantity=9, sale_price=5)
            theirs = billing.finalize_sale([{"item_id": item["id"], "quantity": 1}], request_id="req-same-12345678")

        self.assertNotEqual(mine["bill_id"], theirs["bill_id"])


class ImmutabilityTests(BillingCase):
    def test_bills_and_lines_cannot_be_changed_or_deleted(self):
        billing.finalize_sale([self.line(self.filter, 1)])

        with closing(sqlite3.connect(self.db)) as conn:
            for sql in (
                "UPDATE bills SET total_paise = 1",
                "UPDATE bills SET buyer_name = 'x'",
                "DELETE FROM bills",
                "UPDATE bill_lines SET quantity = 99",
                "DELETE FROM bill_lines",
            ):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "immutable", msg=sql):
                    conn.execute(sql)

        self.assertEqual(billing.get_bill(1)["total_paise"], 15750)

    def test_a_bill_keeps_the_seller_details_it_was_made_with(self):
        first = billing.finalize_sale([self.line(self.filter, 1)])
        business.update_business(1, {"name": "Renamed Shop", "phone": "+91 11111 22222", "terms": "New terms"}, actor="owner@example.com")
        second = billing.finalize_sale([self.line(self.filter, 1)])

        old, new = billing.get_bill(first["bill_id"]), billing.get_bill(second["bill_id"])
        self.assertEqual((old["seller"]["name"], old["seller"]["phone"], old["terms"]), ("Nikki Hansi Spares", "+91 98765 43210", "No returns on electricals."))
        self.assertEqual((new["seller"]["name"], new["terms"]), ("Renamed Shop", "New terms"))

    def test_a_bill_needs_the_seller_details_to_be_filled_in(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE businesses SET street = NULL WHERE id = 1")
            conn.commit()

        with self.assertRaisesRegex(billing.BillingError, "business name, address and phone"):
            billing.finalize_sale([self.line(self.filter, 1)])

        self.assertEqual(self.stock("Oil Filter"), 10)


class BuyerTests(BillingCase):
    def test_buyer_details_are_optional(self):
        bill = billing.get_bill(billing.finalize_sale([self.line(self.filter, 1)])["bill_id"])
        self.assertEqual(bill["buyer"], {"name": None, "phone": None, "address": None})

        for buyer in ({}, {"name": "  ", "phone": "", "address": None}):
            bill = billing.get_bill(billing.finalize_sale([self.line(self.filter, 1)], buyer=buyer)["bill_id"])
            self.assertEqual(bill["buyer"], {"name": None, "phone": None, "address": None})

    def test_buyer_details_are_stored_cleaned_and_limited(self):
        result = billing.finalize_sale([self.line(self.filter, 1)], buyer={"name": "  Ramesh   Kumar ", "phone": "98765 00000", "address": "Gat 14,\nBaramati"})
        buyer = billing.get_bill(result["bill_id"])["buyer"]
        self.assertEqual((buyer["name"], buyer["phone"]), ("Ramesh Kumar", "98765 00000"))
        self.assertIn("Baramati", buyer["address"])

        for bad in ({"name": "x" * 500}, {"phone": "1" * 50}, {"address": "x" * 1000}, {"name": 5}, "Ramesh"):
            with self.assertRaises(billing.BillingError):
                billing.finalize_sale([self.line(self.filter, 1)], buyer=bad)

    def test_the_result_never_echoes_the_buyer(self):
        result = billing.finalize_sale([self.line(self.filter, 1)], buyer={"name": "Ramesh Kumar", "phone": "9876500000"})
        self.assertNotIn("Ramesh", repr(result))
        self.assertNotIn("9876500000", repr(result))


class RenderTests(BillingCase):
    def make(self, **buyer):
        result = billing.finalize_sale(
            [self.line(self.filter, 2, discount_type="percent", discount_value=10), self.line(self.wire, 1)],
            tax_rate=18, buyer=buyer or None,
        )
        return billing.get_bill(result["bill_id"])

    def test_html_has_the_template_parts_and_every_number(self):
        bill = self.make(name="Ramesh Kumar", phone="9876500000", address="Gat 14, Baramati")
        page = bill_render.render_html(bill, pdf_url="/bills/1/pdf")

        for text in (
            "INVOICE", "Nikki Hansi Spares", "12 Market Road", "Pune, Maharashtra 411001", "+91 98765 43210",
            "shop@example.com", "BILL TO", "Ramesh Kumar", "9876500000", "Gat 14, Baramati",
            "INV-00001", "DUE DATE", "DESCRIPTION", "QTY", "PRICE", "DISCOUNT", "AMOUNT",
            "Oil Filter", "Clutch Wire", "SUBTOTAL", "TAX RATE", "TOTAL TAX", "TOTAL", "TERMS",
            "No returns on electricals.", "Thank you for your business!",
            "₹440.00", "-₹30.00", "18%", "₹73.80", "₹483.80", "/bills/1/pdf",
        ):
            self.assertIn(text, page)

    def test_html_without_discounts_drops_the_discount_column_and_row(self):
        result = billing.finalize_sale([self.line(self.filter, 1)], tax_rate=5)
        page = bill_render.render_html(billing.get_bill(result["bill_id"]))
        self.assertNotIn("DISCOUNT", page)
        self.assertIn("Walk-in customer", page)

    def test_html_escapes_everything_typed_by_people(self):
        bill = self.make(name="<script>alert(1)</script>", address='"><img src=x onerror=alert(2)>')
        page = bill_render.render_html(bill)

        self.assertNotIn("<script>alert(1)", page)
        self.assertNotIn("<img src=x", page)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", page)

    def test_pdf_is_a_real_pdf_with_the_bill_in_it(self):
        import pymupdf

        data = bill_render.render_pdf(self.make(name="Ramesh Kumar"))
        self.assertTrue(data.startswith(b"%PDF"))

        with pymupdf.open(stream=data, filetype="pdf") as doc:
            self.assertEqual(len(doc), 1)
            text = doc[0].get_text()

        for expected in ("INVOICE", "Nikki Hansi Spares", "INV-00001", "BILL TO", "Ramesh Kumar", "Oil Filter",
                         "Clutch Wire", "SUBTOTAL", "TOTAL TAX", "Rs.483.80", "Thank you for your business!"):
            self.assertIn(expected, text)

    def test_pdf_survives_long_names_unusual_characters_and_many_lines(self):
        import pymupdf

        hindi = inventory_db.add_item("तेल फ़िल्टर / Filter “special” – ₹", initial_quantity=500, sale_price=10)
        long_name = inventory_db.add_item("X" * 200, initial_quantity=500, sale_price=10)
        lines = [self.line(hindi, 1), self.line(long_name, 1)] + [self.line(self.filter, 1, unit_price=10 + i) for i in range(40)]
        inventory_db.adjust_stock("Oil Filter", 100, "test")
        result = billing.finalize_sale(lines, tax_rate=18, buyer={"name": "Ñandú Pérez", "address": "A" * 250})
        bill = billing.get_bill(result["bill_id"])

        data = bill_render.render_pdf(bill)

        with pymupdf.open(stream=data, filetype="pdf") as doc:
            self.assertGreaterEqual(len(doc), 2)
            everything = "".join(page.get_text() for page in doc)
            self.assertIn("Page 1 of", everything)

        self.assertEqual(everything.count("TOTAL TAX"), 1)       # totals once, on the last page
        self.assertIn("Rs.", everything)
        self.assertEqual(len(bill["lines"]), 42)

        page = bill_render.render_html(bill)
        self.assertIn("तेल फ़िल्टर", page)                       # the web page shows every script as typed

    def test_pdf_safe_replaces_what_the_builtin_font_cannot_draw(self):
        self.assertEqual(bill_render.pdf_safe("₹5 – “x” é"), "Rs.5 - \"x\" é")
        self.assertEqual(bill_render.pdf_safe("तेल"), "???")

    def test_dates_are_shown_day_first_in_the_shops_timezone(self):
        with mock.patch.object(bill_render.config, "ADMIN_TIMEZONE", "Asia/Kolkata"):
            self.assertEqual(bill_render.format_date("2026-11-12T20:00:00+00:00"), "13/11/2026")
            self.assertEqual(bill_render.format_date("2026-11-12T10:00:00+00:00"), "12/11/2026")


GSTIN = "27ABCDE1234F1Z5"
PAN = "ABCDE1234F"


class TaxNumberTests(BillingCase):
    """GSTIN and PAN: optional, validated, copied onto each bill, and printed
    only when the business has them."""

    def sell(self):
        result = billing.finalize_sale([self.line(self.filter, 1)], tax_rate=18)
        return billing.get_bill(result["bill_id"])

    def pdf_text(self, bill):
        import pymupdf

        with pymupdf.open(stream=bill_render.render_pdf(bill), filetype="pdf") as doc:
            return "".join(page.get_text() for page in doc)

    def test_both_are_printed_on_the_html_and_pdf_when_present(self):
        business.update_business(1, {"gstin": GSTIN, "pan": PAN}, actor="owner@example.com")
        bill = self.sell()

        self.assertEqual((bill["seller"]["gstin"], bill["seller"]["pan"]), (GSTIN, PAN))

        page = bill_render.render_html(bill)
        self.assertIn(f"GSTIN: {GSTIN}", page)
        self.assertIn(f"PAN: {PAN}", page)

        text = self.pdf_text(bill)
        self.assertIn(f"GSTIN: {GSTIN}", text)
        self.assertIn(f"PAN: {PAN}", text)

    def test_nothing_is_printed_for_a_number_the_business_does_not_have(self):
        bill = self.sell()                                      # the default test shop has neither
        page, text = bill_render.render_html(bill), self.pdf_text(bill)

        for output in (page, text):
            self.assertNotIn("GSTIN", output)
            self.assertNotIn("PAN:", output)

        business.update_business(1, {"gstin": GSTIN}, actor="owner@example.com")   # only one of them
        bill = self.sell()
        page, text = bill_render.render_html(bill), self.pdf_text(bill)

        for output in (page, text):
            self.assertIn(f"GSTIN: {GSTIN}", output)
            self.assertNotIn("PAN:", output)

    def test_a_bill_keeps_the_numbers_it_was_made_with(self):
        business.update_business(1, {"gstin": GSTIN, "pan": PAN}, actor="owner@example.com")
        first = self.sell()
        business.update_business(1, {"gstin": "", "pan": ""}, actor="owner@example.com")
        second = self.sell()

        self.assertEqual(billing.get_bill(first["id"])["seller"]["gstin"], GSTIN)
        self.assertIsNone(second["seller"]["gstin"])
        self.assertNotIn("GSTIN", bill_render.render_html(second))
        self.assertIn(GSTIN, bill_render.render_html(billing.get_bill(first["id"])))

    def test_typed_in_any_case_or_with_spaces_is_stored_tidy(self):
        saved = business.update_business(1, {"gstin": " 27abcde 1234f1z5 ", "pan": "abcde-1234f"}, actor="owner@example.com")
        self.assertEqual((saved["gstin"], saved["pan"]), (GSTIN, PAN))

    def test_bad_numbers_are_refused_with_a_message_and_change_nothing(self):
        for data in (
            {"gstin": "27ABCDE1234F1Z"},                       # too short
            {"gstin": "27ABCDE1234F1X5"},                      # no Z in position 14
            {"gstin": "AAABCDE1234F1Z5"},                      # state code must be digits
            {"pan": "ABCDE12345"},                             # last character must be a letter
            {"pan": "ABCD1234FF"},
            {"gstin": "27ABCDE1234F1Z5; DROP TABLE bills"},
        ):
            with self.assertRaises(business.BusinessError, msg=str(data)):
                business.update_business(1, data, actor="owner@example.com")

        self.assertIsNone(business.get_business(1)["gstin"])
        self.assertIsNone(business.get_business(1)["pan"])

    def test_the_pan_must_match_the_pan_inside_the_gstin(self):
        with self.assertRaises(business.BusinessError):
            business.update_business(1, {"gstin": GSTIN, "pan": "ZZZZZ9999Z"}, actor="owner@example.com")

        business.update_business(1, {"gstin": GSTIN}, actor="owner@example.com")

        with self.assertRaises(business.BusinessError):         # editing just the PAN is checked against the stored GSTIN
            business.update_business(1, {"pan": "ZZZZZ9999Z"}, actor="owner@example.com")

        self.assertIsNone(business.get_business(1)["pan"])
        business.update_business(1, {"pan": PAN}, actor="owner@example.com")
        self.assertEqual(business.get_business(1)["pan"], PAN)

    def test_registration_takes_them_and_they_are_optional(self):
        with_numbers = business.register_business("a@example.com", {**SELLER, "name": "A", "email": "a@example.com", "gstin": GSTIN, "pan": PAN})
        without = business.register_business("b@example.com", {**SELLER, "name": "B", "email": "b@example.com"})

        self.assertEqual((with_numbers["gstin"], with_numbers["pan"]), (GSTIN, PAN))
        self.assertEqual((without["gstin"], without["pan"]), (None, None))

        with self.assertRaises(business.BusinessError):
            business.register_business("c@example.com", {**SELLER, "name": "C", "email": "c@example.com", "pan": "nope"})

    def test_a_database_from_before_these_columns_is_upgraded_with_nothing_lost(self):
        bill_before = self.sell()
        business.update_business(1, {"gstin": GSTIN, "pan": PAN}, actor="owner@example.com")

        with closing(sqlite3.connect(self.db)) as conn:         # take the columns away: the shape of the live database today
            conn.execute("ALTER TABLE businesses DROP COLUMN gstin")
            conn.execute("ALTER TABLE businesses DROP COLUMN pan")
            conn.execute("ALTER TABLE bills DROP COLUMN seller_gstin")
            conn.execute("ALTER TABLE bills DROP COLUMN seller_pan")
            conn.commit()

        upgraded = billing.get_bill(bill_before["id"])          # reconnecting adds the columns back
        self.assertIsNone(upgraded["seller"]["gstin"])
        self.assertEqual(upgraded["total_paise"], bill_before["total_paise"])
        self.assertIsNone(business.get_business(1)["gstin"])
        self.assertEqual(business.get_business(1)["name"], "Nikki Hansi Spares")

        business.update_business(1, {"gstin": GSTIN}, actor="owner@example.com")
        self.assertEqual(self.sell()["seller"]["gstin"], GSTIN)

    def test_the_terms_heading_is_not_printed_when_there_are_no_terms(self):
        business.update_business(1, {"terms": ""}, actor="owner@example.com")
        bill = self.sell()

        self.assertNotIn("TERMS", bill_render.render_html(bill))
        self.assertNotIn("TERMS", self.pdf_text(bill))


if __name__ == "__main__":
    unittest.main()
