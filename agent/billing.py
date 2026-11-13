# billing.py
#
# Turning a sale into a bill.
#
# finalize_sale() is the only way a bill comes to exist, and it is ONE
# database transaction: the bill header, its lines, one ledger entry per
# line and the stock reduction are all written together, or none of them
# are. A bill is immutable once written (the tables refuse UPDATE and
# DELETE, see inventory_db._ensure_schema); a correction is a new entry.
#
# Money is held as whole paise (integers) so totals add up exactly, and
# rounded half-up at each step a customer would see it: each line, then the
# tax on the discounted subtotal. Currency is Indian Rupees.
#
# The model never gets here. The chat only OPENS the guided sale panel; the
# person fills it in and presses the buttons, and the web server calls this
# through tool_manager.execute("finalize_sale", ...) so it is logged and
# approved like every other write. The buyer's details are personal data:
# they are stored on the bill and nowhere else (see tools.redact_arguments).

import re
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from . import business as business_module
from . import inventory_db

MAX_LINES = 100
MAX_QUANTITY = 1_000_000
MAX_UNIT_PRICE = 10_000_000  # rupees
REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")

DISCOUNT_TYPES = ("percent", "amount")


class BillingError(ValueError):
    """Something wrong with the sale as submitted. Nothing was written."""


def _decimal(value, label):
    if isinstance(value, bool) or value is None:
        raise BillingError(f"{label} is required.")

    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        raise BillingError(f"{label} must be a number.")

    if not number.is_finite():
        raise BillingError(f"{label} must be a number.")

    return number


def _round(number):
    return int(number.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def to_paise(rupees):
    return _round(Decimal(str(rupees)) * 100)


def paise_to_rupees(paise):
    return paise / 100


def format_money(paise):
    """12345 -> '123.45' (no symbol: the page or PDF adds it)."""
    return f"{paise / 100:,.2f}"


def format_quantity(quantity):
    return f"{quantity:g}"


def _clean_text(value, label, max_len):
    if value is None:
        return None

    if not isinstance(value, str):
        raise BillingError(f"{label} must be text.")

    text = re.sub(r"[ \t]+", " ", value).strip()

    if len(text) > max_len:
        raise BillingError(f"{label} is too long (at most {max_len} characters).")

    return text or None


def clean_buyer(buyer):
    """All three details are optional; an empty form is a walk-in sale."""
    if buyer is None:
        return {"name": None, "phone": None, "address": None}

    if not isinstance(buyer, dict):
        raise BillingError("Buyer details must be an object.")

    return {
        "name": _clean_text(buyer.get("name"), "Buyer name", 120),
        "phone": _clean_text(buyer.get("phone"), "Buyer phone", 20),
        "address": _clean_text(buyer.get("address"), "Buyer address", 300),
    }


def parse_line(raw, position):
    if not isinstance(raw, dict):
        raise BillingError(f"Line {position}: invalid.")

    item_id = raw.get("item_id")

    if isinstance(item_id, bool) or not isinstance(item_id, int) or item_id < 1:
        raise BillingError(f"Line {position}: pick a product.")

    quantity = _decimal(raw.get("quantity"), f"Line {position}: quantity")

    if not 0 < quantity <= MAX_QUANTITY:
        raise BillingError(f"Line {position}: quantity must be more than 0.")

    price = raw.get("unit_price")

    if price is not None:
        price = _decimal(price, f"Line {position}: price")

        if not 0 <= price <= MAX_UNIT_PRICE:
            raise BillingError(f"Line {position}: price is out of range.")

    discount_type = raw.get("discount_type") or None
    discount_value = raw.get("discount_value")

    if discount_type is None or discount_value in (None, "", 0, "0"):
        discount_type, discount_value = None, None
    else:
        if discount_type not in DISCOUNT_TYPES:
            raise BillingError(f"Line {position}: discount must be a percent or an amount.")

        discount_value = _decimal(discount_value, f"Line {position}: discount")

        if discount_value < 0:
            raise BillingError(f"Line {position}: discount can't be negative.")

        if discount_type == "percent" and discount_value > 100:
            raise BillingError(f"Line {position}: discount can't be more than 100%.")

    return {
        "item_id": item_id, "quantity": quantity, "unit_price": price,
        "discount_type": discount_type, "discount_value": discount_value,
    }


def price_line(parsed, unit_price_paise, position):
    """Line amounts in paise: gross, discount, net."""
    gross = _round(parsed["quantity"] * unit_price_paise)

    if parsed["discount_type"] == "percent":
        discount = _round(Decimal(gross) * parsed["discount_value"] / 100)
    elif parsed["discount_type"] == "amount":
        discount = _round(parsed["discount_value"] * 100)
    else:
        discount = 0

    if discount > gross:
        raise BillingError(f"Line {position}: the discount is more than the line total.")

    return gross, discount, gross - discount


def compute_totals(line_amounts, tax_rate):
    """line_amounts: [(gross, discount, net)]. Tax is on the discounted subtotal."""
    gross = sum(g for g, _, _ in line_amounts)
    discount = sum(d for _, d, _ in line_amounts)
    subtotal = gross - discount
    tax = _round(Decimal(subtotal) * Decimal(str(tax_rate)) / 100)

    return {
        "gross_paise": gross, "discount_paise": discount, "subtotal_paise": subtotal,
        "tax_rate": float(tax_rate), "tax_paise": tax, "total_paise": subtotal + tax,
    }


def _parse_tax_rate(tax_rate, default):
    if tax_rate in (None, ""):
        return Decimal(str(default or 0))

    rate = _decimal(tax_rate, "Tax rate")

    if not 0 <= rate <= 100:
        raise BillingError("Tax rate must be between 0 and 100.")

    return rate.quantize(Decimal("0.01"))


def _city_line(business):
    place = ", ".join(part for part in (business["city"], business["state"]) if part)

    return " ".join(part for part in (place, business["postal_code"]) if part) or None


def _summary(conn, bill_row):
    return {
        "bill_id": bill_row["id"],
        "bill_number": bill_row["bill_number"],
        "created_at": bill_row["created_at"],
        "gross": paise_to_rupees(bill_row["gross_paise"]),
        "discount": paise_to_rupees(bill_row["discount_paise"]),
        "subtotal": paise_to_rupees(bill_row["subtotal_paise"]),
        "tax_rate": bill_row["tax_rate"],
        "tax": paise_to_rupees(bill_row["tax_paise"]),
        "total": paise_to_rupees(bill_row["total_paise"]),
        "line_count": conn.execute(
            "SELECT COUNT(*) FROM bill_lines WHERE bill_id = ?", (bill_row["id"],)
        ).fetchone()[0],
    }


def finalize_sale(lines, tax_rate=None, buyer=None, request_id=None):
    """
    Creates the bill for the current business and records the sale, all or
    nothing.

    lines: [{item_id, quantity, unit_price?, discount_type?, discount_value?}].
    unit_price defaults to the item's sale price; without either the sale is
    refused. A sale that would take any item below zero stock is refused.
    request_id: a client-made id; sending the same one again returns the bill
    it already made instead of making a second (a double tap, a retry).

    The result describes the bill (number, totals) and deliberately does not
    echo the buyer back.
    """
    business_id = inventory_db.current_business_id()
    actor = inventory_db.current_actor()

    if not isinstance(lines, list) or not lines:
        raise BillingError("Add at least one product to the bill.")

    if len(lines) > MAX_LINES:
        raise BillingError(f"A bill can have at most {MAX_LINES} lines.")

    parsed = [parse_line(raw, i + 1) for i, raw in enumerate(lines)]
    buyer = clean_buyer(buyer)

    if request_id is not None and not REQUEST_ID_PATTERN.match(str(request_id)):
        raise BillingError("Invalid request id.")

    conn = inventory_db._connect()
    conn.isolation_level = None

    try:
        conn.execute("BEGIN IMMEDIATE")

        try:
            if request_id is not None:
                done = conn.execute(
                    "SELECT * FROM bills WHERE business_id = ? AND request_id = ?",
                    (business_id, request_id),
                ).fetchone()

                if done is not None:
                    conn.execute("COMMIT")
                    return {**_summary(conn, done), "already_created": True}

            seller = conn.execute(
                "SELECT * FROM businesses WHERE id = ?", (business_id,)
            ).fetchone()

            if seller is None or seller["status"] != "active":
                raise BillingError("This business isn't active, so it can't make bills.")

            if not business_module.profile_complete(seller):
                raise BillingError(
                    "Fill in the business name, address and phone first "
                    "(Business > Details). They are printed on every bill."
                )

            rate = _parse_tax_rate(tax_rate, seller["default_tax_rate"])

            # Items are looked up by id AND business: another business's id
            # is simply "not found".
            rows = {}

            for position, line in enumerate(parsed, start=1):
                if line["item_id"] not in rows:
                    row = conn.execute(
                        "SELECT * FROM items WHERE id = ? AND business_id = ?",
                        (line["item_id"], business_id),
                    ).fetchone()

                    if row is None:
                        raise BillingError(f"Line {position}: that product isn't in your inventory.")

                    rows[line["item_id"]] = dict(row)

            wanted = {}

            for line in parsed:
                wanted[line["item_id"]] = wanted.get(line["item_id"], 0) + line["quantity"]

            for item_id, quantity in wanted.items():
                row = rows[item_id]

                if Decimal(str(row["current_quantity"])) < quantity:
                    raise BillingError(
                        f"Only {format_quantity(row['current_quantity'])} {row['unit']} of "
                        f"'{row['name']}' in stock; can't sell {format_quantity(float(quantity))}."
                    )

            priced = []

            for position, line in enumerate(parsed, start=1):
                row = rows[line["item_id"]]

                if line["unit_price"] is not None:
                    unit_price_paise = _round(line["unit_price"] * 100)
                elif row["sale_price"] is not None:
                    unit_price_paise = to_paise(row["sale_price"])
                else:
                    raise BillingError(
                        f"Line {position}: '{row['name']}' has no sale price. Enter the price."
                    )

                priced.append((unit_price_paise, *price_line(line, unit_price_paise, position)))

            totals = compute_totals([p[1:] for p in priced], rate)

            conn.execute(
                "INSERT OR IGNORE INTO bill_sequences (business_id, last_number) VALUES (?, 0)",
                (business_id,),
            )
            conn.execute(
                "UPDATE bill_sequences SET last_number = last_number + 1 WHERE business_id = ?",
                (business_id,),
            )
            seq = conn.execute(
                "SELECT last_number FROM bill_sequences WHERE business_id = ?", (business_id,)
            ).fetchone()[0]
            bill_number = f"{seller['bill_prefix']}-{seq:05d}"
            created_at = inventory_db._now()

            cursor = conn.execute(
                "INSERT INTO bills (business_id, seq, bill_number, request_id, created_at, created_by, "
                "seller_name, seller_street, seller_city_line, seller_phone, seller_email, "
                "seller_gstin, seller_pan, "
                "buyer_name, buyer_phone, buyer_address, currency, gross_paise, discount_paise, "
                "subtotal_paise, tax_rate, tax_paise, total_paise, terms) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'INR', ?, ?, ?, ?, ?, ?, ?)",
                (
                    business_id, seq, bill_number, request_id, created_at, actor,
                    seller["name"], seller["street"], _city_line(seller), seller["phone"],
                    seller["email"], seller["gstin"], seller["pan"], buyer["name"], buyer["phone"], buyer["address"],
                    totals["gross_paise"], totals["discount_paise"], totals["subtotal_paise"],
                    totals["tax_rate"], totals["tax_paise"], totals["total_paise"], seller["terms"],
                ),
            )
            bill_id = cursor.lastrowid

            for line_no, (line, (unit_price_paise, gross, discount, net)) in enumerate(
                zip(parsed, priced), start=1
            ):
                row = rows[line["item_id"]]
                quantity = float(line["quantity"])

                # One ledger entry per line; the price recorded is what the
                # customer actually paid per unit (after the line discount,
                # before tax), so the sales report adds up to revenue.
                new_quantity, ledger_id = inventory_db._apply_transaction(
                    conn, row, -quantity, "sale",
                    round(net / 100 / quantity, 4), f"Bill {bill_number}", created_at,
                    bill_id=bill_id,
                )
                row["current_quantity"] = new_quantity

                conn.execute(
                    "INSERT INTO bill_lines (bill_id, line_no, item_id, item_name, unit, quantity, "
                    "unit_price_paise, discount_type, discount_value, discount_paise, amount_paise, "
                    "ledger_transaction_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        bill_id, line_no, row["id"], row["name"], row["unit"], quantity,
                        unit_price_paise, line["discount_type"],
                        float(line["discount_value"]) if line["discount_value"] is not None else None,
                        discount, net, ledger_id,
                    ),
                )

            bill_row = conn.execute("SELECT * FROM bills WHERE id = ?", (bill_id,)).fetchone()
            result = {**_summary(conn, bill_row), "already_created": False}
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()

    return result


def _bill_dict(row, line_rows):
    lines = [
        {
            "line_no": line["line_no"],
            "item_id": line["item_id"],
            "item_name": line["item_name"],
            "unit": line["unit"],
            "quantity": line["quantity"],
            "unit_price_paise": line["unit_price_paise"],
            "discount_type": line["discount_type"],
            "discount_value": line["discount_value"],
            "discount_paise": line["discount_paise"],
            "amount_paise": line["amount_paise"],
        }
        for line in line_rows
    ]

    return {
        "id": row["id"],
        "bill_number": row["bill_number"],
        "created_at": row["created_at"],
        "created_by": row["created_by"],
        "currency": row["currency"],
        "seller": {
            "name": row["seller_name"], "street": row["seller_street"],
            "city_line": row["seller_city_line"], "phone": row["seller_phone"],
            "email": row["seller_email"],
            "gstin": row["seller_gstin"], "pan": row["seller_pan"],
        },
        "buyer": {
            "name": row["buyer_name"], "phone": row["buyer_phone"], "address": row["buyer_address"],
        },
        "lines": lines,
        "gross_paise": row["gross_paise"],
        "discount_paise": row["discount_paise"],
        "subtotal_paise": row["subtotal_paise"],
        "tax_rate": row["tax_rate"],
        "tax_paise": row["tax_paise"],
        "total_paise": row["total_paise"],
        "terms": row["terms"],
    }


def get_bill(bill_id):
    """One bill of the CURRENT business, or None -- the same answer for a
    bill that doesn't exist and one that belongs to someone else."""
    with inventory_db._connect() as conn:
        row = conn.execute(
            "SELECT * FROM bills WHERE id = ? AND business_id = ?",
            (bill_id, inventory_db.current_business_id()),
        ).fetchone()

        if row is None:
            return None

        lines = conn.execute(
            "SELECT * FROM bill_lines WHERE bill_id = ? ORDER BY line_no", (row["id"],)
        ).fetchall()

    return _bill_dict(row, lines)


def list_bills(limit=50, offset=0):
    limit = max(1, min(int(limit), 200))

    with inventory_db._connect() as conn:
        rows = conn.execute(
            "SELECT id, bill_number, created_at, created_by, buyer_name, total_paise "
            "FROM bills WHERE business_id = ? ORDER BY seq DESC LIMIT ? OFFSET ?",
            (inventory_db.current_business_id(), limit, max(0, int(offset))),
        ).fetchall()

    return [
        {
            "id": row["id"], "bill_number": row["bill_number"], "created_at": row["created_at"],
            "created_by": row["created_by"], "buyer_name": row["buyer_name"],
            "total": paise_to_rupees(row["total_paise"]),
        }
        for row in rows
    ]
