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
have opened. An order that fits can still be split, in the same table.
"""

import frappe
from frappe import _
from frappe.utils import cint, flt, getdate, nowdate

from kefiya.utils.order_split import load


def counts_on(doc, today):
    """The day this order would count against the limit if sent as planned.

    An order kept here for a later day goes out on that day, a dated order
    on the day it is handed to the bank (hand_over_on); everything else --
    due now, or dated and handed over now -- counts today
    (transfer_limit.limit_day).
    """
    today = getdate(today)
    hand_over = doc.get("hand_over_on")
    if hand_over and getdate(hand_over) > today:
        # A dated order waiting here to be handed over on that day.
        return getdate(hand_over)
    day = getdate(doc.execution_date) if doc.execution_date else today
    if cint(doc.manage_due_date) and day > today:
        return day
    return today


@frappe.whitelist()
def check(transfer_name: str):
    """Does this order fit the limit and the account? Nothing is changed.

    :return: {"status": "ok" | "error", "over_limit"?, "over_funds"?,
        "names", "can_split", "approved", "message", ...}
    """
    from kefiya.utils import funds_check
    from kefiya.utils.client import _bank_holds_the_date
    from kefiya.utils.transfer_limit import check_batch

    doc, why = load(transfer_name)
    if why:
        return {"status": "error", "message": why, "can_split": 0,
                "names": [doc.name]}

    base = {"names": [doc.name], "can_split": 1,
            "approved": 1 if doc.docstatus == 1 else 0,
            "kefiya_login": doc.kefiya_login,
            "total": flt(doc.total_amount)}

    limit = check_batch([doc], on=counts_on(doc, nowdate()))
    if not limit["ok"]:
        return dict(base, status="error", over_limit=True,
                    limit=limit.get("limit"),
                    available=limit.get("available"),
                    message=limit["reason"] + " " + _(
                        "Split it over several days, or reduce it."))

    short = funds_check.check([doc], _bank_holds_the_date(doc))
    if short:
        # funds_check answers with names, can_split and approved itself.
        return short

    return dict(base, status="ok",
                message=_("{0} fits the bank's limit and the account. It can"
                          " be split all the same.").format(doc.name))
