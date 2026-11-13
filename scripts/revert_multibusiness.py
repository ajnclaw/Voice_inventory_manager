#!/usr/bin/env python3
"""
Puts inventory.db's `items` table back into the original single-shop layout
(no business_id, `name` UNIQUE), so the version of the app from before
businesses existed can run on it again.

    .venv/bin/python3 scripts/revert_multibusiness.py /path/to/inventory.db

STOP the server first, and take a copy of the file. Nothing is lost: ids,
names, quantities and prices are carried over, and the ledger
(`transactions`) is not touched. It refuses (and changes nothing) if any
business other than the original shop (business 1) has items, because the
old layout can't hold them. The new tables (businesses, bills, ...) are left
in the file; the old code ignores them.

To undo the migration completely instead, restore the file named
inventory.db.pre-multibusiness-<time>.bak that the app wrote next to the
database just before migrating it (this loses everything recorded since).
"""

import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT))

from agent.inventory_db import revert_to_single_shop  # noqa: E402


def main():
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)

    path = Path(sys.argv[1])

    if not path.is_file():
        raise SystemExit(f"No such file: {path}")

    print(revert_to_single_shop(path))


if __name__ == "__main__":
    main()
