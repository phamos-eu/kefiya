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
    controller.interactive = MagicMock()
    controller._FinTSController__persist_fints_state = MagicMock()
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
    """Only the TAN prompt resumes a stored TAN request; anything else starts over."""

    def construct(self, **kwargs):
        login = frappe._dict(
            name="DKB Test",
            stored_tan_blob=b"tan-request",
            stored_dialog_blob=b"dialog",
            stored_tan_state_decoupled=0,
            failed_connection=0,
            save=MagicMock(),
        )
        connection = MagicMock()
        connection.send_tan.return_value = MagicMock()  # no further TAN needed

        def init_connection(controller):
            controller.fints_connection = connection

        with patch("frappe.get_doc", return_value=login), \
                patch.object(FinTSController, "_FinTSController__init_fints_connection", init_connection), \
                patch.object(FinTSController, "_FinTSController__init_tan_mode", return_value=True), \
                patch.object(FinTSController, "_FinTSController__fetch_fints_accounts", return_value=True), \
                patch.object(FinTSController, "_FinTSController__persist_fints_state"), \
                patch.object(fints_controller, "NeedRetryResponse"):
            FinTSController("DKB Test", **kwargs)
        return login, connection

    def test_new_request_discards_a_stale_tan_request(self):
        login, connection = self.construct()
        self.assertIsNone(login.stored_tan_blob)
        self.assertIsNone(login.stored_dialog_blob)
        login.save.assert_called()
        connection.resume_dialog.assert_not_called()

    def test_prompt_answer_resumes_the_tan_request(self):
        for tan in ("123456", None):  # entered TAN, or app confirmation
            with self.subTest(tan=tan):
                login, connection = self.construct(tan=tan)
                connection.resume_dialog.assert_called_once_with(b"dialog")
                connection.send_tan.assert_called_once()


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
        interactive.kefiya_login = "DKB Test"
        with patch("frappe.publish_realtime") as publish:
            interactive.request_tan()
        self.assertEqual(publish.call_args.args[1]["kefiya_login"], "DKB Test")
        self.assertEqual(publish.call_args.args[1]["docname"], "KEFIYA-IMPORT-TEST")
