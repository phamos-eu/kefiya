# -*- coding: utf-8 -*-
# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""Placing the parts of a split order -- once, for every split dialog.

Two dialogs split an order: limit_way_out (parts over days and accounts,
within the bank's limit) and funds_way_out (parts the account carries).
Each had its own copy of the same steps -- may this order be split, cancel
an approved one and enter it again, write one draft per part -- and its own
way of naming the parts in the purpose. They are here once (review of
18.12.2026); the dialogs only check their own table and say which part goes
where.

What is fixed for every part:

* the payment itself: recipient, IBAN and purpose stay; the purpose says
  which part it is (partial_payment_plan.part_purpose: "(Teil 2/3)");
* the first part stays on the original document, so its name and history
  survive -- or, for an approved order, on the draft that replaces it;
* an approved order is cancelled and entered again only after the person
  confirmed exactly that: the amount is what the approval was about;
* every part is a draft, approved and sent like any order, each with its
  own TAN.

Every part has two days (18.12.2026): the day it is handed to the bank --
the one the bank's limit counts -- and the day the bank executes it. Equal,
the part waits here and goes out as an ordinary transfer on that day.
Executed later, it is a dated order the bank holds; handed over later than
today, it waits here until then (hand_over_on; limit_split_plan.timing).
That one table covers paying in instalments and paying the whole amount on
one date.
"""

import frappe
from frappe import _
from frappe.utils import cint

#: States in which an order is with the bank and nothing about it can change.
WITH_THE_BANK = ("Sent", "Scheduled at Bank")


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


def load(transfer_name):
    """The order to split, with the right to change it, or an error.

    A draft is anybody's who may edit it; an approved order needs the right
    to send it.

    :return: (doc, error message or None)
    """
    doc = frappe.get_doc("Kefiya Transfer", transfer_name)
    frappe.has_permission("Kefiya Transfer",
                          ptype="submit" if doc.docstatus == 1 else "write",
                          doc=doc, throw=True)
    return doc, splittable(doc)


def unconfirmed(doc, reopen):
    """The refusal for an approved order nobody confirmed reopening."""
    if doc.docstatus == 1 and not cint(reopen):
        return _(
            "{0} is approved. It has to be cancelled and entered again to be"
            " split -- confirm that first.").format(doc.name)
    return None


def _reopened(doc):
    """The draft the first part goes on: the order itself, or -- for an
    approved one, which the caller had confirmed -- a draft copy of it after
    the order was cancelled.

    :return: (draft, name of the cancelled order or None)
    """
    if doc.docstatus != 1:
        return doc, None
    frappe.has_permission("Kefiya Transfer", ptype="cancel", doc=doc,
                          throw=True)
    original = doc.name
    doc.cancel()
    first = frappe.copy_doc(doc)
    # copy_doc keeps the docstatus of what it copies -- 2 by now.
    first.docstatus = 0
    first.amended_from = original
    first.status = "Draft"
    return first, original


def place(doc, parts, note):
    """Write one draft per part. Checked by the caller; all or nothing.

    :param parts: [(handed_over, kefiya_login, amount, executed)] dates,
        in the order the parts are numbered (see limit_split_plan.timing)
    :param note: the comment on the first part when an approved order was
        entered again, with {0} for its name and {1} for the number of parts
    :return: {"status": "ok", "documents": [names], "cancelled": name|None}
    """
    from frappe.utils import getdate, nowdate

    from kefiya.utils import limit_split_plan as plan
    from kefiya.utils.partial_payment_plan import part_purpose
    from kefiya.utils.transfer_limit import _clean_row

    first, original = _reopened(doc)
    row = _clean_row(doc.items[0].as_dict())
    count = len(parts)
    names = []
    today = getdate(nowdate())
    for index, (day, login, amount, executed) in enumerate(parts, start=1):
        target = first if index == 1 else frappe.new_doc("Kefiya Transfer")
        if index > 1:
            target.company = doc.company
            target.instant_payment = doc.instant_payment
            target.standing_order = doc.standing_order
        target.kefiya_login = login
        target.update(plan.timing(getdate(day), getdate(executed), today))
        if not target.manage_due_date:
            # The bank holds it: an instant payment cannot be held.
            target.instant_payment = 0
        target.items = []
        target.append("items", dict(
            row, amount=amount,
            purpose=part_purpose(row.get("purpose"), index, count)))
        if target.is_new():
            target.insert()
        else:
            target.save()
        names.append(target.name)

    if original:
        frappe.get_doc("Kefiya Transfer", names[0]).add_comment(
            "Info", note.format(original, count))
    return {"status": "ok", "documents": names, "cancelled": original}


@frappe.whitelist()
def into_single_orders(transfer_name: str, reopen: int | str = 0):
    """One order per payment, out of a collective order.

    Asked for on 18.12.2026: a collective order reaches the bank -- and the
    statement -- as one booking over the total, and the bookkeeping cannot
    tell what it is. Each payment becomes an order of its own, with its own
    recipient, amount and purpose; account, dates and the way it is kept stay
    as they were. The first payment stays on the order itself, so its name
    and history survive. An approved order is cancelled and entered again as
    drafts -- only when ``reopen`` is set, after the person confirmed it.

    :return: {"status": "ok", "documents": [names], "cancelled"} or an
        error dict
    """
    from kefiya.utils.transfer_limit import _clean_row

    doc = frappe.get_doc("Kefiya Transfer", transfer_name)
    frappe.has_permission("Kefiya Transfer",
                          ptype="submit" if doc.docstatus == 1 else "write",
                          doc=doc, throw=True)
    if doc.docstatus == 2:
        return {"status": "error",
                "message": _("{0} is cancelled.").format(doc.name)}
    if doc.status in WITH_THE_BANK:
        return {"status": "error", "message": _(
            "{0} has gone to the bank already.").format(doc.name)}
    if len(doc.items or []) < 2:
        return {"status": "error", "message": _(
            "{0} has only one payment.").format(doc.name)}
    error = unconfirmed(doc, reopen)
    if error:
        return {"status": "error", "message": error}

    rows = [_clean_row(item.as_dict()) for item in doc.items]
    first, original = _reopened(doc)
    names = []
    for index, row in enumerate(rows):
        target = first if index == 0 else frappe.new_doc("Kefiya Transfer")
        if index:
            for field in ("company", "kefiya_login", "execution_date",
                          "manage_due_date", "hand_over_on",
                          "instant_payment", "standing_order"):
                target.set(field, first.get(field))
        target.items = []
        target.append("items", row)
        if target.is_new():
            target.insert()
        else:
            target.save()
        names.append(target.name)

    frappe.get_doc("Kefiya Transfer", names[0]).add_comment(
        "Info", _("Split into single orders, one per payment: {0}.").format(
            ", ".join(names)))
    if original:
        frappe.get_doc("Kefiya Transfer", names[0]).add_comment(
            "Info", _("Entered again from {0}.").format(original))
    return {"status": "ok", "documents": names, "cancelled": original}
