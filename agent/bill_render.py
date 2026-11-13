# bill_render.py
#
# A finished bill (billing.get_bill) as a print-friendly HTML page and as a
# PDF, both laid out like the invoice template the owner chose: purple bands
# top and bottom, a large INVOICE title, the seller block top-left, BILL TO,
# invoice number / date on the right, a lilac table header with striped rows,
# SUBTOTAL / TAX RATE / TOTAL TAX / TOTAL, TERMS, and a thank-you line.
#
# The PDF is drawn with PyMuPDF (already a dependency, no extra install) using
# its built-in Times fonts, which have no rupee sign or non-Latin letters, so
# the PDF writes "Rs." and replaces characters it cannot draw. The HTML page
# uses the real ₹ and shows every script as typed.

import html
from datetime import datetime, timezone

from . import config
from .billing import format_money, format_quantity

PURPLE = "#92278f"
LILAC = "#f1cdef"
STRIPE = "#f2f2f2"

DEFAULT_ROWS = 8  # the template shows eight striped rows even when empty


def _timezone():
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(config.ADMIN_TIMEZONE)
    except Exception:
        return timezone.utc


def format_date(iso):
    """DD/MM/YYYY in the shop's timezone."""
    when = datetime.fromisoformat(iso)

    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)

    return when.astimezone(_timezone()).strftime("%d/%m/%Y")


def _discount_text(line):
    if not line["discount_paise"]:
        return ""

    if line["discount_type"] == "percent":
        return f"{line['discount_value']:g}%"

    return format_money(line["discount_paise"])


def _has_discounts(bill):
    return any(line["discount_paise"] for line in bill["lines"])


def _seller_lines(bill):
    seller = bill["seller"]

    gstin, pan = seller.get("gstin"), seller.get("pan")

    # Nothing is printed for a detail the business doesn't have: no label,
    # no blank line.
    return [
        line for line in (
            seller["street"], seller["city_line"], seller["phone"], seller["email"],
            f"GSTIN: {gstin}" if gstin else None,
            f"PAN: {pan}" if pan else None,
        ) if line
    ]


def _buyer_lines(bill):
    buyer = bill["buyer"]

    return [line for line in (buyer["name"], buyer["phone"], buyer["address"]) if line]


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------

def _e(value):
    return html.escape(str(value), quote=True)


def render_html(bill, pdf_url=None):
    seller = bill["seller"]
    date = format_date(bill["created_at"])
    show_discount = _has_discounts(bill)
    cols = 5 if show_discount else 4

    rows = []

    for index, line in enumerate(bill["lines"]):
        cells = [
            f'<td class="desc">{_e(line["item_name"])}</td>',
            f'<td class="num">{_e(format_quantity(line["quantity"]))}</td>',
            f'<td class="num">₹{format_money(line["unit_price_paise"])}</td>',
        ]

        if show_discount:
            discount = _discount_text(line)
            cells.append(f'<td class="num">{_e("-" + discount) if discount else ""}</td>')

        cells.append(f'<td class="num">₹{format_money(line["amount_paise"])}</td>')
        rows.append(f'<tr class="{"stripe" if index % 2 else ""}">{"".join(cells)}</tr>')

    for index in range(len(bill["lines"]), DEFAULT_ROWS):
        rows.append(
            f'<tr class="{"stripe" if index % 2 else ""} blank">'
            + "<td>&nbsp;</td>" * cols + "</tr>"
        )

    totals = [("SUBTOTAL", f"₹{format_money(bill['gross_paise'])}")]

    if bill["discount_paise"]:
        totals.append(("DISCOUNT", f"-₹{format_money(bill['discount_paise'])}"))

    totals += [
        ("TAX RATE", f"{bill['tax_rate']:g}%"),
        ("TOTAL TAX", f"₹{format_money(bill['tax_paise'])}"),
    ]
    totals_html = "".join(
        f'<div class="trow"><span>{label}</span><span>{value}</span></div>' for label, value in totals
    )

    seller_html = "".join(f"<div>{_e(line)}</div>" for line in _seller_lines(bill))
    buyer_html = "".join(f"<div>{_e(line)}</div>" for line in _buyer_lines(bill)) or '<div class="muted">Walk-in customer</div>'
    terms_html = (
        f'<div class="terms"><b>TERMS</b><div class="terms-text">{_e(bill["terms"])}</div></div>'
        if bill["terms"] else ""
    )
    pdf_link = f'<a class="btn" href="{_e(pdf_url)}">Download PDF</a>' if pdf_url else ""
    columns = ["DESCRIPTION", "QTY", "PRICE"] + (["DISCOUNT"] if show_discount else []) + ["AMOUNT"]
    head = "".join(
        f'<th class="{"desc" if i == 0 else "num"}">{name}</th>' for i, name in enumerate(columns)
    )

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Invoice {_e(bill["bill_number"])}</title>
<style>
  :root {{ --purple: {PURPLE}; --lilac: {LILAC}; --stripe: {STRIPE}; --ink: #1c1c1c; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; background: #e9e6ea; color: var(--ink);
         font-family: "Cambria", "Georgia", "Times New Roman", serif; }}
  .toolbar {{ display: flex; gap: 8px; justify-content: center; padding: 12px 16px; flex-wrap: wrap; }}
  .btn {{ border: 1px solid var(--purple); background: #fff; color: var(--purple); border-radius: 6px;
         padding: 8px 14px; font: 600 14px system-ui, sans-serif; text-decoration: none; cursor: pointer; }}
  .sheet {{ position: relative; width: 100%; max-width: 210mm; min-height: 297mm; margin: 0 auto 24px;
           background: #fff; padding: 56px 8% 64px; overflow: hidden; }}
  .band {{ position: absolute; left: 0; right: 0; height: 22px; background: var(--purple); }}
  .band::after {{ content: ""; position: absolute; top: 0; bottom: 0; right: 0; width: 24%;
                 background: #000; clip-path: polygon(22% 0, 100% 0, 100% 100%, 0 100%); }}
  .band.top {{ top: 0; }}
  .band.bottom {{ bottom: 0; }}
  .band.bottom::after {{ right: auto; left: 0; clip-path: polygon(0 0, 100% 0, 78% 100%, 0 100%); }}
  .head {{ display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; }}
  .seller b {{ font-size: 16px; }}
  .seller div, .billto div {{ font-size: 12.5px; line-height: 1.5; }}
  h1 {{ margin: 0; font-size: clamp(34px, 9vw, 58px); letter-spacing: 1px; line-height: 1; }}
  .meta {{ display: flex; justify-content: space-between; gap: 16px; margin-top: 22px; }}
  .billto h3 {{ margin: 0 0 4px; font-size: 13px; letter-spacing: .5px; }}
  .facts {{ display: grid; grid-template-columns: auto auto; gap: 2px 12px; font-size: 12.5px; align-content: start; }}
  .facts b {{ text-align: right; letter-spacing: .5px; }}
  .muted {{ color: #777; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 28px; font-size: 12.5px; }}
  th {{ background: var(--lilac); padding: 7px 8px; font-size: 12.5px; letter-spacing: .5px; }}
  td {{ padding: 6px 8px; height: 26px; }}
  .desc {{ text-align: left; }}
  .num {{ text-align: right; white-space: nowrap; font-variant-numeric: tabular-nums; }}
  tr.stripe td {{ background: var(--stripe); }}
  .totals {{ width: 62%; margin: 14px 0 0 auto; font-size: 12.5px; }}
  .trow {{ display: flex; justify-content: space-between; padding: 5px 8px; }}
  .trow span:first-child {{ font-weight: 700; letter-spacing: .5px; width: 55%; text-align: right; }}
  .trow.total {{ background: var(--lilac); font-size: 15px; font-weight: 700; margin-top: 6px; }}
  .trow.total span:first-child {{ width: 55%; }}
  .terms {{ margin-top: 38px; font-size: 12.5px; }}
  .terms b {{ color: #555; letter-spacing: .5px; }}
  .terms-text {{ white-space: pre-wrap; margin-top: 4px; }}
  .thanks {{ margin-top: 36px; text-align: right; font-weight: 700; font-size: 12.5px; }}
  .tag {{ margin-top: 10px; text-align: right; font-size: 10.5px; color: #888; }}
  @media (max-width: 560px) {{
    .sheet {{ padding: 44px 12px 56px; min-height: 0; }}
    .seller div, .billto div, .facts {{ font-size: 11.5px; }}
    table {{ font-size: 11px; }}
    th {{ font-size: 10px; padding: 6px 3px; letter-spacing: 0; }}
    td {{ padding: 5px 3px; height: 24px; }}
    td.desc {{ overflow-wrap: anywhere; }}
    .totals {{ width: 100%; }}
  }}
  @page {{ size: A4; margin: 0; }}
  @media print {{
    body {{ background: #fff; }}
    .toolbar {{ display: none; }}
    .sheet {{ margin: 0; max-width: none; width: 210mm; min-height: 297mm; padding: 56px 17mm 64px;
             -webkit-print-color-adjust: exact; print-color-adjust: exact; }}
  }}
</style></head><body>
<div class="toolbar">
  <button class="btn" type="button" onclick="window.print()">Print</button>
  {pdf_link}
</div>
<div class="sheet">
  <div class="band top"></div>
  <div class="head">
    <div class="seller"><b>{_e(seller["name"])}</b>{seller_html}</div>
    <h1>INVOICE</h1>
  </div>
  <div class="meta">
    <div class="billto"><h3>BILL TO</h3>{buyer_html}</div>
    <div class="facts">
      <b>INVOICE NO.</b><span>{_e(bill["bill_number"])}</span>
      <b>DATE</b><span>{date}</span>
      <b>DUE DATE</b><span>{date}</span>
    </div>
  </div>
  <table><thead><tr>{head}</tr></thead><tbody>{"".join(rows)}</tbody></table>
  <div class="totals">
    {totals_html}
    <div class="trow total"><span>TOTAL</span><span>₹{format_money(bill["total_paise"])}</span></div>
  </div>
  {terms_html}
  <div class="thanks">Thank you for your business!</div>
  <div class="band bottom"></div>
</div>
</body></html>"""


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------

PAGE_W, PAGE_H = 595.28, 841.89
MARGIN = 30
ROW_H = 22
FIRST_TABLE_TOP = 292
CONT_TABLE_TOP = 64
BOTTOM_LIMIT = 770

_PUNCTUATION = {
    "‘": "'", "’": "'", "“": '"', "”": '"', "–": "-",
    "—": "-", "…": "...", "₹": "Rs.", " ": " ",
}


def pdf_safe(text):
    """Only what the built-in Times font can draw: anything else becomes '?'."""
    out = []

    for char in str(text):
        char = _PUNCTUATION.get(char, char)
        out.append(char if all(ord(c) < 256 for c in char) else "?")

    return "".join(out)


def _rgb(hex_color):
    return tuple(int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5))


def render_pdf(bill):
    import pymupdf

    purple, lilac, stripe = _rgb(PURPLE), _rgb(LILAC), _rgb(STRIPE)
    black = (0, 0, 0)
    ink = (0.11, 0.11, 0.11)
    regular, bold = "tiro", "tibo"

    doc = pymupdf.open()
    state = {"page": None}

    def length(text, font, size):
        return pymupdf.get_text_length(text, fontname=font, fontsize=size)

    def text(x, y, value, size=9, font=regular, color=ink, align="left"):
        value = pdf_safe(value)

        if align == "right":
            x -= length(value, font, size)
        elif align == "center":
            x -= length(value, font, size) / 2

        state["page"].insert_text((x, y), value, fontsize=size, fontname=font, color=color)

    def new_page():
        page = doc.new_page(width=PAGE_W, height=PAGE_H)
        state["page"] = page
        # Bands: purple bar with a black slanted block, mirrored at the foot.
        page.draw_rect(pymupdf.Rect(0, 0, PAGE_W, 22), color=None, fill=purple)
        page.draw_polyline(
            [(PAGE_W * 0.72, 0), (PAGE_W, 0), (PAGE_W, 22), (PAGE_W * 0.72 - 22, 22)],
            color=None, fill=black, closePath=True,
        )
        page.draw_rect(pymupdf.Rect(0, PAGE_H - 22, PAGE_W, PAGE_H), color=None, fill=purple)
        page.draw_polyline(
            [(0, PAGE_H - 22), (PAGE_W * 0.28 + 22, PAGE_H - 22), (PAGE_W * 0.28, PAGE_H), (0, PAGE_H)],
            color=None, fill=black, closePath=True,
        )
        return page

    show_discount = _has_discounts(bill)
    right = PAGE_W - MARGIN

    if show_discount:
        qty_x, price_x, disc_x, amount_x = 262, 350, 450, right - 8
    else:
        qty_x, price_x, disc_x, amount_x = 290, 420, None, right - 8

    def table_header(top):
        state["page"].draw_rect(pymupdf.Rect(MARGIN - 8, top, right + 8, top + ROW_H), color=None, fill=lilac)
        base = top + 15
        text(MARGIN, base, "DESCRIPTION", 9.5, bold)
        text(qty_x, base, "QTY", 9.5, bold, align="right")
        text(price_x, base, "PRICE", 9.5, bold, align="right")

        if disc_x:
            text(disc_x, base, "DISCOUNT", 9.5, bold, align="right")

        text(amount_x, base, "AMOUNT", 9.5, bold, align="right")

        return top + ROW_H

    page = new_page()

    # ---- seller block, title, bill to, numbers --------------------------
    seller = bill["seller"]
    text(MARGIN, 66, seller["name"], 12.5, bold)
    y = 80

    for line in _seller_lines(bill):
        text(MARGIN, y, line, 9)
        y += 12

    text(right, 108, "INVOICE", 46, bold, align="right")

    text(MARGIN, 168, "BILL TO", 10.5, bold)
    y = 182
    buyer_lines = _buyer_lines(bill) or ["Walk-in customer"]

    for line in buyer_lines:
        page.insert_textbox(
            pymupdf.Rect(MARGIN, y - 9, 300, y + 26), pdf_safe(line),
            fontsize=9, fontname=regular, color=ink,
        )
        y += 13 if len(line) < 55 else 24

    date = format_date(bill["created_at"])
    label_x, value_x = 452, 462

    for i, (label, value) in enumerate(
        [("INVOICE NO.", bill["bill_number"]), ("DATE", date), ("DUE DATE", date)]
    ):
        text(label_x, 184 + i * 14, label, 9.5, bold, align="right")
        text(value_x, 184 + i * 14, value, 9.5)

    # ---- table ----------------------------------------------------------
    y = table_header(FIRST_TABLE_TOP)
    row_index = 0
    total_rows = max(len(bill["lines"]), DEFAULT_ROWS)

    for position in range(total_rows):
        if y + ROW_H > BOTTOM_LIMIT:
            page = new_page()
            y = table_header(CONT_TABLE_TOP)
            row_index = 0

        if row_index % 2:
            state["page"].draw_rect(
                pymupdf.Rect(MARGIN - 8, y, right + 8, y + ROW_H), color=None, fill=stripe
            )

        if position < len(bill["lines"]):
            line = bill["lines"][position]
            base = y + 15
            full_name = pdf_safe(line["item_name"])
            room = qty_x - MARGIN - 56
            name = full_name

            while length(name, regular, 9) > room and len(name) > 4:
                name = name[:-1]

            if name != full_name:
                name = name.rstrip() + "..."

            text(MARGIN, base, name, 9)
            text(qty_x, base, format_quantity(line["quantity"]), 9, align="right")
            text(price_x, base, "Rs." + format_money(line["unit_price_paise"]), 9, align="right")

            if disc_x:
                discount = _discount_text(line)
                text(disc_x, base, ("-" + discount) if discount else "", 9, align="right")

            text(amount_x, base, "Rs." + format_money(line["amount_paise"]), 9, align="right")

        y += ROW_H
        row_index += 1

    # ---- totals, terms, thanks ------------------------------------------
    totals = [("SUBTOTAL", "Rs." + format_money(bill["gross_paise"]))]

    if bill["discount_paise"]:
        totals.append(("DISCOUNT", "-Rs." + format_money(bill["discount_paise"])))

    totals += [
        ("TAX RATE", f"{bill['tax_rate']:g}%"),
        ("TOTAL TAX", "Rs." + format_money(bill["tax_paise"])),
    ]

    terms_lines = []

    if bill["terms"]:
        for paragraph in str(bill["terms"]).splitlines():
            words, current = paragraph.split(), ""

            for word in words:
                candidate = f"{current} {word}".strip()

                if length(pdf_safe(candidate), regular, 9) > right - MARGIN:
                    terms_lines.append(current)
                    current = word
                else:
                    current = candidate

            terms_lines.append(current)

    needed = 14 + len(totals) * 17 + 34 + 40 + 12 * len(terms_lines) + 30

    if y + needed > BOTTOM_LIMIT + 30:
        new_page()
        y = CONT_TABLE_TOP

    y += 14

    for label, value in totals:
        text(430, y + 11, label, 9.5, bold, align="right")
        text(amount_x, y + 11, value, 9.5, align="right")
        y += 17

    y += 4
    state["page"].draw_rect(pymupdf.Rect(300, y, right + 8, y + 24), color=None, fill=lilac)
    text(430, y + 16, "TOTAL", 11, bold, align="right")
    text(amount_x, y + 16, "Rs." + format_money(bill["total_paise"]), 11.5, bold, align="right")
    y += 24 + 34

    if terms_lines:
        text(MARGIN, y, "TERMS", 9.5, bold, color=(0.33, 0.33, 0.33))
        y += 14

        for line in terms_lines:
            text(MARGIN, y, line, 9)
            y += 12

    text(right, max(y + 26, PAGE_H - 54), "Thank you for your business!", 9.5, bold, align="right")

    if len(doc) > 1:
        for number, pdf_page in enumerate(doc, start=1):
            pdf_page.insert_text(
                (PAGE_W / 2 - 24, PAGE_H - 32), f"Page {number} of {len(doc)}",
                fontsize=8, fontname=regular, color=(1, 1, 1),
            )

    doc.set_metadata({"title": f"Invoice {bill['bill_number']}", "producer": "Shop inventory assistant"})
    data = doc.tobytes(deflate=True)
    doc.close()

    return data
