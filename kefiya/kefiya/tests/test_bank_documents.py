# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""A statement is one record, however often the bank hands it over.

Measured on 15.12.2026 at the Volksbank accounts of one instance: 606 statement
files for about 60 statements. The file-name check looked for the name without
its ending, and the bank renders the PDF anew on every request, so neither the
name nor the bytes recognised a statement already on file. The identity is now
what the bank says: account, kind, year and number.

Run against a small stand-in for frappe.
"""

import datetime
import types
import unittest

from kefiya.kefiya.tests.module_isolation import load_against


class _Doc(dict):
    def __getattr__(self, name):
        return self.get(name)

    def insert(self, ignore_permissions=False):
        self.store.insert(self)
        return self

    def db_set(self, field, value=None, update_modified=True):
        self[field] = value


class _Store:
    def __init__(self):
        self.records = []
        self.files = []
        self.counter = 0

    def insert(self, doc):
        self.counter += 1
        if doc["doctype"] == "File":
            doc["file_url"] = "/private/files/" + doc["file_name"]
            self.files.append(doc)
        else:
            doc["name"] = "D{0}".format(self.counter)
            self.records.append(doc)


def _fake_frappe(store):
    frappe = types.ModuleType("frappe")
    frappe._ = lambda s: s
    frappe.whitelist = lambda *a, **k: (lambda f: f)

    def get_doc(values):
        doc = _Doc(values)
        doc.store = store
        return doc

    def get_value(doctype, filters, field):
        for rec in store.records:
            if rec.get("document_key") == filters.get("document_key"):
                return rec["name"]
        return None

    frappe.get_doc = get_doc
    frappe.db = types.SimpleNamespace(get_value=get_value)
    return frappe


def _fake_utils():
    utils = types.ModuleType("frappe.utils")
    utils.cint = lambda v: int(v or 0)
    utils.getdate = lambda v: v if isinstance(v, datetime.date) \
        else datetime.date.fromisoformat(str(v))
    utils.now_datetime = lambda: datetime.datetime(2026, 12, 15, 12, 0)
    utils.formatdate = lambda v: str(v)
    return utils


class _Base(unittest.TestCase):
    def setUp(self):
        self.store = _Store()
        frappe = _fake_frappe(self.store)
        utils = _fake_utils()
        frappe.utils = utils
        self.mod = load_against(self, "kefiya.utils.bank_documents", {
            "frappe": frappe, "frappe.utils": utils})


class DocumentKey(_Base):

    def test_same_statement_same_key(self):
        key = self.mod.document_key
        a = key("BA", "Bank Statement", year=2026, number=61)
        b = key("BA", "Bank Statement", year="2026", number="61")
        self.assertEqual(a, b)

    def test_account_kind_year_number_all_count(self):
        base = self.mod.document_key("BA", "Bank Statement", year=2026,
                                     number=61)
        self.assertNotEqual(base, self.mod.document_key(
            "BB", "Bank Statement", year=2026, number=61))
        self.assertNotEqual(base, self.mod.document_key(
            "BA", "Postbox Document", year=2026, number=61))
        self.assertNotEqual(base, self.mod.document_key(
            "BA", "Bank Statement", year=2025, number=61))
        self.assertNotEqual(base, self.mod.document_key(
            "BA", "Bank Statement", year=2026, number=62))

    def test_content_decides_only_without_number(self):
        with_number = self.mod.document_key(
            "BA", "Bank Statement", year=2026, number=1, content_hash="x")
        self.assertEqual(with_number, self.mod.document_key(
            "BA", "Bank Statement", year=2026, number=1, content_hash="y"))
        self.assertNotEqual(
            self.mod.document_key("BA", "Bank Statement", content_hash="x"),
            self.mod.document_key("BA", "Bank Statement", content_hash="y"))

    def test_provider_id_wins(self):
        self.assertEqual(
            self.mod.document_key("BA", "Bank Statement", external_id="u1",
                                  year=2026, number=1),
            self.mod.document_key("BA", "Bank Statement", external_id="u1"))

    def test_no_identity_no_key(self):
        self.assertIsNone(self.mod.document_key("BA", "Bank Statement"))

    def test_key_carries_no_account_name(self):
        key = self.mod.document_key("Some Account", "Bank Statement",
                                    year=2026, number=1)
        self.assertNotIn("Some", key)
        self.assertEqual(len(key), 40)


class NamesAndFormats(_Base):

    def test_suffix(self):
        self.assertEqual(self.mod.suffix_for(b"%PDF-1.4"), ".pdf")
        self.assertEqual(
            self.mod.suffix_for(b"x", "StatementFormat.PDF"), ".pdf")
        self.assertEqual(self.mod.suffix_for(b"x", "3"), ".pdf")
        self.assertEqual(self.mod.suffix_for(b":20:", "1"), ".sta")
        self.assertEqual(self.mod.suffix_for(b"<?xml v"), ".xml")
        self.assertEqual(self.mod.suffix_for(b"plain"), ".txt")

    def test_file_name(self):
        self.assertEqual(self.mod.file_name("Bank Statement", 2026, 7),
                         "Kontoauszug-2026-007.pdf")
        self.assertEqual(
            self.mod.file_name("Bank Statement", period_to="2026-11-30"),
            "Kontoauszug-2026-11-30.pdf")

    def test_title(self):
        self.assertEqual(self.mod.default_title("Bank Statement", 2026, 61),
                         "Kontoauszug 61/2026")


class StoringTwice(_Base):

    def test_second_time_is_recognised_although_the_bytes_differ(self):
        """The bank renders the PDF anew each time: same statement, other
        bytes. Exactly the case that produced 193 files for 6 statements."""
        first = self.mod.store("BA", b"%PDF-1 rendered at 07:01", year=2026,
                               number=61)
        second = self.mod.store("BA", b"%PDF-1 rendered at 10:55", year=2026,
                                number=61)
        self.assertTrue(first["stored"])
        self.assertFalse(second["stored"])
        self.assertEqual(second["name"], first["name"])
        self.assertEqual(len(self.store.records), 1)
        self.assertEqual(len(self.store.files), 1)

    def test_file_hangs_on_the_record_and_is_private(self):
        result = self.mod.store("BA", b"%PDF-1", year=2026, number=1)
        f = self.store.files[0]
        self.assertEqual(f["attached_to_doctype"], "Kefiya Bank Document")
        self.assertEqual(f["attached_to_name"], result["name"])
        self.assertEqual(f["is_private"], 1)
        self.assertEqual(self.store.records[0]["file"], result["file"])
        self.assertEqual(self.store.records[0]["file_format"], "PDF")

    def test_empty_payload_is_not_filed(self):
        self.assertFalse(self.mod.store("BA", b"", year=2026, number=1)
                         ["stored"])
        self.assertEqual(self.store.records, [])


class OldFileNames(_Base):
    """The names the old download wrote, with and without Frappe's suffix."""

    def test_plain(self):
        self.assertEqual(
            self.mod.parse_statement_file_name("Kontoauszug-2025-11.pdf"),
            (2025, 11))

    def test_with_hash_suffix(self):
        parse = self.mod.parse_statement_file_name
        self.assertEqual(parse("Kontoauszug-2026-61a0b043.pdf"), (2026, 61))
        self.assertEqual(parse("Kontoauszug-2026-1081e816.pdf"), (2026, 10))
        self.assertEqual(parse("Kontoauszug-2026-772048d.pdf"), (2026, 7))

    def test_foreign_names_are_left_alone(self):
        for name in ("Kontoauszug Jan 2026.pdf", "Kontoauszug-unbenannt.pdf",
                     "Kontoauszug-2026-11-30.pdf", "Rechnung-2026-1.pdf",
                     "Kontoauszug-2026-12zzzzzz.pdf", None):
            self.assertIsNone(self.mod.parse_statement_file_name(name), name)


class SourceRules(unittest.TestCase):
    """Deleting is a decision: the duplicates are only removed on a yes."""

    def test_delete_needs_confirmation(self):
        import pathlib
        src = (pathlib.Path(__file__).resolve().parents[2] / "utils"
               / "bank_documents.py").read_text()
        body = src[src.index("def delete_duplicate_statement_files"):]
        self.assertIn("if not cint(confirmed):", body)
        self.assertLess(body.index("if not cint(confirmed):"),
                        body.index("frappe.delete_doc("))
        self.assertIn('frappe.only_for("System Manager")', body)

    def test_take_over_never_deletes(self):
        import pathlib
        src = (pathlib.Path(__file__).resolve().parents[2] / "utils"
               / "bank_documents.py").read_text()
        body = src[src.index("def take_over_statement_files"):
                   src.index("def duplicate_statement_files")]
        self.assertNotIn("delete", body.replace("delete_duplicate", ""))


class NoSqlFunctionsInGetList(unittest.TestCase):
    """17.12.2026: the finance overview showed "Use of sub-query or function
    is restricted" on every load -- unread_counts asked get_list for count()
    and sum(case when ...), which frappe refuses for ordinary users."""

    def test_source_asks_for_plain_columns_only(self):
        import ast
        import pathlib
        src = (pathlib.Path(__file__).resolve().parents[2] / "utils"
               / "bank_documents.py").read_text()
        calls = [node for node in ast.walk(ast.parse(src))
                 if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Attribute)
                 and node.func.attr == "get_list"]
        self.assertGreaterEqual(len(calls), 3)
        for call in calls:
            for value in ast.walk(call):
                if isinstance(value, ast.Constant) and isinstance(
                        value.value, str):
                    self.assertNotRegex(
                        value.value.lower(),
                        r"\b(count|sum|coalesce|ifnull)\s*\(|\bcase\b",
                        "SQL function inside frappe.get_list")


class CountUnread(_Base):

    def test_counts_per_account(self):
        rows = [{"bank_account": "A", "read_on": None},
                {"bank_account": "A", "read_on": "2026-12-17 10:00:00"},
                {"bank_account": "B", "read_on": None},
                {"bank_account": None, "read_on": None}]
        self.assertEqual(self.mod.count_unread(rows), {
            "A": {"unread": 1, "total": 2},
            "B": {"unread": 1, "total": 1}})
