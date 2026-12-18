# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""The way out of a refusal for want of funds: a dated transfer, or the amount
split into parts somebody chose.

The rules are checked here without a bench; the endpoints are read as text,
because what matters about them is what they refuse.
"""

import datetime
import os
import types
import unittest

from kefiya.kefiya.tests.module_isolation import import_fresh

TODAY = datetime.date(2026, 11, 1)   # a Sunday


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


class TestTheParts(unittest.TestCase):

    def test_parts_that_add_up(self):
        problem, parts = fw.check_parts(
            [{"amount": "3709.55", "date": "2026-11-01"},
             {"amount": 8190.45, "date": "2026-11-03"}], 11900, TODAY)
        self.assertIsNone(problem)
        self.assertEqual([p["amount"] for p in parts], [3709.55, 8190.45])
        self.assertEqual(parts[1]["date"], datetime.date(2026, 11, 3))

    def test_freely_chosen_amounts_in_any_number(self):
        problem, parts = fw.check_parts(
            [{"amount": 1000}, {"amount": 2500.5}, {"amount": 8399.5,
                                                    "date": "2026-12-01"}],
            11900, TODAY)
        self.assertIsNone(problem)
        self.assertEqual(parts[0]["date"], TODAY)

    def test_must_add_up_to_the_cent(self):
        self.assertEqual(fw.check_parts(
            [{"amount": 100}, {"amount": 99.98}], 200, TODAY)[0], "sum")

    def test_no_empty_or_negative_part(self):
        self.assertEqual(fw.check_parts(
            [{"amount": 0}, {"amount": 200}], 200, TODAY)[0], "amount")
        self.assertEqual(fw.check_parts(
            [{"amount": -5}, {"amount": 205}], 200, TODAY)[0], "amount")
        self.assertEqual(fw.check_parts(
            [{"amount": "x"}, {"amount": 200}], 200, TODAY)[0], "amount")

    def test_not_in_the_past(self):
        self.assertEqual(fw.check_parts(
            [{"amount": 100, "date": "2026-10-31"}, {"amount": 100}], 200,
            TODAY)[0], "date")

    def test_one_part_is_no_split(self):
        self.assertEqual(fw.check_parts([{"amount": 200}], 200, TODAY)[0],
                         "count")


class TestThePurpose(unittest.TestCase):
    """The parts are named by the one helper every split uses
    (partial_payment_plan.part_purpose, tested there) -- funds_way_out had a
    second one with another word until the review of 18.12.2026."""

    def test_no_second_purpose_helper(self):
        self.assertNotIn("def part_purpose(", SOURCE)
        self.assertIn("order_split.place(", SOURCE)


class TestTheNextBankingDay(unittest.TestCase):

    def test_over_the_weekend(self):
        self.assertEqual(fw.next_banking_day(datetime.date(2026, 10, 30)),
                         datetime.date(2026, 11, 2))
        self.assertEqual(fw.next_banking_day(TODAY),
                         datetime.date(2026, 11, 2))
        self.assertEqual(fw.next_banking_day(datetime.date(2026, 11, 2)),
                         datetime.date(2026, 11, 3))


class TestTheEndpoints(unittest.TestCase):

    def test_an_approved_order_is_split_only_after_confirmation(self):
        """Split before sending, approved orders included (18.12.2026): the
        approval was about the amount, so the order is cancelled and entered
        again -- and only when the person confirmed that (order_split)."""
        body = SOURCE.split("def split_amounts(")[1]
        refused = body.index("order_split.unconfirmed(doc, reopen)")
        placed = body.index("order_split.place(")
        self.assertLess(refused, placed)

    def test_permissions(self):
        self.assertIn('ptype="submit" if doc.docstatus == 1', SOURCE)
        body = SOURCE.split("def split_amounts(")[1]
        self.assertIn("order_split.load(transfer_name)", body)

    def test_a_bank_without_dated_transfers_is_asked_first(self):
        asked = SOURCE.index("_refuse_unsupported(docs, True)")
        changed = SOURCE.index("doc.manage_due_date = 0")
        self.assertLess(asked, changed)

    def test_a_later_part_is_held_by_the_bank(self):
        """keep_here is False for a part after today: the bank holds it."""
        self.assertIn(
            'p["date"] <= today)',
            SOURCE.split("def split_amounts(")[1])

    def test_the_copy_carries_no_end_to_end_id(self):
        split = _read_util("order_split.py")
        self.assertIn("_clean_row(doc.items[0].as_dict())", split)


if __name__ == "__main__":
    unittest.main()
