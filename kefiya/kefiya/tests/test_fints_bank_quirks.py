# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""Consorsbank's quirks, run against the real python-fints classes.

The signature header is built by the library and only corrected here, so the
test builds a real HNSHK and reads what would go to the bank -- not the source
text. Needs python-fints; without it the tests are skipped, not passed.
"""

import importlib.util
import os
import sys
import unittest

HAVE_FINTS = importlib.util.find_spec("fints") is not None

UTILS = os.path.join(os.path.dirname(__file__), "..", "..", "utils")
sys.path.insert(0, os.path.abspath(os.path.join(UTILS, "..", "..")))

from kefiya.utils import fints_bank_quirks  # noqa: E402  (imports no frappe)

#: Invented test bank codes; only the Consorsbank code is real, as it must be.
OTHER_BANK = "99999999"


def _client(bank_code, security_function="901"):
    from fints.client import FinTS3PinTanClient, FinTSClientMode

    cls = fints_bank_quirks.with_bank_quirks(FinTS3PinTanClient)
    client = cls(bank_code, "testuser", "1234", "https://fints.example.com/",
                 product_id="TESTPRODUCT", mode=FinTSClientMode.INTERACTIVE)
    client.system_id = "TESTSYSTEMID"
    client.selected_security_function = security_function
    return client


class _Message:
    """Just enough of a FinTS message for sign_prepare."""

    def __init__(self, dialog):
        self.dialog = dialog
        self.segments = []

    def __iadd__(self, segment):
        self.segments.append(segment)
        return self


def _signature_version(client):
    dialog = client._new_dialog()
    mechanism = dialog.auth_mechanisms[0]
    mechanism.sign_prepare(_Message(dialog))
    return mechanism.pending_signature.security_profile.security_method_version


@unittest.skipUnless(HAVE_FINTS, "python-fints is not installed")
class TestSignatureHeader(unittest.TestCase):

    def test_consorsbank_signs_two_step_with_pin_2(self):
        self.assertEqual(_signature_version(_client(fints_bank_quirks.CONSORSBANK)), 2)

    def test_other_banks_keep_the_library_header(self):
        """Only the bank it was seen at -- the others send money today."""
        self.assertEqual(_signature_version(_client(OTHER_BANK)), 1)

    def test_one_step_is_left_alone(self):
        client = _client(fints_bank_quirks.CONSORSBANK, security_function="999")
        self.assertEqual(_signature_version(client), 1)


def _iban(bank_code, number):
    """A German IBAN with a valid check sum, for an invented account."""
    bban = bank_code + number.zfill(10)
    check = 98 - int(bban + "131400") % 97
    return "DE%02d%s" % (check, bban)


def _statement_request(iban, bic="TESTDEFFXXX"):
    from fints.formals import KTI1
    from fints.models import SEPAAccount
    from fints.segments.statement import HKKAZ7

    account = SEPAAccount(iban=iban, bic=bic, accountnumber=None,
                          subaccount=None, blz=None)
    return HKKAZ7(account=KTI1.from_sepa_account(account), all_accounts=False)


@unittest.skipUnless(HAVE_FINTS, "python-fints is not installed")
class TestTheWholeAccountIsSent(unittest.TestCase):
    """Quirk 4: HKKAZ7 with IBAN and BIC only was refused (03.12.2026)."""

    def test_number_and_bank_code_are_read_from_the_iban(self):
        seg = _statement_request(_iban(fints_bank_quirks.CONSORSBANK, "1234567"))
        self.assertTrue(fints_bank_quirks.complete_international_account(seg))
        self.assertEqual(seg.account.account_number, "1234567")
        self.assertEqual(seg.account.bank_identifier.bank_code,
                         fints_bank_quirks.CONSORSBANK)
        self.assertEqual(str(seg.account.bank_identifier.country_identifier), "280")
        from fints.parser import FinTS3Serializer
        rendered = FinTS3Serializer().serialize_message([seg])
        self.assertIn(b"1234567", rendered)
        self.assertIn(fints_bank_quirks.CONSORSBANK.encode(), rendered)

    def test_the_known_account_wins(self):
        from fints.models import SEPAAccount
        iban = _iban(fints_bank_quirks.CONSORSBANK, "1234567")
        known = SEPAAccount(iban=iban, bic="TESTDEFFXXX", accountnumber="0001234567",
                            subaccount="00", blz=fints_bank_quirks.CONSORSBANK)
        seg = _statement_request(iban)
        fints_bank_quirks.complete_international_account(seg, {iban: known})
        self.assertEqual(seg.account.account_number, "0001234567")
        self.assertEqual(seg.account.subaccount_number, "00")

    def test_a_foreign_iban_is_left_alone(self):
        seg = _statement_request("AT611904300234573201")
        self.assertFalse(fints_bank_quirks.complete_international_account(seg))
        self.assertIsNone(seg.account.account_number)

    def test_only_consorsbank_gets_it(self):
        class _Base:
            def _send_with_possible_retry(self, dialog, command_seg, resume_func):
                return command_seg

        for bank, expected in ((fints_bank_quirks.CONSORSBANK, "1234567"),
                               (OTHER_BANK, None)):
            cls = fints_bank_quirks.with_bank_quirks(_Base)
            client = cls()
            client.bank_identifier = type("B", (), {"bank_code": bank})()
            seg = _statement_request(_iban(bank, "1234567"))
            sent = client._send_with_possible_retry(None, seg, None)
            self.assertEqual(sent.account.account_number, expected, bank)

    def test_the_fetched_account_is_remembered(self):
        from fints.models import SEPAAccount

        class _Base:
            def _get_transactions_mt940(self, dialog, hkkaz, account, *a, **kw):
                return "fetched"

        client = fints_bank_quirks.with_bank_quirks(_Base)()
        iban = _iban(fints_bank_quirks.CONSORSBANK, "1234567")
        account = SEPAAccount(iban=iban, bic="TESTDEFFXXX", accountnumber="1234567",
                              subaccount=None, blz=fints_bank_quirks.CONSORSBANK)
        self.assertEqual(client._get_transactions_mt940(None, None, account, None, None, False),
                         "fetched")
        self.assertIs(client.quirk_accounts[iban], account)


@unittest.skipUnless(HAVE_FINTS, "python-fints is not installed")
class TestTheDialogCanBeParked(unittest.TestCase):
    """A TAN prompt parks the dialog: FinTSDialog.pause pickles its signing."""

    def test_pause_and_resume_keep_pin_2(self):
        from fints.dialog import FinTSDialog

        client = _client(fints_bank_quirks.CONSORSBANK)
        dialog = client._new_dialog()
        dialog.open = True
        dialog.dialog_id = "TESTDIALOG"
        blob = dialog.pause()  # raised "Can't pickle local object" before
        resumed = FinTSDialog.create_resume(client, blob)
        mechanism = resumed.auth_mechanisms[0]
        self.assertIsInstance(mechanism, fints_bank_quirks.SignedAsTwoStep)
        mechanism.sign_prepare(_Message(resumed))
        self.assertEqual(
            mechanism.pending_signature.security_profile.security_method_version, 2)


@unittest.skipUnless(HAVE_FINTS, "python-fints is not installed")
class TestTwoStepSegments(unittest.TestCase):

    def _need(self, bank_code, seg_type, security_function="901"):
        client = _client(bank_code, security_function)

        class Seg:
            class header:
                type = seg_type

        try:
            return client._need_twostep_tan_for_segment(Seg)
        except AttributeError:
            # the library reads the BPD for other banks; none here
            return None

    def test_consorsbank_reads_with_two_step(self):
        for seg in ("HKKAZ", "HKSAL", "HKCCS"):
            self.assertTrue(self._need(fints_bank_quirks.CONSORSBANK, seg), seg)

    def test_not_in_one_step(self):
        self.assertFalse(self._need(fints_bank_quirks.CONSORSBANK, "HKKAZ", "999"))

    def test_other_banks_ask_the_library(self):
        self.assertIsNot(self._need(OTHER_BANK, "HKKAZ"), True)


@unittest.skipUnless(HAVE_FINTS, "python-fints is not installed")
class TestLoginRelease(unittest.TestCase):

    def _answer(self, codes, with_hitan=True):
        class Response:
            def __init__(self, code):
                self.code = code

        class Segment:
            responses = [Response(c) for c in codes]

        class Answer:
            def find_segments(self, kind):
                return [Segment()] if kind == "HIRMS" else []

            def find_segment_first(self, kind):
                if kind == "HITAN" and with_hitan:
                    from fints.segments.auth import HITAN7
                    return HITAN7(tan_process="4", task_reference="TESTREF",
                                  challenge="Bitte in der App freigeben")
                return None

        return Answer()

    def _init_with(self, bank_code, codes, with_hitan=True):
        client = _client(bank_code)
        client.init_tan_response = None
        # no BPD offline; in a real dialog the TAN parameters are there
        client.is_challenge_structured = lambda: False
        dialog = client._new_dialog()
        dialog.library_init = lambda *a: self._answer(codes, with_hitan)
        dialog.init()
        return client.init_tan_response

    def test_release_on_hkidn_is_noticed(self):
        found = self._init_with(fints_bank_quirks.CONSORSBANK, ["0030", "3955"])
        self.assertIsNotNone(found)
        self.assertTrue(found.decoupled)

    def test_without_hitan_the_library_decides(self):
        self.assertIsNone(self._init_with(
            fints_bank_quirks.CONSORSBANK, ["0030"], with_hitan=False))

    def test_no_release_no_prompt(self):
        self.assertIsNone(self._init_with(fints_bank_quirks.CONSORSBANK, ["0020"]))

    def test_other_banks_are_not_wrapped(self):
        dialog = _client(OTHER_BANK)._new_dialog()
        self.assertFalse(hasattr(dialog, "library_init"))


class TestTheControllerUsesIt(unittest.TestCase):

    def test_client_class_goes_through_the_quirks(self):
        with open(os.path.join(UTILS, "fints_controller.py"), encoding="utf-8") as handle:
            source = handle.read()
        self.assertIn("client_class = fints_bank_quirks.with_bank_quirks(client_class)", source)
        build = source.index("client_class = fints_bank_quirks.with_bank_quirks(client_class)")
        use = source.index("self.fints_connection = client_class(")
        self.assertLess(build, use)

    def test_module_needs_no_bench(self):
        with open(os.path.join(UTILS, "fints_bank_quirks.py"), encoding="utf-8") as handle:
            source = handle.read()
        self.assertNotIn("import frappe", source)
        self.assertNotIn("fints_controller", source.split('"""', 2)[2])


if __name__ == "__main__":
    unittest.main()
