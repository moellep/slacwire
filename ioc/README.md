# Wire scan soft IOC

A soft IOC that serves the PVs slacwire touches during an OTF or step wire scan,
over Channel Access ([caproto](https://github.com/caproto/caproto)) and PV Access
([p4p](https://github.com/epics-base/p4p)), under their real names, so `WireScanSuite` and the
GUI can run a full scan with no accelerator. It is a test fixture: beam data comes
from a real scan file you provide, replayed on every scan.

## Install

From the slacwire root:

    pip install -e .[ioc]

## Run

    python wire_ioc.py --h5 /path/to/OTF_WS28144_20260716_124144.h5

`--h5` is a real OTF scan file written by slacwire. The IOC replays its wire
position, PMT, and BPM X/Y waveforms. slacwire names these files
`<mode>_<wire>_<YYYYMMDD>_<HHMMSS>.h5`, so the example above is an on-the-fly (`OTF`)
scan of `WS28144` started on 2026-07-16 at 12:41:44. Only `WS28144` files have been
tried, and only `OTF_` files are known to work as `--h5`. Step scans are
simulated from an OTF file (below).

The IOC serves one wire, `WS28144` by default. `--wire WS02` serves a step-scan
wire and `--wire WS32` an LTUH wire, for testing BYKIK rate masks (below). The
`WS28144` file is replayed on them, with every PMT and LBLM replaying the file's
default detector (`PMT29150`).

Then point slacwire at it, in a separate shell:

    export EPICS_CA_ADDR_LIST=127.0.0.1 EPICS_CA_AUTO_ADDR_LIST=NO
    export PYDM_DEFAULT_PROTOCOL=ca        # GUI only
    pydm slacwire/ws_gui.py

The IOC binds to `127.0.0.1` only. It serves real production PV names, so do not
expose it to a facility network. Set `EPICS_CA_SERVER_PORT` to use a port other
than 5064 (and set the same port on the client). Run a second IOC on the same
machine on its own CA port, or its clients will reach both.

## Protocols

`--protocol` selects how the PVs are served:

| `--protocol` | Serves |
|---|---|
| `both` (default) | CA and PVA from one simulation: a write over either is seen by clients of both |
| `ca` | CA only; does not need p4p |
| `pva` | PVA only |

slacwire, slac-measurements, and slac-timing use CA, so scans need `ca` or `both`.
PVA clients (`pvget`, `pvput`, p4p, PyDM `pva://` channels) need:

    export EPICS_PVA_ADDR_LIST=127.0.0.1 EPICS_PVA_AUTO_ADDR_LIST=NO

The IOC prints where each protocol is served:

    serving 4437 PVs over CA on 127.0.0.1
    serving 4437 PVs over PVA on 127.0.0.1:5075

PVA uses port 5075 unless `EPICS_PVAS_SERVER_PORT` says otherwise. If the port is
taken (for example by another PVA server), p4p picks a free one and the line above
shows it; PVA clients still find the IOC by UDP search. Enums such as
`BYKIK_RATE` are `NTEnum`, waveforms `NTScalarArray`, and everything else `NTScalar`.

The simulation is in `wire_ioc.py`. `ioc_ca.py` and `ioc_pva.py` serve it over
each protocol, behind the interface in `ioc_server.py`.

## Other options

`--speed N` runs scans N times faster than 120 Hz, `--busy 1,2,3,4`
sets which EDEF slots other users hold, `--values FILE` loads static PV values
from `{"static": {"<pv>": <value>}}`, `--bykik-rate "30 Hz"` sets the starting
BYKIK/BYKIKS rate.

## Running a scan in the GUI

The IOC serves one wire, so select that wire in the GUI. The GUI has no OTF/step
switch: it runs each wire in its default mode (`SCAN_MODE_OVERRIDES` in
`slacwire/_constants.py`), which is step for `WS02` and OTF for every other wire.
The GUI's Area is the wire's location (`LI28`, `IN20`), not its slac-devices area
(`L3`, `DL1`).

| | OTF | Step | OTF with BYKIK |
|---|---|---|---|
| IOC option | (none) | `--wire WS02` | `--wire WS32` |
| Beampath | `CU_SXR` (the source file's) or `CU_HXR` | `CU_HXR` or `CU_SXR` | `CU_HXR` |
| Area | `LI28` | `IN20` | `LTUH` |
| Wire | `WS28144` | `WS02` | `WS32` |
| Detector | `PMT29150` (default), `PMT756`, `PMT820`, or `TMITLOSS` | `PMTINJ03` (default), `PMT21350`, or `PMTINJ05` | `PMT756` (default), `PMT820`, `LBLM30A`, or `LBLM32A` |
| Normalize by Charge | optional; uses `BPM27201` | optional | optional; uses `BPMVM4` |

For all three, leave **Apply Jitter Correction** unchecked: it needs the SLAC online
model (`meme`), which the IOC does not provide. The fit method is the dropdown under
the plots; Gaussian is the default.

Check the X, Y, and U plane boxes you want, then click **Start**.

* **OTF:** the wire position display sweeps for about 12 s, then the plots appear.
  The IOC terminal logs `reserved`, `wire armed`, `acquired 1453 points`, `freed`.
* **Step:** the GUI log says `Starting step scan for WS02`. The IOC terminal logs
  each move (`move 18000 -> 22000 at 1371 um/s (2.9 s)`), then `acquired 1453
  points`, `retract`, `freed`. With all three planes checked, the third plane (Y)
  comes out nearly empty; see [Step scans](#step-scans).
* **OTF with BYKIK:** set the rate first (`--bykik-rate "30 Hz"` or `caput`); see
  [BYKIK rate](#bykik-rate).

**Abort** stops the scan and retracts the wire. slacwire's collection loop does not
check for an abort, so the Start button returns only after the acquisition timeout
(about 22 s for 1453 points).

Other wires and areas have no PVs here and will fail to connect. `make_pvlist.py
--wire NAME` generates the PV list for another wire (below).

## Step scans

Run `--wire WS02` in the GUI (above), or pass `scan_mode="step"` to
`create_wire_collection` in slac-measurements for any wire. slac-measurements
starts the buffer without `STARTSCAN`, then, for each plane, sets `MOTR.VELO` and
writes `MOTR`: fast to the inner edge, then at the data-taking speed to the outer edge.
The IOC ramps `MOTR.RBV` to each `MOTR` target at `MOTR.VELO` (times `--speed`),
logging each move:

    move 18000 -> 22000 at 1371 um/s (2.9 s)

A buffer started without `STARTSCAN` records the live `MOTR.RBV`. Each PMT/LBLM
sample is the `--h5` file's signal at that position, so a profile appears where
the wire actually crossed the beam, at whatever speed it moved. Other buffers replay
the file shot by shot.

`--speed` speeds up the IOC but not slac-measurements' polling and settle waits, so
a step scan with `--speed` above 1 records less of each plane than one at `--speed
1`. Use `--speed 1` to check timing. `stuck-wire` ignores moves and `stall-midscan`
stops each move halfway; either way slac-measurements fails with `did not reach
position ... after N s`. N is the move's expected time plus 10 s (or 1.25 times it
if longer), so 12.7 s for the first fast move to the inner edge.

At 120 Hz with all three planes, a step scan records only about 45 of the third
plane's 350 samples. slac-measurements sizes the step buffer like an OTF one (1453
points, 12.1 s at 120 Hz), but the moves take about 14.4 s: 2.9 s per plane at the
data-taking speed plus the fast moves between planes. The buffer fills during the
last plane's move, so that plane's profile has no peak. slac-measurements `main`
does the same. The IOC's ranges and top speed (`5000 um/s`, no acceleration) are
not `WS02`'s real ones, so how short a real `WS02` scan falls is unchecked.

## BYKIK rate

When the BYKIK (HXR) or BYKIKS (SXR) kicker is kicking, only some of the 120 Hz
shots get past the BSY. The IOC serves `IOC:BSY0:MP01:BYKIK_RATE` and
`BYKIKS_RATE` as enums (`0 Hz`, `1 Hz`, `10 Hz`, `30 Hz`, `60 Hz`, `120 Hz`). Set
them with `--bykik-rate` or at run time:

    caput IOC:BSY0:MP01:BYKIK_RATE "30 Hz"

The rate is read when a buffer starts, so set it before clicking Start. It matters
only for a wire in LTUH (BYKIK) or LTUS (BYKIKS), such as `--wire WS32`:

* Only every (120 / rate)th shot has beam. The others read as no beam: PMT and
  LBLM at their median (pedestal), BPM X/Y/TMIT 0.
* An EDEF records every shot, unless its `INCLUSION` words set a
  `RATE_MPS_<HXR|SXR>_<n>HZ` bit (slac-timing sets it in LTUH/LTUS). Then it
  records every (120 / n)th shot, the ones BYKIK lets through.
* In an OTF scan, the wire sweeps at its 120 Hz pace (`SCANPULSES` shots per plane) however fast
  the EDEF records. A buffer sized for the wrong rate ends before the sweep does
  (the end of the scan is missing) or after it.
* In a step scan, slac-measurements slows the data-taking moves to the recording
  rate, so each plane still gets `SCANPULSES` samples.

The IOC terminal shows the rate and how much of the sweep was recorded:

    slot 1: recording 364 points at 30 Hz (30 Hz of beam at the wire) over a 1453-shot sweep

With slac-measurements before rate-mask support, a `WS32` OTF scan at 30 Hz records
1453 points at 120 Hz and logs `1089 of 1453 points had no beam (kicked by
BYKIK)`. With it, the scan records 364 points at 30 Hz, all with beam, over the
whole sweep. At `0 Hz`, slac-timing refuses to reserve a buffer (`NoBeamError`).

A step scan takes `SCANPULSES / rate` seconds per plane: 11.7 s for 350 pulses at
30 Hz, 35 s at 10 Hz, about 6 min at 1 Hz (a 26 min scan). slac-measurements
times each move from its distance and speed, so these complete with about 330 to
350 samples per plane. Older slac-measurements waited a fixed 10 s for each move,
so at `30 Hz` or less the scan failed with `did not reach position ... after 10s`.

## What it serves

| PVs | Behavior |
|---|---|
| `WIRE:<area>:<unit>:*` | wire state; `STARTSCAN` arms, `MOTR` moves at `MOTR.VELO`, `MOTR_RETRACT` ramps back to park |
| `IOC:IN20:EV01:EDEFNAME`, `EDEF:SYS0:<1-11>:*` | EDEF reserve, configure, start, count, free |
| `PNBN:SYS0:<1-140>:*` | mask names and bit positions read during EDEF setup |
| `<pv>HST<1-11>` | waveform buffers: wire `POSN`, PMT `QDCRAW`, LBLM `FAST`, BPM `X`/`Y`/`TMIT`, charge toroid `TMIT` |
| `IOC:BSY0:MP01:BYKIK_RATE`, `BYKIKS_RATE` | kicker rates (above) |
| `SIOC:SYS0:AL00:TOD`, `:MODE` | GUI header labels |
| `SIM:FAULT` | fault switch (below) |

Replayed from the `--h5` file: wire position, PMTs, and the BPM X/Y buffers of the
jitter BPMs. Synthesized: `TMIT` for all BPMs (so `TMITLOSS` reproduces the file's),
`TMIT` for the wire's charge toroids (`IM02` and `IM03` for `WS02`), and X/Y for
the other BPMs. Buffers are resampled to the point count slacwire
requests, so beam sizes are those of the source scan, not a new measurement.
Waveforms are limited to 4000 points.

## Faults

Start with `--fault NAME`, or switch at run time:

    caput SIM:FAULT stuck-wire
    caput SIM:FAULT none            # clear

No fault is active by default. Faults that change PVs take effect immediately;
the rest are read when a scan starts, so set them before clicking Start.

| Fault | What happens |
|---|---|
| `dead-detector` | default detector's PMT buffer is all zeros (degenerate fit) |
| `edef-stall` | EDEF count freezes at 60% (acquisition timeout) |
| `no-beam` | `BEAMRATE` is 0 (preflight refuses the scan) |
| `no-edef` | all EDEF slots held by other users (`ReservationError`) |
| `not-homed` | wire never reports homed/on (OTF init fails after 3 tries) |
| `short-buffer` | every buffer comes back 90% long (`BufferSizeError`) |
| `speed-too-fast` | X scan speed above the maximum (preflight refuses) |
| `stall-midscan` | wire freezes at mid-sweep (OTF) or halfway through each move (step); retract is ignored |
| `stuck-wire` | wire never moves; `MOTR` and retract are ignored |

## pvlist-<WIRE>.json

`wire_ioc.py --wire WIRE` requires `pvlist-<WIRE>.json` next to it: the wire, BPM,
PMT, LBLM, and charge toroid PV names to serve. `pvlist-WS28144.json`, `pvlist-WS02.json`, and
`pvlist-WS32.json` were generated by `make_pvlist.py`, which needs `slac-db` and
`slac-devices` importable:

    python make_pvlist.py               # WS28144
    python make_pvlist.py --wire WS02
    python make_pvlist.py --wire WS32

Detectors missing from slac-db (`PMT850` for the LTUH wires) are skipped, as
slac-measurements skips them.

## Assumptions not checked against the real IOC

Marked `ASSUMED` in the code: the wire moves when the EDEF starts after `STARTSCAN`;
`SCANSTAT` is -1 idle and 1 while scanning; the lowest free EDEF slot is assigned;
the retract motion takes about 1 s; `SIOC:SYS0:AL00:MODE` reads `Normal`; the
`--h5` file was taken with `SCANPULSES` 350; `RATE_MPS_*` shots line up with the
shots BYKIK lets through; a `MOTR` move runs at `MOTR.VELO` with no acceleration;
the `X/Y/UWIREINNER` and `OUTER` PVs are integers (slac-devices sends them to
`MOTR`, which it requires to be an integer).

## Local paths

slacwire and slac-measurements hardcode `/u1/lcls/physics/...` for logs and the run
registry. On a machine without `/u1`, create those directories or point the
constants (`slacwire/_constants.py`, `_LOG_DIR` in
`slac_measurements/wires/collection/base.py`) at a writable location.
