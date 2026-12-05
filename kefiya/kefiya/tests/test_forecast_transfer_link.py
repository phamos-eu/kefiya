# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""A draft order and its forecast line say the same thing (02.12.2026).

The forecast line was moved to a new date and amount; the order in the
outgoing payments kept its old ones. The module is run here against a small
stand-in for frappe -- both directions, the guard against echoing, and the
rule that only a draft follows its line.
"""

import datetime
import importlib
import sys
import types
import unittest

from kefiya.kefiya.tests.module_isolation import isolate_modules


class _Doc:
    """Attribute and .get access, like a Frappe document."""

    def __init__(self, **fields):
        self.__dict__.update(fields)

    def get(self, name, default=None):
        return self.__dict__.get(name, default)


class _Store:
    def __init__(self):
        self.docs = {}
        self.saved = []
        self.messages = []


def _fake_frappe(store):
    frappe = types.ModuleType("frappe")
    frappe.flags = types.SimpleNamespace()
    frappe._ = lambda s: s
    frappe.msgprint = lambda msg, **kw: store.messages.append(msg)
    frappe.db = types.SimpleNamespace(
        exists=lambda doctype, name: (doctype, name) in store.docs)

    def get_doc(doctype, name):
        return store.docs[(doctype, name)]

    def get_all(doctype, filters=None, pluck=None):
        out = []
        for (dt, name), doc in store.docs.items():
            if dt != doctype:
                continue
            if all(doc.get(k) == v for k, v in (filters or {}).items()):
                out.append(name)
        return out

    frappe.get_doc = get_doc
    frappe.get_all = get_all

    utils = types.ModuleType("frappe.utils")
    utils.flt = lambda v, p=None: round(float(v or 0), p if p is not None else 9)
    utils.getdate = lambda v: v if isinstance(v, datetime.date) else \
        datetime.date.fromisoformat(str(v))
    frappe.utils = utils
    return frappe, utils


def _transfer(store, name, status="Draft", docstatus=0, date="2026-10-30",
              amounts=(62650.0,)):
    doc = _Doc(doctype="Kefiya Transfer", name=name, status=status,
               docstatus=docstatus, execution_date=date,
               items=[_Doc(amount=a) for a in amounts],
               total_amount=sum(amounts))

    def save(**kw):
        doc.total_amount = sum(i.amount for i in doc.items)
        store.saved.append(("Kefiya Transfer", name))
        if store.on_transfer_save:
            store.on_transfer_save(doc)

    doc.save = save
    store.docs[("Kefiya Transfer", name)] = doc
    return doc


def _line(store, name, transfer, date, amount, status="Open", from_bank=0):
    doc = _Doc(doctype="Kefiya Planned Payment", name=name,
               reference_doctype="Kefiya Transfer", reference_name=transfer,
               due_date=date, expected_amount=amount, status=status,
               from_bank=from_bank)

    def save(**kw):
        store.saved.append(("Kefiya Planned Payment", name))
        if store.on_line_save:
            store.on_line_save(doc)

    doc.save = save
    store.docs[("Kefiya Planned Payment", name)] = doc
    return doc


class _Base(unittest.TestCase):

    def setUp(self):
        isolate_modules(self)
        self.store = _Store()
        self.store.on_transfer_save = None
        self.store.on_line_save = None
        frappe, utils = _fake_frappe(self.store)
        self._saved_modules = {k: sys.modules.get(k) for k in ("frappe", "frappe.utils")}
        sys.modules["frappe"] = frappe
        sys.modules["frappe.utils"] = utils
        sys.modules.pop("kefiya.utils.forecast_transfer_link", None)
        self.link = importlib.import_module("kefiya.utils.forecast_transfer_link")
        # both hooks wired, as the controllers wire them
        self.store.on_transfer_save = self.link.carry_transfer_to_forecast
        self.store.on_line_save = self.link.carry_forecast_to_draft

    def tearDown(self):
        for k, v in self._saved_modules.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
        sys.modules.pop("kefiya.utils.forecast_transfer_link", None)


class TestTheLineMovesTheDraft(_Base):

    def test_date_and_amount_go_into_the_draft(self):
        t = _transfer(self.store, "TRF-1")
        line = _line(self.store, "KTR-1", "TRF-1", "2027-01-31", 52650.0)
        self.assertEqual(self.link.carry_forecast_to_draft(line), "updated")
        self.assertEqual(t.execution_date, "2027-01-31")
        self.assertEqual(t.items[0].amount, 52650.0)

    def test_an_approved_order_is_not_touched(self):
        t = _transfer(self.store, "TRF-2", status="Approved", docstatus=1)
        line = _line(self.store, "KTR-2", "TRF-2", "2027-01-31", 52650.0)
        self.assertEqual(self.link.carry_forecast_to_draft(line), "not_a_draft")
        self.assertEqual(t.items[0].amount, 62650.0)
        self.assertNotIn(("Kefiya Transfer", "TRF-2"), self.store.saved)
        self.assertTrue(self.store.messages)

    def test_several_payments_keep_their_amounts(self):
        t = _transfer(self.store, "TRF-3", amounts=(100.0, 200.0))
        line = _line(self.store, "KTR-3", "TRF-3", "2027-01-31", 250.0)
        self.link.carry_forecast_to_draft(line)
        self.assertEqual([i.amount for i in t.items], [100.0, 200.0])
        self.assertEqual(t.execution_date, "2027-01-31")

    def test_nothing_to_carry_saves_nothing(self):
        _transfer(self.store, "TRF-4")
        line = _line(self.store, "KTR-4", "TRF-4", "2026-10-30", 62650.0)
        self.assertEqual(self.link.carry_forecast_to_draft(line), "unchanged")
        self.assertEqual(self.store.saved, [])

    def test_a_bank_line_is_not_ours_to_carry(self):
        t = _transfer(self.store, "TRF-5")
        line = _line(self.store, "KTR-5", "TRF-5", "2027-01-31", 1.0, from_bank=1)
        self.assertIsNone(self.link.carry_forecast_to_draft(line))
        self.assertEqual(t.items[0].amount, 62650.0)


class TestTheDraftMovesTheLine(_Base):

    def test_the_line_follows_the_draft(self):
        t = _transfer(self.store, "TRF-6", date="2027-02-28", amounts=(40000.0,))
        line = _line(self.store, "KTR-6", "TRF-6", "2026-10-30", 62650.0)
        self.assertEqual(self.link.carry_transfer_to_forecast(t), 1)
        self.assertEqual(line.due_date, "2027-02-28")
        self.assertEqual(line.expected_amount, 40000.0)

    def test_an_approved_order_moves_only_the_date(self):
        t = _transfer(self.store, "TRF-7", status="Approved", docstatus=1,
                      date="2027-03-31", amounts=(40000.0,))
        line = _line(self.store, "KTR-7", "TRF-7", "2026-10-30", 52650.0)
        self.link.carry_transfer_to_forecast(t)
        self.assertEqual(line.due_date, "2027-03-31")
        self.assertEqual(line.expected_amount, 52650.0)


class TestNoEcho(_Base):

    def test_one_change_saves_each_side_once(self):
        """The draft's save calls back into the line, and the line's into the
        draft: the flag must end it after one round."""
        _transfer(self.store, "TRF-8")
        line = _line(self.store, "KTR-8", "TRF-8", "2027-01-31", 52650.0)
        self.link.carry_forecast_to_draft(line)
        self.assertEqual(self.store.saved, [("Kefiya Transfer", "TRF-8")])
        self.assertFalse(getattr(sys.modules["frappe"].flags, self.link.FLAG))


class TestTheControllersCallIt(unittest.TestCase):

    def _read(self, *parts):
        import os
        root = os.path.join(os.path.dirname(__file__), "..")
        with open(os.path.join(root, *parts), encoding="utf-8") as handle:
            return handle.read()

    def test_the_line_calls_it_after_saving(self):
        src = self._read("doctype", "kefiya_planned_payment", "kefiya_planned_payment.py")
        self.assertIn("forecast_transfer_link.carry_forecast_to_draft(self)",
                      src.split("def on_update(self):")[1])

    def test_the_order_calls_it_as_draft_and_when_approved(self):
        src = self._read("doctype", "kefiya_transfer", "kefiya_transfer.py")
        self.assertIn("forecast_transfer_link.carry_transfer_to_forecast(self)",
                      src.split("def on_update(self):")[1].split("def before_submit")[0])
        self.assertIn("forecast_transfer_link.carry_transfer_to_forecast(self)",
                      src.split("def on_update_after_submit(self):")[1].split("def set_hold")[0])


if __name__ == "__main__":
    unittest.main()
