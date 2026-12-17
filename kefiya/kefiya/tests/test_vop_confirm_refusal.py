# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""A refused payee-check confirmation is an answer, not a traceback.

16.12.2026: a Sparkasse answered HKVPA + instant transfer + HKTAN with 9010.
python-fints raises FinTSClientError on every 9010 ("could not fetch BPD"),
the exception reached the screen, and the bank's own lines -- recorded by
fints_vop_client -- went nowhere.
"""

import pathlib
import unittest

SRC = (pathlib.Path(__file__).resolve().parents[2] / "utils"
       / "fints_controller.py").read_text()


def _block(name):
    start = SRC.index("    def " + name + "(")
    end = SRC.find("\n    def ", start + 1)
    return SRC[start:end]


class TheConfirmationIsCaught(unittest.TestCase):

    def test_known_payee_goes_through_the_guarded_path(self):
        body = _block("_confirm_or_park_vop")
        self.assertIn("return self._confirm_known_payee(response,", body)
        self.assertNotIn("approve_vop_response", body)

    def test_the_refusal_is_logged_with_the_banks_lines(self):
        body = _block("_confirm_known_payee")
        self.assertIn("except FinTSClientError as exc:", body)
        self.assertIn("fints_vop_client.what_the_bank_said(", body)
        self.assertIn("fints_vop_client.what_was_sent(", body)
        self.assertIn("frappe.log_error(", body)

    def test_it_never_claims_not_sent_and_is_never_retried(self):
        """Booked on the statement the same evening after two 9010 answers:
        the message must not invite a second send."""
        body = _block("_confirm_known_payee")
        self.assertIn('"status": "error"', body)
        self.assertNotIn("it was NOT", body)
        self.assertIn("Do NOT send", body)
        self.assertEqual(body.count("approve_vop_response("), 1)


class OnlyTheLastAnswerIsQuoted(unittest.TestCase):
    """17.12.2026: the refusal quoted the whole dialog, so "0020 Der Auftrag
    wurde ausgefuehrt" from earlier answers stood next to the bank's "9010
    Der Auftrag wurde nicht ausgefuehrt" -- and the reason (daily limit,
    double submission) was buried in the middle."""

    def test_last_answer_and_reasons(self):
        from kefiya.utils import fints_vop_client as c

        class Conn:
            last_said = (("0020", "Der Auftrag wurde ausgefuehrt.", ""),
                         ("9050", "Die Nachricht enthaelt Fehler.", ""),
                         ("9010", "Der Auftrag wurde nicht ausgefuehrt.", ""),
                         ("9390", "Auftrag wegen Doppeleinreichung"
                          " abgelehnt.", ""))
            last_answer = last_said[1:]

        last = c.what_the_bank_answered_last(Conn)
        self.assertNotIn("wurde ausgefuehrt.\n", last + "\n")
        self.assertIn("9390", last)
        reasons = c.refusal_reasons(Conn)
        self.assertIn("9390", reasons)
        self.assertIn("9010", reasons)
        self.assertNotIn("9050", reasons)

    def test_the_refusal_uses_them(self):
        body = _block("_confirm_known_payee")
        self.assertIn("what_the_bank_answered_last(", body)
        self.assertIn("refusal_reasons(", body)
