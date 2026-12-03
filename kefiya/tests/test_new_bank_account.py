import json
from unittest.mock import patch

import frappe
from frappe.tests.utils import FrappeTestCase

from kefiya.utils.bank_account_controller import BankAccountController

BANK = "_Test Wizard Bank"
IBAN = "DE02120300000000202051"


def create(sender, iban=IBAN):
    """Call new_bank_account the way the wizard's dialog does."""
    return BankAccountController.new_bank_account(
        json.dumps({"bank_party_name": sender, "bank_party_iban": iban}),
        json.dumps({"name": BANK, "bankCode": "", "bic": ""}),
    )


class TestNewBankAccountResult(FrappeTestCase):
    """new_bank_account reports created/attached so the wizard can show a toast."""

    def setUp(self):
        self.addCleanup(frappe.db.rollback)
        if not frappe.db.exists("Bank", BANK):
            frappe.get_doc({"doctype": "Bank", "bank_name": BANK}).insert()

    def shared_iban(self, allowed):
        """Fix Kefiya Settings.allow_shared_iban for this test.

        Patched rather than set, so the test also runs on a site that hasn't
        migrated the field yet.
        """
        real = frappe.db.get_single_value

        def get_single_value(doctype, field, *args, **kwargs):
            if (doctype, field) == ("Kefiya Settings", "allow_shared_iban"):
                return allowed
            return real(doctype, field, *args, **kwargs)

        patcher = patch.object(frappe.db, "get_single_value", side_effect=get_single_value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_new_account_is_created(self):
        self.shared_iban(False)
        result = create("_Test Sender A")
        self.assertTrue(result["status"])
        self.assertTrue(result["created"])
        self.assertFalse(result["attached"])
        self.assertEqual(result["bankAccount"].iban, IBAN)

    def test_existing_account_is_neither_created_nor_attached(self):
        self.shared_iban(False)
        first = create("_Test Sender A")
        again = create("_Test Sender A")
        self.assertFalse(again["created"])
        self.assertFalse(again["attached"])
        self.assertEqual(again["bankAccount"].name, first["bankAccount"].name)

    def test_shared_iban_attaches_to_the_existing_account(self):
        self.shared_iban(True)
        first = create("_Test Sender A")
        second = create("_Test Sender B")
        self.assertFalse(second["created"])
        self.assertTrue(second["attached"])
        self.assertEqual(second["bankAccount"].name, first["bankAccount"].name)
        self.assertEqual(frappe.db.count("Bank Account", {"iban": IBAN}), 1)
