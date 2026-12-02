# -*- coding: utf-8 -*-
# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""What one bank does differently from the FinTS spec as python-fints reads it.

Only for the banks named here, and only what was seen from them. Every other
bank keeps the library's behaviour unchanged: these are the paths that send
money, and a "harmless" change for all banks would be tested by none of them.

Consorsbank (BLZ 76030080), as described and verified against the bank in the
open python-fints pull request raphaelm/python-fints#218:

1. Signature header. In the two-step procedure the library writes PIN:2 into
   the encryption header (HNVSK) but a fixed PIN:1 into the signature header
   (HNSHK). Most banks ignore the mismatch. Consorsbank does not: the first
   two-step dialog ended with 9010 "Ungueltiger Signaturaufbau: Fehler im
   Segmentaufbau" and 9800, which the library reports as "could not fetch
   BPD". Measured on 02.12.2026 at a Consorsbank access: the synchronisation
   (one-step, 999) went through, the next dialog with 901 was refused.
2. Login SCA. The bank attaches 0030 / 3955 ("release needed" / "released on
   another channel") to the HKIDN segment, not to HKTAN. The library only
   looks at HKTAN, so the login release was never asked for and the bank
   ended the dialog with 9800 / 9120.
3. Two-step TAN for statements, balances and transfers. HIPINS says HKKAZ:N,
   yet the bank refuses those without HKTAN (9075).

This module imports neither controller and nothing from frappe, so both can
use it and the tests can load it without a bench.
"""

#: Bank codes whose quirks are handled here.
CONSORSBANK = "76030080"

#: Segments Consorsbank wants a two-step TAN for, whatever HIPINS says.
CONSORSBANK_TWOSTEP_SEGMENTS = frozenset(("HKCCS", "HKKAZ", "HKSAL"))

#: Return codes that mean "the bank wants a release for this dialog".
RELEASE_CODES = ("0030", "3955")


def bank_code_of(client):
    """The German bank code (BLZ) of a client, as a string, or ''."""
    identifier = getattr(client, "bank_identifier", None)
    return str(getattr(identifier, "bank_code", "") or "")


def is_consorsbank(client):
    return bank_code_of(client) == CONSORSBANK


try:
    from fints.formals import SecurityMethod, SecurityProfile
    from fints.security import PinTanTwoStepAuthenticationMechanism

    class SignedAsTwoStep(PinTanTwoStepAuthenticationMechanism):
        """PIN:2 in the signature header, matching the encryption header.

        At module level on purpose: a dialog parked for a TAN is pickled
        together with its signing mechanism (FinTSDialog.pause), and pickle
        finds a class only by its module path. Defined inside a function it
        broke exactly that: "Can't pickle local object" -- the bank was
        waiting for the login release and kefiya could not park the dialog.
        """

        def sign_prepare(self, message):
            super().sign_prepare(message)
            if self.pending_signature is not None:
                self.pending_signature.security_profile = SecurityProfile(
                    SecurityMethod.PIN, 2)
except Exception:  # python-fints missing or moved: the library's behaviour
    SignedAsTwoStep = None


def with_bank_quirks(base):
    """A subclass of the given client class that knows the quirks above.

    Returns the class unchanged if it cannot be built -- a bank connection
    must not fail over an optional correction.
    """
    if SignedAsTwoStep is None:
        return base
    try:
        from fints.client import NeedTANResponse
    except Exception:
        return base

    def notice_login_release(client, retval):
        """Quirk 2: a release asked for on HKIDN instead of HKTAN."""
        if retval is None or getattr(client, "init_tan_response", None):
            return
        tan_request = retval.find_segment_first("HITAN")
        if tan_request is None:
            # Nothing to show and nothing to answer: the library's own
            # NeedTANResponse cannot be built without it. Left as the
            # library leaves it, so the bank's refusal reaches the user.
            return
        for segment in retval.find_segments("HIRMS"):
            codes = [r.code for r in segment.responses]
            if not any(code in RELEASE_CODES for code in codes):
                continue
            client.init_tan_response = NeedTANResponse(
                None,
                tan_request,
                "_continue_dialog_initialization",
                client.is_challenge_structured(),
                False,
            )
            if "3955" in codes:
                client.init_tan_response.decoupled = True
            return

    class BankQuirksPinTanClient(base):

        def _new_dialog(self, lazy_init=False):
            dialog = super()._new_dialog(lazy_init=lazy_init)
            if not is_consorsbank(self):
                return dialog

            # quirk 1
            dialog.auth_mechanisms = [
                _as_signed_two_step(mechanism, SignedAsTwoStep)
                for mechanism in dialog.auth_mechanisms
            ]

            # quirk 2: the library's own init, then a look at HKIDN's answer
            dialog.library_init = dialog.init

            def init(*extra_segments):
                retval = dialog.library_init(*extra_segments)
                notice_login_release(self, retval)
                return retval

            dialog.init = init
            return dialog

        def _need_twostep_tan_for_segment(self, seg):
            # quirk 3
            if is_consorsbank(self) \
                    and self.selected_security_function \
                    and self.selected_security_function != "999" \
                    and seg.header.type in CONSORSBANK_TWOSTEP_SEGMENTS:
                return True
            return super()._need_twostep_tan_for_segment(seg)

    BankQuirksPinTanClient.__name__ = base.__name__
    BankQuirksPinTanClient.__qualname__ = base.__qualname__
    return BankQuirksPinTanClient


def _as_signed_two_step(mechanism, signed_class):
    """The same two-step mechanism, signing with PIN:2. Others unchanged."""
    if type(mechanism).__name__ != "PinTanTwoStepAuthenticationMechanism":
        return mechanism
    signed = signed_class.__new__(signed_class)
    signed.__dict__.update(mechanism.__dict__)
    return signed
