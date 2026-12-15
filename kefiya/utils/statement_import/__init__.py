# -*- coding: utf-8 -*-
# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""Book what a statement said.

statement_formats.py reads files and feeds into canonical entries. This module
turns those entries into Bank Transactions -- and it is the ONLY module that
does, which is the point of it.

Before this, a Bank Transaction was assembled in five places: the file import,
its two encoding-specific twins, the pushed-entry endpoint and the credit-card
fetch. They disagreed about whether a booking carries a status, whether a party
is looked up, and whether it is submitted -- so the same booking came out
differently shaped depending on which path happened to create it. Worse, each
carried its own idea of what a duplicate is, and the endpoint that most needed
the content check did not have it.

One constructor, one traversal, one definition of duplicate. Everything else
is a caller.
"""

# The package around this module (taken over from the original, phamos):
# reading bank statement files and turning their rows into transactions by a
# column mapping -- reader (bytes -> header and raw rows), mapping (what a
# mapping may contain, checked before use), transform (raw rows + mapping ->
# transactions and per-row errors), presets (built-in mappings for DKB and
# PayPal exports), guess, templates and importer. This file, the package
# itself, is what books the result: the one constructor of Bank Transactions.

import base64
import datetime
import hashlib
import re

import frappe
from frappe import _
from frappe.utils import cint, flt

from kefiya.utils import booking_budget
from kefiya.utils import camt_statement
from kefiya.utils import statement_formats as formats
from kefiya.utils.statement_formats import (  # noqa: F401 -- the public names
    PROFILES, decode, normalise_pushed, parse_amount, parse_date, read_rows,
    reference_number, to_entry, wiederholung,
)


# --------------------------------------------------------------------------
# What counts as already booked
# --------------------------------------------------------------------------

def already_booked(bank_account, entry):
    """Is this booking already on the account, under whatever reference?

    The reference hash only recognises what this app wrote. A booking the bank
    itself delivered by FinTS carries the bank's reference, so a hash
    comparison sees a stranger and books it a second time -- which is exactly
    the situation when a file or a feed fills a gap in an account that is
    otherwise fetched.

    So the second line of defence compares what a booking IS: same account,
    same day, same amount, same side. That is deliberately blunt. Two
    genuinely distinct bookings of the same amount on the same day do exist --
    two identical parking fees -- and this will hold the second one back.
    Reporting a real booking as "already present" is recoverable by looking at
    the day; a duplicate in the ledger is the error that took 3.000 entries to
    notice the last time.

    Auf den Tag genau, und das bleibt hier auch so. Das Datumsfenster von
    booking_budget gilt dem Einlesen einer DATEI, wo Buchungstag und Valuta
    durcheinandergehen koennen; hier kommt die Buchung von der Bank selbst
    und traegt deren Tag.

    :return: name of the existing Bank Transaction, or None
    """
    amount = flt(entry["amount"])
    field, value = (("deposit", amount) if amount > 0
                    else ("withdrawal", -amount))

    rows = frappe.get_all("Bank Transaction", limit=1, fields=["name"],
                          filters={"bank_account": bank_account,
                                   "date": str(entry["date"]),
                                   field: value})
    return rows[0]["name"] if rows else None


def is_already_booked(bank_account, entry, reference=None):
    """The single answer to "do we have this booking already?"

    Two questions in one, and they have to stay in one: the reference this app
    would have written, and -- because a booking the bank delivered carries
    the bank's own reference -- what the booking IS. Kept apart, the caller
    that forgot the second check is the one that creates the duplicates, and
    that is exactly what happened to the pushed-entry endpoint.
    """
    reference = reference or reference_number(bank_account, entry)
    if frappe.db.exists("Bank Transaction", {"reference_number": reference}):
        return True
    return bool(already_booked(bank_account, entry))


# --------------------------------------------------------------------------
# The one constructor
# --------------------------------------------------------------------------

def create_booking(bank_account, entry, reference=None, company=None, extra=None):
    """Create one Bank Transaction from one canonical entry.

    Every path that turns a statement into a booking comes through here, so a
    booking looks the same whether it arrived as a file, as a pushed record or
    as a credit-card fetch.

    Created as a DRAFT, always. Submitting is an approval, and an approval is
    given at the document by a person -- not by an import that ran unattended,
    and not by a checkbox on its form.

    :param extra: further Bank Transaction fields, set before the insert
        (the column-mapping import passes its transaction_id this way). A
        field the doctype does not have is left out.
    :return: the new document's name
    """
    amount = flt(entry["amount"])
    if company is None:
        company = frappe.db.get_value("Bank Account", bank_account, "company")

    booking = frappe.get_doc({
        "doctype": "Bank Transaction",
        "date": str(entry["date"]),
        "status": "Unreconciled",
        "bank_account": bank_account,
        "company": company,
        "deposit": amount if amount > 0 else 0,
        "withdrawal": -amount if amount < 0 else 0,
        "description": " ".join(
            part for part in (entry.get("counterparty"),
                              entry.get("description")) if part),
        "bank_party_iban": entry.get("iban"),
        "bank_party_name": entry.get("counterparty") or None,
        "reference_number": reference or reference_number(bank_account, entry),
        "allocated_amount": 0,
        "unallocated_amount": abs(amount),
    })

    # The counterparty's IBAN identifies a party only if we hold that account.
    if entry.get("iban"):
        party, party_type = party_for_iban(entry["iban"])
        booking.party, booking.party_type = party, party_type

    # Where the statement names its currency, the booking carries it -- the
    # standard field, which ERPNext itself checks against the Bank Account's
    # ledger account (book_entries has already held back a mismatch).
    if entry.get("currency"):
        booking.currency = entry["currency"]

    # The rate the bank applied, where the statement states one. Used when a
    # Journal Entry is made from this booking, before the system's own rate;
    # see kefiya.overrides.bank_reconciliation_tool.
    fx = entry.get("fx")
    if fx and fx.get("rate"):
        booking.kefiya_fx_from = fx["from"]
        booking.kefiya_fx_to = fx["to"]
        booking.kefiya_fx_rate = fx["rate"]

    if extra:
        meta = frappe.get_meta("Bank Transaction")
        for fieldname, value in extra.items():
            if value not in (None, "") and meta.has_field(fieldname):
                booking.set(fieldname, value)

    booking.insert(ignore_permissions=True)
    return booking.name


def account_currency_of(bank_account):
    """The currency a Bank Account books in, or None where it names none.

    The same question ERPNext's Bank Transaction.validate_currency asks: a
    Bank Account has no currency of its own, its ledger Account has.
    """
    account = frappe.db.get_value("Bank Account", bank_account, "account")
    if not account:
        return None
    return frappe.db.get_value("Account", account, "account_currency") or None


def currency_fits(entry_currency, account_currency):
    """May a booking in entry_currency go onto an account in account_currency?

    Unknown on either side is no objection -- that is ERPNext's own rule, and
    every path that names no currency (CSV, MT940) depends on it.
    """
    if not entry_currency or not account_currency:
        return True
    return str(entry_currency).upper() == str(account_currency).upper()


def party_for_iban(iban):
    """The party behind a counterparty IBAN, or ("", "")."""
    name = frappe.db.get_value("Bank Account", {"iban": iban},
                               ["party", "party_type"], as_dict=True)
    if not name:
        return "", ""
    return name.party or "", name.party_type or ""


# --------------------------------------------------------------------------
# The one traversal
# --------------------------------------------------------------------------

def _token(entry):
    """What `already_booked` compares, as a hashable value.

    Day and signed amount -- deposit and withdrawal kept apart by the sign, so
    a 250,00 credit never cancels a 250,00 debit of the same day.
    """
    return (str(entry["date"])[:10], int(round(flt(entry["amount"]) * 100)))


def _existing_budget(bank_account, entries):
    """How many bookings of each day-and-amount this account ALREADY has.

    A counter, not a set, and this is the whole point. The content check exists
    because a booking the bank delivered carries the bank's reference, so the
    hash comparison cannot recognise it. But asking "does one like this exist?"
    per entry counts every further identical entry of the same run as a
    duplicate too -- and identical here means only same day, same amount.

    That is not a theoretical loss. The April/May statement of one account
    holds nine separate fees of 5,10 € from the Landratsamt on 26 May, each
    with its own invoice number, and three invoices of 178,50 € from one
    craftsman on 2 April. Under "does one exist?" the account would have
    received one of each: 41 real bookings across the file, silently gone.

    So the existing bookings are a budget. Each entry that matches consumes
    one; once the budget is spent, the next identical entry is what it looks
    like -- a booking that is not here yet.

    Read only across the days the file actually covers for this account: an
    account with ten years of history has no business being loaded to import
    two months.
    """
    days = [str(e["date"])[:10] for e in entries]
    if not days:
        return {}

    # Ein paar Tage ueber die Datei hinaus gelesen: was sie am Ersten nennt,
    # kann die Bank am Achtundzwanzigsten gebucht haben. Ohne diesen Rand
    # koennte das Fenster in booking_budget gar nicht greifen.
    rand = datetime.timedelta(days=booking_budget.TOLERANZ_TAGE)
    von = (datetime.date.fromisoformat(min(days)) - rand).isoformat()
    bis = (datetime.date.fromisoformat(max(days)) + rand).isoformat()

    rows = []
    for row in frappe.get_all(
            "Bank Transaction",
            filters={"bank_account": bank_account,
                     "date": ["between", [von, bis]]},
            fields=["date", "deposit", "withdrawal"], limit_page_length=0):
        amount = flt(row.get("deposit")) - flt(row.get("withdrawal"))
        rows.append((row["date"], int(round(amount * 100))))
    return booking_budget.budget_from(rows)


def existing_budget(bank_account, entries):
    """The bookings an account already has around these entries' days.

    Public for the column-mapping import (statement_import.importer), which
    has to recognise a bank-delivered booking the same way book_entries does.
    """
    return _existing_budget(bank_account, entries)


def book_entries(entries, dry_run=True, sample_size=5):
    """Walk canonical entries once, deciding and counting the same way for all.

    Each entry must carry `bank_account`. Two ways the same booking can
    already be here, checked in order of cost: already written by this app,
    or already delivered by the bank under its own reference. The second is
    why the plan and the import cannot have separate loops -- they would
    eventually disagree about what a duplicate is, and the one nobody looks
    at would be the lenient one.

    An entry that repeats an earlier one of the SAME run to the character is
    not a duplicate: it is the second of two bookings, and it gets the
    second reference -- see statement_formats.wiederholung.

    :return: dict(total, created|would_create, duplicates, accounts, sample)
    """
    result = {"total": 0, "created": 0, "would_create": 0, "duplicates": 0,
              # Held back because the statement is in another currency than
              # the Bank Account books in. Booked, ERPNext would refuse each
              # one at insert; counted here, the plan says so beforehand.
              "currency_mismatch": 0,
              # Wie viele der Doppel nur ueber das Datumsfenster erkannt
              # wurden. Steht in der Vorschau, damit sichtbar ist, worauf
              # die Erkennung beruht.
              "duplicates_shifted": 0,
              "accounts": {}, "sample": [], "dry_run": bool(dry_run)}
    seen = {}
    companies = {}
    currencies = {}

    # What each account already holds, counted once before anything is booked.
    # Per account rather than globally: two accounts of one house see the same
    # rent on the same day, and they are two bookings, not one.
    by_account = {}
    for entry in entries:
        if entry.get("bank_account"):
            by_account.setdefault(entry["bank_account"], []).append(entry)
    budgets = {target: _existing_budget(target, rows)
               for target, rows in by_account.items()}

    for entry in entries:
        target = entry.get("bank_account")
        if not target:
            continue
        result["total"] += 1
        per = result["accounts"].setdefault(
            target, {"new": 0, "duplicates": 0})

        if entry.get("currency"):
            if target not in currencies:
                currencies[target] = account_currency_of(target)
            if not currency_fits(entry["currency"], currencies[target]):
                result["currency_mismatch"] += 1
                per["currency_mismatch"] = per.get("currency_mismatch", 0) + 1
                continue

        reference = entry.get("reference_number") or reference_number(
            target, entry)
        seen[reference] = seen.get(reference, 0) + 1
        reference = wiederholung(reference, seen[reference])

        # Two ways this can already be here. The first is identity -- this
        # exact entry, written by an earlier run. The second is the budget:
        # a booking that looks like this one and was not written by us,
        # which is how a bank-delivered booking is recognised at all.
        budget = budgets.get(target, {})
        tag, cent = _token(entry)
        duplicate = frappe.db.exists("Bank Transaction",
                                     {"reference_number": reference})
        if not duplicate:
            # Der Betrag entscheidet, das Datum darf ein paar Tage daneben
            # liegen: Buchungstag und Valuta sind nicht dasselbe, und welcher
            # von beiden in einer Exportdatei steht, entscheidet das Programm,
            # das sie geschrieben hat. 73 der 230 Doppel vom 15.08.2026 waren
            # allein deshalb nicht zu erkennen. Siehe booking_budget.
            wie = booking_budget.consume(budget, tag, cent)
            if wie:
                duplicate = True
                if wie == "fenster":
                    result["duplicates_shifted"] = (
                        result.get("duplicates_shifted", 0) + 1)

        if duplicate:
            result["duplicates"] += 1
            per["duplicates"] += 1
            continue
        per["new"] += 1

        if len(result["sample"]) < sample_size:
            result["sample"].append({
                "date": str(entry["date"]),
                "bank_account": target,
                "description": (entry.get("description") or "")[:60],
                "in": entry["amount"] if entry["amount"] > 0 else 0,
                "out": -entry["amount"] if entry["amount"] < 0 else 0,
            })

        if dry_run:
            result["would_create"] += 1
            continue

        # The Bank Account knows its company; the caller's is only a fallback.
        # A file covering twenty accounts covers a dozen companies with them,
        # and a booking under the wrong company lands in someone else's books.
        if target not in companies:
            companies[target] = frappe.db.get_value(
                "Bank Account", target, "company")
        try:
            create_booking(target, entry, reference, companies[target])
            result["created"] += 1
        except Exception:
            result.setdefault("failed", 0)
            result["failed"] += 1
            frappe.log_error(
                title="Kefiya: could not book a statement entry",
                message=frappe.get_traceback())

    return result


def without_entries(summary):
    """The summary as it may travel to a browser.

    plan() keeps the parsed entries so the import can book them without
    reading the file twice. Those entries are the whole statement -- every
    booking of every account in the file -- and a dry run has no business
    shipping that to a browser to show five sample rows.
    """
    return {k: v for k, v in (summary or {}).items() if k != "entries"}


# --------------------------------------------------------------------------
# Files
# --------------------------------------------------------------------------

def file_content(file_url):
    """The attached file's bytes, through the File document.

    Not site_path + file_url: that string only happens to be the path for a
    public file, and a private attachment lives somewhere else entirely.
    """
    name = frappe.db.get_value("File", {"file_url": file_url})
    if not name:
        frappe.throw(_("The attached file could not be found: {0}").format(
            file_url))
    return frappe.get_doc("File", name).get_content()


def file_sha256(raw):
    """The SHA-256 of a file's content, so an import names what it read.

    Of the bytes as stored, not the decoded text: the hash identifies the
    file, and the same file must hash the same however it is decoded later.
    """
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    return hashlib.sha256(bytes(raw or b"")).hexdigest()


def _bank_account_for_iban(iban):
    """The Bank Account carrying this IBAN, or None.

    Compared without spaces and in upper case, because an IBAN is written both
    ways and a file must not fail to match over a blank.
    """
    cleaned = str(iban or "").replace(" ", "").upper()
    if not cleaned:
        return None
    for row in frappe.get_all("Bank Account", filters={"iban": ["is", "set"]},
                              fields=["name", "iban"]):
        if str(row["iban"] or "").replace(" ", "").upper() == cleaned:
            return row["name"]
    return None


def format_of(raw):
    """Which of this app's readers takes these bytes, or None.

    camt053, mt940 or the name of a CSV profile -- decided the way
    read_entries decides it, from the bytes alone, without a database.
    """
    if camt_statement.looks_like_camt(raw):
        return "camt053"
    text = decode(raw)
    if formats.looks_like_mt940(text):
        return "mt940"
    return formats.read_rows(text)[0]


def read_entries(file_url, bank_account=None):
    """Every readable entry of a file, each addressed to its Bank Account.

    A file may cover many accounts -- a StarMoney export covers every access
    the program knows. The row says which one it belongs to, so nobody has to
    split the file by hand and nobody can file April's bookings of one account
    against another. Only where the format names no account does the caller's
    choice apply.

    :return: (profile_name, entries, notes) -- notes carry the file's
        SHA-256 under "file_hash", whatever the format
    """
    raw = file_content(file_url)
    file_hash = file_sha256(raw)

    # camt before anything else reads the bytes as text: XML declares its own
    # encoding, and the parser must see the bytes it declared it for.
    if camt_statement.looks_like_camt(raw):
        try:
            entries, notes = camt_statement.read_statement(raw)
        except camt_statement.CamtError as error:
            return None, [], {"header_row": None, "unreadable": 0,
                              "unmatched": {}, "format": "camt",
                              "file_hash": file_hash,
                              "reason": _("This camt file is not read: {0}")
                              .format(error)}
        notes.update({"header_row": None, "unmatched": {},
                      "file_hash": file_hash})
        return _address_entries("camt053", entries, bank_account, notes)

    text = decode(raw)

    # MT940 first, because it cannot be recognised the way the tables are: it
    # has no header row, so every CSV profile would decline it and the file
    # would be reported as an unknown layout -- which is what happened, while
    # the parser for it sat one module away, reading every FinTS fetch.
    if formats.looks_like_mt940(text):
        entries = formats.mt940_entries(text)
        notes = {"header_row": None, "unreadable": 0, "unmatched": {},
                 "format": "mt940", "file_hash": file_hash}
        return _address_entries("mt940", entries, bank_account, notes)

    profile_name, columns, rows, header_index = formats.read_rows(text)

    notes = {"header_row": header_index, "unreadable": 0, "unmatched": {},
             "pending": 0, "unreadable_lines": [], "file_hash": file_hash}
    if not profile_name:
        return None, [], notes

    parsed, pending, unreadable_lines = formats.entries_of(
        rows, columns, PROFILES[profile_name], header_index)
    notes["pending"] = pending
    notes["unreadable"] = len(unreadable_lines)
    notes["unreadable_lines"] = unreadable_lines

    return _address_entries(profile_name, parsed, bank_account, notes)


def _address_entries(profile_name, entries, bank_account, notes):
    """Give every entry the Bank Account it belongs to.

    Shared by both readers on purpose. The routing is the part that went wrong
    once already -- a portfolio-wide export booked onto whichever account was
    picked on the form -- and a second copy of it for a second file format is
    how that comes back.

    :return: (profile_name, addressed entries, notes)
    """
    by_iban = {}
    addressed = []

    for entry in entries:
        target = bank_account
        if entry.get("own_iban"):
            if entry["own_iban"] not in by_iban:
                by_iban[entry["own_iban"]] = _bank_account_for_iban(
                    entry["own_iban"])
            target = by_iban[entry["own_iban"]]
            if not target:
                key = "..." + str(entry["own_iban"])[-4:]
                notes["unmatched"][key] = notes["unmatched"].get(key, 0) + 1
                continue

        entry["bank_account"] = target
        addressed.append(entry)

    return profile_name, addressed, notes


def plan(file_url, bank_account=None, dry_run=True):
    """Read a file and report -- or perform -- what booking it would do.

    :return: the book_entries summary, plus profile, label and the parsed
        entries. Use without_entries() before it travels anywhere.
    """
    profile_name, entries, notes = read_entries(file_url, bank_account)

    if not profile_name:
        summary = dict(notes, profile=None, label=None, entries=[],
                       total=0, created=0, would_create=0, duplicates=0,
                       accounts={}, sample=[], dry_run=bool(dry_run))
        summary.setdefault("reason", _(
            "No known column layout was recognised in this file."))
        return summary

    summary = book_entries(entries, dry_run=dry_run)
    summary.update(notes)
    summary["profile"] = profile_name
    summary["label"] = format_label(profile_name)
    summary["entries"] = entries
    summary["skipped"] = skipped_count(summary)
    return summary


#: The formats that are read, not described as a column layout.
FILE_FORMAT_LABELS = {"mt940": "MT940", "camt053": "camt.053"}


def format_label(profile_name):
    """What a recognised format is called on the form.

    The bank formats are no PROFILES entry -- they have no columns -- and
    looking them up there raised a KeyError for every MT940 file.
    """
    if profile_name in FILE_FORMAT_LABELS:
        return FILE_FORMAT_LABELS[profile_name]
    return PROFILES[profile_name]["label"]


def skipped_count(summary):
    """Everything in the file that did not become a booking, for any reason.

    Duplicates are part of it on purpose: the import log answers "how many
    rows, how many booked, how many not" -- and the reasons are kept apart
    in the summary itself.
    """
    unmatched = summary.get("unmatched") or {}
    return sum(int(summary.get(key) or 0) for key in (
        "duplicates", "currency_mismatch", "unreadable", "pending",
        "repeated", "unaddressable", "failed")) + sum(
            int(n or 0) for n in unmatched.values())


# --------------------------------------------------------------------------
# Endpoints
# --------------------------------------------------------------------------

@frappe.whitelist()
def ingest(bank_account, entries, profile=None, charges_are_positive=None,
           dry_run=1):
    """Book what an outside service fetched, deciding here rather than there.

    The transport fetches, this validates and books. The sign convention, the
    deduplication and the permission check belong on this side, where they are
    the same for every source.

    Defaults to a dry run. A bulk write that only happens when it was asked
    for by name cannot be triggered by a misconfigured workflow.
    """
    # Permission gate: a whitelisted endpoint is callable by any logged-in
    # user, and this one creates bookings on a named account.
    frappe.has_permission("Bank Account", ptype="write", doc=bank_account,
                          throw=True)
    frappe.has_permission("Bank Transaction", ptype="create", throw=True)

    if isinstance(entries, str):
        entries = frappe.parse_json(entries)
    if not isinstance(entries, (list, tuple)):
        frappe.throw(_("ingest expects a list of entries."))

    if charges_are_positive is not None:
        charges_are_positive = bool(cint(charges_are_positive))

    canonical, unreadable = [], 0
    for raw in entries:
        try:
            entry = normalise_pushed(
                raw if isinstance(raw, dict) else {},
                profile_name=profile,
                charges_are_positive=charges_are_positive)
        except ValueError:
            frappe.throw(_(
                "Unknown statement format {0}. Pass a known format or state"
                " the sign convention explicitly -- a card feed and a giro"
                " feed count the opposite way round."
            ).format(profile))
        if entry is None:
            unreadable += 1
            continue
        entry["bank_account"] = bank_account
        canonical.append(entry)

    summary = book_entries(canonical, dry_run=cint(dry_run))
    summary["unreadable"] = unreadable
    return summary


@frappe.whitelist()
def attach_statement(bank_account: str, filename: str, content_base64: str,
                     period: str | None = None,
                     external_id: str | None = None,
                     source: str = "Upload"):
    """File a statement document that came from outside FinTS.

    The PSD2 account information route delivers bookings and balances and no
    documents at all -- there is no statement PDF in it, by design. A card
    issuer that speaks no FinTS therefore leaves the bookings reachable and
    the statements not.

    So a document service that holds that connection can hand the PDF over
    here, and it lands exactly where a fetched one lands: a Kefiya Bank
    Document for the bank account, its file private. Recognised again by the
    provider's own identifier, or else by the name it was handed over under,
    so handing the same one over twice files it once. Same rule as
    fetch_persistence.download_statements().

    :param source: "Document Service" or "Upload"
    :return: {"stored": bool, "file": url|None, "document": name|None,
        "reason": str|None}
    """
    from kefiya.utils import bank_documents

    frappe.has_permission("Bank Account", ptype="write", doc=bank_account,
                          throw=True)

    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", str(filename or "")).strip("-")
    if not safe:
        safe = "Kontoauszug-{0}".format(period or "unbenannt")
    if period and period not in safe:
        safe = "{0}-{1}".format(period, safe)

    identity = external_id or safe
    key = bank_documents.document_key(
        bank_account, bank_documents.KIND_STATEMENT, external_id=identity)
    existing = bank_documents.find(key)
    if existing:
        return {"stored": False, "file": None, "document": existing,
                "reason": _("already present")}

    try:
        payload = base64.b64decode(content_base64 or "", validate=True)
    except Exception:
        frappe.throw(_("The document could not be decoded."))
    if not payload:
        frappe.throw(_("The document is empty."))

    if source not in ("Document Service", "Upload"):
        source = "Upload"
    stored = bank_documents.store(
        bank_account, payload, kind=bank_documents.KIND_STATEMENT,
        source=source, external_id=identity,
        title=safe.rsplit(".", 1)[0])
    return {"stored": stored["stored"], "file": stored["file"],
            "document": stored["name"], "reason": stored["reason"]}
