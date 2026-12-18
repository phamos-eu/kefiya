# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""A collective order into one order per payment.

Asked for on 18.12.2026: a collective order reaches the bank and the
statement as one booking over the total, and the bookkeeping cannot tell
what it is. Read as text -- order_split imports frappe.
"""

import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(os.path.dirname(HERE))


def _read(*parts):
    with open(os.path.join(APP, *parts), encoding="utf-8") as handle:
        return handle.read()


class TestTheServer(unittest.TestCase):

    def setUp(self):
        source = _read("utils", "order_split.py")
        self.body = source.split("def into_single_orders(")[1]

    def test_gated_and_confirmed_before_anything_changes(self):
        self.assertIn('ptype="submit" if doc.docstatus == 1 else "write"',
                      self.body)
        confirmed = self.body.index("unconfirmed(doc, reopen)")
        cancelled = self.body.index("_reopened(doc)")
        self.assertLess(confirmed, cancelled)

    def test_nothing_at_the_bank_and_more_than_one_payment(self):
        self.assertIn("if doc.status in WITH_THE_BANK:", self.body)
        self.assertIn("if len(doc.items or []) < 2:", self.body)

    def test_every_payment_keeps_account_and_dates(self):
        for field in ('"kefiya_login"', '"execution_date"',
                      '"manage_due_date"', '"hand_over_on"'):
            self.assertIn(field, self.body)
        # The row without its end-to-end id: filled again on approval.
        self.assertIn("_clean_row(item.as_dict())", self.body)

    def test_the_first_payment_stays_on_the_order(self):
        self.assertIn('frappe.new_doc("Kefiya Transfer")', self.body)
        self.assertIn("target = first if index == 0", self.body)


class TestEveryPlaceOffersIt(unittest.TestCase):

    def test_list_details_and_form(self):
        row = _read("public", "js", "controllers", "outbox_row.js")
        self.assertIn("kefiya.outbox_unbundle_button = function", row)
        page = _read("public", "js", "controllers", "payment_outbox.js")
        self.assertIn("kefiya.unbundle_order(rowOf(", page)
        details = _read("public", "js", "controllers", "transfer_details.js")
        self.assertIn("kefiya.unbundle_order(row,", details)
        form = _read("kefiya", "doctype", "kefiya_transfer",
                     "kefiya_transfer.js")
        self.assertIn("kefiya.unbundle_order(frm.doc,", form)

    def test_it_asks_first(self):
        offer = _read("public", "js", "controllers", "split_offer.js")
        body = offer.split("kefiya.unbundle_order = function")[1]
        self.assertLess(body.index("frappe.confirm("),
                        body.index("into_single_orders"))


if __name__ == "__main__":
    unittest.main()
