# -*- coding: utf-8 -*-
# Copyright (c) 2019, jHetzer and contributors
# For license information, please see license.txt

from __future__ import unicode_literals

import os
import json
import frappe
from frappe import _
from frappe.utils.csvutils import getlink

from kefiya.utils.sql import read_query


class BankAccountController:
    def __init__(self):
        self.cur_dir = os.path.dirname(__file__)

    @staticmethod
    def new_bank_account(payment_doc, bankData):
        """Create new bank account.

        Create new bank account and if missing a bank entry.
        :param payment_doc: json formated payment_doc
        :param bankData: json formated bank information
        :type payment_doc: str
        :type bankData: str
        :return: Dict with "bankAccount" (the Bank Account doc), "status"
            (always True; failures raise), "created" (a new Bank Account was
            inserted) and "attached" (the party was added to an existing
            Bank Account on a shared IBAN). Both flags False means an account
            with this name already existed and nothing changed.
        """
        
        try:
            ignore_permissions = False
            payment_doc = json.loads(payment_doc)

            if has_page_permission('bank_account_wizard'):
                ignore_permissions = True
            else:
                raise PermissionError(_(
                    'User {0} does not have access to this method'
                ).format(frappe.bold(frappe.session.user)))

            bankData = json.loads(bankData)
            bankName = bankData.get('name')
            bankCode = bankData.get('bankCode')
            swiftNumber = bankData.get('bic')

            # Check if Bank document exists based on bank name
            bank_name_exists = frappe.db.exists('Bank', {'bank_name': bankName})

            # Check if Bank document exists based on swift number
            swift_number_exists = frappe.db.exists('Bank', {'swift_number': swiftNumber})

            # print("check both", bank_name_exists, swift_number_exists)

            if not bank_name_exists and not swift_number_exists:
                # print('both not exist', bank_name_exists, swift_number_exists)

                # Bank document does not exist, insert a new one
                new_bank_doc = frappe.get_doc({
                    'doctype': 'Bank',
                    'bank_name': bankName,
                    'swift_number': swiftNumber
                })
                new_bank_doc.insert(ignore_permissions=ignore_permissions)
                # frappe.msgprint(_("new_bank_doc: {0}").format(new_bank_doc))
            else:
                # print('one of them exist', bank_name_exists, swift_number_exists) 
                existing_bank_doc = ''
                if bank_name_exists:
                    existing_bank_doc = frappe.get_doc('Bank', {'bank_name': bankName})
                else:
                    existing_bank_doc = frappe.get_doc('Bank', {'swift_number': swiftNumber})
                
                bankName = existing_bank_doc.name 
                swiftNumber = existing_bank_doc.swift_number

            # print('----------')
            # print('bank name', bankName)
            # print('bank code', bankCode)
            # print('swift number', swiftNumber)
            # gl_account = None
            # if payment_doc.get('payment_type') == "Pay":
            #     gl_account = payment_doc.get('paid_from')
            # else:
            #     gl_account = payment_doc.get('paid_to')

            bankAccount = ({
                'doctype': 'Bank Account',
                'account_name': payment_doc.get('bank_party_name'),
                # 'account': gl_account,
                'bank': bankName,
                'party_type': payment_doc.get('party_type'),
                'party': payment_doc.get('party'),
                'iban': payment_doc.get('bank_party_iban'),
                'bank_account_no': bankCode,
                'branch_code': swiftNumber,
                'is_company_account': False,
                'is_default': False,
            })
            bankAccountName = ''.join([
                payment_doc.get('bank_party_name'), " - ",
                bankName
            ])
            IBANValue = payment_doc.get('bank_party_iban')
            allow_shared_iban = bool(
                IBANValue
                and frappe.db.get_single_value("Kefiya Settings", "allow_shared_iban")
            )
            existing_account_for_iban = (
                frappe.db.exists('Bank Account', {'iban': IBANValue})
                if allow_shared_iban else None
            )

            created_new_account = False

            if allow_shared_iban and existing_account_for_iban:
                # Another party already owns a Bank Account on this IBAN:
                # attach this party to it instead of creating a duplicate
                # Bank Account record for the same IBAN.
                newBankAccount = frappe.get_doc('Bank Account', existing_account_for_iban)
                add_party_to_bank_account(
                    newBankAccount, payment_doc.get('party_type'), payment_doc.get('party')
                )
            elif not frappe.db.exists('Bank Account', bankAccountName):
                newBankAccount = frappe.get_doc(
                    bankAccount,
                    ignore_permissions=ignore_permissions
                )
                newBankAccount.insert(ignore_permissions)
                created_new_account = True
                if allow_shared_iban:
                    add_party_to_bank_account(
                        newBankAccount, payment_doc.get('party_type'), payment_doc.get('party')
                    )
            else:
                return {
                    "bankAccount": frappe.get_doc(
                        'Bank Account',
                        bankAccountName),
                    "status": True,
                    "created": False,
                    "attached": False,
                }

            # Claim unassigned Bank Transactions on this IBAN for this party.
            # In shared-IBAN mode several parties can share one IBAN, so only
            # claim the transactions whose counterparty name matches the one
            # being onboarded - otherwise every party sharing the IBAN would
            # get stamped onto the first party created.
            transaction_filters = {'bank_party_iban': IBANValue, 'party': ''}
            if allow_shared_iban:
                transaction_filters['bank_party_name'] = payment_doc.get('bank_party_name')

            # Customer and Supplier can share the exact same counterparty
            # name (e.g. a credit note refund going back the other way), so
            # also match the transaction's direction to the party type being
            # assigned - an incoming deposit shouldn't claim an outgoing
            # withdrawal meant for the other party, or vice versa.
            party_type = payment_doc.get('party_type')
            if party_type == 'Customer':
                transaction_filters['deposit'] = ['>', 0]
            elif party_type == 'Supplier':
                transaction_filters['withdrawal'] = ['>', 0]

            bank_transactions = frappe.get_all('Bank Transaction', filters=transaction_filters)

            for bank_transaction in bank_transactions:
                # insert party and party_type on bank_transaction document
                bank_transaction_doc = frappe.get_doc("Bank Transaction", bank_transaction.name)
                bank_transaction_doc.party = payment_doc.get('party')
                bank_transaction_doc.party_type = payment_doc.get('party_type')
                bank_transaction_doc.save()

            # The client reports the result, so the wizard can move on to
            # the next account without a message box in between.
            return {
                "bankAccount": newBankAccount,
                "status": True,
                "created": created_new_account,
                "attached": not created_new_account,
            }
            
        except Exception as e:
            frappe.throw(_(
                "Could not create bank account with error: {0}"
            ).format(frappe.utils.escape_html(str(e))))

    def get_missing_bank_accounts(self):
        """Get possibly missing bank accounts.

        Query payment entries for missing bank accounts.
        :return: List of payment entry data
        """
        if frappe.db.get_single_value("Kefiya Settings", "allow_shared_iban"):
            # An IBAN already having a Bank Account doesn't mean every party
            # on it is known yet - keep surfacing it while transactions are
            # still unassigned.
            query_file = "bank_wizard_shared_iban.sql"
        else:
            query_file = "bank_wizard.sql"
        return frappe.db.sql(read_query(query_file), as_dict=True)


def has_page_permission(page_name):
    """Check if user has permission for a page doctype.

    Based on frappe/desk/desk_page.py
    :param page_doc: page doctype object
    :type page_doc: page doctyp
    :return: Boolean
    """
    if (
        frappe.session.user == 'Administrator'
        or 'System Manager' in frappe.get_roles()
    ):
        return True

    page_doc = frappe.get_doc('Page', page_name)
    page_roles = [d.role for d in page_doc.get('roles')]
    if page_roles:
        if frappe.session.user == 'Guest' and 'Guest' not in page_roles:
            return False
        elif set(page_roles).intersection(set(frappe.get_roles())):
            # check if roles match
            return True
    else:
        return False


def get_parties_table_fieldname(bank_account_meta):
    """Return the fieldname of a Bank Account child table meant to hold
    several Customer/Supplier parties (e.g. becharged's "Parties" grid), or
    None if the site has no such customization.
    """
    for df in bank_account_meta.get_table_fields():
        child_meta = frappe.get_meta(df.options)
        if child_meta.has_field("customer") or child_meta.has_field("supplier"):
            return df.fieldname
    return None


def add_party_to_bank_account(bank_account_doc, party_type, party):
    """Attach a party to a Bank Account that may be shared by several parties.

    Adds a row to a site-customized multi-party child table when one exists
    (becharged's "Parties" grid); otherwise falls back to setting the
    standard single party/party_type fields, which only works for the first
    party on that IBAN.
    """
    if not party_type or not party:
        return

    meta = frappe.get_meta("Bank Account")
    table_fieldname = get_parties_table_fieldname(meta)

    if table_fieldname:
        child_meta = frappe.get_meta(meta.get_field(table_fieldname).options)
        party_fieldname = party_type.lower()
        if not child_meta.has_field(party_fieldname):
            return
        rows = bank_account_doc.get(table_fieldname)

        # The account's own party/party_type (set when it was first created,
        # before any other party existed) isn't represented in the grid yet -
        # backfill it so the grid shows everyone, not just newly added rows.
        legacy_fieldname = (bank_account_doc.party_type or "").lower()
        if (
            bank_account_doc.party
            and child_meta.has_field(legacy_fieldname)
            and not any(row.get(legacy_fieldname) == bank_account_doc.party for row in rows)
        ):
            bank_account_doc.append(table_fieldname, {legacy_fieldname: bank_account_doc.party})

        if not any(row.get(party_fieldname) == party for row in rows):
            bank_account_doc.append(table_fieldname, {party_fieldname: party})

        bank_account_doc.save(ignore_permissions=True)
        return

    if not bank_account_doc.party:
        bank_account_doc.party_type = party_type
        bank_account_doc.party = party
        bank_account_doc.save(ignore_permissions=True)


def validate_unique_iban(doc, method):
    """Bank Account IBAN should be unique, unless shared IBANs are allowed.

    An account without an IBAN is not a duplicate of every other account
    without one. The filter used to key on the document's own IBAN with no
    guard, so an empty one matched `iban IS NULL` -- and on a book where
    most accounts have no IBAN at all (supplier accounts, tenant accounts,
    the hand-kept loan records) that made every one of them unsavable,
    naming an unrelated account as the culprit.

    IBANs are compared without spaces and in upper case. Banks and people
    write the same IBAN both ways, and two spellings of one IBAN are one
    IBAN, not two.

    Some clients pool several parties behind one IBAN (e.g. a collection
    account shared by multiple customers); Kefiya Settings lets them opt
    out of the uniqueness check for that case.
    """
    iban = (doc.iban or "").replace(" ", "").upper()
    if not iban:
        return
    if frappe.db.get_single_value("Kefiya Settings", "allow_shared_iban"):
        return

    doctype = "Bank Account"
    for name, other in frappe.get_all(
            doctype,
            filters={"name": ["!=", doc.name], "iban": ["is", "set"]},
            fields=["name", "iban"],
            as_list=True):
        if (other or "").replace(" ", "").upper() == iban:
            frappe.throw(_("IBAN already exists in bank account: {0}").format(
                getlink(doctype, name)
            ))
