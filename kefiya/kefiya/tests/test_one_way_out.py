# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""The window that waits for a release has one way out, and it closes.

Reported on 18.12.2026 with screenshots: the session window showed "Stop
waiting", "Close" and the x side by side, all three ending the wait without
saying so. The window that came after it stood empty ("Starting ...") and its
"Close" did nothing -- only the x closed it: an older window's onhide had
emptied the reference to the newer one.
"""

import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(os.path.dirname(HERE))


def _read(name):
    with open(os.path.join(APP, "public", "js", "controllers", name),
              encoding="utf-8") as handle:
        return handle.read()


class TestOneWayOut(unittest.TestCase):

    def test_the_wait_is_the_sole_exit(self):
        source = _read("tan_prompt.js")
        self.assertIn('primary_label: __("Stop waiting and close"),'
                      ' sole_exit: true', source)

    def test_the_window_hides_its_own_exits_meanwhile(self):
        source = _read("fints_progress_log.js")
        self.assertIn("this.set_exits(!opts.sole_exit);", source)
        clear = source.split("clear_prompt: function () {")[1]
        self.assertIn("this.set_exits(true);", clear.split("},")[0])

    def test_a_window_opened_for_the_wait_goes_with_it(self):
        source = _read("tan_prompt.js")
        self.assertIn("if (ownWindow) kefiya.progress.hide();", source)


class TestCloseClosesThisWindow(unittest.TestCase):

    def test_close_is_bound_to_its_own_window(self):
        source = _read("fints_progress_log.js")
        self.assertIn("primary_action: () => dialog.hide(),", source)
        self.assertNotIn("primary_action: () => this.dialog.hide()", source)

    def test_a_late_onhide_leaves_the_newer_window_alone(self):
        source = _read("fints_progress_log.js")
        self.assertIn("if (this.dialog !== dialog) {", source)


class TestAServerBrieflyAwayIsNoFailedRelease(unittest.TestCase):
    """18.12.2026, 16:53:50: "Freigabe fehlgeschlagen: {"exc_type":
    "SessionStopped"}" -- the site was in maintenance for a moment, and the
    page stopped asking for a Sparkasse release the bank still held."""

    def test_the_wait_keeps_asking(self):
        source = _read("tan_prompt.js")
        error = source.split("function awaitRelease(opts) {")[1]
        error = error.split("error: function (r) {")[1][:500]
        self.assertLess(error.index("kefiya.call_transient(r)"),
                        error.index('finish("error"'))
        self.assertIn("setTimeout(ask, every);", error)

    def test_what_counts_as_briefly_away(self):
        source = _read("call_error.js")
        body = source.split("function callTransient(r) {")[1]
        self.assertIn('d.exc_type === "SessionStopped"', body)
        for status in ("status === 0", "status === 502", "status === 503",
                       "status === 504"):
            self.assertIn(status, body)


if __name__ == "__main__":
    unittest.main()
