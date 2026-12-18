# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""A double payment is named on the order -- and a split is not one.

Asked for on 18.12.2026: the outgoing list says on the order why it may not
be one to send, a double payment among the reasons.
"""

import os
import unittest

from kefiya.utils import duplicate_transfer as dt

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(os.path.dirname(HERE))

# A published example IBAN (test_no_tenant_data.ERLAUBTE_IBANS).
IBAN = "DE89 3704 0044 0532 0130 00"


def order(name, amount, purpose="Invoice 4711", iban=IBAN, standing=None):
    return {"name": name, "standing_order": standing,
            "items": [{"recipient_iban": iban, "amount": amount,
                       "purpose": purpose}]}


class TestDoubles(unittest.TestCase):

    def test_same_iban_amount_and_purpose(self):
        got = dt.doubles([order("A", 120.5), order("B", "120.50")])
        self.assertEqual(got, {"A": ["B"], "B": ["A"]})

    def test_formatting_does_not_hide_a_double(self):
        got = dt.doubles([order("A", 10, " Invoice  4711"),
                          order("B", 10, "invoice 4711",
                                iban=IBAN.replace(" ", ""))])
        self.assertEqual(got["A"], ["B"])

    def test_parts_of_a_split_are_not_doubles(self):
        got = dt.doubles([order("A", 5000, "Invoice 4711 (Part 1/2)"),
                          order("B", 5000, "Invoice 4711 (Part 2/2)")])
        self.assertEqual(got, {})

    def test_another_amount_is_another_payment(self):
        self.assertEqual(dt.doubles([order("A", 10), order("B", 10.01)]), {})

    def test_standing_orders_are_left_out(self):
        got = dt.doubles([order("A", 800, standing="SO-1"),
                          order("B", 800, standing="SO-1")])
        self.assertEqual(got, {})

    def test_nothing_to_compare(self):
        self.assertIsNone(dt.payment_key("", 10, "x"))
        self.assertIsNone(dt.payment_key(IBAN, 0, "x"))


class TestTheListShowsIt(unittest.TestCase):

    def _read(self, *parts):
        with open(os.path.join(APP, *parts), encoding="utf-8") as handle:
            return handle.read()

    def test_the_server_marks_it(self):
        source = self._read("utils", "outbox.py")
        self.assertIn("_mark_doubles(out, today)", source)
        self.assertIn("duplicate_transfer.doubles(orders)", source)

    def test_the_row_says_why(self):
        page = self._read("public", "js", "controllers", "payment_outbox.js")
        self.assertIn("esc(kefiya.outbox_row_title(r,", page)
        row = self._read("public", "js", "controllers", "outbox_row.js")
        self.assertIn("(r.doubles || []).length", row)

    def test_the_row_names_iban_order_and_liquidity(self):
        """18.12.2026: the paying account with its IBAN, the order number,
        and the liquidity in the tooltip."""
        page = self._read("public", "js", "controllers", "payment_outbox.js")
        self.assertIn("kefiya.iban_pretty(kefiya.outbox_paying_iban(r,", page)
        self.assertIn("+ esc(r.name) + \"</div></td>\"", page)
        row = self._read("public", "js", "controllers", "outbox_row.js")
        title = row.split("kefiya.outbox_row_title = function")[1]
        self.assertIn("At most from the paying account: {0}",
                      title.split("\n\t};")[0])


if __name__ == "__main__":
    unittest.main()
