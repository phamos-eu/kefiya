# Copyright (c) 2026, Phamos GmbH and contributors
# For license information, please see license.txt

"""The collective fetch for some account kinds only.

Asked for on 18.12.2026: "fetch everything" and "fetch the current
accounts" as two buttons. The pages that carry them live on the instance;
kefiya offers the choice (kefiya.bank_refresh({kinds: [...]})).
"""

import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
APP = os.path.dirname(os.path.dirname(HERE))


class TestKinds(unittest.TestCase):

    def setUp(self):
        with open(os.path.join(APP, "public", "js", "controllers",
                               "bank_refresh.js"), encoding="utf-8") as fh:
            self.source = fh.read()

    def test_the_kind_is_read_only_when_asked_for(self):
        self.assertIn('fields: kinds ? ["name", "account_iban", '
                      '"account_kind"]', self.source)

    def test_without_a_kind_it_is_a_current_account(self):
        """The same reading as account_kind.kind_of."""
        self.assertIn('r.account_kind || "Current Account"', self.source)

    def test_the_kind_value_exists(self):
        with open(os.path.join(APP, "utils", "account_kind.py"),
                  encoding="utf-8") as fh:
            self.assertIn('GIRO = "Current Account"', fh.read())


if __name__ == "__main__":
    unittest.main()
