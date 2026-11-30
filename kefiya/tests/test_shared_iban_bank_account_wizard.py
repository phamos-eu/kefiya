import json

import frappe
from frappe.tests.utils import FrappeTestCase

from kefiya.utils.bank_account_controller import BankAccountController

BANK = "_Test Shared IBAN Bank"
# Deliberately not the canonical DE89370400440532013000 example IBAN - that
# one is also used for manually-created demo data on real sites, and a
# collision there trips validate_unique_iban.
IBAN = "DE12500105170648489890"
PREFIX = "_Test Shared IBAN"


def enable_shared_iban(test_case):
    frappe.db.set_single_value("Kefiya Settings", "allow_shared_iban", 1)
    test_case.addCleanup(frappe.db.set_single_value, "Kefiya Settings", "allow_shared_iban", 0)


def ensure_test_customer_group():
    name = f"{PREFIX} Customer Group"
    if not frappe.db.exists("Customer Group", name):
        frappe.get_doc({
            "doctype": "Customer Group",
            "customer_group_name": name,
            "is_group": 0,
        }).insert()
    return name


def make_customer(name):
    if frappe.db.exists("Customer", name):
        return name
    doc = frappe.get_doc({
        "doctype": "Customer",
        "customer_name": name,
        "customer_group": ensure_test_customer_group(),
    })
    if doc.meta.has_field("shortname"):
        # Some sites (e.g. gallehr) customize Customer with a mandatory
        # "shortname" field.
        doc.shortname = name
    return doc.insert().name


def make_bank_account(account_name, iban, party=None, party_type=None):
    if not frappe.db.exists("Bank", BANK):
        frappe.get_doc({"doctype": "Bank", "bank_name": BANK}).insert()
    return frappe.get_doc({
        "doctype": "Bank Account",
        "account_name": account_name,
        "bank": BANK,
        "iban": iban,
        "party": party,
        "party_type": party_type,
    }).insert()


def make_bank_transaction(name_suffix, iban, bank_party_name, party=""):
    # Mirrors kefiya's own import (import_bank_transaction.py): inserted
    # already submitted via docstatus=1, rather than via .submit(), so this
    # doesn't trigger ERPNext's unrelated "Enable Party Matching" auto-match
    # in before_submit on sites that have that core setting turned on.
    return frappe.get_doc({
        "doctype": "Bank Transaction",
        "date": "2026-01-01",
        "deposit": 10,
        "description": f"{PREFIX} {name_suffix}",
        "bank_party_iban": iban,
        "bank_party_name": bank_party_name,
        "party_type": "Customer" if party else None,
        "party": party,
        "docstatus": 1,
    }).insert()


class TestSharedIbanBankWizardQuery(FrappeTestCase):
    """BankAccountController.get_missing_bank_accounts"""

    def setUp(self):
        self.addCleanup(frappe.db.rollback)
        frappe.db.set_single_value("Kefiya Settings", "allow_shared_iban", 0)

    def test_iban_with_existing_account_hidden_by_default(self):
        make_bank_account(f"{PREFIX} Party A", IBAN)
        make_bank_transaction("tx1", IBAN, "Party B")

        rows = [r.bank_party_iban for r in BankAccountController().get_missing_bank_accounts()]
        self.assertNotIn(IBAN, rows)

    def test_iban_with_existing_account_resurfaces_when_shared_iban_enabled(self):
        enable_shared_iban(self)
        make_bank_account(f"{PREFIX} Party A", IBAN)
        make_bank_transaction("tx1", IBAN, "Party B")

        rows = [r.bank_party_iban for r in BankAccountController().get_missing_bank_accounts()]
        self.assertIn(IBAN, rows)

    def test_iban_fully_assigned_does_not_resurface_when_shared_iban_enabled(self):
        enable_shared_iban(self)
        party_a = make_customer(f"{PREFIX} Customer A")
        make_bank_account(f"{PREFIX} Party A", IBAN)
        make_bank_transaction("tx1", IBAN, "Party A", party=party_a)

        rows = [r.bank_party_iban for r in BankAccountController().get_missing_bank_accounts()]
        self.assertNotIn(IBAN, rows)


class TestSharedIbanNewBankAccount(FrappeTestCase):
    """BankAccountController.new_bank_account"""

    def setUp(self):
        self.addCleanup(frappe.db.rollback)
        frappe.db.set_single_value("Kefiya Settings", "allow_shared_iban", 0)
        # ERPNext's own "Enable Party Matching" (unrelated core feature) can
        # auto-assign a party via fuzzy matching as soon as a Bank Transaction
        # is inserted with docstatus=1 - disable it so these tests only
        # observe kefiya's own party-assignment logic.
        frappe.db.set_single_value("Accounts Settings", "enable_party_matching", 0)
        self.bank_data = json.dumps({"name": BANK, "bankCode": "12345678", "bic": "TESTDEFFXXX"})

    def payment_doc(self, party, bank_party_name):
        return json.dumps({
            "party_type": "Customer",
            "party": party,
            "bank_party_name": bank_party_name,
            "bank_party_iban": IBAN,
        })

    def test_second_party_attaches_to_existing_account_instead_of_duplicating(self):
        enable_shared_iban(self)
        party_a = make_customer(f"{PREFIX} Customer A")
        party_b = make_customer(f"{PREFIX} Customer B")

        result_a = BankAccountController.new_bank_account(
            self.payment_doc(party_a, "Party A"), self.bank_data
        )
        result_b = BankAccountController.new_bank_account(
            self.payment_doc(party_b, "Party B"), self.bank_data
        )

        self.assertEqual(result_a["bankAccount"].name, result_b["bankAccount"].name)
        self.assertEqual(
            frappe.db.count("Bank Account", {"iban": IBAN}), 1,
            "a second party sharing the IBAN must not create a duplicate Bank Account",
        )

    def test_only_matching_counterparty_name_is_claimed(self):
        enable_shared_iban(self)
        party_a = make_customer(f"{PREFIX} Customer A")

        tx_a = make_bank_transaction("tx-a", IBAN, "Party A")
        tx_b = make_bank_transaction("tx-b", IBAN, "Party B")

        BankAccountController.new_bank_account(self.payment_doc(party_a, "Party A"), self.bank_data)

        self.assertEqual(frappe.db.get_value("Bank Transaction", tx_a.name, "party"), party_a)
        self.assertEqual(frappe.db.get_value("Bank Transaction", tx_b.name, "party"), "")
