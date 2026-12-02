# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""One collective fetch per bank access at a time, decided on the server.

02.12.2026: a reload after a deploy started the collective fetch a second
time two minutes into the first. The browser's guard (run.busy) lives in the
page and was gone; both runs fetched every account side by side, and eleven
accounts ended on "Deadlock found" while both wrote the same logins.

The claim and its release are run here, taken out of client.py by name and
executed against a stand-in for Redis -- not checked as text.
"""

import ast
import os
import types
import unittest

CLIENT = os.path.join(os.path.dirname(__file__), "..", "..", "utils", "client.py")


def _source():
    with open(CLIENT, encoding="utf-8") as handle:
        return handle.read()


class _FakeRedis:
    """SET NX EX, GET and DELETE, as frappe.cache() offers them."""

    def __init__(self):
        self.data = {}

    def make_key(self, key):
        return "site|" + key

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key] = value.encode() if isinstance(value, str) else value
        return True

    def get(self, key):
        return self.data.get(key)

    def delete(self, key):
        self.data.pop(key, None)


def _load():
    """The two helpers and their constant, with a fake frappe."""
    tree = ast.parse(_source())
    wanted = {"_fetch_lock_key", "_claim_fetch", "_release_fetch"}
    nodes = [n for n in tree.body
             if (isinstance(n, ast.FunctionDef) and n.name in wanted)
             or (isinstance(n, ast.Assign)
                 and any(getattr(t, "id", "") == "FETCH_LOCK_SECONDS" for t in n.targets))]
    module = ast.Module(body=nodes, type_ignores=[])
    redis = _FakeRedis()
    fake_frappe = types.SimpleNamespace(
        cache=lambda: redis,
        safe_decode=lambda b: b.decode() if isinstance(b, bytes) else b)
    namespace = {"frappe": fake_frappe}
    exec(compile(module, CLIENT, "exec"), namespace)
    return namespace, redis


class TestTheClaim(unittest.TestCase):

    def setUp(self):
        self.ns, self.redis = _load()

    def test_a_free_access_is_claimed(self):
        self.assertEqual(self.ns["_claim_fetch"](["A", "B"], "run1"), [])
        self.assertEqual(len(self.redis.data), 2)

    def test_a_second_run_is_refused(self):
        self.ns["_claim_fetch"](["A", "B"], "run1")
        self.assertEqual(self.ns["_claim_fetch"](["B", "C"], "run2"), ["B"])

    def test_all_or_none(self):
        """A refused run must not keep the part it got: C stays free."""
        self.ns["_claim_fetch"](["A", "B"], "run1")
        self.ns["_claim_fetch"](["C", "B"], "run2")
        self.assertEqual(self.ns["_claim_fetch"](["C"], "run3"), [])

    def test_the_end_of_a_run_frees_its_access(self):
        self.ns["_claim_fetch"](["A"], "run1")
        self.ns["_release_fetch"](["A"], "run1")
        self.assertEqual(self.ns["_claim_fetch"](["A"], "run2"), [])

    def test_a_run_releases_only_its_own(self):
        """A claim that ran out may belong to a newer run by now."""
        self.ns["_claim_fetch"](["A"], "run2")
        self.ns["_release_fetch"](["A"], "run1")
        self.assertEqual(self.ns["_claim_fetch"](["A"], "run3"), ["A"])

    def test_a_claim_runs_out(self):
        self.assertGreater(self.ns["FETCH_LOCK_SECONDS"], 3600,
                           "longer than the job may run, shorter than forever")


class TestWhereItSits(unittest.TestCase):

    def setUp(self):
        source = _source()
        self.start = source.split("def start_fetch_group(")[1].split("\ndef ")[0]
        self.group = source.split("def fetch_group(")[1].split("\ndef ")[0]

    def test_claimed_before_anything_is_queued(self):
        self.assertLess(self.start.index("_claim_fetch(ordered, run)"),
                        self.start.index("frappe.enqueue("))
        self.assertIn("if busy:", self.start)

    def test_released_if_queueing_fails(self):
        after = self.start.split("frappe.enqueue(")[1]
        self.assertIn("_release_fetch(ordered, run)", after.split("return {")[0])

    def test_the_worker_releases_however_it_ends(self):
        self.assertIn("finally:", self.group)
        self.assertIn("_release_fetch(ordered, run)",
                      self.group.split("finally:")[-1])


if __name__ == "__main__":
    unittest.main()
