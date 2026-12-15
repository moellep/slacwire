"""slacwire reaches EPICS only through slac-devices' devices and accessors.

Scans the package's source rather than importing it: slac-timing still loads
pyepics (through slac-tools' LazyPV) until it moves onto slac-devices.
benchmarking/ is not part of the package and may use pyepics directly.
"""

import ast
import pathlib
import unittest

import slacwire

_FORBIDDEN = ("epics", "p4p", "slac_devices._channel")


def _imports(path):
    for n in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(n, ast.Import):
            yield from (a.name for a in n.names)
        elif isinstance(n, ast.ImportFrom) and n.module and n.level == 0:
            yield n.module
            yield from (n.module + "." + a.name for a in n.names)


def _forbidden(name):
    return any(name == f or name.startswith(f + ".") for f in _FORBIDDEN)


class ImportTests(unittest.TestCase):
    def test_no_direct_epics_imports(self):
        r = pathlib.Path(slacwire.__file__).parent
        self.assertEqual(
            [
                f"{p.relative_to(r)}: {i}"
                for p in sorted(r.rglob("*.py"))
                for i in _imports(p)
                if _forbidden(i)
            ],
            [],
        )
