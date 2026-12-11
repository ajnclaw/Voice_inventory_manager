# business.py
#
# Businesses and the people who work for them.
#
# The shop that existed first is business 1. Anyone on the server's
# ALLOWED_GOOGLE_EMAILS belongs to it (the ADMIN_GOOGLE_EMAILS as its admins),
# so nothing about how it was run changes. Every other business registers
# through a form, stays "pending" with no access to any inventory until a
# system admin approves it, and is then run by its own admin, who adds and
# removes the operators.
#
# These functions are the ONE place that works across businesses, so they take
# the business id as an explicit argument and the HTTP layer only ever passes
# the id of the caller's own business -- never one the client chose. Every
# change writes a row to the append-only business_audit table in the same
# transaction.

import json
import re
from datetime import datetime, timezone

from . import config, inventory_db

ROLE_ADMIN = "admin"
ROLE_OPERATOR = "operator"

MAX_MEMBERS = 50
MAX_BUSINESSES_PER_PERSON = 3

EMAIL_PATTERN = re.compile(r"^[^@\s,;<>\"']{1,64}@[^@\s,;<>\"']{1,190}\.[A-Za-z]{2,}$")
PHONE_PATTERN = re.compile(r"^[0-9+()\-\s]{6,20}$")
PREFIX_PATTERN = re.compile(r"^[A-Z0-9]{1,8}$")
# India's tax registration numbers. GSTIN: 2-digit state code, the holder's
# PAN (10 characters), an entity number, a fixed Z and a check character.
GSTIN_PATTERN = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]$")
PAN_PATTERN = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")

# Editable by a business admin. status/created_by/ids are not.
PROFILE_FIELDS = (
    "name", "street", "city", "state", "postal_code", "phone", "email",
    "gstin", "pan", "bill_prefix", "default_tax_rate", "terms",
)


class BusinessError(ValueError):
    """A problem the person can fix (bad input, not allowed). The message is
    safe to show them as it is."""


def _now():
    return datetime.now(timezone.utc).isoformat()


def normalize_email(value):
    email = (value or "").strip().lower()

    if not EMAIL_PATTERN.match(email) or len(email) > 254:
        raise BusinessError("That doesn't look like a valid email address.")

    return email


def _text(value, label, max_len, required=False, multiline=False):
    if not isinstance(value, str):
        text = ""
    elif multiline:
        # Keep line breaks (terms are written as short lines), squeeze the rest.
        text = re.sub(r"\n{3,}", "\n\n", re.sub(r"[ \t]+", " ", value.replace("\r", ""))).strip()
    else:
        text = re.sub(r"\s+", " ", value).strip()

    if required and not text:
        raise BusinessError(f"{label} is required.")

    if len(text) > max_len:
        raise BusinessError(f"{label} is too long (at most {max_len} characters).")

    return text or None


def clean_profile(data, partial=False):
    """
    Validates the business details a person typed. With partial=True only
    the fields present are checked and returned (an edit); otherwise the
    required ones must be there (registration).
    """
    data = data if isinstance(data, dict) else {}
    out = {}

    def take(key, label, max_len, required=False):
        if partial and key not in data:
            return

        out[key] = _text(data.get(key), label, max_len, required, multiline=key == "terms")

    take("name", "Business name", 120, required=True)
    take("street", "Street address", 160, required=True)
    take("city", "City", 80, required=True)
    take("state", "State", 80)
    take("postal_code", "PIN / postal code", 12)
    take("terms", "Terms", 600)

    if not partial or "phone" in data:
        phone = _text(data.get("phone"), "Phone", 20, required=True)

        if phone is not None and not PHONE_PATTERN.match(phone):
            raise BusinessError("Phone number can only have digits, spaces, + ( ) and -.")

        out["phone"] = phone

    if not partial or "email" in data:
        raw = data.get("email")
        out["email"] = normalize_email(raw) if (raw or not partial) else None

    # Optional tax numbers. Typed in any case or with spaces; stored upper
    # case without spaces. Left blank (or cleared) they are simply not printed.
    for key, label, pattern, example in (
        ("gstin", "GSTIN", GSTIN_PATTERN, "27ABCDE1234F1Z5"),
        ("pan", "PAN", PAN_PATTERN, "ABCDE1234F"),
    ):
        if partial and key not in data:
            continue

        raw = data.get(key)
        value = re.sub(r"[\s\-]", "", raw).upper() if isinstance(raw, str) else ""

        if value and not pattern.match(value):
            raise BusinessError(f"{label} doesn't look right. It should look like {example}.")

        out[key] = value or None

    # A GSTIN contains its holder's PAN (characters 3 to 12), so when both
    # are given they must agree. (update_business also checks an edit of just
    # one of them against the one already stored.)
    if out.get("gstin") and out.get("pan") and out["gstin"][2:12] != out["pan"]:
        raise BusinessError("The PAN doesn't match the PAN inside the GSTIN. Check both.")

    if "bill_prefix" in data:
        prefix = (data.get("bill_prefix") or "INV")
        prefix = prefix.strip().upper() if isinstance(prefix, str) else ""

        if not PREFIX_PATTERN.match(prefix):
            raise BusinessError("Bill prefix must be 1 to 8 letters or digits.")

        out["bill_prefix"] = prefix

    if "default_tax_rate" in data:
        try:
            rate = round(float(data.get("default_tax_rate") or 0), 2)
        except (TypeError, ValueError):
            raise BusinessError("Tax rate must be a number.")

        if not 0 <= rate <= 100:
            raise BusinessError("Tax rate must be between 0 and 100.")

        out["default_tax_rate"] = rate

    return out


def _audit(conn, business_id, actor, action, detail=None):
    conn.execute(
        "INSERT INTO business_audit (business_id, actor, action, detail, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (
            business_id, actor, action,
            json.dumps(detail, ensure_ascii=False, default=str) if detail is not None else None,
            _now(),
        ),
    )


def _business_dict(row):
    return {
        "id": row["id"],
        "name": row["name"],
        "street": row["street"],
        "city": row["city"],
        "state": row["state"],
        "postal_code": row["postal_code"],
        "phone": row["phone"],
        "email": row["email"],
        "gstin": row["gstin"],
        "pan": row["pan"],
        "status": row["status"],
        "bill_prefix": row["bill_prefix"],
        "default_tax_rate": row["default_tax_rate"],
        "terms": row["terms"],
        "created_at": row["created_at"],
    }


def get_business(business_id):
    with inventory_db._connect() as conn:
        row = conn.execute("SELECT * FROM businesses WHERE id = ?", (business_id,)).fetchone()

    return _business_dict(row) if row else None


def profile_complete(business):
    """Whether what a bill prints about the seller has been filled in."""
    return bool(
        business
        and business["name"]
        and business["street"]
        and business["city"]
        and business["phone"]
    )


# ---------------------------------------------------------------------------
# Who belongs where
# ---------------------------------------------------------------------------

def membership_for(email, env_allowed=(), env_admins=()):
    """
    The business this signed-in email works for, or None. A row in
    business_members wins; otherwise an address on the server's allowlist
    belongs to the original shop (business 1). Anything else has no
    business. The status comes back too, because a person whose business is
    still pending (or was rejected/suspended) may sign in but must not
    reach any data -- the caller decides.
    """
    email = (email or "").strip().lower()

    if not email:
        return None

    with inventory_db._connect() as conn:
        row = conn.execute(
            "SELECT m.business_id, m.role, b.status, b.name FROM business_members m "
            "JOIN businesses b ON b.id = m.business_id "
            "WHERE m.email = ? AND m.removed_at IS NULL",
            (email,),
        ).fetchone()

        if row is not None:
            return {
                "business_id": row["business_id"], "role": row["role"],
                "status": row["status"], "business_name": row["name"], "source": "database",
            }

        if email in env_allowed:
            legacy = conn.execute(
                "SELECT status, name FROM businesses WHERE id = ?",
                (config.LEGACY_BUSINESS_ID,),
            ).fetchone()

            return {
                "business_id": config.LEGACY_BUSINESS_ID,
                "role": ROLE_ADMIN if email in env_admins else ROLE_OPERATOR,
                "status": legacy["status"], "business_name": legacy["name"], "source": "server",
            }

    return None


def legacy_membership():
    """What the shared bearer token (scripts, the phone app) acts as."""
    business = get_business(config.LEGACY_BUSINESS_ID)

    return {
        "business_id": config.LEGACY_BUSINESS_ID, "role": ROLE_OPERATOR,
        "status": business["status"], "business_name": business["name"], "source": "bearer",
    }


# ---------------------------------------------------------------------------
# Registration and approval
# ---------------------------------------------------------------------------

def register_business(owner_email, data, env_allowed=()):
    """
    Creates a PENDING business with the person as its admin. Nothing in it
    is usable until a system admin approves it.
    """
    owner = normalize_email(owner_email)
    fields = clean_profile(data)
    fields.setdefault("bill_prefix", "INV")
    fields.setdefault("default_tax_rate", 0.0)

    if owner in env_allowed:
        raise BusinessError("This account already belongs to the shop; it can't register another business.")

    with inventory_db._connect() as conn:
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")

        try:
            if conn.execute(
                "SELECT 1 FROM business_members WHERE email = ? AND removed_at IS NULL", (owner,)
            ).fetchone():
                raise BusinessError("You already belong to a business.")

            made = conn.execute(
                "SELECT COUNT(*) FROM businesses WHERE created_by = ?", (owner,)
            ).fetchone()[0]

            if made >= MAX_BUSINESSES_PER_PERSON:
                raise BusinessError("Too many registrations from this account.")

            cursor = conn.execute(
                "INSERT INTO businesses (name, street, city, state, postal_code, phone, email, "
                "gstin, pan, status, bill_prefix, default_tax_rate, terms, created_by, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?)",
                (
                    fields["name"], fields["street"], fields["city"], fields.get("state"),
                    fields.get("postal_code"), fields["phone"], fields["email"],
                    fields.get("gstin"), fields.get("pan"),
                    fields["bill_prefix"], fields["default_tax_rate"], fields.get("terms"),
                    owner, _now(),
                ),
            )
            business_id = cursor.lastrowid
            conn.execute(
                "INSERT INTO business_members (business_id, email, role, added_by, added_at) "
                "VALUES (?, ?, 'admin', ?, ?)",
                (business_id, owner, owner, _now()),
            )
            _audit(conn, business_id, owner, "registered", {"name": fields["name"]})
            conn.execute("COMMIT")
        except BaseException as exc:
            conn.execute("ROLLBACK")

            if isinstance(exc, BusinessError):
                raise

            # The unique index on (created_by) for pending rows.
            if "UNIQUE" in str(exc).upper():
                raise BusinessError("You already have a registration waiting for approval.")

            raise

    return get_business(business_id)


def decide_business(business_id, decision, actor, note=None):
    """A system admin's call: approve / reject a pending business, or
    suspend / reactivate a running one. The original shop can't be touched."""
    if business_id == config.LEGACY_BUSINESS_ID:
        raise BusinessError("The original shop can't be approved, rejected or suspended here.")

    transitions = {
        "approve": ("pending", "active"),
        "reject": ("pending", "rejected"),
        "suspend": ("active", "suspended"),
        "reactivate": ("suspended", "active"),
    }

    if decision not in transitions:
        raise BusinessError("Unknown decision.")

    before, after = transitions[decision]

    with inventory_db._connect(write=True) as conn:
        row = conn.execute("SELECT status FROM businesses WHERE id = ?", (business_id,)).fetchone()

        if row is None:
            raise BusinessError("No such business.")

        if row["status"] != before:
            raise BusinessError(f"That business is {row['status']}; it can't be {decision}d.")

        conn.execute(
            "UPDATE businesses SET status = ?, decided_by = ?, decided_at = ?, decision_note = ? "
            "WHERE id = ?",
            (after, actor, _now(), _text(note, "Note", 300), business_id),
        )
        _audit(conn, business_id, actor, decision, {"from": before, "to": after})

    return get_business(business_id)


def update_business(business_id, data, actor):
    """A business admin editing the details printed on its bills. Bills
    already created keep the details they were made with."""
    fields = clean_profile(data, partial=True)
    fields = {k: v for k, v in fields.items() if k in PROFILE_FIELDS}

    if not fields:
        raise BusinessError("Nothing to change.")

    if "gstin" in fields or "pan" in fields:
        current = get_business(business_id) or {}
        gstin = fields["gstin"] if "gstin" in fields else current.get("gstin")
        pan = fields["pan"] if "pan" in fields else current.get("pan")

        if gstin and pan and gstin[2:12] != pan:
            raise BusinessError("The PAN doesn't match the PAN inside the GSTIN. Check both.")

    assignments = ", ".join(f"{column} = ?" for column in fields)

    with inventory_db._connect() as conn:
        conn.execute(
            f"UPDATE businesses SET {assignments} WHERE id = ?",
            [*fields.values(), business_id],
        )
        _audit(conn, business_id, actor, "updated_details", {"fields": sorted(fields)})

    return get_business(business_id)


# ---------------------------------------------------------------------------
# Team
# ---------------------------------------------------------------------------

def list_members(business_id, env_allowed=(), env_admins=()):
    with inventory_db._connect() as conn:
        rows = conn.execute(
            "SELECT email, role, added_by, added_at FROM business_members "
            "WHERE business_id = ? AND removed_at IS NULL ORDER BY added_at, id",
            (business_id,),
        ).fetchall()

    members = [{**dict(row), "source": "database", "removable": True} for row in rows]

    if business_id == config.LEGACY_BUSINESS_ID:
        known = {m["email"] for m in members}

        for email in sorted(set(env_allowed) - known):
            members.append({
                "email": email,
                "role": ROLE_ADMIN if email in env_admins else ROLE_OPERATOR,
                "added_by": None, "added_at": None,
                "source": "server", "removable": False,
            })

    return members


def _admin_count(conn, business_id, env_admins):
    count = conn.execute(
        "SELECT COUNT(*) FROM business_members "
        "WHERE business_id = ? AND role = 'admin' AND removed_at IS NULL",
        (business_id,),
    ).fetchone()[0]

    if business_id == config.LEGACY_BUSINESS_ID:
        count += len(set(env_admins))

    return count


def add_member(business_id, email, role, actor, env_allowed=()):
    email = normalize_email(email)

    if role not in (ROLE_ADMIN, ROLE_OPERATOR):
        raise BusinessError("Role must be admin or operator.")

    if email in env_allowed:
        raise BusinessError("That account is managed in the server's settings and can't be added here.")

    with inventory_db._connect() as conn:
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")

        try:
            existing = conn.execute(
                "SELECT business_id FROM business_members WHERE email = ? AND removed_at IS NULL",
                (email,),
            ).fetchone()

            if existing is not None:
                raise BusinessError(
                    "That person is already on your team."
                    if existing["business_id"] == business_id
                    else "That email already belongs to a business."
                )

            active = conn.execute(
                "SELECT COUNT(*) FROM business_members WHERE business_id = ? AND removed_at IS NULL",
                (business_id,),
            ).fetchone()[0]

            if active >= MAX_MEMBERS:
                raise BusinessError(f"A business can have at most {MAX_MEMBERS} people.")

            conn.execute(
                "INSERT INTO business_members (business_id, email, role, added_by, added_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (business_id, email, role, actor, _now()),
            )
            _audit(conn, business_id, actor, "member_added", {"email": email, "role": role})
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    return {"email": email, "role": role}


def remove_member(business_id, email, actor, env_admins=()):
    email = normalize_email(email)

    with inventory_db._connect() as conn:
        conn.isolation_level = None
        conn.execute("BEGIN IMMEDIATE")

        try:
            row = conn.execute(
                "SELECT id, role FROM business_members "
                "WHERE business_id = ? AND email = ? AND removed_at IS NULL",
                (business_id, email),
            ).fetchone()

            if row is None:
                raise BusinessError("That person isn't on your team.")

            if row["role"] == ROLE_ADMIN and _admin_count(conn, business_id, env_admins) <= 1:
                raise BusinessError("You can't remove the last admin of the business.")

            conn.execute(
                "UPDATE business_members SET removed_at = ?, removed_by = ? WHERE id = ?",
                (_now(), actor, row["id"]),
            )
            _audit(conn, business_id, actor, "member_removed", {"email": email})
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

    return {"email": email, "removed": True}


# ---------------------------------------------------------------------------
# For the system admin dashboard
# ---------------------------------------------------------------------------

def list_businesses():
    with inventory_db._connect() as conn:
        rows = conn.execute(
            "SELECT b.*, "
            "(SELECT COUNT(*) FROM business_members m WHERE m.business_id = b.id AND m.removed_at IS NULL) AS members, "
            "(SELECT COUNT(*) FROM items i WHERE i.business_id = b.id) AS items, "
            "(SELECT COUNT(*) FROM bills x WHERE x.business_id = b.id) AS bills, "
            "(SELECT MAX(created_at) FROM bills x WHERE x.business_id = b.id) AS last_bill_at "
            "FROM businesses b ORDER BY CASE b.status WHEN 'pending' THEN 0 ELSE 1 END, b.id"
        ).fetchall()

    return [
        {**_business_dict(row), "created_by": row["created_by"], "members": row["members"],
         "items": row["items"], "bills": row["bills"], "last_bill_at": row["last_bill_at"],
         "decided_by": row["decided_by"], "decided_at": row["decided_at"]}
        for row in rows
    ]


def count_pending():
    """How many new registrations are waiting for a system admin."""
    with inventory_db._connect() as conn:
        return conn.execute("SELECT COUNT(*) FROM businesses WHERE status = 'pending'").fetchone()[0]


def business_names():
    """{id: name} for labelling rows in the admin dashboard."""
    with inventory_db._connect() as conn:
        return {row["id"]: row["name"] for row in conn.execute("SELECT id, name FROM businesses")}
