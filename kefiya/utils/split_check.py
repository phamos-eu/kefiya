# -*- coding: utf-8 -*-
# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""Would this order fit -- asked before it is sent, so it can be split first.

The two ways to split an order (limit_way_out over days and accounts within
the bank's limit, funds_way_out into parts the account carries) used to open
only from the refusal of a send: the order had to be approved, sent, and
turned away before anybody was offered to split it. The same two checks the
send makes are asked here, on request, from the list and from the order:

* the bank's transfer limit (transfer_limit.check_batch), counted on the day
  the order would be sent;
* what the account carries -- balance plus overdraft, less what is already
  on its way (funds_check.check).

The answer has the shape a refused send has (over_limit / over_funds, names,
can_split, message), so the browser opens the very dialog the refusal would
have opened. An order that fits can still be split: "way" says which dialog
can plan it.
"""

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, nowdate

#: States in which an order is with the bank and nothing about it can change.
WITH_THE_BANK = ("Sent", "Scheduled at Bank")


def counts_on(doc, today):
    """The day this order would count against the limit if sent as planned.

    An order kept here for a later day goes out on that day; everything else
    -- due now, or dated and handed to the bank now -- counts today
    (transfer_limit.limit_day).
    """
    today = getdate(today)
    day = getdate(doc.execution_date) if doc.execution_date else today
    if cint(doc.manage_due_date) and day > today:
        return day
    return today


def splittable(doc):
    """Why this order cannot be split, or None."""
    if doc.docstatus == 2:
        return _("{0} is cancelled.").format(doc.name)
    if doc.status in WITH_THE_BANK:
        return _("{0} has gone to the bank already.").format(doc.name)
    if len(doc.items or []) != 1:
        return _(
            "Only an order with one payment can be split into parts here."
            " Select its payments one by one.")
    return None


@frappe.whitelist()
def check(transfer_name: str):
    """Does this order fit the limit and the account? Nothing is changed.

    :return: {"status": "ok" | "error", "way": "limit" | "funds",
        "over_limit"?, "over_funds"?, "names", "can_split", "approved",
        "message", ...}
    """
    from kefiya.utils import funds_check
    from kefiya.utils.client import _bank_holds_the_date
    from kefiya.utils.transfer_limit import _limit_of, check_batch

    doc = frappe.get_doc("Kefiya Transfer", transfer_name)
    frappe.has_permission("Kefiya Transfer",
                          ptype="submit" if doc.docstatus == 1 else "write",
                          doc=doc, throw=True)
    why = splittable(doc)
    if why:
        return {"status": "error", "message": why, "can_split": 0,
                "names": [doc.name]}

    base = {"names": [doc.name], "can_split": 1,
            "approved": 1 if doc.docstatus == 1 else 0,
            "kefiya_login": doc.kefiya_login,
            "total": flt(doc.total_amount)}

    limit = check_batch([doc], on=counts_on(doc, nowdate()))
    if not limit["ok"]:
        return dict(base, status="error", way="limit", over_limit=True,
                    limit=limit.get("limit"),
                    available=limit.get("available"),
                    message=limit["reason"] + " " + _(
                        "Split it over several days, or reduce it."))

    short = funds_check.check([doc], _bank_holds_the_date(doc))
    if short:
        return dict(base, **dict(short, way="funds", can_split=1,
                                 approved=base["approved"]))

    return dict(base, status="ok",
                way="limit" if _limit_of(doc.kefiya_login) else "funds",
                left=None,
                message=_("{0} fits the bank's limit and the account. It can"
                          " be split all the same.").format(doc.name))
