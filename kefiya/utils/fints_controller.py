# -*- coding: utf-8 -*-
# Copyright (c) 2019, jHetzer and contributors
# For license information, please see license.txt

from __future__ import unicode_literals

import contextlib
import frappe
import json
import mt940

from dateutil.relativedelta import relativedelta
from fints.client import FinTS3PinTanClient, FinTSClientMode, NeedTANResponse, NeedRetryResponse
from fints.exceptions import FinTSSCARequiredError

from frappe import _
from frappe.utils import now_datetime, cint, time_diff_in_hours
from frappe.utils.file_manager import (
    save_file,
    get_file,
    get_content_hash,
)
from kefiya.utils import fints_response
from kefiya.utils.fints_dialog_state import (
    dialog_is_usable, discard_unusable_dialog,
)
from .import_bank_transaction import (
    ImportBankTransaction,
    resolve_incremental_from_date,
)
from .auto_reconcile import run_after_import
from .assign_payment_controller import AssignmentController
from kefiya.utils import accepted_payee
from kefiya.utils import camt_shape, fints_state_fields, gateway_session
from kefiya.utils import fints_bank_quirks
from kefiya.utils import fints_vop
from kefiya.utils import fints_vop_client
from kefiya.utils import login_siblings
from kefiya.utils import pain_payee
from kefiya.utils import release_outcome
from kefiya.utils import resume_point
from kefiya.utils import sepa_descriptor
from kefiya.utils import tan_challenge
from kefiya.utils import vop_report
from kefiya.utils import vop_rule
from kefiya.utils.fints_interactive import FinTSInteractive  # noqa: F401
from kefiya.utils.fints_masking import mask_iban
from kefiya.utils.fints_tan_session import TanSession

#: How long a parked TAN challenge is still worth replaying. Banks keep a
#: challenge for minutes; a day covers even a decoupled release that someone
#: confirms much later. Beyond that the replay can only fail -- and a failing
#: replay used to end every attempt to use the access.
PARKED_CHALLENGE_MAX_AGE_HOURS = 24

# Weitergereicht, nicht neu definiert: fints_tan_session braucht dieselben
# beiden Ausnahmen, und dieses Modul importiert fints_tan_session -- also
# wohnen sie in fints_errors. Die Namen bleiben hier sichtbar, weil client.py
# sie an drei Stellen von hier holt.
from kefiya.utils.fints_errors import (  # noqa: F401
    InitFailedException,
    TanInteractionRequired,
)
# The bank's refusals in words a user can act on -- see fints_bank_errors.
# Passed on under their old address: the legacy controller and the original's
# tests import them from here.
from kefiya.utils.fints_bank_errors import (  # noqa: F401
    LOGIN_ERRORS,
    FetchFailed,
    FetchRefused,
    FetchTanRequired,
    LoginRejected,
    bank_refusal_message,
    error_log_link,
    explain_login_rejection,
    fetch_fints_transactions,
    log_bank_traffic_on_error,
    throw_fetch_tan_required,
    throw_login_rejected,
)


#: How many of the bank's IBANs an "account not found" message lists before it
#: switches to a count. Enough to identify the access, short enough to read.
OFFERED_IBAN_PREVIEW = 10


#: (connect, read) timeout for every FinTS message, in seconds.
#:
#: python-fints posts each message with ``requests.Session.post()`` and passes
#: no timeout at all, so a gateway that accepts the connection and then says
#: nothing blocks the worker for as long as the operating system lets it. That
#: is not a theoretical concern: it leaves no error, no log line and no commit
#: -- the request simply never ends, the browser keeps showing the last
#: progress step, and everything the request had written is lost. A collective
#: fetch walks 57 logins, so one silent gateway is a site-wide hazard.
#:
#: The read value is the gap BETWEEN bytes, not the total duration, so a slow
#: statement fetch is unaffected; two minutes of complete silence is a dead
#: connection by any reading.
FINTS_TIMEOUT = (15, 120)


def _is_missing_bank_parameters(exc):
    """Is this the "could not fetch BPD" failure, whatever raised it?

    Matched on the message rather than the class: python-fints raises a plain
    FinTSClientError for it, the same class it uses for a dozen unrelated
    things. Narrow on purpose -- everything else must keep propagating.
    """
    text = str(exc or "")
    return "could not fetch BPD" in text


def bank_refusal_text(connection, intro, overrides=None):
    """What the bank actually refused, for the screen -- or None.

    python-fints answers every 9010 with "Error during dialog initialization,
    could not fetch BPD. Please check that you passed the correct bank
    identifier ...", whichever segment the bank meant. On 03.12.2026 a
    refused statement fetch reached the user as "Die Umsaetze liessen sich
    nicht lesen" plus that sentence: wrong twice, nothing was misread and the
    bank identifier was right. The connection keeps the bank's own lines
    (fints_vop_client: last_said), and those are what is shown here -- the
    9xxx ones, with the next step for the codes this app knows.

    Account numbers in the bank's wording are masked like everywhere else.
    None when no refusal was recorded; then the caller keeps its own message.
    """
    import re

    said = getattr(connection, "last_said", None) or ()
    lines = []
    for entry in said:
        try:
            code, text = str(entry[0]).strip(), str(entry[1] or "").strip()
        except Exception:
            continue
        if not code.startswith("9") or (code, text) in lines:
            continue
        lines.append((code, text))
    if not lines:
        return None

    def masked(text):
        text = re.sub(r"\b[A-Z]{2}\d{2}[A-Za-z0-9]{8,26}\b",
                      lambda m: mask_iban(m.group(0)), text)
        return re.sub(r"\b\d{8,}\b", lambda m: "..." + m.group(0)[-4:], text)

    message = intro + "<br>" + "<br>".join(
        "{0}: {1}".format(code, frappe.utils.escape_html(masked(text)))
        for code, text in lines)
    verdict = {"lines": [{"code": code} for code, _text in lines]}
    for hint in fints_response.advice(verdict, overrides):
        message += "<br><br>" + _(hint)
    return message


#: The bank checked the payee and now wants that check confirmed.
VOP_CONFIRMATION_DEMANDED = "3945"

#: There was a diagnostic here that wrote the bank's HIVPP segment to the
#: Error Log on a 3945, so the confirmation could be built from real data
#: instead of guesswork. It could not have worked, and shipping it was a
#: second guess on top of the first.
#:
#: By the time submit_sepa_transfer sees the answer, python-fints has turned
#: the FinTS message into a TransactionResponse -- which holds status,
#: responses and data, and neither the raw segments nor a find_segment_first
#: to look for them in. The log line would have read "HIVPP: not in the
#: response" every time, and read as a fact about the bank.
#:
#: The same applies to the confirmation itself, and that is the real finding:
#: approve_vop_response needs the HIVPP *and* the command segment that was
#: sent, and both are local to _send_pay_with_possible_retry inside the
#: library. Neither can be recovered downstream. Closing this needs the send
#: flow itself, not something bolted to its result.


def _has_bank_parameters(connection):
    """Did this connection actually reach the bank's parameter data?

    The BPD is what a dialog is built from. python-fints starts with an empty
    SegmentSequence and fills it during dialog initialisation, so an empty one
    means the initialisation never got there.

    Unknown shapes answer True: a library version this cannot read must behave
    exactly as it did before this guard existed, and that was "always persist".
    """
    try:
        bpd = getattr(connection, "bpd", None)
        if bpd is None:
            return True
        segments = getattr(bpd, "segments", None)
        if segments is None:
            return True
        return bool(segments)
    except Exception:
        return True


def _apply_connection_timeout(client):
    """Give a FinTS client's HTTP session a timeout it does not bring itself.

    Patches the bound ``request`` of the session python-fints created, which is
    what ``post()`` goes through. Best-effort and idempotent: a library version
    that arranges its connection differently simply keeps its own behaviour
    rather than failing the fetch on the way in.
    """
    try:
        session = client.connection.session
    except AttributeError:
        return
    if getattr(session, "_kefiya_timeout_applied", False):
        return

    original_request = session.request

    def request_with_timeout(*args, **kwargs):
        kwargs.setdefault("timeout", FINTS_TIMEOUT)
        return original_request(*args, **kwargs)

    try:
        session.request = request_with_timeout
        session._kefiya_timeout_applied = True
    except Exception:
        frappe.logger("kefiya").exception(
            "Kefiya: could not put a timeout on the FinTS connection")


def _end_dialog_unless_paused(conn, context=""):
    """End a FinTS dialog -- unless a TAN request parked it.

    A paused dialog is somebody's half-finished authentication: the bank is
    holding a challenge open, and the user is on their way to release it in the
    banking app. Sending HKEND throws that challenge away, so the release, when
    it comes, unlocks nothing and the next attempt starts a fresh one -- which
    is a loop the user cannot get out of by trying harder.
    """
    dialog = getattr(conn, "_standing_dialog", None)
    if dialog is not None and getattr(dialog, "paused", False):
        return

    try:
        conn.__exit__(None, None, None)
    except Exception:
        frappe.logger("kefiya").exception(
            "Kefiya: closing a {0}FinTS dialog failed".format(
                context + " " if context else ""))


#: Key under which the active fetch session lives on ``frappe.local``. Request
#: scoped by construction: frappe.local is rebuilt for every request and every
#: background job, so a session can never outlive the work it belongs to.
_SESSION_KEY = "kefiya_fints_session"


def _active_session():
    return getattr(frappe.local, _SESSION_KEY, None)


def _access_key(kefiya_login):
    """Identify the bank access (online-banking contract) of a login.

    Two logins with the same BLZ and the same FinTS login are the same access
    mapped to two accounts -- the bank sees one contract, and one dialog can
    serve both. The BLZ alone is not enough: two separate contracts at the same
    bank must never share a dialog.
    """
    blz = kefiya_login.blz
    fints_login = kefiya_login.fints_login
    if not (blz and fints_login):
        return None
    return (str(blz), str(fints_login))


def _is_unsupported_operation(exc):
    """True for "this bank does not offer that segment".

    Decided from the stored BPD without ever touching the dialog, so it leaves
    the connection perfectly usable -- and it is the common case here, twelve
    in a single collective run. Every other failure may have left the dialog
    broken or parked.
    """
    try:
        from fints.exceptions import FinTSUnsupportedOperation
    except Exception:
        return False
    return isinstance(exc, FinTSUnsupportedOperation)


def _retire_connection(session, conn):
    """Drop a connection from the session after a command failed on it.

    With a dialog per command, a broken dialog died with the command that broke
    it. In a shared session every later command inherits it, so one failure
    would take down the rest of the login -- or, in a group fetch, the rest of
    the bank access. Retiring it means the next controller opens a fresh dialog
    and pays one handshake, which is what would have happened anyway before.

    A paused dialog is deliberately left alone: a TAN request parks it for the
    user to release later, and ending it would throw that away. It is still
    removed from the session, because nothing may send on a paused dialog.
    """
    for access, registered in list(session.get("connections", {}).items()):
        if registered is conn:
            session["connections"].pop(access, None)

    if conn in session.get("open", []):
        session["open"].remove(conn)

    _end_dialog_unless_paused(conn, "failed")


@contextlib.contextmanager
def fints_session():
    """Hold one FinTS dialog open across everything done inside.

    Without this, a single "fetch everything" for one login builds five
    controllers -- transactions, balance, standing orders, statements, credit
    card -- and each opens its own dialog: HKIDN/HKVVB, authentication, the one
    command that actually carries data, HKEND. The handshake costs several
    round trips, the data costs one, and that ratio is the whole reason a
    collective fetch of 48 accounts takes twelve minutes.

    Inside a session, controllers of the same bank access share one client and
    one open dialog, so the handshake is paid once instead of once per command
    -- and, for a caller that wraps several logins of the same access, once per
    access instead of once per account.

    Nesting is allowed and simply joins the outer session, so wrapping
    fetch_all() is enough for a single login and wrapping a whole group is
    enough for a bank access.

    Outside a session nothing changes: every dialog is opened and closed
    exactly as before.
    """
    if _active_session() is not None:
        yield
        return

    setattr(frappe.local, _SESSION_KEY, {"connections": {}, "open": []})
    try:
        yield
    finally:
        session = _active_session() or {"open": []}
        setattr(frappe.local, _SESSION_KEY, None)
        # Close every dialog this session opened. Guarded per connection: the
        # session ends on the error path too, and a bank that dropped the
        # connection must not turn into a second exception on the way out.
        #
        # A dialog a TAN request parked is left standing. _retire_connection
        # has always spared those; this loop did not, so a challenge parked
        # inside a fetch session was ended again on the way out -- and the
        # release the user then gave in their banking app had nothing left to
        # unlock.
        for conn in session.get("open", []):
            _end_dialog_unless_paused(conn, "shared")



#: Kept as a module-level name because callers throughout this file use it.
_mask_iban = mask_iban


def _advice_block(verdict):
    """What to do about the codes the bank sent, appended to a refusal.

    Empty for a code nobody here has met, and that is the point: the bank's
    own sentence is always shown, and an explanation is added only where we
    know one. An invented explanation reads exactly like a researched one.
    """
    hints = fints_response.advice(verdict)
    if not hints:
        return ""
    return "\n\n" + _("What this means:") + "\n" + "\n".join(
        "• " + _(hint) for hint in hints)



class FinTSController(TanSession):
    reload_accounts = False

    def __init__(self, kefiya_login_docname:str, interactive:bool=False, tan_mode:str=None, tan_medium:str=None, tan:str=..., reload_accounts:bool=False):
        """
        :param tan: the TAN (or empty, for an app confirmation) from the TAN prompt;
            left out for every other request
        :param reload_accounts: load the accounts from the bank even if the login
            has them saved (Load Accounts)
        """
        self.reload_accounts = reload_accounts
        self.kefiya_login = frappe.get_doc("Kefiya Login", kefiya_login_docname)

        # If this is load during a user interaction, verify its permissions (ignore for scheduled background tasks)
        if interactive and interactive["enabled"]:
            frappe.has_permission(ptype="write", doc=self.kefiya_login, throw=True)

        self.name = self.kefiya_login.name
        self.interactive = FinTSInteractive(interactive)
        # Which login, as opposed to which screen. A transfer passes its own
        # docname as the UI scope, and everything that read the login out of
        # that was reading the wrong document.
        self.interactive.fints_login = self.kefiya_login.name

        with explain_login_rejection(self.name):
            self.__init_fints_connection()

            # The original (phamos, 03.12.2026) discards a stored TAN request
            # here for every request that brings no TAN. Not taken over: a
            # parked release is resumed by the fetch and the transfer paths as
            # well (decoupled confirmation, send_transfer_tan), and throwing it
            # away there loses the state of an order the bank may be holding.
            # A stale request is discarded below, by its age.

            # If state is new and did not setup tan requirements, init tan mode (and probably ask user for mode and medium).
            #
            # This is the first message that reaches the bank on a fresh
            # connection, and python-fints turns EVERY 9xxx answer to a dialog
            # that is not yet open into FinTSClientPINError -- "PIN wrong?".
            # Without the bank traffic the user only read "Login Failed",
            # whatever the bank had actually said: a Consorsbank access was
            # tried three times with two login names, with nothing in the
            # Error Log to tell which part the bank refused. Record the
            # traffic here as well, and show the bank's own answer.
            error_log = frappe._dict()
            try:
                with log_bank_traffic_on_error(
                        self.fints_connection,
                        _("Kefiya: Could not sign in")) as error_log:
                    tan_ready = self.__init_tan_mode(tan_mode, tan_medium, tan)
            except LOGIN_ERRORS as e:
                throw_login_rejected(self.name, e, error_log)
            if tan_ready is False:
                raise TanInteractionRequired()

            # What became of a parked release, in one word -- see release_outcome.
            # Set BEFORE the block below, so a caller that reads it always finds
            # one: an access with nothing parked has nothing released either.
            self.release_outcome = release_outcome.NOTHING_PARKED
            self.release_failure = ""

            # If there is an open TAN request, try to fulfill it.
            #
            # Not while a dialog of this access is already standing: resume_dialog()
            # refuses to run inside one, and it would be pointless anyway -- an open
            # dialog means the access is authenticated, so this login's parked
            # challenge is a leftover from an earlier attempt and has nothing left
            # to unlock.
            if self.kefiya_login.stored_tan_blob \
                    and not self.fints_connection._standing_dialog:
                # A challenge lives only as long as the bank keeps the dialog
                # behind it. Nothing expired it on our side, so an unanswered
                # challenge stayed parked forever -- and replaying it does not
                # fail quietly: the bank answers without a TAN status, fints
                # raises, and the raise ends every attempt to use this access. One
                # challenge nobody released in July made an account unable to send
                # anything in August.
                if self.__parked_challenge_is_stale():
                    self.__discard_parked_challenge()
                elif tan_challenge.typed_tan_missing(
                        cint(self.kefiya_login.stored_tan_state_decoupled),
                        tan):
                    # A photoTAN waits for digits and none came. Any request
                    # on this access -- a fetch, a second press of Send --
                    # used to resume it with an empty TAN, and the bank
                    # refused the order and ended the dialog ("9941 TAN nicht
                    # numerisch", comdirect, 18.12.2026). Never answered so.
                    #
                    # Unattended, while the bank may still keep it: left
                    # alone, the person may be typing the digits right now.
                    # Attended: the person has started something new on this
                    # access, so the unanswered challenge goes -- nothing of
                    # it reached the bank without its TAN. Not asked again
                    # for it here: which orders it belongs to is not stored,
                    # and a TAN typed into a box for the orders on screen
                    # must never release -- and mark as sent -- other ones.
                    if not getattr(self.interactive, "enabled", False) \
                            and tan_challenge.typed_challenge_still_open(
                                self.kefiya_login.tan_state_updated,
                                now_datetime()):
                        raise TanInteractionRequired()
                    self.__discard_parked_challenge()
                else:
                    self.release_outcome = release_outcome.PENDING
                    try:
                        self._resume_and_answer_the_parked_tan(tan)
                    except TanInteractionRequired:
                        # The legitimate "ask the user" path, not a failure -- but
                        # the dialog behind it is gone all the same. The exception
                        # leaves resume_dialog()'s block, its __exit__ ends the
                        # dialog, and the client goes on holding a reference to it.
                        # Dropping that reference is what lets the next attempt
                        # open a fresh dialog instead of sending on a dead one.
                        discard_unusable_dialog(self.fints_connection)
                        raise
                    except Exception:
                        # Two things are wrong here at once, and each needs its own
                        # cleanup.
                        #
                        # resume_dialog() clears the client's reference to the
                        # dialog when its block ends -- but it has no try/finally,
                        # so an exception inside skips that line and leaves an
                        # ENDED dialog registered. Inside a fetch session that
                        # client is shared by every login of the bank access, so
                        # each of them in turn joins the wreck: "Cannot send on
                        # dialog that is not open", for one account after another.
                        discard_unusable_dialog(self.fints_connection)

                        # And the bank does not accept this challenge any more.
                        # Keeping it would brick the access; throwing it away costs
                        # one fresh TAN, which the ordinary login now asks for.
                        self.__discard_parked_challenge()

                        # Swallowed on purpose -- the fetch path goes on with a
                        # fresh login -- but not silently, and not as a success.
                        # This branch wrote nothing anywhere, and send_transfer_tan
                        # then read a constructor that had not raised as a release
                        # that had gone through: Auftrag A, 03.09.2026,
                        # marked "Sent" on the bank's 9010 "Auftrag wurde nicht
                        # ausgefuehrt". The word below is what the transfer path
                        # reads instead, and the log carries the bank's own
                        # sentences, which python-fints' exception replaces with
                        # one about a wrong bank URL.
                        self.release_outcome = release_outcome.FAILED
                        self.release_failure = self.__note_the_failed_release()

            # After successful login/tan verification fetch available accounts if not already present
            if self.__fetch_fints_accounts() is False:
                raise InitFailedException()

            # Afterwards the controller/connection is ready to go for further operations
            if self.kefiya_login.failed_connection:
                self.kefiya_login.failed_connection = 0
                self.kefiya_login.save()

            self.interactive.show_progress_realtime(
               _("Connection established"), 100, reload=False
            )

    def _record_statement_answers(self, dialog):
        """Keep the bank's lines for the statement request -- for
        _note_empty_answer, which had nothing to show otherwise.

        It read ``last_said`` from the VoP-aware client, and on 20.11.2026
        every one of four empty answers said "(nothing recorded)": that
        notebook is not kept on the path the statement request takes. So the
        lines are taken where the answer arrives, at this dialog's send.
        Never raises -- a notebook must not stop a fetch.
        """
        self._statement_lines = []
        try:
            original = dialog.send
        except Exception:
            return

        def send(*args, **kwargs):
            answer = original(*args, **kwargs)
            try:
                for line in fints_response.lines_in_message(answer):
                    self._statement_lines.append(
                        (line.get("code"), line.get("text"),
                         line.get("reference")))
                del self._statement_lines[:-40]
            except Exception:
                pass
            return answer

        try:
            dialog.send = send
        except Exception:
            pass

    def _note_empty_answer(self, from_date, to_date):
        """Write down what the bank said when it delivered no bookings.

        From 16.11.2026 every fetch of both comdirect accounts came back
        empty -- not even the bookings of the same window that earlier fetches
        had delivered -- and nothing anywhere said why: no error, no TAN
        request, just "No transaction found". Whether the bank sent nothing,
        refused quietly or asked for something kefiya did not read could not
        be told apart, because its answer was not kept.

        Now its lines (return codes and texts, as fints_vop_client keeps them)
        go onto the login's timeline -- once a day, not on every fetch.
        Never raises.
        """
        try:
            from frappe.utils import nowdate

            from kefiya.utils.fints_tan_session import note_on_login

            cache = frappe.cache()
            if not cache.set(cache.make_key("kefiya_empty_note:{0}:{1}".format(
                    self.kefiya_login.name, nowdate())), 1, ex=86400,
                    nx=True):
                return
            said = (getattr(self, "_statement_lines", None)
                    or getattr(self.fints_connection, "last_said", None)
                    or ())
            lines = ["{0} {1}{2}".format(
                code or "", text or "",
                " [Segment {0}]".format(ref) if ref else "")
                for code, text, ref in list(said)[-12:]]
            note_on_login(self.kefiya_login.name, "\n".join(
                [_("Period {0} to {1}.").format(
                    frappe.utils.formatdate(from_date),
                    frappe.utils.formatdate(to_date)),
                 _("What the bank said:")]
                + (lines or [_("(nothing recorded)")])),
                heading=_("The bank delivered no bookings"))
        except Exception:
            pass

    def _refuse_a_refused_order(self, response=None):
        """Stop where the bank turned the order down. Answers the verdict.

        The last question on every money path, and it was asked on exactly
        one of them. submit_sepa_transfer read the answer; the payee release
        and the direct debit both ended with

            frappe.log_error("... completed without TAN challenge")
            return {"status": "submitted"}

        -- noting that the bank had said something, and reporting success
        anyway. Same file, same question, three different answers.

        :param response: what the bank last said; the answer to the TAN when
            omitted, which is where this is called from after a release
        :return: the verdict, for a caller that also wants the unsigned guard
        """
        if response is None:
            response = getattr(
                self.fints_connection, "init_tan_response", None)
        verdict = fints_response.verdict_of(response)
        if not fints_response.refused(verdict):
            return verdict
        frappe.log_error(
            title="Kefiya: the bank refused the order",
            message="login={0}\n{1}\n\nSEPA schema sent: {2}\nSEPA formats"
                    " the bank lists: {3}".format(
                        self.kefiya_login.name,
                        fints_response.as_text(verdict),
                        getattr(self, "sepa_schema", None) or "(not chosen)",
                        ", ".join(getattr(self, "sepa_formats_listed", None)
                                  or []) or "(none read)"),
        )
        frappe.throw(
            _("The bank refused this order. It was NOT sent.\n\n{0}").format(
                fints_response.as_text(verdict))
            + _advice_block(verdict),
            title=_("Refused by the bank"),
        )

    def __init_fints_connection(self):
        """Private: Initialise new fints connection.

        :return: None
        """
        if hasattr(self, "fints_connection"):
            return

        # Inside a fetch session, the logins of one bank access share a single
        # client -- and with it the dialog that client_session() keeps open. A
        # second login of the same access then costs one command instead of a
        # full handshake. Strictly keyed on (BLZ, FinTS login): routing a
        # login's requests through another contract's credentials would read
        # the wrong accounts, so anything else gets its own connection.
        session = _active_session()
        access = _access_key(self.kefiya_login) if session else None
        if access and access in session["connections"]:
            self.fints_connection = session["connections"][access]
            return

        # "TAN once per bank": before opening a brand-new dialog (which would
        # trigger a fresh SCA/TAN), try to reuse an already-authenticated FinTS
        # session from a sibling login of the same bank (same blz + fints_login).
        self._seed_client_state_from_sibling()

        self.interactive.show_progress_realtime(
            _("Initialise connection"), 10, reload=False
        )

        try:
            # The library's own class, unless this is the one release the
            # missing VoP branch was written against. See fints_vop_client.
            client_class = fints_vop_client.client_class() or FinTS3PinTanClient
            # What single banks do differently (Consorsbank's signature
            # header, login release and two-step reads). Every other bank
            # gets exactly the class above. See fints_bank_quirks.
            client_class = fints_bank_quirks.with_bank_quirks(client_class)
            self.fints_connection = client_class(
                self.kefiya_login.blz,
                self.kefiya_login.fints_login,
                self.kefiya_login.get_password("fints_password"),
                self.kefiya_login.fints_url,
                product_id=self.kefiya_login.get_password("product_id"),
                mode=FinTSClientMode.INTERACTIVE,
                from_data=self.kefiya_login.stored_client_blob,
                # Die Kennung, unter der die Bank dieses Geraet kennt. Ohne
                # sie schickt die Bibliothek HKSYN(NEW_SYSTEM_ID), die Bank
                # sieht ein neues Geraet und verlangt eine volle
                # Authentifizierung -- nach jedem verworfenen Zustand aufs
                # Neue. Ein mitgegebener Blob sticht sie: set_data laeuft
                # nach dem Konstruktor, der frische Zustand gewinnt.
                system_id=fints_state_fields.usable_system_id(
                    self.kefiya_login.get(
                        fints_state_fields.SYSTEM_ID_FIELD)),
            )
        except Exception as e:
            frappe.throw(
                _("Could not conntect to fints server with error<br>{0}").format(
                    frappe.utils.escape_html(str(e))
                )
            )

        # The library posts every message without a timeout; give it one before
        # the first message goes out.
        _apply_connection_timeout(self.fints_connection)

        # Offer it to the rest of the session, so the next login of this access
        # joins this client instead of opening its own.
        if access:
            session["connections"][access] = self.fints_connection

    @contextlib.contextmanager
    def client_session(self):
        """Open a FinTS dialog, join the open one, or leave it open.

        Three cases. A dialog is already standing on this client: join it, and
        leave closing to whoever opened it. A fetch session is active: open the
        dialog and hand it to the session, which keeps it open for every
        further command and closes it at the end. Neither: open and close it
        here, exactly as before this existed.

        Every read below used to open the client directly, and
        FinTS3PinTanClient refuses to be entered twice ("Cannot double
        __enter__"). One dialog per command means an HKIDN/HKVVB round trip
        plus authentication plus an HKEND for every single command -- which is
        where nearly all the time of a fetch goes. The data itself is one
        message; the handshake around it is four.

        Joining an already-open dialog lets a caller wrap a whole login, or a
        whole bank access, in one dialog and pay that cost once. Nothing
        changes for callers that do not: with no standing dialog this behaves
        exactly as before.

        Deliberately not used by the money paths (submit_sepa_transfer,
        submit_sepa_debit). Those park the dialog on a TAN request, and
        freezing a dialog that a surrounding fetch is still using would break
        it.
        """
        conn = self.fints_connection
        session = _active_session()

        # A dialog that was ended but never unregistered cannot be sent on, and
        # joining it is how one login's parked TAN broke every later login of
        # the same access. Dropped here so the normal open path runs.
        if conn._standing_dialog and not dialog_is_usable(conn):
            if discard_unusable_dialog(conn) and session is not None:
                # The shared client is only as good as its dialog was: take it
                # out so the next login builds a clean one rather than
                # inheriting whatever put this one in this state.
                session.get("connections", {}).pop(
                    _access_key(self.kefiya_login), None)

        if conn._standing_dialog:
            # Joining a dialog somebody else opened. Inside a session that is
            # the normal case -- every command after the first lands here, and
            # so does every login of the access after the first -- so a failure
            # has to retire the connection exactly as the opener below does.
            # Without that, a TAN request parks the dialog and leaves it
            # registered, and the next command sends on a frozen dialog:
            # "Cannot send() on a paused dialog", for every remaining account
            # of that bank.
            #
            # With no session the dialog belongs to a surrounding `with conn:`
            # that will clean up after itself. Retiring it here would close a
            # dialog still in use.
            if session is None:
                yield conn
                return

            try:
                yield conn
            except Exception as exc:
                if not _is_unsupported_operation(exc):
                    _retire_connection(session, conn)
                raise
            return

        if session is None:
            with conn:
                yield conn
            return

        try:
            conn.__enter__()
        except Exception:
            # A dialog whose init failed -- wrong credentials, bank in
            # maintenance -- leaves _standing_dialog set but never opened.
            # python-fints then reads that as "a dialog is standing", so the
            # next login of this access would join a dialog that is dead, and
            # every command on it would fail. One bad handshake would take the
            # whole access down for the rest of the run. Take it out of the
            # session so the next controller starts clean.
            _retire_connection(session, conn)
            raise

        session["open"].append(conn)
        try:
            yield conn
        except Exception as exc:
            # Anything but an unsupported segment may have left the dialog
            # broken or parked, and every later command in this session would
            # inherit it.
            if not _is_unsupported_operation(exc):
                _retire_connection(session, conn)
            raise

    def _refuse_inside_fetch_session(self):
        """Refuse to move money through a dialog a fetch is sharing.

        A transfer or direct debit parks the dialog on the TAN request
        (pause_dialog). The read paths avoid that by construction: a parked
        dialog is retired from the session so nothing sends on it again. The
        money paths cannot be retired the same way, because parking is their
        SUCCESS case -- they return "tan_required" rather than raising -- so the
        session would keep handing a frozen dialog to every later command.

        Nothing does this today: fetching and transferring are separate
        requests. But since a controller built inside a session adopts the
        shared client, it became possible, and a corrupted collective fetch is
        a far worse outcome than a refused order.
        """
        if _active_session() is not None:
            frappe.throw(_(
                "A SEPA order cannot be sent while a bank fetch is running."
                " Wait for the fetch to finish and send it again."
            ))

    @contextlib.contextmanager
    def trusted_client_context(self):
        """
        Opens the fints client context (will most likely generate a new fints dialog) and checks if a TAN is requested.
        If so, it will be requested from the user and the context body will be skipped.
        """
        with self.client_session():
            if self.is_tan_required_and_requested(self.fints_connection.init_tan_response):
                raise TanInteractionRequired()

            yield self.fints_connection

    def is_tan_required_and_requested(self, response) -> bool:
        """Does the bank want a TAN -- and has somebody been asked for it?

        Gefragt wird nur, wo jemand antworten kann. Der Zeitplan baut seinen
        Controller mit interactive=False, und hier wurde trotzdem geparkt und
        eine Aufforderung verschickt. Um 05:01 bestaetigt niemand eine
        Freigabe in einer Banking-App: jede Nacht blieben zehn geparkte
        Anfragen zurueck, eine je Konto des Zugangs, und die Bank haelt fuer
        jede davon einen Dialog offen -- so steht es im Docstring von
        _park_tan_challenge. Sie veralteten, und eine veraltete antwortet::

            9050 Die Nachricht enthaelt Fehler.
            9800 Dialog abgebrochen
            9210 Auftrag abgelehnt - Auftrag auf Kundenwunsch abgebrochen.

        Unbeaufsichtigt ist die Antwort dieselbe -- eine TAN ist noetig --,
        aber nichts wird geparkt und niemand wird gefragt. Eine Anfrage, die
        niemand beantwortet, ist Muell, fuer den ein Institut einen Dialog
        offen haelt.

        :param response: The response object from the FinTS server
        :return: True if a TAN is required (and, where somebody is there,
            requested), False otherwise
        """
        if not isinstance(response, NeedTANResponse):
            return False

        # Unattended, nobody is asked -- but what the bank wanted released is
        # written down all the same (release_trigger).
        if not self.interactive.enabled:
            self._note_release_request(response, False)
            return True

        self.ask_for_tan(response)
        return True

    def __parked_challenge_is_stale(self):
        """Is the parked TAN challenge too old to still be worth replaying?

        Banks keep a challenge for minutes. A day is generous even for a
        decoupled release that someone confirms after a long lunch -- and every
        hour beyond that is an hour in which the replay can only fail.
        """
        parked_since = self.kefiya_login.tan_state_updated
        if not parked_since:
            # No timestamp means the state predates the field. Old by definition.
            return True

        return time_diff_in_hours(now_datetime(), parked_since) > PARKED_CHALLENGE_MAX_AGE_HOURS

    def __note_the_failed_release(self):
        """Write down that answering the parked challenge failed, and how.

        Called from inside the except block, so the traceback is still the
        one that matters. Answers the bank's own words for a message to a
        person; never raises, because it runs on a path that is already
        cleaning up.
        """
        try:
            said = fints_vop_client.what_the_bank_said(self.fints_connection)
        except Exception:
            said = "(the bank's words could not be read)"
        # What provoked the answer. A message-level refusal names no segment,
        # so without this line the reader is left to guess which one the bank
        # meant -- and guessing it cost four days on one transfer.
        try:
            sent = fints_vop_client.what_was_sent(self.fints_connection)
        except Exception:
            sent = "(could not be read)"
        try:
            frappe.log_error(
                title="Kefiya: the parked release could not be answered",
                message=(
                    "login={0}\n\nThe status query on the parked challenge"
                    " failed, so what became of the order is NOT known from"
                    " here. The challenge has been discarded and the order is"
                    " not marked as sent; whether the bank carried it out has"
                    " to be read in the online banking."
                    "\n\nWhat was sent: {3}"
                    "\n\nWhat the bank said:\n{1}\n\n{2}"
                ).format(self.kefiya_login.name, said, frappe.get_traceback(),
                         sent),
                reference_doctype="Kefiya Login",
                reference_name=self.kefiya_login.name,
            )
        except Exception:
            pass
        return said

    def __discard_parked_challenge(self):
        """Forget a challenge that can no longer be released.

        Cleared directly rather than through _persist_fints_state, because the
        client state at this moment may be the one the failed replay left
        behind -- and that is not a state worth keeping, let alone sharing with
        the sibling logins of the same bank.

        Written like every other piece of connection state, without save():
        the timestamp check that save() makes failed here just as it did in
        _persist_fints_state when a fetch and a transfer met on one access.
        """
        self.kefiya_login.stored_tan_blob = None
        self.kefiya_login.stored_tan_state_decoupled = 0
        self.kefiya_login.stored_vop_id_blob = None
        self.kefiya_login.stored_dialog_blob = None
        self._write_state_fields()

    def _forget_client_state(self):
        """Drop the stored connection state of this login and its siblings.

        The siblings matter: the state belongs to the bank access, not to
        the one login, and _seed_client_state_from_sibling hands the
        freshest copy to whichever login has none. Clearing one row would
        fetch the same unusable state straight back from the one next door.

        Which fields that is, and the discard itself, live on the document:
        the button "Reset Connection" has to do exactly the same thing, and
        for a while it did not -- it cleared one row of fifteen.

        :return: True when the state is really gone, False when it could not
            be written. The caller says different things in the two cases: a
            message that promises a discard which did not happen sends the
            user back into the same wall, and this one hid behind exactly
            that sentence for a day.
        """
        try:
            self.kefiya_login.discard_connection_state()
            self.kefiya_login.save()
            # The throw that follows rolls the transaction back; without
            # this the discarded state comes back with it.
            frappe.db.commit()
            return True
        except Exception:
            frappe.log_error(
                title="Kefiya: discarding the unusable client state failed",
                message=frappe.get_traceback(),
                reference_doctype="Kefiya Login",
                reference_name=self.kefiya_login.name,
            )
            return False

    def _write_state_fields(self):
        """Write the connection state straight to the row, without save().

        save() compares the login's timestamp with the one it was loaded
        with. On 25.11.2026 a collective fetch and a transfer worked on the
        same Volksbank access at the same time; the fetch wrote the login,
        and the transfer's save() then refused: "Volksbank ... (Kefiya
        Login) has been modified after you have opened it" -- the accounts
        could not be loaded, and the payee release ended there. These fields
        are the bank's state, not an edit; the last writer is right, and
        the row's modified stays as it is.

        The values come from get_valid_dict(), the same conversion save()
        writes with: a Check that is None becomes 0, and so on per field
        type. Raw set_value does none of that -- on 27.11.2026 every fetch
        ended on (1048, "Column 'stored_tan_state_decoupled' cannot be
        null") because a None went to the column unconverted.
        """
        row = self.kefiya_login.get_valid_dict()
        values = {field: row[field] for field in fints_state_fields.PERSISTED
                  if field in row}
        frappe.db.set_value("Kefiya Login", self.kefiya_login.name, values,
                            update_modified=False)

    def _persist_fints_state(self, tan_state=None, clear:bool=False):
        """Persist the current client/dialog state to the database.
        :param tan_state: An additional TAN state to persist if given.
        :param clear: Reset all the stored states
        :return: None
        """
        # A state without bank parameters is worse than no state at all. It is
        # restored on the next attempt, the dialog it builds has no BPD, and
        # python-fints answers "could not fetch BPD" -- which persists the same
        # empty state again. A send that failed once then fails the same way
        # for good, and the only way out is deleting the field by hand.
        #
        # So an empty BPD keeps the last good state rather than overwriting it.
        # The cost of being wrong here is one extra handshake; the cost of the
        # other direction is an access nobody can use.
        if _has_bank_parameters(self.fints_connection):
            self.kefiya_login.stored_client_blob = \
                self.fints_connection.deconstruct(including_private=True)

        # Und die Kundensystem-ID daneben, nicht nur im Blob. Sie ueberlebt
        # damit das Verwerfen eines kaputten Zustands, und die Bank erkennt
        # das Geraet wieder, statt eine neue starke Authentifizierung zu
        # verlangen. Ausserhalb des BPD-Zweiges, weil eine ID, die die Bank
        # schon vergeben hat, auch dann gilt, wenn der Dialog sonst nichts
        # Brauchbares hinterlassen hat.
        system_id = fints_state_fields.usable_system_id(
            getattr(self.fints_connection, "system_id", None))
        if system_id:
            self.kefiya_login.set(
                fints_state_fields.SYSTEM_ID_FIELD, system_id)

        if tan_state and isinstance(tan_state, NeedTANResponse):
            self.kefiya_login.stored_tan_blob = tan_state.get_data()
            self.kefiya_login.stored_tan_state_decoupled = tan_state.decoupled
            # And the VoP-ID, for the same reason `decoupled` is carried by
            # hand one line up: get_data() serialises the command and the TAN
            # request only. A challenge parked with a payee check comes back
            # without one, the approval segment HKVPA(vop_id=...) is then not
            # sent with the TAN, and the bank refuses -- 3945, "Freigabe ohne
            # VOP-Bestaetigung nicht moeglich". Which is what every Volksbank
            # transfer ended on.
            self.kefiya_login.stored_vop_id_blob = fints_vop.vop_id_of(tan_state)
            self.kefiya_login.stored_dialog_blob = self.fints_connection.pause_dialog()
            # Und bei welchem Gateway der Bank dieser Dialog steht. Die
            # Wiederaufnahme baut eine neue HTTPS-Sitzung auf und landete
            # damit bei jedem zweiten Mal beim anderen Gateway, das den
            # Dialog nicht kennt -- "9800 FGW Gatewaywechsel A/B". Die
            # Freigabe, die der Nutzer da schon gegeben hatte, war damit
            # verloren. Siehe gateway_session.
            self.kefiya_login.stored_gateway_blob = gateway_session.to_blob(
                gateway_session.cookies_of(self.fints_connection))
        else:
            self.kefiya_login.stored_tan_blob = None
            self.kefiya_login.stored_tan_state_decoupled = 0
            self.kefiya_login.stored_vop_id_blob = None
            self.kefiya_login.stored_dialog_blob = None
            self.kefiya_login.stored_gateway_blob = None

        self._write_state_fields()

        # A clean, TAN-free authenticated state was just persisted -> share it
        # with the sibling logins of the same bank so a single TAN unlocks every
        # account ("TAN once per bank"). Never propagate a state that still
        # carries a pending TAN challenge.
        if not (tan_state and isinstance(tan_state, NeedTANResponse)):
            self._propagate_client_state_to_siblings()

    def _sibling_login_filters(self):
        """Filters selecting the OTHER Kefiya Logins that share this login's
        bank credentials (same BLZ + FinTS login) -- i.e. the same
        online-banking access, just mapped to different bank accounts.
        Returns None when this login has no usable credentials yet.

        The rule itself is in login_siblings, frappe-free, because the
        document needs the same one for "Reset Connection".
        """
        return login_siblings.same_access(
            self.kefiya_login.name, self.kefiya_login.blz,
            self.kefiya_login.fints_login)

    def _seed_client_state_from_sibling(self):
        """If this login has no stored FinTS client state, borrow the freshest
        one from a sibling login of the same bank so a single TAN authorises
        every account of that bank. The encrypted blob is portable because it is
        sealed with the site key, not a per-record salt. In-memory only; it is
        persisted on the next successful _persist_fints_state(). Best-effort --
        on any problem we simply fall back to the normal (per-login) TAN flow."""
        try:
            if self.kefiya_login.stored_client_state:
                return
            filters = self._sibling_login_filters()
            if not filters:
                return
            filters["stored_client_state"] = ("is", "set")
            rows = frappe.get_all(
                "Kefiya Login",
                filters=filters,
                fields=["stored_client_state",
                        fints_state_fields.SYSTEM_ID_FIELD],
                order_by="client_state_updated desc",
                limit=1,
            )
            if rows and rows[0].stored_client_state:
                self.kefiya_login.stored_client_state = rows[0].stored_client_state
                # Die Kundensystem-ID gehoert dem Zugang, nicht dem Login:
                # ein neu angelegtes Login desselben Zugangs soll das Geraet
                # erben statt sich bei der Bank als ein weiteres anzumelden.
                geerbt = fints_state_fields.usable_system_id(
                    rows[0].get(fints_state_fields.SYSTEM_ID_FIELD))
                if geerbt and not self.kefiya_login.get(
                        fints_state_fields.SYSTEM_ID_FIELD):
                    self.kefiya_login.set(
                        fints_state_fields.SYSTEM_ID_FIELD, geerbt)
        except Exception:
            frappe.log_error(
                title="Kefiya: seed client state from sibling failed",
                message=frappe.get_traceback(),
            )

    def _propagate_client_state_to_siblings(self):
        """Share this login's freshly authenticated FinTS client state with the
        sibling logins of the same bank that have no state yet (or an older one),
        so one TAN unlocks every account. Best-effort; never raises."""
        try:
            filters = self._sibling_login_filters()
            state = self.kefiya_login.stored_client_state
            mine = self.kefiya_login.client_state_updated
            meine_system_id = fints_state_fields.usable_system_id(
                self.kefiya_login.get(fints_state_fields.SYSTEM_ID_FIELD))
            if not (filters and state):
                return
            siblings = frappe.get_all(
                "Kefiya Login",
                filters=filters,
                fields=["name", "stored_client_state", "client_state_updated",
                        "stored_tan_state", "stored_dialog_state"],
            )
            for s in siblings:
                # Never pull the client state out from under a parked
                # challenge. A paused dialog belongs to the client state it was
                # frozen with -- message counters, dialog id, signature
                # counter -- so replacing that state leaves the user releasing
                # the payment in their banking app while the resumed dialog no
                # longer fits its client, and the release fails.
                #
                # This went unnoticed until the challenge started surviving at
                # all: before that it was destroyed by the unpacking bug long
                # before a sibling could overwrite anything. The parallel fetch
                # makes it near-certain, because the siblings of one access now
                # run seconds apart.
                if s.stored_tan_state or s.stored_dialog_state:
                    continue

                # keep a sibling's own session if it is at least as fresh
                if s.stored_client_state and mine and s.client_state_updated and s.client_state_updated >= mine:
                    continue
                geteilt = {"stored_client_state": state,
                           "client_state_updated": mine}
                # Dasselbe Geraet fuer den ganzen Zugang. Nur setzen, nie
                # leeren: ein Geschwister ohne eigene ID wuerde sich sonst
                # bei der Bank neu anmelden und eine TAN kosten.
                if meine_system_id:
                    geteilt[fints_state_fields.SYSTEM_ID_FIELD] = \
                        meine_system_id
                frappe.db.set_value(
                    "Kefiya Login",
                    s.name,
                    geteilt,
                    update_modified=False,
                )
        except Exception:
            frappe.log_error(
                title="Kefiya: propagate client state to siblings failed",
                message=frappe.get_traceback(),
            )

    def __init_tan_mode(self, tan_mode:str=None, tan_medium:str=None, tan:str=...) -> bool:
        """
        Initializes the TAN mode to use. If there are multiple TAN mechanisms available, the user is asked to choose one (if no choise is permitted).

        :param tan_mode: The name of the TAN mechanism to use (choice was already made, if permitted)
        :param tan_medium: The name of the TAN medium (on several devices, ...) to use (choice was already made, if permitted)
        :return bool: Indicates if initialization was complete or should be stopped (because user interaction is required)
        """
        if not self.fints_connection.get_current_tan_mechanism():
            self.interactive.show_progress_realtime(
                _("Initialise TAN settings"), 20, reload=False
            )

            self.fints_connection.fetch_tan_mechanisms()

            mechanisms = self.fints_connection.get_tan_mechanisms().items()

            if len(mechanisms) == 0:
                frappe.throw(_("No TAN mechanisms available"))

            mechanism_names = ["{p.security_function}: {p.name}".format(p=m[1]) for m in mechanisms]

            # If there is only one tan mechanism available, use it without asking
            if len(mechanisms) == 1:
                tan_mode = mechanism_names[0]

            if tan_mode and tan_mode in mechanism_names:
                # set tan mechanism
                selected_mode = list(mechanisms)[mechanism_names.index(tan_mode)]
                self.fints_connection.set_tan_mechanism(selected_mode[0])
            else:
                # request tan mechanism from user
                self.interactive.request_tan_mechanism(mechanism_names)
                return False

        # discover tan medium handling
        if self.fints_connection.selected_tan_medium is None and self.fints_connection.is_tan_media_required():
            m = self.fints_connection.get_tan_media() # this request can already trigger another TAN request, which is not cool, but for other banks this makes more sense hopefully
            medium_names = None

            if len(m[1]) == 1:
                self.fints_connection.set_tan_medium(m[1][0])
            elif len(m[1]) == 0:
                # This is a workaround for when the dialog already contains return code 3955.
                # This occurs with e.g. Sparkasse, which apparently does not require us to choose a
                # medium for pushTAN but is totally fine with keeping "" as a TAN medium.
                self.fints_connection.selected_tan_medium = ""
            elif tan_medium and tan_medium in [mm.tan_medium_name for mm in m[1]]:
                self.fints_connection.set_tan_medium(next(mm for mm in m[1] if mm.tan_medium_name == tan_medium))
            else:
                # Multiple tan media available. Prompt user
                medium_names = []
                for mm in m[1]:
                    medium_names.append("Medium {p.tan_medium_name}: Phone no. {p.mobile_number_masked}, Last used {p.last_use}".format(p=mm))

                self.interactive.request_tan_mechanism([tan_mode], medium_names)
                return False

            # if the request already claimed a tan, persist state and ask for tan
            if self.fints_connection.init_tan_response and self.fints_connection._standing_dialog:
                # Unattended: nobody gives the release, so nothing is parked
                # and nobody's phone is woken -- the same rule as
                # is_tan_required_and_requested. This path asked regardless,
                # and the nightly extra reads (kefiya_schedule
                # ._fetch_extras_unattended) would have hit it.
                if not self.interactive.enabled:
                    self._note_release_request(
                        self.fints_connection.init_tan_response,
                        attended=False)
                    return False
                # (Only!) If the tan request opened a dialog, which can be paused for later (continue after user-interaction)
                # If not, it needs to be skipped (leads to multiple requests on the phone, but there is now option to persist the state, and it works)
                self.ask_for_tan(self.fints_connection.init_tan_response, possible_tan_modes=[tan_mode], possible_tan_mediums=medium_names)
                return False

        return True

    def __saved_sepa_accounts(self):
        """The accounts saved at the last account load, or None."""
        saved = self.kefiya_login.get("sepa_accounts")
        if not saved:
            return None
        try:
            from fints.models import SEPAAccount
            return [SEPAAccount(**account) for account in json.loads(saved)] or None
        except (ValueError, TypeError):
            return None

    def __fetch_fints_accounts(self) -> bool:
        """Fetch FinTS Accounts.

        :return: True on success. False or an exception otherwise.
        """
        if hasattr(self, 'fints_accounts'):
            return True

        # Saved accounts spare an import a second bank dialog, and with it a
        # second chance for the bank to ask for a TAN
        saved_accounts = None if self.reload_accounts else self.__saved_sepa_accounts()
        if saved_accounts:
            self.fints_accounts = saved_accounts
            return True

        error_log = frappe._dict()
        try:
            with log_bank_traffic_on_error(self.fints_connection, _("Kefiya: Could not load accounts")) as error_log, \
                    self.trusted_client_context() as client:
                self.interactive.show_progress_realtime(
                    _("Loading accounts"), 30, reload=False
                )

                accounts_response = client.get_sepa_accounts()
                if self.is_tan_required_and_requested(accounts_response):
                    return False

                self.fints_accounts = accounts_response
                self.kefiya_login.iban_list = json.dumps(
                    [a.iban for a in self.fints_accounts if getattr(a, "iban", None)]
                )
                self.kefiya_login.sepa_accounts = json.dumps(
                    [a._asdict() for a in self.fints_accounts]
                )

                # Reading the accounts is part of the first initialization. So after this was successful, the
                # client state can be persisted for future use.
                self._persist_fints_state()

                self.interactive.show_progress_realtime(
                    _("Loading accounts completed"), 100, reload=True
                )
                return True

        except TanInteractionRequired:
            raise
        except LOGIN_ERRORS as e:
            throw_login_rejected(self.name, e, error_log)
        except Exception as e:
            if error_log.bank_errors:
                # e.g. DKB ends the dialog with 9800 and says why (9040: chipTAN
                # resync needed); fints goes on anyway and only gets HTTP 400 back
                message = bank_refusal_message(_("Your bank refused to load the accounts:"), error_log)
            else:
                message = _("Could not load sepa accounts with error:<br>{0}").format(
                    frappe.utils.escape_html(str(e))
                )
                if error_log.name:
                    message += error_log_link(error_log.name)
            frappe.throw(message)

        return False

    def __get_fints_account_by_key(self, key, value):
        if not value:
            return None

        for acc in self.fints_accounts:
            if isinstance(acc, dict):
                if acc.get(key) == value:
                    return acc
            else:
                try:
                    if getattr(acc, key) == value:
                        return acc
                except AttributeError:
                    frappe.throw(_(
                        "SEPA account object has no key '{0}'"
                    ).format(key))

        # Account can be None
        return None


    @staticmethod
    def get_kefiya_import_file_content(kefiya_import):
        """Get Kefiya Import json file content as json.

        :param kefiya_import: kefiya_import doc
        :type kefiya_import: kefiya_import doc
        :return: Transaction from file as json object list
        """
        if kefiya_import.file_url:
            content = get_file(kefiya_import.file_url)[1]
            # Check content hash for file manipulations
            if kefiya_import.file_hash == get_content_hash(content):
                return json.loads(
                    content,
                    strict=False
                )
            else:
                raise ValueError('File hash does not match')
        else:
            return []

    def get_fints_connection(self):
        """Get the FinTS Connection object.

        :return: FinTS3PinTanClient
        """
        return self.fints_connection

    def get_fints_accounts(self):
        """Get FinTS Accounts.

        :return: List of SEPAAccount objects.
        """
        return self.fints_accounts

    def get_fints_account_by_iban(self, iban):
        """Get FinTS account by iban number.

        :param iban: bank iban number
        :type iban: str
        :return: SEPAAccount
        """
        return self.__get_fints_account_by_key("iban", iban)

    def _get_transactions_raw(self, account, start_date, end_date,
                              include_pending=False):
        """python-fints' ``get_transactions()``, but keeping a TAN challenge.

        The library unpacks the camt result into (booked, pending) and therefore
        dies with "cannot unpack non-iterable NeedTANResponse object" as soon as
        the bank answers the statement request with a TAN challenge instead of
        the data -- and the challenge object dies with it. Without it neither a
        TAN nor a decoupled confirmation can ever be completed, so the login is
        stuck for good.

        Mirroring the library internals here is the same approach
        ``get_fints_balance`` already takes for HKSAL, for the same reason: the
        public method throws information away that we need. Should a future
        library version rename those internals, we fall back to the public call
        and are no worse off than before.

        :return: the transaction list, or the NeedTANResponse to act on
        """
        conn = self.fints_connection
        try:
            # Only what this method itself reaches into. The camt parser and
            # the Transaction type belong to _as_transactions, which imports
            # them where it uses them -- a probe that names them here and
            # uses them there is a probe that stops meaning anything.
            from fints.exceptions import FinTSUnsupportedOperation
            from fints.segments.statement import (
                HKCAZ1, HKKAZ5, HKKAZ6, HKKAZ7)

            get_dialog = conn._get_dialog
            find_command = conn._find_highest_supported_command
            fetch_mt940 = conn._get_transactions_mt940
            fetch_xml = conn._get_transactions_xml
        except (AttributeError, ImportError):
            return conn.get_transactions(
                account, start_date, end_date, include_pending)

        with get_dialog() as dialog:
            self._record_statement_answers(dialog)
            try:
                hkkaz = find_command(HKKAZ5, HKKAZ6, HKKAZ7)
                # MT940 banks return the challenge instead of the statements;
                # it is passed through untouched for the caller to handle.
                return self._fetch_mt940_keeping_pending(
                    dialog, hkkaz, account, start_date, end_date,
                    include_pending, fallback=fetch_mt940)
            except FinTSUnsupportedOperation:
                hkcaz = find_command(HKCAZ1)
                result = fetch_xml(
                    dialog, hkcaz, account, start_date, end_date)
                if isinstance(result, NeedRetryResponse):
                    return result
                self._keep_pending_from(result)
                # The unpacking lives in _as_transactions, because the
                # resume after a release comes back here as well and used to
                # hand the raw documents on untouched.
                return self._as_transactions(result, include_pending)

    #: Where the pending entries of this run's booked fetch are kept, per
    #: login: frappe.flags lives as long as the request or job.
    PENDING_FLAG = "kefiya_pending_from_import"

    def _keep_pending_from(self, result):
        """Keep the pending entries the booked fetch brought along.

        A camt answer carries the pending entries next to the bookings, and
        the request is the same either way -- ``include_pending`` only
        decides what python-fints unpacks. kefiya threw them away and asked
        the bank a second time for them. That second request is the one the
        Volksbank wanted a release for, on every account and every fetch
        (23.--25.11.2026); after the release it broke off with "9010
        Nachricht enthaelt Fehler / 9800 Dialog abgebrochen". Kept here, the
        pending read needs no request at all. Never raises.
        """
        try:
            streams = camt_shape.pending_streams(result)
            if streams is None:
                return
            # Unpacked where everything camt is unpacked: an empty booked
            # side and the pending documents.
            self._store_pending(self._as_transactions(
                ([], streams), include_pending=True))
        except Exception:
            pass

    def _store_pending(self, entries):
        """Remember this login's pending entries for the rest of the run."""
        kept = frappe.flags.get(self.PENDING_FLAG) or {}
        kept[self.kefiya_login.name] = list(entries or [])
        frappe.flags[self.PENDING_FLAG] = kept

    def _fetch_mt940_keeping_pending(self, dialog, hkkaz, account,
                                     start_date, end_date, include_pending,
                                     fallback):
        """python-fints' MT940 fetch -- keeping the pending block it drops.

        The MT940 answer (HIKAZ) carries the pending entries in a field of
        its own, next to the bookings; the request is the same either way,
        and ``include_pending`` only decides whether the library parses
        that field. kefiya asked without it and then asked again with it --
        and the second request is the one comdirect wanted a photoTAN for,
        on every fetch (23.--25.11.2026), which nobody types in. Same rule
        as for camt (_keep_pending_from): one request, both parts kept.

        Mirrors the library's _get_transactions_mt940 with its own response
        processor. Where the internals are not there, the library's call is
        used as before.
        """
        conn = self.fints_connection
        try:
            fetch = conn._fetch_with_touchdowns
            from fints.utils import mt940_to_array
        except (AttributeError, ImportError):
            return fallback(dialog, hkkaz, account, start_date, end_date,
                            include_pending)

        from kefiya.utils.mt940_compat import (
            ensure_optional_timezone_is_optional,
        )

        def both_parts(responses):
            ensure_optional_timezone_is_optional()
            booked = mt940_to_array("".join(
                seg.statement_booked.decode("iso-8859-1")
                for seg in responses))
            pending_text = "".join(
                seg.statement_pending.decode("iso-8859-1")
                for seg in responses if seg.statement_pending)
            pending = []
            if pending_text:
                try:
                    pending = mt940_to_array(pending_text)
                except Exception:
                    # A pending block that does not parse must not cost the
                    # bookings; the pending read falls back to asking.
                    pending = None
            if pending is not None:
                self._store_pending(pending)
            return list(booked) + list(pending or []) if include_pending \
                else booked

        return fetch(
            dialog,
            lambda touchdown: hkkaz(
                account=hkkaz._fields["account"].type.from_sepa_account(
                    account),
                all_accounts=False,
                date_start=start_date,
                date_end=end_date,
                touchdown_point=touchdown,
            ),
            both_parts,
            "HIKAZ",
        )

    def pending_kept(self):
        """The pending entries this run's booked fetch brought, or None."""
        return (frappe.flags.get(self.PENDING_FLAG) or {}).get(
            self.kefiya_login.name)

    def _as_transactions(self, result, include_pending=False):
        """What the library handed back, as transactions.

        python-fints turns camt documents into Transaction objects in its
        public get_transactions() -- and both paths here enter one level
        below that: the first fetch, to keep a TAN challenge instead of
        losing it, and the resume after a release, which returns from the
        same depth. The resume therefore came back as the raw pair of
        document lists::

            ([b"<?xml ... Document ...>"], [])

        and that went straight into json.dumps: "Object of type bytes is not
        JSON serializable". At a bank that asks for a release before every
        fetch -- the Volksbank does, and it offers no MT940 at all any more
        -- that is the ordinary path, and three accounts could not be
        fetched at all.

        Anything that is not such a pair is left exactly as it is: an MT940
        collection, a list of transactions, or whatever a later library
        version returns. See camt_shape for the rule.
        """
        streams = camt_shape.streams_in(result, include_pending)
        if streams is None:
            return result

        from fints.camt_parser import camt053_to_dict
        from fints.models import Transaction

        return [
            Transaction(txn)
            for stream in streams
            for txn in camt053_to_dict(stream)
        ]

    def _get_transactions_checked(self, account, start_date, end_date):
        """Fetch transactions, turning a mid-fetch TAN request into a TAN flow.

        When the bank's strong authentication has expired -- PSD2 requires it
        every 90 days -- it answers the statement request with a challenge
        instead of the data. Parking that challenge (exactly as the dialog-level
        TAN handling does) is what lets the user finish the authentication and
        fetch again.

        Which prompt is correct depends on the bank: a decoupled login
        (pushTAN 2.0, as the Volksbank uses) is released in the banking app and
        never produces a code to type in, so asking for "the TAN" there sends
        the user looking for something that does not exist.
        """
        # The bank traffic of the statement request, written to the Error Log
        # if it fails -- as the account load and the sign-in already do. On
        # 02.12.2026 a Consorsbank fetch failed three times with python-fints'
        # "could not fetch BPD", which the library writes for EVERY 9010, and
        # the log held neither what was sent nor what the bank had said.
        #
        # A 9075 raises instead of asking (python-fints does that outside the
        # bootstrap). It is the bank asking for strong authentication, not a
        # failure, so it is said as one and not logged: inside the `with`,
        # because what leaves it as FetchFailed is let through unrecorded.
        # It ended in "Error parsing transactions" before (the original's
        # #45 says the same thing for both controllers).
        with log_bank_traffic_on_error(
                self.fints_connection,
                _("Kefiya: Could not fetch transactions")):
            try:
                response = self._get_transactions_raw(
                    account, start_date, end_date)
            except FinTSSCARequiredError:
                throw_fetch_tan_required()

        if not isinstance(response, NeedTANResponse):
            return response

        decoupled = bool(getattr(response, "decoupled", False))

        # Ask, then wait. A decoupled release is given in the banking app and
        # the bank will tell us when it lands -- so the run does not have to
        # end here and make the user start it again. See _await_release.
        #
        # The prompt first, the parking last, and that order is the whole
        # point. Parking pauses the dialog, and python-fints refuses to send
        # on a paused one::
        #
        #     FinTSDialogStateError: Cannot send() on a paused dialog
        #
        # This method used to park before it waited, so the very first poll
        # raised, _await_release answered None, and the user was told the
        # release had not arrived in time -- after waiting no time at all.
        # It never once worked. Three Volksbank accounts went unfetched from
        # May to August because of it, and every attempt asked for another
        # release.
        if decoupled:
            self._publish_tan_prompt(response, decoupled=True)
            released = self._await_release(response)
            if released is not None:
                self._keep_pending_from(released)
                return self._as_transactions(released)
            # Out of patience. NOW park it, so the release still finds
            # something to unlock when it arrives; the prompt is already up.
            if not self._park_tan_challenge(response):
                self._cannot_note_the_challenge()
            raise TanInteractionRequired(_(
                "{0}: the release did not arrive in time. Confirm it in your"
                " banking app and fetch this access again -- the challenge is"
                " still open."
            ).format(self.kefiya_login.name))

        # Park the challenge and publish the matching prompt. Guarded: the
        # scheduler runs with no UI attached, and this error path must not fail
        # on its own -- the TanInteractionRequired below has to reach the caller
        # either way.
        try:
            self.ask_for_tan(response, decoupled=decoupled)
        except Exception:
            frappe.log_error(
                title="Kefiya: parking mid-fetch TAN failed",
                message=frappe.get_traceback(),
                reference_doctype="Kefiya Login",
                reference_name=self.kefiya_login.name,
            )

        # Both messages end in "fetch again", and that is not a hedge: the
        # TAN authorises the SESSION, it does not deliver the bookings.
        # resolve_tan_interaction builds an authenticated controller and stops
        # there -- nothing asks for the transactions a second time. So the
        # user hands over six digits and watches nothing happen, which reads
        # as a failure and is not one. Saying why the second run is needed,
        # and that it costs no second TAN, is the difference between an
        # instruction and a dead end.
        again = _("The session is then open: fetch this access once more and"
                  " the bookings come through without another TAN. The panel"
                  " offers that as a link once the run has finished.")

        if decoupled:
            raise TanInteractionRequired(_(
                "{0}: the bank is waiting for the release in your banking app."
                " Confirm it there -- this login uses a decoupled procedure"
                " and issues no TAN to type in."
            ).format(self.kefiya_login.name) + " " + again)

        raise TanInteractionRequired(_(
            "{0}: the bank requires a TAN before the bookings can be read."
            " Enter it in the window."
        ).format(self.kefiya_login.name) + " " + again)


    def _require_fints_account(self, iban=None):
        """Resolve the login's FinTS account, or fail with a usable message.

        python-fints dereferences ``account.iban`` unguarded, so handing it a
        None surfaces as a bare "'NoneType' object has no attribute 'iban'"
        with no hint at which login is misconfigured. That applies to every
        operation below -- balance, holdings, statements, credit card, and the
        money-moving transfer and debit paths alike -- so resolve centrally
        rather than guarding each call site. Typical cause: an account that
        carries no IBAN at all (credit cards), which cannot be addressed this
        way at all.

        :param iban: IBAN to look up; defaults to the login's account IBAN
        :return: the matching SEPAAccount (never None)
        """
        if iban is None:
            iban = self.kefiya_login.account_iban

        account = self.get_fints_account_by_iban(iban)
        if account is not None:
            return account

        # `fints_accounts` is only set once __fetch_fints_accounts() succeeded;
        # read it defensively, since this is the error path and must not raise
        # an AttributeError of its own while reporting another failure.
        offered = []
        for acc in (getattr(self, "fints_accounts", None) or []):
            value = acc.get("iban") if isinstance(acc, dict) \
                else getattr(acc, "iban", None)
            offered.append(_mask_iban(value))

        # A collective bank access can offer dozens of accounts; printing all
        # forty of them turns one misconfigured login into an unreadable wall of
        # text in the Error Log. Enough to recognise the access, not more.
        shown = offered[:OFFERED_IBAN_PREVIEW]
        rest = len(offered) - len(shown)
        if rest > 0:
            shown.append(_("and {0} more").format(rest))

        frappe.throw(_(
            "No FinTS account matching IBAN {0} for login {1}. "
            "The bank offered: {2}. Accounts without an IBAN "
            "(e.g. credit cards) cannot be fetched this way."
        ).format(
            _mask_iban(iban),
            self.kefiya_login.name,
            ", ".join(shown) or "<none>",
        ))

    def get_fints_account_by_nr(self, account_nr):
        """Get FinTS account by account number.

        :param account_nr: bank account number
        :type account_nr: str
        :return: SEPAAccount
        """
        return self.__get_fints_account_by_key(
            "accountnumber",
            account_nr
        )

    def get_fints_transactions(self, start_date=None, end_date=None):
        """Get FinTS transactions.

        Defaults to the login's allowed_sync_days_in_past (90 when unset) up
        to yesterday. Older history can be requested; whether the bank serves
        it is up to the bank (PSD2).

        :param start_date: Date to start the fetch
        :param end_date: Date to end the fetch
        :type start_date: date
        :type end_date: date
        :return: Transaction as json object list
        """
        allowed_days = cint(self.kefiya_login.allowed_sync_days_in_past) or 90

        if start_date is None:
            start_date = now_datetime().date() - relativedelta(days=allowed_days)

        if end_date is None:
            end_date = now_datetime().date() - relativedelta(days=1)

        # Ohne das klebt der Verwendungszweck zusammen: die Bibliothek fuegt
        # die Teilfelder ?20-?29 des Feldes :86: ohne Trenner aneinander, und
        # auf dem Kontoauszug steht dann "RechnungKosten SRZDauerrechnungs-
        # nummer.". Siehe mt940_compat und verwendungszweck.
        from kefiya.utils.mt940_compat import ensure_the_purpose_keeps_its_spaces
        ensure_the_purpose_keeps_its_spaces()

        # Trusted: the bank may want a TAN for the dialog itself, before the
        # statement request. With the accounts saved on the login, the login
        # opens no dialog of its own any more, so this is often the first one
        # of the run -- and an unanswered TAN at its start left the statement
        # request to go out on a dialog the bank had not let through (the
        # original's #20).
        with self.trusted_client_context():
            account = self._require_fints_account()
            return json.loads(
                json.dumps(
                    self._get_transactions_checked(
                        account,
                        start_date,
                        end_date
                    ),
                    cls=mt940.JSONEncoder
                )
            )

    def get_fints_pending_transactions(self, start_date=None, end_date=None):
        """Fetch the entries the bank shows as pending (vorgemerkte Umsaetze).

        The bank delivers them in the same MT940/camt message as the booked
        ones, in a separate field, and python-fints only returns them when
        asked -- ``include_pending``. The booked fetch deliberately leaves it
        off: a pending entry is not a booking and must not reach the ledger.

        This asks for both and returns the difference, because the library has
        no "pending only" call. Cheap: it is one more command on a dialog that
        is already open, not a second handshake.

        :return: list of entries the bank has not booked yet
        """
        # Already in hand from the booked fetch: no second request, so no
        # release the bank could ask for (_keep_pending_from).
        kept = self.pending_kept()
        if kept is not None:
            return kept

        from kefiya.utils.mt940_compat import ensure_optional_timezone_is_optional

        # Without this the pending block of several Sparkassen cannot be parsed
        # at all: its date carries an optional timezone, and the parser reads a
        # missing one as int(None). See mt940_compat.
        ensure_optional_timezone_is_optional()

        allowed_days = cint(self.kefiya_login.allowed_sync_days_in_past) or 90
        if start_date is None:
            start_date = now_datetime().date() - relativedelta(days=allowed_days)
        if end_date is None:
            end_date = now_datetime().date()

        with self.client_session():
            account = self._require_fints_account()

            # Through _get_transactions_raw, not the library's public call:
            # that one dies on the camt unpacking as soon as the bank answers
            # with a TAN challenge, which is the bug this app already fixed
            # once. No reason to reintroduce it here.
            booked = self._pending_read(self._get_transactions_raw(
                account, start_date, end_date, include_pending=False), False)
            both = self._pending_read(self._get_transactions_raw(
                account, start_date, end_date, include_pending=True), True)

        if isinstance(booked, NeedRetryResponse) \
                or isinstance(both, NeedRetryResponse):
            # A TAN request here is not worth interrupting the fetch for: the
            # booked transactions are the point, and they already went through.
            return []

        booked_keys = {self._pending_key(t) for t in (booked or [])}
        return [t for t in (both or [])
                if self._pending_key(t) not in booked_keys]

    def _pending_read(self, answer, include_pending):
        """One answer of the pending read -- released first, where someone
        is there to release it.

        Measured on 23.11.2026: every Volksbank account answered the pending
        read (HKCAZ with pending entries) with a decoupled release request,
        "Bitte bestaetigen Sie den Vorgang in Ihrer SecureGo plus App", while
        the booked fetch before it went through without one. kefiya moved on
        at once, and the request was gone by the time the user confirmed it.
        The rule given that day: on a fetch by hand, wait for the release.

        So: by hand and decoupled, the prompt goes up and the run waits as it
        does for the bookings (_await_release, which also gives the next
        account its breather). Unattended, or a TAN that has to be typed in
        (comdirect's photoTAN), it is written down and the pending entries are
        left out, as before. Nothing is parked: the bookings of this account
        are already in, and a parked challenge would hold up the next one.

        :return: the transactions, or the NeedTANResponse that was not released
        """
        if not isinstance(answer, NeedTANResponse):
            return answer
        self._note_read_release(answer, "pending_transactions")
        if not (self.interactive.enabled
                and getattr(answer, "decoupled", False)):
            return answer
        try:
            self._publish_tan_prompt(answer, decoupled=True)
        except Exception:
            return answer
        released = self._await_release(answer)
        if released is None:
            return answer
        return self._as_transactions(released, include_pending)

    @staticmethod
    def _pending_key(entry):
        """Identify an entry well enough to tell booked from pending apart."""
        data = entry if isinstance(entry, dict) else getattr(entry, "data", None)
        if not isinstance(data, dict):
            try:
                data = dict(entry)
            except Exception:
                return repr(entry)
        return "|".join(str(data.get(k, "")) for k in
                        ("date", "amount", "purpose", "applicant_name"))

    def get_fints_holdings(self):
        """Fetch securities holdings (Depot / Wertpapiere) for the account.

        :return: list of plain dicts (isin, security_name, quantity, price,
            market_value, acquisition_price, currency, valuation_date,
            securities_account)
        """
        from kefiya.utils.securities_rows import holding_rows

        with self.client_session():
            account = self._require_fints_account()
            holdings = self.fints_connection.get_holdings(account)
            if isinstance(holdings, NeedTANResponse):
                self._note_read_release(holdings, "holdings")
                frappe.throw(
                    _("The bank asks for a TAN to list the holdings."))
            return holding_rows(holdings, self.kefiya_login.account_iban)

    def get_fints_depot_holdings(self, account_number, subaccount=None):
        """Fetch the holdings of a depot that hangs off this login.

        A depot has no IBAN at most banks, so it never appears among the SEPA
        accounts the login loads and cannot be chosen as the login's own
        account. HKWPD addresses the depot by account number and bank code
        (Kontoverbindung, version 3), so it is built here from the depot
        number plus the bank details of the login's own account -- same bank,
        same access, same PIN, no second login.

        The subaccount comes from the bank's account list (HIUPD) when the
        bank names the depot there; the caller may pass one to override it.

        :param account_number: the depot number as the bank prints it
        :param subaccount: optional subaccount characteristic
        :return: list of plain dicts as ``get_fints_holdings``
        """
        from fints.models import SEPAAccount
        from kefiya.utils.securities_rows import (
            holding_rows, same_account_number)

        number = str(account_number or "").strip()
        if not number:
            frappe.throw(_("The securities account has no account number."))

        with self.client_session() as conn:
            base = self._require_fints_account()
            bic = getattr(base, "bic", None)
            blz = getattr(base, "blz", None) or self.kefiya_login.blz
            if not bic or len(str(bic)) < 6:
                # python-fints reads the country from the BIC of the account
                frappe.throw(_(
                    "The login's own account carries no BIC, so the depot "
                    "cannot be addressed at this bank."))

            listed = False
            upd = getattr(conn, "upd", None)
            if upd is not None and getattr(upd, "segments", None):
                for seg in upd.find_segments("HIUPD"):
                    info = getattr(seg, "account_information", None)
                    if info is None or not same_account_number(
                            getattr(info, "account_number", None), number):
                        continue
                    listed = True
                    if subaccount is None:
                        subaccount = getattr(info, "subaccount_number", None)
                    break

            depot = SEPAAccount(
                iban=None, bic=bic, accountnumber=number,
                subaccount=subaccount or None, blz=blz)
            holdings = conn.get_holdings(depot)
            if isinstance(holdings, NeedTANResponse):
                self._note_read_release(holdings, "securities_accounts")
                frappe.throw(
                    _("The bank asks for a TAN to list the holdings."))
            rows = holding_rows(holdings, number)

        if not rows and not listed:
            # Nothing came back and the bank does not list the depot for this
            # access either: say so instead of reporting an empty depot.
            frappe.throw(_(
                "The bank does not list securities account {0} for this "
                "login.").format(number))
        return rows

    @staticmethod
    def _amount_from(amount_field):
        """Read the numeric value of an HISAL Amount1 field group (or None)."""
        if not amount_field:
            return None
        try:
            return amount_field.amount
        except Exception:
            return None

    def get_fints_balance(self):
        """Fetch the current account balance INCLUDING the credit line
        (Kreditlinie) and the available amount.

        python-fints' high-level ``get_balance()`` only surfaces the booked
        balance; the credit line and available amount live on the HISAL response
        segment (fields ``line_of_credit`` / ``available_amount``). We therefore
        send HKSAL ourselves -- mirroring python-fints' own ``get_balance``
        internals -- and read those extra fields. TAN handling is delegated to
        the client's ``_send_with_possible_retry`` just like a statement fetch.

        :return: list of dicts, one per HISAL segment:
            {iban, currency, balance, balance_date, line_of_credit,
             available_amount}
        """
        from fints.segments.saldo import HKSAL5, HKSAL6, HKSAL7

        conn = self.fints_connection
        iban = self.kefiya_login.account_iban

        def _extract(command_seg, response):
            rows = []
            for hisal in response.response_segments(command_seg, "HISAL"):
                balance = None
                # The booked balance carries the date it refers to. Without it
                # a running balance on the bookings has no anchor: "the balance
                # after this transaction" is only true if we know which
                # transactions the bank had already counted.
                balance_date = None
                try:
                    booked = hisal.balance_booked.as_mt940_Balance()
                    balance = booked.amount.amount
                    balance_date = getattr(booked, "date", None)
                except Exception:
                    balance = None
                rows.append({
                    "iban": iban,
                    "currency": getattr(hisal, "currency", None),
                    "balance": balance,
                    "balance_date": balance_date,
                    "line_of_credit": self._amount_from(
                        getattr(hisal, "line_of_credit", None)),
                    "available_amount": self._amount_from(
                        getattr(hisal, "available_amount", None)),
                })
            return rows

        with self.client_session():
            account = self._require_fints_account(iban)
            with conn._get_dialog() as dialog:
                hksal = conn._find_highest_supported_command(
                    HKSAL5, HKSAL6, HKSAL7)
                seg = hksal(
                    account=hksal._fields["account"].type.from_sepa_account(
                        account),
                    all_accounts=False,
                )
                result = conn._send_with_possible_retry(
                    dialog, seg, _extract)
                if isinstance(result, NeedTANResponse):
                    self._note_read_release(result, "balance")
                return result

    def get_fints_limits(self):
        """What the bank allows this account to transfer, and over what period.

        The limit sits on HIUPD, the account information the bank sends at
        logon -- once as a limit for the account as a whole, and again per
        business transaction (HKCCS, HKCCM, ...), which is the tighter and more
        relevant one for a transfer. python-fints parses both but drops them:
        get_information() never puts them in its result, so they are read off
        the segment here.

        FinTS Limitart: E per single order, T per day, W per week, M per month,
        Z per period of ``days`` days.

        :return: list of {"scope", "transaction", "limit_type", "amount",
            "currency", "days"} -- empty when the bank names no limit, which
            means unknown, NOT unlimited.
        """
        iban = (self.kefiya_login.account_iban or "").replace(" ", "").upper()

        def _amount(value):
            if value is None:
                return None, None
            return (self._amount_from(getattr(value, "amount", None)),
                    getattr(value, "currency", None))

        rows = []
        with self.client_session() as conn:
            upd = getattr(conn, "upd", None)
            if not upd or not getattr(upd, "segments", None):
                return rows

            for seg in upd.find_segments("HIUPD"):
                seg_iban = (getattr(seg, "iban", "") or "").replace(
                    " ", "").upper()
                # A login often carries several accounts; only this one's
                # limit may be used to decide what this login may send.
                if iban and seg_iban and seg_iban != iban:
                    continue

                account_limit = getattr(seg, "account_limit", None)
                if account_limit is not None and getattr(
                        account_limit, "limit_type", None):
                    amount, currency = _amount(
                        getattr(account_limit, "limit_amount", None))
                    rows.append({
                        "scope": "account",
                        "transaction": None,
                        "limit_type": str(account_limit.limit_type),
                        "amount": amount,
                        "currency": currency,
                        "days": getattr(account_limit, "limit_days", None),
                    })

                for allowed in (getattr(seg, "allowed_transactions", None)
                                or []):
                    if not getattr(allowed, "limit_type", None):
                        continue
                    amount, currency = _amount(
                        getattr(allowed, "limit_amount", None))
                    rows.append({
                        "scope": "transaction",
                        "transaction": str(
                            getattr(allowed, "transaction", "") or ""),
                        "limit_type": str(allowed.limit_type),
                        "amount": amount,
                        "currency": currency,
                        "days": getattr(allowed, "limit_days", None),
                    })

        return rows

    def get_fints_account_capabilities(self):
        """Which business transactions the bank allows, per account.

        The same HIUPD segment the limits are read from, asked the other way
        round: not "what is capped" but "what is offered at all". Two accounts
        of one customer differ routinely -- a savings account takes no
        transfer, a guarantee line takes nothing -- and the bank states that
        here, at logon, before anything is attempted.

        Deliberately NOT filtered to this login's own account: what the bank
        says holds for the account, and one login usually covers several. The
        caller matches them to their Bank Account records.

        python-fints exposes a narrower version of this through
        get_information(), but only as booleans for the operations the library
        itself implements -- which leaves out the dated transfer and the
        standing orders, the two this app added segments for. So it is read
        off the segment here.

        :return: list of {"iban", "account_number", "subaccount", "segments"};
            empty where the bank sent no HIUPD, which means unknown.
        """
        from kefiya.utils import account_capabilities

        with self.client_session() as conn:
            return account_capabilities.read_from_connection(conn)

    def get_fints_information(self):
        """Bank + account capabilities, limits and supported operations
        (FinTS get_information). Returns a nested dict."""
        with self.client_session():
            return self.fints_connection.get_information()

    def get_fints_scheduled_debits(self, multiple=False):
        """The bestand of scheduled SEPA direct debits (HKDBS).

        Money we collect once on a date -- NOT standing orders. Those are a
        different business transaction and have their own method below.

        The library's own get_scheduled_debits() filters the bank's answer by
        the name of the request instead of the answer, so it returns nothing
        at every bank. The single case is issued here with the right response
        type; the collective one (HKDMB) is left to the library, which gets
        that one right.
        """
        from kefiya.utils import standing_orders

        with self.client_session():
            account = self._require_fints_account()
            if multiple:
                answer = self.fints_connection.get_scheduled_debits(
                    account, multiple)
            else:
                answer = standing_orders.fetch_scheduled_debits(
                    self.fints_connection, account)
            if isinstance(answer, NeedTANResponse):
                self._note_read_release(answer, "scheduled_debits")
            return answer

    def get_fints_scheduled_transfers(self):
        """The dated transfers the bank holds (HKCSB) -- see
        standing_orders.fetch_scheduled_transfers."""
        from kefiya.utils import standing_orders

        with self.client_session():
            account = self._require_fints_account()
            try:
                return standing_orders.fetch_scheduled_transfers(
                    self.fints_connection, account)
            except Exception as exc:
                wanted = getattr(exc, "release_response", None)
                if wanted is not None:
                    self._note_read_release(wanted, "scheduled_transfers")
                raise

    def get_fints_standing_orders(self):
        """The bestand of SEPA standing orders (HKCDB).

        Money we pay again and again on a cycle. The library ships no segment
        for this at all, so the query is defined in kefiya.utils.fints_segments
        and the answer read without a declared response segment.
        """
        from kefiya.utils import standing_orders

        with self.client_session():
            account = self._require_fints_account()
            try:
                return standing_orders.fetch_standing_orders(
                    self.fints_connection, account,
                    login=self.kefiya_login.name)
            except Exception as exc:
                wanted = getattr(exc, "release_response", None)
                if wanted is not None:
                    self._note_read_release(wanted, "standing_orders")
                raise

    def get_fints_statements(self):
        """List available electronic account statements
        (elektronische Kontoauszuege / Dokumente)."""
        with self.client_session():
            account = self._require_fints_account()
            answer = self.fints_connection.get_statements(account)
            if isinstance(answer, NeedTANResponse):
                self._note_read_release(answer, "statements")
            return answer

    def get_fints_statement(self, number=None, year=None, file_format=None):
        """Fetch one specific electronic account statement document (HIEKA).

        May return binary content (e.g. PDF); the caller decides how to store it.
        """
        with self.client_session():
            account = self._require_fints_account()
            return self.fints_connection.get_statement(
                account, number, year, file_format)

    def get_fints_credit_card_transactions(self, credit_card_number=None,
                                           start_date=None, end_date=None):
        """Credit card transactions (Kreditkartenumsaetze) for the account."""
        with self.client_session():
            account = self._require_fints_account()
            answer = self.fints_connection.get_credit_card_transactions(
                account, credit_card_number, start_date, end_date)
            if isinstance(answer, NeedTANResponse):
                self._note_read_release(answer, "credit_card")
            return answer

    def get_fints_transactions_xml(self, start_date=None, end_date=None):
        """Fetch transactions as camt XML (richer than MT940: full structured
        remittance info / references). Returns the raw camt document streams."""
        allowed_days = cint(self.kefiya_login.allowed_sync_days_in_past) or 90
        if start_date is None:
            start_date = now_datetime().date() - relativedelta(days=allowed_days)
        if end_date is None:
            end_date = now_datetime().date() - relativedelta(days=1)
        with self.client_session():
            account = self._require_fints_account()
            return self.fints_connection.get_transactions_xml(
                account, start_date, end_date)

    def get_fints_status_protocol(self):
        """Bank status protocol messages (Statusprotokoll / diagnostics)."""
        with self.client_session():
            return self.fints_connection.get_status_protocol()

    def get_fints_communication_endpoints(self):
        """Available bank communication endpoints (diagnostics)."""
        with self.client_session():
            return self.fints_connection.get_communication_endpoints()

    def submit_sepa_debit(self, pain008_xml):
        """Collect a SEPA direct debit (Lastschrift, pain.008) via FinTS.

        Mirrors submit_sepa_transfer: requires a TAN, never pulls money without
        the user's TAN. The caller must supply a valid pain.008 message backed by
        a SEPA mandate. INTENTIONALLY NOT whitelisted -- money collection must be
        driven by a guarded flow (explicit confirmation + write permission +
        mandate check), analogous to submit_payment_request_via_fints. VoP
        (Verification of Payee) mismatches must be resolved by a human, never
        auto-approved.
        """
        self._refuse_inside_fetch_session()

        with self.fints_connection:
            account = self._require_fints_account()
            response = self.fints_connection.sepa_debit(account, pain008_xml)
            response, pending = self._settle_tan(response)
            if pending is not None:
                return pending

            # A refusal is a refusal, whatever the order was. This path
            # logged that the bank had said something and reported success.
            #
            # NOT the unsigned guard: it works out which capability applies
            # from a transfer's shape (single or collective, dated, instant),
            # and a direct debit is none of those. Asking it here would ask
            # the wrong question of the stored capabilities, and a wrong
            # refusal on a debit run is its own kind of damage. Worth having
            # its own guard; it does not have one yet, and pretending
            # otherwise would be worse than saying so.
            self._refuse_a_refused_order(response)
            return {"status": "submitted"}

    def _vop_answer(self, response, pain_xml=None):
        """What the bank said about the payee, in the four fields that matter.

        Or None where this is not a Verification-of-Payee response at all --
        python-fints releases without VoP support have no NeedVOPResponse, so
        the transfer then proceeds exactly as it did before.

        This used to hand back _to_jsonable(hivpp), which for a parsed segment
        means json.dumps(..., default=str) -- the repr, as a string. It was
        stored that way, read back that way, and rendered to the person
        deciding whether to release the money::

            "fints.segments.auth.HIVPP1(header=..., polling_id=b'587d...')"

        Nobody can compare an invoice against that. The segment itself belongs
        in the Error Log, where it still is.
        """
        try:
            from fints.client import NeedVOPResponse
        except Exception:
            return None
        if not isinstance(response, NeedVOPResponse):
            return None

        # Read out of the message that was actually sent, and only here: an
        # ordinary transfer never parses its own pain.001 again.
        payee = pain_payee.the_only_payee(pain_xml)
        name, iban = payee if payee else ("", "")
        vop_result = getattr(response, "vop_result", None)

        # The other form the answer comes in. A bank with report_complete='V'
        # -- the Volksbank -- leaves the EVPE empty and puts everything in a
        # pain.002 document, which python-fints does not read and neither did
        # this. The reviewer was told "this app cannot read the result" and
        # asked to release money anyway. See vop_report.
        bericht = vop_report.read(
            getattr(vop_result, "payment_status_report", None))

        return {
            "result": vop_rule.result_from(vop_result) or bericht["result"],
            "bank_name": (vop_rule.bank_name_from(vop_result)
                          or bericht["bank_name"]),
            "payee_name": name,
            "iban": iban,
            # Only from the report: the EVPE has no equivalent.
            "status": bericht["status"],
            "detail": bericht["detail"],
        }

    def _may_confirm_without_asking(self, answer):
        """May this payee check be confirmed without a person looking?

        Two cases, and only two: the bank confirmed the match, or a person
        already approved this exact payee at this exact IBAN. The rule is in
        vop_rule and says why.

        A collective order always answers False: the bank reports a batch in a
        payment status report rather than in the single result vop_rule reads,
        so there is no per-payment answer to go on. Somebody looks at it --
        which is where a batch stood before this existed.

        Only decides. The sending is the caller's, so the decision stays
        separable from the bank call it leads to.
        """
        result = answer.get("result") or ""
        remembered = bool(answer.get("iban") and answer.get("payee_name")) \
            and accepted_payee.was_accepted(
                answer["iban"], answer["payee_name"])
        if vop_rule.needs_a_human(result, remembered):
            return False

        # Said out loud, because this is money leaving without anybody being
        # asked: the reason has to be in the log next to the order.
        frappe.logger("kefiya").info(
            "VoP confirmed without asking: login=%s result=%s remembered=%s",
            self.kefiya_login.name, result or "?", remembered,
        )
        return True

    def _confirm_or_park_vop(self, response, pain_xml, payment_reference):
        """What happens when the bank wants the payee check confirmed.

        Answers a pair: the response to carry on with, and the result to hand
        back to the caller instead. Exactly one of them is set.

            (response, None)   confirmed -- the order takes the ordinary path
                               from here, to its TAN or to a refusal
            (None, result)     parked for a reviewer, and nothing was sent

        Its own method so submit_sepa_transfer keeps one line for a decision
        that has three inputs and two outcomes.
        """
        answer = self._vop_answer(response, pain_xml)
        if answer is None:
            return response, None

        if self._may_confirm_without_asking(answer):
            return self._confirm_known_payee(response, payment_reference)

        # A payee the bank could not confirm is exactly the signal a
        # diverted-invoice fraud produces, so money does not move until
        # somebody has compared it against the document, deliberately, via
        # approve_pending_vop().
        self._persist_vop_state(response, answer, payment_reference)
        return None, {
            "status": "vop_mismatch",
            "docname": self.kefiya_login.name,
            "vop_result": answer,
        }

    def _confirm_known_payee(self, response, payment_reference):
        """Confirm the payee check for a payee released before, and say so
        when the bank turns the confirmation down.

        The confirmation travels as HKVPA + the order + HKTAN in one message.
        On 16.12.2026 a Sparkasse answered that message for an instant
        transfer with 9010, and python-fints raises on every 9010 with its
        sentence about a wrong bank identifier and a BPD it could not fetch.
        That sentence reached the screen as a traceback; the bank's own lines,
        which this client records (fints_vop_client), went nowhere. The order
        stayed "Approved" and nobody could read why.

        Now the refusal is an answer: the bank's lines go to the Error Log and
        to the person sending, with what was sent. The order is NOT reported
        as not sent: the same order was found booked on the statement that
        evening, after two such 9010 answers -- an error line on one segment
        of that message does not say the payment segment was dropped. So it
        stays unsent here, the person is told that this app cannot tell, and
        the statement decides (transfers_seen_at_bank marks it sent once it
        is booked). Nothing is retried.

        :return: (response, None) when confirmed, (None, result) when refused
        """
        from fints.exceptions import FinTSClientError

        try:
            return self.fints_connection.approve_vop_response(response), None
        except FinTSClientError as exc:
            said = fints_vop_client.what_the_bank_answered_last(
                self.fints_connection)
            reasons = fints_vop_client.refusal_reasons(self.fints_connection)
            sent = fints_vop_client.what_was_sent(self.fints_connection)
            frappe.log_error(
                title="Kefiya: payee check confirmation refused by the bank",
                message="login={0} reference={1}\nsent: {2}\n{3}\n\n"
                "whole dialog:\n{4}\n\n{5}"
                .format(self.kefiya_login.name, payment_reference or "",
                        sent, said,
                        fints_vop_client.what_the_bank_said(
                            self.fints_connection), exc),
                reference_doctype="Kefiya Login",
                reference_name=self.kefiya_login.name)
            return None, {
                "status": "error",
                "vop_confirm_refused": True,
                "message": _(
                    "The bank answered the confirmation of the payee check"
                    " with an error. Whether it executed the order anyway"
                    " cannot be told from here -- on 16.12.2026 an order"
                    " answered this way was booked all the same. Do NOT send"
                    " it again before looking in your online banking: if the"
                    " transfer is there, it will be marked as sent with the"
                    " next fetch.")
                + ("\n\n" + _("The reason the bank gives:") + "\n"
                   + reasons if reasons else "")
                + "\n\n" + _("What the bank said:") + "\n" + said,
            }

    def _persist_vop_state(self, response, answer, payment_reference=None):
        """Park a Verification-of-Payee challenge for later human release.

        NeedVOPResponse is a NeedRetryResponse, so it survives a round trip
        through the database exactly like a pending TAN: store the challenge
        plus the paused dialog, and the reviewer can resume and approve it in
        a later request.

        ``answer`` is what _vop_answer built and is stored as it stands --
        result, the name the bank holds, and who the order pays. Everything
        downstream reads that one record: the dialog that shows the reviewer
        the decision, and approve_pending_vop, which files it against the
        right payee once they have made it.
        """
        self.kefiya_login.stored_vop_blob = response.get_data()
        self.kefiya_login.stored_vop_dialog_blob = \
            self.fints_connection.pause_dialog()
        # Derselbe Gateway wie beim TAN-Parken: auch diese Freigabe wird in
        # einer spaeteren Anfrage fortgesetzt.
        self.kefiya_login.stored_gateway_blob = gateway_session.to_blob(
            gateway_session.cookies_of(self.fints_connection))
        self.kefiya_login.vop_reference = payment_reference
        self.kefiya_login.vop_result = json.dumps(answer)[:2000]
        self.kefiya_login.save()

    def approve_pending_vop(self, instant_payment=False):
        """Release a parked VoP mismatch after a human reviewed the payee.

        This is the deliberate counterpart to refusing the transfer in
        submit_sepa_transfer: the bank could not confirm that payee name and
        IBAN belong together, a reviewer checked it against the invoice, and
        only now is the order approved. Callers must gate this on an explicit
        confirmation -- it is the step that lets the money leave.

        :return: {"status": "submitted" | "tan_required" | "error", ...}
        """
        blob = self.kefiya_login.stored_vop_blob
        dialog_blob = self.kefiya_login.stored_vop_dialog_blob
        if not (blob and dialog_blob):
            return {
                "status": "error",
                "message": _("No pending Verification of Payee for this login."),
            }

        self._refuse_inside_fetch_session()

        # Read before the state is cleared: this is the payee the reviewer is
        # about to approve, and clear_vop_state drops it.
        parked = vop_rule.parked_answer(self.kefiya_login.vop_result)

        self._return_to_the_same_gateway()

        with self.fints_connection.resume_dialog(dialog_blob):
            challenge = NeedRetryResponse.from_data(blob)
            response = self.fints_connection.approve_vop_response(challenge)

            # The challenge is spent either way -- approved orders must never be
            # replayable, and a failure needs a fresh transfer, not a retry of a
            # stale dialog.
            self.kefiya_login.clear_vop_state()
            self.kefiya_login.save()

            # The reviewer has decided. Written down so the next order to the
            # same payee at the same IBAN goes through without asking them the
            # same question again -- which is all this remembers: their answer,
            # for that pair, and nothing wider.
            if parked.get("iban") and parked.get("payee_name"):
                accepted_payee.remember(
                    parked["iban"], parked["payee_name"],
                    vop_result=parked.get("result"),
                    bank_name=parked.get("bank_name"),
                    kefiya_login=self.kefiya_login.name)

            response, pending = self._settle_tan(response)
            if pending is not None:
                return pending

            # The same two questions the ordinary send asks. This path had
            # neither: it logged "the bank did not request a TAN" and reported
            # success -- for the release of an order the bank had just been
            # asked to reconsider, which is the last place to guess.
            verdict = self._refuse_a_refused_order(response)
            self._refuse_unsigned(False, False, bool(cint(instant_payment)),
                                  verdict=verdict)
            return {"status": "submitted"}

    def submit_sepa_transfer(self, pain_xml, instant_payment=False,
                             payment_reference=None, multiple=False,
                             control_sum=None, scheduled=False,
                             rebuild_pain=None):
        """Submit a SEPA credit transfer (pain.001 XML) via FinTS.

        Requires a TAN: if the bank asks for one, the request is persisted and
        the UI is prompted (the user later calls send_transfer_tan). Never sends
        money without the user's TAN.

        :param pain_xml: pain.001 credit-transfer message
        :param instant_payment: if truthy, send as SEPA Instant / real-time
            credit transfer (Echtzeitueberweisung, FinTS HKIPZ) instead of a
            regular transfer (HKCCS). The debtor bank + account must support
            instant payments, otherwise the bank rejects the order.
        :param multiple: send as a collective order (HKCCM) -- one order
            carrying many payments, authorised by a single TAN. Without this a
            payment run needs one TAN per payment.
        :param control_sum: total of all payments, which the bank checks a
            collective order against. Required by the standard whenever
            ``multiple`` is set.
        :param scheduled: hand the order to the BANK as a dated transfer
            (HKCSE / HKCME) instead of sending it now. The date comes from the
            pain message's ReqdExctnDt. Use this for "let the bank manage the
            due date"; when we manage it ourselves the payment simply waits in
            the outbox and is sent on the day as a normal transfer.
        :return: {"status": "submitted" | "tan_required", ...}; a scheduled
            order additionally carries the bank's order identifier as
            ``task_id`` where the bank supplies one.
        """
        instant_payment = bool(cint(instant_payment))
        multiple = bool(cint(multiple))
        scheduled = bool(cint(scheduled))
        if scheduled and instant_payment:
            # A real-time transfer is executed within seconds; a date on it is
            # a contradiction, and no bank offers the combination.
            frappe.throw(_(
                "An instant payment cannot be scheduled for a later date."
            ))
        if multiple and control_sum is None:
            frappe.throw(_(
                "A collective transfer requires a control sum."
            ))

        kwargs = {"instant_payment": instant_payment}
        if multiple:
            # Only pass these for a collective order: banks reject a control
            # sum on a single transfer.
            kwargs["multiple"] = True
            kwargs["control_sum"] = control_sum

        self._refuse_inside_fetch_session()

        with self.fints_connection:
            account = self._require_fints_account()
            # The schema's name as THIS bank lists it. python-fints sends the
            # ISO URN unless told otherwise; the Volksbank lists its schemas
            # as "sepade:xsd:pain.001.001.03_GBIC_3.xsd" and never the URN,
            # so every order there carried a name the bank does not keep --
            # and the payee check broke off with "9000 interne Probleme" on
            # its second follow-up, six times. See sepa_descriptor.
            kwargs["pain_descriptor"] = self._pain_descriptor(instant_payment)
            # The message was built as pain.001.001.03 before the bank's
            # parameters were known. Where the bank no longer lists that
            # schema it is built again, now, in the one it does -- before
            # anything goes out. See sepa_descriptor.schema_for.
            pain_xml = self._in_the_banks_schema(pain_xml, rebuild_pain)
            try:
                if scheduled:
                    response = self._send_scheduled_transfer(
                        account, pain_xml, multiple=multiple,
                        control_sum=control_sum,
                        pain_descriptor=kwargs["pain_descriptor"])
                else:
                    response = self.fints_connection.sepa_transfer(
                        account, pain_xml, **kwargs)
            except Exception as exc:
                # A stored state whose dialog cannot be built. The next attempt
                # would restore the same one and fail identically, so it is
                # dropped here -- the following attempt starts from a fresh
                # handshake.
                #
                # Dropped, not retried. The segments were already on the wire
                # when this surfaced, so whether the bank saw the payment is
                # exactly what nobody knows -- and a second send is the one
                # mistake that costs real money. The user is told to look
                # before they send again, the same way the unsigned-order guard
                # tells them.
                if not _is_missing_bank_parameters(exc):
                    raise
                # What happens next depends on whether the discard worked.
                # It did not, on 05.10.2026: a Check column refused the None
                # it was handed, the commit was never reached, and the user
                # read that the state had been discarded while it sat there
                # unchanged, blocking every further send on that access.
                if self._forget_client_state():
                    outcome = _(
                        "The stored state has been discarded and the next"
                        " attempt will start a fresh connection.")
                else:
                    outcome = _(
                        "The stored state could NOT be discarded, so the next"
                        " attempt would fail in the same way: open the bank"
                        " access and press \"Reset Connection\" before trying"
                        " again.")
                # What the bank actually said. python-fints reports a 9xxx
                # refusal of the ORDER as "could not fetch BPD", so the
                # sentence above may be about the wrong thing entirely -- on
                # 23.11.2026 it stood under an instant payment with no word of
                # the bank's own. Its lines are kept by the client
                # (fints_vop_client.last_said); they go into the message and
                # the Error Log, so the next look is at the reason, not at a
                # guess.
                said = "\n".join(
                    "{0} {1}{2}".format(
                        code or "", text or "",
                        " [Segment {0}]".format(ref) if ref else "")
                    for code, text, ref in list(getattr(
                        self.fints_connection, "last_said", None) or ())[-10:])
                frappe.log_error(
                    title="Kefiya: transfer broke off (could not fetch BPD)",
                    message="login={0} reference={1}\n{2}".format(
                        self.kefiya_login.name, payment_reference or "",
                        said or "(the bank's lines were not recorded)"),
                    reference_doctype="Kefiya Login",
                    reference_name=self.kefiya_login.name)
                # 9390, "double submission": the bank already holds this very
                # order. Telling the person it was NOT sent invites the
                # second payment the bank just refused (Sparkasse,
                # 18.12.2026, 30.000,00 released in the app at 16:53 and sent
                # again at 16:55). Said as it is, and the account noted for
                # the fetch after sending: once the booking is in, the order
                # is marked sent (transfers_seen_at_bank).
                if fints_response.refused_as_double(getattr(
                        self.fints_connection, "last_said", None)):
                    from kefiya.utils import followup_fetch

                    followup_fetch.note_sent(self.kefiya_login.name)
                    frappe.throw(_(
                        "The bank refused this order as a double submission"
                        " (9390): it already holds the same order -- very"
                        " probably from the release given before. Do NOT send"
                        " it again. The account is fetched again shortly;"
                        " once the booking is there, the order is marked as"
                        " sent. Look in your online banking if in doubt.")
                        + (("\n\n" + _("What the bank said:") + "\n"
                            + said) if said else ""),
                        title=_("Already at the bank"))
                frappe.throw(_(
                    "The bank connection for {0} could not be rebuilt from its"
                    " stored state, so this order was NOT sent as far as this"
                    " app can tell. {1}"
                    "\n\nBefore sending again, look in your online banking:"
                    " if the transfer is there after all, cancel this order"
                    " instead of repeating it."
                ).format(self.kefiya_login.name, outcome)
                    + (("\n\n" + _("What the bank said:") + "\n" + said)
                       if said else ""),
                    title=_("Connection could not be rebuilt"))
            response, parked = self._confirm_or_park_vop(
                response, pain_xml, payment_reference)
            if parked is not None:
                return parked

            response, pending = self._settle_tan(response)
            if pending is not None:
                return pending

            # What the bank itself said. Asked BEFORE concluding anything from
            # the absence of a TAN, because a refusal explains that absence:
            # an order the bank turned down is not an order it wants signed.
            #
            # This was the missing question. The old code asked only "VoP?"
            # and "TAN?" and read everything else as success, so a bank that
            # refused an order in plain words produced "the bank did not
            # request a TAN" in the log and "Unbekannter Fehler" on screen.
            verdict = self._refuse_a_refused_order(response)

            # The dialog ended without a TAN and without a refusal. That is
            # either a bank that asks for no signature, or an order that was
            # never signed.
            self._refuse_unsigned(multiple, scheduled, instant_payment,
                                  verdict=verdict)

            # Nothing left to object to: the bank asks for no signature on this
            # transaction, so an unsigned dialog is what success looks like.
            # Still recorded, because a credit transfer without strong
            # authentication is unusual enough to be worth a trail -- and with
            # what the bank said, so the trail is readable.
            frappe.log_error(
                title="Kefiya SEPA transfer completed without TAN challenge",
                message="login={0}: the bank did not request a TAN\n{1}".format(
                    self.kefiya_login.name,
                    fints_response.as_text(verdict) or "(the bank said nothing)"
                ),
            )
            result = {"status": "submitted",
                      "bank_said": fints_response.as_text(verdict)}
            if scheduled:
                # The identifier under which the bank now holds the dated
                # order. Without it the order can never be changed or called
                # back through us again, only in the banking app.
                result["task_id"] = (
                    getattr(response, "data", None) or {}).get("task_id")
            return result

    def _pain_descriptor(self, instant_payment=False):
        """The name of pain.001.001.03 in this bank's own list.

        HIIPZS for an instant transfer, HISPAS otherwise; the bank names the
        formats each order type takes. Never raises -- a bank parameter set
        this cannot read leaves python-fints' default in place, which is what
        every order carried before this existed. Written to the log either
        way, so the next question about a refused order has the answer.
        """
        bpd = getattr(self.fints_connection, "bpd", None)
        supported = []
        try:
            if instant_payment:
                supported = sepa_descriptor.formats_in(
                    bpd.find_segment_first("HIIPZS"))
            if not supported:
                supported = sepa_descriptor.formats_in(
                    bpd.find_segment_first("HISPAS"))
        except Exception:
            supported = []
        # Kept for the refusal log: "9210 Sepa-Format nicht mehr gueltig"
        # is only readable next to the list the bank gave.
        self.sepa_formats_listed = list(supported)
        self.sepa_schema = sepa_descriptor.schema_for(supported)
        chosen = sepa_descriptor.choose(
            supported, schema=self.sepa_schema,
            default=sepa_descriptor.default_for(self.sepa_schema))
        frappe.logger("kefiya").info(
            "Kefiya SEPA descriptor: login=%s instant=%s schema=%s chosen=%s"
            " bank_lists=%s", self.kefiya_login.name, instant_payment,
            self.sepa_schema, chosen, supported)
        return chosen

    def _in_the_banks_schema(self, pain_xml, rebuild_pain):
        """The message in the schema _pain_descriptor chose. Never guesses.

        Unchanged where that is pain.001.001.03, which is how every message
        is built first. Otherwise built again by ``rebuild_pain(schema)``; a
        caller that cannot do that gets a refusal before the bank is
        contacted, not an order the bank has already said it will reject.
        """
        schema = getattr(self, "sepa_schema", sepa_descriptor.PAIN_001_03)
        if schema == sepa_descriptor.PAIN_001_03:
            return pain_xml
        if rebuild_pain is None:
            frappe.throw(_(
                "The bank no longer accepts transfers in the SEPA format"
                " pain.001.001.03, and this order cannot be built in {0} from"
                " here. It was NOT sent."
            ).format(schema), title=_("Not sent"))
        return rebuild_pain(schema)

    def _refuse_unsigned(self, multiple, scheduled, instant_payment,
                         verdict=None):
        # (see _advice_block below for how the bank's codes are explained)
        """Refuse to call an unsigned order sent, when the bank demands a
        signature for it.

        What this is for, in one case. An order of 70,40 EUR went out, the
        bank asked for no TAN, and the app wrote "Sent". In the online banking
        the transfer did not exist -- not sent, not received. HIUPD had said
        all along what the account requires:

            HKCCS Ueberweisung             erlaubt, required_signatures 1
            HKIPZ Echtzeitueberweisung     erlaubt, required_signatures 1

        One signature. None was given. An order that needs a signature and has
        none is not executed, so "the dialog ended without a TAN" cannot mean
        the same thing for this account as for one that requires none -- and
        the old code could not tell the two apart, because it never asked.

        It asks now, from data already stored at logon, and refuses rather
        than guesses. Refusing costs a repeated send; guessing costs an
        invoice that everyone believes is paid.
        """
        from kefiya.utils import account_capabilities as capabilities

        # The bank may waive the signature HIUPD asks for -- and says so with
        # 3076. Where it says that AND confirms the execution, the order went
        # through: refusing then reports "Not sent" for money that has left,
        # and invites the second send that the bank rejects as a duplicate
        # (9390) -- or, at another bank, executes. See signature_waived.
        if fints_response.signature_waived(verdict):
            return

        bank_account = getattr(self.kefiya_login, "bank_account", None)
        capability = capabilities.required_capability(
            payment_count=2 if multiple else 1,
            scheduled=bool(scheduled), instant=bool(instant_payment))
        needed = capabilities.required_signatures(bank_account, capability)
        if not needed:
            # None required, or nothing stored to go on. Unknown is not a
            # reason to refuse a send that may well have worked -- it is a
            # reason to keep the loud log below.
            return

        said = fints_response.as_text(verdict)
        frappe.log_error(
            title="Kefiya: transfer ended without the signature the bank"
                  " requires",
            message="login={0} capability={1} required_signatures={2}\n{3}"
                    .format(self.kefiya_login.name, capability, needed,
                            said or "(the bank said nothing)"),
        )
        frappe.throw(
            _(
                "The bank asked for no TAN, but it requires {0} signature(s)"
                " for \"{1}\" on this account. An order without the signature"
                " it needs is not executed, so it has NOT been marked as sent."
                "\n\nPlease check the online banking before sending again: if"
                " the transfer is there after all, cancel this order instead"
                " of repeating it."
            ).format(
                needed,
                _(capabilities.LABEL_BY_KEY.get(capability, capability)),
            ) + (("\n\n" + _("What the bank said:") + "\n" + said)
                 if said else "")
              + _advice_block(verdict),
            title=_("Not sent — no signature"),
        )

    def _send_scheduled_transfer(self, account, pain_xml, multiple=False,
                                 control_sum=None, currency="EUR",
                                 pain_descriptor=None):
        """Hand a dated transfer to the bank (HKCSE / HKCME).

        python-fints stops at the immediate transfer, so this mirrors its
        sepa_transfer internals with the segments defined in fints_segments --
        the same approach get_fints_balance takes for HKSAL. TAN and
        Verification of Payee are handled by the library's own send path, so a
        dated order is authorised exactly like an immediate one.

        The execution date is not passed here: it lives inside the pain.001 as
        ReqdExctnDt, which is what makes the message a dated order at all.

        Raises FinTSUnsupportedOperation when the account does not offer dated
        transfers -- the caller turns that into "your bank will not hold this
        one, so we will".
        """
        from kefiya.utils.fints_segments import HKCME1, HKCSE1

        conn = self.fints_connection
        # The name the bank keeps, as for an immediate transfer; the ISO name
        # of .03 where nobody chose one, which is what this always sent.
        pain_descriptor = pain_descriptor or sepa_descriptor.DEFAULT_PAIN_001

        # Wo dieser Auftrag weitermacht, wenn die Bank ihn zurueckhaelt -- als
        # gebundene METHODE. Hier stand eine Closure, und die konnte die
        # Bibliothek nicht aufschreiben: sie merkt sich den Wiederaufnahme-
        # Punkt als Namen und sucht ihn spaeter mit getattr(self, name)
        # wieder. Der erste Terminauftrag endete deshalb mit "Object of type
        # function is not JSON serializable", mitten im Parken der
        # Empfaengerbestaetigung -- nachdem die Bank die pain-Nachricht schon
        # hatte. Siehe resume_point.
        #
        # Ohne den VoP-faehigen Client bleibt die Statusabbildung der
        # Bibliothek; dann fehlt nur der Auftragsbezeichner, den ein
        # Terminauftrag mitbringt.
        resume = getattr(conn, "_continue_scheduled_transfer", None) \
            or conn._continue_sepa_transfer

        # Gefragt wird, bevor auch nur der Dialog aufgeht. Ein Auftrag, dessen
        # Wiederaufnahme sich nicht aufschreiben laesst, kann nicht geparkt
        # werden -- und was nicht geparkt ist, kann der Nutzer nicht
        # freigeben, waehrend die Bank den Auftrag laengst kennt. Hier ist
        # noch nichts bei der Bank.
        if not resume_point.can_be_written_down(resume):
            frappe.throw(_(
                "This dated order cannot be prepared for a release, so it was"
                " NOT sent and nothing has reached the bank. Please report"
                " this -- the resume point {0} cannot be written down."
            ).format(getattr(resume, "__name__", repr(resume))),
                title=_("Not sent"))

        with conn._get_dialog() as dialog:
            command_class = HKCME1 if multiple else HKCSE1
            # Deliberately without return_parameter_segment: reading
            # parameter.sum_amount_required would need a typed HICMES class we
            # do not define. The standard requires the control sum on every
            # collective order anyway, and the caller already refuses to build
            # one without it.
            command = conn._find_highest_supported_command(command_class)

            seg = command(
                account=command._fields["account"].type.from_sepa_account(
                    account),
                sepa_descriptor=pain_descriptor,
                sepa_pain_message=pain_xml.encode()
                if isinstance(pain_xml, str) else pain_xml,
            )
            if multiple:
                seg.sum_amount.amount = control_sum
                seg.sum_amount.currency = currency
                # request_single_booking is left at its default, exactly as the
                # immediate collective order does it. Asking for it without
                # being able to read single_booking_allowed from the bank's
                # parameters is how a whole payment run gets rejected.

            return conn._send_pay_with_possible_retry(dialog, seg, resume)

    def import_fints_transactions(self, kefiya_import):
        """Create payment entries by FinTS transactions.

        :param kefiya_import: kefiya_import doc name
        :type kefiya_import: str
        :return: List of max 10 transactions and all new payment entries
        """
        try:
            self.interactive.show_progress_realtime(
                _("Start transaction import"), 40, reload=False
            )
            curr_doc = frappe.get_doc("Kefiya Import", kefiya_import)
            new_bank_transactions = None

            # Incremental fetch: when no start date was entered, begin at the
            # date of the most recently imported transaction for this account
            # (clamped to the FinTS 90-day window) and fetch up to today.
            if not curr_doc.from_date:
                curr_doc.from_date = resolve_incremental_from_date(
                    self.kefiya_login.bank_account,
                    self.kefiya_login.allowed_sync_days_in_past,
                )
                curr_doc.to_date = now_datetime().date()

            tansactions = self.get_fints_transactions(
                curr_doc.from_date,
                curr_doc.to_date
            )

            # normalise: some banks (e.g. Atruvia/VR) return a list of
            # statements (list of lists); others (Finanz Informatik) return a
            # flat list of transaction dicts. Flatten one nesting level so the
            # downstream code (start/end date, old_kefiya_import) always sees a
            # flat list of transactions.
            flat_transactions = []
            for statement in tansactions:
                if isinstance(statement, list):
                    flat_transactions.extend(statement)
                else:
                    flat_transactions.append(statement)
            tansactions = flat_transactions
            
            if(len(tansactions) == 0):
                frappe.msgprint(_("No transaction found"))
                self._note_empty_answer(curr_doc.from_date, curr_doc.to_date)
            else:
                try:
                    save_file(
                        kefiya_import + ".json",
                        json.dumps(
                            tansactions, ensure_ascii=False
                        ).replace(",", ",\n").encode('utf8'),
                        'Kefiya Import',
                        kefiya_import,
                        folder='Home/Attachments/FinTS',
                        decode=False,
                        is_private=1,
                        df=None
                    )
                except Exception as e:
                    frappe.throw(_("Failed to attach file"), e)

                # Some banks (CAMT) nest one list of transactions per statement
                # instead of returning one flat list (MT940), so tansactions[0]
                # can itself be a list -> guard against both shapes here.
                first_txn = tansactions[0][0] if isinstance(tansactions[0], list) else tansactions[0]
                last_txn = tansactions[-1][-1] if isinstance(tansactions[-1], list) else tansactions[-1]
                curr_doc.start_date = first_txn.get("date") or first_txn.get("ValueDate.Date")
                curr_doc.end_date = last_txn.get("date") or last_txn.get("ValueDate.Date")

                importer = ImportBankTransaction(self.kefiya_login, self.interactive)
                # Banks differ in transaction format: Atruvia/VR deliver CAMT
                # (ISO 20022, recognisable by the CreditDebitIndicator field),
                # Finanz Informatik (Sparkasse, LBBW) deliver MT940. Route each
                # set to the matching parser.
                if tansactions and isinstance(tansactions[0], dict) and "CreditDebitIndicator" in tansactions[0]:
                    importer.kefiya_import(tansactions)
                else:
                    importer.old_kefiya_import(tansactions)

                if len(importer.bank_transactions) == 0:
                    frappe.msgprint(_("No new payments found"))
                else:
                    # Save payment entries
                    frappe.db.commit()

                    frappe.msgprint(_(
                        "Found a total of '{0}' payments"
                    ).format(
                        len(importer.bank_transactions)
                    ))
                new_bank_transactions = importer.bank_transactions

            curr_doc.submit()
            self.interactive.show_progress_realtime(
                _("Bank Transaction import completed"), 100, reload=False
            )

            # Make the import durable before reconciliation runs, so a rollback
            # inside reconciliation can never revert the submitted import.
            frappe.db.commit()

            # Jetzt -- und nicht eine Zeile frueher -- gilt der Abruf als
            # erfolgreich: die Bank hat geantwortet UND was sie geschickt hat,
            # steht in der Datenbank. Waere hier oben gestempelt, direkt nach
            # der Antwort der Bank, wuerde ein spaeter gescheiterter Import
            # einen Zeitstempel hinterlassen, der Daten behauptet, die es nicht
            # gibt -- und genau darauf soll sich der Frischewaechter stuetzen
            # koennen. Eine leere Antwort zaehlt mit: sie sagt "in diesem
            # Fenster liegt nichts", siehe fetch_outcome. Importiert innerhalb
            # der Methode, damit kein Ringimport entsteht (fetch_persistence
            # haengt ueber statement_import an der Importstrecke).
            from kefiya.utils import fetch_persistence as _persist
            _persist.note_successful_fetch(
                self.kefiya_login.name, delivered=tansactions)

            # Optional automatic reconciliation of the freshly imported window
            # (guarded so it can never break the import).
            try:
                run_after_import(
                    self.kefiya_login.name, curr_doc.from_date, curr_doc.to_date
                )
            except Exception:
                frappe.log_error(
                    title="Kefiya auto-reconcile entrypoint failed",
                    message=frappe.get_traceback(),
                )

            # auto_assignment = AssignmentController().auto_assign_payments()
            return {
                "transactions": tansactions,
                "payments": new_bank_transactions,
                # "assignment": auto_assignment
            }
        except FetchFailed:
            # A clear message for the user already; don't wrap it
            raise
        except TanInteractionRequired:
            # Not a parsing error: the bank wants the session authenticated
            # first. Wrapping it in a ValidationError hid that from every
            # caller -- fetch_all's "tan_required" branch never matched, so the
            # request failed and Frappe rolled back the challenge that had just
            # been parked on the login. The user then confirmed a release in
            # the banking app that no longer had anything to release. Let it
            # through unchanged.
            raise
        except Exception as e:
            # Ins Error Log, bevor geworfen wird. Der Weg ueber den Zeitplan
            # protokollierte schon (kefiya_schedule._log_import_failure), der
            # interaktive nicht: dort endete ein Fehlschlag in einer Meldung am
            # Bildschirm, die niemand wiederfindet, und am Konto blieb nichts
            # stehen. Hier ist der Trichter, durch den jeder Weg laeuft --
            # Zeitplan, Sammelabruf, Formular.
            #
            # Nicht auf diesem Weg: TanInteractionRequired. Die Bank hat
            # zurueckgefragt, nicht abgelehnt; das faengt der except-Zweig
            # darueber ab und laesst es unveraendert durch.
            from kefiya.utils import fetch_persistence as _persist
            # Mit dem, was die Bank zuletzt gesagt hat und worauf. Am
            # 02.12.2026 stand bei einem Consorsbank-Abruf nur python-fints'
            # "could not fetch BPD" im Protokoll -- ein Satz, den die
            # Bibliothek fuer JEDE 9010 schreibt, gleich worauf die Bank sie
            # bezog. Codes und Segment stehen jetzt daneben.
            note = str(e)
            try:
                connection = getattr(self, "fints_connection", None)
                if connection is not None:
                    note += "\n\n" + _("The bank said:") + "\n" \
                        + fints_vop_client.what_the_bank_said(connection) \
                        + "\n" + _("Sent:") + " " \
                        + str(fints_vop_client.what_was_sent(connection))
            except Exception:
                pass  # the failure itself must still be logged and thrown
            # A refusal by the bank is said as one, in the bank's words --
            # not as "could not be read" plus python-fints' sentence about a
            # wrong bank identifier (see bank_refusal_text).
            refusal = None
            if _is_missing_bank_parameters(e):
                try:
                    refusal = bank_refusal_text(
                        getattr(self, "fints_connection", None),
                        _("Your bank refused to send the transactions:"),
                        {"9010": _(
                            "If the From Date is more than 90 days ago,"
                            " choose a later one."
                        )},
                    )
                except Exception:
                    refusal = None  # the failure itself must still be thrown
            if refusal:
                note = frappe.utils.strip_html(refusal.replace("<br>", "\n")) \
                    + "\n\n" + note
            _persist.log_failed_fetch(self.kefiya_login.name, note=note)
            if refusal:
                frappe.throw(refusal, exc=FetchRefused,
                             title=_("Bank Refused Request"))
            frappe.throw(_(
                "Error parsing transactions<br>{0}"
            ).format(str(e)), frappe.get_traceback())




def _to_jsonable(value):
    """Best-effort convert a FinTS-lib result into JSON-serialisable data.

    FinTS objects (accounts, statements, standing orders, ...) vary per bank and
    library version and are not always JSON-serialisable; unknown objects are
    stringified so the caller can at least inspect the payload.
    """
    return json.loads(json.dumps(value, default=str))


def _require_login_read(kefiya_login):
    """Ensure the caller may read this Kefiya Login before any bank data is
    fetched. These endpoints expose sensitive account data (balances,
    statements, ...), so a logged-in user must never read a login they cannot
    access. Raises frappe.PermissionError otherwise."""
    frappe.has_permission(
        "Kefiya Login", ptype="read", doc=kefiya_login, throw=True)


@frappe.whitelist()
def get_account_balance(kefiya_login):
    """Fetch the current balance, credit line (Kreditlinie) and available amount
    for a Kefiya Login's account via FinTS (HKSAL).

    Returns a list of dicts (iban, currency, balance, line_of_credit,
    available_amount); persisting/displaying the values is left to the caller.
    Like every FinTS call this may trigger a TAN interaction, which the
    controller handles the same way as a statement fetch.
    """
    _require_login_read(kefiya_login)
    return FinTSController(kefiya_login).get_fints_balance()


@frappe.whitelist()
def get_bank_information(kefiya_login):
    """FinTS get_information: bank name, supported operations, accounts, limits."""
    _require_login_read(kefiya_login)
    return _to_jsonable(FinTSController(kefiya_login).get_fints_information())


@frappe.whitelist()
def get_scheduled_debits(kefiya_login):
    """Standing orders / scheduled debits (Dauerauftraege / Termin-Ueberweisungen)."""
    _require_login_read(kefiya_login)
    return _to_jsonable(
        FinTSController(kefiya_login).get_fints_scheduled_debits())


@frappe.whitelist()
def get_statements(kefiya_login):
    """List of available electronic account statements (Kontoauszuege / Dokumente)."""
    _require_login_read(kefiya_login)
    return _to_jsonable(FinTSController(kefiya_login).get_fints_statements())


@frappe.whitelist()
def get_statement(kefiya_login, number=None, year=None, file_format=None):
    """Fetch one electronic account statement document (HIEKA). May be binary."""
    _require_login_read(kefiya_login)
    return _to_jsonable(
        FinTSController(kefiya_login).get_fints_statement(
            number, year, file_format))


@frappe.whitelist()
def get_credit_card_transactions(kefiya_login, credit_card_number=None):
    """Credit card transactions (Kreditkartenumsaetze)."""
    _require_login_read(kefiya_login)
    return _to_jsonable(
        FinTSController(kefiya_login).get_fints_credit_card_transactions(
            credit_card_number))


@frappe.whitelist()
def get_transactions_camt_xml(kefiya_login, start_date=None, end_date=None):
    """Transactions as camt XML (richer than MT940)."""
    _require_login_read(kefiya_login)
    return _to_jsonable(
        FinTSController(kefiya_login).get_fints_transactions_xml(
            start_date, end_date))


@frappe.whitelist()
def get_status_protocol(kefiya_login):
    """Bank status protocol messages (diagnostics)."""
    _require_login_read(kefiya_login)
    return _to_jsonable(
        FinTSController(kefiya_login).get_fints_status_protocol())


@frappe.whitelist()
def get_communication_endpoints(kefiya_login):
    """Available bank communication endpoints (diagnostics)."""
    _require_login_read(kefiya_login)
    return _to_jsonable(
        FinTSController(kefiya_login).get_fints_communication_endpoints())
