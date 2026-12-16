# coding=utf-8
from __future__ import unicode_literals

import hashlib
import frappe
from frappe import _

from kefiya.utils.bank_account_controller import get_parties_table_fieldname

def _normalize_name_token(token):
    return token.strip(".").lower()


def _names_match(name_a, name_b):
    """Loosely compare two person/company names, to resolve a party among
    several candidates sharing an IBAN.

    Exact match aside, this compares the last token (surname/company suffix)
    and the first token, allowing one to be an abbreviation of the other
    (e.g. "H. Wentowski" vs "Heike Wentowski"). That's enough to tell a
    person from an unrelated company or a different first name on the same
    surname, without needing exact spelling.
    """
    if not name_a or not name_b:
        return False
    a = name_a.strip().lower()
    b = name_b.strip().lower()
    if a == b:
        return True

    tokens_a = [_normalize_name_token(t) for t in a.split()]
    tokens_b = [_normalize_name_token(t) for t in b.split()]
    if not tokens_a or not tokens_b or tokens_a[-1] != tokens_b[-1]:
        return False

    first_a, first_b = tokens_a[0], tokens_b[0]
    return first_a == first_b or first_a[:1] == first_b[:1]


def _sender_name_matches_party(party_type, party, applicant_name):
    """Compare the transaction's sender/recipient name against the party's own name."""
    if not applicant_name:
        return False
    fieldname = "customer_name" if party_type == "Customer" else "supplier_name"
    party_name = frappe.db.get_value(party_type, party, fieldname)
    return _names_match(applicant_name, party_name)


def _invoice_reference_matches_party(party_type, party, purpose):
    """True if an outstanding invoice number of this party appears in the payment reference."""
    if not purpose:
        return False
    if party_type == "Customer":
        doctype, party_field = "Sales Invoice", "customer"
    elif party_type == "Supplier":
        doctype, party_field = "Purchase Invoice", "supplier"
    else:
        return False

    invoice_names = frappe.get_all(
        doctype,
        filters={party_field: party, "docstatus": 1, "outstanding_amount": ["!=", 0]},
        pluck="name",
    )
    purpose_lower = purpose.lower()
    return any(name.lower() in purpose_lower for name in invoice_names)


def _find_invoice_party_in_reference(purpose):
    """Site-wide: if the reference names exactly one open invoice, return its (party_type, party)."""
    purpose_lower = purpose.lower()
    matches = set()
    for doctype, party_type, party_field in (
        ("Sales Invoice", "Customer", "customer"),
        ("Purchase Invoice", "Supplier", "supplier"),
    ):
        for row in frappe.get_all(
            doctype,
            filters={"docstatus": 1, "outstanding_amount": ["!=", 0]},
            fields=["name", party_field],
        ):
            if row.name.lower() in purpose_lower:
                matches.add((party_type, row.get(party_field)))
    if len(matches) == 1:
        return next(iter(matches))
    return None


def make_transaction_id(date, amount, applicant_name, posting_text, purpose):
    """Return the id stored as reference_number to skip already imported MT940 transactions."""
    uniquestr = "{0},{1},{2},{3},{4}".format(
        date,
        amount,
        applicant_name,
        posting_text,
        purpose
    )
    return hashlib.md5(uniquestr.encode()).hexdigest()


class ImportBankTransaction:
    def __init__(self, kefiya_login, interactive, allow_error=False):
        self.allow_error = allow_error
        self.bank_transactions = []
        self.kefiya_login = kefiya_login
        self.interactive = interactive

    def kefiya_import(self, fints_transaction):
        self.interactive.progress = 0

        # CAMT returns a list inside a list → flatten it
        flat_transactions = []
        for lvl1 in fints_transaction:
            if isinstance(lvl1, list):
                flat_transactions.extend(lvl1)
            else:
                flat_transactions.append(lvl1)

        total_transactions = len(flat_transactions)

        for idx, t in enumerate(flat_transactions):
            try:
                if isinstance(t.get('amount'), dict):
                    # Some banks mix MT940-shaped records into an otherwise
                    # CAMT-shaped response.
                    amount = abs(float(t['amount']['amount']))
                    status = t['status'].lower()
                    date = t['date']
                    applicant_name = t.get('applicant_name')
                    posting_text = t.get('posting_text')
                    purpose = t.get('purpose')
                    applicant_iban = t.get('applicant_iban')
                    applicant_bin = t.get('applicant_bin')
                else:
                    # Status conversion
                    raw_status = t.get("CreditDebitIndicator")  # DBIT / CRDT
                    status = 'd' if raw_status == 'DBIT' else 'c'

                    # Amount extraction
                    amount = abs(float(t["amount"][0]))

                    # Dates
                    date = t.get("date") or t.get("ValueDate.Date")

                    # Purpose (Unstructured)
                    purpose = (
                        t.get("purpose")
                        or t.get("EntryDetails.TransactionDetails.RemittanceInformation.Unstructured")
                    )

                    posting_text = t.get("AdditionalEntryInformation")

                    # Debtor / Creditor logic
                    if status == 'd':   # outgoing: Creditor is receiver
                        applicant_name = t.get("EntryDetails.TransactionDetails.RelatedParties.Creditor.Party.Name")
                        applicant_iban = t.get("EntryDetails.TransactionDetails.RelatedParties.CreditorAccount.Identification.IBAN")
                    else:               # incoming: Debtor is sender
                        applicant_name = t.get("EntryDetails.TransactionDetails.RelatedParties.Debtor.Party.Name")
                        applicant_iban = t.get("EntryDetails.TransactionDetails.RelatedParties.DebtorAccount.Identification.IBAN")

                    applicant_bin = None  # CAMT does not include BIN

                if amount == 0:
                    continue

                if status not in ['c', 'd']:
                    frappe.log_error(_('Payment type not handled'), 'Kefiya Import Error')
                    continue

                # Progress bar
                progress = (idx + 1) / total_transactions * 100
                msg = _('Query transaction {0} of {1}').format(idx + 1, total_transactions)
                self.interactive.show_progress_realtime(msg, progress, reload=False)

                # Unique hash
                uniquestr = "{0},{1},{2},{3},{4}".format(
                    date, amount, applicant_name, posting_text, purpose
                )
                transaction_id = hashlib.md5(uniquestr.encode()).hexdigest()

                if frappe.db.exists('Bank Transaction', {'reference_number': transaction_id}):
                    continue

                # Payment type
                if status == 'c':
                    payment_type = 'Receive'
                    party_type = 'Customer'
                    paid_to = self.kefiya_login.erpnext_account
                    deposit = amount
                    withdrawal = 0
                else:
                    payment_type = 'Pay'
                    party_type = 'Supplier'
                    paid_from = self.kefiya_login.erpnext_account
                    deposit = 0
                    withdrawal = amount

                party, party_type, bank_party_account_number = self.get_bank_account_data(
                    applicant_iban, applicant_name, party_type, purpose
                )

                # Create Bank Transaction
                bank_transaction = frappe.get_doc({
                    'doctype': 'Bank Transaction',
                    'date': date,
                    'status': 'Unreconciled',
                    'bank_account': self.kefiya_login.bank_account,
                    'company': self.kefiya_login.company,
                    'deposit': deposit,
                    'withdrawal': withdrawal,
                    'description': purpose,
                    'reference_number': transaction_id,
                    'allocated_amount': 0,
                    'unallocated_amount': amount,
                    'party_type': party_type,
                    'party': party,
                    'bank_party_name': applicant_name,
                    'bank_party_account_number': bank_party_account_number,
                    'bank_party_iban': applicant_iban,
                    'docstatus': 1
                })
                bank_transaction.insert()
                self.bank_transactions.append(bank_transaction)

            except Exception as e:
                frappe.log_error("Error importing bank transaction", "{}\n\n{}".format(t, frappe.get_traceback()))
                frappe.msgprint("There were some transactions with error. Please, have a look on Error Log.")

    def old_kefiya_import(self, fints_transaction):
        # F841 total_items = len(fints_transaction)
        self.interactive.progress = 0

        # Some banks wrap individual transactions in their own extra list
        # (inconsistently, alongside plain dicts) -> flatten one level so
        # every item is a dict, as kefiya_import() already does for CAMT.
        flat_transactions = []
        for lvl1 in fints_transaction:
            if isinstance(lvl1, list):
                flat_transactions.extend(lvl1)
            else:
                flat_transactions.append(lvl1)

        total_transactions = len(flat_transactions)

        for idx, t in enumerate(flat_transactions):
            try:
                if isinstance(t.get('amount'), dict):
                    # MT940-style transaction
                    amount = abs(float(t['amount']['amount']))
                    status = t['status'].lower()
                    date = t['date']
                    # Counterparty fields are optional in MT940 (see #158). A
                    # missing applicant_iban on every transaction means mt-940 5.x
                    # parsed it into applicant_name; pyproject pins 4.x (#48)
                    applicant_name = t.get('applicant_name')
                    posting_text = t.get('posting_text')
                    purpose = t.get('purpose')
                    applicant_iban = t.get('applicant_iban')
                    applicant_bin = t.get('applicant_bin')
                else:
                    # Some banks mix CAMT-shaped records (e.g. SEPA direct-debit
                    # returns/refunds) into an otherwise MT940-shaped response.
                    amount = abs(float(t['amount'][0]))
                    status = 'd' if t.get('CreditDebitIndicator') == 'DBIT' else 'c'
                    date = t.get('date') or t.get('ValueDate.Date')
                    posting_text = t.get('AdditionalEntryInformation')
                    purpose = (
                        t.get('purpose')
                        or t.get('EntryDetails.TransactionDetails.RemittanceInformation.Unstructured')
                    )
                    if status == 'd':   # outgoing: Creditor is receiver
                        applicant_name = t.get('EntryDetails.TransactionDetails.RelatedParties.Creditor.Party.Name')
                        applicant_iban = t.get('EntryDetails.TransactionDetails.RelatedParties.CreditorAccount.Identification.IBAN')
                    else:               # incoming: Debtor is sender
                        applicant_name = t.get('EntryDetails.TransactionDetails.RelatedParties.Debtor.Party.Name')
                        applicant_iban = t.get('EntryDetails.TransactionDetails.RelatedParties.DebtorAccount.Identification.IBAN')
                    applicant_bin = None  # CAMT does not include a BIN

                if amount == 0:
                    continue

                if status not in ['c', 'd']:
                    frappe.log_error(
                        _('Payment type not handled'),
                        'Kefiya Import Error'
                    )
                    continue

                txn_number = idx + 1
                progress = txn_number / total_transactions * 100
                message = _('Query transaction {0} of {1}').format(
                    txn_number,
                    total_transactions
                )
                self.interactive.show_progress_realtime(
                    message, progress, reload=False
                )

                remarkType = ''
                paid_to = None
                paid_from = None

                transaction_id = make_transaction_id(
                    date, amount, applicant_name, posting_text, purpose
                )
                known_ids = [transaction_id]
                if applicant_iban:
                    # Imported under mt-940 5.x, the same transaction got the
                    # IBAN glued to the name and so another id (#48)
                    known_ids.append(make_transaction_id(
                        date,
                        amount,
                        applicant_iban + (applicant_name or ''),
                        posting_text,
                        purpose
                    ))
                if frappe.db.exists(
                    'Bank Transaction', {
                        'reference_number': ['in', known_ids]
                    }
                ):
                    continue

                if status == 'c':
                    payment_type = 'Receive'
                    party_type = 'Customer'
                    paid_to = self.kefiya_login.erpnext_account  # noqa: E501
                    remarkType = 'Sender'
                    deposit = amount
                    withdrawal = 0
                elif status == 'd':
                    payment_type = 'Pay'
                    party_type = 'Supplier'
                    paid_from = self.kefiya_login.erpnext_account  # noqa: E501
                    remarkType = 'Receiver'
                    deposit = 0
                    withdrawal = amount

      
                party, party_type, bank_party_account_number = self.get_bank_account_data(
                    applicant_iban, applicant_name, party_type, purpose
                )

                bank_transaction = frappe.get_doc({
                    'doctype': 'Bank Transaction',
                    'date': date,
                    'status': 'Unreconciled',
                    'bank_account': self.kefiya_login.bank_account,
                    'company': self.kefiya_login.company,
                    'deposit': deposit,
                    'withdrawal': withdrawal,
                    'description': purpose,
                    'reference_number': transaction_id,
                    'allocated_amount': 0,
                    'unallocated_amount': amount,
                    'party_type': party_type,
                    'party': party,
                    'bank_party_name': applicant_name,
                    'bank_party_account_number': bank_party_account_number,
                    'bank_party_iban': applicant_iban,
                    'docstatus': 1
                })
                bank_transaction.insert()
                self.bank_transactions.append(bank_transaction)
            except Exception as e:
                frappe.log_error("Error importing bank transaction", "{}\n\n{}".format(t, frappe.get_traceback()))
                frappe.msgprint("There were some transactions with error. Please, have a look on Error Log.")

    @staticmethod
    def get_bank_account_data(IBAN, applicant_name=None, direction_party_type=None, purpose=None):
        """Resolve the party for an IBAN, for a newly imported transaction.

        In shared-IBAN mode, an invoice number in `purpose` wins outright;
        only without one does this fall back further down.

        :param applicant_name: the new transaction's counterparty name
            (bank_party_name). Used to pick between several parties sharing
            this IBAN, both by matching it against the parties' own names
            and against transactions already assigned to one of them.
        :param direction_party_type: 'Customer' for an incoming payment,
            'Supplier' for an outgoing one. Customer and Supplier can share
            the exact same counterparty name (e.g. a refund going back the
            other way), so this is used to rule out the wrong one first.
        :param purpose: the payment reference text. Also used to pick between
            several parties sharing this IBAN when one of them has a
            matching outstanding invoice number in it - the only signal
            that still works when the same sender pays for several parties
            under the same name (e.g. a joint account).
        """
        party, party_type, bank_party_account_number = '', '', ''

        account_names = frappe.get_all('Bank Account', filters={'iban': IBAN}, pluck='name') if IBAN else []
        if account_names:
            bank_party_account_number = frappe.db.get_value('Bank Account', account_names[0], 'bank_account_no') or ''

        if not account_names:
            return [party, party_type, bank_party_account_number]

        if not frappe.db.get_single_value("Kefiya Settings", "allow_shared_iban"):
            bank_account_doc = frappe.get_doc('Bank Account', account_names[0])
            return [bank_account_doc.party, bank_account_doc.party_type, bank_account_doc.bank_account_no]

        if purpose:
            invoice_match = _find_invoice_party_in_reference(purpose)
            if invoice_match:
                party_type, party = invoice_match
                return [party, party_type, bank_party_account_number]

        # Shared-IBAN mode: several parties can live on this IBAN, either in
        # a Bank Account's own party/party_type fields or in a site-
        # customized multi-party child table (e.g. becharged's "Parties"
        # grid) - collect every one of them as a candidate.
        candidates = []
        table_fieldname = get_parties_table_fieldname(frappe.get_meta('Bank Account'))
        for name in account_names:
            bank_account_doc = frappe.get_doc('Bank Account', name)
            if bank_account_doc.party_type and bank_account_doc.party:
                candidates.append((
                    bank_account_doc.party_type, bank_account_doc.party, bank_account_doc.bank_account_no
                ))
            if table_fieldname:
                for row in bank_account_doc.get(table_fieldname):
                    if row.get('customer'):
                        candidates.append(('Customer', row.customer, bank_account_doc.bank_account_no))
                    if row.get('supplier'):
                        candidates.append(('Supplier', row.supplier, bank_account_doc.bank_account_no))

        seen = set()
        unique_candidates = []
        for candidate in candidates:
            key = candidate[:2]
            if key not in seen:
                seen.add(key)
                unique_candidates.append(candidate)

        if len(unique_candidates) > 1 and direction_party_type:
            unique_candidates = [c for c in unique_candidates if c[0] == direction_party_type]

        if len(unique_candidates) == 1:
            party_type, party, bank_party_account_number = unique_candidates[0]
            return [party, party_type, bank_party_account_number]

        if len(unique_candidates) > 1 and purpose:
            # Most specific signal: an outstanding invoice number for one
            # candidate shows up in the payment reference. This is the only
            # way to tell two parties apart when the same person pays for
            # both under the exact same sender name (e.g. a joint account).
            invoice_matches = [
                c for c in unique_candidates
                if _invoice_reference_matches_party(c[0], c[1], purpose)
            ]
            if len(invoice_matches) == 1:
                party, party_type, bank_party_account_number = invoice_matches[0][1], invoice_matches[0][0], invoice_matches[0][2]
                return [party, party_type, bank_party_account_number]

        if len(unique_candidates) > 1 and applicant_name:
            # Compare the sender's name against each candidate's own name,
            # so the very first payment from a sender can already be
            # matched instead of requiring a manual assignment first.
            name_matches = [
                c for c in unique_candidates
                if _sender_name_matches_party(c[0], c[1], applicant_name)
            ]
            if len(name_matches) == 1:
                party, party_type, bank_party_account_number = name_matches[0][1], name_matches[0][0], name_matches[0][2]
                return [party, party_type, bank_party_account_number]

        if len(unique_candidates) > 1 and applicant_name:
            for candidate_party_type, candidate_party, candidate_account_number in unique_candidates:
                already_matched = frappe.db.exists('Bank Transaction', {
                    'bank_party_iban': IBAN,
                    'party_type': candidate_party_type,
                    'party': candidate_party,
                    'bank_party_name': applicant_name,
                })
                if already_matched:
                    return [candidate_party, candidate_party_type, candidate_account_number]

        # Ambiguous (several parties, no matching prior transaction) or no
        # party onboarded yet - leave unassigned so the Bank Account Wizard
        # can surface it for a human to resolve.
        return [party, party_type, bank_party_account_number]