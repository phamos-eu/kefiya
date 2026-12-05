# -*- coding: utf-8 -*-
# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""The forecast: payments that are expected and not yet booked.

One table for two kinds of rows. Rows the BANK reports -- dated transfers,
standing orders, pending entries -- carry from_bank = 1 and are kept by this
module alone. Every other row (rent, invoices, loan instalments, anything an
app or a person plans) has from_bank = 0, and this module does not keep it:
not on refresh, not on matching, not on expiry. The one exception is the
stage ladder (apply_stage_ladder): when a higher stage of the same payment
appears, it sets status, cancellation_reason and superseded_by on the lower
line, and nothing else -- one payment, one line. The table used to be two --
Kefiya Planned Payment for the bank, a forecast of the instance's own beside
it -- and is one since 30.10.2026, under this name and with the instance's
field names (due_date, expected_amount, source_kind), so a script written
against either reads the same rows.

They never touch the bank balance or reconciliation. The flow for bank rows:

    bank fetch ---> refresh_planned_payments(login, items)   (idempotent upsert)
               ---> apply_stage_ladder()     (one line per payment)
    real txn   ---> match_on_bank_transaction(bank_transaction)  (mark Matched)
    daily      ---> expire_stale_planned_payments()          (housekeeping)

The bank rows come from the pending entries, the dated transfers (HKCSB, see
scheduled_transfers) and the dated debits (HKDBS). python-fints ships none of
those queries in a usable form; ``refresh_planned_payments`` is the
source-agnostic entry point they all call with a list of plain dicts.
"""

import hashlib

import frappe
from frappe.utils import (
    now_datetime,
    getdate,
    add_days,
    add_months,
    flt,
    cint,
)

DOCTYPE = "Kefiya Planned Payment"

# match tolerance: a planned date may differ from the actual booking date by a
# few days (weekends, bank processing).
MATCH_DATE_TOLERANCE_DAYS = 3
# amounts are compared with a small epsilon to avoid float-equality surprises.
AMOUNT_EPSILON = 0.005
# how far past its planned date an unmatched Open entry may linger before it is
# marked Expired.
EXPIRE_GRACE_DAYS = 3


def compute_reference_key(bank_account, planned_date, amount, counterparty_iban,
                          counterparty_name, purpose):
    """Stable hash identifying one planned payment across fetches.

    The counterparty identity prefers the (more stable) name and only falls
    back to the IBAN, so the key does not change when a bank reports the same
    item with the IBAN populated in one fetch and empty in the next.
    """
    identity = (counterparty_name or "").strip().lower() \
        or (counterparty_iban or "").replace(" ", "").upper()
    parts = [
        (bank_account or "").strip(),
        str(getdate(planned_date)) if planned_date else "",
        "{0:.2f}".format(flt(amount)),
        identity,
        (purpose or "").strip(),
    ]
    return hashlib.md5("|".join(parts).encode("utf-8")).hexdigest()


def _advance(date_obj, frequency):
    """Step a date forward by one occurrence of the given frequency."""
    freq = (frequency or "Monthly").lower()
    if freq == "daily":
        return add_days(date_obj, 1)
    if freq == "weekly":
        return add_days(date_obj, 7)
    if freq == "yearly":
        return add_months(date_obj, 12)
    # default / "monthly"
    return add_months(date_obj, 1)


def expand_standing_order_occurrences(next_date, frequency):
    """Occurrences of a standing order that fall within the next month.

    Only occurrences from today up to one month ahead are returned, so the
    staging table holds a short, rolling preview rather than the whole series.

    :param next_date: next execution date of the standing order
    :param frequency: 'Daily' | 'Weekly' | 'Monthly' | 'Yearly'
    :return: list[datetime.date]
    """
    if not next_date:
        return []
    today = now_datetime().date()
    horizon_end = getdate(add_months(today, 1))
    occurrences = []
    current = getdate(next_date)
    # safety bound so a misconfigured frequency cannot loop unbounded
    for _ in range(62):
        if current > horizon_end:
            break
        if current >= today:
            occurrences.append(current)
        current = getdate(_advance(current, frequency))
    return occurrences


def _is_blank(value):
    """None, or an empty string or list.

    Not ``value in (None, "", [])``: that compares with ``==``, and the
    Amount of an MT940 entry answers ``== None`` with an AttributeError.
    On 31.10.2026 that ended the pending-entry fetch at every account.
    """
    if value is None:
        return True
    if isinstance(value, (str, list, tuple, dict)):
        return not value
    return False


def _first(mapping, keys):
    """Return the first non-empty value among ``keys`` in ``mapping``."""
    for k in keys:
        v = mapping.get(k)
        if not _is_blank(v):
            return v
    return None


def _number(value):
    """A signed float out of a bare number, a string, a dict or an MT940
    Amount object; None when there is none."""
    if isinstance(value, dict):
        value = _first(value, ["amount", "value"])
    elif not _is_blank(value) and not isinstance(value, (int, float, str)) \
            and hasattr(value, "amount"):
        # mt940.models.Amount: the number sits in .amount, as a Decimal.
        value = value.amount
    if _is_blank(value):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        try:
            return float(str(value).replace(",", "."))
        except (TypeError, ValueError):
            return None


def _coerce_amount(value):
    """Best-effort extract a positive float amount from varied shapes.

    Banks/libraries report the amount as a bare number, a string, or a nested
    ``{"amount": .., "currency": ..}`` object. Returns ``None`` if nothing
    numeric can be found (the item is then skipped rather than guessed).
    """
    number = _number(value)
    return None if number is None else abs(number)


def normalize_scheduled_debits(raw_items):
    """Map raw FinTS standing-order / scheduled-debit data to planned-payment
    items that :func:`refresh_planned_payments` understands.

    The shape returned by python-fints is bank- and version-dependent, so this
    reads a set of plausible key aliases defensively and SKIPS anything it
    cannot parse (a missing date or amount) instead of inserting a guessed row.
    Standing orders with a recurrence are expanded into their occurrences over
    the next month so the forecast shows the rolling preview.

    :param raw_items: list of jsonable dicts (already run through _to_jsonable)
    :return: dict with ``items`` (list) and ``skipped`` (int)
    """
    items = []
    skipped = 0
    for raw in raw_items or []:
        if not isinstance(raw, dict):
            skipped += 1
            continue

        amount = _coerce_amount(
            _first(raw, ["amount", "value", "instructed_amount"]))
        base_date = _first(raw, [
            "next_execution_date", "next_date", "execution_date",
            "first_execution_date", "due_date", "date", "planned_date",
        ])
        if amount is None or not base_date:
            skipped += 1
            continue

        name = _first(raw, [
            "counterparty_name", "recipient_name", "creditor_name",
            "recipient", "name", "creditor",
        ])
        iban = _first(raw, [
            "counterparty_iban", "recipient_iban", "creditor_iban", "iban",
        ])
        purpose = _first(raw, [
            "purpose", "remittance_info", "reference", "usage", "description",
        ])
        frequency = _first(raw, [
            "frequency", "time_unit", "interval", "cycle",
        ])
        # HKDBS: dated direct debits the account COLLECTS. It used to be
        # filed as an outgoing "Standing Order" -- a different business
        # transaction, in the wrong direction.
        kind = _first(raw, ["payment_kind", "type"]) or "Scheduled Debit"

        # A recurrence expands to its occurrences in the next month; a one-off
        # (no frequency) yields a single dated item.
        if frequency:
            dates = expand_standing_order_occurrences(base_date, frequency)
        else:
            try:
                dates = [getdate(base_date)]
            except Exception:
                dates = []
        if not dates:
            skipped += 1
            continue

        for d in dates:
            items.append({
                "planned_date": d,
                "amount": amount,
                # A dated debit brings money in; anything else read here
                # pays it out.
                "direction": ("Incoming" if kind == "Scheduled Debit"
                              else "Outgoing"),
                "payment_kind": kind,
                "counterparty_name": name,
                "counterparty_iban": iban,
                "purpose": purpose,
            })

    return {"items": items, "skipped": skipped}


#: Kinds of orders the bank holds for the account.
STANDING_ORDER_KINDS = ("Scheduled Transfer", "Bank Standing Order")

#: What the dated-debit fetch (HKDBS) writes, and so all its sweep may
#: cancel. The dated transfers (HKCSB) are "Scheduled Transfer" and have a
#: sweep of their own.
DEBIT_FETCH_KINDS = ("Scheduled Debit",)

#: States a refresh does not reopen: the booking already answered them.
SETTLED_STATUSES = ("Matched", "Partially Matched", "Booked")

#: Kind used for entries the bank shows but has not booked yet.
PENDING_KIND = "Pending"


def normalize_pending_entries(raw_items):
    """Turn the bank's pending entries into planned payments.

    A pending entry is a payment the bank has accepted but not yet booked --
    which is exactly what this forecast is for, and why payment_kind already
    carries a "Pending" option.

    Putting them here rather than into Bank Transaction drafts is what makes
    the reconciliation work by itself: when the bank finally books the entry,
    match_on_bank_transaction() fires on the real transaction and removes the
    planned record it fulfils. No separate matching, and no risk of the same
    payment being counted twice -- the forecast holds it exactly until the
    booking arrives.

    Direction follows the sign: a negative amount leaves the account.

    :param raw_items: entries as delivered by
        FinTSController.get_fints_pending_transactions()
    :return: {"items": [...], "skipped": int}
    """
    items = []
    skipped = 0

    for raw in raw_items or []:
        entry = raw if isinstance(raw, dict) else _as_mapping(raw)
        raw_amount = _first(entry, ["amount", "Amount", "value"])
        amount = _coerce_amount(raw_amount)
        if amount is None or flt(amount) == 0:
            skipped += 1
            continue

        planned_date = _first(entry, ["date", "entry_date", "booking_date",
                                      "BookingDate", "ValueDate"])
        try:
            planned_date = getdate(planned_date) if planned_date \
                else now_datetime().date()
        except Exception:
            planned_date = now_datetime().date()

        items.append({
            "planned_date": planned_date,
            "amount": flt(amount),
            "direction": _pending_direction(entry, raw_amount),
            "payment_kind": PENDING_KIND,
            "counterparty_name": _first(
                entry, ["applicant_name", "Name", "counterparty", "party_name"]),
            "counterparty_iban": _first(
                entry, ["applicant_iban", "IBAN", "counterparty_iban"]),
            "purpose": _first(
                entry, ["purpose", "Purpose", "description", "posting_text",
                        "RemittanceInformation"]),
        })

    return {"items": items, "skipped": skipped}


def _as_mapping(entry):
    """FinTS entries are objects, dicts or namedtuples depending on the bank."""
    data = getattr(entry, "data", None)
    if isinstance(data, dict):
        return data
    try:
        return dict(entry)
    except Exception:
        return {k: getattr(entry, k) for k in dir(entry)
                if not k.startswith("_") and not callable(getattr(entry, k))}


def _pending_direction(entry, raw_amount):
    """Which way a pending entry moves the money.

    The existing _coerce_amount deliberately returns abs(), so the sign is
    gone by the time the amount is normalised -- reading direction off it
    would make every pending entry an incoming one.

    FinTS states it explicitly instead: MT940 carries a credit/debit status,
    camt a CreditDebitIndicator. Both are checked first; the raw sign is only
    the fallback.
    """
    status = _first(entry, ["status", "CreditDebitIndicator",
                            "credit_debit_indicator"])
    if status:
        token = str(status).strip().upper()
        if token.startswith("D"):
            return "Outgoing"
        if token.startswith("C"):
            return "Incoming"

    number = _number(raw_amount)
    if number is None:
        return "Outgoing"
    return "Outgoing" if number < 0 else "Incoming"


def refresh_planned_payments(kefiya_login, items, payment_kinds=None):
    """Idempotently upsert the planned payments reported for a login.

    Existing Open records that are no longer reported are marked Cancelled
    (the user removed the order at the bank). Records are keyed by a stable
    reference hash so repeated fetches do not create duplicates.

    :param kefiya_login: Kefiya Login name
    :param items: list of dicts with keys planned_date, amount, direction,
        payment_kind, counterparty_name, counterparty_iban, purpose
    :param payment_kinds: restrict the cancellation sweep to these kinds. The
        fetch reports standing orders and pending entries in two separate
        calls; without this scope each call would cancel everything the other
        one had just written, and the forecast would flip between the two on
        every run.
    :return: dict with created / updated / cancelled counts
    """
    login = frappe.get_doc("Kefiya Login", kefiya_login)
    bank_account = login.bank_account
    company = login.company
    now = now_datetime()

    seen_keys = set()
    created = updated = 0

    for item in items or []:
        key = compute_reference_key(
            bank_account,
            item.get("planned_date"),
            item.get("amount"),
            item.get("counterparty_iban"),
            item.get("counterparty_name"),
            item.get("purpose"),
        )
        seen_keys.add(key)

        # The key is the record's name (autoname field:reference_key).
        existing = frappe.db.exists(DOCTYPE, key)
        if existing:
            doc = frappe.get_doc(DOCTYPE, existing)
            # Reopened only from a state the bank can undo. A row matched to
            # a booking stays matched: the booking is the bank's last word.
            # A cancelled row with a reason stays cancelled: a higher stage
            # replaced it (the stage ladder reopens those itself), or a
            # person took it out of the forecast. Only the sweep below
            # cancels without a reason, and the bank reporting the order
            # again undoes exactly that.
            kept = (doc.status == "Cancelled"
                    and bool(doc.cancellation_reason))
            if doc.status not in SETTLED_STATUSES and not kept:
                doc.status = "Open"
            doc.fetched_on = now
            doc.save(ignore_permissions=True)
            updated += 1
        else:
            doc = frappe.get_doc({
                "doctype": DOCTYPE,
                "kefiya_login": kefiya_login,
                "bank_account": bank_account,
                "company": company,
                "due_date": item.get("planned_date"),
                "expected_amount": flt(item.get("amount")),
                "direction": item.get("direction") or "Outgoing",
                "source_kind": item.get("payment_kind") or "Scheduled Transfer",
                "from_bank": 1,
                "bank_task_id": item.get("task_id"),
                "counterparty_name": item.get("counterparty_name"),
                "counterparty_iban": item.get("counterparty_iban"),
                "purpose": item.get("purpose"),
                "status": "Open",
                "reference_key": key,
                "generated_by": "kefiya",
                "fetched_on": now,
            })
            doc.insert(ignore_permissions=True)
            created += 1

    # anything still Open for this login but no longer reported was cancelled
    # at the bank. Only the bank's own rows: a row somebody planned is not
    # the bank's to cancel.
    cancelled = 0
    sweep_filters = {"kefiya_login": kefiya_login, "status": "Open",
                     "from_bank": 1}
    if payment_kinds:
        sweep_filters["source_kind"] = ("in", list(payment_kinds))
    open_records = frappe.get_all(
        DOCTYPE,
        filters=sweep_filters,
        fields=["name", "reference_key"],
    )
    for rec in open_records:
        if rec.reference_key not in seen_keys:
            frappe.db.set_value(DOCTYPE, rec.name, "status", "Cancelled")
            cancelled += 1

    return {"created": created, "updated": updated, "cancelled": cancelled}


def _sync_mirrors():
    """The incoming side of every transfer between our own accounts.

    See forecast_stages.mirror_actions. Mirror lines are kefiya's own: named
    MIR-<source>, generated_by kefiya_mirror, pointing at their source via
    reference_doctype/reference_name, with no Kefiya Login -- so the sweep of
    a bank fetch never cancels them; their source decides.

    :return: {"created": n, "updated": n, "cancelled": n}
    """
    from kefiya.utils import forecast_stages as fs

    own, own_name, company_of = {}, {}, {}
    for acc in frappe.get_all(
            "Bank Account",
            filters={"disabled": 0, "is_company_account": 1},
            fields=["name", "iban", "account_name", "company"],
            limit_page_length=0):
        company_of[acc["name"]] = acc.get("company")
        own_name[acc["name"]] = acc.get("account_name") or acc["name"]
        iban = fs.normalize_iban(acc.get("iban"))
        if iban:
            own.setdefault(iban, acc["name"])
    if not own:
        return {"created": 0, "updated": 0, "cancelled": 0}

    fields = ["name", "status", "cancellation_reason", "direction",
              "source_kind", "from_bank", "bank_account", "due_date",
              "expected_amount", "purpose", "counterparty_iban",
              "reference_name", "generated_by"]
    # IBANs are stored as entered; the comparison is on the normalized form,
    # so outgoing lines with any IBAN are read and filtered here.
    lines = []
    for r in frappe.get_all(
            DOCTYPE,
            filters={"direction": "Outgoing",
                     "counterparty_iban": ("is", "set")},
            fields=fields, limit_page_length=0):
        if r.get("generated_by") != fs.MIRROR_GENERATOR and \
                fs.normalize_iban(r.get("counterparty_iban")) in own:
            lines.append(dict(r))
    for r in frappe.get_all(
            DOCTYPE, filters={"generated_by": fs.MIRROR_GENERATOR},
            fields=fields, limit_page_length=0):
        r = dict(r)
        r["mirror_of"] = r.get("reference_name")
        lines.append(r)

    actions = fs.mirror_actions(lines, own, own_name)
    now = now_datetime()
    for source, values in actions["create"]:
        doc = frappe.get_doc(dict(
            values,
            doctype=DOCTYPE,
            reference_key=fs.MIRROR_PREFIX + source,
            company=company_of.get(values["bank_account"]),
            status="Open",
            reference_doctype=DOCTYPE,
            reference_name=source,
            generated_by=fs.MIRROR_GENERATOR,
            last_generated_on=now,
        ))
        doc.insert(ignore_permissions=True, ignore_if_duplicate=True)
    for name, values in actions["update"]:
        frappe.db.set_value(DOCTYPE, name, values)
    for name, reason in actions["cancel"]:
        frappe.db.set_value(DOCTYPE, name, {
            "status": "Cancelled", "cancellation_reason": reason})
    return {"created": len(actions["create"]),
            "updated": len(actions["update"]),
            "cancelled": len(actions["cancel"])}


def _party_ibans(rows):
    """IBANs for lines that name a party but no IBAN.

    Standard ERPNext knows them in two places: the party's own Bank Account,
    and -- for an internal customer or supplier -- the company it represents,
    whose accounts are ours. The second is what pairs a rent our company
    charges another of our companies with the standing order that pays it.
    """
    wanted = {}
    for r in rows:
        if not r.get("counterparty_iban") and r.get("party") \
                and r.get("party_type") in ("Customer", "Supplier"):
            wanted.setdefault((r["party_type"], r["party"]), []).append(r)
    if not wanted:
        return

    found = {}
    parties = sorted({p for (_t, p) in wanted})
    for acc in frappe.get_all(
            "Bank Account",
            filters={"party": ("in", parties), "disabled": 0},
            fields=["party_type", "party", "iban"], limit_page_length=0):
        found.setdefault((acc.get("party_type"), acc.get("party")),
                         []).append(acc.get("iban"))

    represents = {}
    for party_type in ("Customer", "Supplier"):
        names = sorted({p for (t, p) in wanted if t == party_type})
        if not names:
            continue
        for party in frappe.get_all(
                party_type,
                filters={"name": ("in", names),
                         "represents_company": ("is", "set")},
                fields=["name", "represents_company"], limit_page_length=0):
            represents[(party_type, party["name"])] = \
                party["represents_company"]
    if represents:
        for acc in frappe.get_all(
                "Bank Account",
                filters={"is_company_account": 1, "disabled": 0,
                         "company": ("in", sorted(set(represents.values())))},
                fields=["company", "iban"], limit_page_length=0):
            for key, company in represents.items():
                if company == acc.get("company"):
                    found.setdefault(key, []).append(acc.get("iban"))

    for key, lines in wanted.items():
        for r in lines:
            r["party_ibans"] = list(found.get(key, []))


def apply_stage_ladder():
    """One payment, one line: replace every open line by the line of the
    next higher stage that is the same payment, and bring a line back when
    the bank no longer holds what replaced it.

    Runs after every bank fetch and hourly. On lines it does not own it
    writes nothing but status, cancellation_reason and superseded_by --
    including the ones another app planned, because that is the one thing a
    forecast must not do: count one payment twice. Its own lines are the
    mirrors of transfers between our accounts. See forecast_stages.

    :return: {"superseded": n, "reopened": n, "mirrors": {...},
              "ambiguous": [...]}
    """
    from kefiya.utils import forecast_stages as fs

    # Mirrors first: a transfer between our own accounts gets its incoming
    # side before the ladder looks for duplicates on the receiving account.
    mirrors = _sync_mirrors()

    # Bring back next, so a returning line can be paired again below.
    superseded = frappe.get_all(
        DOCTYPE,
        filters={"status": "Cancelled", "cancellation_reason": fs.SUPERSEDED},
        fields=["name", "superseded_by"], limit_page_length=0)
    targets = {}
    names = sorted({r.get("superseded_by") for r in superseded
                    if r.get("superseded_by")})
    if names:
        for t in frappe.get_all(
                DOCTYPE, filters={"name": ("in", names)},
                fields=["name", "from_bank", "status",
                        "cancellation_reason"],
                limit_page_length=0):
            targets[t["name"]] = t
    reopened = fs.to_reopen(superseded, targets)
    for name in reopened:
        frappe.db.set_value(DOCTYPE, name, {
            "status": "Open", "cancellation_reason": None,
            "superseded_by": None})

    rows = frappe.get_all(
        DOCTYPE,
        filters={"status": ("in", list(fs.OPEN_STATES))},
        fields=["name", "source_kind", "from_bank", "status", "bank_account",
                "direction", "expected_amount", "due_date",
                "counterparty_iban", "party_type", "party", "purpose"],
        limit_page_length=0)
    rows = [dict(r) for r in rows]
    _party_ibans(rows)
    decision = fs.decide(rows)
    for lower, higher in decision["supersede"]:
        frappe.db.set_value(DOCTYPE, lower, {
            "status": "Cancelled", "cancellation_reason": fs.SUPERSEDED,
            "superseded_by": higher})

    if decision["ambiguous"]:
        # Not an error: two lines that may be one payment, left standing on
        # purpose. Written where a reader of the forecast finds the reason.
        frappe.logger("kefiya").info(
            "Kefiya forecast: left standing, not unique: %s",
            decision["ambiguous"][:50])
    return {"superseded": len(decision["supersede"]),
            "reopened": len(reopened),
            "mirrors": mirrors,
            "ambiguous": decision["ambiguous"][:20]}


def _counterparty_matches(planned, txn):
    """True when planned payment and bank transaction refer to the same party."""
    p_iban = (planned.get("counterparty_iban") or "").replace(" ", "").upper()
    t_iban = (getattr(txn, "bank_party_iban", None) or "").replace(" ", "").upper()
    if p_iban and t_iban:
        return p_iban == t_iban

    p_name = (planned.get("counterparty_name") or "").strip().lower()
    t_name = (getattr(txn, "bank_party_name", None) or "").strip().lower()
    if p_name and t_name:
        return p_name in t_name or t_name in p_name

    # Insufficient counterparty signal to be sure: do NOT auto-delete on
    # amount + date alone (would wrongly remove same-amount entries such as
    # rent/salary). Leave it to expire for the user to review.
    return False


def match_on_bank_transaction(doc, method=None):
    """doc_events hook (Bank Transaction, after_insert).

    When a real transaction is booked, mark the Open bank-reported row it
    fulfils as Matched, with the booking it was matched to.

    Wrapped defensively: this runs in the same transaction as the Bank
    Transaction insert (after_insert), so a failure here must never abort the
    import of a real transaction -- it only does preview housekeeping.
    """
    try:
        if not doc.bank_account or not doc.date:
            return

        # Direction must agree: a withdrawal can only fulfil an Outgoing
        # planned payment, a deposit only an Incoming one.
        withdrawal = flt(doc.withdrawal)
        deposit = flt(doc.deposit)
        if withdrawal > 0:
            amount, direction = withdrawal, "Outgoing"
        elif deposit > 0:
            amount, direction = deposit, "Incoming"
        else:
            return

        txn_date = getdate(doc.date)
        window = [
            "between",
            [
                add_days(txn_date, -MATCH_DATE_TOLERANCE_DAYS),
                add_days(txn_date, MATCH_DATE_TOLERANCE_DAYS),
            ],
        ]
        fields = ["name", "expected_amount", "counterparty_iban",
                  "counterparty_name"]
        # The bank's own rows. The others are matched by whoever planned
        # them, with their own tolerances.
        candidates = frappe.get_all(
            DOCTYPE,
            filters={
                "bank_account": doc.bank_account,
                "status": "Open",
                "from_bank": 1,
                "direction": direction,
                "due_date": window,
            },
            fields=fields,
        )
        # And kefiya's own: the incoming side of a transfer between our
        # accounts. Nobody else knows they exist, so nobody else matches them.
        candidates += frappe.get_all(
            DOCTYPE,
            filters={
                "bank_account": doc.bank_account,
                "status": "Open",
                "from_bank": 0,
                "generated_by": "kefiya_mirror",
                "direction": direction,
                "due_date": window,
            },
            fields=fields,
        )

        for cand in candidates:
            if abs(flt(cand.expected_amount) - amount) > AMOUNT_EPSILON:
                continue
            if _counterparty_matches(cand, doc):
                # Marked, not deleted: the forecast keeps what it expected
                # and which booking fulfilled it, as the rest of the table
                # always did.
                frappe.db.set_value(DOCTYPE, cand.name, {
                    "status": "Matched",
                    "matched_bank_transaction": doc.name,
                    "matched_amount": amount,
                })
                break
    except Exception:
        frappe.log_error(
            title="Kefiya planned-payment matching failed",
            message=frappe.get_traceback(),
        )


def expire_stale_planned_payments():
    """Scheduled (daily): mark Open entries whose planned date has passed
    without a matching booking as Expired, for user review."""
    cutoff = add_days(now_datetime().date(), -EXPIRE_GRACE_DAYS)
    stale = frappe.get_all(
        DOCTYPE,
        filters={"status": "Open", "from_bank": 1,
                 "due_date": ["<", cutoff]},
        pluck="name",
    )
    for name in stale:
        frappe.db.set_value(DOCTYPE, name, "status", "Expired")
    return len(stale)
