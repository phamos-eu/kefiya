# coding=utf-8
from __future__ import unicode_literals

import re
import frappe
from frappe import _
from frappe.utils import now_datetime, getdate, cint

from kefiya.utils import booking_fingerprint
from kefiya.utils import fetch_window
from kefiya.utils.auszug_pruefung import VORZEICHEN

#: Welche Richtung ein Buchungskennzeichen bedeutet, kleingeschrieben wie
#: der Parser sie liefert. c/d sind Haben und Soll, rc/rd ihre Stornos --
#: und ein Storno geht in die Gegenrichtung. Bis hierher galt
#: ``status not in ['c', 'd']``, und jedes Storno wurde damit verworfen:
#: in den Auszuegen dieser Instanz 32 Buchungen ueber 866.612,58 EUR, die
#: im System schlicht fehlten. Siehe auszug_pruefung.VORZEICHEN.
RICHTUNG = {kennzeichen.lower(): richtung
            for kennzeichen, richtung in VORZEICHEN.items()}

# Fallback look-back window when a Kefiya Login has no explicit
# allowed_sync_days_in_past configured.
DEFAULT_SYNC_DAYS_IN_PAST = 90


def resolve_incremental_from_date(bank_account, max_days_in_past=DEFAULT_SYNC_DAYS_IN_PAST):
    """Start date for an incremental FinTS fetch.

    Continues where the last fetch ended -- but a few days BEFORE the most
    recently imported booking, not on it. Why, and what it cost, is in
    fetch_window: a booking the bank dates in the future moves the start past
    entries that arrive later with an earlier date, and those are never asked
    for again. On 30.09.2026 that was 20.000,00 EUR that the bank had booked
    and kefiya never saw.

    Clamped to the login's allowed look-back window (``max_days_in_past``).
    When there is no history yet, falls back to that full window.

    :param bank_account: Bank Account name (kefiya_login.bank_account)
    :param max_days_in_past: Kefiya Login.allowed_sync_days_in_past
    :return: datetime.date
    """
    max_days_in_past = cint(max_days_in_past) or DEFAULT_SYNC_DAYS_IN_PAST

    last_date = None
    if bank_account:
        rows = frappe.db.get_all(
            "Bank Transaction",
            # only submitted transactions; cancelled/draft rows must not
            # determine where the next fetch starts.
            filters={"bank_account": bank_account, "docstatus": 1},
            fields=["date"],
            order_by="date desc",
            limit=1,
        )
        if rows and rows[0].date:
            last_date = getdate(rows[0].date)

    return fetch_window.start_of_window(
        last_date, now_datetime().date(), max_days_in_past)

# IBAN total length per ISO 13616 for common SEPA countries (country code -> length)
IBAN_LENGTHS = {
    "DE": 22, "AT": 20, "CH": 21, "LI": 21, "LU": 20, "NL": 18, "BE": 16,
    "FR": 27, "IT": 27, "ES": 24, "PT": 25, "DK": 18, "FI": 18, "SE": 24,
    "NO": 15, "PL": 28, "CZ": 24, "SK": 24, "HU": 28, "GB": 22, "IE": 22,
}

IBAN_PATTERN = re.compile(r"[A-Z]{2}[0-9]{2}[A-Z0-9]{10,30}")


def iban_is_valid(iban):
    """Validate an IBAN via expected country length and ISO 7064 mod-97 checksum."""
    if not iban:
        return False
    iban = iban.replace(" ", "").upper()
    if len(iban) < 15 or len(iban) > 34:
        return False
    expected = IBAN_LENGTHS.get(iban[:2])
    if expected and len(iban) != expected:
        return False
    rearranged = iban[4:] + iban[:4]
    converted = ""
    for char in rearranged:
        if char.isdigit():
            converted += char
        elif "A" <= char <= "Z":
            converted += str(ord(char) - 55)
        else:
            return False
    return int(converted) % 97 == 1


def extract_iban_from_name(name):
    """Some banks concatenate the counterparty IBAN into the name field
    (e.g. 'DE21....409Max Mustermann'). Return a tuple (iban_or_None,
    cleaned_name). The name is changed only when a valid IBAN can be
    removed cleanly."""
    if not name:
        return None, name
    compact = name.replace(" ", "")
    for match in IBAN_PATTERN.finditer(compact):
        candidate = match.group(0)
        # the greedy match may swallow an uppercase initial of the name;
        # trim from the end until a structurally valid IBAN remains
        for end in range(len(candidate), 14, -1):
            trimmed = candidate[:end]
            if iban_is_valid(trimmed):
                # remove the IBAN and collapse leftover whitespace runs
                cleaned = re.sub(r"\s+", " ", name.replace(trimmed, "")).strip()
                return trimmed, (cleaned or None)
    return None, name


def make_transaction_id(date, amount, applicant_name, posting_text, purpose):
    """The id the MT940 import used to store as reference_number.

    Kept for the original's callers. The hash itself has one home,
    booking_fingerprint.legacy -- two copies of it were two things to keep
    character-identical with what is already in the database.
    """
    return booking_fingerprint.legacy(
        date, amount, applicant_name, posting_text, purpose)



def split_by_shape(transactions):
    """One level of nesting flattened, and the records sorted by their shape.

    python-fints hands MT940 records (``amount`` a dict, ``status``) and CAMT
    records (``amount`` a list, ``CreditDebitIndicator``). Some banks mix the
    two in one answer -- SEPA direct-debit returns in CAMT shape inside an
    MT940 statement, say -- and some wrap single records in a list of their
    own. Taken over from the original (phamos, c893ba8 / e70b448): each
    record goes to the loop that can read it, instead of being dropped as
    "incomplete" by the other one.

    :return: (mt940_records, camt_records)
    """
    flat = []
    for item in transactions or []:
        if isinstance(item, list):
            flat.extend(item)
        else:
            flat.append(item)
    mt940 = [t for t in flat if isinstance(t, dict)
             and isinstance(t.get("amount"), dict)]
    camt = [t for t in flat if isinstance(t, dict)
            and not isinstance(t.get("amount"), dict)]
    return mt940, camt


def iban_or_number(value):
    """(iban, account_number): a valid IBAN as such, anything else as number.

    Checked by the IBAN's own mod-97 checksum -- the check ERPNext applies
    when the Bank Transaction is saved, done here first so a bank's account
    number in the IBAN field costs a field, not the booking.
    """
    raw = re.sub(r"\s+", "", str(value or "")).upper()
    if not raw:
        return None, None
    if re.match(r"^[A-Z]{2}[0-9]{2}[A-Z0-9]{11,30}$", raw):
        digits = "".join(str(int(c, 36)) for c in raw[4:] + raw[:4])
        if int(digits) % 97 == 1:
            return raw, None
    return None, raw

class ImportBankTransaction:
    def __init__(self, kefiya_login, interactive, allow_error=False):
        self.allow_error = allow_error
        self.bank_transactions = []
        self.kefiya_login = kefiya_login
        self.interactive = interactive
        # Hier UND in _start_batch: ein Objekt darf nicht in einem Zustand
        # existieren, in dem _identify auf einen AttributeError laeuft.
        # _start_batch setzt sie je Lauf zurueck, es legt sie nicht an.
        self._start_batch()

    def _start_batch(self):
        """Reset the fingerprint tallies for one run.

        Two tallies, and they must not be the same one:

            _held    how many of each kind the database held BEFORE this run.
                     Read once per kind and then remembered, so the rows this
                     run writes do not inflate it.
            _seen    how many of each kind the BANK has delivered so far in
                     this run.
        """
        self._held = {}
        self._seen = {}
        # Und die Zeilen, die vor diesem Lauf schon zu einem Tag standen --
        # je Tag einmal gelesen. Siehe _rows_of.
        self._rows_by_day = {}

    def _rows_of(self, date):
        """Die Buchungen, die zu diesem Tag schon auf dem Konto stehen.

        Je Tag einmal gelesen, und zwar bevor dieser Lauf die erste Zeile
        dieses Tages schreibt: was wir selbst gerade anlegen, darf nicht als
        "war schon da" mitgezaehlt werden. Dieselbe Eigenschaft, die _held
        hat, nur eine Ebene tiefer.
        """
        tag = booking_fingerprint.as_day(date)
        if tag not in self._rows_by_day:
            self._rows_by_day[tag] = frappe.get_all(
                "Bank Transaction",
                filters={"bank_account": self.kefiya_login.bank_account,
                         "date": tag, "docstatus": ["<", 2]},
                fields=["reference_number", "date", "withdrawal", "deposit",
                        "bank_party_iban", "bank_party_name", "description"],
                limit_page_length=0)
        return self._rows_by_day[tag]

    def _already_here(self, date, forms):
        """Wie viele Kopien dieser Buchung standen vor dem Lauf schon da.

        Gezaehlt wird am INHALT und nicht nur am gespeicherten
        Fingerabdruck. Der Grund steht in booking_fingerprint.of_row: die
        Form des Fingerabdrucks hat sich seit Mai dreimal geaendert, und
        jede Aenderung liess den naechsten Abruf den Ueberschneidungstag
        nicht wiedererkennen -- 47 Doppelbuchungen auf 13 Konten.

        Der gespeicherte Fingerabdruck zaehlt weiter mit: er findet auch
        eine Zeile wieder, deren Text jemand von Hand geaendert hat.
        """
        key = forms[0]
        bekannt = set(forms)
        konto = self.kefiya_login.bank_account
        schon = 0
        for row in self._rows_of(date):
            if row.get("reference_number") in bekannt:
                schon += 1
            elif booking_fingerprint.of_row(row, konto) == key:
                schon += 1
        return schon

    def _identify(self, date, amount, iban, name, posting_text, purpose):
        """This booking's fingerprint, and whether it still has to be written.

        One reader for both formats, which is the point: MT940 and CAMT
        describe the same booking with different words, and the old hash took
        three of its five fields from exactly the words that differ. A booking
        fetched by both routes was written twice.

        Looked up under every form it may already be filed under, written
        under the new one. Without the lookup on the old forms this would
        re-import the entire history on the next fetch -- a far larger version
        of the problem it exists to solve.

        AND IT COUNTS. That is the other half, and it is the half that loses
        money rather than duplicating it.

        A fingerprint identifies a KIND of booking, not one row, and a bank
        really does send the same kind several times in one day. Measured
        against the bank's own statement, on one account, on one day::

            02.04.2025    Bank: 13 x -200,00 EUR    System: 4

        Nine standing-order payments simply gone -- because the old check
        asked "does one like this exist?" and every answer after the first was
        yes. On that account that is roughly 1.800 EUR a month over eleven
        months, and to an accountant it looks exactly like tenants who did not
        pay. It is the same fingerprint that produces duplicates, read from
        the other side.

        So the question is HOW MANY, not whether. The bank has sent the k-th
        copy of this kind; the database held m before this run began; the k-th
        copy is written when k > m. Re-fetching a period stays idempotent
        (every k <= m, nothing is written) and genuine repeats survive.

        :return: (fingerprint to write, True if this copy is already covered)
        """
        forms = booking_fingerprint.known_forms(
            bank_account=self.kefiya_login.bank_account,
            date=date, amount=amount, iban=iban, name=name,
            posting_text=posting_text, purpose=purpose)
        key = forms[0]

        if key not in self._held:
            self._held[key] = self._already_here(date, forms)

        self._seen[key] = self._seen.get(key, 0) + 1
        return key, self._seen[key] <= self._held[key]

    def kefiya_import(self, fints_transaction, keep_batch=False):
        self.interactive.progress = 0
        if not keep_batch:
            self._start_batch()

        # CAMT returns a list inside a list → flatten it. Records in MT940
        # shape go to old_kefiya_import below, in the same batch.
        mt940_shaped, flat_transactions = split_by_shape(fints_transaction)

        total_transactions = len(flat_transactions)

        for idx, t in enumerate(flat_transactions):
            try:
                # Status conversion
                # CAMT nennt die Richtung in CreditDebitIndicator und ein
                # Storno getrennt davon in ReversalIndicator (RvslInd).
                # Der zweite wird hier noch nicht gelesen; ein CAMT-Storno
                # kaeme deshalb mit der Richtung seiner Originalbuchung an.
                # Das ist eine bekannte Luecke und kein Versehen -- fuer
                # eine Korrektur fehlt ein CAMT-Beispiel mit Storno.
                raw_status = t.get("CreditDebitIndicator")  # DBIT / CRDT
                status = 'd' if raw_status == 'DBIT' else 'c'

                # Amount extraction
                amount = abs(float(t["amount"][0]))

                if amount == 0:
                    continue

                if status not in RICHTUNG:
                    frappe.log_error(
                        title='Kefiya Import: payment type not handled',
                        message=_('Payment type not handled: {0}').format(
                            status),
                    )
                    continue

                # Progress bar
                progress = (idx + 1) / total_transactions * 100
                msg = _('Query transaction {0} of {1}').format(idx + 1, total_transactions)
                self.interactive.show_progress_realtime(msg, progress, reload=False)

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

                # Which booking this is, and whether it is already here.
                # Looked up under the new fingerprint AND the two the old
                # code wrote, so nothing already imported comes back. See
                # booking_fingerprint for what changed and why.
                transaction_id, already_here = self._identify(
                    date=date, amount=amount, iban=applicant_iban,
                    name=applicant_name, posting_text=posting_text,
                    purpose=purpose)
                if already_here:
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
                    applicant_iban, applicant_name, party_type)
                applicant_iban, kontonummer = iban_or_number(applicant_iban)
                if kontonummer and not bank_party_account_number:
                    bank_party_account_number = kontonummer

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
                frappe.log_error(
                    title="Kefiya Import: error importing bank transaction",
                    message="{}\n\n{}".format(t, frappe.get_traceback()),
                )
                frappe.msgprint("There were some transactions with error. Please, have a look on Error Log.")

        if mt940_shaped:
            self.old_kefiya_import(mt940_shaped, keep_batch=True)

    def old_kefiya_import(self, fints_transaction, keep_batch=False):
        # F841 total_items = len(fints_transaction)
        self.interactive.progress = 0
        if not keep_batch:
            self._start_batch()

        # Records in CAMT shape go to kefiya_import below, in the same batch.
        flat_transactions, camt_shaped = split_by_shape(fints_transaction)
        total_transactions = len(flat_transactions)

        for idx, t in enumerate(flat_transactions):
            try:
                # Convert to positive value if required. Guard amount/status:
                # unlike the date/name fields below, these used hard subscripts,
                # so any key drift in the parser output raised and the whole
                # transaction was silently dropped by the except block.
                amount_field = t.get('amount')
                raw_amount = (
                    amount_field.get('amount')
                    if isinstance(amount_field, dict) else amount_field
                )
                status = (t.get('status') or '').lower()

                if raw_amount in (None, '') or not status:
                    frappe.log_error(
                        title='Kefiya Import: transaction incomplete',
                        message=_('Transaction missing amount or status'),
                    )
                    continue

                amount = abs(float(raw_amount))

                if amount == 0:
                    continue

                if status not in RICHTUNG:
                    frappe.log_error(
                        title='Kefiya Import: payment type not handled',
                        message=_('Payment type not handled: {0}').format(
                            status),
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

                # date is in YYYY.MM.DD (json)
                date = t.get('date')
                applicant_name = t.get('applicant_name')
                # keep the raw name for the dedup hash so that display-only
                # cleaning (IBAN extraction below) never changes the hash and
                # re-imports transactions that were already imported.
                original_applicant_name = applicant_name
                posting_text = t.get('posting_text')
                purpose = t.get('purpose')
                # mt-940 key drift: 'applicant_iban' is absent in the current
                # parser output; fall back to 'gvc_applicant_iban'.
                applicant_iban = t.get('applicant_iban') or t.get('gvc_applicant_iban')
                applicant_bin = t.get('applicant_bin') or t.get('gvc_applicant_bin')

                # some banks concatenate the counterparty IBAN into the name
                # field (e.g. 'DE21...Max Mustermann'); pull it out when no
                # IBAN was provided and clean up the displayed name
                if not applicant_iban:
                    applicant_iban, applicant_name = extract_iban_from_name(applicant_name)


                remarkType = ''
                paid_to = None
                paid_from = None

                transaction_id, already_here = self._identify(
                    date=date, amount=amount, iban=applicant_iban,
                    name=original_applicant_name, posting_text=posting_text,
                    purpose=purpose)
                if already_here:
                    continue

                # Ein Storno geht in die Gegenrichtung seiner Buchung:
                # rd storniert eine Belastung, das Geld kommt also zurueck.
                # Die Richtung steht in RICHTUNG und damit an genau einer
                # Stelle -- derselben, die die Kontoauszugspruefung benutzt.
                if RICHTUNG[status] > 0:
                    payment_type = 'Receive'
                    party_type = 'Customer'
                    paid_to = self.kefiya_login.erpnext_account  # noqa: E501
                    remarkType = 'Sender'
                    deposit = amount
                    withdrawal = 0
                else:
                    payment_type = 'Pay'
                    party_type = 'Supplier'
                    paid_from = self.kefiya_login.erpnext_account  # noqa: E501
                    remarkType = 'Receiver'
                    deposit = 0
                    withdrawal = amount

      
                party, party_type, bank_party_account_number = self.get_bank_account_data(
                    applicant_iban, applicant_name, party_type)

                # A booking the bank makes itself -- loan interest, fees --
                # names its counter account by NUMBER in the IBAN field.
                # ERPNext rejects that as "not a valid IBAN", and the booking
                # was lost on every fetch: loan interest at a Sparkasse, from
                # 16.11.2026 on. The number goes where a
                # number belongs; the hash above keeps the raw value.
                applicant_iban, kontonummer = iban_or_number(applicant_iban)
                if kontonummer and not bank_party_account_number:
                    bank_party_account_number = kontonummer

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
                frappe.log_error(
                    title="Kefiya Import: error importing bank transaction",
                    message="{}\n\n{}".format(t, frappe.get_traceback()),
                )
                frappe.msgprint("There were some transactions with error. Please, have a look on Error Log.")

        if camt_shaped:
            self.kefiya_import(camt_shaped, keep_batch=True)

    @staticmethod
    def get_bank_account_data(IBAN, applicant_name=None, direction_party_type=None):
        """Resolve the party for an IBAN, for a newly imported transaction.

        :param applicant_name: the new transaction's counterparty name
            (bank_party_name). Used to pick between several parties sharing
            this IBAN by matching against transactions already assigned to
            one of them.
        :param direction_party_type: 'Customer' for an incoming payment,
            'Supplier' for an outgoing one. Customer and Supplier can share
            the exact same counterparty name (e.g. a refund going back the
            other way), so this is used to rule out the wrong one first.
        """
        party, party_type, bank_party_account_number = '', '', ''
        if not IBAN:
            return [party, party_type, bank_party_account_number]

        from kefiya.utils.bank_account_controller import get_parties_table_fieldname

        account_names = frappe.get_all('Bank Account', filters={'iban': IBAN}, pluck='name')
        if not account_names:
            return [party, party_type, bank_party_account_number]

        if not frappe.db.get_single_value("Kefiya Settings", "allow_shared_iban"):
            bank_account_doc = frappe.get_doc('Bank Account', account_names[0])
            return [bank_account_doc.party, bank_account_doc.party_type, bank_account_doc.bank_account_no]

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
