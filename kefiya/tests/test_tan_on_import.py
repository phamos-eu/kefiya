# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""A TAN on Kefiya Import (phamos/kefiya#20): the bank's TAN request reaches the
user as a prompt instead of a Server Error, a stale TAN request doesn't block the
next run, and an import doesn't open a second bank dialog to load the accounts."""

import json
from unittest.mock import MagicMock, patch

import frappe
from fints.client import NeedTANResponse
from fints.models import SEPAAccount
from frappe.tests.utils import FrappeTestCase
from frappe.utils import add_days, getdate

from kefiya.utils import client, fints_controller
from kefiya.utils.fints_controller import FinTSController, TanInteractionRequired

ACCOUNT = SEPAAccount(
    iban="DE02120300000000202051",
    bic="BYLADEM1001",
    accountnumber="202051",
    subaccount=None,
    blz="12030000",
)


def make_controller(**login):
    """Build a TAN controller without its __init__, which logs in to the bank."""
    controller = FinTSController.__new__(FinTSController)
    controller.kefiya_login = frappe._dict(
        name="DKB Test", account_iban=ACCOUNT.iban, **login
    )
    controller.name = "DKB Test"
    controller.reload_accounts = False
    controller.fints_connection = MagicMock()
    # No dialog standing: the controller opens its own, as on a fresh login
    controller.fints_connection._standing_dialog = None
    controller.interactive = MagicMock()
    controller._persist_fints_state = MagicMock()
    return controller


class TestTanAtTransactionDialog(FrappeTestCase):
    def test_tan_at_dialog_start_prompts_instead_of_fetching(self):
        controller = make_controller()
        controller.get_fints_account_by_iban = MagicMock(return_value=ACCOUNT)
        controller.fints_connection.init_tan_response = MagicMock(spec=NeedTANResponse)
        controller.ask_for_tan = MagicMock()

        with self.assertRaises(TanInteractionRequired):
            controller.get_fints_transactions(add_days(getdate(), -30), add_days(getdate(), -1))

        controller.ask_for_tan.assert_called_once()
        controller.fints_connection.get_transactions.assert_not_called()

    def test_import_passes_the_tan_request_through_unwrapped(self):
        controller = make_controller()
        controller.get_fints_transactions = MagicMock(side_effect=TanInteractionRequired())
        with patch("frappe.get_doc"), self.assertRaises(TanInteractionRequired):
            controller.import_fints_transactions("KEFIYA-IMPORT-TEST")

    def test_endpoint_returns_tan_required_instead_of_raising(self):
        controller = MagicMock(side_effect=TanInteractionRequired())
        with patch.object(client, "_get_fints_controller", return_value=controller):
            result = client.import_fints_transactions("KEFIYA-IMPORT-TEST", "DKB Test", "KEFIYA-IMPORT-TEST")
        self.assertEqual(result, {"tan_required": True})


class TestSavedAccounts(FrappeTestCase):
    def load(self, controller):
        return controller._FinTSController__fetch_fints_accounts()

    def test_saved_accounts_need_no_bank_dialog(self):
        controller = make_controller(sepa_accounts=json.dumps([ACCOUNT._asdict()]))
        self.assertTrue(self.load(controller))
        self.assertEqual(controller.fints_accounts, [ACCOUNT])
        controller.fints_connection.get_sepa_accounts.assert_not_called()
        controller.fints_connection.__enter__.assert_not_called()

    def test_loading_from_the_bank_saves_the_accounts(self):
        controller = make_controller(sepa_accounts=None)
        controller.fints_connection.get_sepa_accounts.return_value = [ACCOUNT]
        self.assertTrue(self.load(controller))
        self.assertEqual(json.loads(controller.kefiya_login.sepa_accounts), [ACCOUNT._asdict()])
        self.assertEqual(json.loads(controller.kefiya_login.iban_list), [ACCOUNT.iban])

    def test_load_accounts_asks_the_bank_despite_saved_accounts(self):
        other = ACCOUNT._replace(iban="DE89370400440532013000")
        controller = make_controller(sepa_accounts=json.dumps([ACCOUNT._asdict()]))
        controller.reload_accounts = True
        controller.fints_connection.get_sepa_accounts.return_value = [ACCOUNT, other]
        self.assertTrue(self.load(controller))
        self.assertEqual(controller.fints_accounts, [ACCOUNT, other])

    def test_unreadable_saved_accounts_are_loaded_again(self):
        # iban_list only ever held IBANs, which aren't enough for a fetch
        controller = make_controller(sepa_accounts='["DE02120300000000202051"]')
        controller.fints_connection.get_sepa_accounts.return_value = [ACCOUNT]
        self.assertTrue(self.load(controller))
        controller.fints_connection.get_sepa_accounts.assert_called_once()

    def test_reset_connection_forgets_the_accounts(self):
        login = frappe.new_doc("Kefiya Login")
        login.sepa_accounts = json.dumps([ACCOUNT._asdict()])
        login.clear_fints_caches()
        self.assertIsNone(login.sepa_accounts)

    def test_load_accounts_button_reloads(self):
        controller = MagicMock()
        with patch.object(client, "_get_fints_controller", return_value=controller), \
                patch.object(client, "_use_tan_authentication", return_value=True), \
                patch("frappe.get_doc"):
            client.get_accounts("DKB Test", "DKB Test")
        self.assertTrue(controller.call_args.kwargs["reload_accounts"])


class TestStoredTanRequest(FrappeTestCase):
    """A stored TAN request is resumed while it is fresh and discarded once
    stale -- not, as in the original, discarded by every request that brings
    no TAN: in this fork the fetch and the transfer paths resume a parked
    release too (decoupled confirmation, send_transfer_tan)."""

    def construct(self, stale, decoupled=1, parked_at=None, **kwargs):
        # Decoupled unless said otherwise: a request without a TAN answers a
        # release in the banking app. A photoTAN (decoupled=0) is never
        # answered without its digits -- see the tests at the end.
        login = frappe._dict(
            name="DKB Test",
            stored_tan_blob=b"tan-request",
            stored_dialog_blob=b"dialog",
            stored_tan_state_decoupled=decoupled,
            tan_state_updated=parked_at,
            failed_connection=0,
            save=MagicMock(),
        )
        connection = MagicMock()
        connection._standing_dialog = None

        def init_connection(controller):
            controller.fints_connection = connection

        with patch("frappe.get_doc", return_value=login), \
                patch.object(FinTSController, "_FinTSController__init_fints_connection", init_connection), \
                patch.object(FinTSController, "_FinTSController__init_tan_mode", return_value=True), \
                patch.object(FinTSController, "_FinTSController__fetch_fints_accounts", return_value=True), \
                patch.object(FinTSController, "_FinTSController__parked_challenge_is_stale",
                             return_value=stale), \
                patch.object(FinTSController, "_FinTSController__discard_parked_challenge") as discard, \
                patch.object(FinTSController, "_resume_and_answer_the_parked_tan") as resume:
            FinTSController("DKB Test", **kwargs)
        return login, discard, resume

    def test_a_stale_tan_request_is_discarded(self):
        login, discard, resume = self.construct(stale=True)
        discard.assert_called_once()
        resume.assert_not_called()

    def test_a_fresh_tan_request_survives_a_request_without_tan(self):
        login, discard, resume = self.construct(stale=False)
        discard.assert_not_called()
        resume.assert_called_once()

    def test_prompt_answer_resumes_the_tan_request(self):
        for tan in ("123456", None):  # entered TAN, or app confirmation
            with self.subTest(tan=tan):
                login, discard, resume = self.construct(stale=False, tan=tan)
                resume.assert_called_once_with(tan)

    def test_a_phototan_with_its_digits_is_answered(self):
        login, discard, resume = self.construct(
            stale=False, decoupled=0, tan="123456")
        resume.assert_called_once_with("123456")

    def test_a_phototan_is_never_answered_empty_by_a_person(self):
        """comdirect, 18.12.2026: an empty answer came back "9941 TAN nicht
        numerisch" and the order was refused. A person starting something
        new drops the unanswered challenge instead."""
        login, discard, resume = self.construct(
            stale=False, decoupled=0,
            interactive={"docname": "DKB Test", "enabled": True})
        resume.assert_not_called()
        discard.assert_called_once()

    def test_a_young_phototan_waits_while_nobody_is_there(self):
        from frappe.utils import now_datetime

        with self.assertRaises(fints_controller.TanInteractionRequired):
            self.construct(stale=False, decoupled=0,
                           parked_at=now_datetime())


class TestTanPromptFromImport(FrappeTestCase):
    def test_follow_up_prompts_go_to_the_import_form(self):
        controller = MagicMock()
        with patch.object(client, "_use_tan_authentication", return_value=True), \
                patch.object(fints_controller, "FinTSController", controller):
            client.resolve_tan_interaction(
                "DKB Test", {"mfa_confirmation": 1, "tan": "123456"}, user_scope="KEFIYA-IMPORT-TEST"
            )
        self.assertEqual(controller.call_args.args, ("DKB Test", {"docname": "KEFIYA-IMPORT-TEST", "enabled": True}))

    def test_the_prompt_names_the_login(self):
        interactive = fints_controller.FinTSInteractive({"docname": "KEFIYA-IMPORT-TEST", "enabled": True})
        # Named fints_login in this fork, which the TAN boxes resolve with
        interactive.fints_login = "DKB Test"
        with patch("frappe.publish_realtime") as publish:
            interactive.request_tan()
        self.assertEqual(publish.call_args.args[1]["fints_login"], "DKB Test")
        self.assertEqual(publish.call_args.args[1]["docname"], "KEFIYA-IMPORT-TEST")
