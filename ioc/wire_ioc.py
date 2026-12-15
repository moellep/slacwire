#!/usr/bin/env python
"""Soft IOC that mimics what slacwire needs to run an OTF or step wire scan.

Serves one wire (--wire, default WS28144; pvlist-<WIRE>.json lists its PVs).
Serves, under the real PV names:
  * WIRE:<area>:<unit>:* the wire's control PVs (state machine below)
  * EDEF:SYS0:<1-11>:*   EDEF reservation, config, start, count, free
  * IOC:IN20:EV01:EDEF*  EDEF reserve request / available count
  * PNBN:SYS0:<1-140>:*  mask names / bit positions (read by EDEF config)
  * <pv>HST<1-11>        waveform buffers: wire POSN, PMT QDCRAW, LBLM FAST, BPM X/Y/TMIT,
                         charge toroid TMIT
  * IOC:BSY0:MP01:BYKIK_RATE, BYKIKS_RATE  BYKIK kicker rates (--bykik-rate, caput)

BYKIK: shots are 120 Hz. For a wire in LTUH (BYKIK) or LTUS (BYKIKS), only
every (120 / rate)th shot gets past the BSY; the rest read as no beam (PMT and
LBLM at their median, BPM X/Y/TMIT 0). An EDEF records every shot, or, when its
INCLUSION words set a RATE_MPS_*_<n>HZ bit, only every (120 / n)th shot. The wire
sweeps at its 120 Hz pace however fast the EDEF records, so a buffer sized for
the wrong rate ends before or after the sweep does.

Step scans: a put to MOTR ramps MOTR.RBV to it at MOTR.VELO (times --speed). A
buffer started without STARTSCAN records the live MOTR.RBV, and each PMT/LBLM
sample is the source file's signal at that position, so the profile is the one
the wire actually passed through.

Data sources, in order of authority:
  * waveforms (wire POSN, PMT QDCRAW, 16 BPM X/Y) replay a real scan file
    (--h5); TMIT is synthesized so TMITLOSS reproduces the file's TMITLOSS,
    and charge toroid TMIT follows the BPMs' shot-to-shot charge.
    When --wire is not the file's wire, every PMT and LBLM replays the file's
    default detector.
  * static PV values come from a JSON file (--values) of the form
    {"static": {"<pv>": <value>, ...}} if given, else the defaults below
The EPICS archiver does not store the *HST* or EDEF PVs, so those can't come
from archived data.

The PVs are served over Channel Access, PV Access, or both (--protocol; default
both, sharing one state). Servers bind to 127.0.0.1 only. Point clients at them
with:

    export EPICS_CA_ADDR_LIST=127.0.0.1 EPICS_CA_AUTO_ADDR_LIST=NO
    export EPICS_PVA_ADDR_LIST=127.0.0.1 EPICS_PVA_AUTO_ADDR_LIST=NO

Set EPICS_CA_SERVER_PORT to move CA off 5064, EPICS_PVAS_SERVER_PORT to move
PVA off 5075.

Faults (--fault NAME) recreate failures slacwire is written to handle:
  dead-detector   default detector's PMT buffer is all zeros (degenerate fit)
  edef-stall      EDEF CNT freezes at 60% and CTRL stays 1 (acquisition timeout)
  no-beam         BEAMRATE is 0 (preflight refuses: NO_BEAM)
  no-edef         every EDEF slot is held by another user (ReservationError)
  not-homed       wire never reports homed/on (OTF init retries, then fails)
  short-buffer    every HST buffer comes back 90% long (BufferSizeError)
  speed-too-fast  X scan speed above the wire's maximum (preflight refuses)
  stall-midscan   wire sweeps to the middle, then freezes; retract is ignored
  stuck-wire      wire never moves (flat position buffer); retract is ignored

Assumptions not confirmed against the real IOC (marked ASSUMED in code):
  * the wire starts moving when the EDEF is started (CTRL=1) after STARTSCAN
  * SCANSTAT is -1 idle (as archived) and 1 while scanning
  * the lowest free EDEF slot is assigned, like the real reservation
  * the source file was taken with SCANPULSES=350, so a sweep lasts
    len(file) * SCANPULSES / 350 shots
  * RATE_MPS_* shots line up with the shots BYKIK lets through
  * a step move starts at MOTR.VELO with no acceleration ramp
"""
import argparse
import asyncio
import functools
import json
import pathlib
import sys
import time

import h5py
import numpy as np

import ioc_ca
import ioc_server

_BEAMCODE_DEFAULT = 2
# Choices of the real IOC:BSY0:MP01:BYKIK*_RATE enum that slac_timing.masks maps.
_BYKIK_RATES = ("0 Hz", "1 Hz", "10 Hz", "30 Hz", "60 Hz", "120 Hz")
# Areas downstream of each kicker, as in slac_timing.masks.
_BYKIK_PVS = {
    "LTUH": "IOC:BSY0:MP01:BYKIK_RATE",
    "LTUS": "IOC:BSY0:MP01:BYKIKS_RATE",
}
_EDEF_SYSTEM = "IOC:IN20:EV01"
_FAULTS = (
    "dead-detector",
    "edef-stall",
    "no-beam",
    "no-edef",
    "not-homed",
    "short-buffer",
    "speed-too-fast",
    "stall-midscan",
    "stuck-wire",
)
_FAULT_WIRE = {
    "no-beam": {"beam_rate": 0.0},
    "not-homed": {"homed": 0, "on_status": 0},
    "speed-too-fast": {"x_speed_calc": 1e6},
}
_HERE = pathlib.Path(__file__).parent
_INT_ROLES = frozenset(
    (
        "abort_scan",
        "enabled",
        "homed",
        "initialize",
        "initialize_status",
        "on_status",
        "retract",
        "scan_pulses",
        "scan_status",
        "start_scan",
        "timeout",
        "torque_enable",
        "u_wire_inner",
        "u_wire_outer",
        "use_u_wire",
        "use_x_wire",
        "use_y_wire",
        "x_wire_inner",
        "x_wire_outer",
        "y_wire_inner",
        "y_wire_outer",
    )
)
_MAXN = 4000
_NPNBN = 140
_RATE_MASKS = ("01HZ", "10HZ", "30HZ", "60HZ")
_NSLOTS = 11
_PARKED = 4574.0
_RATE_HZ = 120.0
_SRC_SCAN_PULSES = 350  # ASSUMED: SCANPULSES of the --h5 source scan
_STUCK_FAULTS = ("stall-midscan", "stuck-wire")
_TICK_S = 0.05
_TMIT_BASE = 1e9
_USER = "slacwire-sim"
_WIRE = "WS28144"


class Sim:
    """All PV definitions and behavior; ``bind`` connects it to an ``ioc_server.Server``."""

    def __init__(
        self,
        h5_path,
        values_path,
        busy_slots,
        speed,
        fault=None,
        wire=_WIRE,
        bykik_rate=_BYKIK_RATES[-1],
    ):
        self._pl = json.loads((_HERE / f"pvlist-{wire}.json").read_text())
        self._bykik_init = bykik_rate
        self._rate_bits = {}
        self._wire = self._pl["wire_control_name"]
        self._speed = speed
        self._static = _load_static(values_path)
        self._src = _load_h5(h5_path)
        self._armed = False
        self._parked = _PARKED
        self._tasks = {}
        self._server = None
        self._fault = None
        self._fault_init = fault or ""
        self._busy = busy_slots
        self._fault_pvs = []
        self._fault_slots = []
        self.specs = {}
        self._add_wire()
        self._add_edef()
        self._add_pnbn()
        self._add_sim()
        self._add_sioc()
        self._add_buffers()

    def bind(self, server):
        self._server = server

    async def clock(self):
        """Tick SIOC:SYS0:AL00:TOD once a second, like the real time-of-day PV."""
        while True:
            await asyncio.sleep(1)
            await self._set("SIOC:SYS0:AL00:TOD", _tod())

    async def set_fault(self, name):
        """Switch fault mode; return the fault now active ('' for none)."""
        name = "" if name in (None, "none") else str(name)
        if name and name not in _FAULTS:
            sys.stdout.write(f"unknown fault {name!r}; valid: {', '.join(_FAULTS)}\n")
            return self._fault or ""
        await self._clear_fault()
        self._fault = name or None
        if name:
            await self._apply_fault(name)
        sys.stdout.write(f"FAULT MODE: {name or 'off'}\n")
        return name

    async def _acquire(self, n):
        p = f"EDEF:SYS0:{n}"
        meas = int(self._val(f"{p}:MEASCNT"))
        if meas > _MAXN:
            raise ValueError(f"MEASCNT={meas} exceeds waveform limit {_MAXN}")
        scanning = self._armed
        record_hz = self._record_hz(n)
        beam_hz = self._beam_hz()
        rbv = f"{self._wire}:MOTR.RBV"
        # 120 Hz shot that each sample records.
        shots = (np.arange(meas) * (_RATE_HZ / record_hz)).astype(int)
        beam = _has_beam(shots, beam_hz)
        msg = f"slot {n}: recording {meas} points at {record_hz:g} Hz ({beam_hz:g} Hz of beam at the wire)"
        if scanning:
            # OTF: replay the source sweep; past its end the wire sits at its last position.
            n_shots = self._sweep_shots()
            sweep = self._waveforms(n_shots)
            pos = sweep[f"{self._wire}:POSN"]
            sys.stdout.write(f"{msg} over a {n_shots}-shot sweep\n")
        else:
            # Step (or idle): record wherever the wire is.
            posn = np.empty(meas)
            last = float(self._val(rbv))
            sys.stdout.write(f"{msg} at the live wire position\n")
        await self._set(f"{p}:CNTMAX", meas)
        await self._set(f"{p}:CNT", 0)
        if scanning:
            await self._set(f"{self._wire}:SCANSTAT", 1)  # ASSUMED
        t0 = time.monotonic()
        i = 0
        limit = int(meas * 0.6) if self._fault == "edef-stall" else meas
        while i < limit:
            await asyncio.sleep(_TICK_S)
            t = (time.monotonic() - t0) * self._speed
            j = min(limit, int(t * record_hz))
            if scanning:
                k = min(int(t * _RATE_HZ), n_shots - 1)
                await self._set(rbv, float(pos[k]))
            elif j > i:
                x = float(self._val(rbv))
                posn[i:j] = np.linspace(last, x, j - i + 1)[1:]
                last = x
            i = j
            await self._set(f"{p}:CNT", i)
        if limit < meas and self._fault == "edef-stall":
            sys.stdout.write(f"slot {n}: FAULT edef-stall at {i} of {meas}\n")
            return
        if scanning:
            data = _record(sweep, np.minimum(shots, n_shots - 1), beam)
        else:
            data = _record(self._at_positions(posn), np.arange(meas), beam)
        for pv, a in data.items():
            if self._fault == "short-buffer":
                a = a[: int(len(a) * 0.9)]
            await self._set(f"{pv}HST{n}", a)
        await self._set(f"{p}:CNT", meas)
        await self._set(f"{p}:CTRL", 0)
        if scanning:
            await self._set(f"{self._wire}:SCANSTAT", -1)
            self._armed = False
        sys.stdout.write(f"slot {n}: acquired {meas} points, scanning={scanning}\n")
        if scanning and shots[-1] < n_shots - 1:
            sys.stdout.write(
                f"slot {n}: buffer ended at shot {shots[-1]} of the"
                f" {n_shots}-shot sweep; the rest of the sweep was not recorded\n"
            )
        if not beam.all():
            sys.stdout.write(
                f"slot {n}: {int((~beam).sum())} of {meas} points had no beam"
                " (kicked by BYKIK)\n"
            )

    def _add(self, name, value, put=None, **kw):
        self.specs[name] = ioc_server.PvSpec(value, put, **kw)

    def _add_buffers(self):
        for n in range(1, _NSLOTS + 1):
            for pv in self._buffer_pvs():
                self._add(f"{pv}HST{n}", np.zeros(1), max_length=_MAXN)

    def _add_edef(self):
        self._add(f"{_EDEF_SYSTEM}:EDEFNAME", "", self._on_reserve)
        self._add(f"{_EDEF_SYSTEM}:EDEFAVAIL", _NSLOTS - len(self._busy))
        for n in range(1, _NSLOTS + 1):
            p = f"EDEF:SYS0:{n}"
            name = f"Other User {n}" if n in self._busy else ""
            self._add(f"{p}:NAME", name)
            self._add(f"{p}:USERNAME", "other" if n in self._busy else "")
            self._add(f"{p}:AVGCNT", 1)
            self._add(f"{p}:MEASCNT", 0, self._slot_put(n, self._on_meascnt))
            self._add(f"{p}:BEAMCODE", _BEAMCODE_DEFAULT)
            self._add(f"{p}:CNT", 0)
            self._add(f"{p}:CNTMAX", 0)
            self._add(f"{p}:CTRL", 0, self._slot_put(n, self._on_ctrl))
            self._add(f"{p}:FREE", 0, self._slot_put(n, self._on_free))
            for m in range(1, 6):
                self._add(f"{p}:INCLUSION{m}", 0)
                self._add(f"{p}:EXCLUSION{m}", 0)

    def _add_pnbn(self):
        # POSIT: slac_timing.masks asks for these names; EDEF config maps a
        # bit position b to word b // 32, which must be in 1..5, so b >= 32.
        names = ["pockcel_perm"] + [
            f"RATE_MPS_{p}_{r}" for p in ("HXR", "SXR") for r in _RATE_MASKS
        ]
        for i in range(1, _NPNBN + 1):
            n = names[i - 1] if i <= len(names) else f"MASK{i}"
            self._add(f"PNBN:SYS0:{i}:NAME", n)
            self._add(f"PNBN:SYS0:{i}:BITP", 31 + i)
            if n.startswith("RATE_MPS_"):
                self._rate_bits[n] = (31 + i, float(n[-4:-2]))
        for pv in _BYKIK_PVS.values():
            self._add(
                pv,
                self._bykik_init,
                self._slot_put(pv, self._on_bykik),
                choices=_BYKIK_RATES,
            )

    def _add_sim(self):
        # Write a fault name (see module docstring) to switch fault mode; "" or "none" clears it.
        self._add("SIM:FAULT", self._fault_init, self._on_fault)

    def _add_sioc(self):
        # GUI header labels. MODE is a stringin ("Network Environment"); production
        # reads PRODUCTION (checked 2026-12-12).
        self._add("SIOC:SYS0:AL00:TOD", _tod())
        self._add("SIOC:SYS0:AL00:MODE", "PRODUCTION")

    def _add_wire(self):
        r = self._src["ranges"]
        d = {
            "abort_scan": 0,
            "beam_rate": _RATE_HZ,
            "enabled": 1,
            "homed": 1,
            "initialize": 0,
            "initialize_status": 1,
            "install_angle": -45.0,
            "motor": _PARKED,
            "motor_rbv": _PARKED,
            "mps_speed": 0.01,
            "on_status": 1,
            "retract": 0,
            "scan_pulses": 350,
            "scan_status": -1,
            "speed": 300.0,
            "speed_max": 5000.0,
            "speed_min": 10.0,
            "start_scan": 0,
            "temperature": 30.0,
            "timeout": 0,
            "torque_enable": 1,
            "use_u_wire": 1,
            "use_x_wire": 1,
            "use_y_wire": 1,
        }
        for k in "xyu":
            lo, hi = r[f"{k}_start"], r[f"{k}_end"]
            d[f"{k}_wire_inner"] = float(lo)
            d[f"{k}_wire_outer"] = float(hi)
            d[f"{k}_size"] = 0.0
            d[f"{k}_speed_calc"] = (hi - lo) * _RATE_HZ / d["scan_pulses"]
        self._parked = float(self._static.get(f"{self._wire}:MOTR.RBV", _PARKED))
        h = {
            "abort_scan": self._on_stop,
            "initialize": self._on_init,
            "motor": self._on_motor,
            "retract": self._on_retract,
            "start_scan": self._on_start_scan,
        }
        for role, pv in self._pl["wire_pvs"].items():
            v = self._static.get(pv, d.get(role, 0.0))
            if role in _INT_ROLES:
                v = int(v)
            else:
                v = float(v)
            self._add(pv, v, h.get(role))

    async def _apply_fault(self, name):
        for role, v in _FAULT_WIRE.get(name, {}).items():
            pv = self._pl["wire_pvs"][role]
            await self._set(pv, int(v) if role in _INT_ROLES else float(v))
            self._fault_pvs.append(pv)
        if name == "no-edef":
            for n in range(1, _NSLOTS + 1):
                if not self._val(f"EDEF:SYS0:{n}:NAME"):
                    await self._set(f"EDEF:SYS0:{n}:NAME", f"Other User {n}")
                    await self._set(f"EDEF:SYS0:{n}:USERNAME", "other")
                    self._fault_slots.append(n)
            await self._set_avail()

    def _at_positions(self, posn):
        """Per-sample waveforms for a wire that was at ``posn``: PMT/LBLM signals
        are the source file's at that position, other buffers replay the file."""
        src = self._waveforms(len(self._src["posn"]))
        order = np.argsort(self._src["posn"])
        xp = np.asarray(self._src["posn"], dtype=float)[order]
        shots = np.arange(len(posn)) % len(xp)
        z = {}
        for pv, a in src.items():
            if pv.endswith((":QDCRAW", ":FAST")):
                z[pv] = np.interp(posn, xp, a[order])
            else:
                z[pv] = a[shots]
        z[f"{self._wire}:POSN"] = posn
        return z

    def _beam_hz(self):
        """Rate (Hz) of shots that reach the wire: the BYKIK rate downstream of BYKIK."""
        pv = _BYKIK_PVS.get(self._pl.get("area"))
        if pv is None:
            return _RATE_HZ
        return float(str(self._val(pv)).split()[0])

    def _buffer_pvs(self):
        r = [f"{self._wire}:POSN"]
        r += [f"{c}:QDCRAW" for c in self._pl["pmts"].values()]
        r += [f"{c}:FAST" for c in self._pl.get("lblms", {}).values()]
        for b in self._pl["bpms"].values():
            r += [f"{b['control_name']}:{s}" for s in ("X", "Y")]
        r += [f"{c}:TMIT" for c in self._pl["tmit_bpms"]]
        r += [f"{c}:TMIT" for c in self._pl.get("toroids", {}).values()]
        return r

    def _cancel(self, key):
        t = self._tasks.pop(key, None)
        if t:
            t.cancel()

    async def _clear_fault(self):
        for pv in self._fault_pvs:
            await self._set(pv, self.specs[pv].value)
        self._fault_pvs = []
        for n in self._fault_slots:
            if self._val(f"EDEF:SYS0:{n}:NAME") == f"Other User {n}":
                await self._set(f"EDEF:SYS0:{n}:NAME", "")
                await self._set(f"EDEF:SYS0:{n}:USERNAME", "")
        self._fault_slots = []
        await self._set_avail()

    async def _move(self, target):
        """Ramp MOTR.RBV to ``target`` at MOTR.VELO; stall-midscan stops halfway.

        Writes MOTR.RBV every _TICK_S along the ramp, so clients that read or
        monitor it (the arrival wait, the GUI's readback) see the wire travel as
        a real motor's would. Used for MOTR puts (step scans); an OTF sweep sets
        MOTR.RBV from the recording in _acquire().
        """
        rbv = f"{self._wire}:MOTR.RBV"
        x0 = float(self._val(rbv))
        if self._fault == "stall-midscan":
            target = (x0 + target) / 2
        d = target - x0
        velo = abs(float(self._val(self._pl["wire_pvs"]["speed"])))
        if d == 0 or velo == 0:
            return
        dur = abs(d) / (velo * self._speed)
        sys.stdout.write(f"move {x0:g} -> {target:g} at {velo:g} um/s ({dur:.1f} s)\n")
        t0 = time.monotonic()
        f = 0.0
        while f < 1:
            await asyncio.sleep(_TICK_S)
            f = min(1.0, (time.monotonic() - t0) / dur)
            await self._set(rbv, x0 + d * f)

    async def _on_bykik(self, pv, value):
        # caproto (CA) stores an unknown enum string, unlike the real IOC; refuse it.
        if value not in _BYKIK_RATES:
            raise ValueError(f"{pv}: {value!r} is not one of {_BYKIK_RATES}")
        sys.stdout.write(f"{pv}: {value}\n")

    async def _on_ctrl(self, n, value):
        t = self._tasks.pop(n, None)
        if t:
            t.cancel()
        if int(value) == 1:
            self._tasks[n] = asyncio.create_task(self._acquire(n))

    async def _on_fault(self, value):
        return await self.set_fault(str(value))

    async def _on_free(self, n, value):
        if int(value) != 1:
            return
        await self._on_ctrl(n, 0)
        p = f"EDEF:SYS0:{n}"
        for s in ("NAME", "USERNAME"):
            await self._set(f"{p}:{s}", "")
        await self._set(f"{p}:CNT", 0)
        await self._set_avail()
        sys.stdout.write(f"slot {n}: freed\n")

    async def _on_init(self, value):
        await self._set(f"{self._wire}:MOTR_INIT_STS", 1)

    async def _on_meascnt(self, n, value):
        await self._set(f"EDEF:SYS0:{n}:CNTMAX", int(value))

    async def _on_motor(self, value):
        """Start a move of the wire to ``value`` at MOTR.VELO."""
        self._cancel("move")
        if self._fault == "stuck-wire":
            sys.stdout.write(f"move to {float(value):g} ignored: FAULT wire is stuck\n")
            return
        self._tasks["move"] = asyncio.create_task(self._move(float(value)))

    async def _on_reserve(self, value):
        value = str(value)
        if not value:
            return
        for n in range(1, _NSLOTS + 1):
            if self._val(f"EDEF:SYS0:{n}:NAME") == value:
                return
        for n in range(1, _NSLOTS + 1):
            if not self._val(f"EDEF:SYS0:{n}:NAME"):
                await self._set(f"EDEF:SYS0:{n}:NAME", value)
                await self._set_avail()
                sys.stdout.write(f"slot {n}: reserved as {value!r}\n")
                return
        sys.stdout.write("reserve request failed: no free slot\n")

    async def _on_retract(self, value):
        """Move the wire back to its parked position (ASSUMED: ~1 s ramp)."""
        if int(value) != 1:
            return
        if self._fault in _STUCK_FAULTS:
            sys.stdout.write("retract ignored: FAULT wire is stuck\n")
            return
        self._cancel("move")
        self._cancel("retract")
        self._tasks["retract"] = asyncio.create_task(self._retract())
        sys.stdout.write("retract\n")

    async def _on_start_scan(self, value):
        if int(value) == 1:
            self._armed = True
            sys.stdout.write("wire armed\n")

    async def _on_stop(self, value):
        if int(value) == 1:
            self._cancel("move")
            for n in [n for n in self._tasks if isinstance(n, int)]:
                await self._on_ctrl(n, 0)
                await self._set(f"EDEF:SYS0:{n}:CTRL", 0)
            self._armed = False
            await self._set(f"{self._wire}:SCANSTAT", -1)
            sys.stdout.write("abort\n")

    def _record_hz(self, n):
        """Rate (Hz) EDEF slot n records at: the lowest RATE_MPS_* bit in its INCLUSION words."""
        r = _RATE_HZ
        for b, hz in self._rate_bits.values():
            w, bit = divmod(b, 32)
            if int(self._val(f"EDEF:SYS0:{n}:INCLUSION{w}")) & (1 << bit):
                r = min(r, hz)
        return r

    async def _retract(self):
        rbv = f"{self._wire}:MOTR.RBV"
        x0 = float(self._val(rbv))
        for i in range(1, 11):
            await asyncio.sleep(0.1)
            await self._set(rbv, x0 + (self._parked - x0) * i / 10)
        await self._set(f"{self._wire}:MOTR", self._parked)

    async def _set(self, name, value):
        await self._server.set(name, value)

    async def _set_avail(self):
        z = sum(
            1
            for n in range(1, _NSLOTS + 1)
            if not self._val(f"EDEF:SYS0:{n}:NAME")
        )
        await self._set(f"{_EDEF_SYSTEM}:EDEFAVAIL", z)

    def _slot_put(self, n, handler):
        async def f(value):
            await handler(n, value)

        return f

    def _sweep_shots(self):
        """Length of the OTF sweep in 120 Hz shots, paced by SCANPULSES.

        The beam pulses that go by while the wire crosses its range, not the
        buffer length: the buffer records MEASCNT points at the EDEF's rate
        (_record_hz()), sampling the sweep at those shots.
        """
        pulses = int(self._val(self._pl["wire_pvs"]["scan_pulses"]))
        return max(1, round(len(self._src["posn"]) * pulses / _SRC_SCAN_PULSES))

    def _val(self, name):
        return self._server.get(name)

    def _waveforms(self, n):
        """Return {pv_without_HST: array(n)} for every buffer PV."""
        s = self._src
        z = {f"{self._wire}:POSN": _fit(s["posn"], n)}
        same = s["wire"] == self._pl["wire"]

        def _detector(k):
            return s["pmt"][k] if same and k in s["pmt"] else s["pmt"][s["default"]]

        for k, c in self._pl["pmts"].items():
            z[f"{c}:QDCRAW"] = _fit(_detector(k), n)
        for k, c in self._pl.get("lblms", {}).items():
            z[f"{c}:FAST"] = _fit(_detector(k), n)
        rng = np.random.default_rng(1)
        loss = _fit(s["tmitloss"], n)
        common = 1 + 0.002 * rng.standard_normal(n)
        down = set(self._pl["tmitloss"]["downstream"])
        for c, k in self._pl["tmit_bpms"].items():
            base = self._static.get(f"{c}:TMIT1H", _TMIT_BASE) or _TMIT_BASE
            t = base * common * (1 + 0.0005 * rng.standard_normal(n))
            if k in down:
                t = t * (1 - loss / 100.0)
            z[f"{c}:TMIT"] = t
        # Charge toroids see the same bunch charge as the BPMs
        for c in self._pl.get("toroids", {}).values():
            base = self._static.get(f"{c}:TMIT1H", _TMIT_BASE) or _TMIT_BASE
            z[f"{c}:TMIT"] = base * common * (1 + 0.0005 * rng.standard_normal(n))
        for k, b in self._pl["bpms"].items():
            c = b["control_name"]
            for ax in ("x", "y"):
                if k in s["bpm"]:
                    z[f"{c}:{ax.upper()}"] = _fit(s["bpm"][k][ax], n)
                else:
                    b0 = self._static.get(f"{c}:{ax.upper()}1H", 0.0) or 0.0
                    z[f"{c}:{ax.upper()}"] = b0 + 0.005 * rng.standard_normal(n)
        return self._with_fault(z, n)

    def _with_fault(self, z, n):
        """Corrupt the waveforms according to the selected fault."""
        w = f"{self._wire}:POSN"
        if self._fault == "dead-detector":
            d = self._pl["default_detector"].split(":")[0]
            z[f"{self._pl['pmts'][d]}:QDCRAW"] = np.zeros(n)
        elif self._fault == "stall-midscan":
            z[w] = z[w].copy()
            z[w][n // 2 :] = z[w][n // 2 - 1]
        elif self._fault == "stuck-wire":
            z[w] = np.full(n, float(self._val(f"{self._wire}:MOTR.RBV")))
        return z


def main():
    a = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    a.add_argument(
        "--h5",
        required=True,
        help="a real WS28144 OTF scan file (.h5) whose waveforms are replayed",
    )
    a.add_argument(
        "--values",
        default=str(_HERE / "archiver-values.json"),
        help="optional JSON of static PV values (default: archiver-values.json here)",
    )
    a.add_argument("--busy", default="1,2,3,4", help="EDEF slots held by 'other users'")
    a.add_argument(
        "--wire",
        default=_WIRE,
        help=f"wire to serve, from pvlist-<WIRE>.json (default {_WIRE})",
    )
    a.add_argument(
        "--bykik-rate",
        choices=_BYKIK_RATES,
        default=_BYKIK_RATES[-1],
        help="initial BYKIK and BYKIKS rate; affects LTUH/LTUS wires only",
    )
    a.add_argument(
        "--protocol",
        choices=("both", "ca", "pva"),
        default="both",
        help="serve over Channel Access, PV Access, or both with shared state (default both)",
    )
    a.add_argument("--speed", type=float, default=1.0, help="run scans this much faster")
    a.add_argument(
        "--fault",
        choices=_FAULTS,
        help="recreate a failure; see the module docstring for what each does",
    )
    args = a.parse_args()
    busy = {int(x) for x in args.busy.split(",") if x}
    sim = Sim(
        args.h5,
        args.values,
        busy,
        args.speed,
        args.fault,
        wire=args.wire,
        bykik_rate=args.bykik_rate,
    )
    asyncio.run(_serve(sim, _server_factory(args.protocol), args.fault))


def _fit(a, n):
    """Resample array ``a`` to n points."""
    a = np.asarray(a, dtype=float)
    if len(a) == n:
        return a
    return np.interp(np.linspace(0, len(a) - 1, n), np.arange(len(a)), a)


def _has_beam(shots, beam_hz):
    """Which 120 Hz shots get past BYKIK when it lets beam_hz through."""
    if beam_hz >= _RATE_HZ:
        return np.ones(len(shots), dtype=bool)
    if beam_hz <= 0:
        return np.zeros(len(shots), dtype=bool)
    return shots % round(_RATE_HZ / beam_hz) == 0


def _load_h5(path):
    with h5py.File(path, "r") as h:
        rd = h["collection_result/raw_data"]
        m = h["collection_result/metadata"].attrs
        r = h["collection_result/metadata/scan_ranges"].attrs
        w = str(m["wire_name"])
        return {
            "wire": w,
            "default": str(m["default_detector"]),
            "posn": rd[w][()],
            "tmitloss": rd["TMITLOSS"][()],
            "pmt": {k: rd[k][()] for k in rd if k.startswith("PMT")},
            "bpm": {
                k: {"x": rd[k]["x"][()], "y": rd[k]["y"][()]}
                for k in rd
                if k.startswith("BPM")
            },
            "ranges": {k: float(v) for k, v in r.items()},
        }


def _load_static(path):
    p = pathlib.Path(path)
    if not p.exists():
        sys.stdout.write(f"no {p}; using built-in defaults\n")
        return {}
    z = json.loads(p.read_text())["static"]
    sys.stdout.write(f"{p}: {len(z)} static values\n")
    return z


def _record(sweep, shots, beam):
    """Sample per-shot sweep waveforms at ``shots``; shots without beam read no signal."""
    z = {}
    for pv, a in sweep.items():
        v = a[shots]
        if not pv.endswith(":POSN"):
            off = np.median(a) if pv.endswith((":QDCRAW", ":FAST")) else 0.0
            v = np.where(beam, v, off)
        z[pv] = v
    return z


async def _serve(sim, make_server, fault):
    # Build the server inside the event loop: caproto and p4p bind to it.
    server = make_server(sim.specs)
    sim.bind(server)
    if fault:
        await sim.set_fault(fault)
    clock = asyncio.create_task(sim.clock())
    try:
        await server.run()
    finally:
        clock.cancel()


def _server_factory(protocol):
    """Callable that builds the server for ``protocol`` from the specs."""
    classes = []
    if protocol in ("both", "ca"):
        classes.append(ioc_ca.CaServer)
    if protocol in ("both", "pva"):
        # Imported only when needed, so CA alone does not require p4p.
        import ioc_pva

        classes.append(ioc_pva.PvaServer)
    if len(classes) == 1:
        return classes[0]
    return functools.partial(ioc_server.MultiServer, server_classes=classes)


def _tod():
    return time.strftime("%m/%d/%Y %H:%M:%S")


if __name__ == "__main__":
    main()
