# custom_app/custom_app/overrides.py

import frappe
import json
from erpnext import get_default_cost_center
from erpnext.setup.utils import get_exchange_rate
from frappe.utils import cstr, flt
from frappe import _
from erpnext.accounts.doctype.bank_reconciliation_tool.bank_reconciliation_tool import (
    reconcile_vouchers,
)
from kefiya.utils.statement_import.importer import get_or_create_cost_center

@frappe.whitelist()
def custom_create_journal_entry_bts(
    bank_transaction_name,
    reference_number=None,
    reference_date=None,
    posting_date=None,
    entry_type=None,
    second_account=None,
    account=None,
    mode_of_payment=None,
    party_type=None,
    party=None,
    allow_edit=None,
):
    _check_permissions(bank_transaction_name, party_type, party)

    # Create a new journal entry based on the bank transaction
    bt_fields = ["name", "deposit", "withdrawal", "bank_account", "currency"]
    bt_meta = frappe.get_meta("Bank Transaction")
    if bt_meta.has_field("cost_center"):
        bt_fields.append("cost_center")
    bank_transaction = frappe.db.get_values(
        "Bank Transaction",
        bank_transaction_name,
        fieldname=bt_fields,
        as_dict=True,
    )[0]
    company_account = frappe.get_value("Bank Account", bank_transaction.bank_account, "account")
    account_type = frappe.db.get_value("Account", second_account, "account_type")
    if account_type in ["Receivable", "Payable"]:
        if not (party_type and party):
            frappe.throw(
                _("Party Type and Party is required for Receivable / Payable account {0}").format(
                    second_account
                )
            )

    company = frappe.get_value("Account", company_account, "company")
    cost_center = bank_transaction.get("cost_center")
    if cost_center and frappe.db.get_single_value("Kefiya Settings", "auto_create_cost_center"):
        cost_center = get_or_create_cost_center(cost_center, company)
    cost_center = cost_center or get_default_cost_center(company)
    company_default_currency = frappe.get_cached_value("Company", company, "default_currency")
    company_account_currency = frappe.get_cached_value("Account", company_account, "account_currency")
    second_account_currency = frappe.get_cached_value("Account", second_account, "account_currency")

    # determine if multi-currency Journal or not
    is_multi_currency = (
        True
        if company_default_currency != company_account_currency
        or company_default_currency != second_account_currency
        or company_default_currency != bank_transaction.currency
        else False
    )

    accounts = []
    second_account_dict = {
        "account": second_account,
        "account_currency": second_account_currency,
        "credit_in_account_currency": bank_transaction.deposit,
        "debit_in_account_currency": bank_transaction.withdrawal,
        "party_type": party_type,
        "party": party,
        "cost_center": cost_center,
    }


    reverse_second_account_dict = {
        "account": second_account,
        "account_currency": second_account_currency,
        "credit_in_account_currency": bank_transaction.withdrawal,
        "debit_in_account_currency": bank_transaction.deposit,
        "party_type": party_type,
        "party": party,
        "cost_center": cost_center,
    }

    company_account_dict = {
        "account": company_account,
        "account_currency": company_account_currency,
        "bank_account": bank_transaction.bank_account,
        "credit_in_account_currency": bank_transaction.withdrawal,
        "debit_in_account_currency": bank_transaction.deposit,
        "cost_center": cost_center,
    }

    # convert transaction amount to company currency
    if is_multi_currency:
        exc_rate = get_exchange_rate(bank_transaction.currency, company_default_currency, posting_date)
        if not exc_rate:
            frappe.throw('Set the transaction exchange rate.')
        withdrawal_in_company_currency = flt(exc_rate * abs(bank_transaction.withdrawal))
        deposit_in_company_currency = flt(exc_rate * abs(bank_transaction.deposit))
    else:
        withdrawal_in_company_currency = bank_transaction.withdrawal
        deposit_in_company_currency = bank_transaction.deposit

    # if second account is of foreign currency, convert and set debit and credit fields.
    if second_account_currency != company_default_currency:
        exc_rate = get_exchange_rate(second_account_currency, company_default_currency, posting_date)
        second_account_dict.update(
            {
                "exchange_rate": exc_rate,
                "credit": deposit_in_company_currency,
                "debit": withdrawal_in_company_currency,
                "credit_in_account_currency": flt(deposit_in_company_currency / exc_rate) or 0,
                "debit_in_account_currency": flt(withdrawal_in_company_currency / exc_rate) or 0,
            }
        )

        reverse_second_account_dict.update(
            {
                "exchange_rate": exc_rate,
                "credit": withdrawal_in_company_currency,
                "debit": deposit_in_company_currency,
                "credit_in_account_currency": flt(withdrawal_in_company_currency / exc_rate) or 0,
                "debit_in_account_currency": flt(deposit_in_company_currency / exc_rate) or 0,
            }
        )
    else:
        second_account_dict.update(
            {
                "exchange_rate": 1,
                "credit": deposit_in_company_currency,
                "debit": withdrawal_in_company_currency,
                "credit_in_account_currency": deposit_in_company_currency,
                "debit_in_account_currency": withdrawal_in_company_currency,
            }
        )

        reverse_second_account_dict.update(
            {
                "exchange_rate": 1,
                "credit": withdrawal_in_company_currency,
                "debit": deposit_in_company_currency,
                "credit_in_account_currency": withdrawal_in_company_currency,
                "debit_in_account_currency": deposit_in_company_currency,
            }
        )

    # if company account is of foreign currency, convert and set debit and credit fields.
    if company_account_currency != company_default_currency:
        exc_rate = get_exchange_rate(company_account_currency, company_default_currency, posting_date)
        company_account_dict.update(
            {
                "exchange_rate": exc_rate,
                "credit": withdrawal_in_company_currency,
                "debit": deposit_in_company_currency,
            }
        )
    else:
        company_account_dict.update(
            {
                "exchange_rate": 1,
                "credit": withdrawal_in_company_currency,
                "debit": deposit_in_company_currency,
                "credit_in_account_currency": withdrawal_in_company_currency,
                "debit_in_account_currency": deposit_in_company_currency,
            }
        )

    additional_account = account
    if additional_account:
        additional_account_currency = frappe.get_cached_value("Account", additional_account, "account_currency")
        additional_account_dict = {
            "account": additional_account,
            "account_currency": additional_account_currency,
            "credit_in_account_currency": bank_transaction.deposit,
            "debit_in_account_currency": bank_transaction.withdrawal,
            "cost_center": cost_center,
        }
    
    accounts.append(additional_account_dict)
    accounts.append(reverse_second_account_dict)

    accounts.append(second_account_dict)
    accounts.append(company_account_dict)

    journal_entry_dict = {
        "voucher_type": entry_type,
        "company": company,
        "posting_date": posting_date,
        "cheque_date": reference_date,
        "cheque_no": reference_number,
        "mode_of_payment": mode_of_payment,
    }
    if is_multi_currency:
        journal_entry_dict.update({"multi_currency": True})

    journal_entry = frappe.new_doc("Journal Entry")
    journal_entry.update(journal_entry_dict)
    journal_entry.set("accounts", accounts)

    if allow_edit:
        return journal_entry

    journal_entry.insert()
    journal_entry.submit()

    if bank_transaction.deposit > 0.0:
        paid_amount = bank_transaction.deposit
    else:
        paid_amount = bank_transaction.withdrawal

    vouchers = json.dumps(
        [
            {
                "payment_doctype": "Journal Entry",
                "payment_name": journal_entry.name,
                "amount": paid_amount,
            }
        ]
    )

    return reconcile_vouchers(bank_transaction_name, vouchers)


def _check_permissions(bank_transaction_name, party_type, party):
    """The checks ERPNext 16's create_journal_entry_bts makes before it books.

    This override replaces that method, so it has to make them itself:
    write access to the Bank Transaction, and read access to the party.
    ERPNext 15 has no such helpers, so they are written out here.
    """
    bank_transaction_name = cstr(bank_transaction_name)
    if not bank_transaction_name or not frappe.has_permission(
        "Bank Transaction", "write", doc=bank_transaction_name
    ):
        frappe.throw(_("Not permitted"), frappe.PermissionError)

    party = cstr(party)
    if not party:
        return
    party_type = cstr(party_type)
    if not frappe.db.exists("Party Type", party_type):
        frappe.throw(_("Not permitted"), frappe.PermissionError)
    ptype = "select" if frappe.only_has_select_perm(party_type) else "read"
    if not frappe.has_permission(party_type, ptype, doc=party):
        frappe.throw(_("Not permitted"), frappe.PermissionError)
