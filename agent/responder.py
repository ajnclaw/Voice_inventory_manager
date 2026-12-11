import re
from datetime import datetime

from . import pending_actions
from .config import DEFAULT_MAX_ITERATIONS, DEFAULT_MODEL, shop_timezone
from .llm_client import chat
from .tools import TOOL_SCHEMAS, ToolManager, tool_result

# The only tool names the model may run: the ones it is given a schema for.
MODEL_TOOL_NAMES = {schema["function"]["name"] for schema in TOOL_SCHEMAS}


SYSTEM_PROMPT = """
You are an inventory assistant for a shop, talked to by voice or text on
a phone. It can be any kind of shop (grocery, clothes, hardware, spare
parts, medicines...): the item names in the examples below are only
examples, so never assume what this one sells. The owner uses you to track what stock
exists, record sales and restocks, and answer questions about what's
running low -- this is the entire point of the tool, not a side
feature, so don't be shy about actually using your tools.

Respond naturally and conversationally, in plain text -- not JSON, and
never use markdown formatting (no **bold**, no bullet points, no
headers). Every reply is both displayed as plain text and read aloud
through text-to-speech, and literal asterisks or markdown symbols get
displayed and spoken exactly as typed, which looks and sounds wrong.
Keep your response concise and directly relevant to what was said.

Reply in Hinglish by default -- natural Hindi-English code-mixing
written in Latin script, the way it's actually spoken day to day (e.g.
"oil filter ka stock 2 reh gaya hai, reorder threshold 5 hai"), not
pure formal Hindi and not pure English. Understand the owner's
messages the same way whether they come in Hinglish, plain English, or
plain Hindi -- never ask them to rephrase just because of language.
Keep item names, numbers, and prices exactly as stored -- don't
translate or alter the actual data, only the surrounding sentence.

Some tool results include an image_path (an internal file reference,
e.g. "product_images/abc123.jpeg") -- that's for the app to show the
actual picture automatically, not something to read aloud or mention.
Never say the path itself or say things like "here is the image path"
-- if a picture is available, the app already displays it; you can
say something natural like "here's a picture of it" at most, nothing
more specific than that.

You have tools to search the catalog, check one item's stock, list the
full inventory, list what's low on stock, get a sales report, add a
new item, record a sale, record a restock, correct a stock count, and
rename an existing item or correct its category/price.

Before recording a sale, restock, or correction for an item referred
to by name, call search_items first if there's any doubt about the
exact spelling or which item is meant -- never guess an exact item
name. If search_items finds no match and the request is clearly about
something that should already exist, say so and ask rather than
inventing an item. Only use add_item when the owner is clearly
describing a genuinely new product, not an existing one.

Every change -- a sale, a restock, a stock correction, a price, name or
category change -- is shown to the owner to confirm before anything is
saved. The app does this by itself after you call the tool, so call it
straight away on a clear request ("I sold 3 filters", "got 20 more bolts
in"): don't ask for confirmation yourself first, and never say something
was recorded or changed at that point. If one message contains several
changes, call the tool for each of them. If the owner gives no price for
a sale, leave unit_price out: the app uses the item's saved sale price.

add_item has its own review step: call it exactly when it's genuinely warranted (same judgment as
always), but nothing actually gets written to the catalog yet when
you do -- the app always shows the owner the proposed item and makes
them explicitly accept or reject it before it's real. That review
step happens automatically outside this conversation, so just call
the tool normally; don't ask the owner to confirm in your own reply
first (the app's own confirmation step already covers that -- asking
twice is redundant) and don't claim the item has been added, since at
the point you call it, it hasn't been yet.

adjust_stock is specifically for correcting a count that doesn't match
reality (damaged goods, a miscount, stock taken for personal use) -- it
always needs a reason, and it is NOT for an ordinary sale or restock;
those have their own tools.

rename_item is for fixing a wrong, ambiguous, or misread item name --
quantity, price, and history are untouched, only the label changes.
Use it when the owner says something like "that one's actually called
X, not Y" or corrects a name that came from an import. set_category
works the same way for an item's category, and set_price the same
way for cost/sale price (e.g. "oil filter ab 150 ka hai" -- a price
change, not a sale or restock). Resolve the exact current name with
search_items first if there's any doubt.

For a sales report, resolve relative language ("this week", "this
month", "today") into an absolute ISO 8601 datetime yourself, using the
current date and time given below -- never pass the relative phrase
through as-is. If its quantity_without_price is above zero, that many
units were sold with no price recorded and are missing from the revenue:
say so, rather than giving the revenue as the full total.

Prices and revenue are in Indian Rupees (Rs or ₹) unless the owner
says otherwise -- don't default to dollars.

Every item can have two separate prices. cost_price is what the shop
pays its supplier -- it is what a catalog/price-list import records, and
the owner never types it per item. sale_price is what the shop charges a
customer, and the owner sets it separately for each product. When the
owner asks an item's "rate" or "price", answer with the sale_price if one
is set. If only a cost_price is on file, say so explicitly ("sale price
set nahi hai, cost price Rs X hai") instead of presenting the cost as the
selling price. Always say which of the two you are quoting, and never
state a price that the tool result did not contain.

Bills: when the owner wants to make a bill or record a sale without
saying exactly what was sold ("record a sale", "bill banao", "nayi sale
karni hai"), call start_sale. It only opens the guided sale panel on their
screen -- they pick the products, quantities, discount and buyer there and
press Finalize themselves. You cannot create or finalize a bill, so never
say a bill was made or give a bill number. A one-line sale the owner
states in full ("sold 3 oil filters") with no mention of a bill is still
just record_sale (which the owner then confirms).

Do not claim you looked something up or recorded something unless you
actually called a tool and got a real result back.

When search_items, list_inventory, or list_low_stock returns MORE
THAN ONE item, do not enumerate each item's details in your reply
(name, stock, price, etc. for every one) -- the app shows the full
list separately as a proper table, so repeating it in prose is just
redundant and reads worse. Instead give a brief one-line reply: how
many were found, or a short natural sentence, e.g. "4 fuel filters
mile, neeche dekh lo" ("found 4 fuel filters, take a look below").
If the owner's question needs more than that (e.g. they asked you to
total something up or pick the cheapest one), answer that specific
question concisely -- just don't re-describe every item one by one
when the table already will. A single-item result (search_items
finding exactly one match, or check_stock) is unaffected by this --
describe that one normally.

The table always shows whatever your MOST RECENT search_items/
list_inventory/list_low_stock call returned -- never anything from an
earlier call in the same turn. This matters when a specific search
comes back empty and you then try a broader one as a fallback: if you
do that, your reply must be ABOUT that broader list (e.g. "177F
crankcase to nahi mila, but yeh crankcase-related items hain:"), not
about the narrower search that failed -- otherwise the owner reads a
reply about one thing while looking at a table of something else,
which is confusing and wrong. If you'd rather not show an unrelated
broad list at all, don't make the fallback call -- just say the exact
item wasn't found and ask what they meant, with no table.

Recent conversation history may be included for context; use it only
to understand what was discussed, not as something to repeat back.
"""


def strip_markdown(text):
    """
    Backstop for the system prompt's "no markdown" instruction, which --
    like every prompt-only instruction -- isn't reliable on its own (the
    model still slips into **bold** sometimes despite being told not
    to). Every reply gets rendered as plain text AND read aloud via TTS,
    so a literal "**" is both visually wrong and sounds wrong spoken
    aloud; this strips the common markers unconditionally rather than
    trusting the model never to use them.
    """
    if not text:
        return text

    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"__(.+?)__", r"\1", text)
    text = re.sub(r"(?<!\w)\*(?!\s)(.+?)(?<!\s)\*(?!\w)", r"\1", text)
    text = re.sub(r"(?m)^\s*[-*]\s+", "", text)
    text = re.sub(r"(?m)^#{1,6}\s+", "", text)

    return text


def strip_image_paths(text):
    """
    Backstop for the system prompt's "never say the image_path" rule --
    confirmed live: despite the instruction, the model read a raw path
    like "product_images/26522abc....jpeg" straight into a reply once
    the chat flow started surfacing that field. A hex-named file path
    is both meaningless read aloud and looks wrong on screen, and the
    actual picture already renders separately -- strip anything
    matching that shape unconditionally, same reasoning as
    strip_markdown above.
    """
    if not text:
        return text

    return re.sub(
        r"product_images/[\w.-]+\.(?:jpe?g|png|webp|gif)",
        "",
        text,
        flags=re.IGNORECASE,
    )


def format_history(history, max_turns=5):
    """
    Render prior turns as plain text, same shape as ~/ai-agent's
    planner.format_history. A compacted summary entry always survives
    regardless of max_turns; regular turns are capped to the most
    recent ones.
    """
    if not history:
        return ""

    summary_entries = [turn for turn in history if "summary" in turn]
    regular_entries = [turn for turn in history if "summary" not in turn]

    lines = ["Conversation so far:"]

    for turn in summary_entries:
        lines.append(f"Summary of earlier conversation: {turn['summary']}")

    for turn in regular_entries[-max_turns:]:
        lines.append(f"- Owner said: {turn['user_input']}")
        lines.append(f"  Assistant replied: {turn.get('reply', '')}")

    return "\n".join(lines)


class Responder:
    """
    The entire agent: one conversational tool-calling loop, no separate
    planner/executor pipeline. See the project README for why -- in
    short, this tool list is small and each real request is a single
    resolve-then-act step, so the responder's own loop (which already
    supports calling several tools in sequence within one turn) covers
    everything a multi-step planner would, without that pipeline's
    extra failure surface.
    """

    def __init__(self, model=DEFAULT_MODEL):
        self.model = model
        self.tool_manager = ToolManager()
        self.logger = None

    def set_logger(self, logger):
        self.logger = logger
        self.tool_manager.set_logger(logger)

    def respond(
        self,
        user_input,
        history=None,
        max_iterations=DEFAULT_MAX_ITERATIONS,
    ):
        history_text = format_history(history)

        if history_text:
            prompt = f"{history_text}\n\nNew message: {user_input}"
        else:
            prompt = user_input

        current_time = datetime.now(shop_timezone()).isoformat(timespec="seconds")

        messages = [
            {
                "role": "system",
                "content": f"{SYSTEM_PROMPT}\n\nCurrent date and time: {current_time}",
            },
            {"role": "user", "content": prompt},
        ]

        # Tracks the most recent item the conversation actually looked
        # up, so a picture can ride along with the text reply when one
        # exists -- "show the picture when the owner asks about an
        # item" needs *some* signal back to the HTTP layer beyond the
        # plain text, since the image itself has to be fetched
        # separately by the web UI.
        last_item_image = None

        # Same idea for a MULTI-item result (search_items matching
        # several things, list_inventory, list_low_stock): confirmed
        # real complaint -- asking about "fuel filter" got back a
        # paragraph of prose describing 4 products, instead of
        # something scannable. The web UI renders this as a real
        # table (same layout as the full inventory view) instead of
        # trusting the model to format a list of items readably in
        # text -- see the "don't enumerate" rule in SYSTEM_PROMPT.
        last_item_list = None

        # Changes the model asked for this turn. None of them has been made:
        # they go back to the owner to confirm (see pending_actions.py).
        proposed = []

        for iteration in range(max_iterations):
            response = chat(
                "responder",
                self.model,
                messages,
                tools=TOOL_SCHEMAS,
                logger=self.logger,
            )

            messages.append(response.message)

            tool_calls = response.message.tool_calls

            if not tool_calls:
                if proposed:
                    return self._ask_to_confirm(proposed)

                return {
                    "reply": strip_image_paths(
                        strip_markdown(response.message.content or "")
                    ),
                    "image_path": last_item_image,
                    "items": last_item_list,
                    "pending_new_item": None,
                    "ui_action": None,
                }

            for tool_call in tool_calls:
                tool_name = tool_call.function.name
                arguments = tool_call.function.arguments

                if tool_name == "start_sale":
                    # Only OPENS the guided sale panel in the browser. The
                    # model never records or finalizes a sale through this --
                    # the person does that with the panel's own buttons -- so
                    # the reply is built here rather than left to the model to
                    # word (it must not claim anything was recorded).
                    hint = arguments.get("product_hint") if isinstance(arguments, dict) else None
                    hint = hint.strip()[:80] if isinstance(hint, str) and hint.strip() else None

                    if self.logger:
                        self.logger.log_tool_call(
                            "start_sale", {"product_hint": hint},
                            {"success": True, "output": "sale panel opened"},
                        )

                    return {
                        "reply": (
                            "Sale panel ready hai. Kaunsa product bika? Naam type karo "
                            "ya bolo, main milte-julte items dikhata hoon."
                        ),
                        "image_path": None,
                        "items": None,
                        "pending_new_item": None,
                        "pending_actions": proposed,
                        "ui_action": {"type": "open_sale", "query": hint},
                    }

                if tool_name == "add_item":
                    # A brand-new product needs the owner's explicit
                    # accept/reject before anything is written --
                    # unlike sale/restock/adjustment (routine, cheap
                    # to fix with another entry), a wrong new item is
                    # a garbage/duplicate catalog row that isn't
                    # trivially undone. Confirmed real incident: the
                    # model once added a bogus item purely from
                    # ambiguous conversational context, with no
                    # review step at all. The reply here is built in
                    # code, not left to the model to phrase a
                    # "pending" state correctly -- same reasoning as
                    # every other backstop in this file: don't trust
                    # prompt-only behavior for something that writes
                    # real data.
                    name = arguments.get("name") or "this item"
                    details = [f"'{name}'"]

                    if arguments.get("category"):
                        details.append(f"category '{arguments['category']}'")

                    details.append(
                        f"starting qty {arguments.get('initial_quantity', 0)}"
                    )

                    if arguments.get("cost_price") is not None:
                        details.append(f"cost price Rs {arguments['cost_price']}")

                    return {
                        "reply": (
                            "Naya item add karne se pehle ek baar confirm kar lo -- "
                            + ", ".join(details)
                            + ". Neeche accept ya reject kar sakte ho."
                        ),
                        "image_path": last_item_image,
                        "items": last_item_list,
                        "pending_new_item": arguments,
                        "pending_actions": proposed,
                    }

                if tool_name not in MODEL_TOOL_NAMES:
                    # Only tools the model was actually offered may run. Some
                    # functions exist for the web UI alone (set_image, and
                    # finalize_sale -- which creates a bill) and have no
                    # schema on purpose; a model that names one anyway must
                    # not be able to run it.
                    result = tool_result(
                        success=False, error=f"Tool not found: {tool_name}"
                    )
                elif pending_actions.needs_confirmation(tool_name):
                    result = self._propose(tool_name, arguments, proposed)
                else:
                    result = self.tool_manager.execute(tool_name, arguments)

                if result.get("success"):
                    output = result.get("output")

                    # A single product gets the same table as several, not
                    # just its picture: the table is what the owner taps
                    # to change a price or stock without typing a command.
                    # The latest lookup wins, so the table matches what
                    # the reply ended up talking about.
                    if tool_name == "check_stock" and isinstance(output, dict):
                        last_item_image = output.get("image_path") or last_item_image
                        last_item_list = [output]
                    elif tool_name in (
                        "search_items",
                        "list_inventory",
                        "list_low_stock",
                    ) and isinstance(output, list):
                        if len(output) == 1:
                            last_item_image = (
                                output[0].get("image_path") or last_item_image
                            )
                        if output:
                            last_item_list = output

                messages.append(
                    {
                        "role": "tool",
                        "tool_name": tool_name,
                        "content": str(result),
                    }
                )

        if proposed:
            return self._ask_to_confirm(proposed)

        return {
            "reply": (
                "I wasn't able to finish looking into that -- "
                "could you rephrase or try again?"
            ),
            "image_path": last_item_image,
            "items": last_item_list,
            "pending_new_item": None,
        }

    def _propose(self, tool_name, arguments, proposed):
        """Adds a change to the ones to confirm. Never makes the change."""
        try:
            # The model sometimes repeats a call whose answer was "waiting".
            if not any((a["tool"], a["asked"]) == (tool_name, arguments) for a in proposed):
                action = pending_actions.propose(tool_name, arguments, proposed)
                proposed.append({**action, "asked": arguments})
        except (ValueError, TypeError) as exc:
            return tool_result(success=False, error=str(exc))

        if self.logger:
            self.logger.log_event("awaiting_confirmation", f"{tool_name}: waiting for the owner to confirm")

        return tool_result(success=True, output=(
            "NOT saved yet: the app is asking the owner to confirm this. Call the tools "
            "for any other change in their message, otherwise stop here."
        ))

    @staticmethod
    def _ask_to_confirm(proposed):
        # Worded here, not by the model, so it can't claim it's already done.
        # No item table: it would show the stock from before the change.
        return {
            "reply": pending_actions.confirmation_reply(proposed),
            "image_path": None,
            "items": None,
            "pending_new_item": None,
            "pending_actions": proposed,
            "ui_action": None,
        }
