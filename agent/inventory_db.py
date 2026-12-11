# inventory_db.py
#
# Inventory lives in a small SQLite database (nikki_hansi_shop/inventory.db),
# not vector memory -- "how many filters do I have" needs an exact,
# deterministic answer, not a nearest-neighbor-plausible one.
#
# `transactions` is the real source of truth: an append-only ledger of
# every sale, restock, and correction, each with its own price snapshot
# and timestamp -- nothing is ever deleted or overwritten here, so the
# full history is always reconstructable and auditable. `items` is a
# cached, materialized view (current_quantity is always just the sum of
# that item's transactions.quantity_delta) kept in sync on every insert
# purely as a read optimization, never as the authority.
#
# SEVERAL BUSINESSES share this one database. Every row of `items`,
# `transactions` and `bills` carries a business_id, and every function
# below works on exactly ONE business: the one set for the current
# request with business_scope() (the HTTP layer does that from who is
# signed in -- never from anything the client sends). With no business
# set, a function raises instead of guessing, so a code path that forgot
# to pick one fails closed rather than reading someone else's stock.

import contextvars
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone

from . import config, sqlite_util
from .config import INVENTORY_DB
from .db_migrate import ensure_columns


class ItemNotFound(ValueError):
    pass


class DuplicateItem(ValueError):
    pass


class NoBusinessContext(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Which business (and which person) the current request is for
# ---------------------------------------------------------------------------

_business_var = contextvars.ContextVar("shop_business_id", default=None)
_actor_var = contextvars.ContextVar("shop_actor", default=None)


def _check_business_id(business_id):
    if isinstance(business_id, bool) or not isinstance(business_id, int) or business_id < 1:
        raise ValueError(f"Invalid business id: {business_id!r}")

    return business_id


def set_business(business_id, actor=None):
    """Selects the business (and who is acting) for everything that follows
    in this thread. Returns a token for reset_business()."""
    _check_business_id(business_id)

    return (_business_var.set(business_id), _actor_var.set(actor))


def reset_business(token):
    business_token, actor_token = token
    _business_var.reset(business_token)
    _actor_var.reset(actor_token)


def clear_business():
    """Back to "no business": the state a request must start from."""
    _business_var.set(None)
    _actor_var.set(None)


@contextmanager
def business_scope(business_id, actor=None):
    token = set_business(business_id, actor)

    try:
        yield business_id
    finally:
        reset_business(token)


def current_business_id():
    business_id = _business_var.get()

    if business_id is None:
        raise NoBusinessContext(
            "No business is selected for this request, so inventory can't be read."
        )

    return business_id


def current_actor():
    return _actor_var.get()


# ---------------------------------------------------------------------------
# Schema and the one-time migration of the original single-shop database
# ---------------------------------------------------------------------------

def _items_ddl(table="items"):
    return f"""
        CREATE TABLE {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            business_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            category TEXT,
            unit TEXT NOT NULL DEFAULT 'each',
            current_quantity REAL NOT NULL DEFAULT 0,
            reorder_threshold REAL,
            cost_price REAL,
            sale_price REAL,
            created_at TEXT NOT NULL,
            image_path TEXT,
            UNIQUE (business_id, name)
        )
    """


ITEM_COLUMNS = (
    "id", "name", "category", "unit", "current_quantity", "reorder_threshold",
    "cost_price", "sale_price", "created_at", "image_path",
)

# Left in the database for good after the migration: the original `items`
# rows, exactly as they were. Nothing reads it; it is the proof (and the way
# back, see revert_to_single_shop) that the migration lost nothing.
SNAPSHOT_TABLE = "items_premultibusiness"


def _table_exists(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def _columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _backup_file_before_migration(conn):
    """
    A consistent copy of the whole database file next to it, taken before
    the one migration that rebuilds a table. Skipped for an in-memory or
    empty database (nothing to lose).
    """
    path = INVENTORY_DB

    try:
        has_rows = conn.execute("SELECT 1 FROM items LIMIT 1").fetchone() is not None
    except sqlite3.Error:
        has_rows = False

    if not has_rows or not str(path) or str(path) == ":memory:":
        return None

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = path.with_name(f"{path.name}.pre-multibusiness-{stamp}.bak")
    dest = sqlite3.connect(target)

    try:
        conn.backup(dest)
    finally:
        dest.close()

    return target


def _migrate_items_to_multi_business(conn):
    """
    The shop's `items` table had `name TEXT UNIQUE`, which would stop two
    businesses from both stocking an "Oil Filter", and SQLite cannot drop a
    column constraint in place. So the table is rebuilt once, in a single
    transaction: ids, names, quantities and prices are copied across
    unchanged with business_id = 1 (the existing shop), and the copy is
    verified row for row before the old table goes away. The original rows
    stay behind as SNAPSHOT_TABLE and a file backup is written first. The
    `transactions` ledger is never rewritten.
    """
    if "image_path" not in _columns(conn, "items"):
        conn.execute("ALTER TABLE items ADD COLUMN image_path TEXT")

    _backup_file_before_migration(conn)

    previous_isolation = conn.isolation_level
    conn.isolation_level = None
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("BEGIN IMMEDIATE")

    try:
        if "business_id" in _columns(conn, "items"):
            conn.execute("COMMIT")
            return

        columns = ", ".join(ITEM_COLUMNS)
        old_count, old_quantity = conn.execute(
            "SELECT COUNT(*), TOTAL(current_quantity) FROM items"
        ).fetchone()
        sequence = conn.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = 'items'"
        ).fetchone()

        conn.execute(f"DROP TABLE IF EXISTS {SNAPSHOT_TABLE}")
        conn.execute(f"CREATE TABLE {SNAPSHOT_TABLE} AS SELECT {columns} FROM items")
        conn.execute(_items_ddl("items_new"))
        conn.execute(
            f"INSERT INTO items_new (business_id, {columns}) "
            f"SELECT ?, {columns} FROM items ORDER BY id",
            (config.LEGACY_BUSINESS_ID,),
        )

        new_count, new_quantity = conn.execute(
            "SELECT COUNT(*), TOTAL(current_quantity) FROM items_new"
        ).fetchone()
        identical = conn.execute(
            "SELECT COUNT(*) FROM items_new n JOIN items o ON o.id = n.id "
            "AND o.name = n.name AND o.current_quantity = n.current_quantity "
            "AND o.unit IS n.unit AND o.category IS n.category "
            "AND o.cost_price IS n.cost_price AND o.sale_price IS n.sale_price "
            "AND o.image_path IS n.image_path AND o.created_at = n.created_at"
        ).fetchone()[0]

        if not (old_count == new_count == identical and old_quantity == new_quantity):
            raise RuntimeError(
                "Multi-business migration check failed -- the copy of `items` "
                "does not match the original, so nothing was changed."
            )

        conn.execute("DROP TABLE items")
        conn.execute("ALTER TABLE items_new RENAME TO items")

        # Ids must never be handed out twice, even ones that were used by
        # an item that no longer exists.
        if sequence is not None:
            conn.execute(
                "UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name = 'items'",
                (sequence[0],),
            )

        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    finally:
        conn.isolation_level = previous_isolation


def revert_to_single_shop(db_path):
    """
    The way back (see scripts/revert_multibusiness.py). Rebuilds `items`
    in its original shape from business 1's rows, keeping every id, so the
    previous version of the app can run again. Refuses if any other business
    has items (they cannot be represented in the old shape). The new tables
    (businesses, bills, ...) are left in place: the old code ignores them.
    """
    conn = sqlite3.connect(db_path)
    conn.isolation_level = None

    try:
        if "business_id" not in _columns(conn, "items"):
            return "already in the single-shop shape"

        others = conn.execute(
            "SELECT COUNT(*) FROM items WHERE business_id != ?",
            (config.LEGACY_BUSINESS_ID,),
        ).fetchone()[0]

        if others:
            raise RuntimeError(
                f"{others} item(s) belong to other businesses; they can't be "
                "kept in the old single-shop layout. Nothing was changed."
            )

        columns = ", ".join(ITEM_COLUMNS)
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN IMMEDIATE")

        try:
            conn.execute(
                """
                CREATE TABLE items_old_shape (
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
                )
                """
            )
            conn.execute(
                f"INSERT INTO items_old_shape ({columns}) SELECT {columns} FROM items ORDER BY id"
            )
            sequence = conn.execute(
                "SELECT seq FROM sqlite_sequence WHERE name = 'items'"
            ).fetchone()
            conn.execute("DROP TABLE items")
            conn.execute("ALTER TABLE items_old_shape RENAME TO items")

            if sequence is not None:
                conn.execute(
                    "UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name = 'items'",
                    (sequence[0],),
                )

            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise

        return "items restored to the single-shop layout"
    finally:
        conn.close()


def _ensure_schema(conn):
    if not _table_exists(conn, "items"):
        conn.execute(_items_ddl("items"))
    elif "business_id" not in _columns(conn, "items"):
        _migrate_items_to_multi_business(conn)

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id INTEGER NOT NULL REFERENCES items(id),
            type TEXT NOT NULL CHECK(type IN ('sale', 'restock', 'adjustment')),
            quantity_delta REAL NOT NULL,
            unit_price REAL,
            note TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    # Added after the ledger held real rows: older rows read the default
    # business (the original shop) and no user / bill. Additive only.
    ensure_columns(
        conn,
        "transactions",
        {
            "business_id": f"INTEGER NOT NULL DEFAULT {config.LEGACY_BUSINESS_ID}",
            "user_email": "TEXT",
            "bill_id": "INTEGER",
        },
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_transactions_business "
        "ON transactions (business_id, created_at)"
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS businesses (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            street TEXT,
            city TEXT,
            state TEXT,
            postal_code TEXT,
            phone TEXT,
            email TEXT,
            status TEXT NOT NULL CHECK(status IN ('pending', 'active', 'rejected', 'suspended')),
            bill_prefix TEXT NOT NULL DEFAULT 'INV',
            default_tax_rate REAL NOT NULL DEFAULT 0,
            terms TEXT,
            created_by TEXT,
            created_at TEXT NOT NULL,
            decided_by TEXT,
            decided_at TEXT,
            decision_note TEXT
        )
        """
    )
    # Tax registration numbers, both optional. Added after businesses existed.
    ensure_columns(conn, "businesses", {"gstin": "TEXT", "pan": "TEXT"})
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS business_members (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            business_id INTEGER NOT NULL REFERENCES businesses(id),
            email TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('admin', 'operator')),
            added_by TEXT,
            added_at TEXT NOT NULL,
            removed_by TEXT,
            removed_at TEXT
        )
        """
    )
    # One person belongs to at most one business at a time. Removing someone
    # keeps their row (with removed_at) as history, so it is not a delete.
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_members_one_active_business "
        "ON business_members (email) WHERE removed_at IS NULL"
    )
    # At most one registration waiting for approval per person.
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_one_pending_registration "
        "ON businesses (created_by) WHERE status = 'pending'"
    )

    # Who changed which business's details or team, and when. Written in the
    # same transaction as the change itself and never edited or removed.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS business_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            business_id INTEGER NOT NULL,
            actor TEXT,
            action TEXT NOT NULL,
            detail TEXT,
            created_at TEXT NOT NULL
        )
        """
    )

    for action in ("UPDATE", "DELETE"):
        conn.execute(
            f"CREATE TRIGGER IF NOT EXISTS business_audit_no_{action.lower()} "
            f"BEFORE {action} ON business_audit BEGIN "
            f"SELECT RAISE(ABORT, 'the business audit trail is append-only'); END"
        )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bill_sequences (
            business_id INTEGER PRIMARY KEY REFERENCES businesses(id),
            last_number INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bills (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            business_id INTEGER NOT NULL REFERENCES businesses(id),
            seq INTEGER NOT NULL,
            bill_number TEXT NOT NULL,
            request_id TEXT,
            created_at TEXT NOT NULL,
            created_by TEXT,
            seller_name TEXT NOT NULL,
            seller_street TEXT,
            seller_city_line TEXT,
            seller_phone TEXT,
            seller_email TEXT,
            buyer_name TEXT,
            buyer_phone TEXT,
            buyer_address TEXT,
            currency TEXT NOT NULL DEFAULT 'INR',
            gross_paise INTEGER NOT NULL,
            discount_paise INTEGER NOT NULL,
            subtotal_paise INTEGER NOT NULL,
            tax_rate REAL NOT NULL,
            tax_paise INTEGER NOT NULL,
            total_paise INTEGER NOT NULL,
            terms TEXT,
            UNIQUE (business_id, seq),
            UNIQUE (business_id, bill_number),
            UNIQUE (business_id, request_id)
        )
        """
    )
    # The seller's GSTIN / PAN as they were when the bill was made (NULL on
    # bills made before these existed, and when the business has none).
    # ADD COLUMN is not an UPDATE, so the immutability triggers don't apply.
    ensure_columns(conn, "bills", {"seller_gstin": "TEXT", "seller_pan": "TEXT"})
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bill_lines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bill_id INTEGER NOT NULL REFERENCES bills(id),
            line_no INTEGER NOT NULL,
            item_id INTEGER NOT NULL,
            item_name TEXT NOT NULL,
            unit TEXT,
            quantity REAL NOT NULL,
            unit_price_paise INTEGER NOT NULL,
            discount_type TEXT,
            discount_value REAL,
            discount_paise INTEGER NOT NULL,
            amount_paise INTEGER NOT NULL,
            ledger_transaction_id INTEGER,
            UNIQUE (bill_id, line_no)
        )
        """
    )
    # A bill is a legal record: once written it is never edited or removed.
    # A correction is a NEW entry (a restock/adjustment in the ledger and a
    # new bill), the same way the ledger itself works.
    for table in ("bills", "bill_lines"):
        for action in ("UPDATE", "DELETE"):
            conn.execute(
                f"CREATE TRIGGER IF NOT EXISTS {table}_no_{action.lower()} "
                f"BEFORE {action} ON {table} BEGIN "
                f"SELECT RAISE(ABORT, 'bills are immutable: record a correction as a new entry'); END"
            )

    # The shop that existed before businesses did is business 1. Only
    # inserted if missing, never overwritten: its details are filled in
    # (and edited later) by its admin in the app.
    conn.execute(
        "INSERT OR IGNORE INTO businesses (id, name, status, created_at) "
        "VALUES (?, ?, 'active', ?)",
        (config.LEGACY_BUSINESS_ID, config.SHOP_BUSINESS_NAME, _now()),
    )

    conn.commit()


# Two requests must not both try to create or upgrade the tables.
_schema_lock = threading.Lock()


def _connect(write=False):
    """
    write=True takes the database's write lock before anything is read, so
    a check ("are there 3 left?") and the change based on it can't have
    another request's sale land in between.
    """
    conn = sqlite_util.connect(INVENTORY_DB)

    try:
        with _schema_lock:
            _ensure_schema(conn)

        if write:
            conn.execute("BEGIN IMMEDIATE")
    except BaseException:
        conn.close()
        raise

    return conn


def _now():
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Items (everything below is limited to the current business)
# ---------------------------------------------------------------------------

def _item_row_to_dict(row):
    return {
        "id": row["id"],
        "name": row["name"],
        "category": row["category"],
        "unit": row["unit"],
        "current_quantity": row["current_quantity"],
        "reorder_threshold": row["reorder_threshold"],
        "cost_price": row["cost_price"],
        "sale_price": row["sale_price"],
        "image_path": row["image_path"],
    }


def _get_item_row(conn, item_name):
    row = conn.execute(
        "SELECT * FROM items WHERE business_id = ? AND name = ?",
        (current_business_id(), item_name),
    ).fetchone()

    if row is None:
        raise ItemNotFound(
            f"No item named '{item_name}'. Use search_items to find the "
            f"right name, or add_item if it genuinely doesn't exist yet."
        )

    return row


def rename_item(old_name, new_name):
    """
    Corrects an item's name without touching its quantity, price, or
    transaction history -- a real recurring need, not a one-off: a
    supplier catalog import can produce a name that only turns out to
    be ambiguous once the owner actually knows the part (e.g. two
    completely different parts a sloppy price list both called
    "FLYWHEEL FAN", one of which was actually a flywheel MAGNET).
    `items.name` is what transactions join against by id, not by name,
    so this is purely a label change -- the ledger stays intact.
    """
    if not new_name or not new_name.strip():
        raise ValueError("New name can't be empty.")

    new_name = new_name.strip()

    with _connect(write=True) as conn:
        item_row = _get_item_row(conn, old_name)  # raises ItemNotFound if missing

        clash = conn.execute(
            "SELECT id FROM items WHERE business_id = ? AND name = ?",
            (current_business_id(), new_name),
        ).fetchone()

        if clash:
            raise DuplicateItem(
                f"An item named '{new_name}' already exists -- pick a "
                f"different name."
            )

        conn.execute(
            "UPDATE items SET name = ? WHERE id = ? AND business_id = ?",
            (new_name, item_row["id"], current_business_id()),
        )

    return {"old_name": old_name, "new_name": new_name}


def set_category(item_name, category):
    """
    Corrects an item's category -- e.g. a bulk-import extraction that
    initially missed or mislabeled the product-family heading a part
    actually belongs to (see agent/import_extractor.py's category
    rule). Quantity, price, and transaction history are untouched.
    """
    with _connect(write=True) as conn:
        item_row = _get_item_row(conn, item_name)  # raises ItemNotFound if missing

        conn.execute(
            "UPDATE items SET category = ? WHERE id = ? AND business_id = ?",
            (category, item_row["id"], current_business_id()),
        )

    return {"item": item_name, "category": category}


def set_price(item_name, cost_price=None, sale_price=None):
    """
    Updates an item's price fields directly -- unlike quantity, price
    isn't part of the transactions ledger (it's a catalog attribute,
    not a dated event), so this is a plain column update, not a
    transaction insert. At least one of cost_price/sale_price must be
    given; the other is left untouched (not cleared to null) when
    omitted, so correcting just one doesn't wipe out the other.
    """
    if cost_price is None and sale_price is None:
        raise ValueError("Give at least one of cost_price or sale_price to update.")

    with _connect(write=True) as conn:
        item_row = _get_item_row(conn, item_name)  # raises ItemNotFound if missing

        new_cost = cost_price if cost_price is not None else item_row["cost_price"]
        new_sale = sale_price if sale_price is not None else item_row["sale_price"]

        conn.execute(
            "UPDATE items SET cost_price = ?, sale_price = ? WHERE id = ? AND business_id = ?",
            (new_cost, new_sale, item_row["id"], current_business_id()),
        )

    return {"item": item_name, "cost_price": new_cost, "sale_price": new_sale}


def set_image(item_name, image_path):
    """
    Points an item at a product photo (a "product_images/<file>" path,
    same shape bulk import stores). Replaces any previous photo; the old
    file is left on disk rather than deleted, so a mistaken replacement
    can't lose a picture. Quantity, price, and transaction history are
    untouched.
    """
    with _connect(write=True) as conn:
        item_row = _get_item_row(conn, item_name)  # raises ItemNotFound if missing

        conn.execute(
            "UPDATE items SET image_path = ? WHERE id = ? AND business_id = ?",
            (image_path, item_row["id"], current_business_id()),
        )

    return {"item": item_name, "image_path": image_path}


def image_belongs_to_current_business(filename):
    """
    Whether some item of the current business uses this picture file, so
    /product_images/ never serves one business's photo to another.
    """
    suffix = f"/{filename}"

    with _connect() as conn:
        rows = conn.execute(
            "SELECT image_path FROM items WHERE business_id = ? AND image_path IS NOT NULL",
            (current_business_id(),),
        ).fetchall()

    return any(
        row["image_path"] == filename or row["image_path"].endswith(suffix)
        for row in rows
    )


def add_item(
    name,
    category=None,
    unit="each",
    initial_quantity=0,
    cost_price=None,
    sale_price=None,
    reorder_threshold=None,
    image_path=None,
):
    business_id = current_business_id()

    with _connect(write=True) as conn:
        existing = conn.execute(
            "SELECT id FROM items WHERE business_id = ? AND name = ?",
            (business_id, name),
        ).fetchone()

        if existing:
            raise DuplicateItem(
                f"An item named '{name}' already exists -- use "
                f"record_restock/adjust_stock to change its quantity, "
                f"not add_item again."
            )

        created_at = _now()

        cursor = conn.execute(
            "INSERT INTO items "
            "(business_id, name, category, unit, current_quantity, reorder_threshold, "
            " cost_price, sale_price, image_path, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                business_id, name, category, unit, initial_quantity, reorder_threshold,
                cost_price, sale_price, image_path, created_at,
            ),
        )

        item_id = cursor.lastrowid

        if initial_quantity:
            conn.execute(
                "INSERT INTO transactions "
                "(business_id, item_id, type, quantity_delta, unit_price, note, created_at, user_email) "
                "VALUES (?, ?, 'restock', ?, ?, ?, ?, ?)",
                (
                    business_id, item_id, initial_quantity, cost_price,
                    "Initial stock", created_at, current_actor(),
                ),
            )

    return {
        "id": item_id,
        "name": name,
        "category": category,
        "unit": unit,
        "current_quantity": initial_quantity,
        "reorder_threshold": reorder_threshold,
        "cost_price": cost_price,
        "sale_price": sale_price,
        "image_path": image_path,
    }


def search_items(query):
    """
    Matches in both directions: the stored name containing the query
    (the original behavior -- query "filter" finds "oil filter") AND
    the query containing the stored name (query "oil filters" finds
    "oil filter", since "oil filter" is a substring of "oil filters").
    Without the second direction, a plain plural/singular mismatch --
    exactly the kind of thing a bulk-import extraction or a slightly
    different spoken phrasing produces constantly -- fails to match
    anything at all even though the item obviously exists.

    Also matches with whitespace collapsed on both sides -- confirmed
    real case: searching "crank case" (how an owner would naturally
    say/type it) found nothing for items stored as "CRANKCASE" (no
    space, how a supplier catalog happened to print it), and
    searching "crankcase" missed items stored as "CRANK CASE". Plain
    SQL LIKE is a literal substring match, so a whitespace difference
    anywhere defeats it even though the words are obviously the same
    item. The catalog is small enough that filtering in Python (one
    SELECT * instead of a LIKE-based WHERE) costs nothing noticeable
    and is far simpler than expressing this in SQL.
    """
    query_lower = query.lower().strip()
    query_collapsed = re.sub(r"\s+", "", query_lower)

    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM items WHERE business_id = ? ORDER BY name",
            (current_business_id(),),
        ).fetchall()

    matches = []

    for row in rows:
        name_lower = row["name"].lower()
        category_lower = (row["category"] or "").lower()
        name_collapsed = re.sub(r"\s+", "", name_lower)

        if (
            query_lower in name_lower
            or query_lower in category_lower
            or name_lower in query_lower
            or query_collapsed in name_collapsed
            or name_collapsed in query_collapsed
        ):
            matches.append(row)

    return [_item_row_to_dict(row) for row in matches]


def suggest_items(query, limit=12):
    """
    Products that look like what was typed, for the guided sale panel.
    Built on search_items: the whole phrase first, then each word on its
    own ("12mm bolt" also surfaces "BOLT 12MM"), ranked by how many of the
    words an item matches. Empty for a blank query.
    """
    query = (query or "").strip()

    if not query:
        return []

    ranked = {}

    # A match on the whole phrase outranks any number of single-word hits.
    for item in search_items(query):
        ranked[item["id"]] = [100, item]

    for word in set(re.findall(r"\w+", query.lower())):
        if len(word) < 2:
            continue

        for item in search_items(word):
            ranked.setdefault(item["id"], [0, item])[0] += 1

    ordered = sorted(ranked.values(), key=lambda e: (-e[0], e[1]["name"].lower()))

    return [item for _, item in ordered[:limit]]


def _apply_transaction(conn, item_row, delta, txn_type, unit_price, note, created_at, bill_id=None):
    new_quantity = item_row["current_quantity"] + delta

    cursor = conn.execute(
        "INSERT INTO transactions "
        "(business_id, item_id, type, quantity_delta, unit_price, note, created_at, user_email, bill_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            item_row["business_id"], item_row["id"], txn_type, delta, unit_price,
            note, created_at, current_actor(), bill_id,
        ),
    )

    conn.execute(
        "UPDATE items SET current_quantity = ? WHERE id = ? AND business_id = ?",
        (new_quantity, item_row["id"], item_row["business_id"]),
    )

    return new_quantity, cursor.lastrowid


def record_sale(item_name, quantity, unit_price=None, note=None):
    if quantity <= 0:
        raise ValueError("Sale quantity must be positive.")

    with _connect(write=True) as conn:
        item_row = _get_item_row(conn, item_name)

        if item_row["current_quantity"] < quantity:
            raise ValueError(
                f"Only {item_row['current_quantity']} {item_row['unit']} of "
                f"'{item_name}' in stock -- can't record a sale of {quantity}. "
                f"If the stock count itself is wrong, use adjust_stock instead."
            )

        new_quantity, _ = _apply_transaction(
            conn, item_row, -quantity, "sale", unit_price, note, _now(),
        )

    return {
        "item": item_name,
        "sold": quantity,
        "unit_price": unit_price,
        "new_quantity": new_quantity,
    }


def record_restock(item_name, quantity, unit_cost=None, note=None):
    if quantity <= 0:
        raise ValueError("Restock quantity must be positive.")

    with _connect(write=True) as conn:
        item_row = _get_item_row(conn, item_name)

        new_quantity, _ = _apply_transaction(
            conn, item_row, quantity, "restock", unit_cost, note, _now(),
        )

    return {
        "item": item_name,
        "restocked": quantity,
        "unit_cost": unit_cost,
        "new_quantity": new_quantity,
    }


def adjust_stock(item_name, new_quantity, reason):
    if not reason or not reason.strip():
        raise ValueError(
            "adjust_stock requires a reason -- this is the correction tool, "
            "so it needs an audit trail (e.g. 'found 3 damaged', 'miscount')."
        )

    with _connect(write=True) as conn:
        item_row = _get_item_row(conn, item_name)
        previous_quantity = item_row["current_quantity"]
        delta = new_quantity - previous_quantity

        _apply_transaction(
            conn, item_row, delta, "adjustment", None, reason, _now(),
        )

    return {
        "item": item_name,
        "previous_quantity": previous_quantity,
        "new_quantity": new_quantity,
        "reason": reason,
    }


def check_stock(item_name, recent_transactions=5):
    with _connect() as conn:
        item_row = _get_item_row(conn, item_name)

        rows = conn.execute(
            "SELECT * FROM transactions WHERE item_id = ? AND business_id = ? "
            "ORDER BY created_at DESC LIMIT ?",
            (item_row["id"], current_business_id(), recent_transactions),
        ).fetchall()

    return {
        **_item_row_to_dict(item_row),
        "recent_transactions": [
            {
                "type": row["type"],
                "quantity_delta": row["quantity_delta"],
                "unit_price": row["unit_price"],
                "note": row["note"],
                "created_at": row["created_at"],
            }
            for row in rows
        ],
    }


def list_inventory():
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM items WHERE business_id = ? ORDER BY category, name",
            (current_business_id(),),
        ).fetchall()

    return [_item_row_to_dict(row) for row in rows]


def refresh_items(items):
    """
    Re-reads the given item dicts (as a lookup tool returned them) from the
    database, by id, keeping their order. For a table that was built before
    a sale/restock/edit in the same turn and would otherwise still show the
    old stock or price. Items without an id, or no longer present, come back
    unchanged; extra keys on the originals (e.g. check_stock's
    recent_transactions) are kept.
    """
    ids = [item["id"] for item in items if item.get("id") is not None]

    if not ids:
        return items

    with _connect() as conn:
        rows = conn.execute(
            f"SELECT * FROM items WHERE business_id = ? AND id IN ({','.join('?' * len(ids))})",
            [current_business_id(), *ids],
        ).fetchall()

    fresh = {row["id"]: _item_row_to_dict(row) for row in rows}

    return [{**item, **fresh.get(item.get("id"), {})} for item in items]


def inventory_overview():
    """
    The full catalog plus roll-up totals, for a dedicated human-
    readable view (a real table, not a chat reply the owner has to
    read as prose). Value is computed from sale_price where set,
    falling back to cost_price, same degrade-gracefully-when-price-
    unknown pattern as sales_report -- items with neither don't
    contribute to the total, and the total is null (not zero) if
    nothing in the whole catalog has a price on file.
    """
    items = list_inventory()

    total_units = 0.0
    total_value = 0.0
    value_known = False
    low_stock_count = 0

    for item in items:
        total_units += item["current_quantity"]

        price = (
            item["sale_price"]
            if item["sale_price"] is not None
            else item["cost_price"]
        )

        if price is not None:
            total_value += item["current_quantity"] * price
            value_known = True

        if (
            item["reorder_threshold"] is not None
            and item["current_quantity"] <= item["reorder_threshold"]
        ):
            low_stock_count += 1

    return {
        "items": items,
        "summary": {
            "total_items": len(items),
            "total_units": total_units,
            "total_value": total_value if value_known else None,
            "low_stock_count": low_stock_count,
        },
    }


def list_low_stock():
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM items WHERE business_id = ? AND reorder_threshold IS NOT NULL "
            "AND current_quantity <= reorder_threshold ORDER BY name",
            (current_business_id(),),
        ).fetchall()

    return [_item_row_to_dict(row) for row in rows]


def _to_utc(iso):
    """
    An ISO 8601 time as the UTC string the ledger stores. Ledger times are
    compared as text, so one with another offset (+05:30) has to be
    converted first. No offset at all means the shop's own time.
    """
    try:
        when = datetime.fromisoformat(re.sub(r"[zZ]$", "+00:00", str(iso).strip()))
    except ValueError:
        raise ValueError(f"'{iso}' isn't an ISO 8601 date/time, e.g. 2026-01-31T00:00:00+05:30.")

    if when.tzinfo is None:
        when = when.replace(tzinfo=config.shop_timezone())

    return when.astimezone(timezone.utc).isoformat()


def sales_report(since_iso):
    """
    Sales recorded without a price can't be counted as revenue; they are
    reported as quantity_without_price so a partial total isn't read as
    the whole one.

    since_iso: an absolute ISO 8601 datetime string -- resolving relative
    language ("this week", "this month") against the current time happens
    in the system prompt/tool-calling layer, the same division of
    responsibility as ~/ai-agent's reminders.py.
    """
    with _connect() as conn:
        rows = conn.execute(
            "SELECT t.*, i.name as item_name FROM transactions t "
            "JOIN items i ON i.id = t.item_id AND i.business_id = t.business_id "
            "WHERE t.business_id = ? AND t.type = 'sale' AND t.created_at >= ? "
            "ORDER BY t.created_at",
            (current_business_id(), _to_utc(since_iso)),
        ).fetchall()

    total_quantity = 0
    total_revenue = 0.0
    revenue_known = False
    quantity_without_price = 0
    by_item = {}

    for row in rows:
        qty = -row["quantity_delta"]  # stored negative for sales
        total_quantity += qty

        entry = by_item.setdefault(
            row["item_name"],
            {"quantity": 0, "revenue": 0.0, "quantity_without_price": 0},
        )
        entry["quantity"] += qty

        if row["unit_price"] is not None:
            revenue = qty * row["unit_price"]
            total_revenue += revenue
            entry["revenue"] += revenue
            revenue_known = True
        else:
            entry["quantity_without_price"] += qty
            quantity_without_price += qty

    return {
        "since": since_iso,
        "total_quantity_sold": total_quantity,
        "total_revenue": total_revenue if revenue_known else None,
        "quantity_without_price": quantity_without_price,
        "by_item": by_item,
    }
