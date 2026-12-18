# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""A double submission (9390) is no order that was "NOT sent".

18.12.2026 at a Sparkasse: 30.000,00 released in the app at 16:53, the page
that waited for it hit a site in maintenance, the order was sent again at
16:55 and refused "9390 Auftrag wegen Doppeleinreichung abgelehnt". kefiya
said the order was NOT sent -- which invites the second payment the bank had
just refused.
"""

import os
import unittest

from kefiya.utils import fints_response

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(os.path.dirname(HERE))


class TestTheCode(unittest.TestCase):

    def test_9390_among_the_lines(self):
        self.assertTrue(fints_response.refused_as_double([
            ("0020", "Der Auftrag wurde ausgefuehrt.", None),
            ("9010", "Der Auftrag wurde nicht ausgefuehrt.", None),
            ("9390", "Auftrag wegen Doppeleinreichung abgelehnt.", None)]))

    def test_other_refusals_are_not(self):
        self.assertFalse(fints_response.refused_as_double([
            ("9010", "Der Auftrag wurde nicht ausgefuehrt.", None)]))
        self.assertFalse(fints_response.refused_as_double(None))


class TestWhatIsSaid(unittest.TestCase):

    def test_said_before_not_sent_and_noted_for_the_fetch(self):
        with open(os.path.join(APP, "utils", "fints_controller.py"),
                  encoding="utf-8") as handle:
            source = handle.read()
        double = source.index("fints_response.refused_as_double(")
        not_sent = source.index("stored state, so this order was NOT sent")
        self.assertLess(double, not_sent)
        branch = source[double:not_sent]
        self.assertIn("followup_fetch.note_sent(self.kefiya_login.name)",
                      branch)
        self.assertIn("Do NOT send", branch)


if __name__ == "__main__":
    unittest.main()
