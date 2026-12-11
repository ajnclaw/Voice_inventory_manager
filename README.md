# Voice Inventory Manager

A chat/voice inventory assistant for a small farm-equipment spare-parts
shop. The owner asks in plain language ("how many oil filters do I
have?", "sold 3 of the 12mm bolts", "what's running low?") instead of
maintaining a spreadsheet, and bulk-loads stock by uploading a supplier
PDF, a CSV, or a photo of a handwritten list.

Built for a real shop and running in production, so the design leans
toward **exact answers, an auditable ledger, and a human in the loop for
anything that changes the catalog**.

<!-- TODO: demo GIF / screenshots go here -->

## What it does

- **Chat with your stock.** Search, check quantity, record sales and
  restocks, correct mistakes, list low-stock items, get a sales report.
- **Bulk import with review.** Upload a PDF catalog, CSV, or photo. The
  LLM extracts candidate items (including product pictures from PDFs),
  flags ones that already exist, and shows an editable preview. Nothing
  is written until the owner confirms.
- **Owner approval for new items.** If the chat agent wants to add an
  item, it is intercepted and shown as an Accept/Reject card; the agent
  can never create catalog entries on its own.
- **Table view.** Filter, sort, and edit stock/price inline, no LLM call.
- **Guided billing.** Say "record a sale" and a sale panel opens: search a
  product, pick one or more similar ones, set quantity, price and discount,
  repeat, press Next, optionally fill in the buyer, review, confirm. That makes
  a numbered bill (print view + PDF in a purple invoice layout), saves the sale
  and reduces stock in one atomic step. See "Businesses and billing" below.
- **Several businesses.** Each business registers (name, address, phone,
  email), has its own inventory, bills and team, and its admin adds and removes
  its operators in the app. A system admin approves new businesses.
- **Observability.** Per-request traces, token/cost tracking, a saved
  transcript, and failure/reject-rate stats (`/usage`, `/transcript`, `/stats`).

## Architecture

```
 Browser (single-page UI, web/index.html)
        |  HTTPS (Caddy + Let's Encrypt)
        v
 agent_server.py  (stdlib http.server, Google sign-in + allowlist)
        |
        v
 agent/responder.py  -- one tool-calling loop, small tool list
        |                         |
        v                         v
 agent/tools.py             agent/llm_client.py -> any OpenAI-compatible API
        |                         (Gemini, OpenRouter, DeepSeek, Ollama, ...)
        v
 agent/inventory_db.py  (SQLite: items cache + append-only transactions ledger,
        |                 every row tagged with its business_id)
        +-- agent/business.py   businesses, registration/approval, team
        +-- agent/billing.py    the one atomic "finalize sale" -> bill
        +-- agent/bill_render.py  bill as print-friendly HTML and as a PDF
```

Design decisions and trade-offs:

- **Structured SQLite, not vector memory.** "How many filters do I
  have" needs an exact number, not a plausible nearest neighbour.
  `items` is a cached view of current stock; `transactions` is the
  append-only source of truth for every sale, restock, and correction,
  so nothing is silently overwritten and everything is auditable.
- **One responder, no planner/executor pipeline.** Every request is a
  single resolve-then-act step over a small tool list, so the
  tool-calling loop alone covers it. Less machinery means fewer places
  for the model to misroute.
- **Small, domain-only tools:** `add_item`, `rename_item`, `set_category`,
  `set_price`, `search_items`, `record_sale`, `record_restock`,
  `adjust_stock`, `check_stock`, `list_inventory`, `list_low_stock`,
  `sales_report`, and `start_sale` (opens the sale panel, nothing else). No
  file, shell, or network tools.
- **The chat never changes anything by itself.** Every sale, restock,
  correction or price/name change it proposes is shown as a Confirm / Cancel
  card (plain "yes"/"no", typed or spoken, works too) and only runs once
  confirmed (`agent/pending_actions.py`). A sale with no price given uses the
  item's saved sale price, editable on the card. Adding items, bulk imports
  and bills have their own review steps.
- **One database, a `business_id` on every row.** The shop that existed
  first is business 1 and keeps its data and ids. Every inventory function
  works on exactly one business, set per request from who is signed in (never
  from anything the client sends) and refuses to run with none, so a code path
  that forgets to pick a business fails closed instead of reading another
  business's stock.
- **The model can open the sale panel, never make a bill.** `start_sale` only
  opens the panel in the browser. `finalize_sale` has no tool schema, and the
  responder refuses any tool name the model wasn't offered, so a bill exists
  only because a person pressed Make bill.
- **Minimal dependencies.** Python stdlib plus PyMuPDF for PDFs. Image
  and handwriting reading goes through the same hosted multimodal LLM as
  chat, so there is no local model or GPU and it runs on a t3.micro.
- **Auth fails closed.** Google sign-in plus a mandatory email allowlist,
  re-checked on every request, HMAC-signed session cookie, CSRF header on
  cookie-authenticated writes. The server will not accept requests
  unless `GOOGLE_CLIENT_ID`, `ALLOWED_GOOGLE_EMAILS` and `SESSION_SECRET`
  are all set. A bearer token remains for scripts (it acts for business 1).
  Whether someone may sign in at all, and for which business, is decided
  from the server's own records on every request; see "Businesses and billing".

## Running it

```bash
cp .env.example .env     # fill in an LLM key, auth settings
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python3 agent_server.py     # 0.0.0.0:8766 by default; set AGENT_HOST=127.0.0.1 behind a proxy
```

Run it from the project root: `inventory.db`, `usage.db`,
`monitoring.db`, `transcripts.jsonl`, `logs/` and `product_images/` are
created in the current directory. See [DATA.md](DATA.md) for what lives
where. Back up `inventory.db`; it is the shop's real records.

Tests (auth, photo/prices, admin dashboard, businesses, billing, the sale flow
over HTTP). They use throwaway databases and never touch the real data files.
Run them from a scratch directory (the app reads `web/` and writes its files
relative to the current directory), with the project on `PYTHONPATH`:

```bash
mkdir -p ~/shop_test_cwd && ln -sfn "$PWD/web" ~/shop_test_cwd/web
cd ~/shop_test_cwd && PYTHONPATH=~/nikki_hansi_shop ~/nikki_hansi_shop/.venv/bin/python3 \
  -m unittest discover -s ~/nikki_hansi_shop/tests -v
```

## Businesses and billing

**Businesses.** The shop that existed before this feature is **business 1**.
Everyone on `ALLOWED_GOOGLE_EMAILS` belongs to it (those also in
`ADMIN_GOOGLE_EMAILS` as its admins), and so does the shared bearer token, so
nothing changes for them. Other businesses:

- **Register** (Google account, the form in the app: business name, address,
  phone, email). The business is **pending**: its admin can sign in but sees
  only a "waiting for approval" screen, and every data route answers 403, until
  a system admin approves it in `/admin` > Businesses (approve / reject; later
  suspend / reactivate). Registration is **off by default**; set
  `ALLOW_BUSINESS_REGISTRATION=1` to let any Google account submit the form.
  With it off, only the server allowlist and people a business admin added can
  sign in, exactly as before.
- **Team.** The business admin (whoever registered it) adds and removes
  operators in Business > Team. An operator can sell and use the inventory but
  cannot edit business details or the team. Removing someone cuts their access
  on their very next request. A person belongs to one business at a time, the
  last admin can't be removed, and addresses on the server allowlist can't be
  added to a business (they are the original shop's). Each change is written to
  the append-only `business_audit` table.
- **Business details** (name, street, city, state, PIN, phone, email, GSTIN,
  PAN, bill number prefix, default tax rate, terms) are edited by the admin in
  Business > Details. They are printed on every bill; bills already made keep
  the details they were made with. GSTIN and PAN are optional and checked for
  the right shape (and for the PAN inside the GSTIN agreeing with the PAN);
  a detail the business doesn't have is not printed at all, no label and no
  blank line. Until name, address and phone are filled in, a bill
  can't be made. For business 1 fill them in once after the update.

**Making a bill.** Say or type "record a sale" (or tap **Make a bill** on the Ask or Bills tab):

1. The panel opens and says it is ready. Type a product; it lists similar
   products from that business's inventory (built on `search_items`, whole
   phrase first, then each word).
2. Tap one or more, then give quantity, price (prefilled from the sale price,
   or typed if there is none) and an optional discount per item, as rupees or
   percent. Add to bill. Repeat for more products.
3. Set the tax rate if needed (the business default is prefilled). Press
   **Next**; fill in the buyer's name, phone and address, all optional; press
   **Review bill**, check it, and press **Make bill**. Nothing is saved before
   that last press.
4. The server creates the bill in **one database transaction**: the bill, its
   lines, one ledger entry per line (`sale`, tagged with the bill and the
   person) and the stock reduction are written together or not at all. The
   panel then offers View / Print, Download PDF and Next customer.

Rules: a sale that would take stock below zero is refused (nothing is
written); the sale price is what the customer pays and `cost_price` is never
used; a bill number is `<prefix>-<5 digits>` (default `INV-00001`), sequential
per business, assigned inside the same transaction so a refused sale doesn't
use one up, and never reused; a bill can't be edited or deleted (database
triggers refuse it), and a correction is a new entry; sending the same
`request_id` again returns the bill already made instead of a second one.

**Money.** Indian Rupees, held as whole paise, rounded half-up at each step:
each line (quantity x price, then its discount), then **one tax rate per bill**
on the discounted subtotal. No GST split. The print view shows `SUBTOTAL`,
`DISCOUNT` (when any), `TAX RATE`, `TOTAL TAX`, `TOTAL`. The PDF uses `Rs.`
because its built-in font has no rupee sign (and it replaces letters it can't
draw, e.g. Devanagari, with `?`); the HTML view shows `₹` and every script as
typed.

**Buyer details** are personal data. They are stored on the bill and nowhere
else: not in the run trace, the monitoring database, the console, the
transcript or the tool-call record (those show `buyer: [redacted]`).

**Moving an existing database.** On first start the existing `inventory.db` is
migrated in place: `items` is rebuilt once (so two businesses can both stock an
"Oil Filter"; ids, names, quantities and prices are copied unchanged and
verified, in one transaction) and gets `business_id = 1`; `transactions` only
gains columns. Before it starts, a copy of the whole file is written next to it
(`inventory.db.pre-multibusiness-<time>.bak`), and the original rows stay in the
table `items_premultibusiness`. To go back, stop the server and run
`scripts/revert_multibusiness.py <inventory.db>` (refuses if another business
has items), or restore the `.bak` file (loses what was recorded since).

## Admin dashboard

`/admin` is a separate page, visible only to admins, that shows how well
the assistant is doing and where it falls short. Sections are ordered by
importance: quality and gaps, cost, usage, speed, feature adoption, data
health, security. Click a user for their totals and every session, turn by
turn (message, reply, status, tokens, cost, latency, tools called), with
problem turns highlighted and a step-by-step trace for any run.

The top section, **Businesses**, lists every business with its status, who
registered it, team size, items and bills. A new registration shows as
pending with Approve / Reject; an active one can be suspended (its people lose
access at once) and reactivated. The users table says which business each
person belongs to, and sessions, tool calls, LLM calls and run traces carry the
business id.

**Access.** Set `ADMIN_GOOGLE_EMAILS` (comma-separated). Every admin must
also be on `ALLOWED_GOOGLE_EMAILS`; an address listed only as admin is
ignored. Unset or empty means nobody is an admin. The shared bearer token is
**never** an admin, and with Google sign-in off there are no admins. Signed
out gets 401, signed in but not an admin gets 403 (both recorded as auth
failures). The dashboard routes are read-only `GET`s; the one new write,
`POST /feedback`, follows the same CSRF-header rule as every other
cookie-authenticated write. The admin button in the chat header appears only
for admins.

**Who did what.** Chat turns, LLM calls, tool calls, imports, table edits,
photo uploads, feedback and sign-ins now carry the signed-in email (the
bearer token is recorded as its own identity, `bearer-token`) and a session
id. A session is one user's activity with no gap over `SESSION_IDLE_MINUTES`
(default 30). Conversation history is now **per user** instead of one list
shared by everyone, and `DELETE /history` clears only the caller's own.
`/usage`, `/transcript` and `/stats` show every user's activity, so they are
now limited to admins and the bearer token.

**Existing data.** The new columns and tables are added to the existing
SQLite files in place, additive only, on first start; nothing is rewritten
or dropped, and `inventory.db` is not touched. Rows from before this change
have no user and show as "(unattributed)"; their sessions are inferred from
gaps in the timeline and marked "inferred".

**Reading the numbers.**

- Cost comes from the price table in `agent/pricing.py`. A model that is not
  in it has token counts but no cost; the page says how many calls are
  unpriced, so the dollar total is then a lower bound.
- "Couldn't find / do", "asked which one" and "corrected by the user" are
  keyword and timing heuristics over the replies (English and Hinglish),
  defined at the top of `agent/admin_metrics.py`. They point at turns worth
  reading, not exact counts. Thumbs up/down appear under each reply in the
  chat.
- Latency is server-side only (LLM + tool time); browser speech-to-text and
  playback are not included, and turns from before timing was recorded have
  none.
- Days and hours use `ADMIN_TIMEZONE` (default `Asia/Kolkata`).

## HTTP API

```
GET    /                      web UI
GET    /health                liveness
GET    /inventory             catalog + totals (no LLM call)
POST   /chat                  {"message": "..."} -> {"reply", "status", "run_id", "ui_action"?}
                              ui_action {"type": "open_sale"} opens the sale panel; nothing is recorded
GET    /business/me           the caller's business (+ editable details for its admin) / can_register
POST   /business/register     the registration form -> a pending business (needs ALLOW_BUSINESS_REGISTRATION=1)
POST   /business/update       {name, street, city, state, postal_code, phone, email, gstin, pan,
                              bill_prefix, default_tax_rate, terms} business admin only
GET    /business/members      business admin only
POST   /business/members/add     {"email", "role": "operator"|"admin"} business admin only
POST   /business/members/remove  {"email"} business admin only
GET    /sale/config           business defaults for the sale panel (tax rate, details complete?)
GET    /sale/search?q=        products similar to q in the caller's inventory
POST   /sale/finalize         {"request_id", "lines": [{item_id, quantity, unit_price?, discount_type?,
                              discount_value?}], "tax_rate"?, "buyer"?: {name, phone, address}}
                              -> the bill, saved atomically; stock reduced
GET    /bills                 recent bills of the caller's business
GET    /bills/<id>            one bill as JSON;  /bills/<id>/view  print page;  /bills/<id>/pdf  PDF
                              (another business's bill is a 404)
POST   /actions/confirm       {"id", "prices"?} runs the change a /chat reply proposed (its "pending_actions")
POST   /actions/cancel        {"id"} drops it
POST   /feedback              {"run_id", "rating": "up"|"down"} thumbs on a reply
POST   /upload                file (CSV / PDF / photo) -> extracted candidates, no writes
POST   /import/confirm        {"items": [...]} -> applies reviewed items
POST   /import/cancel         rejection signal for monitoring
POST   /item/confirm-add      accept an agent-proposed new item
POST   /item/reject-add       reject it
POST   /inventory/adjust-stock, /inventory/set-price   inline table edits
DELETE /history               clear conversation history
GET    /usage /transcript /stats   cost, saved chats, failure rates (admins / bearer token)
GET    /admin                 admin dashboard page (admins only)
GET    /admin/api/businesses            every business and its status
POST   /admin/api/business/decide       {"business_id", "decision": approve|reject|suspend|reactivate}
GET    /admin/api/overview?days=30      dashboard data (0 = all time)
GET    /admin/api/user?email=...&days=  one user's totals and sessions
GET    /admin/api/turn?run_id=...       step-by-step trace of one run
```

## Deployment

Runs as a systemd service behind Caddy (automatic HTTPS) on a small
always-on VPS, bound to `127.0.0.1`, with a per-minute health check that
restarts the service after repeated failures.

## What's next

- Seeded demo mode with fake inventory, so the app can be shown without real data
- Evaluation set (labelled queries, sample PDFs) with accuracy and cost numbers
- More tests (ledger, add-item interception, import grouping) and CI
- Nightly off-box backups of `inventory.db` and `product_images/`
- Optional Postgres backend
