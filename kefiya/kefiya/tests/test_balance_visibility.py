# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""Who may see what is on a bank account.

The site decides with a field permission level; code that reads the balance
fields itself -- the account standing at transfer entry, the fetch log --
asks before it hands a number on. Run against a stand-in for frappe.
"""

import inspect
import os
import sys
import types
import unittest

from kefiya.kefiya.tests.module_isolation import load_against


def _fake(permlevel, levels, user="u@example.com"):
    fake = types.ModuleType("frappe")
    field = types.SimpleNamespace(permlevel=permlevel)
    meta = types.SimpleNamespace(
        get_field=lambda name: field if name == "custom_account_balance"
        else None,
        get_permlevel_access=lambda ptype="read", user=None: list(levels),
        has_field=lambda name: True)
    fake.get_meta = lambda doctype: meta
    fake.session = types.SimpleNamespace(user=user)
    fake.db = types.SimpleNamespace(
        get_value=lambda *a, **k: {"custom_account_balance": 5000.0,
                                   "custom_credit_line": 0.0,
                                   "account": None,
                                   "last_integration_date": "2026-11-01"})
    fake.whitelist = lambda *a, **k: (lambda fn: fn)
    fake._ = lambda s: s
    return fake


class _Base(unittest.TestCase):

    def load(self, module, fake, more=None):
        return load_against(self, module, dict(more or {}, frappe=fake),
                            fresh=("kefiya.utils.balance_visibility",))


class TestTheSiteDecides(_Base):

    def test_level_zero_says_nothing(self):
        bv = self.load("kefiya.utils.balance_visibility", _fake(0, [0]))
        self.assertTrue(bv.may_see_balances())

    def test_a_raised_level_needs_the_role(self):
        bv = self.load("kefiya.utils.balance_visibility", _fake(1, [0]))
        self.assertFalse(bv.may_see_balances())
        bv = self.load("kefiya.utils.balance_visibility", _fake(1, [0, 1]))
        self.assertTrue(bv.may_see_balances())

    def test_administrator(self):
        bv = self.load("kefiya.utils.balance_visibility",
                       _fake(1, [0], user="Administrator"))
        self.assertTrue(bv.may_see_balances())


class TestTheStandingAtTransferEntry(_Base):

    def standing(self, levels):
        more = {} if "frappe.utils" in sys.modules else {
            "frappe.utils": types.ModuleType("frappe.utils")}
        ak = self.load("kefiya.utils.account_kind", _fake(1, levels), more)
        ak._currency_of = lambda account: "EUR"
        return ak.account_standing("ACC-1")

    def test_hidden_without_the_level(self):
        got = self.standing([0])
        self.assertEqual(got.get("hidden"), 1)
        self.assertIsNone(got.get("balance"))
        self.assertNotIn("available", got)

    def test_shown_with_it(self):
        got = self.standing([0, 1])
        self.assertEqual(got.get("balance"), 5000.0)
        self.assertNotIn("hidden", got)


class TestTheFetchLog(unittest.TestCase):

    def test_the_summary_is_scrubbed(self):
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)))), "utils", "client.py")
        with open(path, encoding="utf-8") as handle:
            source = handle.read()
        part = source.split('summary["balance"] = _optional_fetch(')[1]
        part = part.split("# 2b)")[0]
        self.assertIn('if summary["balance"] and not may_see_balances():',
                      part)
        self.assertIn('"hidden": 1', part)
        self.assertNotIn('"balance": summary', part)


class TestAMigrateKeepsTheSitesLevel(unittest.TestCase):

    def test_existing_levels_are_carried(self):
        fake = types.ModuleType("frappe")
        levels = {("Bank Account", "custom_account_balance"): 1}
        fake.db = types.SimpleNamespace(
            get_value=lambda dt, flt, field: levels.get(
                (flt["dt"], flt["fieldname"])))
        cf = types.ModuleType(
            "frappe.custom.doctype.custom_field.custom_field")
        cf.create_custom_fields = lambda *a, **k: None
        ps = types.ModuleType(
            "frappe.custom.doctype.property_setter.property_setter")
        ps.make_property_setter = lambda *a, **k: None
        replacements = {name: types.ModuleType(name) for name in (
            "frappe.custom", "frappe.custom.doctype",
            "frappe.custom.doctype.custom_field",
            "frappe.custom.doctype.property_setter")}
        replacements.update({
            "frappe": fake,
            "frappe.custom.doctype.custom_field.custom_field": cf,
            "frappe.custom.doctype.property_setter.property_setter": ps,
        })
        install = load_against(self, "kefiya.setup.install", replacements)
        got = install.keep_site_permlevels({
            "Bank Account": [{"fieldname": "custom_account_balance"},
                             {"fieldname": "custom_credit_line"}]})
        self.assertEqual(got["Bank Account"][0]["permlevel"], 1)
        self.assertNotIn("permlevel", got["Bank Account"][1])
        self.assertIn("keep_site_permlevels(get_custom_fields())",
                      inspect.getsource(install.after_migrate))


if __name__ == "__main__":
    unittest.main()
