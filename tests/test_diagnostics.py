"""Tests for slacwire.suite._diagnostics (open channel inspection)."""

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from pykern.pkcollections import PKDict

from slacwire.suite._diagnostics import DiagnosticsMixin


class _Suite(DiagnosticsMixin):
    def __init__(self):
        self.devices = {
            "WS28144": SimpleNamespace(meta=SimpleNamespace(cs_name="WIRE:LI28:144")),
        }


_CHANNELS = [
    PKDict(name="EDEF:SYS0:1:CTRL", connected=True, monitoring=False),
    PKDict(name="OTHER:PV", connected=False, monitoring=False),
    PKDict(name="WIRE:LI28:144:MOTR", connected=True, monitoring=True),
    PKDict(name="WIRE:LI28:144:MOTR.RBV", connected=True, monitoring=False),
]


@patch("slac_devices.element.channels", return_value=_CHANNELS)
class DiagnosticsTests(unittest.TestCase):
    def test_channel_info(self, _channels):
        self.assertEqual(
            _Suite().channel_info(),
            {
                "total": 4,
                "connected": 3,
                "monitoring": 1,
                "per_device": {"WS28144": 2, "EDEF": 1, "BSA": 0, "_unmatched": 1},
            },
        )

    def test_channel_names(self, _channels):
        n = _Suite().channel_names()
        self.assertEqual(n["WS28144"], ["WIRE:LI28:144:MOTR", "WIRE:LI28:144:MOTR.RBV"])
        self.assertEqual(n["_unmatched"], ["OTHER:PV"])

    def test_channel_summary(self, _channels):
        s = _Suite().channel_summary()
        self.assertIn("Open:           4", s)
        self.assertIn("WS28144       2", s)
