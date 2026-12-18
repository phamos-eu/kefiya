# -*- coding: utf-8 -*-
# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""Splitting an order into parts -- the one table for it.

"Vom Banklimit (3.000,00) sind für den 18.11.2026 noch 2.347,48 frei, die
Auswahl umfasst 3.576,00" was the whole answer: the person who pressed send
had to work out parts, days and accounts by themselves and enter them by
hand. The refusal now comes with a table they can edit:

* **Proposals.** On the order's own account, day by day: what is left
  today, then the full limit on each following day -- calendar days, the
  bank takes orders on a Saturday too. And, where the same company has
  other accounts with a known limit, across accounts: today on every
  account with room, only then the next day.
* **Two days per part** (18.12.2026, which replaced "Pay in parts" and the
  second split in the funds dialog): the day it is handed to the bank, which
  the limit counts, and the day the bank executes it, the order's planned
  date unless changed. Executed on the day it is handed over, the parts
  arrive one by one; all executed on the planned date, the whole amount
  arrives then (limit_split_plan.timing).
* **Editable.** Both days, account and amount of every row can be changed,
  rows added or dropped. The server checks the table again -- the browser's
  arithmetic is a wish, not a permission: the parts add up to the order to
  the cent, nothing handed over before today or executed before it is
  handed over, every other account belongs to the same company and has a
  known limit, and no account goes over its limit on any day, counting what
  has already been sent on that day. The order's own account can be used
  without a known limit -- the split is then not held to one.
* **Approved orders too.** The amount is what an approval was about, so an
  approved order is cancelled and entered again as a draft -- only after
  the person confirmed exactly that. Every part is a draft afterwards,
  approved and sent like any order, each with its own TAN.

A dated order the bank holds counts against the limit of the day it is
SENT (transfer_limit.limit_day), so handing all parts to the bank today
would hit today's limit with every one of them. A part handed over later
waits here until its day (hand_over_on).

The rules themselves are in limit_split_plan, without frappe.
"""

import json

import frappe
from frappe import _
from frappe.utils import nowdate

from kefiya.utils import limit_split_plan as plan
from kefiya.utils import order_split
# Called by its own name, so the permission check in it is seen as this
# module's own (test_whitelisted_endpoints follows plain calls only).
from kefiya.utils.order_split import load


def _accounts(doc):
    """The order's own account first, then every other account of the same
    company with a known limit -- never the recipient's own account."""
    from kefiya.kefiya.doctype.kefiya_transfer.kefiya_transfer import (
        normalize_iban,
    )
    from kefiya.utils.transfer_limit import _limit_of, _paying_iban

    recipient = normalize_iban(doc.items[0].recipient_iban or "")
    out = []
    for login in frappe.get_all("Kefiya Login",
                                fields=["name", "bank_account"],
                                order_by="name", limit_page_length=500):
        if not login.bank_account:
            continue
        if frappe.db.get_value("Bank Account", login.bank_account,
                               "company") != doc.company:
            continue
        own = login.name == doc.kefiya_login
        if not own and _paying_iban(login.name) == recipient:
            continue
        limit = _limit_of(login.name)
        if not limit and not own:
            continue
        out.append({"kefiya_login": login.name,
                    "bank_account": login.bank_account,
                    "own": own,
                    "limit": limit[0] if limit else None,
                    "limit_type": limit[1] if limit else None})
    out.sort(key=lambda a: (not a["own"], a["kefiya_login"]))
    return out


#: Room on an account whose limit nobody knows: the split is not held to
#: one. The send still checks what it can (transfer_limit.check_batch says
#: "no limit known" and lets it through, funds_check judges the balance).
NO_LIMIT_KNOWN = 10 ** 12


def _room(doc):
    """room_on(login, day, planned): the bank's limit where it is known."""
    from kefiya.utils.transfer_limit import _limit_of, _room_function

    limited = _room_function(exclude=[doc.name])
    known = {}

    def room_on(login, day, planned):
        if login not in known:
            known[login] = bool(_limit_of(login))
        if not known[login]:
            return NO_LIMIT_KNOWN
        return limited(login, day, planned)

    return room_on


def _rows(parts, planned):
    """Proposal rows. Executed on the planned date, or on the day handed
    over where that is later -- a part is never executed before."""
    return [{"date": str(day), "kefiya_login": login, "amount": amount,
             "execution_date": str(max(day, planned))}
            for day, login, amount in parts]


@frappe.whitelist()
def options(transfer_name: str):
    """Proposals and the room per account and day -- nothing is changed."""
    doc, error = load(transfer_name)
    if error:
        return {"status": "error", "message": error}

    accounts = _accounts(doc)
    usable = [a["kefiya_login"] for a in accounts]
    room_on = _room(doc)
    today = plan.as_date(nowdate())
    # The day the order is planned for is the default execution date of
    # every part; the parts are handed over from today on -- calendar days,
    # the bank takes orders on a Saturday too.
    planned = max(today, plan.as_date(doc.execution_date) or today)
    days = plan.days_from(today, plan.MAX_DAYS)
    total = float(doc.total_amount or 0)

    proposals = []
    own, rest = plan.fill(total, [doc.kefiya_login], days, room_on)
    if rest <= plan.CENT and len(own) > 1:
        proposals.append({"key": "days",
                          "label": _("Own account, day by day"),
                          "parts": _rows(own, planned)})
    if len(usable) > 1:
        spread, rest = plan.fill(total, usable, days, room_on)
        if rest <= plan.CENT and len(spread) > 1 \
                and _rows(spread, planned) != _rows(own, planned):
            proposals.append({"key": "accounts",
                              "label": _("Several accounts, as early as"
                                         " possible"),
                              "parts": _rows(spread, planned)})

    # What is free per account and day before anything in the table; the
    # dialog subtracts its own rows. Exact for a daily limit -- for a longer
    # window the check on applying is what counts. None: no limit known.
    room = {}
    for login in usable:
        free = {str(day): room_on(login, day, []) for day in days}
        room[login] = {day: (None if free[day] >= NO_LIMIT_KNOWN
                             else plan.cents_down(free[day]))
                       for day in free}

    return {"status": "ok", "name": doc.name, "total": total,
            "approved": doc.docstatus == 1, "accounts": accounts,
            "proposals": proposals, "room": room, "today": str(today),
            "planned": str(planned),
            "recipient": doc.items[0].recipient_name}


@frappe.whitelist()
def apply(transfer_name: str, parts: str | list, reopen: int | str = 0):
    """Place the parts as the person left them in the table.

    All or nothing: everything is checked before anything is written, and an
    error while writing rolls the whole request back.

    :param reopen: an approved order is cancelled and entered again as a
        draft only when this is set -- after the person confirmed it.
    """
    doc, error = load(transfer_name)
    error = error or order_split.unconfirmed(doc, reopen)
    if error:
        return {"status": "error", "message": error}

    if isinstance(parts, str):
        parts = json.loads(parts)
    allowed = [a["kefiya_login"] for a in _accounts(doc)]
    problem, detail, clean = plan.check_table(
        parts, doc.total_amount, nowdate(), allowed, _room(doc))
    if problem:
        return {"status": "error", "message": _problem_text(
            problem, detail, doc.total_amount)}

    # Numbered by the day they are handed over, then by account.
    ordered = sorted(clean, key=lambda p: (str(p[0]), p[1]))
    return order_split.place(
        doc, ordered,
        _("Entered again from {0} to be paid in {1} parts within the bank's"
          " limit."))


def _problem_text(problem, detail, total):
    if problem == "limit":
        day, login, room = detail
        return _("On {0}, {1} has only {2} left within its limit.").format(
            frappe.utils.formatdate(day), login,
            frappe.utils.fmt_money(room))
    if problem == "account":
        return _("{0} cannot pay this order: it belongs to another company,"
                 " has no known limit, or is the recipient.").format(detail)
    return {
        "amount": _("Every part needs an amount above zero."),
        "date": _("No part can be handed to the bank before today."),
        "execution": _("No part can be executed before it is handed to the"
                       " bank."),
        "count": _("Split into at least two parts."),
        "sum": _("The parts must add up to {0}.").format(
            frappe.utils.fmt_money(total)),
    }[problem]
