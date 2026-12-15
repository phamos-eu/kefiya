# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""Bookings and balance a few minutes after a send -- not during a series.

Rule given on 15.12.2026: after a transfer or instant transfer the account's
current bookings are fetched automatically, delayed, because the bank needs a
moment and because several orders usually go out one after another.

Run against a small stand-in for frappe: the note a send leaves, how further
sends push it back up to a ceiling, that a busy access waits, and that the
send paths leave the note.
"""

import json
import pathlib
import time
import types
import unittest

from kefiya.kefiya.tests.module_isolation import load_against

ROOT = pathlib.Path(__file__).resolve().parents[2]


class _Cache:
    def __init__(self):
        self.hash = {}
        self.plain = {}

    def hget(self, name, key):
        return self.hash.get(name, {}).get(key)

    def hset(self, name, key, value):
        self.hash.setdefault(name, {})[key] = value

    def hgetall(self, name):
        return dict(self.hash.get(name, {}))

    def hdel(self, name, key):
        self.hash.get(name, {}).pop(key, None)

    def make_key(self, key):
        return key

    def get(self, key):
        return self.plain.get(key)


def _fake_frappe(cache, settings=None, logins=None):
    frappe = types.ModuleType("frappe")
    frappe._ = lambda s: s
    frappe.cache = lambda: cache
    frappe.safe_decode = lambda v: v.decode() if isinstance(v, bytes) else v
    frappe.enqueued = []
    frappe.enqueue = lambda method, **kw: frappe.enqueued.append(kw)
    logins = logins or {}

    def get_value(doctype, name, fields, as_dict=False):
        if doctype == "Kefiya Settings":
            return settings or {}
        row = logins.get(name, {})
        if as_dict:
            return {f: row.get(f) for f in fields}
        return tuple(row.get(f) for f in fields)

    frappe.db = types.SimpleNamespace(
        get_value=get_value,
        get_single_value=lambda doctype, field: (settings or {}).get(field),
        exists=lambda doctype, name: name in logins)
    frappe.get_all = lambda doctype, filters=None, pluck=None: [
        n for n, r in logins.items()
        if r.get("blz") == filters["blz"]
        and r.get("fints_login") == filters["fints_login"]]
    frappe.logger = lambda *a: types.SimpleNamespace(
        exception=lambda *a, **k: None)
    return frappe


def _fake_utils():
    utils = types.ModuleType("frappe.utils")
    utils.cint = lambda v: int(v or 0)
    return utils


class NoteArithmetic(unittest.TestCase):
    """The pure part: no frappe at all."""

    def setUp(self):
        self.mod = load_against(self, "kefiya.utils.followup_fetch", {
            "frappe": _fake_frappe(_Cache()), "frappe.utils": _fake_utils()})

    def test_first_send_waits_the_wait(self):
        note = self.mod.next_note(None, 1000, 180, 900)
        self.assertEqual(note, {"first": 1000, "due": 1180})

    def test_further_send_pushes_back(self):
        note = self.mod.next_note({"first": 1000, "due": 1180}, 1100, 180, 900)
        self.assertEqual(note["due"], 1280)
        self.assertEqual(note["first"], 1000)

    def test_ceiling_from_the_first_send(self):
        note = self.mod.next_note({"first": 1000, "due": 1850}, 1800, 180, 900)
        self.assertEqual(note["due"], 1900)

    def test_due_and_stale(self):
        self.assertTrue(self.mod.is_due({"due": 10}, 10))
        self.assertFalse(self.mod.is_due({"due": 11}, 10))
        self.assertFalse(self.mod.is_due(None, 10))
        self.assertTrue(self.mod.is_stale({"first": 0}, 7 * 3600))


class NoteFromSettings(unittest.TestCase):

    def load(self, settings):
        self.cache = _Cache()
        return load_against(self, "kefiya.utils.followup_fetch", {
            "frappe": _fake_frappe(self.cache, settings),
            "frappe.utils": _fake_utils()})

    def test_defaults_when_unset(self):
        mod = self.load({})
        self.assertEqual(mod.settings(), (True, 180, 900))

    def test_ceiling_never_below_the_wait(self):
        mod = self.load({"followup_fetch_enabled": 1,
                         "followup_fetch_wait_minutes": 10,
                         "followup_fetch_max_minutes": 5})
        self.assertEqual(mod.settings(), (True, 600, 600))

    def test_switched_off_leaves_no_note(self):
        mod = self.load({"followup_fetch_enabled": 0})
        mod.note_sent("L1")
        self.assertEqual(self.cache.hgetall(mod.NOTES_KEY), {})

    def test_note_sent_writes_one_note_per_login(self):
        mod = self.load({})

        class D(dict):
            pass

        mod.note_sent_for([D(kefiya_login="L1"), D(kefiya_login="L1"),
                           D(kefiya_login="L2")])
        notes = self.cache.hgetall(mod.NOTES_KEY)
        self.assertEqual(sorted(notes), ["L1", "L2"])
        self.assertIn("due", json.loads(notes["L1"]))


class ServingTheNotes(unittest.TestCase):

    def setUp(self):
        self.cache = _Cache()
        self.logins = {
            "A1": {"blz": "99999999", "fints_login": "u"},
            "A2": {"blz": "99999999", "fints_login": "u"},
        }
        self.frappe = _fake_frappe(self.cache, {}, self.logins)
        self.mod = load_against(self, "kefiya.utils.followup_fetch", {
            "frappe": self.frappe, "frappe.utils": _fake_utils()})
        self.mod._access_busy = lambda access, login: False

    def note(self, login, offset):
        now = time.time()
        self.cache.hset(self.mod.NOTES_KEY, login,
                        json.dumps({"first": now - 60, "due": now + offset}))

    def test_one_job_per_access_and_notes_taken_off(self):
        self.note("A1", -1)
        self.note("A2", -1)
        self.mod.run_due()
        self.assertEqual(len(self.frappe.enqueued), 1)
        self.assertEqual(sorted(self.frappe.enqueued[0]["logins"]),
                         ["A1", "A2"])
        self.assertEqual(self.cache.hgetall(self.mod.NOTES_KEY), {})

    def test_not_yet_due_stays(self):
        self.note("A1", 600)
        self.mod.run_due()
        self.assertEqual(self.frappe.enqueued, [])
        self.assertIn("A1", self.cache.hgetall(self.mod.NOTES_KEY))

    def test_busy_access_waits(self):
        self.mod._access_busy = lambda access, login: True
        self.note("A1", -1)
        self.mod.run_due()
        self.assertEqual(self.frappe.enqueued, [])
        self.assertIn("A1", self.cache.hgetall(self.mod.NOTES_KEY))

    def test_unknown_login_is_dropped(self):
        self.note("gone", -1)
        self.mod.run_due()
        self.assertEqual(self.frappe.enqueued, [])
        self.assertEqual(self.cache.hgetall(self.mod.NOTES_KEY), {})


class WiredIntoTheSendPaths(unittest.TestCase):
    """Source checks: the note is left where the bank took the money."""

    def setUp(self):
        self.client = (ROOT / "utils" / "client.py").read_text()
        self.hooks = (ROOT / "hooks.py").read_text()

    def _block(self, name):
        start = self.client.index("def " + name + "(")
        end = self.client.find("\ndef ", start + 1)
        return self.client[start:end]

    def test_mark_sent_notes_only_immediate_orders(self):
        body = self._block("_mark_sent")
        self.assertIn("if not scheduled:", body)
        self.assertIn("followup_fetch.note_sent_for(docs)", body)

    def test_payment_request_path_notes(self):
        body = self._block("submit_payment_request_via_fints")
        self.assertIn('== "submitted"', body)
        self.assertIn("followup_fetch.note_sent(kefiya_login)", body)

    def test_release_without_transfer_notes(self):
        body = self._block("send_transfer_tan")
        self.assertIn("followup_fetch.note_sent(kefiya_login)", body)

    def test_scheduler_runs_every_minute(self):
        self.assertIn('"* * * * *"', self.hooks)
        self.assertIn("kefiya.utils.followup_fetch.run_due", self.hooks)

    def test_never_interactive(self):
        src = (ROOT / "utils" / "followup_fetch.py").read_text()
        # Built like the nightly run: no interactive dict, so no TAN prompt.
        self.assertIn("controller_class(login).import_fints_transactions", src)
        self.assertNotIn('"enabled": True', src)
