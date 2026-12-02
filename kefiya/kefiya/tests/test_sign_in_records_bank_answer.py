# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""The first message to the bank is recorded, so a refused login says why.

python-fints raises FinTSClientPINError for every 9xxx answer to a dialog
that is not yet open. On a fresh connection that dialog is opened by the TAN
setup (fetch_tan_mechanisms), which ran outside log_bank_traffic_on_error:
the user read "Login Failed" and the Error Log held nothing, whether the
bank had refused the PIN, the login name or something else entirely.
"""

import os
import unittest

CONTROLLER = os.path.join(os.path.dirname(__file__), "..", "..", "utils",
                          "fints_controller.py")


class TestTheTanSetupIsRecorded(unittest.TestCase):

    def setUp(self):
        with open(CONTROLLER, encoding="utf-8") as handle:
            self.source = handle.read()

    def test_the_tan_setup_runs_inside_the_recorder(self):
        recorder = self.source.index('_("Kefiya: Could not sign in")) as error_log:')
        call = self.source.index("tan_ready = self.__init_tan_mode(tan_mode, tan_medium, tan)")
        self.assertLess(recorder, call)
        # nothing else between the two: the call is the recorded block
        self.assertNotIn("\n\n", self.source[recorder:call])

    def test_a_refused_login_shows_the_recorded_answer(self):
        call = self.source.index("tan_ready = self.__init_tan_mode(tan_mode, tan_medium, tan)")
        after = self.source[call:call + 400]
        self.assertIn("except LOGIN_ERRORS as e:", after)
        self.assertIn("throw_login_rejected(self.name, e, error_log)", after)
        self.assertIn("if tan_ready is False:", after)


class TestTheStatementRequestIsRecorded(unittest.TestCase):
    """02.12.2026: a Consorsbank statement fetch failed three times with
    "could not fetch BPD" and nothing of the bank's answer in the log."""

    def test_the_raw_fetch_runs_inside_the_recorder(self):
        with open(CONTROLLER, encoding="utf-8") as handle:
            source = handle.read()
        body = source.split("def _get_transactions_checked(")[1].split("\n    def ")[0]
        recorder = body.index('_("Kefiya: Could not fetch transactions")):')
        call = body.index("response = self._get_transactions_raw(account, start_date, end_date)")
        self.assertLess(recorder, call)
        self.assertNotIn("\n\n", body[recorder:call])


if __name__ == "__main__":
    unittest.main()
