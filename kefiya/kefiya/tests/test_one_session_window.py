# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""A bank session opens one window, and everything goes into it.

02.12.2026: loading the accounts of one access stacked the progress window,
the TAN box, the server's error and "TAN release failed" on top of each
other. Now the session window shows the progress, every message underneath,
and the question -- TAN, release in the app, which account -- below the log.

Source-text checks: they say the lines are there, not that the window works.
The behaviour was run in a browser against these files (one window, the TAN
answered from inside it, a transfer's TAN still going to send_transfer_tan).
"""

import os
import unittest

ROOT = os.path.join(os.path.dirname(__file__), "..", "..")
JS = os.path.join(ROOT, "public", "js")


def _read(*parts):
    with open(os.path.join(*parts), encoding="utf-8") as handle:
        return handle.read()


class TestTheBoxAsksInTheWindow(unittest.TestCase):

    def test_the_tan_box_is_a_question_in_the_window(self):
        source = _read(JS, "controllers", "tan_prompt.js")
        self.assertIn("var dialog = kefiya.progress.prompt(fields,", source)
        self.assertNotIn("frappe.prompt(fields", source)

    def test_the_wait_for_a_release_is_too(self):
        source = _read(JS, "controllers", "tan_prompt.js")
        wait = source.split("function waitingBox(")[1].split("\n    }\n")[0]
        self.assertIn("kefiya.progress.prompt(", wait)
        self.assertNotIn("new frappe.ui.Dialog", wait)

    def test_the_window_is_there_wherever_the_box_is(self):
        """The TAN box is bundled; the window was only included into some
        forms. Without it in the bundle the box would fail on the Kefiya
        page and in the outgoing payments."""
        bundle = _read(JS, "kefiya.bundle.js")
        self.assertIn('import "./controllers/fints_progress_log";', bundle)
        self.assertLess(bundle.index('import "./controllers/fints_progress_log";'),
                        bundle.index('import "./controllers/tan_prompt";'))

    def test_a_second_load_keeps_the_open_window(self):
        source = _read(JS, "controllers", "fints_progress_log.js")
        self.assertIn("if (!kefiya.progress.prompt) kefiya.progress = {", source)


class TestMessagesGoIntoIt(unittest.TestCase):

    def setUp(self):
        self.source = _read(JS, "controllers", "fints_progress_log.js")
        self.capture = self.source.split("install_capture: function")[1]

    def test_msgprint_and_alerts_become_lines_while_open(self):
        self.assertIn("frappe.msgprint = function", self.capture)
        self.assertIn("frappe.show_alert = function", self.capture)
        self.assertIn("if (!self.is_open() || asks)", self.capture)

    def test_a_message_that_asks_stays_a_window(self):
        self.assertIn("msg.primary_action || msg.secondary_action", self.capture)

    def test_the_window_no_longer_steps_aside_for_the_tan(self):
        source = _read(JS, "controllers", "fints_interactive.js")
        self.assertNotIn("kefiya.progress.hide();", source)


class TestEveryCallerUsesIt(unittest.TestCase):

    def test_the_kefiya_page_has_no_progress_window_of_its_own(self):
        source = _read(ROOT, "kefiya", "page", "kefiya_hub", "fints_session.js")
        self.assertNotIn("frappe.show_progress(", source)
        self.assertIn("kefiya.progress.update(", source)

    def test_the_account_choice_is_asked_in_the_window(self):
        for path, head in (
                ((ROOT, "kefiya", "doctype", "kefiya_login", "kefiya_login.js"),
                 "choose_account: function(frm, accounts) {"),
                ((ROOT, "kefiya", "page", "kefiya_hub", "views", "connect.js"),
                 "choose_account(name, accounts, hub) {")):
            source = _read(*path)
            choose = source.split(head)[1]
            self.assertIn("kefiya.progress.prompt(", choose, path[-1])
            self.assertIn("keep_open: true", choose, path[-1])

    def test_load_accounts_opens_the_window_first(self):
        source = _read(ROOT, "kefiya", "doctype", "kefiya_login", "kefiya_login.js")
        call = source.split("call_get_login_accounts: function(frm){")[1]
        self.assertLess(call.index("kefiya.progress.update("), call.index("frappe.call("))


if __name__ == "__main__":
    unittest.main()
