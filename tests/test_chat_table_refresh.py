"""
inventory_db.refresh_items, which fills the item table shown after a confirmed
change. Throwaway database only (see _isolation.py).

Run from the project root:
    .venv/bin/python3 -m unittest discover -s tests -v
"""

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from _isolation import data_patches, use_business
from agent import inventory_db


class RefreshItemsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="shop-test-"))
        self.patches = data_patches(self.tmp) + [
            mock.patch.dict(os.environ, {"AGENT_AUTO_APPROVE": "1"}),
        ]
        for patch in self.patches:
            patch.start()

        use_business(self)
        inventory_db.add_item("Oil Filter", category="Filters", initial_quantity=5, sale_price=150)
        inventory_db.add_item("Air Cleaner", category="Filters", initial_quantity=9)

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_refreshed_items_show_current_stock_in_the_same_order(self):
        items = list(reversed(inventory_db.list_inventory()))
        inventory_db.record_sale("Oil Filter", 2)

        self.assertEqual(
            [(i["name"], i["current_quantity"]) for i in inventory_db.refresh_items(items)],
            [("Oil Filter", 3), ("Air Cleaner", 9)],
        )

    def test_refresh_items_tolerates_missing_ids_and_deleted_rows(self):
        no_id = [{"name": "x", "current_quantity": 1}]
        self.assertEqual(inventory_db.refresh_items(no_id), no_id)
        self.assertEqual(inventory_db.refresh_items([]), [])

        gone = [{"id": 999, "name": "ghost", "current_quantity": 7}]
        self.assertEqual(inventory_db.refresh_items(gone), gone)


if __name__ == "__main__":
    unittest.main()
