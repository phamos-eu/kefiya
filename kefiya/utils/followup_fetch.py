# -*- coding: utf-8 -*-
# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""Fetch the bookings of an account a little while after money left it.

After a transfer or an instant transfer the account's bookings and balance
are what everybody looks at next -- and the bank needs a moment before the
order shows up there. Sends also come in series: five orders from the same
account within two minutes are the rule on payment day, not the exception.

So a send does not fetch. It leaves a note for its account: "fetch me in N
minutes". Every further send on the same account pushes that point back, up
to a ceiling counted from the first send, so a long series still gets its
fetch. A job every minute looks at the notes and fetches an account once its
time has come AND nothing else is under way on its bank access: no fetch, no
order waiting for its release. A fetch beside a parked release would open a
second dialog on the same access, which banks answer by tearing both down.

What is fetched: bookings and balance, the same way the nightly run fetches
them -- unattended. Where the bank wants a TAN for that, nothing is asked and
nothing is parked; the account waits for the next fetch by hand or by plan,
and its timeline says so. A pushTAN arriving on a phone minutes after the
send, with nobody expecting it, is worse than a fetch that waits.

Dated orders ("Scheduled at Bank") leave no note: their money moves on
their execution date, not now.

The notes live in Redis, not in a table. They are worth minutes, and losing
them in a restart costs exactly one convenience fetch.
"""

import json
import time

import frappe
from frappe import _
from frappe.utils import cint

#: One Redis hash, one field per Kefiya Login.
NOTES_KEY = "kefiya:followup_fetch"

#: Defaults where Kefiya Settings has no value (yet).
DEFAULT_WAIT_MINUTES = 3
DEFAULT_MAX_MINUTES = 15

#: A note nobody could serve is dropped after this long -- by then the
#: nightly run or a fetch by hand has long covered it.
GIVE_UP_AFTER_SECONDS = 6 * 3600

#: How long a parked release keeps the access busy. Same window as the send
#: path uses to say "still waiting for your release" (client.py).
RELEASE_OPEN_SECONDS = 15 * 60


# --------------------------------------------------------------------------
# Settings
# --------------------------------------------------------------------------

def settings():
    """(enabled, wait_seconds, max_seconds) from Kefiya Settings."""
    values = {}
    for field in ("followup_fetch_enabled", "followup_fetch_wait_minutes",
                  "followup_fetch_max_minutes"):
        try:
            values[field] = frappe.db.get_single_value(
                "Kefiya Settings", field)
        except Exception:
            values[field] = None
    enabled = values.get("followup_fetch_enabled")
    enabled = True if enabled is None else bool(cint(enabled))
    wait = cint(values.get("followup_fetch_wait_minutes")) \
        or DEFAULT_WAIT_MINUTES
    ceiling = cint(values.get("followup_fetch_max_minutes")) \
        or DEFAULT_MAX_MINUTES
    # A ceiling below the wait would fetch before the wait is over.
    ceiling = max(ceiling, wait)
    return enabled, wait * 60, ceiling * 60


# --------------------------------------------------------------------------
# The note -- pure, so it can be tested without Redis
# --------------------------------------------------------------------------

def next_note(previous, now, wait_seconds, max_seconds):
    """The note after one more send.

    :param previous: the note so far ({"first": ts, "due": ts}) or None
    :return: the new note -- due = now + wait, but never later than
        first + ceiling
    """
    first = (previous or {}).get("first")
    if first is None:
        first = now
    due = min(now + wait_seconds, first + max_seconds)
    return {"first": first, "due": due}


def is_due(note, now):
    return bool(note) and note.get("due") is not None \
        and note["due"] <= now


def is_stale(note, now):
    first = note.get("first") if note else None
    return first is not None and now - first > GIVE_UP_AFTER_SECONDS


# --------------------------------------------------------------------------
# Writing the note (called by the send paths)
# --------------------------------------------------------------------------

def note_sent(kefiya_login):
    """An order on this login was accepted by the bank. Never raises.

    A failure here must never turn an accepted order into an error: the money
    is gone either way, and the fetch is a convenience.
    """
    try:
        if not kefiya_login:
            return
        enabled, wait, ceiling = settings()
        if not enabled:
            return
        cache = frappe.cache()
        previous = _read(cache.hget(NOTES_KEY, kefiya_login))
        note = next_note(previous, time.time(), wait, ceiling)
        cache.hset(NOTES_KEY, kefiya_login, json.dumps(note))
    except Exception:
        try:
            frappe.logger("kefiya").exception(
                "followup_fetch: could not note login %s", kefiya_login)
        except Exception:
            pass


def note_sent_for(docs):
    """note_sent for the logins of these transfers, each once."""
    seen = set()
    for doc in docs or []:
        login = doc.get("kefiya_login") if hasattr(doc, "get") else None
        if login and login not in seen:
            seen.add(login)
            note_sent(login)


def _read(raw):
    if not raw:
        return None
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(frappe.safe_decode(raw))
    except Exception:
        return None


# --------------------------------------------------------------------------
# Serving the notes (scheduler, every minute)
# --------------------------------------------------------------------------

def run_due():
    """Enqueue a fetch for every login whose note is due and whose access
    is free. Cheap when there is nothing to do: one HGETALL."""
    cache = frappe.cache()
    notes = cache.hgetall(NOTES_KEY) or {}
    if not notes:
        return

    now = time.time()
    due_by_access = {}
    for raw_login, raw_note in notes.items():
        login = frappe.safe_decode(raw_login)
        note = _read(raw_note)
        if not note or is_stale(note, now):
            cache.hdel(NOTES_KEY, login)
            continue
        if not is_due(note, now):
            continue
        if not frappe.db.exists("Kefiya Login", login):
            cache.hdel(NOTES_KEY, login)
            continue
        access = _access_of(login)
        if _access_busy(access, login):
            # Stays noted; the next minute looks again.
            continue
        due_by_access.setdefault(access or ("login", login), []).append(login)

    for logins in due_by_access.values():
        # Taken off before queueing: a second tick must not queue it again
        # while the first job is still waiting for a worker. A send during
        # the fetch writes a new note, which is what it should do.
        for login in logins:
            cache.hdel(NOTES_KEY, login)
        frappe.enqueue(
            "kefiya.utils.followup_fetch.fetch",
            queue="long",
            timeout=1800,
            logins=logins,
        )


def _access_of(login):
    from kefiya.utils import login_siblings

    blz, fints_login = frappe.db.get_value(
        "Kefiya Login", login, ["blz", "fints_login"]) or (None, None)
    return login_siblings.access_key(blz, fints_login)


def _logins_of_access(access, login):
    if not access:
        return [login]
    blz, fints_login = access
    return frappe.get_all(
        "Kefiya Login",
        filters={"blz": blz, "fints_login": fints_login},
        pluck="name") or [login]


def _access_busy(access, login):
    """Is anything under way on this bank access right now?

    * a fetch holds one of its logins (client._claim_fetch)
    * one of its logins has a parked release that is still open -- an order
      waiting for its TAN, which is "other orders not yet done"
    """
    from frappe.utils import get_datetime, now_datetime

    from kefiya.utils import client

    from kefiya.utils import access_guard

    # A send still going on this access -- a series of orders, or one
    # waiting for its release (access_guard).
    if access_guard.send_activity_on_access(login):
        return True

    cache = frappe.cache()
    for name in _logins_of_access(access, login):
        if cache.get(cache.make_key(client._fetch_lock_key(name))):
            return True
        row = frappe.db.get_value(
            "Kefiya Login", name,
            ["stored_tan_state", "tan_state_updated"], as_dict=True) or {}
        parked_at = row.get("tan_state_updated")
        if row.get("stored_tan_state") and parked_at and (
                now_datetime() - get_datetime(parked_at)).total_seconds() \
                < RELEASE_OPEN_SECONDS:
            return True
    return False


# --------------------------------------------------------------------------
# The fetch itself (worker)
# --------------------------------------------------------------------------

def fetch(logins):
    """Bookings and balance for these logins of one access, unattended."""
    from kefiya.utils import client

    run = frappe.generate_hash(length=12)
    busy = client._claim_fetch(list(logins), run)
    if busy:
        # Somebody started a fetch in the meantime; it brings what we wanted.
        return {"skipped": "fetch already running"}

    from kefiya.utils import access_guard

    client._speak_the_sites_language()
    results = {}
    try:
        for login in logins:
            # A send started after this job was queued: it has the access.
            # The rest goes back on the list and waits for the send to end.
            if access_guard.send_activity_on_access(login):
                for rest in logins[logins.index(login):]:
                    note_sent(rest)
                    results[rest] = {"postponed": True}
                break
            results[login] = _fetch_one(login)
            if results[login].get("tan_required"):
                # The other logins of the access want the same release.
                for rest in logins[logins.index(login) + 1:]:
                    results[rest] = {"tan_required": True}
                    _note_tan_wanted(rest)
                break
    finally:
        client._release_fetch(list(logins), run)
    return results


def _fetch_one(login):
    from kefiya.utils.fints_controller import (FinTSController,
                                               TanInteractionRequired)
    from kefiya.utils.fints_controller_legacy import \
        FinTSController as FinTSControllerLegacy
    from kefiya.utils.import_bank_transaction import \
        resolve_incremental_from_date
    from frappe.utils import now_datetime

    bank_account, allowed_days, skip_fetch = frappe.db.get_value(
        "Kefiya Login", login,
        ["bank_account", "allowed_sync_days_in_past", "skip_fetch"]) \
        or (None, None, 1)
    if skip_fetch or not bank_account:
        return {"skipped": True}

    try:
        kefiya_import = frappe.get_doc({
            "doctype": "Kefiya Import",
            "kefiya_login": login,
            "from_date": resolve_incremental_from_date(
                bank_account, allowed_days),
            "to_date": now_datetime().date(),
        })
        kefiya_import.save(ignore_permissions=True)

        controller_class = (
            FinTSController
            if frappe.db.get_value(
                "Kefiya Login", login, "enable_tan_authentication")
            else FinTSControllerLegacy)
        controller_class(login).import_fints_transactions(kefiya_import.name)
        frappe.db.commit()
    except TanInteractionRequired:
        # Not the schedule's own recovery: that stamps last_fetch_attempt,
        # and the stamp would close the plan's gate for the rest of the day
        # -- a convenience fetch must never cost the planned one.
        _discard_partial_work()
        _note_tan_wanted(login)
        return {"tan_required": True}
    except Exception:
        _discard_partial_work()
        frappe.log_error(
            title="Kefiya: fetch after send failed",
            message=frappe.get_traceback(),
            reference_doctype="Kefiya Login",
            reference_name=login,
        )
        frappe.db.commit()
        return {"failed": True}

    balance = _fetch_balance(login, kefiya_import)
    return {"transactions": True, "balance": balance}


def _fetch_balance(login, kefiya_import):
    """The balance, best effort -- the bookings are committed already."""
    from kefiya.utils import client, fetch_persistence
    from kefiya.utils.fints_controller import (FinTSController,
                                               TanInteractionRequired,
                                               _to_jsonable)

    try:
        with client._fetch_session([login]):
            rows = _to_jsonable(FinTSController(login).get_fints_balance())
            stored = fetch_persistence.store_balance(
                login, rows if isinstance(rows, list) else [])
            if stored.get("stored"):
                fetch_persistence.apply_running_balance(
                    login, stored.get("balance"),
                    balance_date=stored.get("balance_date"),
                    from_date=kefiya_import.from_date)
        frappe.db.commit()
        return bool(stored.get("stored"))
    except TanInteractionRequired:
        return False
    except Exception:
        frappe.log_error(
            title="Kefiya: balance after send could not be fetched",
            message=frappe.get_traceback(),
            reference_doctype="Kefiya Login",
            reference_name=login,
        )
        return False


def _discard_partial_work():
    """Drop the draft Kefiya Import of a fetch that did not get through."""
    try:
        frappe.db.rollback()
    except Exception:
        pass


def _note_tan_wanted(login):
    """One line on the login's timeline, so the missing fetch is explained."""
    try:
        frappe.get_doc("Kefiya Login", login).add_comment(
            "Info",
            _("Fetch after sending skipped: the bank wants a TAN for it."
              " The bookings come with the next fetch by hand or by"
              " schedule."))
        frappe.db.commit()
    except Exception:
        pass
