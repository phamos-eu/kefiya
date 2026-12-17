# -*- coding: utf-8 -*-
# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""One record per document the bank handed over -- however often it did.

Statements used to be filed as bare File attachments on the Bank Account,
recognised again by their file name. That recognition never worked: the check
looked for the name without its ending, the file was stored with it, and
Frappe appends part of a hash to a name that is taken already. Banks also
render the PDF anew on every request -- same size, different bytes -- so the
content could not tell them apart either. Measured on 15.12.2026 at the
Volksbank accounts of one instance: 606 files, of which roughly 60 were
different statements; one account had 193 files for 6 statements, the same two
arriving again with every fetch.

So the identity of a document is what the bank says it is: bank account, kind,
year and number -- or the identifier a document service gives it. That goes
into Kefiya Bank Document.document_key, which is unique, and the file hangs on
that record. A second fetch of the same statement finds the record and stops
before it downloads anything.

Only where the bank names neither year nor number does the content decide,
and then the period stands in for the number if there is one.
"""

import hashlib

import frappe
from frappe import _
from frappe.utils import cint, formatdate, getdate, now_datetime

DOCTYPE = "Kefiya Bank Document"

KIND_STATEMENT = "Bank Statement"
KIND_POSTBOX = "Postbox Document"

#: File name stem per kind, in the language the files are read in.
_STEM = {KIND_STATEMENT: "Kontoauszug", KIND_POSTBOX: "Bankdokument"}


# --------------------------------------------------------------------------
# Identity -- pure
# --------------------------------------------------------------------------

def document_key(bank_account, kind, year=None, number=None, external_id=None,
                 period_from=None, period_to=None, content_hash=None):
    """The identity of one document, as a short stable string.

    Order of preference: the provider's own id, then year + number, then the
    period, then the content. The parts are hashed so the key has a fixed
    length and carries no account name into an index.
    """
    if external_id:
        basis = ("id", str(external_id))
    elif number not in (None, "", 0) and cint(number):
        basis = ("no", str(cint(year) if year else ""), str(cint(number)))
    elif period_from or period_to:
        basis = ("period", str(period_from or ""), str(period_to or ""))
    elif content_hash:
        basis = ("content", str(content_hash))
    else:
        return None
    raw = "|".join((str(bank_account or ""), str(kind or "")) + basis)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]


def default_title(kind, year=None, number=None, period_from=None,
                  period_to=None):
    """A title a person can read in a list."""
    stem = _STEM.get(kind, "Dokument")
    if number not in (None, "", 0) and cint(number):
        if year:
            return "{0} {1}/{2}".format(stem, cint(number), cint(year))
        return "{0} {1}".format(stem, cint(number))
    if period_from and period_to:
        return "{0} {1} – {2}".format(
            stem, formatdate(period_from),
            formatdate(period_to))
    return stem


def file_name(kind, year=None, number=None, period_to=None, suffix=".pdf"):
    stem = _STEM.get(kind, "Dokument")
    if number not in (None, "", 0) and cint(number):
        return "{0}-{1}-{2:03d}{3}".format(
            stem, cint(year) if year else "0000", cint(number), suffix)
    if period_to:
        return "{0}-{1}{2}".format(stem, getdate(period_to).isoformat(),
                                   suffix)
    return "{0}{1}".format(stem, suffix)


def suffix_for(payload, declared_format=None):
    """The file ending from what was actually sent."""
    fmt = str(declared_format or "").upper()
    # FinTS StatementFormat: 1 = MT940, 2 = ISO 8583, 3 = PDF -- by name or
    # by its code, depending on how the value arrives.
    if "PDF" in fmt or fmt == "3":
        return ".pdf"
    if "MT_940" in fmt or "MT940" in fmt or fmt == "1":
        return ".sta"
    if isinstance(payload, bytes) and payload[:5] == b"%PDF-":
        return ".pdf"
    if isinstance(payload, bytes) and payload[:5] == b"<?xml":
        return ".xml"
    return ".txt"


# --------------------------------------------------------------------------
# Storing
# --------------------------------------------------------------------------

def find(key):
    """The record that already holds this document, or None."""
    if not key:
        return None
    return frappe.db.get_value(DOCTYPE, {"document_key": key}, "name")


def store(bank_account, payload, kind=KIND_STATEMENT, source="FinTS",
          year=None, number=None, period_from=None, period_to=None,
          document_date=None, external_id=None, declared_format=None,
          kefiya_login=None, title=None, notes=None):
    """File one document. Idempotent.

    :param payload: the document as bytes
    :return: {"stored": bool, "name": record|None, "file": url|None,
        "reason": str|None}
    """
    if not payload:
        return {"stored": False, "name": None, "file": None,
                "reason": _("empty document")}
    if isinstance(payload, str):
        payload = payload.encode("utf-8")

    content_hash = hashlib.sha256(payload).hexdigest()
    key = document_key(bank_account, kind, year=year, number=number,
                       external_id=external_id, period_from=period_from,
                       period_to=period_to, content_hash=content_hash)
    existing = find(key)
    if existing:
        return {"stored": False, "name": existing, "file": None,
                "reason": _("already present")}

    suffix = suffix_for(payload, declared_format)
    doc = frappe.get_doc({
        "doctype": DOCTYPE,
        "bank_account": bank_account,
        "document_kind": kind,
        "source": source,
        "kefiya_login": kefiya_login,
        "statement_year": cint(year) or None,
        "statement_number": cint(number) or None,
        "period_from": period_from or None,
        "period_to": period_to or None,
        "document_date": document_date or None,
        "file_format": suffix.lstrip(".").upper(),
        "fetched_on": now_datetime(),
        "document_key": key,
        "title": title or default_title(kind, year, number, period_from,
                                        period_to),
        "notes": notes,
    })
    doc.insert(ignore_permissions=True)

    attached = frappe.get_doc({
        "doctype": "File",
        "file_name": file_name(kind, year, number, period_to, suffix),
        "attached_to_doctype": DOCTYPE,
        "attached_to_name": doc.name,
        "attached_to_field": "file",
        "is_private": 1,
        "content": payload,
    }).insert(ignore_permissions=True)
    doc.db_set("file", attached.file_url, update_modified=False)
    return {"stored": True, "name": doc.name, "file": attached.file_url,
            "reason": None}


# --------------------------------------------------------------------------
# Reading -- for the Bank Account form and for pages built on top
# --------------------------------------------------------------------------

_LIST_FIELDS = ["name", "bank_account", "document_kind", "title", "source",
                "statement_year", "statement_number", "period_from",
                "period_to", "document_date", "fetched_on", "file",
                "file_format", "read_on"]


@frappe.whitelist()
def documents_for_account(bank_account: str, limit: int | str = 50,
                          start: int | str = 0):
    """The documents of one bank account, newest first."""
    frappe.has_permission("Bank Account", ptype="read", doc=bank_account,
                          throw=True)
    return frappe.get_list(
        DOCTYPE,
        filters={"bank_account": bank_account},
        fields=_LIST_FIELDS,
        # Plain columns only: frappe.get_list refuses SQL functions here for
        # ordinary users ("Use of sub-query or function is restricted").
        order_by="statement_year desc, statement_number desc,"
                 " period_to desc, fetched_on desc",
        start=cint(start),
        page_length=min(cint(limit) or 50, 500),
    )


@frappe.whitelist()
def recent_documents(limit: int | str = 20, unread_only: int | str | bool = 0,
                     bank_accounts: str | list | None = None):
    """The newest documents over all accounts the user may read.

    :param bank_accounts: optional list (or JSON list) to narrow to
    """
    frappe.has_permission(DOCTYPE, ptype="read", throw=True)
    filters = {}
    if cint(unread_only):
        filters["read_on"] = ("is", "not set")
    if bank_accounts:
        if isinstance(bank_accounts, str):
            bank_accounts = frappe.parse_json(bank_accounts)
        filters["bank_account"] = ("in", list(bank_accounts))
    return frappe.get_list(
        DOCTYPE, filters=filters, fields=_LIST_FIELDS,
        order_by="fetched_on desc",
        page_length=min(cint(limit) or 20, 200))


@frappe.whitelist()
def unread_counts():
    """{bank_account: {unread, total}} for every account with documents.

    Counted here, not in SQL. The first version asked frappe.get_list for
    count() and sum(case when ...) and was refused for every user who is
    not Administrator: "Use of sub-query or function is restricted" -- the
    finance overview showed that message on every load (17.12.2026). Two
    columns per document are a few kilobytes even for thousands of them.
    """
    frappe.has_permission(DOCTYPE, ptype="read", throw=True)
    rows = frappe.get_list(
        DOCTYPE,
        fields=["bank_account", "read_on"],
        order_by="bank_account asc",
        page_length=0,
    )
    return count_unread(rows)


def count_unread(rows):
    """{bank_account: {unread, total}} from rows with bank_account, read_on."""
    counts = {}
    for row in rows:
        account = row.get("bank_account")
        if not account:
            continue
        entry = counts.setdefault(account, {"unread": 0, "total": 0})
        entry["total"] += 1
        if not row.get("read_on"):
            entry["unread"] += 1
    return counts


@frappe.whitelist()
def mark_read(name: str):
    """Note that somebody opened the document -- the first opening only."""
    doc = frappe.get_doc(DOCTYPE, name)
    doc.check_permission("read")
    if not doc.read_on:
        doc.db_set({"read_on": now_datetime(),
                    "read_by": frappe.session.user},
                   update_modified=False)
    return {"read_on": doc.read_on}


# --------------------------------------------------------------------------
# Taking over what was filed before -- plan first, then execute
# --------------------------------------------------------------------------

def parse_statement_file_name(name):
    """(year, number) from a name the old FinTS download wrote, else None.

    It wrote "Kontoauszug-<year>-<number>.<ext>". Where that name was taken,
    Frappe appended the last six characters of the content hash before the
    ending: "Kontoauszug-2026-61a0b043.pdf" is statement 61 of 2026. A
    statement number has at most five digits (HIKAU), so a stem longer than
    six characters always carries that suffix. Checked on 15.12.2026 against
    608 files on one instance: read this way, every group of files of the
    same account, year and number had one file size -- 56 statements.
    """
    if not name or not str(name).startswith("Kontoauszug-"):
        return None
    base = str(name).rsplit(".", 1)[0]
    parts = base.split("-")
    if len(parts) != 3:
        return None
    _stem, year, rest = parts
    if not (year.isdigit() and len(year) == 4):
        return None
    if len(rest) > 6:
        number, suffix = rest[:-6], rest[-6:]
        if not all(c in "0123456789abcdef" for c in suffix):
            return None
    else:
        number = rest
    if not number.isdigit() or len(number) > 5:
        return None
    return int(year), int(number)


def take_over_statement_files(dry_run=True):
    """Give every statement filed as a bare attachment its record.

    Per account, year and number the OLDEST file becomes the record's file
    (re-attached, not copied). Every further file of the same statement is a
    duplicate the old download left behind: it is reported, not touched --
    deleting it is for somebody to decide (delete_duplicate_statement_files).

    :return: {"records": n, "duplicates": [file names], "skipped": [...]}
    """
    files = frappe.get_all(
        "File",
        filters={"attached_to_doctype": "Bank Account",
                 "file_name": ("like", "Kontoauszug-%")},
        fields=["name", "file_name", "file_url", "attached_to_name",
                "creation", "file_size"],
        order_by="creation asc",
        page_length=0,
    )
    seen = {}
    result = {"records": 0, "duplicates": [], "skipped": []}
    for f in files:
        parsed = parse_statement_file_name(f.file_name)
        if not parsed:
            result["skipped"].append(f.name)
            continue
        year, number = parsed
        key = document_key(f.attached_to_name, KIND_STATEMENT,
                           year=year, number=number)
        if key in seen or find(key):
            result["duplicates"].append(f.name)
            continue
        seen[key] = f.name
        result["records"] += 1
        if dry_run:
            continue
        doc = frappe.get_doc({
            "doctype": DOCTYPE,
            "bank_account": f.attached_to_name,
            "document_kind": KIND_STATEMENT,
            "source": "FinTS",
            "statement_year": year,
            "statement_number": number,
            "file_format": f.file_name.rsplit(".", 1)[-1].upper()
            if "." in f.file_name else None,
            "fetched_on": f.creation,
            "document_key": key,
            "title": default_title(KIND_STATEMENT, year, number),
            "file": f.file_url,
        })
        doc.insert(ignore_permissions=True)
        frappe.db.set_value("File", f.name, {
            "attached_to_doctype": DOCTYPE,
            "attached_to_name": doc.name,
            "attached_to_field": "file",
        }, update_modified=False)
    return result


@frappe.whitelist()
def take_over_statement_files_run(execute: int | str | bool = 0):
    """Plan (default) or execute the take-over, for a System Manager.

    A backfill: it writes records and re-attaches files, so it is not a
    patch that runs by itself on migrate. The plan says how many records it
    would create and how many duplicates stay behind; execute=1 does it.
    Run again, it finds every statement on file and creates nothing.
    """
    frappe.only_for("System Manager")
    result = take_over_statement_files(dry_run=not cint(execute))
    return {"executed": bool(cint(execute)), "records": result["records"],
            "duplicates": len(result["duplicates"]),
            "skipped": len(result["skipped"])}


@frappe.whitelist()
def duplicate_statement_files():
    """The files the old download filed twice: name, account, size, date."""
    frappe.only_for("System Manager")
    names = take_over_statement_files(dry_run=True)["duplicates"]
    if not names:
        return []
    return frappe.get_all(
        "File", filters={"name": ("in", names)},
        fields=["name", "file_name", "attached_to_name", "file_size",
                "creation"],
        order_by="attached_to_name asc, creation asc", page_length=0)


@frappe.whitelist()
def delete_duplicate_statement_files(confirmed: int | str | bool = 0):
    """Delete the duplicates -- only on an explicit confirmation.

    Each one is a second copy of a statement that has its record and file.
    Deleting is still a decision, so it waits for confirmed=1.
    """
    frappe.only_for("System Manager")
    if not cint(confirmed):
        frappe.throw(_("Nothing deleted: the deletion needs an explicit"
                       " confirmation."))
    names = take_over_statement_files(dry_run=True)["duplicates"]
    for name in names:
        frappe.delete_doc("File", name, ignore_permissions=True)
    return {"deleted": len(names)}
