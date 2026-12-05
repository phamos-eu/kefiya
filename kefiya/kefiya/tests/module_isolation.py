"""Stand-in modules that stay inside the test that set them.

Several tests here put a stand-in for frappe into sys.modules and import an
app module against it. Outside a bench that is harmless: no real frappe is
loaded. On a bench all tests share ONE process with the real frappe, and each
of these tests saved and restored sys.modules by hand -- a few keys each, so
two things leaked:

- a stand-in left in sys.modules, so the next test's ``from frappe import _``
  failed with "cannot import name '_' from 'frappe' (unknown location)" --
  32 tests in CI, none of them about what they failed on;
- an app module imported (or reloaded) against the stand-in, which kept it as
  its ``frappe`` for every later test.

Both helpers snapshot the WHOLE of sys.modules and put it back exactly: the
stand-ins go, and so does every module imported while they were in place.

sys.modules is not the only place an import writes to. Importing
kefiya.utils.statement_import also sets it as an attribute of kefiya.utils,
and ``from kefiya.utils import statement_import`` reads that attribute first.
Restoring sys.modules alone left the parent pointing at the copy bound to the
stand-in -- found when a later test's bookings failed with "module 'frappe'
has no attribute 'get_doc'". So the parent's attribute is put back as well.
"""

import importlib
import sys
from unittest import mock


def stand_ins(testcase, replacements):
    """Put `replacements` into sys.modules until this test ends."""
    patcher = mock.patch.dict(sys.modules, replacements)
    patcher.start()
    testcase.addCleanup(patcher.stop)


_MISSING = object()


def _parent_attributes(names):
    """{(parent module, attribute): value} as they stand now."""
    found = {}
    for name in names:
        parent_name, _dot, child = name.rpartition(".")
        parent = sys.modules.get(parent_name)
        if parent is not None:
            found[(parent, child)] = getattr(parent, child, _MISSING)
    return found


def _put_back(attributes):
    for (parent, child), value in attributes.items():
        if value is _MISSING:
            if hasattr(parent, child):
                delattr(parent, child)
        else:
            setattr(parent, child, value)


def load_against(testcase, module, replacements, fresh=()):
    """Import `module` anew against `replacements`, for this test only.

    :param fresh: further app modules to import anew as well, because
        `module` imports them and they must see the stand-ins too
    """
    names = (module, *fresh)
    testcase.addCleanup(_put_back, _parent_attributes(names))
    stand_ins(testcase, replacements)
    for name in names:
        sys.modules.pop(name, None)
    return importlib.import_module(module)


def import_fresh(module, replacements):
    """The same at a test file's import time, where there is no test yet.

    Returns a module object of its own; the one other tests import is left
    untouched.
    """
    attributes = _parent_attributes((module,))
    try:
        with mock.patch.dict(sys.modules, replacements):
            sys.modules.pop(module, None)
            return importlib.import_module(module)
    finally:
        _put_back(attributes)
