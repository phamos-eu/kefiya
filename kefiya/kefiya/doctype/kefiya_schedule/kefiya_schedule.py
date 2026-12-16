# -*- coding: utf-8 -*-
# Copyright (c) 2019, jHetzer and contributors
# For license information, please see license.txt

from __future__ import unicode_literals

import frappe
from frappe.model.document import Document
from frappe.utils import now_datetime, getdate
from frappe.utils.scheduler import is_scheduler_inactive
from frappe import _
from kefiya.utils.client import import_fints_transactions
from kefiya.utils.fints_controller import FinTSController
from kefiya.utils.fints_errors import TanInteractionRequired
from kefiya.utils.fints_controller_legacy import FinTSController as FinTSControllerLegacy
from kefiya.utils import access_guard
from kefiya.utils.import_bank_transaction import resolve_incremental_from_date
from kefiya.utils import fetch_rhythm, login_siblings


class KefiyaSchedule(Document):
    def validate(self):  # pylint: disable=no-self-use
        if is_scheduler_inactive():
            frappe.throw(
                _("Scheduler is inactive. Cannot import data."),
                title=_("Scheduler Inactive")
            )


def _log_import_failure(login_name):
    """Log a per-login import failure without ever raising.

    `frappe.log_error(text)` passes its single positional argument as *title*,
    which is the Error Log's `method` field -- a Data column capped at 140
    characters. Handing it a full traceback therefore raised
    CharacterLengthExceededError from inside the except block below, so one
    broken login aborted the whole scheduler tick instead of just its own
    iteration. Title and message must stay separate, and this helper must
    never raise: error logging is not allowed to end the batch.
    """
    try:
        title = "Kefiya Schedule: import failed for {0}".format(login_name)
        frappe.log_error(
            title=title[:140],
            message=frappe.get_traceback(),
            reference_doctype="Kefiya Login",
            reference_name=login_name,
        )
    except Exception:
        try:
            frappe.logger("kefiya").exception(
                "Kefiya Schedule: import failed for %s", login_name
            )
        except Exception:
            pass


def _fetch_extras_unattended(login_name, kefiya_import):
    """Alles ausser den Umsaetzen -- nachts, ohne jemanden, der freigibt.

    Regel vom 18.11.2026: "rufe auch nachts automatisch alle Daten ab, die
    ohne TAN moeglich sind." Dieselben Abfragen wie der Abruf von Hand
    (client.fetch_extras), in EINEM Dialog fuer den Zugang. Keine davon
    fragt nach einer Freigabe: verlangt die Bank eine, wird die Abfrage
    aufgegeben und steht im Protokoll als abgelehnt -- die Umsaetze sind
    zu dem Zeitpunkt schon gebucht und committed.

    Nach dem commit der Umsaetze und mit eigenem Fang, aus demselben Grund
    wie _fetch_due_depots. Die Depots bleiben dort, in ihrem eigenen
    Rhythmus.
    """
    try:
        from kefiya.utils import client

        summary = {"errors": []}
        with client._fetch_session([login_name]):
            client.fetch_extras(login_name, kefiya_import, summary,
                                include_depots=False)
        frappe.db.commit()
    except TanInteractionRequired:
        # Schon der Dialog fuer die Zusatzabfragen will eine Freigabe. Die
        # Umsaetze sind da; der Rest wartet auf den naechsten Lauf.
        try:
            frappe.db.rollback()
        except Exception:
            pass
    except Exception:
        try:
            frappe.db.rollback()
        except Exception:
            pass
        frappe.log_error(
            title="Kefiya: scheduled extra reads failed",
            message="login={0}\n\n{1}".format(
                login_name, frappe.get_traceback()),
            reference_doctype="Kefiya Login",
            reference_name=login_name,
        )


def _fetch_due_depots(login_name, controller_class):
    """Die faelligen Depots dieses Zugangs abrufen -- nachrangig, folgenlos.

    Der Depotbestand hing nur an fetch_all, also am Knopf. Ein Stand, der
    nur erscheint, wenn jemand drueckt, ist kein Stand, sondern eine
    Momentaufnahme von irgendwann. Hier laeuft er in dem Rhythmus, den der
    Zeitplan fuer diesen Zugang ohnehin hat.

    Was faellig ist, entscheidet depots_due: nur Depots mit "Bestand
    abrufen", und einmal je Kalendertag (depot_fetch_due). Ein Zugang ohne
    faelliges Depot fasst die Bank gar nicht an -- die Verbindung wird erst
    im Schleifenkoerper von refresh_linked_depots gebaut, und der laeuft
    dann nicht.

    NACH dem commit der Umsaetze und mit eigenem Fang: ein Fehler in der
    Datenbank macht die laufende Transaktion unbrauchbar, und die
    Momentaufnahme darf die soeben gebuchten Umsaetze nicht mitnehmen.
    """
    try:
        from kefiya.utils.securities import refresh_linked_depots

        refresh_linked_depots(login_name, controller_class)
        frappe.db.commit()
    except TanInteractionRequired:
        # Eine Freigabe, die niemand gibt. Der Bestand wartet auf einen
        # Abruf von Hand; die Umsaetze sind schon da. Kein Protokolleintrag:
        # dass dieser Zugang eine TAN will, steht bereits beim Umsatzabruf.
        pass
    except Exception:
        frappe.log_error(
            title="Kefiya: scheduled securities snapshot failed",
            message=frappe.get_traceback(),
            reference_doctype="Kefiya Login",
            reference_name=login_name)


def _record_fetch_attempt(login_name):
    """Stamp the login with "we tried", so the frequency gate can see it.

    Without this a login that can never succeed is retried on every single
    tick. The gate below reads the last successful Kefiya Import, and a failed
    run leaves none: the rollback in _recover_from_failed_login() discards even
    the draft. Six loan accounts and a handful of misconfigured IBANs therefore
    hit their banks every twenty minutes and wrote three Error Log entries an
    hour each, instead of one a day.

    Written through the document lifecycle, and guarded like the error logging
    around it -- a failure to record the attempt must never end the batch.
    """
    try:
        login = frappe.get_doc("Kefiya Login", login_name)
        login.last_fetch_attempt = now_datetime()
        login.save(ignore_permissions=True)
    except Exception:
        try:
            frappe.logger("kefiya").exception(
                "Kefiya Schedule: could not record attempt for %s", login_name
            )
        except Exception:
            pass


def _log_tan_wanted(login_name):
    """Eine Zeile: dieser Zugang will eine TAN, und niemand ist da.

    Kein Traceback. Das ist kein Fehler im Programm, sondern eine Lage:
    die Bank verlangt eine Freigabe, und um 05:01 bestaetigt sie niemand
    in einer Banking-App. Ein Traceback je Konto hat zehn Zeilen Rauschen
    je Nacht erzeugt und die echten Fehlschlaege darin begraben.
    """
    # Was die Bank freigegeben haben wollte -- vor dem Rollback notiert
    # (fints_tan_session._note_release_request), hier in den Verlauf des
    # Zugangs geschrieben, nicht ins Error Log: es ist kein Fehler.
    trigger = frappe.flags.pop("kefiya_release_trigger", None)
    if trigger:
        from kefiya.utils.fints_tan_session import note_on_login

        note_on_login(login_name, trigger)

    try:
        frappe.log_error(
            title=("Kefiya Schedule: this access wants a TAN, nobody is"
                   " there")[:140],
            message=(
                "login={0}\n\nThe bank asks for a TAN before it hands out"
                " anything. A scheduled run has nobody to ask, so this"
                " access is left for an interactive fetch -- its other"
                " logins are skipped in this run, they would all say the"
                " same.\n\nNothing was parked: a challenge nobody answers"
                " is a dialog the bank holds open for nothing."
            ).format(login_name),
            reference_doctype="Kefiya Login",
            reference_name=login_name,
        )
    except Exception:
        try:
            frappe.logger("kefiya").info(
                "Kefiya Schedule: %s wants a TAN, nobody is there",
                login_name)
        except Exception:
            pass


def _recover_from_login(login_name, aufschreiben):
    """Discard a login's partial work and record why, never raising.

    Rolls back the Kefiya Import created before the fetch, which would
    otherwise survive as an empty draft: while an aborting tick still
    propagated, the scheduler rolled the whole run back and no such leftovers
    appeared -- now that the loop continues, this iteration has to clean up
    after itself. The rollback drops the Error Log as well, hence the explicit
    commit afterwards.

    Every step is guarded. A commit or rollback can fail in its own right, and
    an exception escaping here would abort the tick -- exactly the failure this
    whole helper exists to prevent.
    """
    try:
        frappe.db.rollback()
    except Exception:
        pass

    aufschreiben(login_name)
    _record_fetch_attempt(login_name)

    try:
        frappe.db.commit()
    except Exception:
        pass


def _recover_from_failed_login(login_name):
    """Ein Fehlschlag: mit Traceback."""
    _recover_from_login(login_name, _log_import_failure)


def _recover_from_tan_wanted(login_name):
    """Eine verlangte TAN ohne jemanden, der sie geben kann: eine Zeile."""
    _recover_from_login(login_name, _log_tan_wanted)


@frappe.whitelist()
def scheduled_import_fints_payments(manual: int | str | bool | None = None):
    """Create payment entries by Kefiya Schedule.

    :param manual: Call manualy
    :type manual: bool
    :return: None
    """
    # Permission gate: whitelisted endpoints are callable by any logged-in
    # user, and `manual=1` additionally bypasses the frequency gate below --
    # so without this check anyone could trigger a bank fetch for every
    # configured login at will. The scheduler itself runs as Administrator and
    # is unaffected. Mirrors the gates added to the money endpoints in
    # kefiya/utils/client.py.
    frappe.has_permission("Kefiya Schedule", ptype="write", throw=True)

    # In the site's language, not the scheduler's English: what this run
    # writes on the logins' timelines is read by people.
    from kefiya.utils.client import _speak_the_sites_language
    _speak_the_sites_language()

    schedule_settings = frappe.get_single('Kefiya Schedule')

    today = now_datetime().date()
    current_hour = now_datetime().strftime("%H")

    # Minimum number of days before a login that FAILED is tried again. Kept at
    # one day regardless of the configured frequency: long enough to stop the
    # every-20-minutes retry loop, short enough that a bank in maintenance does
    # not cost a Monthly login the whole month.
    ATTEMPT_RETRY_GAP_DAYS = 1

    # Zugaenge, die in diesem Lauf schon gesagt haben: ich will eine TAN.
    # Deren uebrige Logins sagen dasselbe -- ein Zugang, eine Kennung, eine
    # Anmeldung. Sie trotzdem zu versuchen hat jede Nacht zehn Protokoll-
    # zeilen erzeugt, eine je Konto, fuer genau einen Sachverhalt.
    tan_verlangt = set()

    # Query child table
    for child_item in schedule_settings.schedule_items:
        if not (current_hour == child_item.hour or manual):
            continue
        # Vor dem try, weil der except-Zweig es liest: faellt etwas aus,
        # bevor der Zugang feststeht, waere der Name sonst ungebunden --
        # oder, schlimmer, truege den Zugang der vorigen Runde und wuerde
        # fremde Logins ueberspringen.
        zugang = None
        try:
            if not (child_item.active and (child_item.import_frequency or manual)):
                continue

            login_name = child_item.kefiya_login
            (bank_account, allowed_days, skip_fetch, last_attempt,
             account_kind, fetch_interval_days, blz, fints_login) = (
                frappe.db.get_value(
                    "Kefiya Login", login_name,
                    ["bank_account", "allowed_sync_days_in_past",
                     "skip_fetch", "last_fetch_attempt",
                     "account_kind", "fetch_interval_days",
                     "blz", "fints_login"]
                ) or (None, None, 0, None, None, None, None, None))

            # Dieser Zugang hat in diesem Lauf schon eine TAN verlangt.
            zugang = login_siblings.access_key(blz, fints_login)
            if zugang and zugang in tan_verlangt:
                continue

            # Loan and clearing accounts are never offered for statement
            # retrieval, so fetching them fails every single run. Skipping them
            # keeps the failure list down to the ones worth looking at.
            if skip_fetch:
                continue

            # A transfer on this access waits for its release: leave the
            # access alone this tick (access_guard). Not stamped as an
            # attempt -- the next tick tries again.
            if access_guard.send_activity_on_access(login_name):
                continue

            # Frequency gate: use the last import RUN, not the transaction
            # end_date. A run that returned no transactions (weekend, or an
            # expired SCA) still counts as a run, so we neither hammer the bank
            # every 20 minutes nor get stuck refetching only "today" forever.
            #
            # A failed run counts too. It leaves no submitted Kefiya Import --
            # the recovery rolls back even the draft -- so a login that can
            # never succeed used to be retried on every tick, three times an
            # hour, forever. `last_fetch_attempt` is stamped on both paths, so
            # the newer of the two is what the gate goes by.
            if not manual:
                last = frappe.get_all(
                    "Kefiya Import",
                    filters={"kefiya_login": login_name, "docstatus": 1},
                    fields=["creation"],
                    order_by="creation desc",
                    limit=1,
                )
                # Der Abstand kommt aus beidem: was die Zeile im Plan
                # will, und was die Kontoart hergibt. Der groessere gewinnt
                # -- siehe fetch_rhythm.schedule_interval_days. Solange hier
                # nur der Plan stand, rief die Nacht alle dreissig
                # Volksbank-Zugaenge ab, obwohl der Sammelabruf sechzehn
                # davon laengst schonte: 57 Zeilen, alle "Daily".
                gap = fetch_rhythm.schedule_interval_days(
                    child_item.import_frequency, account_kind,
                    fetch_interval_days)

                # A successful run closes the gate for the configured frequency.
                if last and (today - getdate(last[0].creation)).days < gap:
                    continue

                # A failed attempt closes it only until the next day. This
                # stamp exists to stop the 20-minute retry loop, not to punish
                # a login for a bank that happened to be in maintenance: with
                # Weekly or Monthly the full gap would push the next try a week
                # or a month out, and a few of those in a row reach the 90-day
                # FinTS window past which the transactions cannot be fetched at
                # all any more.
                if last_attempt and (today - getdate(last_attempt)).days \
                        < ATTEMPT_RETRY_GAP_DAYS:
                    continue

            # Default fetch window: from the date of the account's last booked
            # transaction up to today ("immer vom Datum der letzten Umsaetze bis
            # heute"), clamped to the login's allowed look-back window. Overlap on
            # the last day is harmless -- duplicates are dropped by their hash.
            kefiya_import = frappe.get_doc({
                'doctype': 'Kefiya Import',
                'kefiya_login': login_name,
                'from_date': resolve_incremental_from_date(bank_account, allowed_days),
                'to_date': today,
            })
            kefiya_import.save()

            # Named once, because the depot fetch below needs the same
            # class. Reading the login's own toggle, as before.
            controller_class = (
                FinTSController
                if frappe.db.get_value(
                    "Kefiya Login", login_name, "enable_tan_authentication")
                else FinTSControllerLegacy)

            if manual:
                import_fints_transactions(
                    kefiya_import.name,
                    login_name,
                    schedule_settings.name
                )
            else:
                controller_class(login_name) \
                    .import_fints_transactions(kefiya_import.name)

            _record_fetch_attempt(login_name)

            # Settle this login before touching the next one. Without it a
            # later rollback would also discard the logins that already
            # succeeded in this tick.
            frappe.db.commit()

            # Die Depots dieses Zugangs mitnehmen -- NACH dem commit.
            _fetch_due_depots(login_name, controller_class)

            # Und alles andere, was ohne TAN zu haben ist: Saldo,
            # Vormerkungen, Terminueberweisungen, Dauerauftraege, Auszuege,
            # Limit ... -- bisher nur am Knopf. Wer es haben wollte, musste
            # von Hand abrufen, und der Abruf von Hand am selben Tag war es,
            # der die Freigaben kostete (18.11.2026).
            _fetch_extras_unattended(login_name, kefiya_import)
        except TanInteractionRequired:
            # Kein Fehler, eine Lage: die Bank will eine Freigabe, und ein
            # Zeitplan hat niemanden, der sie gibt. Geparkt wird dabei
            # nichts mehr -- siehe is_tan_required_and_requested --, also
            # bleibt auch kein Dialog offen, den die Bank fuer niemanden
            # haelt. Der Zugang wartet auf einen Abruf von Hand.
            if zugang:
                tan_verlangt.add(zugang)
            _recover_from_tan_wanted(child_item.kefiya_login)
        except Exception:
            _recover_from_failed_login(child_item.kefiya_login)
