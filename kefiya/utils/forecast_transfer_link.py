# -*- coding: utf-8 -*-
# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""A draft order and its line in the forecast say the same thing.

A forecast line can point at a Kefiya Transfer (reference_doctype /
reference_name) -- the orders taken over from StarMoney came in that way.
Until 02.12.2026 the two were not connected after that: the line could be
moved to a new date and amount, the order in the outgoing payments kept its
old ones, and the user, who had changed "the order" in the forecast, saw it
unchanged where it would be sent from.

Both directions now:

- a forecast line changed by hand carries its date and amount into the order
  -- only while the order is a draft. An approved, held or sent order is the
  user's signed word to the bank; the line is changed, the order is not, and
  the user is told so.
- an order changed carries its date (and, as a draft, its total) into its
  open forecast lines, which are kefiya's own reading of it.

The draft is saved with the user's own rights and all its checks (IBAN,
amount above zero, ...): a change the order would refuse is refused for the
line as well.
"""

import frappe
from frappe import _
from frappe.utils import flt, getdate

#: Set while one direction writes the other, so the write does not echo back.
FLAG = "kefiya_forecast_transfer_sync"


def _syncing():
    return bool(getattr(frappe.flags, FLAG, False))


def _set_syncing(value):
    setattr(frappe.flags, FLAG, value)


def carry_forecast_to_draft(row):
    """After a forecast line was saved: bring its draft order along.

    :param row: the Kefiya Planned Payment document just saved
    :return: what was done -- "updated", "not_a_draft", "unchanged" or None
    """
    if _syncing():
        return None
    if row.get("reference_doctype") != "Kefiya Transfer" or not row.get("reference_name"):
        return None
    if row.get("from_bank") or row.get("status") != "Open":
        return None
    if not frappe.db.exists("Kefiya Transfer", row.reference_name):
        return None

    transfer = frappe.get_doc("Kefiya Transfer", row.reference_name)
    items = transfer.get("items") or []
    date_differs = row.get("due_date") and \
        getdate(transfer.execution_date) != getdate(row.due_date)
    amount_differs = flt(row.get("expected_amount"), 2) != flt(transfer.total_amount, 2)
    if not (date_differs or amount_differs):
        return "unchanged"

    if transfer.docstatus != 0 or transfer.status != "Draft":
        frappe.msgprint(
            _("Order {0} is no longer a draft ({1}): only this forecast line"
              " was changed, not the order.").format(
                transfer.name, _(transfer.status)),
            indicator="orange", alert=True)
        return "not_a_draft"

    if date_differs:
        transfer.execution_date = row.due_date
    if amount_differs:
        if len(items) == 1:
            items[0].amount = flt(row.expected_amount, 2)
        else:
            frappe.msgprint(
                _("Order {0} holds {1} payments: the amount cannot be put on one"
                  " of them. Change it in the order.").format(
                    transfer.name, len(items)),
                indicator="orange", alert=True)

    _set_syncing(True)
    try:
        transfer.save()  # the user's rights, the order's checks
    finally:
        _set_syncing(False)
    frappe.msgprint(_("Draft order {0} changed as well.").format(transfer.name),
                    indicator="green", alert=True)
    return "updated"


def carry_transfer_to_forecast(transfer):
    """After an order was saved: bring its open forecast lines along.

    The date always; the amount only for a draft -- an approved order's
    amount does not change, and its line keeps what the user set.

    :param transfer: the Kefiya Transfer document just saved
    :return: number of forecast lines changed
    """
    if _syncing():
        return 0
    lines = frappe.get_all(
        "Kefiya Planned Payment",
        filters={"reference_doctype": "Kefiya Transfer",
                 "reference_name": transfer.name,
                 "from_bank": 0, "status": "Open"},
        pluck="name")
    changed = 0
    for name in lines:
        line = frappe.get_doc("Kefiya Planned Payment", name)
        touched = False
        if transfer.get("execution_date") and \
                getdate(line.due_date) != getdate(transfer.execution_date):
            line.due_date = transfer.execution_date
            touched = True
        if transfer.docstatus == 0 and len(lines) == 1 and \
                flt(line.expected_amount, 2) != flt(transfer.total_amount, 2):
            line.expected_amount = flt(transfer.total_amount, 2)
            touched = True
        if touched:
            _set_syncing(True)
            try:
                # kefiya's own reading of the order, kept in step with it
                line.save(ignore_permissions=True)
            finally:
                _set_syncing(False)
            changed += 1
    return changed
