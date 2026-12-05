"""statement_import, run -- not read.

The neighbouring test_statement_import checks much of this module as text:
that a line is there. Those checks went stale twice over when the code moved
on (the date window gained a tolerance, camt became a third reader) and said
nothing about whether the code ran. Here the two rules that decide what gets
booked are executed against a stand-in frappe: which days are read to find
bookings that are already there, and which reader a file is handed to.
"""

import datetime
import os
import types
import unittest

from kefiya.kefiya.tests.module_isolation import load_against

FIXTURES = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), "tests", "fixtures")

MT940 = (
    ":20:STARTUMS\n"
    ":25:99999999/3333333\n"
    ":28C:00000\n"
    ":60F:C260501EUR0,00\n"
    ":61:2605040504D10,00NMSCNONREF\n"
    ":86:177?20Beispiel\n"
    ":62F:D260504EUR10,00\n"
    "-\n"
)


def _stand_in(seen):
    frappe = types.ModuleType("frappe")
    frappe._ = lambda text, *a: text
    frappe.whitelist = lambda *a, **k: (lambda f: f)

    def get_all(doctype, filters=None, **kwargs):
        seen.append((doctype, filters))
        return [{"date": datetime.date(2026, 5, 9), "deposit": 0,
                 "withdrawal": 10.0}]

    frappe.get_all = get_all
    utils = types.ModuleType("frappe.utils")
    utils.flt = lambda v, *a: float(v or 0)
    utils.cint = lambda v: int(v or 0)
    return {"frappe": frappe, "frappe.utils": utils}


class TestTheWindowIsTheFilesDaysAndALittleMore(unittest.TestCase):

    def test_the_days_read_are_the_files_widened_by_the_tolerance(self):
        seen = []
        si = load_against(self, "kefiya.utils.statement_import",
                          _stand_in(seen))
        tolerance = datetime.timedelta(
            days=si.booking_budget.TOLERANZ_TAGE)
        si.existing_budget("ACC-1", [{"date": "2026-05-10", "amount": 1},
                                     {"date": "2026-05-20", "amount": -2}])

        (doctype, filters), = seen
        self.assertEqual(doctype, "Bank Transaction")
        self.assertEqual(filters["bank_account"], "ACC-1")
        self.assertEqual(filters["date"], ["between", [
            (datetime.date(2026, 5, 10) - tolerance).isoformat(),
            (datetime.date(2026, 5, 20) + tolerance).isoformat()]])

    def test_a_file_without_rows_reads_nothing(self):
        seen = []
        si = load_against(self, "kefiya.utils.statement_import",
                          _stand_in(seen))
        self.assertEqual(si.existing_budget("ACC-1", []), {})
        self.assertEqual(seen, [])


class TestEachFileGoesToItsReader(unittest.TestCase):

    def _route(self, raw, camt=False):
        si = load_against(self, "kefiya.utils.statement_import",
                          _stand_in([]))
        routed = []
        si.file_content = lambda url: raw
        si._address_entries = (
            lambda profile, entries, account, notes:
            routed.append(profile) or (profile, entries, notes))
        if camt:
            si.camt_statement = types.SimpleNamespace(
                looks_like_camt=lambda raw: True,
                read_statement=lambda raw: ([], {}),
                CamtError=Exception)
        profile, _entries, _notes = si.read_entries("/private/files/x")
        return profile, routed

    def test_camt(self):
        self.assertEqual(self._route(b"<Document/>", camt=True),
                         ("camt053", ["camt053"]))

    def test_mt940(self):
        self.assertEqual(self._route(MT940.encode()), ("mt940", ["mt940"]))

    def test_a_bank_csv_by_its_profile(self):
        with open(os.path.join(FIXTURES, "dkb_giro_umsatzliste.csv"),
                  "rb") as handle:
            profile, routed = self._route(handle.read())
        self.assertEqual(routed, [profile])
        self.assertIn(profile, ("dkb_giro",))

    def test_an_unknown_file_reaches_no_reader(self):
        self.assertEqual(self._route(b"just;some;text\n1;2;3\n"),
                         (None, []))


if __name__ == "__main__":
    unittest.main()
