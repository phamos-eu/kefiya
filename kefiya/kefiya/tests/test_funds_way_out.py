# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""The way out of a refusal for want of funds: a dated transfer, or the one
split table.

The rules are checked here without a bench; the endpoints are read as text,
because what matters about them is what they refuse.
"""

import os
import types
import unittest

from kefiya.kefiya.tests.module_isolation import import_fresh


def _load():
    fake = types.ModuleType("frappe")
    fake._ = lambda s: s
    fake.whitelist = lambda *a, **k: (lambda f: f)
    # A module of its own: reloading the shared one would leave the stand-in
    # in it for every later test of the same process (see module_isolation).
    return import_fresh("kefiya.utils.funds_way_out", {"frappe": fake})


fw = _load()

SOURCE = open(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "utils", "funds_way_out.py"),
    encoding="utf-8").read()


def _read_util(name):
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(os.path.dirname(os.path.dirname(here)),
                           "utils", name), encoding="utf-8") as handle:
        return handle.read()


class TestOneSplitTable(unittest.TestCase):
    """This dialog had a second split table of its own until 18.12.2026.
    It now opens the one table (limit_way_out), where every part has the day
    it goes to the bank and the day it is executed."""

    def test_no_second_split(self):
        self.assertNotIn("def split_amounts(", SOURCE)
        self.assertNotIn("def check_parts(", SOURCE)
        self.assertNotIn("def part_purpose(", SOURCE)

    def test_the_dialog_opens_the_one_table(self):
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(os.path.dirname(os.path.dirname(here)),
                               "public", "js", "controllers",
                               "funds_way_out.js"),
                  encoding="utf-8") as handle:
            dialog = handle.read()
        self.assertIn("kefiya.limit_way_out(m, opts);", dialog)
        self.assertNotIn("split_amounts", dialog)


class TestTheEndpoints(unittest.TestCase):

    def test_permissions(self):
        self.assertIn('ptype="submit" if doc.docstatus == 1', SOURCE)

    def test_a_bank_without_dated_transfers_is_asked_first(self):
        asked = SOURCE.index("_refuse_unsupported(docs, True)")
        changed = SOURCE.index("doc.manage_due_date = 0")
        self.assertLess(asked, changed)

    def test_the_copy_carries_no_end_to_end_id(self):
        split = _read_util("order_split.py")
        self.assertIn("_clean_row(doc.items[0].as_dict())", split)


if __name__ == "__main__":
    unittest.main()
