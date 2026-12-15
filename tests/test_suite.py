import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
import sys
import types
from unittest.mock import MagicMock, patch

# Provide lightweight stubs so this test can run without full accelerator stack.
# slac_devices itself is real (the suite needs slac_devices.element.wire.SpeedState);
# only the reader, which pulls in slac_db, is stubbed.
fake_slac_devices_reader = types.ModuleType("slac_devices.element.reader")
fake_slac_devices_reader.create_device = MagicMock()

fake_slac_measurements = types.ModuleType("slac_measurements")
fake_slac_measurements_wires = types.ModuleType("slac_measurements.wires")
fake_slac_measurements_scan = types.ModuleType("slac_measurements.wires.scan")
fake_slac_measurements_analysis = types.ModuleType("slac_measurements.wires.analysis")
fake_slac_measurements_results = types.ModuleType("slac_measurements.wires.analysis.results")
fake_slac_measurements_results.load_from_h5 = MagicMock()


class _DummyMeasurement:
    def __init__(self, *args, **kwargs):
        pass

    def measure(self, *args, **kwargs):
        return None


fake_slac_measurements_scan.WireBeamProfileMeasurement = _DummyMeasurement
fake_slac_measurements.wires = fake_slac_measurements_wires
fake_slac_measurements_wires.analysis = fake_slac_measurements_analysis
fake_slac_measurements_analysis.results = fake_slac_measurements_results

sys.modules.setdefault("slac_devices.element.reader", fake_slac_devices_reader)
sys.modules.setdefault("slac_measurements", fake_slac_measurements)
sys.modules.setdefault("slac_measurements.wires", fake_slac_measurements_wires)
sys.modules.setdefault("slac_measurements.wires.scan", fake_slac_measurements_scan)
sys.modules.setdefault("slac_measurements.wires.analysis", fake_slac_measurements_analysis)
sys.modules.setdefault("slac_measurements.wires.analysis.results", fake_slac_measurements_results)

from slacwire.suite import WireScanSuite, dated_output_dir


class _FakeData:
    def __init__(self):
        self.profiles = {"x": object()}
        self.fit_result = object()
        self.saved_to = None

    def save_to_h5(self, path):
        self.saved_to = path


class _FakeDevice:
    def __init__(self, name="WS28144", beam_rate=1000, detector="PMT29150",
                 active_profiles=("x", "y")):
        self.device_name = name
        self.meta = SimpleNamespace(default_detector=detector)
        self._active_profiles = list(active_profiles)
        self._values = {"beam_rate": beam_rate}

    def get(self, accessor_name):
        return self._values[accessor_name]

    def get_active_profiles(self):
        return self._active_profiles

    def get_invalid_profiles(self):
        return []


def _invalid_status(profile="x"):
    from slac_devices.element.wire import SpeedState

    return SimpleNamespace(
        profile=profile,
        state=SpeedState.TOO_FAST,
        valid=False,
        max_width=800.0,
    )


class TestWireScanSuite(unittest.TestCase):
    def test_dated_output_dir_creates_ymd_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            dt = datetime(2026, 4, 17, 10, 30, 0)
            path = dated_output_dir(dt=dt, base_dir=Path(tmp))
            expected = Path(tmp) / "2026" / "04" / "17"
            self.assertEqual(path, expected)
            self.assertTrue(path.exists())
            self.assertTrue((path / "plots").exists())

    def test_suite_default_plotdir_is_under_outdir(self):
        with tempfile.TemporaryDirectory() as tmp:
            outdir = Path(tmp) / "2026" / "04" / "17"
            with patch.object(WireScanSuite, "_build_view", return_value=MagicMock()):
                suite = WireScanSuite(wires=[], outdir=outdir)
            self.assertEqual(suite.plotdir, outdir / "plots")
            self.assertTrue(suite.plotdir.exists())

    def test_suite_plotdir_is_always_under_outdir(self):
        with tempfile.TemporaryDirectory() as tmp:
            outdir = Path(tmp) / "2026" / "04" / "17"
            custom_plotdir = Path(tmp) / "somewhere_else" / "plots"
            with patch.object(WireScanSuite, "_build_view", return_value=MagicMock()):
                suite = WireScanSuite(
                    wires=[],
                    outdir=outdir,
                    plotdir=custom_plotdir,
                )
            self.assertEqual(suite.plotdir, outdir / "plots")
            self.assertTrue(suite.plotdir.exists())

    def test_run_device_scan_uses_suite_flags_and_logs(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(WireScanSuite, "_build_view", return_value=MagicMock()):
                suite = WireScanSuite(
                    wires=[], outdir=Path(tmp), plotdir=Path(tmp) / "plots"
                )
            suite.save = False
            suite.show = True
            suite.save_plots = False
            suite.registry = MagicMock()
            suite.view = MagicMock()
            suite.view.render.return_value = []

            data = _FakeData()
            device = _FakeDevice()

            suite._run_device_scan(
                device=device,
                method="otf",
                scan_fn=lambda _device, rms_detector=None: data,
                rms_detector=None,
                file_prefix="OTF",
            )

            suite.view.render.assert_called_once()
            render_kwargs = suite.view.render.call_args.kwargs
            self.assertTrue(render_kwargs["show"])
            self.assertFalse(render_kwargs["save"])
            self.assertEqual(render_kwargs["profiles"], ("x", "y"))

            suite.registry.log.assert_called_once()
            log_kwargs = suite.registry.log.call_args.kwargs
            self.assertEqual(log_kwargs["method"], "otf")
            self.assertEqual(log_kwargs["wire"], "WS28144")
            self.assertIsNone(log_kwargs["filepath"])
            self.assertIsNone(log_kwargs["scope_data"])

    def test_run_device_scan_logs_error_and_reraises(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(WireScanSuite, "_build_view", return_value=MagicMock()):
                suite = WireScanSuite(
                    wires=[], outdir=Path(tmp), plotdir=Path(tmp) / "plots"
                )
            suite.registry = MagicMock()
            suite.view = MagicMock()
            device = _FakeDevice()

            def failing_scan(_device, rms_detector=None):
                raise RuntimeError("scan failed")

            with self.assertRaises(RuntimeError):
                suite._run_device_scan(
                    device=device,
                    method="step",
                    scan_fn=failing_scan,
                    rms_detector=None,
                    file_prefix="Step",
                )

            log_kwargs = suite.registry.log.call_args.kwargs
            self.assertEqual(log_kwargs["status"], "error")
            self.assertIn("scan failed", log_kwargs["error"])
            self.assertIsNone(log_kwargs["scope_data"])

    def test_resolve_scope_data_path_picks_recent_otf_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(WireScanSuite, "_build_view", return_value=MagicMock()):
                suite = WireScanSuite(wires=[], outdir=Path(tmp))

            wire = "WS28144"
            wire_dir = Path(tmp) / wire
            wire_dir.mkdir(parents=True)
            older = wire_dir / "WS28144_xy_rq33_20260428_110100_success.csv"
            newer = wire_dir / "WS28144_xy_rq34_20260428_110234_failure.csv"
            older.write_text("old", encoding="utf-8")
            newer.write_text("new", encoding="utf-8")

            with patch("slacwire.suite._base._SCOPE_DATA_DIR", Path(tmp)):
                resolved = suite._resolve_scope_data_path(
                    wire=wire,
                    method="otf",
                    since=datetime.now(),
                )

            self.assertEqual(resolved, newer)

    @patch.object(WireScanSuite, "_make_device")
    @patch.object(WireScanSuite, "_run_device_scan")
    def test_run_single_defaults_to_otf_and_allows_step(
        self, mock_run_device_scan, mock_make_device
    ):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(WireScanSuite, "_build_view", return_value=MagicMock()):
                suite = WireScanSuite(
                    wires=[],
                    outdir=Path(tmp),
                    plotdir=Path(tmp) / "plots",
                )

            mock_make_device.return_value = _FakeDevice(beam_rate=1000)
            suite.run_single("WS28144")
            mock_run_device_scan.assert_called_once()
            self.assertEqual(
                mock_run_device_scan.call_args.kwargs["method"], "otf"
            )

            mock_run_device_scan.reset_mock()
            suite.devices.clear()
            suite.run_single("WS28144", scan_mode="step")
            mock_run_device_scan.assert_called_once()
            self.assertEqual(
                mock_run_device_scan.call_args.kwargs["method"], "step"
            )

    @patch.object(WireScanSuite, "_make_device")
    @patch.object(WireScanSuite, "_run_device_scan")
    def test_run_single_refuses_invalid_speed(
        self, mock_run_device_scan, mock_make_device
    ):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(WireScanSuite, "_build_view", return_value=MagicMock()):
                suite = WireScanSuite(
                    wires=[],
                    outdir=Path(tmp),
                    plotdir=Path(tmp) / "plots",
                )

            device = _FakeDevice()
            device.get_invalid_profiles = lambda: [_invalid_status("x")]
            mock_make_device.return_value = device

            with self.assertRaises(ValueError) as ctx:
                suite.run_single("WS28144")
            self.assertIn(
                "WS28144 X Profile too fast: range too large. "
                "Narrow the range to less than 800 um",
                str(ctx.exception),
            )
            self.assertIn("Narrow the range", str(ctx.exception))
            mock_run_device_scan.assert_not_called()

            # Step scans set their own speed, so the OTF speed check is skipped.
            suite.run_single("WS28144", scan_mode="step")
            mock_run_device_scan.assert_called_once()

    @patch.object(WireScanSuite, "_make_device")
    @patch.object(WireScanSuite, "_run_device_scan")
    def test_run_single_ws02_defaults_to_step_but_honors_explicit_mode(
        self, mock_run_device_scan, mock_make_device
    ):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(WireScanSuite, "_build_view", return_value=MagicMock()):
                suite = WireScanSuite(wires=[], outdir=Path(tmp))

            mock_make_device.return_value = _FakeDevice(beam_rate=1000)
            suite.run_single("WS02")
            self.assertEqual(mock_run_device_scan.call_args.kwargs["method"], "step")
            self.assertEqual(
                mock_run_device_scan.call_args.kwargs["file_prefix"], "Step"
            )

            mock_run_device_scan.reset_mock()
            suite.run_single("WS02", scan_mode="otf")
            self.assertEqual(mock_run_device_scan.call_args.kwargs["method"], "otf")

    @patch.object(WireScanSuite, "_make_device")
    @patch.object(WireScanSuite, "_run_device_scan")
    def test_collect_single_ws02_defaults_to_step(
        self, mock_run_device_scan, mock_make_device
    ):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(WireScanSuite, "_build_view", return_value=MagicMock()):
                suite = WireScanSuite(wires=[], outdir=Path(tmp))

            mock_make_device.return_value = _FakeDevice(beam_rate=1000)
            suite.collect_single("WS02")
            self.assertEqual(
                mock_run_device_scan.call_args.kwargs["method"], "step_collection"
            )

    @patch.object(WireScanSuite, "run_single")
    def test_run_all_resolves_scan_mode_per_wire(self, mock_run_single):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(WireScanSuite, "_build_view", return_value=MagicMock()), \
                    patch.object(WireScanSuite, "_make_device",
                                 side_effect=lambda w: _FakeDevice(name=w)):
                suite = WireScanSuite(wires=["WS01", "WS02"], outdir=Path(tmp))
                suite.run_all(multi_view=False)

            # run_all forwards None so run_single applies each wire's default
            for call in mock_run_single.call_args_list:
                self.assertIsNone(call.kwargs["scan_mode"])

    def test_cli_scan_mode_defaults_to_none(self):
        from slacwire import __main__ as cli

        with patch.object(cli, "cmd_run") as mock_cmd_run, \
                patch.object(cli, "cmd_collect") as mock_cmd_collect, \
                patch.object(cli, "cmd_motion_test") as mock_cmd_motion:
            for argv, mock_cmd in (
                (["run", "--wire", "WS02"], mock_cmd_run),
                (["collect", "WS02"], mock_cmd_collect),
                (["motion-test", "WS02"], mock_cmd_motion),
            ):
                try:
                    cli.main(argv)
                except SystemExit:
                    pass
                self.assertIsNone(mock_cmd.call_args.args[0].scan_mode, argv)

    def test_resolve_scan_mode(self):
        from slacwire._constants import resolve_scan_mode

        self.assertEqual(resolve_scan_mode("WS02"), "step")
        self.assertEqual(resolve_scan_mode("WS02:DL1"), "step")
        self.assertEqual(resolve_scan_mode("WS01"), "otf")
        self.assertEqual(resolve_scan_mode("WS02", "OTF"), "otf")
        with self.assertRaises(ValueError):
            resolve_scan_mode("WS01", "bogus")

    def test_wires_and_devices_sorted_by_z_after_reassignment(self):
        z = {"WS27644": 2.0, "WS28144": 3.0, "WS28444": 4.0, "WS28744": 5.0}

        def make(wire):
            device = _FakeDevice(name=wire)
            device.meta.sum_l_meters = z[wire]
            return device

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(WireScanSuite, "_build_view", return_value=MagicMock()), \
                    patch.object(WireScanSuite, "_make_device", side_effect=make) as mock_make:
                suite = WireScanSuite(wires=["WS28744"], outdir=Path(tmp))
                original = suite.devices["WS28744"]

                suite.wires = ["WS28744", "WS28444", "WS27644", "WS28144"]

                expected = ["WS27644", "WS28144", "WS28444", "WS28744"]
                self.assertEqual(suite.wires, expected)
                self.assertEqual(list(suite.devices), expected)
                self.assertEqual([d.device_name for d in suite.devices.values()], expected)
                self.assertIs(suite.devices["WS28744"], original)
                self.assertEqual(mock_make.call_count, 4)

                suite.set_wires(["WS28144"])
                self.assertEqual(suite.wires, ["WS28144"])
                self.assertEqual(list(suite.devices), ["WS28144"])

    def test_repr_is_compact(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(WireScanSuite, "_build_view", return_value=MagicMock()):
                suite = WireScanSuite(wires=[], outdir=Path(tmp))
            suite.results = {"WS28144": [object(), object()], "WS28444": []}
            self.assertEqual(
                repr(suite),
                "WireScanSuite(beampath='CU_HXR', wires=[], detector=None, "
                "results={'WS28144': 2})",
            )


if __name__ == "__main__":
    unittest.main()
