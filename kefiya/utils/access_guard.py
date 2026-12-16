# -*- coding: utf-8 -*-
# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""One bank access, one conversation: a send and a fetch never side by side.

A bank access (BLZ and online-banking login) is ONE identity at the bank, and
the bank keeps one dialog for it. Every Kefiya Login of that access shares it
-- fifteen Sparkasse accounts on one access on the instance measured here.

Measured on 16.12.2026, twice the same day. An instant transfer was waiting
for its release in the banking app while a fetch ran on another account of
the same access:

* 15:22:44 release requested, 15:22:42 the collective fetch on a sibling
  account of the same access; 15:23:03 the bank answered the release with
  "9800 Dialog abgebrochen / 9010 Die angegebene Bankreferenz/Dialog-ID ist
  nicht gueltig". The order was not executed.
* 11:29:55 release requested while the fetch after sending ran on a sibling
  account. The bank DID execute the order, but its answer to the release was
  lost with the dialog: kefiya said "not reported", and only the statement
  showed at 11:48 that the money had gone -- the state that invites a second
  send.

So the two keep out of each other's way, per access:

* A send leaves a mark on its access (note_send_activity) when it starts and
  every time the release is asked after. A fetch that finds the mark leaves
  the access alone (send_activity_on_access) and says so.
* A send that finds a fetch running on its access (fetch_running_on_access)
  does not start; it says to send again when the fetch is done. Nothing has
  gone to the bank at that point.

The mark lives in Redis with a lifetime: a send that dies without clearing it
blocks fetches for minutes, not for good.
"""

import hashlib

import frappe
from frappe import _

#: How long a send keeps the access for itself after its last sign of life.
#: A release in the banking app is asked for up to three minutes
#: (awaitRelease ceiling) and every ask renews the mark.
SEND_ACTIVITY_SECONDS = 5 * 60


def access_of(login):
    """(blz, fints_login) of a Kefiya Login, or None."""
    if not login:
        return None
    row = frappe.db.get_value(
        "Kefiya Login", login, ["blz", "fints_login"]) or (None, None)
    if not (row[0] and row[1]):
        return None
    return (row[0], row[1])


def logins_of_access(login):
    """Every Kefiya Login on the same access as this one (itself included)."""
    access = access_of(login)
    if not access:
        return [login]
    return frappe.get_all(
        "Kefiya Login",
        filters={"blz": access[0], "fints_login": access[1]},
        pluck="name") or [login]


def _activity_key(access):
    # Hashed: the online-banking login is a credential's half and has no
    # business in a Redis key listing.
    raw = "{0}|{1}".format(access[0], access[1])
    return "kefiya:send_activity:" + hashlib.sha256(
        raw.encode("utf-8")).hexdigest()[:32]


def note_send_activity(login):
    """A send on this login is under way. Never raises."""
    try:
        access = access_of(login)
        if not access:
            return
        cache = frappe.cache()
        cache.set(cache.make_key(_activity_key(access)), login,
                  ex=SEND_ACTIVITY_SECONDS)
    except Exception:
        pass


def send_activity_on_access(login):
    """Is a send under way on this login's access? In doubt: no."""
    try:
        access = access_of(login)
        if not access:
            return False
        cache = frappe.cache()
        return cache.get(cache.make_key(_activity_key(access))) is not None
    except Exception:
        return False


def fetch_running_on_access(login):
    """Does a fetch hold any login of this access right now?"""
    from kefiya.utils import client

    cache = frappe.cache()
    for name in logins_of_access(login):
        if cache.get(cache.make_key(client._fetch_lock_key(name))):
            return True
    return False


def fetch_running_answer(login):
    """What a send says when a fetch holds its access. Nothing was sent."""
    return {"status": "error", "fetch_running": True, "message": _(
        "A fetch is running on this bank access ({0}). The bank keeps one"
        " conversation per access, and a release given now would be lost"
        " with it. Nothing was sent. Send again once the fetch has"
        " finished.").format(login)}


def skipped_for_send():
    """The fetch summary for an account left alone because of a send."""
    return {
        "transactions": {"status": "skipped"},
        "skipped": True,
        "message": _(
            "Not fetched -- a transfer on this bank access is waiting for"
            " its release. Fetch again once it is sent."),
        "errors": [],
    }
