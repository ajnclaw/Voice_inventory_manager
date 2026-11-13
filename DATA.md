# Data and logging reference

This project writes to four SQLite databases and two file-based logs,
each created fresh (empty, schema auto-created) the first time its
owning module runs. None of them are committed to git -- see
`.gitignore`. All of them live in the project root.

| File | Format | Purpose |
|---|---|---|
| `inventory.db` | SQLite | The actual business data -- what's in stock. |
| `usage.db` | SQLite | Cumulative LLM token/cost tracking, all time. |
| `monitoring.db` | SQLite | Backend-only system health (auth failures, request failure rate, import accept/reject rate). |
| `transcripts.jsonl` | JSON Lines | A continuous, human-readable conversation log. |
| `logs/<run_id>.json` | JSON (one file per request) | The detailed technical trace of one request -- full prompts, tool calls, tokens, cost. |

---

## `inventory.db` -- `agent/inventory_db.py`

The only one of the four that matters if it's lost -- this is the
shop's real business records. The other three are observability data,
regenerable from nothing; this one isn't.

Several businesses share this file. `items`, `transactions` and `bills`
each carry a `business_id`; every query is limited to one business (see
"Businesses and bills" below). The original shop is business 1.

### `items`
A cached, materialized view of current stock. Always derivable by
summing that item's rows in `transactions` -- never the authority on
its own.

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | |
| `business_id` | INTEGER, NOT NULL | Which business owns the item. Rows from before businesses existed are 1. |
| `name` | TEXT | The item's identifier **within its business**: `UNIQUE (business_id, name)`, so two businesses can both stock an "Oil Filter". |
| `category` | TEXT | Free text, optional. |
| `unit` | TEXT | `each`, `kg`, `litre`, etc. Defaults to `each`. |
| `current_quantity` | REAL | Cached running total -- see `transactions`. |
| `reorder_threshold` | REAL | Null = no low-stock alert for this item. |
| `cost_price` | REAL | What the shop pays, nullable. |
| `sale_price` | REAL | What the shop charges, nullable. |
| `created_at` | TEXT | ISO 8601. |

### `transactions`
The real source of truth: an append-only ledger. Nothing is ever
updated or deleted here -- a correction is a new row, not an edit to
an old one, so the full history is always reconstructable.

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | |
| `item_id` | INTEGER, FK -> `items.id` | |
| `type` | TEXT | `sale` \| `restock` \| `adjustment` |
| `quantity_delta` | REAL | Negative for a sale, positive for a restock. For an adjustment, the signed change applied (not an absolute total). |
| `unit_price` | REAL | Snapshotted at the time of this transaction -- a later price change on `items` never rewrites history. |
| `note` | TEXT | Free text (e.g. "Bulk import", a restock's supplier, an adjustment's reason; for a bill's sale lines, `Bill INV-00007`). |
| `created_at` | TEXT | ISO 8601. |
| `business_id` | INTEGER, NOT NULL DEFAULT 1 | Added later (additive): old rows read 1, the original shop. |
| `user_email` | TEXT | Added later: who recorded it (`bearer-token` for token callers). NULL on older rows. |
| `bill_id` | INTEGER | Added later: the bill this sale line belongs to, if it came from the sale panel. |

### Businesses and bills

All added to `inventory.db` in place on first start (see
`agent/inventory_db.py`); none of them is ever dropped or rewritten.

- `businesses` (id, name, street, city, state, postal_code, phone, email,
  `gstin` and `pan` (both optional, upper case; GSTIN is checked against the
  15-character format, PAN against the 10-character one, and the PAN inside
  the GSTIN must match the PAN; added later by `ensure_columns`),
  `status` = `pending` / `active` / `rejected` / `suspended`, `bill_prefix`
  (default `INV`), `default_tax_rate`, `terms`, created_by, created_at,
  decided_by, decided_at, decision_note). Row 1 is the original shop, created
  as `active` with the name from `SHOP_BUSINESS_NAME` (default "My Shop") until
  its admin fills in the real details. At most one `pending` row per
  registering person.
- `business_members` (business_id, email, `role` = `admin` / `operator`,
  added_by, added_at, removed_by, removed_at). Removing a person sets
  `removed_at`; the row is kept as history. A partial unique index allows one
  active row per email, so a person belongs to one business at a time. The
  original shop's people on `ALLOWED_GOOGLE_EMAILS` are not rows here: they are
  business 1 by the server settings.
- `business_audit` (business_id, actor, action, detail, created_at):
  registered, approved/rejected/suspended/reactivated, details updated, member
  added/removed. Append-only (triggers refuse UPDATE and DELETE).
- `bills`: one per finalized sale. business_id, `seq` and `bill_number`
  (`<prefix>-<5 digits>`, unique per business), request_id (unique per
  business, makes a retry return the same bill), created_at, created_by, a
  **copy of the seller details** as they were (seller_name, street, city line,
  phone, email, `seller_gstin`, `seller_pan` (NULL when the business had none,
  and on bills made before they existed), terms), the buyer's name / phone / address (all optional,
  personal data; they exist **only here**), `currency` (`INR`) and the money
  columns in whole paise: `gross_paise` (before discounts), `discount_paise`,
  `subtotal_paise` (gross minus discounts), `tax_rate` (percent),
  `tax_paise`, `total_paise`.
- `bill_lines`: line_no, item_id, a copy of the item name and unit, quantity,
  `unit_price_paise`, `discount_type` (`percent` / `amount` / NULL),
  `discount_value`, `discount_paise`, `amount_paise` (net of the discount),
  `ledger_transaction_id` (the `transactions` row it wrote).
- `bill_sequences` (business_id, last_number): the counter behind bill numbers,
  incremented in the same transaction as the bill, so a refused sale never
  uses a number and none is reused.

`bills` and `bill_lines` have triggers that refuse UPDATE and DELETE: a bill
is a legal record, and a correction is a new entry (a restock/adjustment in the
ledger and a new bill), the same way the ledger works.

### Migration from the single-shop file

`items` had `name TEXT UNIQUE`, which SQLite can't loosen in place, so on first
start of this version `items` is rebuilt **once**, in one transaction: ids,
names, categories, units, quantities, thresholds, prices, picture paths and
timestamps are copied across unchanged with `business_id = 1`, and the copy is
checked row by row before the old table is dropped (any mismatch rolls it all
back). Before that, a consistent copy of the file is written next to it as
`inventory.db.pre-multibusiness-<UTC time>.bak`, and the original rows stay in
the table `items_premultibusiness`, which nothing reads. `transactions` only
gains the three columns above. `scripts/revert_multibusiness.py` puts `items`
back in the old shape (refusing if another business has items).

---

## `usage.db` -- `agent/usage_tracker.py`

Every LLM call this project ever makes, across every restart. Read
back via `GET /usage`.

### `llm_calls`
| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | |
| `run_id` | TEXT | Matches a `logs/<run_id>.json` trace file, so you can cross-reference a specific call back to its full request/response. |
| `component` | TEXT | Which part of the code made the call -- `responder`, `import_extractor`, or `compactor`. |
| `model` | TEXT | e.g. `openai/gpt-4o-mini`. |
| `prompt_tokens` | INTEGER | |
| `completion_tokens` | INTEGER | |
| `cost_usd` | REAL | Estimated from `agent/pricing.py`'s local pricing table -- null if the model isn't in that table. Not pulled live from the provider; a running estimate, not a substitute for checking the real bill. |
| `created_at` | TEXT | ISO 8601. |

---

## `monitoring.db` -- `agent/monitoring.py`

Backend-only system health. Never surfaced in `web/index.html` --
read back via `GET /stats` (which the app's own UI never calls) and the
admin dashboard (`/admin`). Columns and tables added later for per-user
attribution are listed under "Attribution columns and tables" below.

### `auth_failures`
Every rejected `Authorization` token.

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | |
| `path` | TEXT | Which endpoint was hit. |
| `remote_addr` | TEXT | The caller's IP. |
| `created_at` | TEXT | ISO 8601. |

### `request_outcomes`
Completed/failed counts per endpoint, for an aggregate failure rate
you'd otherwise have to notice by manually scanning `logs/`.

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | |
| `endpoint` | TEXT | `chat` or `upload`. |
| `status` | TEXT | `completed` or `failed`. |
| `created_at` | TEXT | ISO 8601. |

### `import_outcomes`
Whether a bulk-import preview actually got saved or rejected -- the
direct quality signal for the extraction feature. `cancelled` is
logged by a fire-and-forget beacon when the owner taps Cancel in the
web UI; nothing is ever shown back to them either way.

| Column | Type | Notes |
|---|---|---|
| `id` | INTEGER PK | |
| `outcome` | TEXT | `confirmed` or `cancelled`. |
| `item_count` | INTEGER | How many items were in that preview. |
| `created_at` | TEXT | ISO 8601. |

---

## `transcripts.jsonl` -- `agent/transcript_log.py`

Not a database -- plain JSON Lines (one JSON object per line), so
appends never require reading/rewriting the whole file. One entry per
`/chat` turn or `/upload` call, in order. This is "show me the whole
conversation" -- the detailed per-request traces in `logs/` are built
for debugging one request, not for reading back a conversation.

Each line:
```json
{
  "timestamp": "...",
  "user_input": "...",
  "reply": "...",
  "status": "completed",
  "model": "openai/gpt-4o-mini",
  "prompt_tokens": 1455,
  "completion_tokens": 11,
  "cost_usd": 0.00022485
}
```
`prompt_tokens`/`completion_tokens`/`cost_usd` are the *turn's* summed
totals -- a turn can involve more than one LLM call (a tool-calling
loop), not a single call's numbers.

Lines written since per-user attribution also have `user` (email, or
`bearer-token`), `session_id`, `run_id` (the trace file / `llm_calls.run_id`),
`latency_seconds`, `input_mode` (`voice`/`text`/null) and `kind`
(`chat`/`upload`). Older lines lack these keys and show as "unattributed".

---

## Attribution columns and tables (added later, additive)

Added in place to existing databases on first start (see
`agent/db_migrate.py`); older rows read NULL in the new columns.

- `usage.db` `llm_calls`: `user_email`, `session_id`, `duration_seconds`
  (time since the previous event in the run, the rule in
  `agent/trace_timing.py`).
- `monitoring.db` `auth_failures`: `status_code` (NULL = 401), `email`.
  `request_outcomes`: `user_email`, `session_id`, `run_id`,
  `duration_seconds`. `import_outcomes`: `user_email`, `session_id`.
- `monitoring.db` new tables: `sessions` (id, user_email, started_at,
  last_seen_at, remote_addr, user_agent; one row per idle-timeout session),
  `sign_ins` (email, outcome `ok`/`blocked`/`invalid`, remote_addr),
  `tool_calls` (run_id, user_email, session_id, `endpoint` = chat / upload /
  import_confirm / table_adjust_stock / table_set_price / table_set_image /
  confirm_add, tool_name, success, denied, error, duration_seconds, item,
  arguments, result_count) and `feedback` (run_id, user_email, rating 1/-1;
  one per user per reply).
- `business_id` (INTEGER, NULL on older rows = the original shop) was added to
  `usage.db` `llm_calls` and to `monitoring.db` `request_outcomes`, `tool_calls`
  and `sessions`; run traces (`logs/<run_id>.json`, key `business_id`) and
  `transcripts.jsonl` lines carry it too. New `request_outcomes` endpoints:
  `sale_finalize`, `business_register`.
- Ledger rows now carry `user_email` (see `transactions` above), so who changed
  stock is in `inventory.db` itself as well as in `tool_calls`.
- **Buyer details are never written to the run traces, `tool_calls`, the
  console or the transcript.** The `finalize_sale` call is logged with
  `buyer: "[redacted]"` (`agent/tools.py` `SENSITIVE_ARGUMENTS`); the details are
  stored only on the bill.

---

## `logs/<run_id>.json` -- `agent/logger.py`

One file per request (`/chat`, `/upload`, or `/import/confirm`), named
by a timestamped run id. The detailed technical trace: every LLM call
within that request, with the **full request messages sent** (the
complete system+user prompt, not just the reply -- vision calls have
their base64 image data stripped to a placeholder so a photo upload
doesn't bloat the file), every tool call and its result, and per-call
token/cost numbers. This is what you'd open to answer "what exactly
did the model see, and why did it do that" for one specific request.
