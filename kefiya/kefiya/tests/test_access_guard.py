# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""A send and a fetch never side by side on one bank access.

Measured on 16.12.2026: an instant transfer waited for its release in the
banking app while a fetch ran on a sibling account of the same access. The
bank answered the release with "9800 Dialog abgebrochen / 9010 Dialog-ID
nicht gueltig" -- once the order was not executed, once it was executed and
kefiya could not tell.

Run against a small stand-in for frappe, plus source checks that the send
paths and the fetch paths ask before they talk to the bank.
"""

import pathlib
import types
import unittest

from kefiya.kefiya.tests.module_isolation import load_against

ROOT = pathlib.Path(__file__).resolve().parents[2]


class _Cache:
    def __init__(self):
        self.data = {}
        self.ttl = {}

    def make_key(self, key):
        return key

    def set(self, key, value, ex=None, nx=False):
        self.data[key] = value
        self.ttl[key] = ex
        return True

    def get(self, key):
        return self.data.get(key)

    def set_value(self, key, value, expires_in_sec=None):
        self.data[key] = value
        self.ttl[key] = expires_in_sec

    def get_value(self, key):
        return self.data.get(key)


def _fake_frappe(cache, logins):
    frappe = types.ModuleType("frappe")
    frappe._ = lambda s: s

    def get_value(doctype, name, fields):
        row = logins.get(name)
        if row is None:
            return None
        return tuple(row.get(f) for f in fields)

    frappe.db = types.SimpleNamespace(get_value=get_value)
    frappe.get_all = lambda doctype, filters=None, pluck=None: [
        n for n, r in logins.items()
        if r["blz"] == filters["blz"]
        and r["fints_login"] == filters["fints_login"]]
    frappe.cache = lambda: cache
    return frappe


class SendMarksTheAccess(unittest.TestCase):

    def setUp(self):
        self.cache = _Cache()
        self.logins = {
            "A1": {"blz": "99999999", "fints_login": "user1"},
            "A2": {"blz": "99999999", "fints_login": "user1"},
            "B1": {"blz": "99999999", "fints_login": "user2"},
            "C1": {"blz": "88888888", "fints_login": "user1"},
        }
        self.mod = load_against(self, "kefiya.utils.access_guard", {
            "frappe": _fake_frappe(self.cache, self.logins)})

    def test_a_send_marks_every_account_of_its_access(self):
        self.mod.note_send_activity("A1")
        self.assertTrue(self.mod.send_activity_on_access("A1"))
        self.assertTrue(self.mod.send_activity_on_access("A2"))

    def test_other_accesses_stay_free(self):
        self.mod.note_send_activity("A1")
        self.assertFalse(self.mod.send_activity_on_access("B1"))
        self.assertFalse(self.mod.send_activity_on_access("C1"))

    def test_the_mark_expires(self):
        self.mod.note_send_activity("A1")
        key = next(iter(self.cache.data))
        self.assertEqual(self.cache.ttl[key], self.mod.SEND_ACTIVITY_SECONDS)

    def test_the_key_carries_no_login_name(self):
        self.mod.note_send_activity("A1")
        key = next(iter(self.cache.data))
        self.assertNotIn("user1", key)
        self.assertNotIn("99999999", key)

    def test_siblings(self):
        self.assertEqual(sorted(self.mod.logins_of_access("A1")),
                         ["A1", "A2"])

    def test_unknown_login_is_harmless(self):
        self.mod.note_send_activity("nope")
        self.assertFalse(self.mod.send_activity_on_access("nope"))
        self.assertEqual(self.cache.data, {})


def _block(src, name):
    start = src.index("def " + name + "(")
    end = src.find("\ndef ", start + 1)
    return src[start:end]


class TheSendPathsAsk(unittest.TestCase):
    """Before the send lock, i.e. before anything goes to the bank."""

    def setUp(self):
        self.client = (ROOT / "utils" / "client.py").read_text()

    def _guarded_before(self, name, anchor):
        body = _block(self.client, name)
        self.assertIn("access_guard.fetch_running_on_access(", body)
        self.assertIn("access_guard.note_send_activity(", body)
        self.assertLess(body.index("access_guard.fetch_running_on_access("),
                        body.index(anchor), name)

    def test_single_transfer(self):
        self._guarded_before("submit_kefiya_transfer", "_claim_send_lock(")

    def test_outbox(self):
        self._guarded_before("send_transfer_outbox", "_claim_send_lock(")

    def test_payment_request(self):
        self._guarded_before("submit_payment_request_via_fints",
                             "_claim_send_lock(")

    def test_release_keeps_the_mark_but_is_never_refused(self):
        """The order is at the bank already; its release must be collected
        whatever else runs."""
        body = _block(self.client, "send_transfer_tan")
        self.assertIn("access_guard.note_send_activity(kefiya_login)", body)
        self.assertNotIn("fetch_running_on_access", body)


class TheFetchPathsAsk(unittest.TestCase):

    def test_fetch_all(self):
        body = _block((ROOT / "utils" / "client.py").read_text(), "fetch_all")
        self.assertIn("access_guard.send_activity_on_access(kefiya_login)",
                      body)
        self.assertLess(body.index("send_activity_on_access"),
                        body.index("import_fints_transactions("))

    def test_schedule(self):
        src = (ROOT / "kefiya" / "doctype" / "kefiya_schedule"
               / "kefiya_schedule.py").read_text()
        body = _block(src, "scheduled_import_fints_payments")
        self.assertIn("access_guard.send_activity_on_access(login_name)",
                      body)
        self.assertLess(body.index("send_activity_on_access"),
                        body.index("import_fints_transactions"))

    def test_fetch_after_sending(self):
        src = (ROOT / "utils" / "followup_fetch.py").read_text()
        self.assertIn("access_guard.send_activity_on_access(login)",
                      _block(src, "_access_busy"))
        self.assertIn("access_guard.send_activity_on_access(login)",
                      _block(src, "fetch"))
