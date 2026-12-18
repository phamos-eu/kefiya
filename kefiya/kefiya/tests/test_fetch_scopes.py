# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

""""Alles abrufen" and "Girokonten abrufen" (18.12.2026).

Everything: every access, loans, guarantees and depots included, whatever
their exclusion or rhythm. Current accounts: the bookings and the balance
only, for a fast fetch of what matters.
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
        self.client = _read("utils", "client.py")

    def test_everything_skips_neither_exclusion_nor_rhythm(self):
        groups = self.client.split("def get_fetch_groups(")[1].split(
            "\ndef ")[0]
        self.assertIn('if row.get("skip_fetch") and not everything:', groups)
        self.assertIn("if not everything and not fetch_rhythm.due_now(row):",
                      groups)
        fetch = self.client.split("def fetch_all(")[1].split("\ndef ")[0]
        self.assertIn("if not cint(include_all) and frappe.db.get_value(",
                      fetch)

    def test_the_options_reach_the_worker(self):
        start = self.client.split("def start_fetch_group(")[1].split(
            "\ndef ")[0]
        self.assertIn("scope=_fetch_scope(scope),", start)
        self.assertIn("include_all=cint(include_all),", start)

    def test_transactions_stop_after_the_balance(self):
        extras = self.client.split("def fetch_extras(")[1].split("\ndef ")[0]
        balance = extras.index('summary["balance"] = _optional_fetch(')
        stop = extras.index("if only_balance:")
        pending = extras.index("def _fetch_pending():")
        self.assertLess(balance, stop)
        self.assertLess(stop, pending)


class TestTheBrowser(unittest.TestCase):

    def test_bank_refresh_passes_them_on(self):
        source = _read("public", "js", "controllers", "bank_refresh.js")
        self.assertIn("args: { include_all: options.everything ? 1 : 0 },",
                      source)
        self.assertIn("run.options.everything) ? 1 : 0 },", source)
        self.assertIn("scope: (run && run.options && run.options.scope)",
                      source)


if __name__ == "__main__":
    unittest.main()
