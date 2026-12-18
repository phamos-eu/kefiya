# -*- coding: utf-8 -*-
# Copyright (c) 2019, jHetzer and contributors
# For license information, please see license.txt
from __future__ import unicode_literals

import frappe
import json
import time

# Every user-facing message in this module goes through _(). It was never
# imported here: the transfer endpoints are the only callers and had not run in
# production yet, so the resulting NameError stayed latent.
from frappe import _

from kefiya.utils import account_classification, account_kind
from kefiya.utils import fetch_rhythm
from kefiya.utils import release_outcome
from kefiya.utils import release_pacing
from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry


def _use_tan_authentication(kefiya_login) -> bool:
    """Helper: check the Kefiya Login's TAN toggle."""
    return bool(
        frappe.db.get_value("Kefiya Login", kefiya_login, "enable_tan_authentication")
    )


def _fetch_session(kefiya_logins):
    """A shared FinTS dialog -- but only where every caller knows about it.

    With the TAN toggle off, the transaction import runs through the legacy
    controller, which knows nothing about sessions: it builds its own client
    and opens its own dialog in the constructor. The best-effort extras always
    use the new controller and would leave the session's dialog standing, so
    the legacy import would open a SECOND dialog on the same bank access --
    exactly the double dialog get_fetch_groups exists to avoid, and the one
    banks answer by tearing the connection down.

    So the session is only entered when the whole fetch goes through the
    session-aware controller. In legacy mode every command opens and closes its
    own dialog, as it did before any of this existed.

    The toggle is per Kefiya Login, so the session is entered only when every
    login of the fetch has it on: one legacy login among them would open the
    second dialog this guards against.

    :param kefiya_logins: names of the logins the fetch will touch
    """
    import contextlib

    from kefiya.utils.fints_controller import fints_session

    if not all(_use_tan_authentication(name) for name in kefiya_logins):
        return contextlib.nullcontext()
    return fints_session()


def _get_fints_controller(kefiya_login):
    """Return the appropriate FinTSController class depending on TAN toggle."""
    if _use_tan_authentication(kefiya_login):
        from kefiya.utils.fints_controller import FinTSController
    else:
        from kefiya.utils.fints_controller_legacy import FinTSController
    return FinTSController


@frappe.whitelist()
def import_fints_transactions(kefiya_import, kefiya_login, user_scope):
    """Create payment entries by FinTS transactions.

    :param kefiya_import: kefiya_import doc name
    :param kefiya_login: kefiya_login doc name
    :param user_scope: Current open doctype page
    :type kefiya_import: str
    :type kefiya_login: str
    :type user_scopet: str
    :return: List of max 10 transactions and all new payment entries, or
        {"tan_required": True} when the bank wants a TAN first
    """
    # Permission gate: this contacts the bank and writes Bank Transactions,
    # so it needs write rights on the login -- a whitelisted endpoint is
    # otherwise callable by any logged-in user.
    frappe.has_permission("Kefiya Login", ptype="write",
                          doc=kefiya_login, throw=True)
    from kefiya.utils.fints_controller import TanInteractionRequired

    FinTSController = _get_fints_controller(kefiya_login)
    interactive = {"docname": user_scope, "enabled": True}

    try:
        return FinTSController(kefiya_login, interactive) \
            .import_fints_transactions(kefiya_import)
    except TanInteractionRequired:
        # The TAN prompt went out by socket. Return instead of raising, so the
        # TAN request stored on the login is committed for the prompt's answer
        # (client.resolve_tan_interaction); the form then starts the import again.
        return {"tan_required": True}


@frappe.whitelist()
def import_fints_holdings(kefiya_login, user_scope):
    """Fetch securities holdings (Depot) for a login and store a snapshot.

    :param kefiya_login: kefiya_login doc name
    :param user_scope: current open doctype page (for progress/TAN UI)
    :return: dict with created/updated counts
    """
    frappe.has_permission("Kefiya Login", ptype="write",
                          doc=kefiya_login, throw=True)
    from kefiya.utils.securities import refresh_holdings

    FinTSController = _get_fints_controller(kefiya_login)
    interactive = {"docname": user_scope, "enabled": True}

    controller = FinTSController(kefiya_login, interactive)
    holdings = controller.get_fints_holdings()
    return refresh_holdings(kefiya_login, holdings)


@frappe.whitelist()
def import_depot_holdings(securities_account):
    """Fetch one depot's holdings now, from its form.

    Ignores the once-a-day rhythm of the scheduled fetch: a person pressing
    the button wants the answer now, and may have to confirm a TAN for it.

    :param securities_account: Kefiya Securities Account name
    :return: {"status", "created", "updated", "message"}
    """
    depot = frappe.get_doc("Kefiya Securities Account", securities_account)
    depot.check_permission("write")
    if not depot.kefiya_login:
        frappe.throw(_("This securities account has no bank login. "
                       "Maintain its holdings by hand."))
    frappe.has_permission("Kefiya Login", ptype="write",
                          doc=depot.kefiya_login, throw=True)
    from kefiya.utils.fints_controller import FinTSController
    from kefiya.utils.securities import refresh_one_depot

    controller = FinTSController(
        depot.kefiya_login, {"docname": securities_account, "enabled": True})
    return refresh_one_depot(depot.kefiya_login, depot.as_dict(), controller)


#: What a fetch by hand reads (18.12.2026: "Alles abrufen" beside
#: "Girokonten abrufen", to get the important figures fast).
#:   FETCH_ALL           bookings and everything the bank offers besides
#:   FETCH_TRANSACTIONS  bookings and the balance -- what a transfer is
#:                       checked against -- and nothing else
FETCH_ALL = "all"
FETCH_TRANSACTIONS = "transactions"
FETCH_SCOPES = (FETCH_ALL, FETCH_TRANSACTIONS)


def _fetch_scope(scope):
    return scope if scope in FETCH_SCOPES else FETCH_ALL


@frappe.whitelist()
def get_fetch_groups(include_all: int | str = 0):
    """Group the logins into sets that may be fetched in parallel.

    A collective fetch of 54 logins runs for roughly twelve minutes because it
    is strictly sequential -- one FinTS dialog after the other. Most of that
    time is dialog setup, not data.

    Parallelising *within* one bank access is not safe: FinTS is a single-
    dialog protocol, two dialogs on the same access each trigger their own
    strong authentication and can invalidate each other's stored client state
    (which is exactly the state kefiya shares between sibling logins so that
    one TAN covers the whole bank). Different banks are independent
    counterparties, though, and can be talked to at the same time.

    So the unit of parallelism is the bank access: same BLZ + same FinTS login.
    The caller runs one sequential chain per group and the chains side by side.
    Speed-up is bounded by the largest group, not by the total -- with one bank
    holding forty of the accounts, expect roughly a third off, not a tenth of
    the time.

    Logins excluded from fetching, or without an account IBAN, are left out
    entirely: they would only add failures. So are those their fetch rhythm
    says are not due -- unless ``include_all`` is set: "Alles abrufen" asks
    for every access, loans, guarantees and depots included, whatever their
    rhythm or exclusion says (18.12.2026).

    :return: list of groups, each {"key", "logins": [name, ...]}; no
        credentials are exposed -- the key is a hash, not the login.
    """
    import hashlib

    # Permission gate: frappe.get_list applies the Kefiya Login read
    # permissions and User Permissions, so a caller only ever sees the accesses
    # they may read. No separate has_permission check is needed -- and none
    # would be correct, since a user with partial access should get their part
    # rather than an error.
    rows = frappe.get_list(
        "Kefiya Login",
        fields=["name", "blz", "fints_login", "account_iban", "skip_fetch",
                "account_kind", "fetch_interval_days", "last_fetch_attempt"],
        limit_page_length=0,
    )

    from frappe.utils import cint

    everything = cint(include_all)
    groups = {}
    for row in rows:
        if not row.get("account_iban"):
            continue
        if row.get("skip_fetch") and not everything:
            continue
        # Und was heute nicht an der Reihe ist. Die Volksbank verlangt je
        # Auftrag eine Freigabe in ihrer App, und vierzehn ihrer dreissig
        # Zugaenge hier hatten in 90 Tagen keine einzige Buchung --
        # Geschaeftsanteile, Avale, ruhende Konten. Jeder Lauf kostete fuer
        # sie eine Freigabe und brachte nichts. Siehe fetch_rhythm; von Hand
        # bleibt jedes Konto jederzeit abrufbar.
        if not everything and not fetch_rhythm.due_now(row):
            continue
        # The BLZ alone would merge two different accesses at the same bank,
        # and the FinTS login is a credential -- hash the pair instead of
        # handing it to the browser.
        raw = "{0}|{1}".format(row.get("blz") or "", row.get("fints_login") or "")
        key = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
        groups.setdefault(key, []).append(row["name"])

    # Longest group first: the caller starts it first, so the run is not held
    # up at the end by the one chain that still has forty accounts to go.
    return [
        {"key": key, "logins": logins}
        for key, logins in sorted(
            groups.items(), key=lambda item: -len(item[1]))
    ]


# POST only: it queues a bank fetch, which a GET must not do (no CSRF check,
# and Semgrep's whitelisted-side-effect-on-get). frappe.call posts anyway.
@frappe.whitelist(methods=["POST"])
def start_fetch_group(logins: str | list, user_scope: str | None = None,
                      scope: str | None = None,
                      include_all: int | str = 0):
    """Hand one bank access to a worker and return before it has finished.

    fetch_group talks to the bank for as long as the access has accounts --
    thirty of them on this instance, minutes of it. Called straight from the
    browser that is one HTTP request held open for the whole run, which is a
    gateway timeout waiting to happen and a progress bar that cannot move.

    So the browser starts it and listens instead. The worker publishes one
    event per account as it lands, and a closing one for the group; the run
    panel fills in exactly as it did when it drove the accounts itself.

    The TAN prompt survives the move: frappe.enqueue carries the enqueueing
    user into the job, and the prompt is published to that user, so it reaches
    the same browser.

    :param logins: list of Kefiya Login names, or its JSON form
    :return: {"run": id, "logins": [...]} -- the id every event carries
    """
    if isinstance(logins, str):
        logins = frappe.parse_json(logins)
    if not isinstance(logins, (list, tuple)):
        frappe.throw(_("fetch_group expects a list of logins."))

    ordered = list(dict.fromkeys(str(name) for name in logins if name))
    if not ordered:
        return {"run": None, "logins": []}

    # Same gate as the fetch itself, applied before anything is queued: a
    # caller without write rights must be refused here rather than in a worker
    # whose failure they would never see.
    for name in ordered:
        frappe.has_permission("Kefiya Login", ptype="write", doc=name,
                              throw=True)

    from frappe.utils import cint

    run = frappe.generate_hash(length=12)

    # One run per access at a time, decided on the server. The browser's own
    # guard (run.busy) lives in the page and is gone after a reload or in a
    # second tab, while the worker of the first run goes on for minutes. On
    # 02.12.2026 a reload after a deploy started the collective fetch a second
    # time two minutes into the first: every account was fetched twice, side
    # by side, and eleven Volksbank and Sparkasse accounts ended on
    # "Deadlock found" while both runs wrote the same logins.
    busy = _claim_fetch(ordered, run)
    if busy:
        frappe.throw(
            _("An account fetch is already running for: {0}. Wait until it"
              " has finished, then start again.").format(", ".join(busy)),
            title=_("Fetch already running"))

    try:
        frappe.enqueue(
            "kefiya.utils.client.fetch_group",
            queue="long",
            # An access with thirty accounts and a bank in no hurry. The default
            # 300s killed the run somewhere in the middle, leaving the accounts
            # behind it looking like failures.
            timeout=3600,
            logins=ordered,
            user_scope=user_scope,
            run=run,
            scope=_fetch_scope(scope),
            include_all=cint(include_all),
        )
    except Exception:
        # Not queued, so nothing will ever release it.
        _release_fetch(ordered, run)
        raise
    return {"run": run, "logins": ordered}


#: How long a claimed access stays claimed at most: the job's limit in
#: start_fetch_group (3600 s) and a margin. A worker that is killed cannot
#: release it; the claim then runs out instead of blocking the access for good.
FETCH_LOCK_SECONDS = 3600 + 300


def _fetch_lock_key(login):
    return "kefiya:fetch_running:{0}".format(login)


def _claim_fetch(logins, run):
    """Claim every login for this run -- all of them or none.

    SET NX EX decides and claims in one step, as _claim_send_lock does for a
    send: a read followed by a write would let two clicks both find the
    access free.

    :return: the logins another run holds; empty when this run has them all
    """
    cache = frappe.cache()
    claimed, busy = [], []
    for name in logins:
        if cache.set(cache.make_key(_fetch_lock_key(name)), run,
                     ex=FETCH_LOCK_SECONDS, nx=True):
            claimed.append(name)
        else:
            busy.append(name)
    if busy:
        _release_fetch(claimed, run)
    return busy


def _release_fetch(logins, run):
    """Give back what this run claimed -- and only that.

    A claim that has run out may meanwhile belong to a newer run; deleting it
    would let a third one in beside it.
    """
    cache = frappe.cache()
    for name in logins:
        key = cache.make_key(_fetch_lock_key(name))
        held = cache.get(key)
        if held is not None and frappe.safe_decode(held) == run:
            cache.delete(key)


@frappe.whitelist()
def fetch_group(logins: str | list, user_scope: str | None = None,
                run: str | None = None, scope: str | None = None,
                include_all: int | str = 0):
    """Fetch every login of ONE bank access through a single FinTS dialog.

    The counterpart to get_fetch_groups(): that one says which logins may be
    fetched together, this one does it. All logins of a group share one client
    and one open dialog, so the bank handshake -- several round trips plus
    authentication -- is paid once for the whole access instead of once per
    account.

    A failure of one login does not stop the rest: each is reported on its own,
    the same way the sequential run reports it. That matters more here than in
    a single fetch, because giving up would abandon thirty accounts over one.

    Not a replacement for running the groups side by side: this makes each
    chain shorter, the caller still runs the chains in parallel.

    The access holds one dialog, so a release the bank parks mid-run stops the
    group rather than being overwritten by the next account: see _park_rest.

    :param logins: list of Kefiya Login names, or its JSON form
    :param run: id of a run started by start_fetch_group. Set means somebody is
        listening; the per-account events are published as they land. Absent
        means a synchronous caller wants the return value and nothing else.
    :return: {"results": {login: summary}, "failed": {login: message}}
    """
    if isinstance(logins, str):
        logins = frappe.parse_json(logins)
    if not isinstance(logins, (list, tuple)):
        frappe.throw(_("fetch_group expects a list of logins."))

    # Deduplicate while keeping the order: the same login twice would fetch and
    # import it twice.
    ordered = list(dict.fromkeys(str(name) for name in logins if name))

    # A worker inherits the user but not their language: frappe.local.lang
    # stays at the system default, so every _() in here answered in English
    # while the same string on the same site translates fine for a request.
    # The fetch panel read half German, half English again, and this time the
    # translation was not missing -- it was never asked for.
    _speak_the_users_language()

    results = {}
    failed = {}

    held = None

    try:
        with _fetch_session(ordered):
            for name in ordered:
                # The bank is waiting for a release on an earlier account of this
                # same access, and the access holds ONE dialog: fetching on would
                # open a second and overwrite the parked challenge, so the release
                # the user gives would belong to a dialog that no longer exists.
                if held:
                    results[name] = _not_attempted(held)
                    _say(run, name, results[name])
                    continue

                # Hat das vorige Konto eine Freigabe gekostet, bekommt der Nutzer
                # Luft, bevor dieses die naechste verlangt. Ohne das folgte die
                # naechste Anfrage in der Sekunde der vorigen Freigabe -- am
                # 28.09.2026 zwoelf Sekunden nach der letzten, waehrend das
                # Telefon noch in der Hand lag. Siehe release_pacing; ohne
                # Freigabe im Lauf ist die Wartezeit null und hier passiert
                # nichts.
                luft = release_pacing.seconds_to_wait(release_pacing.last_release())
                if luft > 0:
                    time.sleep(luft)

                try:
                    results[name] = fetch_all(
                        name, user_scope, fetch_scope=scope,
                        include_all=include_all)
                    if results[name].get("tan_required"):
                        held = name
                    _say(run, name, results[name])
                except Exception as exc:
                    failed[name] = str(exc)
                    _say(run, name, None, str(exc))
                    # Discard this login's partial work before moving on. Without
                    # it the next successful login commits the failed one's leftovers
                    # too -- an empty draft Kefiya Import and half-written login
                    # state. The scheduler solves the same problem the same way in
                    # _recover_from_failed_login; the rollback drops the Error Log
                    # as well, hence the explicit commit after it.
                    try:
                        frappe.db.rollback()
                    except Exception:
                        pass
                    frappe.log_error(
                        title="Kefiya fetch_group: {0}".format(name)[:140],
                        message=frappe.get_traceback(),
                        reference_doctype="Kefiya Login",
                        reference_name=name,
                    )
                    try:
                        frappe.db.commit()
                    except Exception:
                        pass

        if run:
            frappe.publish_realtime(
                "kefiya_fetch_group_done",
                {"run": run, "held": held, "count": len(ordered)},
                user=frappe.session.user)

        return {"results": results, "failed": failed}
    finally:
        # The claim start_fetch_group took for this run, given back however
        # the run ended. A synchronous caller (no run) claimed nothing.
        if run:
            _release_fetch(ordered, run)


def _speak_the_users_language():
    """Set the language of the user this job was queued for.

    Never raises: a job that cannot read a preference should answer in the
    site's language, not fail a fetch that is about to talk to a bank.
    """
    try:
        lang = frappe.db.get_value("User", frappe.session.user, "language")
        if lang:
            frappe.local.lang = lang
    except Exception:
        pass


def _not_attempted(held):
    """The summary for an account the group never got to.

    Shaped like a real one so the panel needs no special case, and marked
    tan_required so the retry link picks it up with the account it is waiting
    on: those two belong to the same second attempt.
    """
    return {
        "transactions": {"status": "tan_required"},
        "tan_required": True,
        "message": _(
            "Not attempted -- {0} is waiting for a release, and this bank"
            " access holds one dialog at a time."
        ).format(held),
        "errors": [],
    }


def _say(run, login, summary, error=None):
    """Publish what just happened to one account of a running group.

    Never raises: a realtime hiccup must not take down a fetch that has already
    talked to the bank. The panel would miss a line; the bookings are safe
    either way, and the run's closing event carries the count to compare
    against.
    """
    if not run:
        return
    payload = {"run": run, "login": login, "summary": summary,
               "error": error,
               # When this account was done, in site time: the log shows
               # it per account.
               "at": str(frappe.utils.now_datetime())[:19]}
    try:
        frappe.as_json(payload)
    except Exception:
        # Written down once per run, with the type that failed: until the
        # cause is known, this is the only place it shows.
        if not frappe.flags.get("kefiya_progress_unserialisable"):
            frappe.flags.kefiya_progress_unserialisable = True
            frappe.log_error(
                title="Kefiya: fetch progress could not be serialised",
                message="login={0}\n\n{1}".format(
                    login, frappe.get_traceback()),
                reference_doctype="Kefiya Login", reference_name=login)
    try:
        # Anything the browser cannot be sent as JSON goes as text. On
        # 23. and 25.11.2026 not one progress event of a collective fetch
        # reached the page: the server fetched every account, the panel
        # waited ten minutes and then reported all of them as failed
        # ("Der Hintergrundlauf meldet sich nicht mehr"). A summary that
        # could not be serialised made publish_realtime raise, and the
        # except below swallowed it -- the line the page lives on.
        payload = json.loads(json.dumps(payload, default=str))
    except Exception:
        payload = {"run": run, "login": login, "summary": None,
                   "error": error or _("The result could not be shown.")}
    try:
        frappe.publish_realtime("kefiya_fetch_progress", payload,
                                user=frappe.session.user)
    except Exception:
        try:
            frappe.log_error(
                title="Kefiya: fetch progress not published",
                message="login={0}\n\n{1}".format(
                    login, frappe.get_traceback()),
                reference_doctype="Kefiya Login", reference_name=login)
        except Exception:
            pass


#: How long a release the bank asked for counts as still open. Banks keep a
#: decoupled challenge for minutes; past this the send lock has expired too.
RELEASE_STILL_OPEN_MINUTES = 15


def _already_on_its_way(kefiya_login, transfer_name):
    """What to say when a send of this order is still under way.

    "A transfer for this document is already in progress." was all a person
    got -- in English, as "Transfer failed", for an order that had not
    failed at all: on 18.11.2026 the bank had asked for a release in its app,
    the page had waited three minutes for it, and the next press of Send ran
    into the lock that keeps one order from going out twice.

    Where the bank is still waiting for that release, the answer is the
    release again: the page goes back to waiting for it, and the order is
    marked sent the moment the bank confirms. Nothing is sent a second time.
    Otherwise it says how long the lock holds.
    """
    from frappe.utils import cint, get_datetime, now_datetime

    row = frappe.db.get_value(
        "Kefiya Login", kefiya_login,
        ["stored_tan_state", "stored_tan_state_decoupled",
         "tan_state_updated"], as_dict=True) or {}
    parked_at = row.get("tan_state_updated")
    if row.get("stored_tan_state") and cint(
            row.get("stored_tan_state_decoupled")) and parked_at and (
            now_datetime() - get_datetime(parked_at)).total_seconds() \
            < RELEASE_STILL_OPEN_MINUTES * 60:
        return {"status": "tan_required", "decoupled": True,
                "docname": kefiya_login, "still_waiting": True,
                "message": _(
                    "{0} is waiting for your release in the banking app"
                    " (requested at {1}). Release it there -- the order is"
                    " marked as sent as soon as the bank confirms. It is not"
                    " sent a second time."
                ).format(transfer_name, frappe.utils.format_time(
                    get_datetime(parked_at)))}
    return {"status": "error", "message": _(
        "{0} is already being sent. Wait until that send has finished; the"
        " lock against sending it twice ends after ten minutes at the"
        " latest. Before sending again, check in your online banking whether"
        " the order arrived."
    ).format(transfer_name)}


def _claim_send_lock(lock_key, seconds=600):
    """Claim a send lock atomically, or report that someone else holds it.

    The previous shape was a read followed by a write::

        if frappe.cache().get_value(key): refuse
        ...
        frappe.cache().set_value(key, user)

    Between those two lines sits a window in which a second request -- a double
    click, or the outbox and the single send firing together -- finds the key
    free as well. Both then go on and the same transfer is paid twice, which is
    precisely what the lock exists to prevent.

    frappe.cache() is a Redis client, so SET NX EX decides and claims in one
    atomic operation. The key is built with make_key so it stays the same key
    that get_value/delete_value use.

    :return: True if the caller now holds the lock
    """
    cache = frappe.cache()
    return bool(cache.set(
        cache.make_key(lock_key), frappe.session.user, ex=seconds, nx=True))


def _created_transactions(result):
    """The bookings an import actually created.

    Both controllers answer with {"transactions": [...], "payments": [...]},
    where "payments" are the Bank Transactions that were created and
    "transactions" is the raw material they were built from. A list is accepted
    as well so a future controller returning one is counted, not miscounted.
    """
    if not result:
        return []
    if isinstance(result, dict):
        return result.get("payments") or []
    if isinstance(result, (list, tuple)):
        return list(result)
    return []


#: How long a release request for the pending read keeps the nightly run
#: from asking again. After that the night tries once more -- the bank may
#: have stopped asking.
PENDING_RELEASE_MEMORY_DAYS = 30


def _pending_wants_release(kefiya_login):
    """Did the bank ask for a release for this login's pending read lately?

    Read off the login's timeline, where FinTSController._note_read_release
    writes every such request -- by hand or at night. Never raises; in
    doubt the read is made, as before.
    """
    try:
        from frappe.utils import add_days, now_datetime

        return bool(frappe.db.exists("Comment", {
            "reference_doctype": "Kefiya Login",
            "reference_name": kefiya_login,
            "comment_type": "Info",
            "content": ("like", "%read=pending_transactions%"),
            "creation": (">=", add_days(now_datetime(),
                                        -PENDING_RELEASE_MEMORY_DAYS)),
        }))
    except Exception:
        return False


def _pending_already_in_hand(kefiya_login):
    """Did this run's booked fetch bring the pending entries along?

    Then reading them costs no request and no release, at night as well
    (FinTSController._keep_pending_from).
    """
    try:
        kept = frappe.flags.get("kefiya_pending_from_import") or {}
        return kefiya_login in kept
    except Exception:
        return False


def _speak_the_sites_language():
    """Set the site's language for a job nobody queued by hand.

    The scheduler runs as Administrator, without a language of its own, so
    every _() in the nightly run answered in English: the timeline of a
    login read "The bank delivered no bookings" in the morning and "Die
    Bank hat keine Umsaetze geliefert" after a fetch by hand (24.11.2026).
    Never raises.
    """
    try:
        lang = frappe.db.get_single_value("System Settings", "language")
        if lang:
            frappe.local.lang = lang
    except Exception:
        pass


def _optional_fetch(summary, key, label, fn):
    """Run one best-effort extra fetch, telling absent from broken apart.

    A bank that does not offer a segment is not a malfunction: python-fints
    raises FinTSUnsupportedOperation ("bank supports ()"), which used to be
    logged like any other failure. One collective run produced dozens of Error
    Log entries that way -- 24 for credit cards alone -- burying the failures
    that do need attention. Unsupported segments are now recorded on the
    summary and skipped silently; everything else is still logged in full.

    :param summary: the fetch_all result dict, mutated in place
    :param key: summary key to fill
    :param label: short name used in summary["errors"] / ["unsupported"]
    :param fn: zero-argument callable performing the fetch
    :return: the fetch result, or None when skipped or failed
    """
    try:
        from fints.exceptions import FinTSUnsupportedOperation
    except Exception:
        FinTSUnsupportedOperation = ()

    try:
        return fn()
    except Exception as exc:
        if FinTSUnsupportedOperation and isinstance(
                exc, FinTSUnsupportedOperation):
            summary.setdefault("unsupported", []).append(label)
            return None
        if _is_refused_by_the_bank(exc):
            summary.setdefault("unsupported", []).append(label)
            # The bank's own words where it gave them, for the fetch log.
            said = "; ".join(getattr(exc, "said", None) or [])
            summary.setdefault("unsupported_details", {})[label] = said or _(
                "the bank refuses this query for this account")
            return None
        summary["errors"].append(label)
        # The label alone says WHICH retrieval failed, never why -- the reason
        # sat in the Error Log, where nobody running a collective fetch looks.
        # The log in the browser asks for a reason per account, so one short,
        # masked line travels with the summary; the full traceback stays in the
        # Error Log as before.
        summary.setdefault("error_details", {})[label] = _short_reason(exc)
        frappe.log_error(
            title="Kefiya fetch_all: {0} failed".format(label),
            message=frappe.get_traceback(),
        )
        return None


def _is_refused_by_the_bank(exc):
    """Did the bank simply decline the request, rather than anything breaking?

    python-fints turns response code 9010 -- the bank's generic "cannot process
    this order" -- into FinTSClientError("Error during dialog initialization,
    could not fetch BPD. Please check that you passed the correct bank
    identifier..."), no matter which segment was refused. The message is about
    the wrong thing entirely: nothing is wrong with the bank identifier and the
    dialog is not broken. In one collective run this single misreading produced
    24 Error Log entries and told the user that every account had a defective
    connection, when the truth was that none of them is a securities account
    and none of them offers electronic statements.

    That the dialog survives is not an assumption: every retrieval AFTER the
    refused one answered normally in the same session.
    """
    # The bestand queries (standing orders, dated transfers) say it in so
    # many words: a 9xxx answer to the segment, raised as BankRefusedQuery so
    # "refused" and "holds nothing" read differently. Read here as what it
    # is. Logged as a failure, it put 13 Error Log entries a night there for
    # accounts that simply do not offer these queries ("9380 Berechtigung
    # fuer diesen Geschaeftsvorfall nicht ausreichend", 19.11.2026).
    try:
        from kefiya.utils.bank_held_orders import BankRefusedQuery
        if isinstance(exc, BankRefusedQuery):
            return True
    except Exception:
        pass
    try:
        from fints.exceptions import (
            FinTSClientError, FinTSClientPINError, FinTSSCARequiredError,
        )
    except Exception:
        return False
    # Both of these are FinTSClientError subclasses and neither is a refusal:
    # a blocked PIN or a demand for strong authentication has to stay loud.
    if isinstance(exc, (FinTSClientPINError, FinTSSCARequiredError)):
        return False
    if not isinstance(exc, FinTSClientError):
        return False
    return "could not fetch BPD" in str(exc)


def _short_reason(exc, limit=180):
    """One readable line for the UI -- without account identifiers in it.

    An exception message from the bank can quote the account it was about, and
    a fetch report is exactly the place where an IBAN must not appear in full.
    Anything that looks like an IBAN or an account number is reduced to its
    last four digits, the same rule the rest of the app follows.
    """
    import re

    text = " ".join(str(exc or "").split()) or exc.__class__.__name__

    def _mask_iban(match):
        token = match.group(0)
        return "..." + token[-4:]

    text = re.sub(r"\b[A-Z]{2}\d{2}[A-Za-z0-9]{8,26}\b", _mask_iban, text)
    text = re.sub(r"\b\d{8,}\b", _mask_iban, text)

    if len(text) > limit:
        text = text[:limit - 1].rstrip() + "…"
    return text


@frappe.whitelist()
def fetch_all(kefiya_login: str, user_scope: str | None = None,
              fetch_scope: str | None = None, include_all: int | str = 0):
    """Fetch everything the bank offers for one login in a single action.

    Runs the real transaction import first (the "Umsaetze"), then best-effort
    fetches balance, standing orders / scheduled debits, the statement/document
    list and credit-card transactions. Every extra fetch is wrapped so that a
    failure of one (or a bank that does not support it) never aborts the others
    or the transaction import. Standing orders are additionally fed into the
    Kefiya Planned Payment forecast table.

    A single confirmation/TAN covers the session because the login's stored
    client state is shared across the calls.

    :return: dict summary {transactions, balance, planned, statements,
        credit_card, errors}
    """
    # One dialog for the whole fetch. Without this every one of the five
    # retrievals below builds its own controller and opens its own dialog:
    # handshake, authentication, one command, HKEND -- five times, for one
    # login. Inside the session they share a client and a standing dialog,
    # and a caller that wraps several logins of the same bank access (see
    # fetch_group) pays the handshake once for all of them.
    with _fetch_session([kefiya_login]):
        from frappe.utils import now_datetime
        from kefiya.utils.import_bank_transaction import resolve_incremental_from_date

        # Permission gate: a user-triggered bank fetch that creates Bank
        # Transactions / Payment Entries must hold write rights on the login.
        frappe.has_permission("Kefiya Login", ptype="write",
                              doc=kefiya_login, throw=True)

        from frappe.utils import cint

        # "Vom Abruf ausnehmen" holds for every run but the one that asks for
        # everything (include_all, "Alles abrufen").
        if not cint(include_all) and frappe.db.get_value(
                "Kefiya Login", kefiya_login, "skip_fetch"):
            return {
                "transactions": {"status": "skipped"},
                "skipped": True,
                "errors": [],
            }

        # A transfer on this access is waiting for its release: a fetch now
        # would open a second dialog and the bank would drop the release with
        # the first (access_guard, measured 16.12.2026).
        from kefiya.utils import access_guard

        if access_guard.send_activity_on_access(kefiya_login):
            return access_guard.skipped_for_send()

        scope = user_scope or kefiya_login
        summary = {
            "transactions": None,
            "balance": None,
            "planned": None,
            "statements": None,
            "credit_card": None,
            # What was asked for: everything, or the bookings and the balance.
            "scope": _fetch_scope(fetch_scope),
            # So the log can say what this account is, and the reader can see
            # why a guarantee or a share deposit reports no running balance.
            "account_kind": account_kind.kind_of(kefiya_login),
            # And whether the books agree with the bank about that. Only set
            # when they do not, so the log stays quiet on the normal case.
            "ledger_complaint": account_classification.ledger_complaint(
                kefiya_login),
            "errors": [],
        }

        bank_account, allowed_days = (frappe.db.get_value(
            "Kefiya Login", kefiya_login,
            ["bank_account", "allowed_sync_days_in_past"]
        ) or (None, None))

        # 1) Transactions (the primary purpose: "aktuelle Umsaetze abrufen").
        #    A failure here IS reported to the user (unlike the best-effort extras).
        kefiya_import = frappe.get_doc({
            "doctype": "Kefiya Import",
            "kefiya_login": kefiya_login,
            "from_date": resolve_incremental_from_date(bank_account, allowed_days),
            "to_date": now_datetime().date(),
        })
        kefiya_import.save()
        try:
            new_txns = import_fints_transactions(
                kefiya_import.name, kefiya_login, scope)
        except Exception as e:
            # A TAN/SCA request raises TanInteractionRequired after the interactive
            # socket event was already published, so the caller (form or cockpit)
            # can prompt for the TAN. Report it as a status instead of a raw error
            # and stop here: nothing else can be fetched until the session is
            # authenticated. Any other error is surfaced truthfully.
            try:
                from kefiya.utils.fints_controller import TanInteractionRequired
            except Exception:
                TanInteractionRequired = ()
            if TanInteractionRequired and isinstance(e, TanInteractionRequired):
                # Returning normally is what keeps the parked challenge alive -- a
                # re-raise would fail the request and roll the login's TAN state
                # back with it. The flip side is that this draft import is no
                # longer discarded by that rollback: nothing was fetched into it,
                # so remove it here instead of leaving one empty draft per attempt.
                try:
                    frappe.delete_doc(
                        "Kefiya Import", kefiya_import.name,
                        ignore_permissions=True, delete_permanently=True)
                except Exception:
                    frappe.log_error(
                        title="Kefiya: removing empty import failed",
                        message=frappe.get_traceback(),
                    )
                summary["transactions"] = {"status": "tan_required"}
                summary["tan_required"] = True
                summary["message"] = str(e)
                return summary
            raise
        # import_fints_transactions answers with a DICT --
        # {"transactions": [...], "payments": [...]} -- so len() of it counted
        # its two keys. Every account in the collective log therefore reported
        # "2 neu", whether the bank had sent nothing or eighteen bookings. The
        # bookings that were actually created are the "payments".
        created = _created_transactions(new_txns)
        summary["transactions"] = {
            "import": kefiya_import.name,
            "new_count": len(created),
        }

        return fetch_extras(
            kefiya_login, kefiya_import, summary, user_scope=scope,
            only_balance=_fetch_scope(fetch_scope) == FETCH_TRANSACTIONS)


def fetch_extras(kefiya_login, kefiya_import, summary, include_depots=True,
                 user_scope=None, only_balance=False):
    """Everything a fetch reads besides the bookings, best effort each.

    Balance, pending entries, depot, dated debits and transfers, standing
    orders, statements, credit card, limit and what the bank allows. Each
    read is its own _optional_fetch: one that fails or that the bank refuses
    costs only itself.

    Shared by the fetch by hand (fetch_all) and the nightly run
    (kefiya_schedule). Where the bank wants a release for a read, the read
    is given up and noted as refused -- which is exactly what an unattended
    run needs (rule given on 18.11.2026: "fetch everything at night that
    works without a TAN"). One exception, by hand only: the pending entries
    wait for a decoupled release (rule of 23.11.2026, see
    FinTSController._pending_read).

    :param include_depots: False where the caller fetches the depots by its
        own rhythm, as the nightly run does (_fetch_due_depots)
    :param only_balance: the balance and nothing else -- "Girokonten
        abrufen" (FETCH_TRANSACTIONS) wants the bookings and what a transfer
        is checked against, fast
    :param user_scope: the page of a fetch by hand; None when unattended
    :return: the summary, filled in
    """
    from frappe.utils import now_datetime

    # The FinTS-capability reads (balance, scheduled debits, statements, credit
    # card) live on the new FinTSController regardless of the TAN toggle.
    from kefiya.utils.fints_controller import FinTSController as FetchCtl
    from kefiya.utils.fints_controller import _to_jsonable

    from kefiya.utils import fetch_persistence

    # 2) Balance incl. credit line -> Bank Account (best effort).
    def _fetch_balance():
        rows = _to_jsonable(FetchCtl(kefiya_login).get_fints_balance())
        stored = fetch_persistence.store_balance(
            kefiya_login, rows if isinstance(rows, list) else [])
        stored["rows"] = rows
        # The same number, counted backwards over the bookings that were
        # just fetched: each of them gets the balance as it stood after it.
        # Runs here and not in store_balance because only the caller knows
        # which window the bank was asked for -- outside that window the
        # backward count has no guarantee of being gap-free.
        if stored.get("stored"):
            stored["running"] = fetch_persistence.apply_running_balance(
                kefiya_login, stored.get("balance"),
                balance_date=stored.get("balance_date"),
                from_date=kefiya_import.from_date)
        return stored

    summary["balance"] = _optional_fetch(
        summary, "balance", "balance", _fetch_balance)
    # Stored either way; shown only to whoever may see balances. The log
    # still says that it was stored, so a missing balance is not mistaken
    # for a failed fetch.
    from kefiya.utils.balance_visibility import may_see_balances

    if summary["balance"] and not may_see_balances():
        summary["balance"] = {
            "stored": summary["balance"].get("stored"),
            "reason": summary["balance"].get("reason"),
            "hidden": 1,
        }
    if only_balance:
        return summary

    # 2b) Pending entries (vorgemerkte Umsaetze) -> the forecast table.
    #     A pending entry is a payment the bank accepted but has not booked
    #     -- which is what Kefiya Planned Payment is for, and why its
    #     payment_kind already carries a "Pending" option. Keeping them
    #     there rather than as Bank Transaction drafts is also what makes
    #     the reconciliation work by itself: when the booking finally
    #     arrives, match_on_bank_transaction() removes the planned record it
    #     fulfils, so the same payment is never counted twice.
    def _fetch_pending():
        from kefiya.utils.planned_payment import (
            PENDING_KIND, normalize_pending_entries,
            refresh_planned_payments,
        )

        # By hand, somebody is there to release the pending read where the
        # bank wants that (FinTSController._pending_read); at night nobody is.
        if user_scope:
            pending_ctl = FetchCtl(kefiya_login,
                                   {"docname": user_scope, "enabled": True})
        else:
            pending_ctl = FetchCtl(kefiya_login)
        entries = pending_ctl.get_fints_pending_transactions()
        norm = normalize_pending_entries(entries)
        result = refresh_planned_payments(
            kefiya_login, norm["items"], payment_kinds=(PENDING_KIND,))
        result["skipped"] = norm["skipped"]
        return result

    # At night, not where the bank asks for a release for it: it pushes the
    # request to the phone anyway, and nobody answers it. On 24.11.2026
    # eleven Volksbank accounts did that between 06:01 and 07:02. The rule
    # given that day: "nachts weglassen". The pending entries already on
    # file stay as they are -- an empty answer would cancel them.
    if not user_scope and _pending_wants_release(kefiya_login) \
            and not _pending_already_in_hand(kefiya_login):
        summary.setdefault("unsupported", []).append("pending_transactions")
        summary.setdefault("unsupported_details", {})[
            "pending_transactions"] = _(
                "left out at night: the bank asks for a release for it")
        summary["pending"] = None
    else:
        summary["pending"] = _optional_fetch(
            summary, "pending", "pending_transactions", _fetch_pending)

    # 2c) Securities holdings (Depot) -> Kefiya Security Holding.
    def _fetch_holdings():
        from kefiya.utils.securities import refresh_holdings

        holdings = FetchCtl(kefiya_login).get_fints_holdings()
        return refresh_holdings(kefiya_login, holdings)

    summary["holdings"] = _optional_fetch(
        summary, "holdings", "holdings", _fetch_holdings)

    # 2d) Depots that hang off this login by account number. A depot has
    #     no IBAN at most banks, so 2c (which asks the login's own account)
    #     never reaches it. Each depot records its own outcome.
    def _fetch_depots():
        from kefiya.utils.securities import refresh_linked_depots

        return refresh_linked_depots(kefiya_login, FetchCtl)

    if include_depots:
        summary["depots"] = _optional_fetch(
            summary, "depots", "securities_accounts", _fetch_depots)

    # 3) Standing orders / scheduled debits -> forecast table (best effort).
    def _fetch_planned():
        from kefiya.utils.planned_payment import (
            DEBIT_FETCH_KINDS, normalize_scheduled_debits,
            refresh_planned_payments,
        )
        raw = _to_jsonable(FetchCtl(kefiya_login).get_fints_scheduled_debits())
        norm = normalize_scheduled_debits(raw if isinstance(raw, list) else [])
        # Scoped: without it this sweep would cancel the pending entries
        # written just above, and the next one would cancel these back.
        # And only the kind it writes: the dated transfers below are
        # "Scheduled Transfer", and a sweep over both cancelled them.
        planned = refresh_planned_payments(
            kefiya_login, norm["items"],
            payment_kinds=DEBIT_FETCH_KINDS)
        planned["skipped"] = norm["skipped"]
        return planned

    summary["planned"] = _optional_fetch(
        summary, "planned", "scheduled_debits", _fetch_planned)

    # 3b) The dated TRANSFERS the bank holds (HKCSB) -> forecast table.
    #     The step above asks for dated direct debits, which a payer
    #     never has -- the forecast stayed empty at every bank while
    #     StarMoney listed the same accounts' dated transfers.
    def _fetch_scheduled_transfers():
        from kefiya.utils import scheduled_transfers
        from kefiya.utils.planned_payment import refresh_planned_payments

        segments = FetchCtl(kefiya_login).get_fints_scheduled_transfers()
        norm = scheduled_transfers.items_from(segments)
        result = refresh_planned_payments(
            kefiya_login, norm["items"],
            payment_kinds=(scheduled_transfers.KIND,))
        result["skipped"] = norm["skipped"]
        return result

    summary["scheduled_transfers"] = _optional_fetch(
        summary, "scheduled_transfers", "scheduled_transfers",
        _fetch_scheduled_transfers)

    # 3c) The standing orders the bank holds (HKCDB) -> forecast table,
    #     one row per execution in the coming month. The schedule is read
    #     by shape and still unconfirmed against a real answer; the raw
    #     group stays on each order, and the bank's answer is written
    #     down on the login (standing_order_evidence).
    def _fetch_standing_orders():
        from kefiya.utils import bank_held_orders
        from kefiya.utils.planned_payment import refresh_planned_payments

        rows = _to_jsonable(
            FetchCtl(kefiya_login).get_fints_standing_orders())
        rows = rows if isinstance(rows, list) else []
        norm = bank_held_orders.items_from(rows, now_datetime().date())
        result = refresh_planned_payments(
            kefiya_login, norm["items"],
            payment_kinds=(bank_held_orders.KIND,))
        result.update({
            "count": len(rows),
            "skipped": norm["skipped"],
            "orders": rows,
            # Until the schedule's field order is confirmed against real
            # orders, say so rather than let a number imply certainty.
            "schedule_confirmed": False,
        })
        # And onto file, as Kefiya Standing Order with execution_mode
        # Bank -- where the outgoing payments show them next to the ones
        # kept here. Its own failure must not cost the forecast above.
        try:
            from kefiya.utils import bank_standing_orders

            result["on_file"] = bank_standing_orders.sync(
                kefiya_login, rows)
        except Exception:
            frappe.log_error(
                title="Kefiya: bank standing orders not put on file",
                message=frappe.get_traceback())
        return result

    # Standing orders are a different business transaction from the
    # scheduled debits above, and were never asked for at all.
    summary["standing_orders"] = _optional_fetch(
        summary, "standing_orders", "standing_orders",
        _fetch_standing_orders)

    # 3d) One payment, one line. What the bank just reported replaces the
    #     lines of lower stages that are the same payment -- the plan,
    #     the invoice, our own order -- so the preview counts it once.
    def _apply_stages():
        from kefiya.utils.planned_payment import apply_stage_ladder

        return apply_stage_ladder()

    summary["stages"] = _optional_fetch(
        summary, "stages", "forecast_stages", _apply_stages)

    # 4) Electronic statements -> the documents themselves, attached to the
    #    login. The list alone only says which ones exist; each has to be
    #    fetched separately.
    def _fetch_statements():
        controller = FetchCtl(kefiya_login)
        try:
            listing = controller.get_fints_statements()
        except Exception as exc:
            # No overview (HKKAU) is not the same as no statements: the
            # Sparkassen measured here hand them out by HKEKA alone. The
            # download asks for "the next one" then, and that answer -- not
            # the missing overview -- decides whether the account offers
            # statements at all.
            from fints.exceptions import FinTSUnsupportedOperation

            if not isinstance(exc, FinTSUnsupportedOperation):
                raise
            listing = []
        return fetch_persistence.download_statements(
            controller, kefiya_login,
            listing if isinstance(listing, list) else [])

    summary["statements"] = _optional_fetch(
        summary, "statements", "statements", _fetch_statements)

    # 5) Credit-card transactions -> Bank Transactions, same as a booking.
    def _fetch_credit_card():
        cc = _to_jsonable(
            FetchCtl(kefiya_login).get_fints_credit_card_transactions())
        return fetch_persistence.store_credit_card_transactions(
            kefiya_login, cc if isinstance(cc, list) else [])

    summary["credit_card"] = _optional_fetch(
        summary, "credit_card", "credit_card", _fetch_credit_card)

    # 6) What the bank lets this account transfer. No extra command: the
    #    limit rides on the account information sent at logon, so reading
    #    it inside the shared session costs nothing -- and a limit read
    #    once and never again is the one that silently goes stale and
    #    starts rejecting payment runs.
    def _fetch_limit():
        from kefiya.utils.transfer_limit import refresh_transfer_limit

        return refresh_transfer_limit(
            kefiya_login, controller=FetchCtl(kefiya_login))

    summary["transfer_limit"] = _optional_fetch(
        summary, "transfer_limit", "transfer_limit", _fetch_limit)

    # 7) What the bank ALLOWS on each account -- same segment as the limit,
    #    same free ride inside the shared session. Read every time for the
    #    same reason: a bank that enables (or withdraws) a transaction on
    #    an account says so at the next logon and nowhere else, so a list
    #    read once would keep hiding a button the bank has since offered.
    def _fetch_capabilities():
        from kefiya.utils.account_capabilities import (
            refresh_account_capabilities,
        )

        return refresh_account_capabilities(
            kefiya_login, controller=FetchCtl(kefiya_login))

    summary["capabilities"] = _optional_fetch(
        summary, "capabilities", "account_capabilities",
        _fetch_capabilities)

    return summary


@frappe.whitelist()
def submit_payment_request_via_fints(payment_request_name: str, user_scope: str,
                                      confirmed: int | str | bool = 0,
                                      instant_payment: int | str | bool = 0):
    """Prepare a SEPA credit transfer (pain.001) for an Outward Payment Request
    and submit it directly via FinTS -- no manual file upload.

    Money movement stays human-in-the-loop: the caller must pass
    ``confirmed=1`` (set only after an explicit user confirmation dialog), and
    the bank's TAN is supplied by the user (the UI prompts via the realtime TAN
    handler, then calls ``send_transfer_tan``). This never sends money on its
    own.

    :return: {"status": "submitted" | "tan_required" | "error", ...}
    """
    from frappe.utils import cint

    # Hard gate: never reach sepa_transfer without explicit confirmation.
    if not cint(confirmed):
        return {"status": "error", "message": _(
            "Transfer not confirmed. Money is only sent after explicit"
            " confirmation."
        )}

    # Permission gate: whitelisted endpoints are callable by any logged-in user,
    # so a money-moving transfer must require submit rights on the Payment
    # Request (and read rights on the paying Kefiya Login below).
    frappe.has_permission(
        "Payment Request", ptype="submit",
        doc=payment_request_name, throw=True)

    from kefiya.events.hammer_script.payment_request_on_submit import (
        _build_sepa_xml,
    )

    pr = frappe.get_doc("Payment Request", payment_request_name)
    if pr.payment_request_type != "Outward":
        return {"status": "error",
                "message": _("Only Outward Payment Requests can be paid out.")}
    if pr.docstatus != 1:
        return {"status": "error",
                "message": _("Payment Request must be submitted before payout.")}
    if not pr.company_bank_account:
        return {"status": "error",
                "message": _("Payment Request has no company bank account.")}

    # B2: guard against double submission (double click / retry). The claim
    # itself happens further down, immediately before the bank is contacted --
    # atomically, and after the checks that can still refuse the payout, so a
    # refused attempt does not block a retry for ten minutes.
    lock_key = "kefiya_transfer:" + payment_request_name

    # B7: the company bank account must map to exactly one Kefiya Login.
    logins = frappe.get_all(
        "Kefiya Login",
        filters={"bank_account": pr.company_bank_account},
        pluck="name",
    )
    if len(logins) != 1:
        return {"status": "error", "message": _(
            "Expected exactly one Kefiya Login for bank account {0}, found {1}."
        ).format(pr.company_bank_account, len(logins))}
    kefiya_login = logins[0]

    xml_content, error = _build_sepa_xml(payment_request_name)
    if error:
        return {"status": "error", "message": error}
    if not xml_content:
        return {"status": "error", "message": _("Failed to generate SEPA XML.")}

    # B8: audit every attempt to move money before contacting the bank.
    frappe.logger("kefiya").info(
        "SEPA transfer attempt: pr=%s login=%s user=%s",
        payment_request_name, kefiya_login, frappe.session.user,
    )
    # A fetch on the same bank access would take the release with it: the
    # bank keeps one dialog per access (access_guard). Nothing is sent yet.
    from kefiya.utils import access_guard

    if access_guard.fetch_running_on_access(kefiya_login):
        return access_guard.fetch_running_answer(kefiya_login)
    access_guard.note_send_activity(kefiya_login)
    if not _claim_send_lock(lock_key):
        return {"status": "error", "message": _(
            "A transfer for this Payment Request is already in progress."
        )}

    # Transfers always require strong authentication (PSD2), so always use the
    # TAN-capable controller regardless of the import-mode setting.
    from kefiya.utils.fints_controller import FinTSController
    interactive = {"docname": user_scope, "enabled": True}
    try:
        controller = FinTSController(kefiya_login, interactive)
        result = controller.submit_sepa_transfer(
            xml_content, instant_payment=instant_payment,
            payment_reference=payment_request_name)
    except Exception:
        # release the lock on hard failure so the user can retry deliberately;
        # the audit log + bank statement remain the source of truth.
        frappe.cache().delete_value(lock_key)
        raise
    if (result or {}).get("status") == "submitted":
        from kefiya.utils import followup_fetch

        followup_fetch.note_sent(kefiya_login)
    return result


@frappe.whitelist()
def submit_kefiya_transfer(transfer_name: str, user_scope: str,
                           confirmed: int | str | bool = 0):
    """Send an approved Kefiya Transfer to the bank.

    One payment goes out as a single transfer (HKCCS, or HKIPZ when instant),
    several as one collective order (HKCCM) that needs only a single TAN
    instead of one per payment.

    Recipients are typed in freely here, so the guards the invoice workflow
    would otherwise provide sit on this path instead: the document must be
    submitted (and submit rights are separate from create rights), the caller
    must confirm explicitly, and nothing is sent twice.

    :return: {"status": "submitted" | "tan_required" | "vop_mismatch" | "error"}
    """
    from frappe.utils import cint

    # Hard gate: never reach the bank without an explicit confirmation.
    if not cint(confirmed):
        return {"status": "error", "message": _(
            "Transfer not confirmed. Money is only sent after explicit"
            " confirmation."
        )}

    # Permission gate: sending is a submit-level action on the transfer.
    frappe.has_permission(
        "Kefiya Transfer", ptype="submit", doc=transfer_name, throw=True)

    doc = frappe.get_doc("Kefiya Transfer", transfer_name)
    if doc.docstatus != 1:
        return {"status": "error", "message": _(
            "The transfer must be approved (submitted) before it is sent."
        )}
    if doc.status == "Sent":
        return {"status": "error", "message": _(
            "This transfer was already sent to the bank."
        )}
    if doc.status == "Scheduled at Bank":
        return {"status": "error", "message": _(
            "The bank already holds this transfer for {0}. Change or cancel it"
            " with your bank."
        ).format(frappe.utils.formatdate(doc.execution_date))}

    # An order we manage ourselves must not be paid before its day just
    # because someone pressed send: the date is the whole point of it.
    if _not_due_yet(doc):
        # With the way out attached: the page offers to pay it today
        # (pay_now) instead of leaving the date to be changed by hand.
        return {"status": "error", "not_due_yet": True,
                "names": [transfer_name],
                "due": str(_due_day(doc)),
                "message": _(
            "{0} is due on {1} and is managed here, so it is presented for"
            " release on that day. To pay it now set the execution date to"
            " today; to let the bank hold it, untick \"Manage the due date"
            " ourselves\"."
        ).format(transfer_name, frappe.utils.formatdate(_due_day(doc)))}

    _due_dated_goes_today([doc])
    scheduled = _bank_holds_the_date(doc)
    if scheduled:
        _held_by_the_bank_is_never_instant([doc])

    _instant_refused_goes_ordinary([doc], scheduled)
    unsupported = _refuse_unsupported([doc], scheduled)
    if unsupported:
        return unsupported

    over = _refuse_over_limit([doc])
    if over:
        if scheduled:
            return _keep_here_instead([doc])
        return over
    # And no more than the account holds -- unless the bank keeps the date
    # or a standing order placed it; those the bank refuses itself.
    from kefiya.utils import funds_check

    short = funds_check.check([doc], scheduled)
    if short:
        return short

    # Guard against a double click resending real money. Claimed atomically
    # just before the bank is contacted, see _claim_send_lock.
    lock_key = "kefiya_transfer_doc:" + transfer_name

    pain_xml, control_sum, count = doc.build_pain001()

    # Audit every attempt before contacting the bank.
    frappe.logger("kefiya").info(
        "Kefiya Transfer attempt: doc=%s login=%s count=%s sum=%s user=%s",
        transfer_name, doc.kefiya_login, count, control_sum,
        frappe.session.user,
    )
    # A fetch on the same bank access would take the release with it: the
    # bank keeps one dialog per access (access_guard). Nothing is sent yet.
    from kefiya.utils import access_guard

    if access_guard.fetch_running_on_access(doc.kefiya_login):
        return access_guard.fetch_running_answer(doc.kefiya_login)
    access_guard.note_send_activity(doc.kefiya_login)
    if not _claim_send_lock(lock_key):
        return _already_on_its_way(doc.kefiya_login, transfer_name)

    from kefiya.utils.fints_controller import FinTSController
    interactive = {"docname": user_scope, "enabled": True}
    try:
        controller = FinTSController(doc.kefiya_login, interactive)
        result = controller.submit_sepa_transfer(
            pain_xml,
            instant_payment=cint(doc.instant_payment),
            payment_reference=transfer_name,
            multiple=count > 1,
            control_sum=control_sum if count > 1 else None,
            scheduled=scheduled,
            rebuild_pain=lambda schema: doc.build_pain001(schema=schema)[0],
        )
    except Exception as exc:
        # Release the lock so the user can retry deliberately; the audit log
        # and the bank statement remain the source of truth.
        frappe.cache().delete_value(lock_key)
        if scheduled and _is_unsupported_schedule(exc):
            # The bank cannot file a dated order. Nothing was sent, so the
            # honest outcome is to keep it here and say so -- not to pay it
            # today because the requested date could not be honoured.
            doc.db_set("manage_due_date", 1)
            return {"status": "error",
                    "message": _unsupported_schedule_message(doc)}
        raise

    status = (result or {}).get("status")
    if status == "submitted":
        _mark_sent([doc], result, scheduled)
    elif status == "vop_mismatch":
        doc.db_set("vop_pending", 1)
        _parked_is_not_failed(doc)
    return result


def _mark_sent(docs, result, scheduled):
    """Write down that the bank now holds these orders. One place.

    Three paths end with the bank accepting an order: the single send, the
    outbox batch, and the release of a parked challenge in a later request.
    Only the first two wrote it down. An order released in the banking app
    stayed "Due" on the outgoing page while its money was gone -- and "Due"
    is the one state that invites a second send. See send_transfer_tan.
    """
    task_id = (result or {}).get("task_id")
    from frappe.utils import now_datetime

    for doc in docs:
        doc.db_set("status", "Scheduled at Bank" if scheduled else "Sent")
        # The day the bank took it: a dated order counts against the limit
        # on that day, not on its execution date (transfer_limit).
        doc.db_set("sent_on", now_datetime())
        if task_id:
            doc.db_set("bank_task_id", task_id)
        # What the bank said when it took the order, on the order. Its own
        # field was there all along and nothing wrote it: an instant transfer
        # was marked sent on 30.10.2026, the banking app did not show it, and
        # the bank's answer to the TAN was nowhere to be read. Not the Error
        # Log -- an accepted order is not an error.
        if (result or {}).get("bank_said"):
            doc.db_set("bank_reference", result["bank_said"])
        # The bank holds the order, so the payee check that held it up is
        # answered. Only _release_result cleared this, and an order released
        # with a typed TAN after the payee check kept "payee check open".
        if doc.get("vop_pending"):
            doc.db_set("vop_pending", 0)

    # Money that left now shows up in the bookings in a few minutes: note
    # the accounts for a delayed fetch (followup_fetch). Not for a dated
    # order -- its money moves on its execution date.
    if not scheduled:
        from kefiya.utils import followup_fetch

        followup_fetch.note_sent_for(docs)


def _parked_is_not_failed(doc):
    """An order held at the payee check is not an order that failed.

    A "Failed" left over from an earlier attempt survives the next one --
    db_set on vop_pending does not touch it -- and the list then shows red
    for an order that is approved, unsent and waiting for one confirmation.
    Only that stale state is cleared; Due or On Hold say something this does
    not know better than.
    """
    if doc.status == "Failed":
        doc.db_set("status", "Approved")


def present_due_transfers():
    """Put transfers whose day has come in front of somebody.

    This is the half of "manage the due date ourselves" that actually happens
    on the day. It deliberately does NOT send: a credit transfer needs a TAN,
    and with a decoupled procedure (pushTAN) there is nobody to confirm it at
    four in the morning -- the run would leave a parked challenge behind and
    still not have paid anyone. So the order is marked Due and the people who
    may release it get a ToDo.

    Idempotent: an order already marked Due is not announced twice.

    :return: {"due": int}
    """
    from frappe.utils import formatdate, nowdate

    # A dated order the bank was to hold, still here on or after its day, is
    # an ordinary transfer for today -- presented like any order that is due.
    for name in frappe.get_all(
            "Kefiya Transfer",
            filters={"docstatus": 1, "status": "Approved",
                     "manage_due_date": 0,
                     "execution_date": ("<=", nowdate())},
            pluck="name"):
        frappe.db.set_value("Kefiya Transfer", name, "manage_due_date", 1,
                            update_modified=False)

    names = frappe.get_all(
        "Kefiya Transfer",
        filters={
            "docstatus": 1,
            "status": "Approved",
            "manage_due_date": 1,
            "on_hold": 0,
            "execution_date": ("<=", nowdate()),
        },
        pluck="name",
    )
    # And a dated order whose day to be handed to the bank has come: the
    # bank holds it from then on until its execution date.
    names += [name for name in frappe.get_all(
        "Kefiya Transfer",
        filters={
            "docstatus": 1,
            "status": "Approved",
            "manage_due_date": 0,
            "on_hold": 0,
            "hand_over_on": ("<=", nowdate()),
        },
        pluck="name") if name not in names]
    for name in names:
        doc = frappe.get_doc("Kefiya Transfer", name)
        doc.db_set("status", "Due")
        try:
            _announce_due_transfer(
                doc, formatdate(_due_day(doc) or doc.execution_date))
        except Exception:
            # The status is what the outbox is read from; a failed ToDo must
            # not hide a payment that is due.
            frappe.log_error(
                title="Kefiya: could not announce a due transfer",
                message=frappe.get_traceback(),
                reference_doctype="Kefiya Transfer",
                reference_name=name,
            )

    return {"due": len(names)}


def _announce_due_transfer(doc, due_on):
    """One ToDo per person who may release the transfer."""
    owners = set()
    if doc.owner:
        owners.add(doc.owner)
    if doc.modified_by:
        owners.add(doc.modified_by)

    description = _(
        "Transfer {0} over {1} is due on {2} and needs to be released."
    ).format(doc.name, frappe.utils.fmt_money(doc.total_amount), due_on)

    for owner in owners:
        if frappe.db.exists("ToDo", {
            "reference_type": "Kefiya Transfer",
            "reference_name": doc.name,
            "allocated_to": owner,
            "status": "Open",
        }):
            continue
        frappe.get_doc({
            "doctype": "ToDo",
            "allocated_to": owner,
            "reference_type": "Kefiya Transfer",
            "reference_name": doc.name,
            "date": doc.execution_date,
            "priority": "High",
            "description": description,
        }).insert(ignore_permissions=True)


def _refuse_over_limit(docs):
    """Stop an order the bank would refuse anyway -- and say what to do.

    A bank rejects the WHOLE order when it exceeds the limit, not the part
    above it. Finding that out from a rejection message means a payment run
    that paid nothing, so it is checked here first. The whole selection is
    measured at once: the limit applies to what leaves the account, not to one
    document.

    :return: an error dict to return to the caller, or None when it fits
    """
    from kefiya.utils.transfer_limit import check_batch

    # Counted on the day of sending: a dated order the bank executes later
    # uses up today's limit, not that of its execution date.
    verdict = check_batch(docs, on=frappe.utils.nowdate())
    if verdict["ok"]:
        return None

    # Names and whether a split can be offered, so the page can open the
    # table of proposals right in the refusal (limit_way_out). One order with
    # one payment is what a table of parts can describe.
    return {"status": "error", "over_limit": True,
            "names": [d.name for d in docs],
            "can_split": len(docs) == 1 and len(docs[0].items or []) == 1,
            "limit": verdict.get("limit"),
            "available": verdict.get("available"),
            "message": verdict["reason"] + " " + _(
                "Split it over several days, or reduce it.")}


def _instant_refused_goes_ordinary(docs, scheduled):
    """Send an instant order as an ordinary one where the account refuses
    instant payments but allows ordinary transfers.

    On 23.11.2026 an approved order on a Sparkasse account carrying the
    instant flag was stopped with "Die Bank erlaubt 'Echtzeitueberweisung'
    auf dem Konto ... nicht" -- and stayed stuck until someone found the
    tick. The rule given that day: "wenn Echtzeitueberweisung nicht moeglich
    ist, dann stelle auf normale Ueberweisung um." The form already does
    this for new orders (drop_instant_where_the_bank_refuses_it); an order
    saved before the bank's list was known still carries the flag.

    Only an explicit refusal of the instant transaction counts, and only
    where the ordinary one is NOT refused as well -- otherwise the refusal
    below still speaks. Written onto each order and said out loud.
    """
    from frappe.utils import cint

    from kefiya.utils import account_capabilities as caps

    docs = [d for d in (docs or []) if d]
    instant = [d for d in docs if cint(d.instant_payment)]
    if not instant:
        return []
    bank_account = frappe.db.get_value(
        "Kefiya Login", docs[0].kefiya_login, "bank_account")
    if not bank_account:
        return []
    count = sum(len(d.items or []) for d in docs)
    wanted = caps.required_capability(
        payment_count=count, scheduled=bool(scheduled), instant=True)
    ordinary = caps.required_capability(
        payment_count=count, scheduled=bool(scheduled), instant=False)
    if not caps.refuses(bank_account, wanted) \
            or caps.refuses(bank_account, ordinary):
        return []

    changed = []
    for doc in instant:
        doc.db_set("instant_payment", 0)
        doc.add_comment("Info", _(
            "Instant payment switched off: the bank does not allow it on"
            " this account. Sent as an ordinary transfer."))
        changed.append(doc.name)
    frappe.msgprint(_(
        "The bank does not allow instant payments on this account. {0}"
        " therefore goes to the bank as an ordinary transfer."
    ).format(", ".join(changed)),
        title=_("Sent as an ordinary transfer"), indicator="orange")
    return changed


def _refuse_unsupported(docs, scheduled):
    """Stop an order this account was never allowed to send.

    The bank states its per-account business transactions at logon, long
    before anybody presses send. Letting the order go anyway means the refusal
    arrives as a return code in the middle of the dialog -- after the TAN was
    spent, and worded by the bank rather than by us.

    Only an explicit refusal stops anything: an account whose list has never
    been fetched has no list, and that is answered with "unknown", which
    passes. Nothing is blocked on a guess.

    :return: an error dict to return to the caller, or None
    """
    from kefiya.utils import account_capabilities as caps

    docs = [d for d in (docs or []) if d]
    if not docs:
        return None

    bank_account = frappe.db.get_value(
        "Kefiya Login", docs[0].kefiya_login, "bank_account")
    if not bank_account:
        return None

    count = sum(len(d.items or []) for d in docs)
    capability = caps.required_capability(
        payment_count=count,
        scheduled=bool(scheduled),
        instant=bool(docs[0].instant_payment))

    if not caps.refuses(bank_account, capability):
        return None

    return {"status": "error", "unsupported": True,
            "capability": capability,
            "message": caps.refusal_message(bank_account, capability)}


def _is_unsupported_schedule(exc):
    """Did the bank simply not offer the dated-transfer segment?"""
    try:
        from fints.exceptions import FinTSUnsupportedOperation
    except Exception:
        return False
    return isinstance(exc, FinTSUnsupportedOperation)


def _bank_holds_the_date(doc):
    """True when the BANK is to keep this order until its execution date.

    Two ways to pay on a future day, and the user picks per transfer, the way
    StarMoney does it:

    * we keep it -- the order waits in the outbox and is presented for release
      on the day. Nothing reaches the bank until then, so it can still be
      changed or dropped here.
    * the bank keeps it -- the order is handed over now as a dated transfer
      (HKCSE) and the bank executes it on the day. From then on it can only be
      changed at the bank, which is why it is not the default.

    A date of today or earlier is never handed over: no bank files an order for
    a day that has arrived.
    """
    from frappe.utils import cint, getdate, nowdate

    if cint(doc.manage_due_date):
        return False
    return getdate(doc.execution_date or nowdate()) > getdate(nowdate())


def _due_dated_goes_today(docs):
    """A dated order for today or a day gone by is an ordinary one for today.

    No bank files an order for a day that has arrived, and nothing is gained
    by pretending it might: the order goes out now as an ordinary transfer.
    _bank_holds_the_date already answered "no" for such an order; this writes
    it down, so the page stops calling it a dated transfer (rule given on
    18.11.2026).
    """
    from frappe.utils import cint, getdate, nowdate

    today = getdate(nowdate())
    for doc in docs:
        if cint(doc.manage_due_date) or not doc.execution_date:
            continue
        if getdate(doc.execution_date) <= today:
            doc.db_set("manage_due_date", 1)
            doc.manage_due_date = 1


def _keep_here_instead(docs):
    """A dated order over today's limit waits here instead of at the bank.

    The bank counts a dated order against the limit of the day it is SENT,
    whatever day it executes. Handing it over today is therefore impossible
    when today's limit is used up -- and not needed: kept here, it is
    presented on its date and goes out then, against that day's limit (rule
    given on 18.11.2026). Nothing is sent now.
    """
    from frappe.utils import formatdate

    for doc in docs:
        doc.db_set("manage_due_date", 1)
        doc.manage_due_date = 1
        doc.add_comment("Info", _(
            "Over today's transfer limit as a dated transfer at the bank. Kept"
            " here instead and sent on its execution date, {0}."
        ).format(formatdate(doc.execution_date)))
    return {"status": "kept_here", "names": [d.name for d in docs],
            "message": _(
                "Today's transfer limit has no room for this as a dated"
                " transfer -- the bank counts it on the day it is sent. It is"
                " kept here instead and presented for sending on its"
                " execution date ({0}). Nothing was sent."
            ).format(", ".join(sorted({formatdate(d.execution_date)
                                       for d in docs})))}


def _held_by_the_bank_is_never_instant(docs):
    """Send a bank-held order with an instant flag as an ordinary dated one.

    The form refuses the combination at entry, but an order saved before that
    check -- or changed where it did not run -- still carries both. The
    controller then refuses the whole send with "An instant payment cannot be
    scheduled for a later date", and the order sits there until someone works
    out which tick to remove.

    The date is what the order was entered for; the instant flag only says how
    fast the money travels once it is due. A bank-held order travels on its
    date either way, so it goes as an ordinary dated transfer (HKCSE / HKCME).
    Written onto the document and said out loud, never done silently.
    """
    from frappe.utils import cint

    changed = []
    for doc in docs:
        if not cint(doc.instant_payment):
            continue
        doc.db_set("instant_payment", 0)
        doc.add_comment("Info", _(
            "Instant payment switched off: the bank holds this order until"
            " {0}, and a bank cannot hold an instant payment. Sent as an"
            " ordinary dated transfer."
        ).format(frappe.utils.formatdate(doc.execution_date)))
        changed.append(doc.name)

    if changed:
        frappe.msgprint(_(
            "The bank cannot hold an instant payment until a future date."
            " {0} therefore goes to the bank as an ordinary dated transfer."
        ).format(", ".join(changed)),
            title=_("Sent as an ordinary transfer"), indicator="orange")


@frappe.whitelist()
def pay_now(transfer_names: str | list):
    """Bring orders kept here for a later day forward to today.

    The way out of "is due on ... and is managed here": the page asks, and
    on a yes the execution date becomes today. Nothing is sent here -- the
    page sends afterwards, through the same confirmed path as always, with
    every check (limit, funds, TAN) it would have met on the day.

    Only the date changes, which an approved order may still be told
    (allow_on_submit). An order at the bank is refused by the document
    itself (on_update_after_submit).

    :return: {"status": "ok", "names": [...]} or an error dict
    """
    from frappe.utils import nowdate

    if isinstance(transfer_names, str):
        transfer_names = json.loads(transfer_names)
    names = [n for n in (transfer_names or []) if n]
    if not names:
        return {"status": "error", "message": _("No transfers selected.")}

    changed = []
    for name in names:
        doc = frappe.get_doc("Kefiya Transfer", name)
        frappe.has_permission(
            "Kefiya Transfer",
            ptype="submit" if doc.docstatus == 1 else "write",
            doc=doc, throw=True)
        if not _not_due_yet(doc):
            continue
        if doc.get("hand_over_on"):
            # A dated order waiting to be handed over: handed over today,
            # still executed on its date by the bank.
            doc.hand_over_on = None
            doc.save()
            doc.add_comment("Info", _(
                "Handed to the bank today instead of on its planned day."))
            changed.append(name)
            continue
        doc.execution_date = nowdate()
        doc.manage_due_date = 1
        doc.save()
        doc.add_comment("Info", _(
            "Execution date brought forward to today to pay it now."))
        changed.append(name)
    return {"status": "ok", "names": changed}


def _not_due_yet(doc):
    """True for an order we keep that has not reached its day.

    Its day is the execution date for an order held here, and the day it is
    handed to the bank (hand_over_on) for a dated order that waits here
    until then -- see limit_split_plan.timing.
    """
    from frappe.utils import getdate, nowdate

    return getdate(_due_day(doc) or nowdate()) > getdate(nowdate())


def _due_day(doc):
    """The day an order we keep goes out, or None where we keep nothing."""
    from frappe.utils import cint

    if doc.get("hand_over_on"):
        return doc.hand_over_on
    if cint(doc.manage_due_date):
        return doc.execution_date
    return None


def _unsupported_schedule_message(doc):
    from frappe.utils import formatdate

    return _(
        "This bank does not offer transfers dated ahead, so it will not hold"
        " {0} until {1}. The order stays here and is presented for release on"
        " that day instead."
    ).format(doc.name, formatdate(doc.execution_date))


def _parse_transfer_names(transfer_names):
    """Turn the client's argument into a de-duplicated list of names.

    Two failure modes this guards against, both of which pay twice:

    * a JSON string instead of a list -- iterating it would walk single
      characters rather than document names;
    * the same name listed twice -- the document would be loaded twice and its
      payments would appear twice in one pain.001, so the recipient is paid
      twice from a single order.

    Order is preserved so the message matches what the user saw.
    """
    if isinstance(transfer_names, str):
        try:
            transfer_names = json.loads(transfer_names)
        except ValueError:
            frappe.throw(_("Invalid transfer selection."))

    if isinstance(transfer_names, str) or not isinstance(
            transfer_names, (list, tuple)):
        frappe.throw(_("Invalid transfer selection: expected a list."))

    seen = set()
    unique = []
    for name in transfer_names:
        if not isinstance(name, str) or not name:
            frappe.throw(_("Invalid transfer selection."))
        if name in seen:
            continue
        seen.add(name)
        unique.append(name)
    return unique


@frappe.whitelist()
def set_transfer_hold(transfer_names, on_hold):
    """Hold approved transfers back in the outbox, or release them again.

    Holding changes only when an order is sent, never what it says -- amounts
    and recipients stay locked by the submit -- which is why it is permitted
    after approval while editing the document is not.
    """
    from frappe.utils import cint

    transfer_names = _parse_transfer_names(transfer_names)

    changed = []
    for name in transfer_names:
        frappe.has_permission(
            "Kefiya Transfer", ptype="submit", doc=name, throw=True)
        doc = frappe.get_doc("Kefiya Transfer", name)
        doc.set_hold(cint(on_hold))
        changed.append(name)
    return {"status": "ok", "changed": changed}


@frappe.whitelist()
def approve_transfers(transfer_names):
    """Approve several drafts at once -- one submit each, in one action.

    Approving is what submitting the document does: it locks the amounts and
    the recipients and assigns the end-to-end identifiers. It moves no money.
    Sending is a separate step that the bank confirms with a TAN, which is why
    approving a whole selection is safe to offer as a batch while sending one
    is deliberately confirmed order by order.

    Each document is submitted inside its own savepoint. A document that
    refuses -- over the transfer limit, a recipient the bank rejects -- must
    not undo the ones approved before it, and it must not pass unnoticed
    either: the caller is told, per document, what happened. A silent partial
    success is the failure mode this guards against.

    :param transfer_names: JSON list (or list) of Kefiya Transfer names
    :return: {"status", "approved": [names], "refused": [{"name", "reason"}]}
    """
    transfer_names = _parse_transfer_names(transfer_names)
    if not transfer_names:
        return {"status": "error", "message": _("No transfers selected.")}

    approved = []
    refused = []
    for name in transfer_names:
        frappe.has_permission(
            "Kefiya Transfer", ptype="submit", doc=name, throw=True)

        doc = frappe.get_doc("Kefiya Transfer", name)
        if doc.docstatus != 0:
            # Already approved, or cancelled. Saying so beats submitting it
            # again and reporting a framework error as if something broke.
            refused.append({"name": name,
                            "reason": _("Not a draft any more.")})
            continue

        point = "kefiya_approve"
        frappe.db.savepoint(point)
        try:
            doc.submit()
            approved.append(name)
        except Exception as exc:  # noqa: BLE001 -- reported, not swallowed
            frappe.db.rollback(save_point=point)
            refused.append({"name": name, "reason": _short_reason(exc)})

    return {"status": "ok", "approved": approved, "refused": refused}


@frappe.whitelist()
def send_transfer_outbox(transfer_names: str | list, user_scope: str,
                         confirmed: int | str | bool = 0,
                         approve_drafts: int | str | bool = 0):
    """Send several approved transfers as one collective order (HKCCM).

    This is what makes the outbox worth having: orders are entered one by one
    and then leave together on a single TAN, instead of one TAN per order.

    Refuses rather than guesses. Mixing paying accounts would silently debit
    the wrong one, an already-sent order would pay twice, and a held-back order
    is held back for a reason -- so each of those aborts the whole send instead
    of quietly dropping or including a document.

    Drafts may be approved on the way out, and where that happens is the whole
    point: AFTER every refusal above has had its say, not before. Approving is
    irreversible -- it locks the amounts and the recipients, and undoing it
    means cancelling the order and entering it again. Doing it in the browser
    first, as the outgoing-payments page did, meant that a batch refused here
    for mixing execution dates left its drafts approved for nothing.

    :param transfer_names: JSON list (or list) of Kefiya Transfer names
    :param approve_drafts: submit the still-unapproved orders in the selection
        once the batch as a whole has been accepted
    :return: {"status", "sent": [names], "approved": [names],
        "refused": [{"name", "reason"}]}
    """
    from frappe.utils import cint

    if not cint(confirmed):
        return {"status": "error", "message": _(
            "Transfer not confirmed. Money is only sent after explicit"
            " confirmation."
        )}

    transfer_names = _parse_transfer_names(transfer_names)
    if not transfer_names:
        return {"status": "error", "message": _("No transfers selected.")}

    approve_drafts = cint(approve_drafts)
    docs = []
    drafts = []
    for name in transfer_names:
        frappe.has_permission(
            "Kefiya Transfer", ptype="submit", doc=name, throw=True)
        doc = frappe.get_doc("Kefiya Transfer", name)
        if doc.docstatus == 0 and approve_drafts:
            # Kept in the batch and checked like every other order. What it is
            # NOT yet is approved -- that waits until the checks are through.
            drafts.append(doc)
        elif doc.docstatus != 1:
            return {"status": "error", "message": _(
                "{0} is not approved yet."
            ).format(name)}
        if doc.status == "Sent":
            return {"status": "error", "message": _(
                "{0} was already sent to the bank."
            ).format(name)}
        if doc.status == "Scheduled at Bank":
            return {"status": "error", "message": _(
                "{0} is already held by the bank for its execution date."
            ).format(name)}
        if doc.on_hold:
            return {"status": "error", "message": _(
                "{0} is held back. Release it first or deselect it."
            ).format(name)}
        if _not_due_yet(doc):
            return {"status": "error", "not_due_yet": True, "names": [name],
                    "due": str(_due_day(doc)),
                    "message": _(
                "{0} is due on {1} and is managed here. It is presented for"
                " release on that day; deselect it."
            ).format(name, frappe.utils.formatdate(_due_day(doc)))}
        docs.append(doc)

    # One message carries one execution date, so a batch cannot mix orders the
    # bank is to hold with orders that go out now -- the bank would apply one
    # date to all of them.
    _due_dated_goes_today(docs)
    scheduling = {_bank_holds_the_date(doc) for doc in docs}
    if len(scheduling) > 1:
        return {"status": "error", "message": _(
            "Some of the selected transfers are to be held by the bank and"
            " some are to go out now. Send them separately."
        )}
    scheduled = scheduling.pop() if scheduling else False
    if scheduled and len({str(doc.execution_date) for doc in docs}) > 1:
        return {"status": "error", "message": _(
            "A collective order carries one execution date. The selected"
            " transfers name different days -- send them separately."
        )}
    if scheduled:
        _held_by_the_bank_is_never_instant(docs)

    logins = {doc.kefiya_login for doc in docs}
    if len(logins) > 1:
        return {"status": "error", "message": _(
            "All selected transfers must be paid from the same account."
        )}
    kefiya_login = docs[0].kefiya_login

    # A fetch on the same bank access would take the release with it: the
    # bank keeps one dialog per access (access_guard). Nothing is sent yet.
    from kefiya.utils import access_guard

    if access_guard.fetch_running_on_access(kefiya_login):
        return access_guard.fetch_running_answer(kefiya_login)
    access_guard.note_send_activity(kefiya_login)

    # Several orders leave as ONE collective message, so the transaction the
    # bank has to allow is the collective one -- an account cleared for a
    # single transfer is not thereby cleared for HKCCM.
    _instant_refused_goes_ordinary(docs, scheduled)
    unsupported = _refuse_unsupported(docs, scheduled)
    if unsupported:
        return unsupported

    # The bank's limit applies to what leaves the account, so the selection is
    # measured as a whole. Checking each document on its own would wave through
    # ten orders that each fit and together do not.
    over = _refuse_over_limit(docs)
    if over:
        if scheduled:
            return _keep_here_instead(docs)
        return over
    # Measured as a whole, like the limit: what leaves the account together.
    from kefiya.utils import funds_check

    short = funds_check.check(docs, scheduled)
    if short:
        return short

    # Every refusal is behind us. Only now is it safe to approve, because from
    # here the order either goes to the bank or fails at the bank -- and an
    # order that failed at the bank is meant to stay approved and be sent
    # again, which is exactly not true of one this endpoint turned away.
    approved, refused = [], []
    if drafts:
        for doc in drafts:
            point = "kefiya_send_approve"
            frappe.db.savepoint(point)
            try:
                doc.submit()
                approved.append(doc.name)
            except Exception as exc:  # noqa: BLE001 -- reported, not swallowed
                frappe.db.rollback(save_point=point)
                refused.append({"name": doc.name,
                                "reason": _short_reason(exc)})
        if refused:
            # The batch is smaller than the one that was confirmed. Dropping
            # the refused ones is right -- they carry no end-to-end identifier
            # and cannot be part of the message -- but it must be said, and
            # the total the limit was measured against only ever shrinks.
            gone = {r["name"] for r in refused}
            docs = [doc for doc in docs if doc.name not in gone]
            transfer_names = [n for n in transfer_names if n not in gone]
        if not docs:
            return {"status": "error", "approved": approved,
                    "refused": refused,
                    "message": _("Nothing could be approved, so nothing was"
                                 " sent.")}

    # Lock per document, not per account. The single-document endpoint locks
    # the same keys, so a document cannot be sent through both paths at once --
    # which would pay it twice.
    lock_keys = ["kefiya_transfer_doc:" + doc.name for doc in docs]

    from kefiya.kefiya.doctype.kefiya_transfer.kefiya_transfer import (
        build_pain001_for,
    )
    pain_xml, control_sum, count = build_pain001_for(docs)

    frappe.logger("kefiya").info(
        "Kefiya outbox send: docs=%s login=%s count=%s sum=%s user=%s",
        ",".join(transfer_names), kefiya_login, count, control_sum,
        frappe.session.user,
    )
    # Claim every document atomically. All or nothing: a partial claim would
    # leave documents locked that this send never covers, and sending a batch
    # while one of its documents is already on its way to the bank is exactly
    # the double payment these keys exist to prevent.
    claimed = []
    for key in lock_keys:
        if _claim_send_lock(key):
            claimed.append(key)
            continue
        for done in claimed:
            frappe.cache().delete_value(done)
        answer = _already_on_its_way(kefiya_login, key.split(":", 1)[1])
        answer.update({"approved": approved, "refused": refused})
        return answer

    from kefiya.utils.fints_controller import (
        FinTSController,
        TanInteractionRequired,
    )
    interactive = {"docname": user_scope, "enabled": True}
    # None until the handshake stands. The TAN branch below reads it as its
    # proof that nothing can have gone to the bank yet.
    controller = None
    try:
        controller = FinTSController(kefiya_login, interactive)
        result = controller.submit_sepa_transfer(
            pain_xml,
            instant_payment=cint(docs[0].instant_payment),
            payment_reference=",".join(transfer_names)[:140],
            multiple=count > 1,
            control_sum=control_sum if count > 1 else None,
            scheduled=scheduled,
            rebuild_pain=lambda schema: build_pain001_for(
                docs, schema=schema)[0],
        )
    except Exception as exc:
        for key in lock_keys:
            frappe.cache().delete_value(key)
        # A TAN the bank wants for the LOGIN, asked for before any order went
        # out. trusted_client_context asks the user over the socket and then
        # raises to skip its body -- which is a signal, not a failure. Nobody
        # caught it here, so it reached the browser as a raw traceback
        # ("kefiya.utils.fints_errors.TanInteractionRequired") and the send
        # could not be finished at all.
        #
        # Which TAN this is decides what has to happen next, and the two
        # directions are not interchangeable: get it wrong one way and the
        # order is never paid, wrong the other way and it is paid twice.
        #
        #   before the handshake   answer it, then SEND AGAIN -- nothing has
        #                          left this machine
        #   on the order itself    never send again. That one does not come
        #                          through here at all: submit_sepa_transfer
        #                          parks the challenge and returns
        #                          {"status": "tan_required"} as a value.
        #
        # controller is None is the proof, not an assumption about which
        # call raises: it is only unset while the constructor is still
        # running. Anything raising later keeps the old behaviour and falls
        # through to the re-raise, which claims nothing.
        if controller is None and isinstance(exc, TanInteractionRequired):
            return {"status": "tan_required", "stage": "authentication",
                    "docname": kefiya_login, "approved": approved,
                    "refused": refused,
                    "message": _(
                        "{0} asks for a TAN before it accepts an order."
                        " Confirm it and send again -- nothing has been sent"
                        " yet."
                    ).format(kefiya_login)}
        if scheduled and _is_unsupported_schedule(exc):
            for doc in docs:
                doc.db_set("manage_due_date", 1)
            return {"status": "error", "approved": approved,
                    "refused": refused,
                    "message": _unsupported_schedule_message(docs[0])}
        raise

    status = (result or {}).get("status")
    if status == "submitted":
        # The bank accepted one message covering all of them, so they are
        # marked together -- leaving part of a batch as unsent would invite a
        # second send of money that is already gone.
        _mark_sent(docs, result, scheduled)
    elif status == "vop_mismatch":
        for doc in docs:
            doc.db_set("vop_pending", 1)
            _parked_is_not_failed(doc)

    result["sent"] = transfer_names
    # What the send approved on its way out, so the page can name an order
    # that was locked but never left -- silence there is how a draft goes
    # missing between two states.
    result["approved"] = approved
    result["refused"] = refused
    return result


@frappe.whitelist()
def refresh_transfer_limit(kefiya_login, user_scope=None):
    """Ask the bank what this account may transfer, and store it.

    Reading the limit contacts the bank, and the answer decides whether a
    payment run is allowed to leave -- so it takes the same write right on the
    login that a fetch does.
    """
    frappe.has_permission("Kefiya Login", ptype="write",
                          doc=kefiya_login, throw=True)

    from kefiya.utils.fints_controller import FinTSController
    from kefiya.utils.transfer_limit import refresh_transfer_limit as _refresh

    interactive = {"docname": user_scope or kefiya_login, "enabled": True}
    return _refresh(kefiya_login,
                    controller=FinTSController(kefiya_login, interactive))


@frappe.whitelist()
def get_pending_vop(kefiya_login):
    """Return the parked Verification-of-Payee mismatch for a login, if any.

    Read-only: lets the UI show what the bank actually objected to before a
    reviewer decides whether to release the transfer.
    """
    frappe.has_permission(
        "Kefiya Login", ptype="read", doc=kefiya_login, throw=True)

    login = frappe.get_doc("Kefiya Login", kefiya_login)
    if not login.stored_vop_state:
        return {"status": "none"}

    from kefiya.utils import vop_rule

    return {
        "status": "pending",
        "reference": login.vop_reference,
        "vop_result": vop_rule.parked_answer(login.vop_result),
    }


@frappe.whitelist()
def approve_vop_transfer(kefiya_login, user_scope, confirmed=0):
    """Release a transfer the bank flagged with a VoP mismatch.

    The bank could not confirm that the payee name matches the IBAN. Kefiya
    refuses such an order outright and parks it; this endpoint is the only way
    it can still go through, and only after a human compared the payee against
    the underlying document. ``confirmed`` must be set by an explicit dialog --
    a VoP mismatch is exactly the signal a payment-diversion fraud produces, so
    it must never be waved through automatically.

    :return: {"status": "submitted" | "tan_required" | "error", ...}
    """
    from frappe.utils import cint

    # Hard gate: releasing a flagged payee is a deliberate human act.
    if not cint(confirmed):
        return {"status": "error", "message": _(
            "Verification of Payee mismatch not confirmed. The payee must be"
            " checked against the invoice before the transfer is released."
        )}

    # Permission gate: this is the step that lets money leave despite the
    # bank's warning, so require write rights on the paying login.
    frappe.has_permission(
        "Kefiya Login", ptype="write", doc=kefiya_login, throw=True)

    login = frappe.get_doc("Kefiya Login", kefiya_login)
    if not login.stored_vop_state:
        return {"status": "error",
                "message": _("No pending Verification of Payee for this login.")}

    # Audit before contacting the bank: who released which flagged payee.
    frappe.logger("kefiya").info(
        "VoP override: login=%s reference=%s user=%s",
        kefiya_login, login.vop_reference, frappe.session.user,
    )
    frappe.log_error(
        title="Kefiya: Verification-of-Payee mismatch released by user",
        message="login={0} reference={1} user={2}\nvop_result={3}".format(
            kefiya_login, login.vop_reference, frappe.session.user,
            login.vop_result,
        ),
    )

    # Read before the release: approve_pending_vop clears the parked state,
    # and with it the only record of which orders this check belonged to.
    names = _orders_behind(login.vop_reference)

    from kefiya.utils.fints_controller import FinTSController
    interactive = {"docname": user_scope, "enabled": True}
    controller = FinTSController(kefiya_login, interactive)
    return _release_result(controller.approve_pending_vop(), names)


def _orders_behind(reference):
    """The orders a parked payee check belongs to.

    ``vop_reference`` is what the send passed as its payment reference: one
    transfer name, or a batch's names joined by commas and cut at 140
    characters -- so a long batch can lose its tail here. Only names that
    resolve to a document are returned, and _release_result says so when the
    bank accepted an order this cannot name.
    """
    names = [part.strip() for part in (reference or "").split(",")]
    return [name for name in names
            if name and frappe.db.exists("Kefiya Transfer", name)]


def _release_result(result, names):
    """Write down what the payee release came to. One place.

    This path returned the bank's answer and touched nothing else. So an
    order the Volksbank accepted on 04.09.2026 stayed "Approved" with its
    payee check flagged open -- money gone, and the outgoing page inviting a
    second send. The ordinary send and the banking-app release both write it
    down; this one did not.

    A release the bank answers with a challenge is not finished: the names
    travel back to the browser so the box that waits for the app can hand
    them to send_transfer_tan, which marks them.
    """
    status = (result or {}).get("status")
    if status == "submitted":
        if not names:
            frappe.log_error(
                title="Kefiya: released payee check, order not identified",
                message=(
                    "The bank accepted the released order, and the parked"
                    " payee check named no transfer this app could find, so"
                    " nothing was marked as sent. Look in the online banking"
                    " and set the order's status by hand."
                ),
            )
            return result
        docs = [frappe.get_doc("Kefiya Transfer", name) for name in names]
        _mark_sent(docs, result, _bank_holds_the_date(docs[0]))
        for doc in docs:
            # The check is answered -- it must not keep flagging the order.
            doc.db_set("vop_pending", 0)
        result["sent"] = [doc.name for doc in docs]
    elif status == "tan_required":
        result["transfer_names"] = names
    return result


@frappe.whitelist()
def send_transfer_tan(kefiya_login: str, tan: str | int, user_scope: str,
                      transfer_names: str | list | None = None):
    """Continue a pending SEPA transfer: answer the parked challenge.

    Reuses the controller's stored-TAN resume mechanism (the pending transfer
    dialog was persisted when the TAN was requested).

    What the bank answered is checked by the controller, at the point the TAN
    is answered -- see _refuse_a_refused_order. This used to return
    {"status": "submitted"} whenever building the controller did not raise,
    never looking at the answer at all, while its own docstring promised that
    a money movement is never reported as done on a guess. A refusal now
    arrives here as an exception and is reported as one.

    ``transfer_names`` are the orders this release belongs to. Given them, a
    release that goes through marks them sent here -- the resume path never
    did, so an order released in the banking app stayed "Due" on the outgoing
    page while its money was gone, which is the one state that invites a
    second send.

    For a decoupled procedure the TAN is empty and this is a status query:
    resuming the parked dialog sends TAN process 'S', the bank answers "not
    yet" as a fresh challenge -- reported here as tan_required -- or carries
    on with the order. The outgoing-payments page asks this every few seconds
    while its release box is open. That is the LATER request python-fints
    documents for a decoupled release, not a poll on the dialog that has just
    sent the order. Nothing here re-sends the order.
    """
    # Permission gate: continuing a money transfer with a TAN requires write
    # rights on the paying Kefiya Login (whitelisted endpoint would otherwise be
    # callable by any logged-in user).
    frappe.has_permission(
        "Kefiya Login", ptype="write", doc=kefiya_login, throw=True)

    # Every ask for the release keeps the access marked as busy, so no fetch
    # opens a second dialog on it meanwhile (access_guard). Not refused when
    # a fetch runs: the order is with the bank already, and its release has
    # to be collected whatever else happens.
    from kefiya.utils import access_guard

    access_guard.note_send_activity(kefiya_login)

    from kefiya.utils.fints_controller import (
        FinTSController,
        TanInteractionRequired,
    )
    if isinstance(transfer_names, str):
        transfer_names = frappe.parse_json(transfer_names)
    names = [n for n in (transfer_names or []) if n]

    interactive = {"docname": user_scope, "enabled": True}
    try:
        # Re-instantiating with the TAN resumes the stored dialog and sends it.
        # None, not "": that is what the release box hands over for a
        # decoupled procedure, and the path that is known to work.
        controller = FinTSController(kefiya_login, interactive, tan=tan or None)
    except TanInteractionRequired:
        # The bank requested a further/renewed challenge -- or, on a decoupled
        # procedure, has not seen the release yet. The caller asks again.
        return {"status": "tan_required", "docname": kefiya_login}
    except Exception as e:
        frappe.log_error(
            title="Kefiya SEPA transfer TAN submission failed",
            message=frappe.get_traceback(),
        )
        return {"status": "error", "message": str(e)}

    # The constructor does not raise when the status query fails: it
    # discards the dead challenge and goes on, which is right for a fetch and
    # was read here as a release. Auftrag A was marked "Sent" on the
    # bank's "9010 Der Auftrag wurde nicht ausgefuehrt". So the word the
    # controller wrote down is what decides, and only one word does.
    if not release_outcome.may_mark_sent(controller.release_outcome):
        return {"status": "error",
                "message": _release_not_given(controller, kefiya_login)}

    docs = [frappe.get_doc("Kefiya Transfer", n) for n in names]
    if docs:
        _mark_sent(docs, {"bank_said": _what_the_bank_said_to_the_tan(
            controller)}, _bank_holds_the_date(docs[0]))
    else:
        # Released without a Kefiya Transfer behind it -- a Payment Request
        # sent directly. Its money left all the same.
        from kefiya.utils import followup_fetch

        followup_fetch.note_sent(kefiya_login)
    return {"status": "submitted", "sent": [d.name for d in docs]}


def _what_the_bank_said_to_the_tan(controller):
    """The bank's lines in answer to the TAN, as text. Never raises."""
    from kefiya.utils import fints_response

    try:
        response = getattr(controller.fints_connection,
                           "init_tan_response", None)
        return fints_response.as_text(fints_response.verdict_of(response))
    except Exception:
        return ""


def _release_not_given(controller, kefiya_login):
    """Why the orders stay unmarked, in the bank's words where it has any.

    Two ways to land here. The status query failed -- the bank answered the
    query with an error and the challenge is gone. Or nothing was parked at
    all: a release box that keeps asking after the challenge was discarded,
    or a second tab, finds no challenge to answer -- and used to be told
    "submitted" for it.

    A failed status query does NOT mean the order was not executed. This
    claimed the order was not sent until 16.12.2026, wrong twice in one
    day: two instant transfers released in the banking app were answered
    "9800 Dialog abgebrochen / 9010 Dialog-ID nicht gueltig" on the status
    query, and both were booked -- the bank executes when the person confirms
    in its app, whatever becomes of the dialog that asks afterwards. Told
    "not sent", the person is invited to pay a second time.

    So it says that this app cannot tell, and the statement decides: the
    account is noted for the fetch after sending (followup_fetch), and once
    the booking arrives transfers_seen_at_bank marks the order sent.
    """
    outcome = getattr(controller, "release_outcome", None)
    if outcome == release_outcome.FAILED:
        from kefiya.utils import followup_fetch

        followup_fetch.note_sent(kefiya_login)
        # Three texts joined outside _(): the translation rule refuses
        # concatenation and any backslash (a line break) inside _().
        return "\n\n".join((
            _("The bank answered the query for this release with an error."
              " Whether it executed the order cannot be told from here: if"
              " you confirmed it in the banking app, the bank has usually"
              " executed it all the same."),
            _("What the bank said:") + "\n" + (
                getattr(controller, "release_failure", "") or "(nothing)"),
            _("Do NOT send it again. The account is fetched again in a few"
              " minutes; if the transfer is booked, it is marked as sent"
              " then. Look in your online banking before doing anything"
              " else."),
        ))
    return _(
        "{0} has no release waiting for the banking app, so there was"
        " nothing to release and nothing was marked as sent. Look in your"
        " online banking before sending again."
    ).format(kefiya_login)


@frappe.whitelist()
def get_accounts(kefiya_login, user_scope):
    """Return FinTS accounts for a given login.

    For TAN-enabled mode we may end up triggering a TAN flow.
    For legacy mode we just use the old controller.
    """
    # Reading the bank's account list exposes account data of that login.
    frappe.has_permission("Kefiya Login", ptype="read",
                          doc=kefiya_login, throw=True)
    FinTSController = _get_fints_controller(kefiya_login)

    interactive = {"docname": user_scope, "enabled": True}

    # New controller may raise TanInteractionRequired – we just ignore and let
    # the realtime handler + UI deal with it. Legacy controller won’t raise it.
    # Load Accounts asks the bank, not the accounts saved on the login
    reload = {"reload_accounts": True} if _use_tan_authentication(kefiya_login) else {}

    try:
        accounts = FinTSController(
            kefiya_login,
            interactive,
            **reload
        ).get_fints_accounts()
        # The bank answered, so its endpoint is right: a good moment to add
        # the bank logo if the login has none yet.
        frappe.get_doc("Kefiya Login", kefiya_login).fetch_bank_logo_if_missing()
        return {"accounts": accounts}
    except Exception as e:
        # In TAN mode the bank may ask for a TAN: the prompt goes out by
        # socket, so the call ends without accounts. Every other error is
        # raised, so the caller can count the failed connection.
        if _use_tan_authentication(kefiya_login):
            from kefiya.utils.fints_controller import TanInteractionRequired

            if isinstance(e, TanInteractionRequired):
                return None
        raise


@frappe.whitelist()
def is_tan_enabled(kefiya_login):
    """Small helper for JS if needed."""
    frappe.has_permission("Kefiya Login", "read", kefiya_login, throw=True)
    return _use_tan_authentication(kefiya_login)


@frappe.whitelist()
def new_bank_account(payment_doc, bankData):
    """Create new bank account.

    Create new bank account and if missing a bank entry.
    :param payment_doc: json formated payment_doc
    :param bankData: json formated bank information
    :type payment_doc: str
    :type bankData: str
    :return: Dict with status and bank details
    """
    # Permission gate: creates a Bank Account record from client-supplied
    # bank data, so it must require create rights rather than being callable
    # by any logged-in user.
    frappe.has_permission("Bank Account", ptype="create", throw=True)
    from kefiya.utils.bank_account_controller import \
        BankAccountController
    return BankAccountController().new_bank_account(payment_doc, bankData)


@frappe.whitelist()
def get_missing_bank_accounts():
    """Get possibly missing bank accounts.

    Query payment entries for missing bank accounts.
    :return: List of payment entry data
    """
    frappe.has_permission("Bank Account", ptype="read", throw=True)
    from kefiya.utils.bank_account_controller import \
        BankAccountController
    return BankAccountController().get_missing_bank_accounts()


@frappe.whitelist()
def has_page_permission(page_name):
    """Check if user has permission for a page doctype.

    Based on frappe/desk/desk_page.py
    :param page_doc: page doctype object
    :type page_doc: page doctyp
    :return: Boolean
    """
    from kefiya.utils.bank_account_controller import \
        has_page_permission
    return has_page_permission(page_name)


@frappe.whitelist()
def add_payment_reference(payment_entry, sales_invoice):
    """Add payment reference to payment entry for sales invoice.

    Create new bank account and if missing a bank entry.
    :param payment_entry: json formated payment_doc
    :param sales_invoice: json formated bank information
    :type payment_entry: str
    :type sales_invoice: str
    :return: Payment reference name
    """
    # Permission gate: creating/attaching Payment Entries requires write rights.
    frappe.has_permission("Payment Entry", ptype="write", throw=True)

    from kefiya.utils.assign_payment_controller import \
        AssignmentController

    return AssignmentController().add_payment_reference(
        payment_entry,
        sales_invoice
    )


@frappe.whitelist()
def add_sales_invoice_payment(bank_transaction_name, sales_invoice_name):
    """Amount to allocate when reconciling a bank transaction against an
    invoice.

    The assignment wizard's "reconcile" button calls this and hands the result
    to ERPNext's reconcile_vouchers. The method never existed in this module,
    so the button answered with a 404 ("Die von Ihnen gesuchte Ressource ist
    nicht verfuegbar") and no reconciliation ever happened.

    Allocating more than either side has open would leave a negative
    outstanding on the invoice or over-allocate the transaction, so the smaller
    of the two open amounts wins -- the same rule the automatic assignment
    applies.

    :return: amount to allocate (float, always > 0)
    """
    from frappe.utils import flt

    # Reconciliation writes the allocation onto the Bank Transaction, so write
    # rights there are the relevant gate; the invoice is only read.
    #
    # Both checks are document-bound. A DocType-level check alone would let a
    # user whose access is narrowed by a User Permission -- to one company, say
    # -- read any bank transaction's unallocated amount and reconcile against it.
    transaction = frappe.get_doc("Bank Transaction", bank_transaction_name)
    frappe.has_permission(
        "Bank Transaction", ptype="write", doc=transaction, throw=True)

    invoice = frappe.get_doc("Sales Invoice", sales_invoice_name)
    frappe.has_permission("Sales Invoice", ptype="read", doc=invoice, throw=True)

    unallocated = flt(transaction.unallocated_amount)
    outstanding = flt(invoice.outstanding_amount)

    if unallocated <= 0:
        frappe.throw(_(
            "Bank transaction {0} has nothing left to allocate."
        ).format(bank_transaction_name))

    if outstanding <= 0:
        frappe.throw(_(
            "Sales Invoice {0} has no outstanding amount."
        ).format(sales_invoice_name))

    return min(unallocated, outstanding)


@frappe.whitelist()
def auto_assign_payments():
    """Query assignable payments and create payment references.

    Try to assign payments in 3 steps:
    1. payment to sale assingment
    2. multiple payments to sale assingment
    3. payment to sale assingment

    :return: List of assigned payments
    """
    # Permission gate: bulk-creating Payment Entries requires write rights.
    frappe.has_permission("Payment Entry", ptype="write", throw=True)

    from kefiya.utils.assign_payment_controller import \
        AssignmentController

    return AssignmentController().auto_assign_payments()


def create_mastercard_journal_entry_from_purchase_invoice(invoice_doc, bank_transaction_name, mastercard_account):
    """Create a journal entry/payment entry for refund/normal a purchase invoice."""
    bt = frappe.get_doc("Bank Transaction", bank_transaction_name)
    paid_amount = abs(invoice_doc.outstanding_amount)
    payment_document, payment_entry = '',''
    allocated_amount = 0

    if invoice_doc.status == "Return":
        je = frappe.new_doc("Journal Entry")
        je.posting_date = bt.date
        je.company = invoice_doc.company
        je.voucher_type = "Journal Entry"
        je.user_remark = f"Refund for Return Invoice {invoice_doc.name}"
        payment_document = "Journal Entry"

        
        je.append("accounts", {
            "account": mastercard_account,
            "debit_in_account_currency": paid_amount,
            "credit_in_account_currency": 0,
        })

        je.append("accounts", {
            "account": invoice_doc.credit_to,
            "party_type": "Supplier",
            "party": invoice_doc.supplier,
            "credit_in_account_currency": paid_amount,
            "debit_in_account_currency": 0,
            "reference_type": "Purchase Invoice",
            "reference_name": invoice_doc.name
        })

        je.insert()
        je.submit()
        payment_entry = je.name
        if bt.deposit > 0:
            allocated_amount = paid_amount
        elif bt.withdrawal > 0:
            allocated_amount= -paid_amount # NEGATIVE to increase unallocated
    else: # create payment entry for normal purchase invoice
        payment_entry_doc = get_payment_entry("Purchase Invoice", invoice_doc.name)
        payment_entry_doc.payment_type = "Pay"
        payment_entry_doc.paid_amount = paid_amount
        payment_entry_doc.posting_date = bt.date
        payment_entry_doc.reference_date = bt.date
        payment_entry_doc.reference_no = 'BTN Wizard ' + bt.date.strftime("%Y-%m-%d") if hasattr(bt.date, "strftime") else 'BTN Wizard ' + str(bt.date)
        payment_entry_doc.bank_account = bt.bank_account
        payment_entry_doc.paid_from = mastercard_account

        for reference in payment_entry_doc.references:
            reference.allocated_amount = paid_amount

        payment_entry_doc.insert()
        payment_entry_doc.submit()
        payment_document = "Payment Entry"
        payment_entry = payment_entry_doc.name
        if bt.deposit > 0:
            allocated_amount = -paid_amount # NEGATIVE to increase unallocated
        elif bt.withdrawal > 0:
            allocated_amount = paid_amount

    bt.append("payment_entries", {
        "payment_document": payment_document,
        "payment_entry": payment_entry,
        "allocated_amount": allocated_amount
    })
    bt.save()

    return bt.unallocated_amount, frappe.format(bt.unallocated_amount, "Currency")


#: What the assignment wizard reconciles a booking against, and the side of
#: the booking that can pay it.
_WIZARD_INVOICES = {"Sales Invoice": "Receive", "Purchase Invoice": "Pay"}


def invoice_payment_plan(bank_transaction, invoice_doc):
    """How a booking pays an invoice, in both currencies, before anything is
    written.

    The booking is in the currency of its bank account, the invoice in the
    currency of its party account. The rate between them is the bank's,
    where its statement stated one for these two currencies; otherwise
    ERPNext's rate of the booking day -- the same rate a Payment Entry of
    that day would take. Shared by the confirmation and the booking, so what
    the user confirmed is what is booked.

    :return: frappe._dict with bank_amount, party_amount, remaining_bank,
        remaining_party, settles_invoice, settles_booking, bank_currency,
        party_currency, company_currency, rate, rate_source ("same", "bank",
        "system"), gl_account, fx
    """
    from frappe.utils import flt
    from erpnext.setup.utils import get_exchange_rate
    from kefiya.overrides.bank_reconciliation_tool.bank_reconciliation_tool \
        import bank_rate_of
    from kefiya.utils.bank_exchange_rate import invoice_allocation
    from kefiya.utils.camt_statement import rate_between

    gl_account = frappe.db.get_value(
        "Bank Account", bank_transaction.bank_account, "account")
    if not gl_account:
        frappe.throw(_("Bank Account {0} has no account set.").format(
            bank_transaction.bank_account))
    bank_currency = frappe.db.get_value(
        "Account", gl_account, "account_currency")
    party_account = (invoice_doc.debit_to
                     if invoice_doc.doctype == "Sales Invoice"
                     else invoice_doc.credit_to)
    party_currency = (invoice_doc.get("party_account_currency")
                      or frappe.db.get_value(
                          "Account", party_account, "account_currency"))
    company_currency = frappe.get_cached_value(
        "Company", invoice_doc.company, "default_currency")

    # Also where booking and invoice share a currency: a franc invoice paid
    # from a franc account still converts to the company's euro, and the
    # bank's rate is the one for that.
    fx = bank_rate_of(bank_transaction.name)
    if bank_currency == party_currency:
        rate, rate_source = 1.0, "same"
    else:
        rate = rate_between(fx, bank_currency, party_currency)
        rate_source = "bank"
        if not rate:
            rate = flt(get_exchange_rate(
                bank_currency, party_currency, bank_transaction.date))
            rate_source = "system"
        if not rate:
            frappe.throw(_(
                "There is no exchange rate from {0} to {1} for {2}. Enter"
                " one under Currency Exchange."
            ).format(bank_currency, party_currency, bank_transaction.date))

    plan = frappe._dict(invoice_allocation(
        bank_transaction.unallocated_amount, invoice_doc.outstanding_amount,
        rate))
    plan.update({
        "bank_currency": bank_currency, "party_currency": party_currency,
        "company_currency": company_currency, "rate": rate,
        "rate_source": rate_source, "gl_account": gl_account, "fx": fx,
    })
    return plan


def _wizard_documents(bank_transaction_name, invoice_name, match_against,
                      ptype):
    """The booking and the invoice, permission-checked, for the wizard."""
    if match_against not in _WIZARD_INVOICES:
        frappe.throw(_("Cannot reconcile against {0}.").format(match_against))
    bank_transaction = frappe.get_doc("Bank Transaction", bank_transaction_name)
    frappe.has_permission("Bank Transaction", ptype=ptype,
                          doc=bank_transaction, throw=True)
    invoice_doc = frappe.get_doc(match_against, invoice_name)
    frappe.has_permission(match_against, ptype="read", doc=invoice_doc,
                          throw=True)
    return bank_transaction, invoice_doc


@frappe.whitelist()
def preview_invoice_payment(bank_transaction_name, invoice_name,
                            match_against):
    """What reconciling would book, for the confirmation -- nothing written.

    :return: the plan, with every amount also formatted in its currency
    """
    bank_transaction, invoice_doc = _wizard_documents(
        bank_transaction_name, invoice_name, match_against, "read")
    plan = invoice_payment_plan(bank_transaction, invoice_doc)
    money = {"bank_amount": plan.bank_currency,
             "remaining_bank": plan.bank_currency,
             "party_amount": plan.party_currency,
             "remaining_party": plan.party_currency}
    out = {k: v for k, v in plan.items() if k not in ("fx", "gl_account")}
    for field, currency in money.items():
        out[field + "_formatted"] = frappe.format(
            plan[field], {"fieldtype": "Currency"}, currency=currency)
    out["unallocated_formatted"] = frappe.format(
        bank_transaction.unallocated_amount,
        {"fieldtype": "Currency"}, currency=plan.bank_currency)
    out["outstanding_formatted"] = frappe.format(
        invoice_doc.outstanding_amount,
        {"fieldtype": "Currency"}, currency=plan.party_currency)
    return out


def _allocate_references(references, party_amount):
    """Spread the amount over the invoice's references in their order.

    With payment terms an invoice comes as one reference per term; giving
    each the full amount -- as before -- allocated a partial payment several
    times over.
    """
    from frappe.utils import flt

    remaining = flt(party_amount, 2)
    for reference in references:
        share = min(flt(reference.outstanding_amount, 2), remaining)
        reference.allocated_amount = share
        remaining = flt(remaining - share, 2)


# Create Payment Entry record when reconcile button is clicked
@frappe.whitelist()
def create_payment_entry(bank_transaction_name, invoice_name, match_against):
    """Create payment entry document from sales or purchase invoice doctype.
    """
    # Permission gate: reconciling a Bank Transaction into a Payment Entry
    # requires write rights on that Bank Transaction.
    frappe.has_permission(
        "Bank Transaction", ptype="write",
        doc=bank_transaction_name, throw=True)

    if match_against == "Mastercard":
        invoice_doc = frappe.get_doc("Purchase Invoice", invoice_name)
        bank_transaction = frappe.get_doc("Bank Transaction", bank_transaction_name)
        bank_account = ''
        if bank_transaction.bank_account:
            bank_account = frappe.db.get_values(
                "Bank Account", bank_transaction.bank_account, ["account", "company"], as_dict=True
            )[0]
        if bank_account:
            if bank_account.account:
                _same_currency_for_the_card(invoice_doc, bank_account.account)
                return create_mastercard_journal_entry_from_purchase_invoice(invoice_doc, bank_transaction_name, bank_account.account)
            else:
                frappe.throw("Bank Account {} has no account set.".format(bank_transaction.bank_account))
        return

    bank_transaction, invoice_doc = _wizard_documents(
        bank_transaction_name, invoice_name, match_against, "write")
    plan = invoice_payment_plan(bank_transaction, invoice_doc)
    if plan.bank_amount <= 0 or plan.party_amount <= 0:
        frappe.throw(_("Nothing is left to reconcile between {0} and {1}.")
                     .format(bank_transaction_name, invoice_name))

    # ERPNext builds the entry in both currencies itself when it is told the
    # bank account and both amounts -- the way its own "Get Payment Entry"
    # does. Without the bank account it took the company's default one, in
    # whatever currency that is, and the account was swapped afterwards
    # while amounts and currencies stayed the default account's.
    payment_entry = frappe.call(
        "erpnext.accounts.doctype.payment_entry.payment_entry"
        ".get_payment_entry",
        match_against, invoice_name,
        party_amount=plan.party_amount,
        bank_account=plan.gl_account,
        bank_amount=(plan.bank_amount
                     if plan.bank_currency != plan.party_currency else None))

    if payment_entry.payment_type != _WIZARD_INVOICES[match_against]:
        frappe.throw(_("{0} {1} would not be paid in the direction of the"
                       " booking.").format(match_against, invoice_name))

    payment_entry.posting_date = bank_transaction.date
    payment_entry.reference_date = bank_transaction.date
    payment_entry.reference_no = 'BTN Wizard ' + str(bank_transaction.date)
    payment_entry.bank_account = bank_transaction.bank_account

    # The rate the money moved at, where the bank stated it and it decides
    # the entry alone; otherwise the entry is left to ERPNext, which fills
    # the rates of the posting day.
    if plan.fx:
        from kefiya.utils.bank_exchange_rate import (
            FIELDS, payment_entry_values)
        values = payment_entry_values(
            payment_entry.payment_type, plan.bank_amount, plan.bank_currency,
            plan.party_currency, plan.company_currency, plan.fx)
        if values:
            for field in FIELDS:
                payment_entry.set(field, values[field])
            # The party side is what the invoice is allocated, to the cent;
            # a rounding remainder between the sides is ERPNext's to book as
            # exchange gain or loss, as for any foreign-currency payment.
            party_side = ("paid_amount"
                          if payment_entry.payment_type == "Receive"
                          else "received_amount")
            payment_entry.set(party_side, plan.party_amount)

    _allocate_references(payment_entry.references, plan.party_amount)

    payment_entry.insert()
    payment_entry.submit()

    return {
        "payment_entry": payment_entry.name,
        "bank_amount": plan.bank_amount,
        "settles_invoice": plan.settles_invoice,
        "settles_booking": plan.settles_booking,
        "remaining_bank": frappe.format(
            plan.remaining_bank, {"fieldtype": "Currency"},
            currency=plan.bank_currency),
        "remaining_party": frappe.format(
            plan.remaining_party, {"fieldtype": "Currency"},
            currency=plan.party_currency),
    }


def _same_currency_for_the_card(invoice_doc, card_account):
    """The card reconciliation books a Journal Entry without exchange rates.

    That is right only where card, invoice and company share one currency.
    In any other case it would book the card's amount as if it were the
    invoice's, so it is refused with a reason instead.
    """
    card_currency = frappe.db.get_value(
        "Account", card_account, "account_currency")
    invoice_currency = (invoice_doc.get("party_account_currency")
                        or frappe.db.get_value(
                            "Account", invoice_doc.credit_to,
                            "account_currency"))
    company_currency = frappe.get_cached_value(
        "Company", invoice_doc.company, "default_currency")
    if len({card_currency, invoice_currency, company_currency}) > 1:
        frappe.throw(_(
            "The card account is in {0}, the invoice in {1} and the company"
            " in {2}. Card reconciliation works in one currency only;"
            " reconcile this invoice as a Purchase Invoice instead."
        ).format(card_currency, invoice_currency, company_currency))


def _get_priority_parties(assign_against):
	"""Return set of party names (customer/supplier) that have at least one
	unreconciled Bank Transaction, so we can show those invoices first in the wizard.
	"""
	if assign_against == "Sales Invoice":
		bt_filters = [
			["docstatus", "=", 1],
			["party_type", "=", "Customer"],
			["deposit", ">", 0],
			["unallocated_amount", "!=", 0],
		]
	elif assign_against == "Purchase Invoice":
		bt_filters = [
			["docstatus", "=", 1],
			["party_type", "=", "Supplier"],
			["withdrawal", ">", 0],
			["unallocated_amount", "!=", 0],
		]
	elif assign_against == "Mastercard":
		bt_filters = [
			["docstatus", "=", 1],
			["party_type", "=", "Supplier"],
			["unallocated_amount", "!=", 0],
		]
	else:
		return set()
	parties = frappe.get_all(
		"Bank Transaction",
		filters=bt_filters,
		pluck="party",
		distinct=True,
		ignore_permissions=True,
	)
	return set(p for p in parties if p)


# Params that must not be passed to reportview execute (request-only / reserved)
_REPORTVIEW_DISALLOWED = frozenset(
	("cmd", "data", "ignore_permissions", "view", "user", "csrf_token", "join", "assign_against")
)


def _reportview_kwargs(kwargs):
	"""Return kwargs suitable for reportview.execute (strip request-only params)."""
	return {k: v for k, v in kwargs.items() if k not in _REPORTVIEW_DISALLOWED}


@frappe.whitelist()
def get_bank_transaction_wizard_list(doctype, fields, filters, order_by, start, page_length, assign_against=None, **kwargs):
	"""Return list data for Bank Transaction Wizard with invoices that have
	matching bank transactions prioritised (first in the list), so the first
	page shows reconcilable items even when pagination is 20 or 100.
	Returns the same compressed format as frappe.desk.reportview.get.
	"""
	from frappe.desk.reportview import compress, execute

	if isinstance(filters, str):
		filters = frappe.parse_json(filters) or []
	if isinstance(fields, str):
		fields = frappe.parse_json(fields) if fields != "*" else ["*"]

	start = int(start or 0)
	page_length = int(page_length or 20)
	assign_against = assign_against or "Sales Invoice"
	rv_kw = _reportview_kwargs(kwargs)

	# Journal Entry view lists Bank Transactions directly; no prioritisation needed
	if assign_against == "Journal Entry":
		result = execute(
			doctype=doctype,
			fields=fields,
			filters=filters,
			order_by=order_by,
			start=start,
			page_length=page_length,
			**rv_kw,
		)
		return compress(result, {"doctype": doctype, **rv_kw})

	# For Sales Invoice / Purchase Invoice / Mastercard, put invoices with matching BT first
	party_field = "customer" if assign_against == "Sales Invoice" else "supplier"
	priority_parties = _get_priority_parties(assign_against)

	if not priority_parties:
		result = execute(
			doctype=doctype,
			fields=fields,
			filters=filters,
			order_by=order_by,
			start=start,
			page_length=page_length,
			**rv_kw,
		)
		return compress(result, {"doctype": doctype, **rv_kw})

	# Build priority and non-priority filters (same base filters + party in/not in)
	priority_filters = list(filters or []) + [[doctype, party_field, "in", list(priority_parties)]]
	non_priority_filters = list(filters or []) + [[doctype, party_field, "not in", list(priority_parties)]]

	# Count priority rows with the same permission checks as the list. Not as
	# count(*): Frappe 16 refuses SQL functions as strings, Frappe 15 needs them so.
	total_priority = len(
		execute(
			doctype=doctype,
			fields=[f"`tab{doctype}`.name"],
			filters=priority_filters,
			order_by=None,
			start=0,
			page_length=0,
		)
	)

	if start >= total_priority:
		# Page is entirely in non-priority range
		result = execute(
			doctype=doctype,
			fields=fields,
			filters=non_priority_filters,
			order_by=order_by,
			start=start - total_priority,
			page_length=page_length,
			**rv_kw,
		)
	elif start + page_length <= total_priority:
		# Page is entirely in priority range
		result = execute(
			doctype=doctype,
			fields=fields,
			filters=priority_filters,
			order_by=order_by,
			start=start,
			page_length=page_length,
			**rv_kw,
		)
	else:
		# Page spans priority and non-priority
		priority_len = total_priority - start
		priority_result = execute(
			doctype=doctype,
			fields=fields,
			filters=priority_filters,
			order_by=order_by,
			start=start,
			page_length=priority_len,
			**rv_kw,
		)
		non_priority_result = execute(
			doctype=doctype,
			fields=fields,
			filters=non_priority_filters,
			order_by=order_by,
			start=0,
			page_length=page_length - priority_len,
			**rv_kw,
		)
		result = list(priority_result) + list(non_priority_result)

	return compress(result, {"doctype": doctype, **rv_kw})


@frappe.whitelist()
def change_match_against(selected_match):
    # Permission gate: changing the global match strategy requires write rights
    # on Kefiya Settings.
    frappe.has_permission("Kefiya Settings", ptype="write", throw=True)

    kefiya_setting = frappe.get_single("Kefiya Settings")
    kefiya_setting.assign_against = selected_match
    kefiya_setting.save()


@frappe.whitelist()
def resolve_tan_interaction(fints_login: str, values: str | dict, user_scope: str | None = None):
    """
    When a user was requested to perform a 2FA, this method is called as a callback
    to resolve the interaction. If TAN is disabled, this is effectively a no-op.

    :param fints_login: name of the Kefiya Login
    :param user_scope: the form that asked (e.g. the Kefiya Import), so further
        progress and TAN prompts reach it; defaults to the login

    :return: {"status": "submitted", "accounts": [...]} once the bank
        accepted the TAN and no further interaction is needed: the accounts
        were loaded with it, so the form can offer them right away (None if
        loading them failed). {"status": "tan_required"} while the bank needs
        more. Both carry "docname", the login.
    """
    # Permission gate: this continues an authenticated bank dialog with a
    # user-supplied TAN, so it must require write rights on that login.
    frappe.has_permission("Kefiya Login", ptype="write",
                          doc=fints_login, throw=True)
    if not _use_tan_authentication(fints_login):
        # Old banks / legacy mode: nothing to resolve
        return

    from kefiya.utils.fints_controller import FinTSController, TanInteractionRequired

    if isinstance(values, str):
        values = frappe.parse_json(values)

    tan_mode = None

    if values.get("possible_tan_modes") and values.get("tan_mode") and isinstance(values["possible_tan_modes"], list) and isinstance(values["tan_mode"], str):
        tan_mode = values["tan_mode"]

    tan_medium = values.get("tan_medium") if tan_mode else None
    interactive = {"docname": user_scope or fints_login, "enabled": True}

    try:
        if values.get("mfa_confirmation"):
            # for tan generators, the TAN is permitted here (may also be empty for Mobile TAN 2.0)
            controller = FinTSController(fints_login, interactive, tan_mode=tan_mode, tan_medium=tan_medium, tan=values.get("tan"))
        else:
            # get index of tan_mode in possible_tan_modes
            controller = FinTSController(fints_login, interactive, tan_mode=tan_mode, tan_medium=tan_medium)
    except TanInteractionRequired:
        # will have triggered user interaction via socket -- or, on a
        # decoupled procedure, the bank has not seen the release yet. Said
        # so, rather than returning None for both outcomes: the box used to
        # take silence for success.
        return {"status": "tan_required", "docname": fints_login}

    # The release went through. The login form offers the accounts right
    # away, so they are loaded on the dialog the TAN just opened. Best effort:
    # the release itself has succeeded, and a failure here must not make the
    # prompt report a refused TAN -- a fetch run would then not resume.
    accounts = None
    try:
        accounts = controller.get_fints_accounts()
    except Exception:
        frappe.log_error(
            title="Kefiya: loading accounts after the TAN release failed",
            message=frappe.get_traceback(),
            reference_doctype="Kefiya Login",
            reference_name=fints_login,
        )
    return {"status": "submitted", "docname": fints_login,
            "accounts": accounts}
