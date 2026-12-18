# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""Splitting is offered before an order is sent, not only after a refusal.

Asked on 18.12.2026: the split over days and accounts appeared only once a
send had been refused for the bank's limit, and only on the outgoing page.
Now the list, the details and the form offer it for a draft and for an
approved order, checked first against the same two rules the send applies:
the bank's limit and what the account carries, overdraft included.
"""

import datetime
import os
import unittest

from kefiya.utils import funds_check

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(os.path.dirname(HERE))


def _read(*parts):
    with open(os.path.join(APP, *parts), encoding="utf-8") as handle:
        return handle.read()


class TestTheOverdraftIsKept(unittest.TestCase):
    """A 0 or nothing from the bank must not wipe a Dispo entered by hand."""

    def test_a_stated_line_wins(self):
        self.assertEqual(funds_check.reported_credit_line(25000, 100, None),
                         25000.0)

    def test_zero_and_nothing_keep_the_stored_one(self):
        self.assertIsNone(funds_check.reported_credit_line(0, 100, None))
        self.assertIsNone(funds_check.reported_credit_line(None, 100, None))
        self.assertIsNone(funds_check.reported_credit_line(0, 100, 100))

    def test_the_line_is_read_off_what_is_available(self):
        self.assertEqual(
            funds_check.reported_credit_line(None, 1200.00, 6200.00),
            5000.0)
        # Reserved more than the line: nothing above the balance, nothing said.
        self.assertIsNone(funds_check.reported_credit_line(None, 500, 400))

    def test_the_fetch_uses_the_rule(self):
        source = _read("utils", "fetch_persistence.py")
        self.assertIn("funds_check.reported_credit_line(", source)
        self.assertIn('row.get("available_amount"))', source)

    def test_the_overdraft_counts_in_the_check(self):
        now = datetime.datetime(2026, 12, 18, 12, 0)
        got = funds_check.verdict(5800.00, 1200.00, 5000, now, now)
        self.assertTrue(got["ok"])
        self.assertAlmostEqual(got["available"], 6200.00, places=2)


class TestTheCheckBeforeSending(unittest.TestCase):

    def test_same_two_checks_as_the_send(self):
        source = _read("utils", "split_check.py")
        self.assertIn("check_batch([doc], on=counts_on(doc, nowdate()))",
                      source)
        self.assertIn("funds_check.check([doc], _bank_holds_the_date(doc))",
                      source)
        self.assertIn("load(transfer_name)", source)
        split = _read("utils", "order_split.py")
        self.assertIn('ptype="submit" if doc.docstatus == 1 else "write"',
                      split)

    def test_an_order_kept_for_later_counts_on_its_day(self):
        import types
        import sys

        # split_check imports frappe at the top; counts_on needs none of it.
        fake = types.ModuleType("frappe")
        fake._ = lambda s: s
        fake.whitelist = lambda *a, **k: (lambda f: f)
        utils = types.ModuleType("frappe.utils")
        utils.cint = lambda v: int(v or 0)
        utils.flt = lambda v: float(v or 0)
        utils.getdate = lambda v: (v if isinstance(v, datetime.date)
                                   else datetime.date.fromisoformat(str(v)))
        utils.nowdate = lambda: "2026-12-18"
        fake.utils = utils
        saved = {k: sys.modules.get(k) for k in ("frappe", "frappe.utils")}
        sys.modules["frappe"], sys.modules["frappe.utils"] = fake, utils
        try:
            # order_split as well: split_check imports it, and a copy
            # built on this stand-in must not stay behind -- its endpoint
            # would look unregistered to every later test.
            for stale in ("kefiya.utils.split_check",
                          "kefiya.utils.order_split"):
                sys.modules.pop(stale, None)
            from kefiya.utils import split_check

            class Doc(object):
                def __init__(self, **kw):
                    self.__dict__.update(kw)

                def get(self, key):
                    return self.__dict__.get(key)

            today = datetime.date(2026, 12, 18)
            later = Doc(execution_date="2026-12-22", manage_due_date=1)
            dated = Doc(execution_date="2026-12-22", manage_due_date=0)
            now = Doc(execution_date=None, manage_due_date=0)
            self.assertEqual(split_check.counts_on(later, today),
                             datetime.date(2026, 12, 22))
            self.assertEqual(split_check.counts_on(dated, today), today)
            self.assertEqual(split_check.counts_on(now, today), today)
            # Dated, waiting here until the day it is handed to the bank.
            handed = Doc(execution_date="2026-12-22", manage_due_date=0,
                         hand_over_on="2026-12-19")
            self.assertEqual(split_check.counts_on(handed, today),
                             datetime.date(2026, 12, 19))
        finally:
            # order_split as well: split_check imports it, and a copy
            # built on this stand-in must not stay behind -- its endpoint
            # would look unregistered to every later test.
            for stale in ("kefiya.utils.split_check",
                          "kefiya.utils.order_split"):
                sys.modules.pop(stale, None)
            for key, value in saved.items():
                if value is None:
                    sys.modules.pop(key, None)
                else:
                    sys.modules[key] = value


class TestEveryPlaceOffersIt(unittest.TestCase):

    def test_the_list(self):
        source = _read("public", "js", "controllers", "payment_outbox.js")
        self.assertIn("kefiya.offer_split(b.getAttribute(\"data-split\")",
                      source)
        self.assertIn("kefiya.outbox_funds_line(view.funds[", source)
        self.assertIn("view.funds = m.funds || {};", source)

    def test_the_details_and_the_form(self):
        details = _read("public", "js", "controllers", "transfer_details.js")
        self.assertIn("kefiya.offer_split(row.name", details)
        form = _read("kefiya", "doctype", "kefiya_transfer",
                     "kefiya_transfer.js")
        self.assertIn("kefiya.offer_split(frm.doc.name", form)

    def test_the_bundle_carries_it(self):
        bundle = _read("public", "js", "kefiya.bundle.js")
        self.assertIn('import "./controllers/split_offer";', bundle)

    def test_list_and_send_read_the_account_from_one_place(self):
        """Review of 18.12.2026: the list showed "available" for a balance
        the send refused as too old. Both read funds_check.standing now."""
        outbox = _read("utils", "outbox.py")
        self.assertIn("funds_check.standing(login)", outbox)
        self.assertNotIn("custom_account_balance", outbox)
        check = _read("utils", "funds_check.py").split("def check(")[1]
        self.assertIn("standing(login, exclude=", check)

    def test_the_most_one_transfer_can_be(self):
        """18.12.2026: the paying account shows the most a transfer can be
        -- the smaller of what the account carries and what the bank's
        limit leaves today -- and the figures behind it in the tooltip."""
        outbox = _read("utils", "outbox.py")
        today = outbox.split("def _limit_today(")[1].split("\ndef ")[0]
        self.assertIn('"max": min(left, room)', today)
        self.assertIn('"max": left}', today)   # no limit known
        self.assertIn("_room_function(exclude=[])(login, nowdate(), [])",
                      today)
        row = _read("public", "js", "controllers", "outbox_row.js")
        self.assertIn('__("at most {0}", [money(most)])', row)
        self.assertIn('"left of the limit {0}"', row)

    def test_the_outbox_data_says_what_is_short(self):
        source = _read("utils", "outbox.py")
        self.assertIn('"funds": funds,', source)
        self.assertIn('row["short"] = "limit"', source)
        self.assertIn('row["short"] = "funds"', source)

    def test_an_approved_order_asks_before_it_is_reopened(self):
        dialog = _read("public", "js", "controllers", "limit_way_out.js")
        self.assertIn("if (!info.approved) { go(false); return; }", dialog)
        self.assertIn("reopen: reopen ? 1 : 0", dialog)


class TestTheFirstPartCanGoAtOnce(unittest.TestCase):
    """After a split the box said "approve and send each on its day" and
    nothing else (18.12.2026); the part due today had to be found in the
    list."""

    def test_the_box_offers_to_send_it(self):
        source = _read("public", "js", "controllers", "split_offer.js")
        self.assertIn("kefiya.split_done = function", source)
        self.assertIn("if (dueNow && opts.sendNow)", source)

    def test_the_table_reports_through_it(self):
        source = _read("public", "js", "controllers", "limit_way_out.js")
        self.assertIn("kefiya.split_done(res,", source)

    def test_the_list_sends_it_the_ordinary_way(self):
        source = _read("public", "js", "controllers", "payment_outbox.js")
        body = source.split("function sendNow(name) {")[1].split("\n\t}")[0]
        self.assertIn("view.selected[name] = true;", body)
        self.assertIn("send();", body)


class TestNotCoveredFetchesTheAccount(unittest.TestCase):
    """18.12.2026: "wenn der Kontostand fuer eine Ueberweisung nicht
    ausreicht, rufe die aktuellen Buchungen dieses Kontos ab"."""

    def test_the_dialog_fetches_that_account_only(self):
        source = _read("public", "js", "controllers", "funds_way_out.js")
        self.assertIn("if (m.over_funds) fetchAndCheck();", source)
        self.assertIn("only: [login],", source)
        self.assertIn('method: "kefiya.utils.funds_way_out.covered"', source)

    def test_the_check_again_is_the_send_s_check(self):
        source = _read("utils", "funds_way_out.py")
        body = source.split("def covered(")[1].split("@frappe.whitelist()")[0]
        self.assertIn("funds_check.check(docs, _bank_holds_the_date(docs[0]))",
                      body)
        self.assertIn('ptype="read"', body)


if __name__ == "__main__":
    unittest.main()
