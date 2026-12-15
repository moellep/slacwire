import argparse
import logging
import traceback
from datetime import datetime
from pathlib import Path

import yaml
from pydm import Display
from PyQt5.QtCore import QThread, pyqtSignal
from qtpy.QtWidgets import QFileDialog, QVBoxLayout, QWidget

from slac_devices.element.reader import create_device
from slacwire._constants import VALID_BEAMPATHS, _BASE_DIR, default_scan_mode
from slacwire.widgets.error_dialog import ErrorDialog
from slacwire.widgets.measurement import MeasurementWidget, extract_measurement_data
from slacwire.widgets.navigation import NavigationWidget
from slacwire.widgets.plots import PlotWidget
from slacwire.widgets.speed_status import (
    PLANES,
    SpeedStatusMonitor,
    build_speed_labels,
)
from slacwire.widgets.text_logger import attach_logger_to_widget
from slacwire.suite import WireScanSuite
from slacwire.suite._preflight import format_invalid_planes


class WireScanSuiteThread(QThread):
    scan_complete = pyqtSignal(str, str, object, dict)
    scan_failed = pyqtSignal(str, str, str)
    scan_aborted = pyqtSignal(str)

    def __init__(
        self,
        suite: WireScanSuite,
        wire_identifier: str,
        beampath: str,
        detector: str,
        jitter_correction: bool = False,
        charge_normalization: bool = False,
        scan_mode: str = "otf",
    ):
        super().__init__()
        self.suite = suite
        self.wire_identifier = wire_identifier
        self.beampath = beampath
        self.detector = detector
        self.jitter_correction = jitter_correction
        self.charge_normalization = charge_normalization
        self.scan_mode = scan_mode

    def run(self):
        try:
            # Extract wire name from identifier (format: "WIRE:AREA")
            wire_name = self.wire_identifier.split(":")[0]

            # Set beampath and detector on suite
            self.suite.beampath = self.beampath
            self.suite.detector = self.detector

            # Use suite's orchestrated run_single() method which handles:
            # - Device creation/caching
            # - Execution of OTF or step scan
            # - Data saving and logging
            self.suite.run_single(
                wire=wire_name,
                scan_mode=self.scan_mode,
                jitter_correction=self.jitter_correction,
                charge_normalization=self.charge_normalization,
            )

            # Retrieve the latest run data and entry from registry
            try:
                data = self.suite.latest_run(wire_name)
            except KeyError:
                # No results were produced
                self.scan_failed.emit(
                    self.wire_identifier,
                    f"No data returned from scan for {wire_name}",
                    "",
                )
                return

            # Find the corresponding entry in run_registry (most recent for this wire)
            entry = None
            for reg_entry in reversed(self.suite.registry.entries):
                if reg_entry.get("wire") == wire_name:
                    entry = reg_entry
                    break

            if entry is None:
                entry = {"wire": wire_name, "timestamp": datetime.now().isoformat()}

            if self.isInterruptionRequested():
                self.scan_aborted.emit(wire_name)
                return

            method = entry.get("method", "unknown")
            self.scan_complete.emit(wire_name, method, data, entry)
        except Exception as exc:
            if self.isInterruptionRequested():
                self.scan_aborted.emit(self.wire_identifier.split(":")[0])
                return
            tb = traceback.format_exc()
            self.scan_failed.emit(self.wire_identifier, str(exc), tb)


class WireScanSuiteGUI(Display):
    dataChanged = pyqtSignal()

    def __init__(self, parent=None, args=None, macros=None):
        self.base_path = Path(__file__).resolve().parent
        super().__init__(parent=parent, args=args, macros=macros)
        yaml_data = self._load_yaml()
        area_to_wires = extract_measurement_data(yaml_data)

        self.nav = NavigationWidget(yaml_data)
        self.measurement = MeasurementWidget(
            area_to_wires,
            create_wire_fn=create_device,
        )
        self.plots = PlotWidget()
        self.measurement.set_fit_control(self.plots.fit_control)

        self.suite = self._build_suite()
        self.current_runs = {}
        self.loaded_results = {}

        self.nav.areaChanged.connect(self.measurement.update_area)
        self.nav.beampathChanged.connect(self._on_beampath_changed)
        self.nav.beampathChanged.connect(self.measurement.set_beampath)
        self.measurement.wireChanged.connect(self.update_parameters)
        self.measurement.wireChanged.connect(self.update_plots)
        self.measurement.detectorChanged.connect(self._on_detector_changed)
        self.measurement.detectorChanged.connect(self.update_plots)
        self.measurement.jitter_checkbox.stateChanged.connect(
            self._on_jitter_toggled
        )
        self.measurement.charge_checkbox.stateChanged.connect(
            self._on_charge_toggled
        )
        self.dataChanged.connect(self.update_plots)
        self.plots.profile_control.profileChanged.connect(
            self.update_profile_plot
        )
        self.plots.fit_control.fitMethodChanged.connect(
            self._on_fit_method_changed
        )

        self._auto_close = False
        self._remote = False
        self._stdin_reader = None
        self.init_ui()
        self._apply_cli_args(args)

    @staticmethod
    def _parse_args(args):
        if not args:
            return argparse.Namespace(
                beampath=None, area=None, wire=None, detector=None,
                auto_start=False, auto_close=False, remote=False,
            )
        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument("--beampath", choices=VALID_BEAMPATHS, default=None)
        parser.add_argument("--area", default=None)
        parser.add_argument("--wire", default=None)
        parser.add_argument("--detector", default=None)
        parser.add_argument("--auto-start", action="store_true", default=False,
                            dest="auto_start",
                            help="Automatically start a scan after the GUI opens")
        parser.add_argument("--auto-close", action="store_true", default=False,
                            dest="auto_close",
                            help="Close the GUI after the scan completes")
        parser.add_argument("--remote", action="store_true", default=False,
                            help="Enable stdin/stdout remote control mode")
        parsed, _ = parser.parse_known_args(args)
        return parsed

    def _resolve_wire_location(self, wire):
        for beampath, areas in self.nav.data.items():
            for area, wires in areas.items():
                wire_names = [w.split(":")[0] for w in wires]
                if wire in wires or wire in wire_names:
                    return beampath, area
        return None, None

    def _resolve_area_location(self, area):
        for beampath, areas in self.nav.data.items():
            if area in areas:
                return beampath
        return None

    def _apply_cli_args(self, args):
        parsed = self._parse_args(args)

        has_nav_args = (parsed.beampath is not None or parsed.area is not None
                        or parsed.wire is not None or parsed.detector is not None)

        if not has_nav_args and not parsed.auto_start and not parsed.remote:
            return

        log = logging.getLogger("wire_scan_logger")

        if parsed.wire is not None and parsed.area is None:
            resolved_bp, resolved_area = self._resolve_wire_location(parsed.wire)
            if resolved_bp is None:
                log.warning("Wire '%s' not found in any beampath/area", parsed.wire)
                return
            if parsed.beampath is None:
                parsed.beampath = resolved_bp
            parsed.area = resolved_area
        elif parsed.area is not None and parsed.beampath is None:
            resolved_bp = self._resolve_area_location(parsed.area)
            if resolved_bp is None:
                log.warning("Area '%s' not found in any beampath", parsed.area)
                return
            parsed.beampath = resolved_bp

        if parsed.beampath is not None:
            self.nav.beampath_combo.setCurrentText(parsed.beampath)
            if self.nav.beampath != parsed.beampath:
                log.warning("Beampath '%s' not available", parsed.beampath)
                return

        if parsed.area is not None:
            self.nav.area_combo.setCurrentText(parsed.area)
            if self.nav.area != parsed.area:
                log.warning("Area '%s' not available for beampath '%s'",
                            parsed.area, self.nav.beampath)
                return

        if parsed.wire is not None:
            self.measurement.wire_combo.setCurrentText(parsed.wire)
            if self.measurement.wire != parsed.wire:
                log.warning("Wire '%s' not available in area '%s'",
                            parsed.wire, self.nav.area)
                return

        if parsed.detector is not None:
            self.measurement.detector_combo.setCurrentText(parsed.detector)
            if self.measurement.detector != parsed.detector:
                log.warning("Detector '%s' not available for wire '%s'",
                            parsed.detector, self.measurement.wire)

        if parsed.auto_close and not parsed.remote:
            self._auto_close = True

        if parsed.remote:
            self._remote = True
            self._start_remote_listener()

        if parsed.auto_start:
            from PyQt5.QtCore import QTimer
            QTimer.singleShot(500, self.start_scan_callback)

    def _load_yaml(self):
        yaml_path = self.base_path / "wire_scan_gui.yaml"
        with open(yaml_path, "r", encoding="utf-8") as stream:
            return yaml.safe_load(stream)

    def _build_suite(self) -> WireScanSuite:
        return WireScanSuite(
            wires=[],
            beampath=self.nav.beampath,
            detector=self.measurement.detector or "PMT29150",
        )

    def ui_filename(self):
        return "wire_scan_gui.ui"

    def ui_filepath(self):
        return str(self.base_path / self.ui_filename())

    def init_ui(self):
        self.ControlsLayout.insertWidget(0, self.nav)
        self.ControlsLayout.insertWidget(1, self.measurement)
        self._set_system_channels()
        self.measurement.set_beampath(self.nav.beampath)
        self.measurement.update_area(self.nav.area)

        self.ui.verticalLayout_4.setStretch(0, 0)
        self.ui.verticalLayout_4.setStretch(1, 1)
        self.ui.verticalLayout_4.setStretch(2, 0)
        self.ui.LeftLayout.setStretch(0, 0)
        self.ui.LeftLayout.setStretch(1, 0)
        self.ui.LeftLayout.setStretch(2, 1)

        self.ui.startButton.clicked.connect(self.start_scan_callback)
        self.ui.startButton.setToolTip(
            "Begin a wire scan for the selected device "
            "(on-the-fly by default; step for wires without OTF support)"
        )
        self.ui.saveDataButton.clicked.connect(self.save_callback)
        self.ui.saveDataButton.setToolTip("Export scan results to an HDF5 file")
        self.ui.loadDataButton.clicked.connect(self.load_callback)
        self.ui.loadDataButton.setToolTip(
            "Import a previously saved scan from file"
        )
        self.ui.logBookButton.clicked.connect(self.logbook_callback)
        self.ui.logBookButton.setToolTip(
            "Post the current profile plot to the e-log"
        )
        self.ui.logBookButton.setStyleSheet(
            self.ui.logBookButton.styleSheet()
            + " QToolTip { background-color: white; color: black; }"
        )
        self.ui.saveConfigButton.clicked.connect(self.save_config_callback)
        self.ui.saveConfigButton.setToolTip(
            "Save current measurement settings for this wire/beampath"
        )
        self.ui.loadConfigButton.clicked.connect(self.load_config_callback)
        self.ui.loadConfigButton.setToolTip(
            "Restore saved measurement settings for this wire/beampath"
        )
        self.ui.exportMatButton.clicked.connect(self.export_mat_callback)
        self.ui.exportMatButton.setToolTip(
            "Export the displayed scan to a MATLAB wirescan_gui .mat file"
        )

        self.ui.helpButton.clicked.connect(self.help_callback)
        self.ui.helpButton.setToolTip("Open the guide to making a wire scan")
        self.ui.helpButton.setEnabled(self._help_path().exists())

        self.ui.ParametersGroupBox.setToolTip(
            "Live EPICS readbacks for the selected wire scanner"
        )
        self.ui.abortButton.clicked.connect(self.abort_scan_callback)
        self.ui.abortButton.setToolTip(
            "Stop the current wire scan in progress"
        )
        self.ui.abortButton.setEnabled(False)

        self.ui.statusUpdate.setReadOnly(True)
        self.ui.statusUpdate.setToolTip("Scan activity log for this session")
        log_dest = self.suite.outdir / f"WireScanLog-{datetime.now():%Y-%m-%d}.txt"
        self.logger = self._build_logger(log_dest)
        self.logger.setLevel(logging.INFO)
        attach_logger_to_widget(self.logger, self.ui.statusUpdate)

        speed_header, speed_labels = build_speed_labels(self.ui.gridLayout)
        self.speed_monitor = SpeedStatusMonitor(
            header=speed_header,
            labels=speed_labels,
            range_fields={
                plane: [
                    getattr(self.ui, f"{plane}_wire_inner"),
                    getattr(self.ui, f"{plane}_wire_outer"),
                ]
                for plane in PLANES
            },
            logger=self.logger,
            parent=self,
        )
        self.speed_monitor.set_wire(self.measurement.active_wire)

        self.plotLayout = QVBoxLayout()
        self.ui.plotFrame.setLayout(self.plotLayout)
        self.plotLayout.addWidget(self.ui.logBookButton)
        self.plotLayout.addWidget(self.plots)

    def _help_path(self) -> Path:
        return self.base_path / "ws_gui.html"

    def help_callback(self):
        # PyDM loads ws_gui.html into self.help_window when launched with
        # `pydm ws_gui.py`; load it ourselves if the display was opened another way.
        if self.help_window is None:
            self.load_help_file(str(self._help_path()))
        # PyDM uses setHtml() with no base URL, so relative <img> paths don't
        # resolve. Point the browser at the package dir and reload once.
        browser = self.help_window.display_content
        if str(self.base_path) not in browser.searchPaths():
            browser.setSearchPaths([str(self.base_path)])
            browser.setHtml(self._help_path().read_text())
        # Open http(s) links (Related Guides) in the system browser instead of
        # navigating the help window away; in-page #anchors still work.
        browser.setOpenExternalLinks(True)
        if self.help_window.width() < 800:  # PyDM opens it at 500x400
            self.help_window.resize(800, 900)
        self.help_window.show()
        self.help_window.raise_()
        self.help_window.activateWindow()

    def closeEvent(self, event):
        if hasattr(self, "speed_monitor"):
            self.speed_monitor.stop()
        super().closeEvent(event)

    def _build_logger(self, log_dest: Path):
        import slac_measurements.logger.file_logger

        logger = logging.getLogger("wire_scan_logger")
        logger.handlers.clear()
        logger.propagate = False
        return slac_measurements.logger.file_logger.custom_logger(
            log_file=str(log_dest), name="wire_scan_logger"
        )

    def _selected_wire_identifier(self) -> str:
        wire = self.measurement.wire
        area = self.measurement.wire_combo.currentData() or self.nav.area
        if ":" in wire:
            return wire
        return f"{wire}:{area}"

    def _on_beampath_changed(self, beampath: str):
        self.suite.beampath = beampath

    def _on_detector_changed(self, detector: str):
        if detector:
            self.suite.detector = detector

    def _on_jitter_toggled(self, state: int):
        wire = self.measurement.wire
        data = self._latest_result_for_wire(wire)
        if data is None or not hasattr(data, "reanalyze"):
            return

        jitter_on = state != 0
        new_data = data.reanalyze(jitter_correction=jitter_on)

        if wire in self.suite.results and self.suite.results[wire]:
            self.suite.results[wire][-1] = new_data
        elif wire in self.loaded_results:
            self.loaded_results[wire] = new_data

        self.dataChanged.emit()

    def _on_charge_toggled(self, state: int):
        wire = self.measurement.wire
        data = self._latest_result_for_wire(wire)
        if data is None or not hasattr(data, "reanalyze"):
            return

        charge_on = state != 0
        new_data = data.reanalyze(charge_normalization=charge_on)

        if wire in self.suite.results and self.suite.results[wire]:
            self.suite.results[wire][-1] = new_data
        elif wire in self.loaded_results:
            self.loaded_results[wire] = new_data

        self.dataChanged.emit()

    def _on_fit_method_changed(self, method: str):
        wire = self.measurement.wire
        data = self._latest_result_for_wire(wire)
        if data is None or not hasattr(data, "reanalyze"):
            return

        new_data = data.reanalyze(fitting_method=method)

        if wire in self.suite.results and self.suite.results[wire]:
            self.suite.results[wire][-1] = new_data
        elif wire in self.loaded_results:
            self.loaded_results[wire] = new_data

        self.dataChanged.emit()

    def save_config_callback(self):
        self.measurement.save_config()
        self.logger.info(
            "Config saved for %s on %s",
            self.measurement.wire,
            self.nav.beampath,
        )

    def load_config_callback(self):
        self.measurement._apply_config()
        self.logger.info(
            "Config loaded for %s on %s",
            self.measurement.wire,
            self.nav.beampath,
        )

    def update_parameters(self):
        if self.measurement.active_wire is None:
            return

        wire = self.measurement.active_wire
        children = self.ui.ParametersGroupBox.findChildren(QWidget)
        for child in children:
            name = child.objectName()
            if name.endswith("Label"):
                continue
            # Widget names are accessor names; the address carries the protocol
            if wire.has_accessor(name):
                child.channel = wire.accessor(name).channel_address

        if hasattr(self, "speed_monitor"):
            self.speed_monitor.set_wire(self.measurement.active_wire)

    def _set_system_channels(self):
        """Point the time of day and mode labels at slac-db's SYSSTATUS device"""
        import slac_devices.element

        d = slac_devices.element.Device("SYSSTATUS")
        self.ui.timeOfDayLabel.channel = d.accessor("time_of_day").channel_address
        self.ui.modeLabel.channel = d.accessor("mode").channel_address

    def _speed_problems(self) -> str:
        """Return a description of active planes with invalid speed, or ''."""
        wire = self.measurement.active_wire
        if wire is None:
            return ""
        try:
            invalid = wire.get_invalid_profiles()
        except Exception as exc:
            return f"Could not check wire speed: {exc}"
        return format_invalid_planes(wire.device_name, invalid) if invalid else ""

    def start_scan_callback(self):
        problems = self._speed_problems()
        if problems:
            self.logger.error("Scan not started, invalid wire speed:\n%s", problems)
            return

        wire_identifier = self._selected_wire_identifier()
        self.ui.startButton.setEnabled(False)
        self.ui.abortButton.setEnabled(True)

        self.suite.beampath = self.nav.beampath
        if self.measurement.detector:
            self.suite.detector = self.measurement.detector
        self.suite.save = True
        self.suite.show = False       # GUI renders plots after thread completes
        self.suite.save_plots = False  # GUI renders plots after thread completes

        scan_mode = default_scan_mode(wire_identifier)
        self.logger.info(
            "Starting %s scan for %s",
            "on-the-fly" if scan_mode == "otf" else "step",
            wire_identifier.split(":")[0],
        )

        self.thread = WireScanSuiteThread(
            suite=self.suite,
            wire_identifier=wire_identifier,
            beampath=self.nav.beampath,
            detector=self.measurement.detector or self.suite.detector,
            jitter_correction=self.measurement.jitter_enabled,
            charge_normalization=self.measurement.charge_normalized,
            scan_mode=scan_mode,
        )
        self.thread.scan_complete.connect(self.on_scan_complete)
        self.thread.scan_failed.connect(self.on_scan_failure)
        self.thread.scan_aborted.connect(self.on_scan_aborted)
        self.thread.finished.connect(self.speed_monitor.resume)
        self.speed_monitor.pause()
        self.thread.start()

    def abort_scan_callback(self):
        wire = self.measurement.active_wire
        if wire is not None:
            wire.abort_scan()
            wire.retract()
        if hasattr(self, "thread") and self.thread.isRunning():
            self.thread.requestInterruption()
        self.ui.abortButton.setEnabled(False)
        self.logger.info("Abort requested for %s", self.measurement.wire)

    def on_scan_aborted(self, wire_name: str):
        self.ui.startButton.setEnabled(True)
        self.ui.abortButton.setEnabled(False)
        self.logger.info("Scan aborted for %s", wire_name)

        if self._remote:
            print(f"ABORTED:{wire_name}", flush=True)
            print("READY", flush=True)

    def on_scan_complete(self, wire_name: str, method: str, data, entry: dict):
        self.ui.startButton.setEnabled(True)
        self.ui.abortButton.setEnabled(False)
        self.current_runs[wire_name] = {
            "method": method,
            "run_id": entry.get("run_id"),
            "timestamp": entry.get("timestamp"),
        }
        self.logger.info(
            "Scan complete for %s using %s (%s)",
            wire_name,
            method,
            entry.get("timestamp"),
        )

        h5_path = entry.get("filepath")
        if h5_path:
            print(f"H5_PATH:{h5_path}", flush=True)

        self.dataChanged.emit()

        if self._remote:
            print("READY", flush=True)
        elif self._auto_close:
            import os
            os._exit(0)

    def on_scan_failure(self, wire_identifier: str, message: str, tb: str):
        self.ui.startButton.setEnabled(False)
        self.ui.abortButton.setEnabled(False)
        wire_name = wire_identifier.split(":")[0]
        self.suite.registry.log(
            method="unknown",
            wire=wire_name,
            beampath=self.suite.beampath,
            status="error",
            error=message,
        )
        self.logger.error(
            "Scan failed for %s: %s",
            wire_identifier,
            message,
        )

        if self._remote:
            safe_msg = message.replace("\n", " ")
            print(f"ERROR:{safe_msg}", flush=True)
            print("READY", flush=True)
            self.ui.startButton.setEnabled(True)
            return

        dialog = ErrorDialog(
            title="Scan Failed",
            text=f"Scan failed for {wire_identifier}",
            message=message,
            tb=tb,
            parent=self,
        )
        dialog.exec_()
        self.ui.startButton.setEnabled(True)

    # ---- Remote control (stdin/stdout protocol) ----

    def _start_remote_listener(self):
        from slacwire.remote import StdinCommandReader

        self._stdin_reader = StdinCommandReader()
        self._stdin_reader.commandReceived.connect(self._handle_remote_command)
        self._stdin_reader.start()
        print("READY", flush=True)

    def _handle_remote_command(self, line: str):
        parts = line.split()
        if not parts:
            return
        cmd = parts[0].upper()

        if cmd == "SCAN":
            if not self.ui.startButton.isEnabled():
                print("BUSY", flush=True)
                return
            if len(parts) < 2:
                print("ERROR:SCAN requires a wire name", flush=True)
                print("READY", flush=True)
                return
            wire = parts[1]
            detector = parts[2] if len(parts) > 2 else None
            if not self._navigate_and_select(wire, detector):
                # _navigate_and_select already printed the ERROR line.
                print("READY", flush=True)
                return
            problems = self._speed_problems()
            if problems:
                self.logger.error("Scan not started, invalid wire speed:\n%s", problems)
                print(f"ERROR:{problems.replace(chr(10), ' ')}", flush=True)
                print("READY", flush=True)
                return
            print(f"SCANNING:{wire}", flush=True)
            self.start_scan_callback()

        elif cmd == "SELECT":
            if len(parts) < 2:
                print("ERROR:SELECT requires a wire name", flush=True)
                return
            wire = parts[1]
            detector = parts[2] if len(parts) > 2 else None
            if self._navigate_and_select(wire, detector):
                print(f"SELECTED:{wire}", flush=True)

        elif cmd == "GET":
            if not self.ui.startButton.isEnabled():
                print("BUSY", flush=True)
                return
            if len(parts) < 2:
                print("ERROR:GET requires a wire name", flush=True)
                print("READY", flush=True)
                return
            wire = parts[1]
            data = self._latest_result_for_wire(wire)
            if data is None:
                print(f"ERROR:No data available for {wire}", flush=True)
            else:
                path = self._save_data_to_file(data, f"Query_{wire}")
                if path:
                    print(f"H5_PATH:{path}", flush=True)
                else:
                    print(f"ERROR:Failed to save data for {wire}", flush=True)
            print("READY", flush=True)

        elif cmd == "STATUS":
            wire = self.measurement.wire or "none"
            scanning = not self.ui.startButton.isEnabled()
            state = "scanning" if scanning else "idle"
            print(f"STATUS:{wire}:{state}", flush=True)

        elif cmd == "QUIT":
            from qtpy.QtWidgets import QApplication
            QApplication.quit()

        else:
            print(f"ERROR:Unknown command '{cmd}'", flush=True)
            print("READY", flush=True)

    def _navigate_and_select(self, wire: str, detector: str = None) -> bool:
        beampath, area = self._resolve_wire_location(wire)
        if beampath is None:
            print(f"ERROR:Wire '{wire}' not found", flush=True)
            return False

        self.nav.beampath_combo.setCurrentText(beampath)
        self.nav.area_combo.setCurrentText(area)
        self.measurement.wire_combo.setCurrentText(wire)

        if detector is not None:
            self.measurement.detector_combo.setCurrentText(detector)
            if self.measurement.detector != detector:
                print(f"ERROR:Detector '{detector}' not available for {wire}", flush=True)
                return False

        return True

    def _latest_result_for_wire(self, wire_name: str):
        # Check if we have results for this wire in the suite
        if wire_name in self.suite.results:
            try:
                return self.suite.latest_run(wire_name)
            except KeyError:
                pass

        # Fall back to loaded results if no suite results
        return self.loaded_results.get(wire_name)

    def save_callback(self):
        wire = self.measurement.wire
        data = self._latest_result_for_wire(wire)
        if data is None:
            self.logger.info("No data for %s to save", wire)
            return

        # Save the data to an HDF5 file
        path = self._save_data_to_file(data, f"Manual_{wire}")
        if path:
            self.logger.info("Data saved to %s", path)
        else:
            self.logger.error("Failed to save data for %s", wire)

    def _save_data_to_file(self, data, filename_prefix: str) -> Path | None:
        """Save measurement data to HDF5 file.

        Args:
            data: The measurement data object to save
            filename_prefix: Prefix for the filename (without timestamp or extension)

        Returns:
            Path to saved file, or None if save failed
        """
        try:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            filepath = self.suite.outdir / f"{filename_prefix}_{timestamp}.h5"
            filepath.parent.mkdir(parents=True, exist_ok=True)
            data.save_to_h5(filepath)
            return filepath
        except Exception as e:
            self.logger.error("Error saving data: %s", str(e))
            return None

    def export_mat_callback(self):
        wire = self.measurement.wire
        data = self._latest_result_for_wire(wire)
        if data is None or not hasattr(data, "to_mat"):
            self.logger.info("No data for %s to export", wire)
            return

        try:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            filepath = self.suite.outdir / f"Export_{wire}_{timestamp}.mat"
            filepath.parent.mkdir(parents=True, exist_ok=True)
            data.to_mat(str(filepath))
        except Exception as e:
            self.logger.error("Failed to export %s to .mat: %s", wire, e)
            return

        self.logger.info(
            "Exported %s to .mat: %s in %s", wire, filepath.name, filepath.parent
        )

    def load_callback(self):
        file_path, _ = QFileDialog.getOpenFileName(
            self,
            "Select a file",
            str(_BASE_DIR),
        )
        if not file_path:
            return

        try:
            result = self.suite.load_scan(file_path)
        except Exception as exc:
            self.logger.info("Failed to load data: %s", exc)
            return

        wire_name = getattr(
            getattr(result, "metadata", None),
            "wire_name",
            self.measurement.wire,
        )
        self.loaded_results[wire_name] = result
        self._navigate_to_wire(wire_name)
        self.logger.info("Successfully loaded data for %s", wire_name)
        self.dataChanged.emit()

    def _navigate_to_wire(self, wire_name: str):
        for beampath, areas in self.nav.data.items():
            for area, wires in areas.items():
                if wire_name in wires:
                    self.nav.beampath_combo.setCurrentText(beampath)
                    self.nav.area_combo.setCurrentText(area)
                    self.measurement.wire_combo.setCurrentText(wire_name)
                    return

    def logbook_callback(self):
        wire = self.measurement.wire
        detector = self.measurement.detector
        profile = self.plots.profile_control.profile

        title = f"{wire} Scan v. {detector} - {profile} Profile"
        body = f"Wire scan for {wire} using {detector} with {profile} profile."

        image_path = self.suite.plotdir / "profile_plot.png"
        self.suite.view.save_fig_to_path(self.plots.profile_plot.figure, image_path)

        try:
            self.suite.post_to_logbook(
                title=title,
                body=body,
                attachment=str(image_path),
            )
        except Exception as e:
            self.logger.error("Failed to post to logbook: %s", e)
            return

        self.logger.info("%s %s posted to logbook", wire, profile)

    def update_trajectory_plot(self):
        wire = self.measurement.wire
        detector = self.measurement.detector
        trajectory_plot = self.plots.trajectory_plot
        data = self._latest_result_for_wire(wire)
        if data is None:
            return
        self.suite.view.draw_trajectory(trajectory_plot.figure, data, wire, detector)
        trajectory_plot.draw()

    def update_profile_plot(self):
        wire = self.measurement.wire
        detector = self.measurement.detector
        profile_plot = self.plots.profile_plot
        data = self._latest_result_for_wire(wire)
        if data is None:
            return

        profile = self.plots.profile_control.profile.lower()
        if not profile or profile not in data.profiles:
            profile_plot.figure.clf()
            ax = profile_plot.figure.add_subplot(1, 1, 1)
            ax.text(
                0.5, 0.5, "Profile not measured",
                transform=ax.transAxes, ha="center", va="center",
                fontsize=14, color="gray",
            )
            ax.set_axis_off()
            profile_plot.draw()
            return
        self.suite.view.draw_profile(profile_plot.figure, data, wire, detector, profile)
        profile_plot.draw()

    def update_plots(self):
        if self._latest_result_for_wire(self.measurement.wire) is not None:
            self.update_trajectory_plot()
            self.update_profile_plot()
        else:
            self.suite.view.clear_figure(self.plots.trajectory_plot.figure)
            self.suite.view.clear_figure(self.plots.profile_plot.figure)
            self.plots.trajectory_plot.draw()
            self.plots.profile_plot.draw()
