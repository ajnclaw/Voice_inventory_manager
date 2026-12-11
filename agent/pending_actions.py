# pending_actions.py
#
# Nothing the chat agent does changes the inventory until the person says yes.
# When the model calls a tool that would change something, the responder calls
# propose() instead of running it: that checks the request and works out what
# would happen. The server stores the result here and the web UI shows it as a
# Confirm / Cancel card; only POST /actions/confirm then runs it.
#
# The proposal is kept on the server rather than sent back by the browser, so
# what runs is what was shown, and a double tap or a retried request can't
# record the same sale twice. Kept in memory only: after a restart an
# unanswered card has expired, and nothing was changed.

import inspect
import math
import secrets
import threading
import time

from . import inventory_db
from .approval import ApprovalPolicy
from .tools import TOOL_FUNCTIONS

EXPIRE_SECONDS = 30 * 60

LABELS = {
    "record_sale": "Sale",
    "record_restock": "Restock",
    "adjust_stock": "Stock correction",
    "set_price": "Price change",
    "set_category": "Category change",
    "rename_item": "Rename",
}


class PendingError(ValueError):
    """The card can't be confirmed any more. Nothing was changed."""


def needs_confirmation(tool_name):
    """Everything that isn't known to be read-only."""
    return tool_name not in ApprovalPolicy.AUTO_APPROVED_TOOLS


def number(value, label, minimum=0, above=False):
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a number.")
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be a number.")
    if not math.isfinite(result) or result < minimum or (above and result == minimum):
        raise ValueError(f"{label} must be {'more than' if above else 'at least'} {minimum}.")
    return int(result) if result.is_integer() else result


def plain(value):
    """12.0 -> "12", 2.50 -> "2.5"."""
    return f"{value:,.2f}".rstrip("0").rstrip(".") if isinstance(value, float) else f"{value:,}"


def propose(tool_name, arguments, earlier=()):
    """
    What this tool call would do, or ValueError (shown to the model) if it
    can't be done. `earlier` is what this same turn has already proposed, so
    two sales of one item are checked against its stock together.
    """
    if tool_name not in LABELS:
        raise ValueError(f"Tool not found: {tool_name}")

    try:
        inspect.signature(TOOL_FUNCTIONS[tool_name]).bind(**arguments)
    except TypeError as exc:
        raise ValueError(str(exc))

    arguments = dict(arguments)
    item = inventory_db.check_stock(arguments["item"], recent_transactions=0)

    before = item["current_quantity"]
    for action in earlier:
        if action["item_id"] == item["id"] and action["stock_after"] is not None:
            before = action["stock_after"]

    before = number(before, "Stock", minimum=-math.inf)
    action = {
        "tool": tool_name, "label": LABELS[tool_name], "item": item["name"], "item_id": item["id"],
        "unit": item["unit"], "quantity": None, "unit_price": None, "price_source": None,
        "stock_before": None, "stock_after": None, "detail": None,
    }

    if tool_name in ("record_sale", "record_restock"):
        quantity = arguments["quantity"] = number(arguments["quantity"], "Quantity", above=True)
        selling = tool_name == "record_sale"

        if selling and quantity > before:
            raise ValueError(
                f"Only {plain(before)} {item['unit']} of '{item['name']}' in stock -- can't sell {plain(quantity)}."
            )

        key = "unit_price" if selling else "unit_cost"
        price, source = arguments.get(key), "given"

        if price is None and selling and item["sale_price"] is not None:
            price, source = item["sale_price"], "saved"

        if price is not None:
            price = arguments[key] = number(price, "Price")
            action.update(unit_price=price, price_source=source)

        action.update(
            quantity=quantity, stock_before=before,
            stock_after=before - quantity if selling else before + quantity,
        )
    elif tool_name == "adjust_stock":
        if not str(arguments["reason"] or "").strip():
            raise ValueError("adjust_stock requires a reason.")
        target = arguments["new_quantity"] = number(arguments["new_quantity"], "Stock count")
        action.update(stock_before=before, stock_after=target, detail=f"Reason: {arguments['reason']}")
    elif tool_name == "set_price":
        parts = []
        for key, label in (("cost_price", "Cost price"), ("sale_price", "Sale price")):
            if arguments.get(key) is not None:
                arguments[key] = number(arguments[key], label)
                old = "not set" if item[key] is None else f"Rs {plain(item[key])}"
                parts.append(f"{label}: {old} → Rs {plain(arguments[key])}")
        if not parts:
            raise ValueError("Give at least one of cost_price or sale_price to update.")
        action["detail"] = ", ".join(parts)
    elif tool_name == "set_category":
        action["detail"] = f"Category: {item['category'] or 'none'} → {arguments['category']}"
    else:
        if not str(arguments["new_name"] or "").strip():
            raise ValueError("New name can't be empty.")
        action["detail"] = f"New name: {arguments['new_name']}"

    action["arguments"] = arguments
    return action


def describe(action):
    """One spoken-style sentence, for the chat reply (which is read aloud)."""
    name = action["item"]

    if action["quantity"] is not None:
        text = f"{plain(action['quantity'])} {name} {'ki sale' if action['tool'] == 'record_sale' else 'ka restock'}"
        if action["unit_price"] is not None:
            total = round(action["quantity"] * action["unit_price"], 2)
            saved = "saved sale price " if action["price_source"] == "saved" else ""
            text += f", {saved}Rs {plain(action['unit_price'])} each, total Rs {plain(total)}"
        elif action["tool"] == "record_sale":
            text += ", price set nahi hai to revenue mein nahi judega"
        return text + f". Stock {plain(action['stock_before'])} se {plain(action['stock_after'])} ho jayega."

    if action["tool"] == "adjust_stock":
        return f"{name} ka stock {plain(action['stock_before'])} se {plain(action['stock_after'])} karna hai."

    return f"{name}: {action['detail'].replace('→', 'se')}."


def confirmation_reply(actions):
    return "Confirm kar lo: " + " ".join(describe(a) for a in actions) + " Haan ya nahi?"


# ---------------------------------------------------------------------------
# Waiting for an answer
# ---------------------------------------------------------------------------

_entries = {}
_entries_lock = threading.Lock()


def store(user, business_id, actions):
    now = time.time()
    pending_id = secrets.token_urlsafe(16)

    with _entries_lock:
        for key in [k for k, e in _entries.items() if now - e["created"] > EXPIRE_SECONDS]:
            del _entries[key]

        _entries[pending_id] = {
            "user": user, "business_id": business_id, "actions": actions, "created": now,
            "cancelled": False, "result": None, "lock": threading.Lock(),
        }

    # What the browser needs to draw the card; the arguments stay here.
    return {
        "id": pending_id,
        "actions": [{k: v for k, v in a.items() if k not in ("arguments", "asked", "item_id")} for a in actions],
    }


def _find(pending_id, user, business_id):
    with _entries_lock:
        entry = _entries.get(pending_id) if isinstance(pending_id, str) else None

    if (
        entry is None
        or (entry["user"], entry["business_id"]) != (user, business_id)
        or time.time() - entry["created"] > EXPIRE_SECONDS
    ):
        raise PendingError("This has expired and nothing was changed. Please say it again.")

    return entry


def cancel(pending_id, user, business_id):
    entry = _find(pending_id, user, business_id)

    with entry["lock"]:
        if entry["result"] is not None:
            raise PendingError("This was already confirmed, so it can't be cancelled.")
        entry["cancelled"] = True


def confirm(pending_id, user, business_id, execute, prices=None):
    """
    Runs what was proposed, through execute(tool_name, arguments). Confirming
    the same card again returns the first answer and changes nothing.
    `prices` maps a sale's position on the card to the price the person typed
    there. Returns (results, newly_run).
    """
    entry = _find(pending_id, user, business_id)

    with entry["lock"]:
        if entry["result"] is not None:
            return entry["result"], False

        if entry["cancelled"]:
            raise PendingError("This was cancelled, so nothing was changed.")

        if prices is not None and not isinstance(prices, dict):
            raise PendingError("Invalid prices.")

        # All prices are checked before anything at all runs.
        typed = {}
        for position, action in enumerate(entry["actions"]):
            price = (prices or {}).get(str(position))
            if price is not None and action["tool"] == "record_sale":
                try:
                    typed[position] = number(price, "Price")
                except ValueError as exc:
                    raise PendingError(str(exc))

        results = []

        for position, action in enumerate(entry["actions"]):
            arguments = dict(action["arguments"])
            if position in typed:
                arguments["unit_price"] = typed[position]

            results.append({
                "label": action["label"], "item": action["item"], "item_id": action["item_id"],
                **_run(action, arguments, execute),
            })

        entry["result"] = results
        return results, True


def _run(action, arguments, execute):
    if action["tool"] == "adjust_stock":
        # A correction sets an exact count, so it must not wipe out a sale
        # made between showing the card and confirming it.
        try:
            now = inventory_db.check_stock(action["item"], recent_transactions=0)["current_quantity"]
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        if now != action["stock_before"]:
            return {"ok": False, "error": f"Stock has changed to {plain(now)} since. Please check and say it again."}

    result = execute(action["tool"], arguments)
    return {"ok": bool(result.get("success")), "error": result.get("error")}
