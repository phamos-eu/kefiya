# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""A photoTAN is answered with its digits or not at all.

Measured on 18.12.2026 at a comdirect account: an instant transfer met a
photoTAN, the box with the picture never opened, and the next request on the
access resumed the parked challenge with an empty TAN. The bank answered
"9941 TAN nicht numerisch" and refused the order.

Two causes, both covered here:

* Opening a transfer's form called frappe.realtime.off() for the TAN event
  without a handler -- which takes every listener off, the outgoing-payments
  page's among them. Back on that page no box opened.
* The controller answered any parked challenge with whatever TAN it was
  given, None included.
"""

import datetime
import os
import unittest

from kefiya.utils import tan_challenge

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(os.path.dirname(HERE))


def _read(*parts):
    with open(os.path.join(APP, *parts), encoding="utf-8") as handle:
        return handle.read()


class TestTypedTanMissing(unittest.TestCase):

    def test_no_digits_for_a_phototan_is_missing(self):
        # ... is what the controller gets when no TAN was passed at all.
        for tan in (None, "", "   ", ...):
            self.assertTrue(tan_challenge.typed_tan_missing(0, tan), tan)

    def test_digits_are_an_answer(self):
        self.assertFalse(tan_challenge.typed_tan_missing(0, "123456"))
        self.assertFalse(tan_challenge.typed_tan_missing(0, 123456))

    def test_a_decoupled_release_needs_no_digits(self):
        self.assertFalse(tan_challenge.typed_tan_missing(1, None))
        self.assertFalse(tan_challenge.typed_tan_missing(True, ""))


class TestTypedChallengeStillOpen(unittest.TestCase):

    now = datetime.datetime(2026, 12, 18, 11, 50)

    def test_young_challenge_is_open(self):
        self.assertTrue(tan_challenge.typed_challenge_still_open(
            datetime.datetime(2026, 12, 18, 11, 42), self.now))

    def test_old_challenge_is_not(self):
        self.assertFalse(tan_challenge.typed_challenge_still_open(
            datetime.datetime(2026, 12, 18, 11, 20), self.now))

    def test_text_and_nothing(self):
        self.assertTrue(tan_challenge.typed_challenge_still_open(
            "2026-12-18 11:42:12.858699", self.now))
        self.assertFalse(tan_challenge.typed_challenge_still_open(
            None, self.now))


class TestTheControllerNeverSendsAnEmptyTan(unittest.TestCase):

    def test_the_rule_comes_before_the_resume(self):
        source = _read("utils", "fints_controller.py")
        rule = source.index("tan_challenge.typed_tan_missing(")
        resume = source.index("self._resume_and_answer_the_parked_tan(tan)")
        self.assertLess(rule, resume)
        self.assertIn("from kefiya.utils import tan_challenge", source)

    def test_unattended_keeps_it_attended_drops_it(self):
        source = _read("utils", "fints_controller.py")
        block = source[source.index("tan_challenge.typed_tan_missing("):
                       source.index("self._resume_and_answer_the_parked_tan"
                                    "(tan)")]
        self.assertIn('getattr(self.interactive, "enabled", False)', block)
        self.assertIn("raise TanInteractionRequired()", block)
        self.assertIn("self.__discard_parked_challenge()", block)


class TestAFormLeavesOtherListenersAlone(unittest.TestCase):

    def test_no_off_without_a_handler(self):
        source = _read("public", "js", "controllers", "fints_interactive.js")
        self.assertNotIn('realtime.off("fints_tan_interaction_required")',
                         source)
        self.assertNotIn('realtime.off("fints_progressbar")', source)
        self.assertIn("frappe.realtime.off(event, own[event]);", source)
        self.assertIn('listen("fints_tan_interaction_required"', source)


class TestTheBoxComesWithTheAnswer(unittest.TestCase):
    """18.12.2026, after the deploy: the photoTAN was parked and announced
    over the live connection, and still no box opened -- the session
    window's progress, sent the same way, had not arrived either. The
    prompt now travels in the send's HTTP answer as well."""

    def test_the_answer_carries_the_prompt(self):
        session = _read("utils", "fints_tan_session.py")
        settle = session.split("def _settle_tan(")[1].split("\n    def ")[0]
        self.assertIn('"prompt": getattr(self.interactive, "last_prompt"',
                      settle)
        interactive = _read("utils", "fints_interactive.py")
        kept = interactive.index("self.last_prompt = params")
        sent = interactive.index(
            'frappe.publish_realtime("fints_tan_interaction_required"')
        self.assertLess(kept, sent)

    def test_list_and_form_open_it_once(self):
        outbox = _read("public", "js", "controllers", "payment_outbox.js")
        self.assertIn("if (view.tanBoxOpen) return true;", outbox)
        interactive = _read("public", "js", "controllers",
                            "fints_interactive.js")
        self.assertIn("if (!data || frm.kefiya_tan_open) {", interactive)


if __name__ == "__main__":
    unittest.main()
