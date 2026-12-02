# -*- coding: utf-8 -*-
# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""The standing orders the bank holds, kept as Kefiya Standing Order.

A standing order is either kept here (execution_mode System: kefiya places
each transfer) or held by the bank (execution_mode Bank: the bank executes
it). Until now the second kind existed here only if somebody typed it in, or
if the pattern detection guessed it from past bookings. The bank's own list
(HKCDB) is the better source, so after every successful read:

  * an order already on file -- same bank identifier, or same account, IBAN,
    amount, day and remittance text (bank_held_orders.same_order) -- is
    marked as reported (bank_seen_on, bank_task_id); copies of it filed
    earlier are not reported again and end below;
    a detection proposal the bank confirms becomes active;
  * an order not on file is created, active, execution_mode Bank,
    detected_by "bank";
  * an order the bank reported before and no longer lists is ended.

One case is not resolved here: the bank holding an order we also execute
ourselves. That pays twice. It is reported in the Error Log and nothing is
changed -- which of the two goes is a person's decision.

Nothing here talks to the bank or moves money. The bank executes its orders
whether or not they are on file; these records only make them visible and
put them into the forecast.
"""

import frappe
from frappe.utils import nowdate

from kefiya.utils import bank_held_orders

DOCTYPE = "Kefiya Standing Order"
LOG_TITLE = "Kefiya: standing order kept here AND at the bank"


def bank_seen_dates(names):
    """{name: bank_seen_on} for the given orders, read with SQL.

    Not through get_all or get_list: both drop every requested field whose
    name contains "_seen" -- silently, without an error, the row simply comes
    back without it (measured 02.12.2026 on the instance). For sync() below
    that meant: no order on file ever had a bank_seen_on, so the loop that
    ends an order the bank no longer reports skipped every one of them. The
    copies a bank files under a new identifier on each read stayed active
    and the forecast counted one payment two and three times.
    """
    names = sorted({n for n in names or () if n})
    if not names:
        return {}
    rows = frappe.db.sql(
        "select name, bank_seen_on from `tab{0}` where name in %(names)s"
        .format(DOCTYPE), {"names": tuple(names)}, as_dict=True)
    return {r["name"]: r["bank_seen_on"] for r in rows}


def sync(kefiya_login, rows):
    """Bring the bank's standing orders for one login onto file.

    :param rows: what standing_orders.fetch_standing_orders() returned
    :return: {"created", "confirmed", "ended", "skipped": {reason: n},
              "conflicts": [...]}
    """
    bank_account, company = frappe.db.get_value(
        "Kefiya Login", kefiya_login, ["bank_account", "company"]) \
        or (None, None)
    if not bank_account:
        return {"created": 0, "confirmed": 0, "ended": 0, "skipped": {},
                "conflicts": []}
    company = frappe.db.get_value("Bank Account", bank_account,
                                  "company") or company
    today = nowdate()

    on_file = [dict(r) for r in frappe.get_all(
        DOCTYPE,
        filters={"bank_account": bank_account,
                 "status": ("not in", ["Ended", "Rejected"])},
        fields=["name", "status", "execution_mode", "amount",
                "counterparty_iban", "day_of_month", "bank_task_id",
                "purpose"],
        limit_page_length=0)]
    seen_on = bank_seen_dates([o["name"] for o in on_file])
    for order in on_file:
        order["bank_seen_on"] = seen_on.get(order["name"])

    out = {"created": 0, "confirmed": 0, "ended": 0, "skipped": {},
           "conflicts": []}
    seen = set()
    for row in rows or []:
        values, why = bank_held_orders.standing_order_values(row)
        if values is None:
            out["skipped"][why] = out["skipped"].get(why, 0) + 1
            continue

        order = bank_held_orders.pick_on_file(values, on_file, seen)
        if order:
            seen.add(order["name"])
            if order["execution_mode"] != "Bank":
                out["conflicts"].append(order["name"])
                continue
            update = {"bank_seen_on": today}
            if values.get("bank_task_id"):
                update["bank_task_id"] = values["bank_task_id"]
            doc = frappe.get_doc(DOCTYPE, order["name"])
            doc.update(update)
            if doc.status == "Proposed":
                # The pattern detection guessed it; the bank confirms it.
                doc.status = "Active"
            doc.save(ignore_permissions=True)
            out["confirmed"] += 1
            continue

        doc = frappe.get_doc(dict(
            values,
            doctype=DOCTYPE,
            status="Active",
            execution_mode="Bank",
            company=company,
            bank_account=bank_account,
            detected_by="bank",
            bank_seen_on=today,
        ))
        doc.insert(ignore_permissions=True)
        seen.add(doc.name)
        on_file.append({"name": doc.name, "execution_mode": "Bank",
                        "status": "Active", "amount": values["amount"],
                        "counterparty_iban": values["counterparty_iban"],
                        "day_of_month": values["day_of_month"],
                        "bank_task_id": values.get("bank_task_id"),
                        "bank_seen_on": today,
                        "purpose": values.get("purpose")})
        out["created"] += 1

    # Reported before, not any more: the order was deleted at the bank.
    for order in on_file:
        if order["name"] in seen or order["execution_mode"] != "Bank":
            continue
        if not order.get("bank_seen_on") or order["status"] != "Active":
            continue
        doc = frappe.get_doc(DOCTYPE, order["name"])
        doc.status = "Ended"
        doc.save(ignore_permissions=True)
        out["ended"] += 1

    if out["conflicts"]:
        frappe.log_error(
            title=LOG_TITLE,
            message=(
                "The bank holds a standing order that is also executed"
                " here (execution_mode System). Unless one of them is"
                " stopped, the payment is made twice.\n\nLogin: {0}\n"
                "Orders: {1}").format(kefiya_login,
                                      ", ".join(out["conflicts"])))
    return out
