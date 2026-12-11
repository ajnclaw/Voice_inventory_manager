"""
agent_server.py

HTTP server for the inventory agent -- a single conversational
responder over inventory tools (see agent/tools.py). No file/shell/
video/memory-fact tools anywhere in reach, and deliberately no
planner/executor/multi-step-plan machinery either: every real request
here is a single resolve-then-act tool-calling turn the responder's own
loop already handles directly (it can call several tools in sequence
within one turn). See the project README for the full reasoning.

Runs with AGENT_AUTO_APPROVE=1 by default: there's no terminal for a
phone call to answer a y/N prompt on, and unlike a slow/irreversible
action, recording a sale/restock/correction IS this agent's routine
job -- see agent/approval_manager.py.

One thread per request, so a slow LLM call or PDF import for one person
doesn't hold up everybody else (or the health check, which restarts the
service when it gets no answer). Nothing request-specific may live in a
module global: each request builds its own Responder/ToolManager. One
person's own chat turns still run one after another (see _chat_lock).

Listens on 0.0.0.0 (not 127.0.0.1) since this is meant to sit behind a
tunnel or reverse proxy reachable from the owner's phone over the
network, not only from localhost on the same machine.

Usage:
    .venv/bin/python3 agent_server.py   # listens on 0.0.0.0:8766, run
                                  # from the project root (cwd
                                  # determines config.PROJECT_ROOT /
                                  # where inventory.db and logs/ are
                                  # created). Needs the venv (not bare
                                  # system python3) since bulk import
                                  # depends on PyMuPDF -- see
                                  # requirements.txt.
"""

import base64
import hmac
import os

os.environ.setdefault("AGENT_AUTO_APPROVE", "1")

import json
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from agent.compactor import compact_history
from agent.config import (
    ADMIN_GOOGLE_EMAILS,
    AGENT_API_TOKEN,
    AI_MESSAGES_PER_DAY,
    AI_SCANS_PER_DAY,
    ALLOW_BUSINESS_REGISTRATION,
    MAX_CHAT_CHARS,
    ALLOWED_GOOGLE_EMAILS,
    DEFAULT_MODEL,
    GOOGLE_AUTH_ENABLED,
    GOOGLE_CLIENT_ID,
    LLM_PROVIDER,
    PROJECT_ROOT,
    SESSION_SECRET,
    SESSION_TTL_SECONDS,
)
from agent.google_auth import (
    SESSION_COOKIE,
    cookie_value,
    email_allowed,
    make_session,
    read_session,
    verify_google_credential,
)
from agent.import_extractor import (
    apply_import_items,
    extract_from_image,
    extract_from_pdf,
    extract_from_text,
)
from agent import bill_render, billing, business, inventory_db, pending_actions
from agent.inventory_db import inventory_overview
from agent.logger import RunLogger
from agent import admin_metrics, monitoring, sessions
from agent.responder import Responder
from agent.sessions import BEARER_USER
from agent.tools import ToolManager
from agent.transcript_log import append_turn, read_all as read_transcript
from agent import usage_tracker

# Defaults to all interfaces for local/adb-tunnel use; the EC2 deployment
# sets AGENT_HOST=127.0.0.1 so only the reverse proxy (Caddy) on the same
# machine can reach it, never the open internet directly.
HOST = os.environ.get("AGENT_HOST", "0.0.0.0")
PORT = int(os.environ.get("AGENT_PORT", "8766"))

KEEP_RECENT_TURNS = 5
COMPACT_TRIGGER_TURNS = 10

# The frontend's own HTML/JS is served publicly, with no auth check --
# a browser has to be able to load the page before it can possibly send
# the token back on an API call, so gating the page itself would be
# circular. The token lives only in the browser's localStorage after
# the owner pastes it in once (see web/index.html); it is never baked
# into this file on disk. Everything that actually touches inventory
# data (/chat, /health, DELETE /history) still requires it.
WEB_INDEX = (PROJECT_ROOT / "web" / "index.html").read_text(encoding="utf-8")

# Public for the same reason: people read these before they sign up.
WEB_PAGES = {
    "/privacy": (PROJECT_ROOT / "web" / "privacy.html").read_text(encoding="utf-8"),
    "/terms": (PROJECT_ROOT / "web" / "terms.html").read_text(encoding="utf-8"),
}

# The admin page's HTML is NOT public like the page above: GET /admin only
# serves it to a signed-in admin (see Handler._require_admin). Its data
# comes from /admin/api/*, which are admin-only as well.
WEB_ADMIN = (PROJECT_ROOT / "web" / "admin.html").read_text(encoding="utf-8")

ADMIN_REFUSAL_PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>{title}</title>
<style>
  body {{ margin: 0; min-height: 100vh; display: grid; place-items: center;
         background: #0f1115; color: #e8eaed; font-family: system-ui, sans-serif; }}
  main {{ max-width: 420px; padding: 24px 16px; text-align: center; }}
  a {{ color: #6ea0f5; }}
</style></head><body><main>
<h1>{title}</h1><p>{message}</p><p><a href="/">Back to the app</a></p>
</main></body></html>"""

# A run id as logger.py makes them: 20250101T120000Z_ab12cd34.
RUN_ID_PATTERN = re.compile(r"^[0-9]{8}T[0-9]{6}Z_[0-9a-f]{8}$")

IMAGE_DIR = PROJECT_ROOT / "product_images"

IMAGE_CONTENT_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

# A phone photo is resized in the browser before upload (see web/index.html),
# so this only guards against a client that skips that.
MAX_PHOTO_BYTES = 8 * 1024 * 1024


def _sniff_image_extension(data):
    """
    File type from the bytes themselves, never from the client's claimed
    mime type or filename -- the extension chosen here decides how
    /product_images/ later serves the file back.
    """
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def _tool_manager(run_logger):
    """A ToolManager for this request alone, so its calls are logged under
    this request's run and person, never another one's."""
    tool_manager = ToolManager()
    tool_manager.set_logger(run_logger)
    return tool_manager


# One conversation history PER USER (keyed by signed-in email, or the
# shared BEARER_USER label for token callers), not one list for everybody:
# with several people on the app, a single global list would feed one
# person's messages into another's context. In memory only, as before --
# a restart clears it. DELETE /history clears just the caller's own.
histories = {}

# One lock per person, so two messages sent close together are answered in
# order, each seeing the one before it in the history.
_chat_locks = {}
_chat_locks_guard = threading.Lock()


def _chat_lock(user):
    with _chat_locks_guard:
        return _chat_locks.setdefault(user, threading.Lock())


def _serialize_item_list(items):
    """
    Turns a multi-item tool result (search_items/list_inventory/
    list_low_stock, see responder.py's last_item_list) into what the
    web UI's chat-reply table needs: image_path -> image_url (same
    "/product_images/<filename>" shape as the single-item image_url
    field, so the frontend's existing authenticated-image fetch works
    unchanged), sorted by category so related items group together
    the way the owner actually asked for, rather than whatever order
    the tool happened to return them in.
    """
    if not items:
        return None

    def sort_key(item):
        return (
            (item.get("category") or "").lower(),
            (item.get("name") or "").lower(),
        )

    serialized = []

    for item in sorted(items, key=sort_key):
        image_path = item.get("image_path")
        serialized.append(
            {
                "name": item.get("name"),
                "category": item.get("category"),
                "current_quantity": item.get("current_quantity"),
                "cost_price": item.get("cost_price"),
                "sale_price": item.get("sale_price"),
                "image_url": f"/product_images/{image_path.split('/')[-1]}"
                if image_path
                else None,
            }
        )

    return serialized


class Handler(BaseHTTPRequestHandler):
    # Idle-socket timeout, in seconds. Browsers routinely open a connection
    # and never send a request on it (speculative preconnects); without a
    # timeout each of those would hold a thread forever. Stalled reads raise
    # and drop the connection instead. It only limits time spent waiting on the
    # network, not LLM calls: those run between socket operations.
    timeout = 15

    def _send_json(self, payload, status=200, extra_headers=()):
        body = json.dumps(payload).encode("utf-8")

        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))

        for name, value in extra_headers:
            self.send_header(name, value)

        self.end_headers()
        self.wfile.write(body)

    def _bearer_ok(self):
        """
        Shared-secret check against AGENT_API_TOKEN (see config.py).
        Expects `Authorization: Bearer <token>`. hmac.compare_digest
        avoids leaking the token one byte at a time via a timing side
        channel.
        """
        header = self.headers.get("Authorization", "")
        prefix = "Bearer "

        if not AGENT_API_TOKEN or not header.startswith(prefix):
            return False

        provided = header[len(prefix):].strip()

        return hmac.compare_digest(provided, AGENT_API_TOKEN)

    def _session_email(self):
        """
        The signed-in Google email from the session cookie, or None.
        The allowlist is re-checked here on every request (not only at
        sign-in), so removing an address from ALLOWED_GOOGLE_EMAILS and
        restarting locks that person out even if their cookie is valid.
        """
        if not GOOGLE_AUTH_ENABLED:
            return None

        value = cookie_value(self.headers.get("Cookie", ""), SESSION_COOKIE)
        email = read_session(value, SESSION_SECRET)

        return email if self._sign_in_allowed(email) else None

    @staticmethod
    def _sign_in_allowed(email):
        """
        May this address hold a session at all? Yes if it is on the server's
        allowlist (the original shop), is an active member of a business, or --
        only when registration is switched on -- is any verified Google
        account, which can then do nothing but fill in the registration form
        (see _require_auth: no business, no data).
        """
        if not email:
            return False

        if email_allowed(email, ALLOWED_GOOGLE_EMAILS):
            return True

        if business.membership_for(email) is not None:
            return True

        return bool(ALLOW_BUSINESS_REGISTRATION)

    def _membership(self):
        """
        Which business the caller works for, from the server's own records
        (never from anything in the request). Cookie wins over the bearer
        token, like _identity; the token is the original shop's.
        """
        email = self._session_email()

        if email is not None:
            return business.membership_for(email, ALLOWED_GOOGLE_EMAILS, ADMIN_GOOGLE_EMAILS)

        return business.legacy_membership() if self._bearer_ok() else None

    # The business the current request acts for (None until _require_auth
    # has resolved it) and the caller's role in it.
    business_id = None
    business_role = None

    def handle_one_request(self):
        # Nothing about a business may survive from one request to the
        # next: each starts with none selected and ends the same way.
        inventory_db.clear_business()

        try:
            super().handle_one_request()
        finally:
            inventory_db.clear_business()

    def _authorized(self):
        """
        Either a valid bearer token (scripts, curl, local dev) or a valid
        Google sign-in session cookie (the web UI). Every data endpoint
        goes through this, including /health -- there's no "harmless"
        public endpoint here, and uniform is easier to reason about than
        remembering which routes are exempt.

        A cookie is sent by the browser automatically, which a bearer
        header is not -- so a request authenticated only by cookie that
        changes anything must also carry `X-Requested-With: shop-ui`.
        A page on another site can't add a custom header without a CORS
        preflight this server never approves, which closes cross-site
        request forgery without needing per-form tokens.
        """
        if self._bearer_ok():
            return True

        if self._session_email() is None:
            return False

        if self.command not in ("GET", "HEAD"):
            return self.headers.get("X-Requested-With") == "shop-ui"

        return True

    def _session_cookie_header(self, value, max_age):
        parts = [
            f"{SESSION_COOKIE}={value}",
            "Path=/",
            f"Max-Age={max_age}",
            "HttpOnly",
            "SameSite=Lax",
        ]

        # Caddy sets X-Forwarded-Proto on the real deployment. Locally
        # (plain http://localhost) a Secure cookie would never be stored.
        if self.headers.get("X-Forwarded-Proto") == "https":
            parts.append("Secure")

        return ("Set-Cookie", "; ".join(parts))

    # Who the current request is, and which session it belongs to --
    # filled in by _require_auth and stamped on everything the handlers
    # record. A fresh Handler is made per connection; the defaults keep a
    # handler that never authenticated from carrying anyone's identity.
    user = None
    session_id = None

    def _identity(self):
        """
        The signed-in email if there is one, else BEARER_USER for the
        shared token, else None. Cookie wins when both are present: the
        web UI may send a stored token alongside its cookie, and the
        person is who the cookie says.
        """
        email = self._session_email()

        if email is not None:
            return email

        return BEARER_USER if self._bearer_ok() else None

    def _is_admin(self):
        """
        Admin = a signed-in Google user whose email is in
        ADMIN_GOOGLE_EMAILS. Never the bearer token, and never when
        Google sign-in is off: fails closed.
        """
        return GOOGLE_AUTH_ENABLED and self._session_email() in ADMIN_GOOGLE_EMAILS

    def _require_auth(self, need_business=True):
        """
        Authenticates the caller and picks THE business the rest of the
        request works on: the one the server's records say they belong to.
        With need_business (every data route) a caller with no business, or
        whose business isn't approved/active, is refused with 403 before any
        handler runs -- so a signed-in stranger (registration open) sees
        nothing. Only the registration routes pass need_business=False.
        """
        if self._authorized():
            self.user = self._identity()
            self.session_id = None
            self.business_id = None
            self.business_role = None
            membership = self._membership()

            if membership is not None:
                self.business_role = membership["role"]

                if membership["status"] == "active":
                    self.business_id = membership["business_id"]

            if need_business and self.business_id is None:
                if membership is None:
                    self._send_json({"error": "no_business"}, status=403)
                else:
                    self._send_json(
                        {"error": "business_not_active", "status": membership["status"]},
                        status=403,
                    )

                return False

            if self.business_id is not None:
                inventory_db.set_business(self.business_id, actor=self.user)

            # Pictures are fetched in bulk and the admin pages are not shop
            # activity: neither should open or extend a session.
            if not self.path.startswith(("/product_images/", "/admin")):
                try:
                    self.session_id = sessions.touch(
                        self.user,
                        remote_addr=self.client_address[0],
                        user_agent=self.headers.get("User-Agent"),
                        business_id=self.business_id,
                    )
                except Exception:
                    # Session bookkeeping must never take the app down.
                    pass

            return True

        # Silent before this -- a wrong/missing token just got a 401
        # with no record anywhere. Harmless while this only sits behind
        # a private adb tunnel, but once it's a public EC2 endpoint,
        # someone probing it with bad tokens should leave a trail.
        monitoring.record_auth_failure(self.path, self.client_address[0])
        self._send_json({"error": "unauthorized"}, status=401)
        return False

    def _require_admin(self, page=False):
        """
        401 if not signed in at all, 403 if signed in but not an admin.
        `page` makes the refusal a small HTML page (for someone who typed
        /admin into a browser) instead of JSON; the status code is the
        same either way. A 403 is recorded like a 401 is -- somebody
        poking at an admin URL they shouldn't is worth a trail.
        """
        if not self._authorized():
            monitoring.record_auth_failure(self.path, self.client_address[0])

            if page:
                self._send_html(ADMIN_REFUSAL_PAGE.format(
                    title="Sign in required",
                    message="Open the app and sign in with an admin Google account.",
                ), status=401)
            else:
                self._send_json({"error": "unauthorized"}, status=401)

            return False

        if not self._is_admin():
            monitoring.record_auth_failure(
                self.path, self.client_address[0],
                status_code=403, email=self._identity(),
            )

            if page:
                self._send_html(ADMIN_REFUSAL_PAGE.format(
                    title="Admins only",
                    message="This account doesn't have admin access.",
                ), status=403)
            else:
                self._send_json({"error": "forbidden"}, status=403)

            return False

        self.user = self._session_email()
        return True

    def _send_html(self, body_text, status=200, extra_headers=()):
        body = body_text.encode("utf-8")

        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))

        for name, value in extra_headers:
            self.send_header(name, value)

        # Without this, mobile Chrome has repeatedly served a stale
        # cached copy of this page after a real update on the server --
        # confirmed twice during development. This is a single-owner
        # tool mid-active-development, not a high-traffic site; the
        # cost of never caching the page is irrelevant next to the
        # cost of the owner not seeing a fix that's actually live.
        self.send_header("Cache-Control", "no-store, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path, content_type):
        body = path.read_bytes()

        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._send_html(WEB_INDEX)
            return

        url = urlparse(self.path)

        if url.path in WEB_PAGES:
            self._send_html(WEB_PAGES[url.path])
            return

        if url.path == "/admin":
            if self._require_admin(page=True):
                self._send_html(WEB_ADMIN)

            return

        if url.path.startswith("/admin/api/"):
            if self._require_admin():
                self._handle_admin_api(url.path, parse_qs(url.query))

            return

        # Public on purpose: the page needs these before it can know
        # whether to show the Google button or the app. Neither reveals
        # anything beyond "is Google sign-in on, and am I signed in".
        if self.path == "/auth/config":
            self._send_json(
                {"google_client_id": GOOGLE_CLIENT_ID if GOOGLE_AUTH_ENABLED else None}
            )
            return

        if self.path == "/auth/me":
            email = self._session_email()
            payload = {"signed_in": email is not None or self._bearer_ok(), "email": email}

            # Only present for an admin, so the page can show its Admin
            # link; absent (not false) for everyone else.
            if GOOGLE_AUTH_ENABLED and email in ADMIN_GOOGLE_EMAILS:
                payload["admin"] = True
                payload["shops_waiting"] = business.count_pending()

            self._send_json(payload)
            return

        # Which business the signed-in person works for (if any), for the
        # page to choose between the app, the registration form and a
        # "waiting for approval" note. Registration is the one thing a
        # signed-in person with no business may do, so this route and
        # POST /business/register don't demand one.
        if url.path == "/business/me" and self.command == "GET":
            if self._require_auth(need_business=False):
                self._handle_business_me()

            return

        if not self._require_auth():
            return

        if self.path.startswith("/product_images/"):
            self._handle_product_image()
            return

        if self._route_business_get(url):
            return

        # These three show EVERY user's activity (all conversations, all
        # spend), so a signed-in non-admin must not read them. The bearer
        # token keeps access: it is how scripts/curl already use them.
        if self.path in ("/usage", "/transcript", "/stats") and not (
            self._bearer_ok() or self._is_admin()
        ):
            self._send_json({"error": "forbidden"}, status=403)
            return

        if self.path == "/health":
            self._send_json({"status": "ok", "turns": len(histories.get(self.user, []))})
        elif self.path == "/inventory":
            # Dedicated structured view, bypassing the LLM entirely --
            # a real table + totals is more reliably "human readable"
            # than hoping a chat reply formats a long list nicely, and
            # it's free (no LLM call) and always exactly up to date.
            self._send_json(inventory_overview())
        elif self.path == "/usage":
            # Cumulative LLM spend across this deployment's whole
            # lifetime (persisted in usage.db, survives restarts) --
            # see agent/usage_tracker.py. Numbers are an estimate from
            # a local pricing table, not pulled live from the provider.
            self._send_json(usage_tracker.totals())
        elif self.path == "/transcript":
            # The continuous saved conversation log -- see
            # agent/transcript_log.py. Every /chat and /upload turn,
            # in order, with model/tokens/cost per turn.
            self._send_json({"turns": read_transcript()})
        elif self.path == "/stats":
            # Backend-only system-health view: auth failures, request
            # failure rate, bulk-import accept/reject rate. Deliberately
            # never called from web/index.html -- this is for checking
            # on the system, not something the shop owner's app shows.
            self._send_json(monitoring.stats())
        else:
            self._send_json({"error": "not found"}, status=404)

    # ------------------------------------------------------------------
    # Businesses, the guided sale and bills. Every handler below runs
    # after _require_auth has fixed self.business_id from the server's own
    # records; none of them reads a business id from the request.
    # ------------------------------------------------------------------

    BILL_PATH = re.compile(r"^/bills/(\d{1,12})(?:/(view|pdf))?$")

    def _is_business_admin(self):
        return self.business_role == business.ROLE_ADMIN

    def _require_business_admin(self):
        if not self._is_business_admin():
            self._send_json({"error": "forbidden"}, status=403)
            return False

        return True

    def _business_payload(self):
        """The caller's business as the page needs it. Admins also get the
        details they can edit; operators just what they need to sell."""
        membership = self._membership()

        if membership is None:
            return None

        details = business.get_business(membership["business_id"])
        payload = {
            "id": details["id"], "name": details["name"], "status": details["status"],
            "role": membership["role"], "profile_complete": business.profile_complete(details),
            "default_tax_rate": details["default_tax_rate"], "bill_prefix": details["bill_prefix"],
        }

        if membership["role"] == business.ROLE_ADMIN:
            payload["details"] = details

        return payload

    def _handle_business_me(self):
        self._send_json({
            "email": self.user,
            "business": self._business_payload(),
            "can_register": bool(
                self._session_email() is not None
                and self._membership() is None
                and ALLOW_BUSINESS_REGISTRATION
            ),
        })

    def _route_business_get(self, url):
        """GET routes of the business / sale / bills features. True if handled."""
        path = url.path
        query = parse_qs(url.query)

        if path == "/business/members":
            if self._require_business_admin():
                self._send_json({
                    "members": business.list_members(
                        self.business_id, ALLOWED_GOOGLE_EMAILS, ADMIN_GOOGLE_EMAILS
                    ),
                })

            return True

        if path == "/sale/config":
            self._send_json({"business": self._business_payload()})
            return True

        if path == "/sale/search":
            term = (query.get("q") or [""])[0][:100]
            items = inventory_db.suggest_items(term)
            self._send_json({"items": [
                {
                    "id": item["id"], "name": item["name"], "category": item["category"],
                    "unit": item["unit"], "current_quantity": item["current_quantity"],
                    "sale_price": item["sale_price"],
                }
                for item in items
            ]})
            return True

        if path == "/bills":
            try:
                offset = int((query.get("offset") or ["0"])[0])
            except ValueError:
                offset = 0

            self._send_json({"bills": billing.list_bills(limit=50, offset=offset)})
            return True

        match = self.BILL_PATH.match(path)

        if match:
            self._handle_bill(int(match.group(1)), match.group(2))
            return True

        return False

    def _handle_bill(self, bill_id, view):
        # Same answer whether the bill doesn't exist or belongs to another
        # business: get_bill only looks inside the caller's own.
        bill = billing.get_bill(bill_id)

        if bill is None:
            self._send_json({"error": "not found"}, status=404)
            return

        if view is None:
            self._send_json(bill)
        elif view == "view":
            body = bill_render.render_html(bill, pdf_url=f"/bills/{bill_id}/pdf")
            self._send_html(
                body,
                extra_headers=[(
                    "Content-Security-Policy",
                    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:",
                )],
            )
        else:
            data = bill_render.render_pdf(bill)
            name = re.sub(r"[^A-Za-z0-9_.-]", "_", bill["bill_number"])

            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Disposition", f'inline; filename="{name}.pdf"')
            self.send_header("Cache-Control", "private, no-store")
            self.end_headers()
            self.wfile.write(data)

    def _route_business_post(self):
        """POST routes of the business / sale features. True if handled."""
        if self.path == "/business/update":
            if self._require_business_admin():
                self._handle_business_update()

            return True

        if self.path in ("/business/members/add", "/business/members/remove"):
            if self._require_business_admin():
                self._handle_members(add=self.path.endswith("/add"))

            return True

        if self.path == "/sale/finalize":
            self._handle_sale_finalize()
            return True

        return False

    def _json_or_400(self):
        try:
            body = self._read_json_body()
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            self._send_json({"error": "invalid JSON body"}, status=400)
            return None

        if not isinstance(body, dict):
            self._send_json({"error": "invalid JSON body"}, status=400)
            return None

        return body

    def _handle_business_register(self):
        # A real Google identity is needed (the shared token is not a
        # person), and anyone who already belongs to a business can't.
        email = self._session_email()

        if email is None:
            self._send_json({"error": "forbidden"}, status=403)
            return

        if not ALLOW_BUSINESS_REGISTRATION:
            self._send_json({"error": "Registering a new business isn't open on this server."}, status=403)
            return

        if int(self.headers.get("Content-Length", 0)) > 16384:
            self._send_json({"error": "request too large"}, status=413)
            return

        body = self._json_or_400()

        if body is None:
            return

        try:
            registered = business.register_business(email, body, env_allowed=ALLOWED_GOOGLE_EMAILS)
        except business.BusinessError as exc:
            self._send_json({"error": str(exc)}, status=400)
            return

        monitoring.record_request_outcome(
            "business_register", "completed", user_email=self.user, session_id=self.session_id,
        )
        self._send_json({"business": {
            "id": registered["id"], "name": registered["name"], "status": registered["status"],
        }}, status=201)

    def _handle_business_update(self):
        body = self._json_or_400()

        if body is None:
            return

        try:
            updated = business.update_business(self.business_id, body, actor=self.user)
        except business.BusinessError as exc:
            self._send_json({"error": str(exc)}, status=400)
            return

        self._send_json({"business": updated})

    def _handle_members(self, add):
        body = self._json_or_400()

        if body is None:
            return

        try:
            if add:
                result = business.add_member(
                    self.business_id, body.get("email"), body.get("role") or business.ROLE_OPERATOR,
                    actor=self.user, env_allowed=ALLOWED_GOOGLE_EMAILS,
                )
            else:
                result = business.remove_member(
                    self.business_id, body.get("email"), actor=self.user,
                    env_admins=ADMIN_GOOGLE_EMAILS,
                )
        except business.BusinessError as exc:
            self._send_json({"error": str(exc)}, status=400)
            return

        self._send_json(result)

    def _handle_sale_finalize(self):
        """
        The guided sale panel's Finalize/Done. The browser sends the lines
        the person built (item ids, quantities, prices, discounts), the tax
        rate and the optional buyer; billing.finalize_sale re-prices and
        re-checks everything and writes the bill, the ledger entries and the
        stock reduction in one transaction. Goes through tool_manager like
        every other write (logged, approval-checked), with the buyer's
        details redacted from everything that is written down about the call.
        """
        if int(self.headers.get("Content-Length", 0)) > 262144:
            self._send_json({"error": "request too large"}, status=413)
            return

        body = self._json_or_400()

        if body is None:
            return

        # Deliberately not the buyer's name or anything typed by them.
        run_logger = RunLogger(
            "[guided sale: finalize]",
            user=self.user, session_id=self.session_id, business_id=self.business_id,
            endpoint="sale_finalize",
        )
        tool_manager = _tool_manager(run_logger)

        result = tool_manager.execute("finalize_sale", {
            "lines": body.get("lines"),
            "tax_rate": body.get("tax_rate"),
            "buyer": body.get("buyer"),
            "request_id": body.get("request_id"),
        })

        ok = bool(result.get("success"))
        run_logger.finalize("completed" if ok else "failed")
        monitoring.record_request_outcome(
            "sale_finalize", "completed" if ok else "failed",
            user_email=self.user, session_id=self.session_id, business_id=self.business_id,
            run_id=run_logger.run_id, duration_seconds=run_logger.trace["duration_seconds"],
        )

        if not ok:
            self._send_json({"error": result.get("error") or "failed"}, status=400)
            return

        bill = result["output"]
        self._send_json({
            "bill": bill,
            "view_url": f"/bills/{bill['bill_id']}/view",
            "pdf_url": f"/bills/{bill['bill_id']}/pdf",
        }, status=200 if bill.get("already_created") else 201)

    def _handle_auth_google(self):
        """
        Exchanges a Google ID token (from the sign-in button) for this
        app's own session cookie -- if, and only if, the verified email is
        on the allowlist, belongs to a business's team, or registration is
        open. Public by necessity (it's how you sign in), so the body is
        size-capped and every failure is recorded.
        """
        if not GOOGLE_AUTH_ENABLED:
            self._send_json({"error": "Google sign-in is not configured"}, status=503)
            return

        if int(self.headers.get("Content-Length", 0)) > 16384:
            self._send_json({"error": "request too large"}, status=413)
            return

        try:
            body = self._read_json_body()
        except json.JSONDecodeError:
            self._send_json({"error": "invalid JSON body"}, status=400)
            return

        try:
            email = verify_google_credential(body.get("credential"), GOOGLE_CLIENT_ID)
        except ValueError:
            monitoring.record_auth_failure(self.path, self.client_address[0])
            monitoring.record_sign_in(None, "invalid", self.client_address[0])
            self._send_json({"error": "Google sign-in could not be verified"}, status=401)
            return
        except Exception:
            # Not the caller's fault -- e.g. couldn't fetch Google's keys.
            self._send_json({"error": "couldn't reach Google to verify sign-in"}, status=502)
            return

        if not self._sign_in_allowed(email):
            monitoring.record_auth_failure(
                self.path, self.client_address[0], status_code=403, email=email
            )
            monitoring.record_sign_in(email, "blocked", self.client_address[0])
            self._send_json(
                {"error": f"{email} is not allowed to use this app"}, status=403
            )
            return

        monitoring.record_sign_in(email, "ok", self.client_address[0])

        try:
            sessions.touch(
                email,
                remote_addr=self.client_address[0],
                user_agent=self.headers.get("User-Agent"),
            )
        except Exception:
            pass

        session = make_session(email, SESSION_SECRET, SESSION_TTL_SECONDS)
        self._send_json(
            {"signed_in": True, "email": email},
            extra_headers=[self._session_cookie_header(session, SESSION_TTL_SECONDS)],
        )

    def do_POST(self):
        # Public: signing in can't require already being signed in. Signing
        # out is harmless to anyone (it only clears the caller's own cookie).
        if self.path == "/auth/google":
            self._handle_auth_google()
            return

        if self.path == "/auth/logout":
            self._send_json(
                {"signed_in": False},
                extra_headers=[self._session_cookie_header("", 0)],
            )
            return

        # System admin's decision on a pending business (approve / reject /
        # suspend / reactivate). Not a shop route: _require_admin applies the
        # same CSRF-header rule as every cookie-authenticated write.
        if self.path == "/admin/api/business/decide":
            if self._require_admin():
                self._handle_business_decide()

            return

        if self.path == "/business/register":
            if self._require_auth(need_business=False):
                self._handle_business_register()

            return

        if not self._require_auth():
            return

        if self._route_business_post():
            return

        if self.path == "/chat":
            self._handle_chat()
        elif self.path == "/actions/confirm":
            self._handle_actions_confirm()
        elif self.path == "/actions/cancel":
            self._handle_actions_cancel()
        elif self.path == "/upload":
            self._handle_upload()
        elif self.path == "/import/confirm":
            self._handle_import_confirm()
        elif self.path == "/import/cancel":
            self._handle_import_cancel()
        elif self.path == "/inventory/adjust-stock":
            self._handle_inventory_tool("adjust_stock")
        elif self.path == "/inventory/set-price":
            self._handle_inventory_tool("set_price")
        elif self.path == "/item/photo":
            self._handle_item_photo()
        elif self.path == "/item/confirm-add":
            self._handle_item_confirm_add()
        elif self.path == "/item/reject-add":
            self._handle_item_reject_add()
        elif self.path == "/feedback":
            self._handle_feedback()
        else:
            self._send_json({"error": "not found"}, status=404)

    def _read_json_body(self):
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw)

    def _handle_chat(self):
        try:
            body = self._read_json_body()
        except json.JSONDecodeError:
            self._send_json({"error": "invalid JSON body"}, status=400)
            return

        user_input = (body.get("message") or "").strip()

        if not user_input:
            self._send_json({"error": "missing 'message'"}, status=400)
            return

        if len(user_input) > MAX_CHAT_CHARS:
            self._send_json({
                "reply": "Yeh message bahut lamba hai. Thoda chhota karke bolo.",
                "status": "too_long",
            })
            return

        # How the message arrived, as reported by the page: "voice" when it
        # came from the mic button, else "text". Anything else (or a
        # client that doesn't say, like curl) is recorded as unknown.
        input_mode = body.get("input_mode")

        if input_mode not in ("voice", "text"):
            input_mode = None

        with _chat_lock(self.user):
            # A normal reply rather than an error, so it is also read aloud.
            if not usage_tracker.reserve_ai_use(self.business_id, "message", AI_MESSAGES_PER_DAY):
                self._send_json({
                    "reply": f"Aaj ke {AI_MESSAGES_PER_DAY} messages poore ho gaye, kal phir baat "
                    "karte hain. Tab tak Stock aur Bills se kaam kar sakte ho.",
                    "status": "limited",
                })
                return

            self._run_chat(user_input, input_mode)

    def _run_chat(self, user_input, input_mode):
        history = histories.get(self.user, [])

        run_logger = RunLogger(
            user_input, user=self.user, session_id=self.session_id, business_id=self.business_id,
            endpoint="chat"
        )
        responder = Responder()
        responder.set_logger(run_logger)

        image_path = None
        items = None
        pending_new_item = None
        proposed = None
        ui_action = None

        try:
            result = responder.respond(user_input, history=history)
            reply = result["reply"]
            image_path = result.get("image_path")
            items = result.get("items")
            pending_new_item = result.get("pending_new_item")
            ui_action = result.get("ui_action")

            if result.get("pending_actions"):
                proposed = pending_actions.store(
                    self.user, self.business_id, result["pending_actions"]
                )

            status = "completed"
        except Exception as exc:
            reply = f"Something went wrong: {exc}"
            status = "failed"

        run_logger.finalize(status)
        latency = run_logger.trace["duration_seconds"]
        monitoring.record_request_outcome(
            "chat", status,
            user_email=self.user, session_id=self.session_id, business_id=self.business_id,
            run_id=run_logger.run_id, duration_seconds=latency,
        )

        # The continuous, human-readable conversation record (separate
        # from the detailed per-request trace run_logger just wrote) --
        # see transcript_log.py. A turn can involve more than one LLM
        # call (tool-calling loop iterations), so these are the run's
        # summed totals, not a single call's.
        append_turn(
            user_input,
            reply,
            status,
            DEFAULT_MODEL,
            run_logger.trace["total_prompt_tokens"],
            run_logger.trace["total_completion_tokens"],
            run_logger.trace["total_cost_usd"],
            user=self.user,
            session_id=self.session_id,
            business_id=self.business_id,
            run_id=run_logger.run_id,
            latency_seconds=latency,
            input_mode=input_mode,
        )

        history.append({"user_input": user_input, "reply": reply})
        histories[self.user] = history

        self._send_json(
            {
                "reply": reply,
                "status": status,
                "run_id": run_logger.run_id,
                "image_url": f"/product_images/{image_path.split('/')[-1]}"
                if image_path
                else None,
                "items": _serialize_item_list(items),
                "pending_new_item": pending_new_item,
                "pending_actions": proposed,
                "ui_action": ui_action,
            }
        )

        # After the reply has gone out: summarizing is another LLM call, and
        # if it fails the person must still see that their sale was recorded
        # (or they'd send it again). It is retried on their next message.
        try:
            histories[self.user] = compact_history(
                history,
                keep_recent=KEEP_RECENT_TURNS,
                trigger_at=COMPACT_TRIGGER_TURNS,
                logger=run_logger,
            )
        except Exception as exc:
            print(f"Couldn't summarize older chat turns: {exc}")

    def _handle_admin_api(self, path, query):
        """
        Read-only JSON for the admin dashboard (web/admin.html). Already
        past _require_admin by the time this runs. All computation lives in
        agent/admin_metrics.py; this only parses the query string.
        """
        try:
            days = int((query.get("days") or ["30"])[0])
        except ValueError:
            days = 30

        # 0 means "all time"; anything else is clamped to a sane window.
        days = 0 if days <= 0 else min(days, 3650)

        who = {"allowed_emails": ALLOWED_GOOGLE_EMAILS, "admin_emails": ADMIN_GOOGLE_EMAILS}

        if path == "/admin/api/businesses":
            self._send_json({
                "businesses": business.list_businesses(),
                "registration_open": bool(ALLOW_BUSINESS_REGISTRATION),
                "ai_used_today": usage_tracker.ai_use_today(),
                "ai_limits": {"message": AI_MESSAGES_PER_DAY, "scan": AI_SCANS_PER_DAY},
            })
        elif path == "/admin/api/overview":
            overview = admin_metrics.overview(days=days, **who)
            self._label_users_with_business(overview.get("users", []))
            self._send_json(overview)
        elif path == "/admin/api/user":
            email = (query.get("email") or [""])[0]

            if not email:
                self._send_json({"error": "missing 'email'"}, status=400)
                return

            self._send_json(admin_metrics.user_detail(email, days=days, **who))
        elif path == "/admin/api/turn":
            run_id = (query.get("run_id") or [""])[0]

            if not RUN_ID_PATTERN.match(run_id):
                self._send_json({"error": "invalid 'run_id'"}, status=400)
                return

            detail = admin_metrics.turn_detail(run_id)

            if detail is None:
                self._send_json({"error": "not found"}, status=404)
            else:
                self._send_json(detail)
        else:
            self._send_json({"error": "not found"}, status=404)

    @staticmethod
    def _label_users_with_business(rows):
        """Adds the name of the business each user row belongs to (today's
        membership, from the server's own records) for the dashboard."""
        names = business.business_names()

        for row in rows:
            email = row.get("email") or ""

            if email == BEARER_USER:
                member = business.legacy_membership()
            elif "@" in email:
                member = business.membership_for(email, ALLOWED_GOOGLE_EMAILS, ADMIN_GOOGLE_EMAILS)
            else:
                member = None

            row["business"] = names.get(member["business_id"]) if member else None

    def _handle_business_decide(self):
        body = self._json_or_400()

        if body is None:
            return

        business_id = body.get("business_id")

        if isinstance(business_id, bool) or not isinstance(business_id, int):
            self._send_json({"error": "invalid 'business_id'"}, status=400)
            return

        try:
            decided = business.decide_business(
                business_id, body.get("decision"), actor=self.user, note=body.get("note"),
            )
        except business.BusinessError as exc:
            self._send_json({"error": str(exc)}, status=400)
            return

        self._send_json({"business": decided})

    def _handle_product_image(self):
        """
        Serves a product picture (see agent/pdf_images.py -- saved
        under product_images/ during a catalog import, path stored on
        the item as image_path). Auth-gated like everything else;
        since a plain <img src> can't send an Authorization header,
        the web UI fetches this with a real authenticated request and
        turns the response into a blob URL instead -- see
        web/index.html's loadAuthenticatedImage().

        Filename only, no path separators -- this serves exclusively
        out of IMAGE_DIR, never anything else on disk.
        """
        filename = self.path[len("/product_images/"):]

        if "/" in filename or "\\" in filename or ".." in filename:
            self._send_json({"error": "invalid filename"}, status=400)
            return

        path = IMAGE_DIR / filename

        # A picture is only served to the business whose item uses it.
        if not inventory_db.image_belongs_to_current_business(filename):
            self._send_json({"error": "not found"}, status=404)
            return

        if not path.is_file():
            self._send_json({"error": "not found"}, status=404)
            return

        content_type = IMAGE_CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")
        self._send_file(path, content_type)

    def _handle_actions_confirm(self):
        """
        The person pressed Confirm (or said yes) on a change the chat
        proposed. The only place a chat request changes the inventory.
        """
        body = self._json_or_400()

        if body is None:
            return

        run_logger = RunLogger(
            "[chat change confirmed]",
            user=self.user, session_id=self.session_id, business_id=self.business_id,
            endpoint="chat",
        )

        try:
            results, newly_run = pending_actions.confirm(
                body.get("id"), self.user, self.business_id,
                _tool_manager(run_logger).execute, prices=body.get("prices"),
            )
        except pending_actions.PendingError as exc:
            self._send_json({"error": str(exc)}, status=409)
            return

        saved = [r for r in results if r["ok"]]

        if newly_run:
            status = "completed" if len(saved) == len(results) else "failed"
            run_logger.finalize(status)
            monitoring.record_request_outcome(
                "chat_confirm", status,
                user_email=self.user, session_id=self.session_id, business_id=self.business_id,
                run_id=run_logger.run_id, duration_seconds=run_logger.trace["duration_seconds"],
            )

        ids = list(dict.fromkeys(r["item_id"] for r in saved))
        items = inventory_db.refresh_items([{"id": item_id} for item_id in ids])
        self._send_json({"results": results, "items": _serialize_item_list(items)})

        if newly_run:
            self._remember("[The owner confirmed]", "; ".join(
                f"{r['label']} {r['item']}: " + ("saved" if r["ok"] else f"NOT saved, {r['error']}")
                for r in results
            ))

    def _handle_actions_cancel(self):
        body = self._json_or_400()

        if body is None:
            return

        try:
            pending_actions.cancel(body.get("id"), self.user, self.business_id)
        except pending_actions.PendingError as exc:
            self._send_json({"error": str(exc)}, status=409)
            return

        self._send_json({"status": "cancelled"})
        self._remember("[The owner cancelled]", "Nothing was changed.")

    def _remember(self, user_input, reply):
        """Tells the assistant's next turn what happened to its proposal."""
        with _chat_lock(self.user):
            histories.setdefault(self.user, []).append({"user_input": user_input, "reply": reply})

    def _handle_upload(self):
        """
        Reads a file (text/CSV, PDF, or photo) and extracts candidate
        inventory actions from it -- does NOT write anything to
        inventory.db. See agent/import_extractor.py. The owner reviews
        the returned items in the web UI and POSTs them to
        /import/confirm to actually apply them.
        """
        try:
            body = self._read_json_body()
        except json.JSONDecodeError:
            self._send_json({"error": "invalid JSON body"}, status=400)
            return

        filename = (body.get("filename") or "").lower()
        mime_type = body.get("mime_type") or ""
        content_b64 = body.get("content_base64") or ""
        # Optional: "buy" or "sale", set by the owner in the web UI
        # before picking the file. When present this overrides the
        # model's own judgment about transaction direction entirely --
        # see import_extractor.py's HINT_INSTRUCTIONS.
        hint = body.get("hint") or None

        if not content_b64:
            self._send_json({"error": "missing 'content_base64'"}, status=400)
            return

        try:
            raw_bytes = base64.b64decode(content_b64)
        except Exception:
            self._send_json({"error": "invalid base64 content"}, status=400)
            return

        if not usage_tracker.reserve_ai_use(self.business_id, "scan", AI_SCANS_PER_DAY):
            self._send_json(
                {"error": f"Your shop has used today's {AI_SCANS_PER_DAY} scans. Try again tomorrow, or add stock by hand."},
                status=429,
            )
            return

        run_logger = RunLogger(
            f"[upload: {filename or mime_type or 'unnamed file'}]",
            user=self.user, session_id=self.session_id, business_id=self.business_id,
            endpoint="upload",
        )

        try:
            if filename.endswith(".pdf") or mime_type == "application/pdf":
                result = extract_from_pdf(raw_bytes, logger=run_logger, hint=hint)
            elif mime_type.startswith("image/") or filename.endswith(
                (".jpg", ".jpeg", ".png", ".webp", ".heic")
            ):
                result = extract_from_image(
                    raw_bytes, mime_type or "image/jpeg", logger=run_logger, hint=hint
                )
            else:
                # Plain text/CSV -- anything else falls through here too,
                # which just means the model sees raw bytes decoded as
                # text and likely returns an empty/explained result
                # rather than crashing.
                text = raw_bytes.decode("utf-8", errors="replace")
                result = extract_from_text(text, logger=run_logger, hint=hint)
        except Exception as exc:
            run_logger.log_event(
                "upload_failed", f"Extraction raised: {exc}", level="error"
            )
            run_logger.finalize("failed")
            monitoring.record_request_outcome(
                "upload", "failed",
                user_email=self.user, session_id=self.session_id, business_id=self.business_id,
                run_id=run_logger.run_id,
                duration_seconds=run_logger.trace["duration_seconds"],
            )
            self._send_json({"error": f"Couldn't read that file: {exc}"}, status=500)
            return

        run_logger.log_event(
            "extraction_result",
            f"Extracted {len(result.get('items', []))} item(s): {result.get('summary', '')}",
        )
        run_logger.finalize("completed")
        latency = run_logger.trace["duration_seconds"]
        monitoring.record_request_outcome(
            "upload", "completed",
            user_email=self.user, session_id=self.session_id, business_id=self.business_id,
            run_id=run_logger.run_id, duration_seconds=latency,
        )

        append_turn(
            f"[upload: {filename or mime_type or 'unnamed file'}]",
            result.get("summary", ""),
            "completed",
            DEFAULT_MODEL,
            run_logger.trace["total_prompt_tokens"],
            run_logger.trace["total_completion_tokens"],
            run_logger.trace["total_cost_usd"],
            user=self.user,
            session_id=self.session_id,
            business_id=self.business_id,
            run_id=run_logger.run_id,
            latency_seconds=latency,
            kind="upload",
        )

        self._send_json(result)

    def _handle_import_confirm(self):
        """
        Actually applies a list of extracted items (as returned by
        /upload, after the owner has reviewed/confirmed them in the web
        UI) -- the only place in the import flow that writes real
        inventory data.
        """
        try:
            body = self._read_json_body()
        except json.JSONDecodeError:
            self._send_json({"error": "invalid JSON body"}, status=400)
            return

        items = body.get("items")

        if not isinstance(items, list) or not items:
            self._send_json({"error": "missing/empty 'items' list"}, status=400)
            return

        run_logger = RunLogger(
            "[bulk import confirm]",
            user=self.user, session_id=self.session_id, business_id=self.business_id,
            endpoint="import_confirm",
        )
        tool_manager = _tool_manager(run_logger)

        results = apply_import_items(items, tool_manager)

        run_logger.finalize("completed")
        monitoring.record_import_outcome(
            "confirmed", len(items), user_email=self.user, session_id=self.session_id
        )

        self._send_json({"results": results})

    def _handle_inventory_tool(self, tool_name):
        """
        Direct stock/price edits from the inventory table view -- same
        "bypass the LLM entirely" reasoning as GET /inventory itself:
        this is a structured, deterministic edit the owner is making
        right there in the table, not a natural-language request that
        needs resolving, so routing it through a whole chat turn would
        just be slower and less certain for no benefit. Goes through
        the same tool_manager as the chat flow (not inventory_db
        directly), so it gets the same logging and stays the single
        choke point for every inventory-changing action.
        """
        try:
            body = self._read_json_body()
        except json.JSONDecodeError:
            self._send_json({"error": "invalid JSON body"}, status=400)
            return

        item = (body.get("item") or "").strip()

        if not item:
            self._send_json({"error": "missing 'item'"}, status=400)
            return

        arguments = {"item": item}

        if tool_name == "adjust_stock":
            arguments["new_quantity"] = body.get("new_quantity")
            arguments["reason"] = body.get("reason")
        elif tool_name == "set_price":
            arguments["cost_price"] = body.get("cost_price")
            arguments["sale_price"] = body.get("sale_price")

        run_logger = RunLogger(
            f"[inventory table: {tool_name}]",
            user=self.user, session_id=self.session_id, business_id=self.business_id,
            endpoint=f"table_{tool_name}",
        )
        tool_manager = _tool_manager(run_logger)

        result = tool_manager.execute(tool_name, arguments)

        run_logger.finalize("completed" if result.get("success") else "failed")
        monitoring.record_request_outcome(
            f"inventory_{tool_name}", "completed" if result.get("success") else "failed",
            user_email=self.user, session_id=self.session_id, business_id=self.business_id,
            run_id=run_logger.run_id,
            duration_seconds=run_logger.trace["duration_seconds"],
        )

        if result.get("success"):
            self._send_json({"output": result.get("output")})
        else:
            self._send_json({"error": result.get("error") or "failed"}, status=400)

    def _handle_item_photo(self):
        """
        Attaches a photo the owner took/picked on their phone to an
        existing item, replacing its current picture. Direct table
        action like the stock/price edits (no LLM involved): the file is
        saved under product_images/ with a random name and the item's
        image_path is pointed at it through the same tool_manager choke
        point as every other inventory change.
        """
        try:
            body = self._read_json_body()
        except json.JSONDecodeError:
            self._send_json({"error": "invalid JSON body"}, status=400)
            return

        item = (body.get("item") or "").strip()

        if not item:
            self._send_json({"error": "missing 'item'"}, status=400)
            return

        try:
            data = base64.b64decode(body.get("content_base64") or "", validate=True)
        except Exception:
            self._send_json({"error": "invalid base64 content"}, status=400)
            return

        if not data:
            self._send_json({"error": "missing 'content_base64'"}, status=400)
            return

        if len(data) > MAX_PHOTO_BYTES:
            self._send_json({"error": "photo is too large"}, status=413)
            return

        extension = _sniff_image_extension(data)

        if extension is None:
            self._send_json({"error": "not a JPEG, PNG or WebP image"}, status=400)
            return

        IMAGE_DIR.mkdir(parents=True, exist_ok=True)
        filename = f"{uuid.uuid4().hex}{extension}"

        run_logger = RunLogger(
            "[inventory table: set_image]",
            user=self.user, session_id=self.session_id, business_id=self.business_id,
            endpoint="table_set_image",
        )
        tool_manager = _tool_manager(run_logger)

        result = tool_manager.execute(
            "set_image", {"item": item, "image_path": f"product_images/{filename}"}
        )

        if result.get("success"):
            # Written only once the item is known to exist, so a bad
            # item name can't leave orphan files behind.
            (IMAGE_DIR / filename).write_bytes(data)

        run_logger.finalize("completed" if result.get("success") else "failed")
        monitoring.record_request_outcome(
            "inventory_set_image", "completed" if result.get("success") else "failed",
            user_email=self.user, session_id=self.session_id, business_id=self.business_id,
            run_id=run_logger.run_id,
            duration_seconds=run_logger.trace["duration_seconds"],
        )

        if result.get("success"):
            self._send_json({"output": result.get("output")})
        else:
            self._send_json({"error": result.get("error") or "failed"}, status=400)

    def _handle_item_confirm_add(self):
        """
        Actually writes a new item that responder.py held back pending
        owner review (see its add_item interception) -- the owner
        tapped Accept on the proposal card in the chat UI. Takes
        whatever arguments add_item itself accepts (name required,
        everything else optional), bypassing the LLM entirely since
        there's nothing left to resolve -- the owner already reviewed
        the exact values.
        """
        try:
            body = self._read_json_body()
        except json.JSONDecodeError:
            self._send_json({"error": "invalid JSON body"}, status=400)
            return

        if not (body.get("name") or "").strip():
            self._send_json({"error": "missing 'name'"}, status=400)
            return

        run_logger = RunLogger(
            "[new item confirmed by owner]",
            user=self.user, session_id=self.session_id, business_id=self.business_id,
            endpoint="confirm_add",
        )
        tool_manager = _tool_manager(run_logger)

        result = tool_manager.execute("add_item", body)

        run_logger.finalize("completed" if result.get("success") else "failed")
        monitoring.record_request_outcome(
            "item_confirm_add", "completed" if result.get("success") else "failed",
            user_email=self.user, session_id=self.session_id, business_id=self.business_id,
            run_id=run_logger.run_id,
            duration_seconds=run_logger.trace["duration_seconds"],
        )

        if result.get("success"):
            self._send_json({"output": result.get("output")})
        else:
            self._send_json({"error": result.get("error") or "failed"}, status=400)

    def _handle_item_reject_add(self):
        """
        Fire-and-forget signal that the owner rejected a proposed new
        item -- nothing to undo (it was never written), purely a
        quality record, same reasoning as /import/cancel.
        """
        try:
            body = self._read_json_body()
        except json.JSONDecodeError:
            body = {}

        monitoring.record_request_outcome(
            "item_reject_add", "rejected",
            user_email=self.user, session_id=self.session_id, business_id=self.business_id,
        )
        self._send_json({"status": "noted"})

    def _handle_feedback(self):
        """
        A thumbs up/down on one assistant reply, from the buttons under it
        in the chat. `run_id` is the one /chat returned. It only feeds
        the admin dashboard's quality section; nothing is changed or sent
        back to the model.
        """
        try:
            body = self._read_json_body()
        except json.JSONDecodeError:
            self._send_json({"error": "invalid JSON body"}, status=400)
            return

        run_id = body.get("run_id")
        raw_rating = body.get("rating")
        rating = (
            {"up": 1, 1: 1, "down": -1, -1: -1}.get(raw_rating)
            if isinstance(raw_rating, (str, int))
            else None
        )

        if not isinstance(run_id, str) or not RUN_ID_PATTERN.match(run_id):
            self._send_json({"error": "invalid 'run_id'"}, status=400)
            return

        if rating is None:
            self._send_json({"error": "'rating' must be 'up' or 'down'"}, status=400)
            return

        monitoring.record_feedback(
            run_id, rating,
            user_email=self.user, session_id=self.session_id,
            comment=body.get("comment"),
        )
        self._send_json({"status": "noted"})

    def _handle_import_cancel(self):
        """
        Fire-and-forget signal from the web UI: the owner reviewed an
        extracted preview and rejected it rather than saving it. This
        is the single most direct quality measurement the bulk-import
        feature has (see monitoring.py) -- it's never surfaced back to
        the owner, purely a backend record of how often extraction is
        actually good enough to use.
        """
        try:
            body = self._read_json_body()
        except json.JSONDecodeError:
            body = {}

        item_count = body.get("item_count")
        monitoring.record_import_outcome(
            "cancelled", item_count, user_email=self.user, session_id=self.session_id
        )
        self._send_json({"status": "noted"})

    def do_DELETE(self):
        if not self._require_auth():
            return

        if self.path == "/history":
            with _chat_lock(self.user):
                histories.pop(self.user, None)

            self._send_json({"status": "cleared"})
        else:
            self._send_json({"error": "not found"}, status=404)

    def log_message(self, format, *args):
        # Quiet by default -- comment out to see request logs.
        pass


def create_server(host, port):
    return ThreadingHTTPServer((host, port), Handler)


def main():
    if not AGENT_API_TOKEN:
        raise SystemExit(
            "Refusing to start: AGENT_API_TOKEN is not set.\n"
            "This server is meant to sit behind a public EC2/ECS endpoint "
            "-- without a token, every /chat, /health, and /history "
            "request would be answered to anyone on the internet, "
            "including the inventory-changing ones. Set AGENT_API_TOKEN "
            "in .env (see .env.example) before running this."
        )

    server = create_server(HOST, PORT)

    print(f"Inventory agent listening on http://{HOST}:{PORT}")
    print(f"LLM provider: {LLM_PROVIDER} (model: {DEFAULT_MODEL})")

    if GOOGLE_AUTH_ENABLED:
        print(f"Google sign-in: ON for {len(ALLOWED_GOOGLE_EMAILS)} allowed email(s)")
    else:
        print(
            "Google sign-in: OFF (needs GOOGLE_CLIENT_ID, ALLOWED_GOOGLE_EMAILS "
            "and SESSION_SECRET) -- bearer token only"
        )

    if ADMIN_GOOGLE_EMAILS and GOOGLE_AUTH_ENABLED:
        print(f"Admin dashboard (/admin): ON for {len(ADMIN_GOOGLE_EMAILS)} admin(s)")
    else:
        print(
            "Admin dashboard (/admin): OFF (needs Google sign-in plus "
            "ADMIN_GOOGLE_EMAILS, each admin also on ALLOWED_GOOGLE_EMAILS)"
        )

    if ALLOW_BUSINESS_REGISTRATION and GOOGLE_AUTH_ENABLED:
        print("Business registration: OPEN (any Google account may register; a system admin approves)")
    else:
        print("Business registration: OFF (set ALLOW_BUSINESS_REGISTRATION=1 to let new businesses register)")

    print('POST /chat {"message": "..."} -> {"reply", "status", "run_id", "image_url"?, "items"?, "ui_action"?}')
    print("GET /business/me, POST /business/register|update, GET /business/members, POST /business/members/add|remove -> businesses and their team")
    print("GET /sale/search?q=, GET /sale/config, POST /sale/finalize -> guided sale, creates a bill")
    print("GET /bills, GET /bills/<id>[/view|/pdf] -> this business's bills")
    print("GET /admin/api/businesses, POST /admin/api/business/decide -> admin: approve / reject / suspend businesses")
    print('POST /feedback {"run_id", "rating": "up"|"down"} -> thumbs on a reply')
    print("GET /admin, GET /admin/api/{overview,user,turn} -> admin-only dashboard")
    print('POST /upload {"filename", "mime_type", "content_base64", "hint"?} -> extracted items (no writes)')
    print('POST /import/confirm {"items": [...]} -> applies them, returns per-item results')
    print("GET /inventory -> full catalog + summary totals (table view)")
    print('POST /inventory/adjust-stock {"item", "new_quantity", "reason"} -> direct stock edit')
    print('POST /inventory/set-price {"item", "cost_price"?, "sale_price"?} -> direct price edit')
    print('POST /item/photo {"item", "content_base64"} -> attaches a product photo (JPEG/PNG/WebP)')
    print('POST /item/confirm-add {...add_item args} -> writes a new item the owner accepted')
    print('POST /item/reject-add -> logs a rejected new-item proposal, writes nothing')
    print("GET /auth/config, GET /auth/me, POST /auth/google, POST /auth/logout -> Google sign-in")
    print("GET /usage -> cumulative LLM calls/tokens/estimated cost, all time")
    print("GET /transcript -> saved conversation log (every /chat and /upload turn)")
    print("GET /stats -> backend-only: auth failures, failure rate, import reject rate")
    print("DELETE /history -> clears conversation history")
    print("AGENT_AUTO_APPROVE=" + os.environ.get("AGENT_AUTO_APPROVE", "0"))

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
