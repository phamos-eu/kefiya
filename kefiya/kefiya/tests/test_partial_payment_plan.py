# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""One payment paid in parts: what each part says and when it goes.

The rules run here without frappe, on real dates; the frappe side is read as
text.
"""

import datetime
import os
import unittest

from kefiya.utils import partial_payment_plan as p

D = datetime.date
HIER = os.path.dirname(os.path.abspath(__file__))
WURZEL = os.path.dirname(os.path.dirname(HIER))


def _read(*parts):
    with open(os.path.join(WURZEL, *parts), encoding="utf-8") as handle:
        return handle.read()


class TestPartTexts(unittest.TestCase):

    def test_a_single_part_keeps_its_purpose(self):
        self.assertEqual(p.part_purpose("Rent", 1, 1), "Rent")

    def test_the_suffix_survives_a_long_purpose(self):
        text = p.part_purpose("x" * 200, 2, 3)
        self.assertEqual(len(text), 140)
        self.assertTrue(text.endswith(" (Teil 2/3)"))


class TestTwoDaysPerPart(unittest.TestCase):
    """18.12.2026: every part has the day it is handed to the bank and the
    day it is executed (limit_split_plan.timing)."""

    def setUp(self):
        from kefiya.utils import limit_split_plan
        self.timing = limit_split_plan.timing
        self.today = D(2026, 12, 18)

    def test_executed_on_the_day_handed_over_waits_here(self):
        self.assertEqual(
            self.timing(D(2026, 12, 21), D(2026, 12, 21), self.today),
            {"execution_date": "2026-12-21", "manage_due_date": 1,
             "hand_over_on": None})

    def test_dated_and_handed_over_today(self):
        self.assertEqual(
            self.timing(self.today, D(2026, 12, 22), self.today),
            {"execution_date": "2026-12-22", "manage_due_date": 0,
             "hand_over_on": None})

    def test_dated_and_handed_over_later_waits_until_then(self):
        """The whole amount on one date: parts handed over on several
        days, all executed by the bank on the planned date."""
        self.assertEqual(
            self.timing(D(2026, 12, 19), D(2026, 12, 22), self.today),
            {"execution_date": "2026-12-22", "manage_due_date": 0,
             "hand_over_on": "2026-12-19"})


class TestTheServerSide(unittest.TestCase):
    """Read as text: transfer_limit imports frappe."""

    @classmethod
    def setUpClass(cls):
        cls.source = _read("utils", "transfer_limit.py")

    def test_a_rolling_period_counts_for_the_days_after(self):
        self.assertIn("if limit_type == LIMIT_PERIOD:", self.source)
        self.assertIn("for k in range(span)", self.source)

    def test_a_limit_from_the_bank_wins_over_one_entered(self):
        """Agreed 01.11.2026: a limit the bank reports takes precedence; one
        entered by hand only stands while the bank names none."""
        refresh = self.source[self.source.index(
            "def refresh_transfer_limit"):self.source.index(
            "def pick_binding_limit")]
        silent = refresh[refresh.index("if not chosen:"):refresh.index(
            'return {"stored": False')]
        self.assertNotIn("transfer_limit_amount", silent)
        self.assertIn(
            'login.transfer_limit_amount = flt(chosen.get("amount"))',
            refresh)

    def test_a_dated_order_counts_on_the_day_it_was_sent(self):
        day = self.source[self.source.index("def limit_day"):self.source.index(
            "def committed_amount")]
        self.assertLess(day.index('row.get("sent_on")'),
                        day.index('row.get("execution_date")'))
        committed = self.source[self.source.index(
            "def committed_amount"):self.source.index("def check_transfer")]
        self.assertIn("if start <= limit_day(r) <= end", committed)

    def test_sending_counts_today(self):
        client = _read("utils", "client.py")
        refuse = client[client.index("def _refuse_over_limit"):]
        self.assertIn("check_batch(docs, on=frappe.utils.nowdate())", refuse)
        marked = client[client.index("def _mark_sent"):client.index(
            "def _mark_sent") + 1500]
        self.assertIn('doc.db_set("sent_on", now_datetime())', marked)

    def test_the_sent_day_is_a_field(self):
        import json
        meta = json.loads(_read("kefiya", "doctype", "kefiya_transfer",
                                "kefiya_transfer.json"))
        self.assertIn("sent_on", meta["field_order"])

    def test_one_button_in_the_form(self):
        """18.12.2026: "Pay in parts" went; the one split table has the
        day each part goes to the bank and the day it is executed."""
        js = _read("kefiya", "doctype", "kefiya_transfer",
                   "kefiya_transfer.js")
        self.assertNotIn("kefiya_partial_payment_dialog", js)
        self.assertIn("kefiya.offer_split(frm.doc.name", js)
        self.assertNotIn("def split_into_partial_payments", self.source)


if __name__ == "__main__":
    unittest.main()
