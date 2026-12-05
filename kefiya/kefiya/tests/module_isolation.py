"""Keep a test's stand-in modules inside that test.

Several tests here put a stand-in for frappe into sys.modules and import an
app module against it. Outside a bench that is harmless: no real frappe is
loaded, and every test brings its own. On a bench all tests run in ONE
process with the real frappe, and two things leaked:

- a stand-in left in sys.modules, so the next test's ``from frappe import _``
  failed with "cannot import name '_' from 'frappe' (unknown location)" --
  32 tests in CI, none of them about what they failed on;
- an app module imported (or reloaded) while the stand-in was there, which
  kept the stand-in as its ``frappe`` for every later test.

isolate_modules snapshots sys.modules when the test starts and puts it back,
exactly, when it ends: stand-ins go, and so does every module imported while
they were in place.
"""

import sys
from unittest import mock


def isolate_modules(testcase):
    """Restore sys.modules after this test, whatever the test put there."""
    patcher = mock.patch.dict(sys.modules)
    patcher.start()
    testcase.addCleanup(patcher.stop)


def import_fresh(name, replacements):
    """Import `name` anew against `replacements`, leaving sys.modules as it was.

    For a module loaded once at import time of a test file. Returns the new
    module object; the one other tests import stays untouched.
    """
    import importlib

    with mock.patch.dict(sys.modules, replacements):
        sys.modules.pop(name, None)
        return importlib.import_module(name)
