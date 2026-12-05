"""A refused fetch is shown as the bank's refusal, not as python-fints' sentence.

python-fints answers every 9010 with "could not fetch BPD. Please check that
you passed the correct bank identifier", whichever segment the bank meant.
On 03.12.2026 a refused statement fetch reached the user as "Die Umsaetze
liessen sich nicht lesen" plus that sentence. bank_refusal_text puts the
bank's own lines in its place.

fints_controller needs a bench to import, so the function is lifted out of
the source and RUN here against stand-ins -- a test that only finds the line
would say nothing about whether it works.
"""

import ast
import html
import pathlib
import types
import unittest

from kefiya.utils import fints_response

WURZEL = pathlib.Path(__file__).resolve().parents[3]
QUELLE = WURZEL / "kefiya" / "utils" / "fints_controller.py"


def _funktion():
    baum = ast.parse(QUELLE.read_text(encoding="utf-8"))
    knoten = next(k for k in baum.body
                  if isinstance(k, ast.FunctionDef)
                  and k.name == "bank_refusal_text")
    modul = ast.Module(body=[knoten], type_ignores=[])
    frappe = types.SimpleNamespace(
        utils=types.SimpleNamespace(escape_html=html.escape))
    namen = {
        "frappe": frappe,
        "_": lambda text: text,
        "mask_iban": lambda v: "{0}***{1}".format(v[:2], v[-4:]),
        "fints_response": fints_response,
    }
    exec(compile(modul, str(QUELLE), "exec"), namen)
    return namen["bank_refusal_text"]


def _verbindung(*gesagt):
    return types.SimpleNamespace(last_said=tuple(gesagt))


class TestBankRefusalText(unittest.TestCase):
    def setUp(self):
        self.text = _funktion()

    def test_die_worte_der_bank_stehen_da(self):
        meldung = self.text(_verbindung(
            ("0010", "Nachricht entgegengenommen.", ""),
            ("9050", "Die Nachricht enthaelt Fehler.", ""),
            ("9010", "Verarbeitung nicht moeglich.", "3"),
        ), "Abgelehnt:")
        self.assertTrue(meldung.startswith("Abgelehnt:"))
        self.assertIn("9010: Verarbeitung nicht moeglich.", meldung)
        self.assertIn("9050: Die Nachricht enthaelt Fehler.", meldung)
        self.assertNotIn("0010", meldung, "nur die Ablehnungen")
        self.assertNotIn("BPD", meldung)

    def test_der_hinweis_zum_code(self):
        meldung = self.text(
            _verbindung(("9010", "Verarbeitung nicht moeglich.", "")),
            "Abgelehnt:", {"9010": "Spaeteres Startdatum waehlen."})
        self.assertIn("Spaeteres Startdatum waehlen.", meldung)

    def test_kontonummern_werden_maskiert(self):
        iban = "DE89370400440532013000"
        meldung = self.text(_verbindung(
            ("9210", "Konto {0} / 0532013000 unbekannt".format(iban), ""),
        ), "Abgelehnt:")
        self.assertNotIn(iban, meldung)
        self.assertNotIn("0532013000", meldung)
        self.assertIn("DE***3000", meldung)

    def test_ohne_aufzeichnung_keine_eigene_meldung(self):
        self.assertIsNone(self.text(_verbindung(), "Abgelehnt:"))
        self.assertIsNone(self.text(None, "Abgelehnt:"))
        self.assertIsNone(self.text(
            _verbindung(("0010", "Nachricht entgegengenommen.", "")),
            "Abgelehnt:"))

    def test_der_abruf_wirft_die_ablehnung(self):
        quelle = QUELLE.read_text(encoding="utf-8")
        ablehnung = quelle.index("frappe.throw(refusal, exc=FetchRefused,")
        protokoll = quelle.index("_persist.log_failed_fetch(self.kefiya_login.name, note=note)")
        allgemein = quelle.index('"Error parsing transactions<br>{0}"')
        self.assertLess(protokoll, ablehnung, "erst protokollieren, dann werfen")
        self.assertLess(ablehnung, allgemein)


if __name__ == "__main__":
    unittest.main()
