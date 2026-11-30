import frappe
from frappe.tests.utils import FrappeTestCase

BANK = "_Test IBAN Bank"
# Deliberately not the canonical DE89370400440532013000 example IBAN - that
# one is also used for manually-created demo data on real sites, and a
# collision there trips validate_unique_iban regardless of this test's intent.
IBAN = "DE12500105170648489890"


def make_bank_account(name, iban=None):
    return frappe.get_doc({
        "doctype": "Bank Account",
        "account_name": name,
        "bank": BANK,
        "iban": iban,
    }).insert()


class TestUniqueIban(FrappeTestCase):
    """kefiya.utils.bank_account_controller.validate_unique_iban"""

    def setUp(self):
        self.addCleanup(frappe.db.rollback)
        frappe.db.set_single_value("Kefiya Settings", "allow_shared_iban", 0)
        if not frappe.db.exists("Bank", BANK):
            frappe.get_doc({"doctype": "Bank", "bank_name": BANK}).insert()

    def test_accounts_without_iban_can_coexist(self):
        make_bank_account("_Test No IBAN 1")
        make_bank_account("_Test No IBAN 2")

    def test_same_iban_is_rejected(self):
        make_bank_account("_Test IBAN 1", IBAN)
        self.assertRaises(frappe.ValidationError, make_bank_account, "_Test IBAN 2", IBAN)

    def test_same_iban_allowed_when_shared_iban_enabled(self):
        frappe.db.set_single_value("Kefiya Settings", "allow_shared_iban", 1)
        self.addCleanup(
            frappe.db.set_single_value, "Kefiya Settings", "allow_shared_iban", 0
        )
        make_bank_account("_Test Shared IBAN 1", IBAN)
        make_bank_account("_Test Shared IBAN 2", IBAN)
