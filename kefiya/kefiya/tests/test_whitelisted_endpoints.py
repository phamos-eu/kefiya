# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

import importlib
import os
import re
import unittest

import frappe


APP_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

#: `kefiya.utils.client.foo` and friends, as written in frappe.call({method: ...})
CALL_PATTERN = re.compile(
    r"[\"']((?:kefiya)(?:\.[A-Za-z_][A-Za-z0-9_]*)+)[\"']")


def _js_files():
    for base, dirs, files in os.walk(APP_ROOT):
        dirs[:] = [d for d in dirs if d not in ("node_modules", "dist", ".git")]
        for name in files:
            if name.endswith(".js"):
                yield os.path.join(base, name)


class TestEveryCalledEndpointExists(unittest.TestCase):
    """Every kefiya method a script calls must exist and be whitelisted.

    `kefiya.utils.client.add_sales_invoice_payment` was called by the payment
    assignment wizard and had never been written. Frappe answers a missing
    method with HTTP 404, which the user sees as the "Nicht gefunden" dialog --
    the button simply did nothing, with no error anywhere in the log.
    """

    def _dotted_calls(self):
        found = {}
        for path in _js_files():
            with open(path, encoding="utf-8") as handle:
                for match in CALL_PATTERN.finditer(handle.read()):
                    found.setdefault(match.group(1), set()).add(
                        os.path.relpath(path, APP_ROOT))
        return found

    def test_no_call_points_at_a_missing_method(self):
        missing = []
        not_whitelisted = []

        for dotted, sources in self._dotted_calls().items():
            module_path, _sep, method_name = dotted.rpartition(".")
            if "." not in module_path:
                # A JavaScript namespace such as `kefiya.tools`, not a server
                # method: `kefiya` itself imports fine, so this has to be
                # filtered out here or every one of them reads as missing.
                continue
            try:
                module = importlib.import_module(module_path)
            except ImportError:
                continue
            method = getattr(module, method_name, None)
            if method is None:
                missing.append((dotted, sorted(sources)))
                continue
            # Frappe registers whitelisted functions in a set and also marks
            # them on the function; either is proof enough.
            registered = method in getattr(frappe, "whitelisted", ())
            if not (registered or getattr(method, "whitelisted", False)):
                not_whitelisted.append((dotted, sorted(sources)))

        self.assertEqual(
            missing, [],
            "These methods are called from JavaScript but do not exist; every "
            "click answers with a 404.",
        )
        self.assertEqual(
            not_whitelisted, [],
            "These methods exist but are not whitelisted, so frappe.call "
            "refuses them.",
        )


class TestReconcileAmount(unittest.TestCase):
    """The reconcile button must allocate a number, and never more than either
    side has open."""

    def test_allocation_is_capped_on_both_sides(self):
        import inspect

        from kefiya.utils import client

        source = inspect.getsource(client.add_sales_invoice_payment)
        self.assertIn("min(unallocated, outstanding)", source)
        self.assertIn(
            'frappe.has_permission(\n        "Bank Transaction", ptype="write", '
            "doc=transaction, throw=True)", source,
            "The check has to be document-bound: a DocType-level check alone "
            "lets a user narrowed by a User Permission reconcile against any "
            "bank transaction.",
        )

    def test_the_wizard_sends_a_raw_amount(self):
        path = os.path.join(
            APP_ROOT, "kefiya", "page", "assign_payment_entries",
            "assign_payment_entries.js")
        with open(path, encoding="utf-8") as handle:
            source = handle.read()
        self.assertNotIn(
            "amount: format_currency(", source,
            "reconcile_vouchers runs flt() over this value; a localised "
            "string reduces to a nonsense allocation.",
        )


class TestFetchGroups(unittest.TestCase):
    """Parallel fetching is only safe across bank accesses, never within one."""

    def test_grouping_key_hides_the_credential(self):
        import inspect

        from kefiya.utils import client

        source = inspect.getsource(client.get_fetch_groups)
        self.assertIn("hashlib.sha256", source)
        self.assertIn(
            '"key": key', source,
            "The browser gets a hash, never the FinTS login itself.",
        )
        self.assertNotIn(
            '"fints_login": row', source,
            "The FinTS login is a credential and must not leave the server.",
        )

    def test_excluded_and_unconfigured_logins_are_left_out(self):
        import inspect

        from kefiya.utils import client

        source = inspect.getsource(client.get_fetch_groups)
        self.assertIn('row.get("skip_fetch")', source)
        self.assertIn('not row.get("account_iban")', source)

    def test_groups_are_ordered_longest_first(self):
        import inspect

        from kefiya.utils import client

        source = inspect.getsource(client.get_fetch_groups)
        self.assertIn(
            "-len(item[1])", source,
            "The longest chain has to start first, otherwise the whole run "
            "waits for it at the end.",
        )

    def test_grouping_is_by_access_not_by_bank(self):
        """Two different accesses at the same bank must not share a dialog."""
        import inspect

        from kefiya.utils import client

        source = inspect.getsource(client.get_fetch_groups)
        self.assertIn(
            '"{0}|{1}".format(row.get("blz")', source,
            "BLZ alone would merge two separate accesses at the same bank.",
        )
        self.assertIn('row.get("fints_login")', source)


class TestSchedulerFrequencyGate(unittest.TestCase):
    """A login that can never succeed used to be retried on every tick.

    The gate read the last SUBMITTED Kefiya Import, and a failed run leaves
    none -- the recovery rolls back even the draft. Six loan accounts and a
    dozen misconfigured IBANs therefore contacted their banks three times an
    hour, every hour, and wrote an Error Log entry each time.
    """

    def _source(self):
        import inspect

        from kefiya.kefiya.doctype.kefiya_schedule import kefiya_schedule

        return inspect.getsource(
            kefiya_schedule.scheduled_import_fints_payments)

    def test_a_failed_attempt_also_closes_the_gate(self):
        source = self._source()
        self.assertIn("last_fetch_attempt", source)
        self.assertIn(
            "ATTEMPT_RETRY_GAP_DAYS", source,
            "A failed run has to close the gate too, or a login that can never "
            "succeed is retried three times an hour forever.",
        )
        self.assertIn(
            "if last_attempt and (today - getdate(last_attempt)).days", source,
            "Two separate gates: a success closes it for the configured "
            "frequency, a bare attempt only until the next day.",
        )

    def test_the_attempt_is_recorded_on_both_paths(self):
        import inspect

        from kefiya.kefiya.doctype.kefiya_schedule import kefiya_schedule

        # Both ways out -- a failure and a TAN request -- go through
        # _recover_from_login, which records the attempt for either.
        for path in (kefiya_schedule._recover_from_failed_login,
                     kefiya_schedule._recover_from_tan_wanted):
            self.assertIn("_recover_from_login(", inspect.getsource(path))
        self.assertIn(
            "_record_fetch_attempt(login_name)", inspect.getsource(
                kefiya_schedule._recover_from_login),
            "Without this the failure path leaves no trace and the gate stays "
            "open.",
        )
        self.assertIn("_record_fetch_attempt", self._source())

    def test_recording_uses_the_document_lifecycle(self):
        import inspect

        from kefiya.kefiya.doctype.kefiya_schedule import kefiya_schedule

        source = inspect.getsource(kefiya_schedule._record_fetch_attempt)
        self.assertIn("login.save(", source)
        self.assertNotIn(
            "db_set", source,
            "Direct database writes are not allowed; go through the document.",
        )
        self.assertIn(
            "except Exception:", source,
            "Recording the attempt must never end the batch.",
        )

    def test_the_field_exists_on_the_doctype(self):
        self.assertTrue(
            frappe.get_meta("Kefiya Login").has_field("last_fetch_attempt"))


def _is_whitelist(decorator):
    """@frappe.whitelist and @frappe.whitelist(...)."""
    target = decorator.func if hasattr(decorator, "func") else decorator
    return getattr(target, "attr", "") == "whitelist"


def _followable(call):
    """Only calls that plainly name one of the app's own helpers.

    helper(...), self.method(...) and module._helper(...). Not obj.get(...),
    frappe.get_list(...) or anything else reached through another object's
    public attribute: the index knows functions by name only, and a gate in
    some unrelated function called "get" must not make every caller of
    dict.get look gated.
    """
    func = call.func
    if hasattr(func, "id"):
        return True
    if getattr(getattr(func, "value", None), "id", None) == "self":
        return True
    return getattr(func, "attr", "").startswith("_")


def _called_name(call):
    """frappe.has_permission(...) -> "has_permission"; f(...) -> "f"."""
    func = call.func
    return getattr(func, "attr", None) or getattr(func, "id", None)


class TestEveryEndpointIsGated(unittest.TestCase):
    """A @frappe.whitelist() function is callable by any logged-in user.

    Several of them contact the bank, read balances or move money, so each one
    has to decide for itself who may call it -- the decorator does not. This
    walks every whitelisted function in the app and insists on a gate.
    """

    #: What decides who may call: frappe's permission check, a document's
    #: own check_permission, and a role gate. A gate does not have to be
    #: written out in the endpoint -- delegating to a helper whose job it is
    #: counts, and the walk below follows the calls to find out. It used to
    #: be a list of helper NAMES, which had to grow with every helper and
    #: broke silently when one was renamed.
    GATES = ("has_permission", "check_permission", "only_for")

    #: And a function that refuses on its own: frappe.PermissionError is what
    #: a role check of its own throws (kontenpruefung._darf_pruefen).
    REFUSAL = "PermissionError"

    #: How far a call is followed. Every gate found so far sits within two.
    DEPTH = 3

    #: Endpoints that legitimately carry no gate of their own, each with the
    #: reason. Anything not on this list must gate itself.
    UNGATED_BY_DESIGN = {
        # Overrides a core method; the core implementation does the checking.
        "overrides/user.py::update_password",
        # frappe.get_list applies read permissions and User Permissions, so a
        # caller only ever sees the accesses they may read.
        "utils/client.py::get_fetch_groups",
        # Answering a permission question IS its job.
        "utils/client.py::has_page_permission",
        # frappe.desk.reportview.execute applies permissions itself.
        "utils/client.py::get_bank_transaction_wizard_list",
        # Document.insert and Document.save check create and write.
        "kefiya/doctype/kefiya_bank_statement_import/"
        "kefiya_bank_statement_import.py::save_import_template",
        # frappe.get_list over the logins.
        "utils/account_kind.py::transfer_sources",
    }

    def _functions(self):
        """Every function of the app: {name: [node, ...]}, and the endpoints.

        Methods are indexed by name as well, so self._helper() resolves like
        a module function. A name defined twice is followed into each
        definition; a gate in any of them counts.
        """
        import ast

        index, endpoints = {}, []
        for base, dirs, files in os.walk(APP_ROOT):
            dirs[:] = [d for d in dirs if d not in ("__pycache__", ".git")]
            for name in files:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(base, name)
                with open(path, encoding="utf-8") as handle:
                    tree = ast.parse(handle.read())
                rel = os.path.relpath(path, APP_ROOT)
                for node in ast.walk(tree):
                    if not isinstance(node, (ast.FunctionDef,
                                             ast.AsyncFunctionDef)):
                        continue
                    index.setdefault(node.name, []).append(node)
                    if any(_is_whitelist(d) for d in node.decorator_list):
                        endpoints.append((rel, node))
        return index, endpoints

    def _gated(self, node, index, depth, seen):
        """Does this function, or one it calls, decide who may call it?"""
        import ast

        if id(node) in seen:
            return False
        seen.add(id(node))
        for call in ast.walk(node):
            if getattr(call, "attr", None) == self.REFUSAL:
                return True
            if not isinstance(call, ast.Call):
                continue
            name = _called_name(call)
            if name in self.GATES:
                return True
            if depth and _followable(call) and name in index and any(
                    self._gated(helper, index, depth - 1, seen)
                    for helper in index[name]):
                return True
        return False

    def test_no_whitelisted_endpoint_is_open(self):
        index, endpoints = self._functions()
        open_endpoints = sorted(
            "{0}::{1}".format(rel, node.name) for rel, node in endpoints
            if "{0}::{1}".format(rel, node.name) not in self.UNGATED_BY_DESIGN
            and not self._gated(node, index, self.DEPTH, set()))

        self.assertEqual(
            open_endpoints, [],
            "These endpoints are callable by any logged-in user without a "
            "permission check. Add frappe.has_permission(...), or add them to "
            "UNGATED_BY_DESIGN with the reason.",
        )

    def test_the_walk_tells_a_gate_from_none(self):
        """Checked on code of its own, so it does not depend on which
        endpoints the app happens to have: a walk that never follows a call,
        or follows every one, would otherwise pass unnoticed."""
        import ast

        tree = ast.parse(
            "def gate():\n"
            "    frappe.has_permission('Bank Account', throw=True)\n"
            "def behind_a_helper():\n"
            "    gate()\n"
            "    return 1\n"
            "def get():\n"
            "    frappe.only_for('System Manager')\n"
            "def through_an_attribute():\n"
            "    return row.get('iban')\n"
            "def check_start(self):\n"
            "    self.check_permission('write')\n"
            "def through_self(self):\n"
            "    self.check_start()\n"
            "def open_one():\n"
            "    return frappe.db.get_value('Bank Account', 'x', 'iban')\n")
        index = {node.name: [node] for node in tree.body}
        self.assertTrue(self._gated(index["behind_a_helper"][0], index,
                                    self.DEPTH, set()))
        self.assertFalse(self._gated(index["open_one"][0], index,
                                     self.DEPTH, set()))
        self.assertFalse(
            self._gated(index["through_an_attribute"][0], index, self.DEPTH,
                        set()),
            "row.get(...) is not the app's get(); following it would pass "
            "every endpoint that reads a dict.")
        self.assertTrue(self._gated(index["through_self"][0], index,
                                    self.DEPTH, set()))

    def test_the_allowlist_has_not_gone_stale(self):
        """An entry that no longer names a real endpoint hides the next one."""
        _index, endpoints = self._functions()
        found = {"{0}::{1}".format(rel, node.name) for rel, node in endpoints}
        self.assertEqual(
            sorted(self.UNGATED_BY_DESIGN - found), [],
            "The allowlist names endpoints that no longer exist.",
        )
