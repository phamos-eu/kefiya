# -*- coding: utf-8 -*-
# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""What to do when an order is refused for want of funds.

funds_check stops a transfer the account cannot carry. A refusal alone leaves
the person who pressed send with three steps to work out by themselves; two of
them are offered right in the refusal:

* **Make it a dated transfer (Terminüberweisung).** The bank holds it until
  the day and refuses it itself if the money is not there -- which is why
  funds_check does not judge dated transfers at all. Only the date changes:
  that is the one thing an approved order may still be told
  (``allow_on_submit``), so this works on drafts and on approved orders alike.
* **Split the amount** -- in the one split table (limit_way_out), opened
  from the dialog. This module had a second one until 18.12.2026.
* **Check again** after fetching the account (``covered``).
"""

import datetime
import json

import frappe
from frappe import _


def _as_date(value):
    if isinstance(value, datetime.datetime):
        return value.date()
    if isinstance(value, datetime.date):
        return value
    try:
        return datetime.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _usable(doc):
    """Why this order cannot be changed here, or None."""
    if doc.docstatus == 2:
        return _("{0} is cancelled.").format(doc.name)
    if doc.status in ("Sent", "Scheduled at Bank"):
        return _("{0} has gone to the bank already.").format(doc.name)
    return None


@frappe.whitelist()
def covered(transfer_names: str | list):
    """Does the account carry these orders now? Asked again after a fetch.

    The refusal for want of funds now fetches the account's current bookings
    and balance first (18.12.2026: "wenn der Kontostand nicht ausreicht, rufe
    die aktuellen Buchungen dieses Kontos ab") -- the balance it was judged
    against may be hours old, and an incoming payment since then is the usual
    reason the money is there after all. This answers with the same check the
    send makes, on the fresh figures. Nothing is changed.

    :return: {"ok": bool, "message", "left"}
    """
    from kefiya.utils import funds_check
    from kefiya.utils.client import _bank_holds_the_date

    if isinstance(transfer_names, str):
        transfer_names = json.loads(transfer_names)
    docs = []
    for name in [n for n in (transfer_names or []) if n]:
        doc = frappe.get_doc("Kefiya Transfer", name)
        frappe.has_permission("Kefiya Transfer", ptype="read", doc=doc,
                              throw=True)
        docs.append(doc)
    if not docs:
        return {"ok": False, "message": _("No transfers selected.")}
    short = funds_check.check(docs, _bank_holds_the_date(docs[0]))
    if not short:
        return {"ok": True, "message": _(
            "After the fetch the account covers this order.")}
    return {"ok": False, "message": short.get("message"),
            "left": short.get("left")}


@frappe.whitelist()
def make_dated(transfer_names, execution_date):
    """Turn orders into dated transfers the bank holds until their day.

    :return: {"status": "ok", "names": [...], "date": "YYYY-MM-DD"} or an
        error dict
    """
    from frappe.utils import nowdate

    from kefiya.utils.client import _refuse_unsupported

    if isinstance(transfer_names, str):
        transfer_names = json.loads(transfer_names)
    names = [n for n in (transfer_names or []) if n]
    if not names:
        return {"status": "error", "message": _("No transfers selected.")}

    date = _as_date(execution_date)
    if date is None or date <= _as_date(nowdate()):
        return {"status": "error", "message": _(
            "A dated transfer needs a day after today.")}

    docs = []
    for name in names:
        doc = frappe.get_doc("Kefiya Transfer", name)
        # Moving the date of an approved order needs the right to send it;
        # a draft is anybody's who may edit it.
        frappe.has_permission("Kefiya Transfer",
                              ptype="submit" if doc.docstatus == 1
                              else "write", doc=doc, throw=True)
        why = _usable(doc)
        if why:
            return {"status": "error", "message": why}
        docs.append(doc)

    # Asked before anything changes: an account the bank allows no dated
    # transfers on would otherwise end with orders moved for nothing.
    unsupported = _refuse_unsupported(docs, True)
    if unsupported:
        return unsupported

    for doc in docs:
        doc.execution_date = date
        doc.manage_due_date = 0
        doc.save()
    return {"status": "ok", "names": [d.name for d in docs],
            "date": str(date)}
