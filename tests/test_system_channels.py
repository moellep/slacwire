"""The GUI's time of day and mode labels come from slac-db's SYSSTATUS device"""

import types
import unittest


class SystemChannelsTests(unittest.TestCase):
    def test_labels_use_sysstatus_accessors(self):
        from slacwire.ws_gui import WireScanSuiteGUI

        g = types.SimpleNamespace(
            ui=types.SimpleNamespace(
                timeOfDayLabel=types.SimpleNamespace(channel=None),
                modeLabel=types.SimpleNamespace(channel=None),
            )
        )
        WireScanSuiteGUI._set_system_channels(g)
        self.assertEqual(g.ui.timeOfDayLabel.channel, "ca://SIOC:SYS0:AL00:TOD")
        self.assertEqual(g.ui.modeLabel.channel, "ca://SIOC:SYS0:AL00:MODE")
