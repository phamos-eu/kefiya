# -*- coding: utf-8 -*-
# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""The outgoing-payments page, as data.

The outbox is where an order stands between "entered" and "at the bank". Three
states, and they are not the same thing:

    draft (docstatus 0)        entered, not approved yet -- still changeable
    approved (docstatus 1)     amounts and recipients are fixed
    held back (on_hold)        approved, but deliberately not going out

This used to be a Server Script stored on one site, and two things about that
were wrong rather than merely inconvenient.

The first is the reason it is being read here now: it wrote the reasons an
order is not going out as German literals -- "Zurueckgestellt", "Faellig erst
am", "Empfaengerpruefung offen". Umlauts do not survive being typed into a
script editor by whoever is nearest, and there is nothing in a stored script
that notices. Here they are English source strings, translated in
translations/de.csv, where a test reads every one of them.

The second is that a page's data source living outside the app means the page
works on that site and nowhere else, and nothing in the app's tests can see
the dependency. The same reason payee_check.known_payees() exists.

Two things also got better on the way in, both because a Server Script cannot
do them: permissions are asked with frappe.has_permission instead of reading
DocPerm rows by hand, and which accounts may pay is asked of
account_kind.transfer_sources() instead of being reimplemented.
"""

import re

import frappe
from frappe import _

from kefiya.utils.account_kind import transfer_sources


def _blocked_reason(row, today, as_if_approved=False):
    """Why this order is not going out today, in words.

    In words rather than as a flag, because "not sendable" is the answer to a
    question nobody asked: the person looking at the list wants to know what
    to DO about it, and "held back" and "due on the 3rd" call for opposite
    things.

    :param as_if_approved: answer for a draft as though it had been approved.
        The send button approves what it sends, so it has to know which drafts
        are held up ONLY by the missing approval -- and that question has to be
        answered by the same code as the other one, or the page offers a batch
        the send then refuses.
    """
    if row["docstatus"] == 0 and not as_if_approved:
        return _("Not approved yet")
    if row.get("on_hold"):
        return _("Held back")
    if row.get("status") == "Sent":
        return _("Already sent")
    if row.get("status") == "Scheduled at Bank":
        return _("With the bank until its date")
    if row.get("hand_over_on") and str(row["hand_over_on"]) > today:
        # A dated order waiting to be handed to the bank on its day.
        return _("Not due until {0}").format(
            frappe.utils.formatdate(row["hand_over_on"]))
    if (row.get("manage_due_date") and row.get("execution_date")
            and str(row["execution_date"]) > today):
        return _("Not due until {0}").format(
            frappe.utils.formatdate(row["execution_date"]))
    if row.get("vop_pending"):
        return _("Payee verification still open")
    return ""


#: Document names as they appear inside a purpose line -- BT-0001,
#: KEF-TRF-2026-00001. The same rule the detail view uses; see
#: kefiya.DOCNAME_IN_TEXT in transfer_details.js. Deliberately narrow, because
#: a looser pattern matches the recipient's own invoice numbers and goes
#: looking for documents that are not ours.
DOCNAME_IN_TEXT = r"\b[A-Z]{2,8}(?:-[A-Z0-9]{2,6})*-\d{3,}\b"


def _referenced_documents(items, own_name):
    """Document names named in the purpose lines of one order."""
    found = []
    for item in items or []:
        for hit in re.findall(DOCNAME_IN_TEXT, str(item.get("purpose") or "")):
            if hit != own_name and hit not in found:
                found.append(hit)
    return found


def _receipt_counts(names, referenced):
    """How many receipts each order has, counting the ones it does not hold.

    Nobody attaches the travel expense PDF to the transfer. It is created on
    the Business Trip and stays there, and the transfer says "Reisekosten
    BT-0001" in its purpose. So the purpose is read, and the attachments of
    what it names are counted too -- a receipt that cannot be found from the
    payment is a receipt that gets asked for twice.

    Two things this has to get right, and both are about the count agreeing
    with the dialog it points at.

    The names come out of free text, so a File is only counted when the caller
    may actually read the document it hangs on. Otherwise the column says
    "3 receipts" and the dialog -- which reads the same files through
    frappe.client.get_list, and therefore through File's permissions -- opens
    empty, and the reader is left to wonder which of the two is lying.

    And the doctype is checked, not just the name. "BT-0001" is a name, not an
    address: a File hanging on some other doctype whose document happens to be
    called that is not a receipt for this payment.

    One query for the whole page, plus one permission question per distinct
    document. Asking per row would be a request per order to show one number.

    :param referenced: {transfer name: [document names in its purpose]}
    :return: ({transfer name: count}, {document name: its doctype})
    """
    wanted = {}
    for name in names:
        for other in [name] + (referenced.get(name) or []):
            wanted.setdefault(other, []).append(name)

    if not wanted:
        return {}, {}

    counts = {name: 0 for name in names}
    doctypes = {}
    allowed = {}
    for row in frappe.get_all(
            "File", filters={"attached_to_name": ["in", list(wanted)]},
            fields=["attached_to_name", "attached_to_doctype"],
            limit_page_length=0):
        doctype = row.get("attached_to_doctype")
        target = row["attached_to_name"]
        if not doctype:
            continue

        key = (doctype, target)
        if key not in allowed:
            allowed[key] = bool(frappe.has_permission(
                doctype, ptype="read", doc=target))
        if not allowed[key]:
            continue

        doctypes.setdefault(target, doctype)
        for owner in wanted.get(target, []):
            counts[owner] = counts.get(owner, 0) + 1

    return counts, doctypes



@frappe.whitelist()
def outbox_data(q: str | None = None, show_sent: int | str = 0,
                standing_only: int | str = 0):
    """Everything the outgoing-payments page shows.

    :param q: free-text filter over recipient, IBAN, reference, amount
    :param show_sent: include orders already handed to the bank
    :param standing_only: only orders placed by a standing order
    :return: {"today", "rows", "payers", "can"}
    """
    frappe.has_permission("Kefiya Transfer", ptype="read", throw=True)

    q = (q or "").strip()
    show_sent = 1 if str(show_sent or "") in ("1", "true", "True") else 0

    filters = {"docstatus": ["<", 2]}
    if not show_sent:
        filters["status"] = ["!=", "Sent"]
    standing_only = 1 if str(standing_only or "") in ("1", "true", "True") \
        else 0
    if standing_only:
        filters["standing_order"] = ["is", "set"]

    # get_list, not get_all: somebody who may not see an order must not find
    # it again inside a total at the bottom of the page.
    rows = frappe.get_list(
        "Kefiya Transfer", filters=filters,
        fields=["name", "kefiya_login", "company", "execution_date", "status",
                "docstatus", "total_amount", "payment_count", "on_hold",
                "instant_payment", "manage_due_date", "hand_over_on",
                "bank_reference",
                "vop_pending", "owner", "modified", "creation",
                "standing_order"],
        order_by='docstatus asc, ifnull(execution_date, "2999-12-31") asc,'
                 " creation asc",
        limit_page_length=0)

    names = [r["name"] for r in rows]
    items_by = {}
    if names:
        for item in frappe.get_all(
                "Kefiya Transfer Item", parent_doctype="Kefiya Transfer",
                filters={"parenttype": "Kefiya Transfer",
                         "parent": ["in", names], "parentfield": "items"},
                fields=["parent", "recipient_name", "recipient_iban",
                        "recipient_bic", "amount", "purpose", "own_account",
                        "idx"],
                order_by="parent, idx", limit_page_length=0):
            items_by.setdefault(item["parent"], []).append({
                "recipient_name": item.get("recipient_name"),
                "recipient_iban": item.get("recipient_iban"),
                "recipient_bic": item.get("recipient_bic"),
                "amount": frappe.utils.flt(item.get("amount")),
                "purpose": item.get("purpose"),
                "own_account": item.get("own_account"),
            })

    # The paying account hangs on the access. Without it the list would show a
    # login name, and that tells nobody which account is being debited.
    accounts = {row["name"]: row for row in frappe.get_list(
        "Kefiya Login", fields=["name", "bank_account", "company"],
        limit_page_length=0)}

    # The purpose lines are read once, here, and the result is handed on. The
    # count needs them and so does every row; scanning them twice per page
    # load is a regex pass per item nobody asked for.
    referenced = {name: _referenced_documents(items_by.get(name), name)
                  for name in names}
    receipts, doctypes = _receipt_counts(names, referenced)
    today = frappe.utils.today()

    out = []
    for row in rows:
        login = accounts.get(row["kefiya_login"]) or {}
        items = items_by.get(row["name"]) or []

        if q and not _matches(q, row, login, items):
            continue

        blocked = _blocked_reason(row, today)
        # A draft the send button may approve on its way out: nothing else
        # stands in its way. Answered here rather than in the browser, so the
        # rule that offers the order and the rule that refuses it are one.
        ready = (row["docstatus"] == 0
                 and not _blocked_reason(row, today, as_if_approved=True))
        out.append({
            "name": row["name"],
            "kefiya_login": row["kefiya_login"],
            "bank_account": login.get("bank_account") or row["kefiya_login"],
            "company": row.get("company") or login.get("company"),
            "execution_date": (str(row["execution_date"])
                               if row.get("execution_date") else None),
            "manage_due_date": frappe.utils.cint(row.get("manage_due_date")),
            "hand_over_on": (str(row["hand_over_on"])
                             if row.get("hand_over_on") else None),
            "instant_payment": frappe.utils.cint(row.get("instant_payment")),
            "status": row.get("status"),
            "docstatus": row["docstatus"],
            "on_hold": frappe.utils.cint(row.get("on_hold")),
            "vop_pending": frappe.utils.cint(row.get("vop_pending")),
            "standing_order": row.get("standing_order"),
            "bank_reference": row.get("bank_reference"),
            "total_amount": frappe.utils.flt(row.get("total_amount")),
            "payment_count": (frappe.utils.cint(row.get("payment_count"))
                              or len(items)),
            "owner": row.get("owner"),
            "modified": str(row.get("modified")),
            "items": items,
            "receipts": receipts.get(row["name"], 0),
            # Name and doctype together. The name alone is not an address, and
            # a link built from a name the reader cannot resolve is a link to
            # the "could not find what you were looking for" page.
            "referenced": [{"name": n, "doctype": doctypes.get(n)}
                           for n in referenced.get(row["name"], [])],
            "blocked": blocked,
            "sendable": 1 if (row["docstatus"] == 1 and not blocked) else 0,
            "sendable_if_approved": 1 if ready else 0,
        })

    payers = transfer_sources()
    standings = _standings({r["kefiya_login"] for r in out})
    funds = _funds_for_reader(standings)
    _mark_short(out, standings, today)
    _mark_doubles(out, today)

    return {
        "today": today, "q": q, "show_sent": show_sent,
        "standing_only": standing_only, "rows": out,
        "payers": payers,
        # What each paying account still carries: balance plus overdraft,
        # less what has left since the balance was read. Only for a reader
        # who may see balances -- transfer_sources says so per account.
        "funds": funds,
        # Which way the send dialog offers first when several orders are
        # selected. It asks either way -- a collective order is ONE order at
        # the bank over the total, and that is a different payment from
        # several separate ones. This only says which answer is pre-filled.
        "send_default": (
            frappe.db.get_single_value("Kefiya Settings", "default_send_mode")
            or "One after another"),
        "can": {
            "submit": _may("submit"),
            "write": _may("write"),
            "create": _may("create"),
            "delete": _may("delete"),
        },
    }


def _standings(logins):
    """funds_check.standing for every paying account in the list, once each.

    The same figures the send is checked against -- read from one function,
    so the list cannot say "available" where the send says "no recent
    balance".
    """
    from kefiya.utils import funds_check

    return {login: funds_check.standing(login) for login in logins}


def _funds_for_reader(standings):
    """{login: figures} for the list -- only for a reader who may see
    balances, and only for an account whose balance is known and recent.
    Elsewhere the list shows nothing rather than a zero or an old number."""
    from frappe.utils import flt

    from kefiya.utils.balance_visibility import may_see_balances

    if not may_see_balances():
        return {}
    out = {}
    for login in standings:
        account = standings[login]
        if not account or account["why"]:
            continue
        out[login] = dict({
            "balance": flt(account["balance"]),
            "credit_line": flt(account["credit_line"]),
            "available": account["available"],
            "in_flight": account["in_flight"],
            "left": account["left"],
            "as_of": str(account["fetched_at"]),
        }, **_limit_today(login, account["left"]))
    return out


def _limit_today(login, left):
    """What the bank's limit still lets this account send today, and the
    most a transfer from it can be right now: the smaller of what the
    account carries and what the limit leaves (asked for on 18.12.2026).

    :return: {"limit", "limit_type", "limit_used", "limit_left", "max"};
        limit None where no limit is known -- then the account decides alone
    """
    from frappe.utils import flt, nowdate

    from kefiya.utils.transfer_limit import _limit_of, _room_function

    known = _limit_of(login)
    if not known:
        return {"limit": None, "limit_type": None, "limit_used": None,
                "limit_left": None, "max": left}
    amount, limit_type, _days = known
    # The same room the split table and the send count with: the window the
    # limit covers, less what was sent to the bank in it.
    room = flt(_room_function(exclude=[])(login, nowdate(), []))
    return {"limit": amount, "limit_type": limit_type,
            "limit_used": max(amount - room, 0), "limit_left": room,
            "max": min(left, room)}


def _mark_short(rows, standings, today):
    """Say on each order still here whether it fits -- before it is sent.

    "limit": over the bank's transfer limit on the day it would be sent;
    "funds": more than its account still carries, or no recent balance to
    tell. Each order on its own, the way it would be judged sent on its own;
    the same rules as the send (transfer_limit.check_batch, funds_check).
    The split it needs is offered from the row.
    """
    from frappe.utils import flt, fmt_money

    from kefiya.utils import funds_check
    from kefiya.utils.balance_visibility import may_see_balances
    from kefiya.utils.order_split import WITH_THE_BANK
    from kefiya.utils.split_check import counts_on
    from kefiya.utils.transfer_limit import check_batch

    seen = may_see_balances()
    for row in rows:
        row["short"] = None
        if row["docstatus"] == 2 or row.get("status") in WITH_THE_BANK:
            continue
        doc = frappe._dict(row)
        try:
            verdict = check_batch([doc], on=counts_on(doc, today))
        except Exception:
            # Said, not swallowed: a limit check that fails must not read
            # as "fits". The row stays unmarked; the send checks again.
            frappe.log_error(title="Kefiya: limit check for the list failed",
                             message=frappe.get_traceback())
            verdict = {"ok": True}
        if not verdict.get("ok"):
            row["short"] = "limit"
            row["short_reason"] = verdict.get("reason")
            continue

        account = standings.get(row["kefiya_login"])
        held_by_bank = (not row.get("manage_due_date")
                        and row.get("execution_date")
                        and str(row["execution_date"]) > str(today))
        if not account or row.get("standing_order") or held_by_bank:
            continue
        if account["why"]:
            row["short"] = "funds"
            row["short_reason"] = _(
                "No recent balance is known for this account. It is fetched"
                " when the order is refused for it.")
        elif flt(row.get("total_amount")) > account["left"] \
                + funds_check.EPSILON:
            row["short"] = "funds"
            row["short_reason"] = _(
                "{0} is more than the account still carries: {1} available"
                " (balance and overdraft, less what is already on its way)."
            ).format(fmt_money(row.get("total_amount")),
                     fmt_money(account["left"])) if seen else None


def _mark_doubles(rows, today):
    """Name, on each order still here, the other orders with the same payment.

    Compared with the orders in the list and with those handed to the bank
    in the last duplicate_transfer.DAYS_BACK days, listed or not. get_list:
    an order this reader may not see is not named to them either.
    """
    from kefiya.utils import duplicate_transfer

    listed = {r["name"] for r in rows}
    since = frappe.utils.add_days(today, -duplicate_transfer.DAYS_BACK)
    sent = [r for r in frappe.get_list(
        "Kefiya Transfer",
        filters={"docstatus": 1,
                 "status": ["in", ["Sent", "Scheduled at Bank"]],
                 "sent_on": [">=", str(since) + " 00:00:00"]},
        fields=["name", "standing_order"], limit_page_length=0)
        if r["name"] not in listed]
    items_by = {}
    if sent:
        for item in frappe.get_all(
                "Kefiya Transfer Item", parent_doctype="Kefiya Transfer",
                filters={"parenttype": "Kefiya Transfer",
                         "parentfield": "items",
                         "parent": ["in", [r["name"] for r in sent]]},
                fields=["parent", "recipient_iban", "amount", "purpose"],
                limit_page_length=0):
            items_by.setdefault(item["parent"], []).append(item)

    orders = [{"name": r["name"], "standing_order": r.get("standing_order"),
               "items": r.get("items") or []}
              for r in rows if r["docstatus"] < 2]
    orders += [{"name": r["name"], "standing_order": r.get("standing_order"),
                "items": items_by.get(r["name"]) or []} for r in sent]
    found = duplicate_transfer.doubles(orders)

    for row in rows:
        row["doubles"] = []
        if row["docstatus"] == 2 or row.get("status") in (
                "Sent", "Scheduled at Bank"):
            continue
        row["doubles"] = found.get(row["name"], [])


def _matches(q, row, login, items):
    """Free text over everything a person would search this list by."""
    haystack = [row["name"], row.get("company") or "",
                login.get("bank_account") or "", row.get("status") or ""]
    for item in items:
        haystack += [item.get("recipient_name") or "",
                     item.get("recipient_iban") or "",
                     item.get("purpose") or "", str(item.get("amount") or "")]
    return q.lower() in " ".join(str(p) for p in haystack).lower()


def _may(action):
    """Whether the caller may do this to a transfer.

    Only what the page SHOWS is decided here. Every action is asked again at
    the endpoint that carries it out, so a hidden button is a courtesy and
    never the safeguard.
    """
    return 1 if frappe.has_permission("Kefiya Transfer", ptype=action) else 0
