"""Find which wire scan PVs are served over PVA, falling back to CA to check the IOC

Reads each PV once over PVA with p4p. If the PVA read fails, reads it over CA
with pyepics, so a PV that is CA-only can be told apart from an IOC that is
down or a PV that doesn't exist. Read-only: nothing is ever written.

PVs come from slac-db for the given wires: each wire's accessors and its
``POSN`` BSA source, and (unless ``--no-related``) its detectors, jitter
BPMs, charge toroids and TMIT-loss BPMs, plus the system PVs a scan reads
(time of day, BSA/EDEF reservation, BYKIK rates). PVs can also be given
directly with ``--pv`` or ``--pv-file`` (one per line), which needs no slac-db.

PVs are read one at a time with ``--delay`` seconds between them, and each
result is printed as it arrives. Uses the EPICS_PVA_* and EPICS_CA_*
settings already in the environment.

Usage:
    python benchmarking/pva_support_probe.py --wires WS28144
    python benchmarking/pva_support_probe.py --wires WS28144 WS32 --delay 2 --csv pva.csv
    python benchmarking/pva_support_probe.py --wires WS28144 --bsa-suffix HSTCUHBR
    python benchmarking/pva_support_probe.py --all-wires --no-related
    python benchmarking/pva_support_probe.py --wires WS28144 --exclude-type BPM
    python benchmarking/pva_support_probe.py --pv WIRE:LI28:144:MOTR.RBV SIOC:SYS0:AL00:TOD
"""

import argparse
import collections
import csv
import datetime
import sys
import time

import numpy

#: PVs every scan reads, whatever the wire
_SYSTEM_PVS = (
    ("system", "time_of_day", "SIOC:SYS0:AL00:TOD"),
    ("system", "mode", "SIOC:SYS0:AL00:MODE"),
    ("system", "bykik_rate_hxr", "IOC:BSY0:MP01:BYKIK_RATE"),
    ("system", "bykik_rate_sxr", "IOC:BSY0:MP01:BYKIKS_RATE"),
    ("system", "cu_edef_name", "IOC:IN20:EV01:EDEFNAME"),
    ("system", "cu_edef_available", "IOC:IN20:EV01:EDEFAVAIL"),
    ("system", "sc_bsa_nfree", "BSA:SYS0:1:NFREEBSA"),
    ("system", "sc_bsa_name", "BSA:SYS0:1:BSANAME"),
)

#: POSIT: accessors slac-devices reads from timing buffers (bpm.py, pmt.py)
_BSA_ACCESSORS = ("qdcraw", "tmit", "x", "y")

#: POSIT: cs_name suffixes slac-devices reads from timing buffers, by device
#: type (wire.py, lblm.py, toroid.py); slac-db has no accessors for them
_BSA_SUFFIXES = {
    "LBLM": "FAST",
    "TORO": "TMIT",
    "WIRE": "POSN",
}

#: POSIT: pvxs's error when a PVA server answers a name but only serves RPC
#: (at SLAC, e.g. AIDA-PVA for SLC devices)
_RPC_ONLY = "only channelRPC requests are supported"

#: characters of a value to print
_VALUE_WIDTH = 60


def main(argv=None):
    a = _args(argv)
    p = _pv_list(a)
    if not p:
        sys.exit("no PVs to probe")
    _print(
        f"probing {len(p)} PVs, {a.delay}s apart, timeout {a.timeout}s" + " (read-only)"
    )
    rv = []
    with _Probe(a.timeout) as x:
        for i, (device, accessor, pv) in enumerate(p, 1):
            r = x.probe(pv)
            r.update(device=device, accessor=accessor)
            rv.append(r)
            _print(f"[{i}/{len(p)}] {_format(r)}")
            if i < len(p):
                time.sleep(a.delay)
    _summary(rv)
    if a.csv:
        _write_csv(rv, a.csv)
        _print(f"wrote {a.csv}")


class _Probe:
    """PVA client, with CA as a fallback, created once for all reads"""

    def __init__(self, timeout):
        self.timeout = timeout

    def __enter__(self):
        from p4p.client.thread import Context

        self._pva = Context("pva", nt=False)
        return self

    def __exit__(self, *args):
        self._pva.close()

    def probe(self, pv):
        rv = dict(pv=pv, pva_ok=False, ca_ok=False)
        t = time.monotonic()
        try:
            v = self._pva.get(pv, timeout=self.timeout)
            rv.update(
                pva_ok=True,
                pva_seconds=round(time.monotonic() - t, 3),
                pva_type=v.getID(),
                **_pva_fields(v),
            )
            return rv
        except Exception as e:
            # p4p raises TimeoutError, RemoteError or Disconnected
            rv.update(
                pva_error=f"{type(e).__name__}: {e}".strip(": "),
                pva_rpc_only=_RPC_ONLY in str(e),
                pva_seconds=round(time.monotonic() - t, 3),
            )
        finally:
            # p4p caches every channel and keeps searching for unresolved
            # ones until exit; one PV is in use at a time, so drop them all.
            # disconnect(name) needs bytes in p4p 4.2, so it isn't used.
            self._pva.disconnect()
        rv.update(self._ca(pv))
        return rv

    def _ca(self, pv):
        import epics

        p = epics.PV(pv, auto_monitor=False, connection_timeout=self.timeout)
        try:
            if not p.wait_for_connection(timeout=self.timeout):
                return dict(ca_error="not connected")
            v = p.get(timeout=self.timeout, use_monitor=False)
            if v is None:
                return dict(ca_error="read timed out")
            s = p.get(as_string=True, timeout=self.timeout, use_monitor=False)
            return dict(
                ca_ok=True,
                ca_type=epics.dbr.Name(p.ftype).lower(),
                value=_short(s if p.type and "enum" in p.type else v),
                timestamp=_iso(p.timestamp),
                severity=p.severity,
            )
        finally:
            # PV.disconnect leaves the CA channel open (and searching, when
            # unconnected); clear it too
            c = p.chid
            p.disconnect()
            if c is not None:
                epics.ca.clear_channel(c)


def _args(argv):
    p = argparse.ArgumentParser(
        description=__doc__.split("\n")[0],
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--wires", nargs="+", default=[], help="wire MAD names")
    p.add_argument("--all-wires", action="store_true", help="every wire in slac-db")
    p.add_argument("--pv", nargs="+", default=[], help="extra PVs to probe")
    p.add_argument("--pv-file", help="file with one PV per line ('#' comments)")
    p.add_argument(
        "--no-related",
        action="store_true",
        help="only the wires' own PVs, not detectors, BPMs or toroids",
    )
    p.add_argument(
        "--exclude-type",
        nargs="+",
        default=[],
        help="skip devices of these slac-db device types, e.g. BPM, INST (PMTs),"
        + " TORO, LBLM",
    )
    p.add_argument("--no-system", action="store_true", help="skip system PVs")
    p.add_argument(
        "--bsa-suffix",
        nargs="+",
        default=[],
        help="also probe BSA buffer PVs, e.g. HSTCUHBR or HST1, appended to"
        + " each BSA source (wire POSN, PMT QDCRAW, LBLM FAST, BPM X/Y/TMIT, toroid TMIT)",
    )
    p.add_argument("--delay", type=float, default=1.0, help="seconds between PVs [1.0]")
    p.add_argument("--timeout", type=float, default=3.0, help="seconds per read [3.0]")
    p.add_argument("--csv", help="also write the results to this CSV file")
    return p.parse_args(argv)


def _device_pvs(name, args):
    """(device, accessor, pv) for one slac-db device, BSA sources included"""
    import slac_db.device

    d = slac_db.device.build_device(name)
    if d.get("device_type") in args.exclude_type:
        return []
    rv = [(name, a, x.cs_address) for a, x in sorted(d.accessor.items())]
    b = [(a, d.accessor[a].cs_address) for a in _BSA_ACCESSORS if a in d.accessor]
    x = _BSA_SUFFIXES.get(d.get("device_type"))
    if x:
        # not an accessor, so read it plain as well as from buffers
        rv.append((name, x, d.cs_name + ":" + x))
        b.append((x, d.cs_name + ":" + x))
    for a, pv in b:
        for s in args.bsa_suffix:
            rv.append((name, a + s, pv + s))
    return rv


def _format(r):
    s = f"{r['pv']:42} {r['device']}.{r['accessor']}"
    if r["pva_ok"]:
        return (
            f"{s}\n    PVA ok   {r['pva_type']}  value={r['value']}"
            + f"  severity={r['severity']}  time={r['timestamp']}"
            + f"  ({r['pva_seconds']}s)"
        )
    s += f"\n    PVA FAIL {r['pva_error']} ({r['pva_seconds']}s)"
    if r.get("pva_rpc_only"):
        s += "\n             an RPC-only PVA service answered, not the IOC"
    if r["ca_ok"]:
        return (
            f"{s}\n    CA  ok   {r['ca_type']}  value={r['value']}"
            + f"  severity={r['severity']}  time={r['timestamp']}"
            + "  -> IOC up, PV is CA-only"
        )
    return f"{s}\n    CA  FAIL {r['ca_error']}  -> PV or IOC unreachable"


def _iso(seconds):
    if not seconds:
        return ""
    return datetime.datetime.fromtimestamp(seconds).isoformat(timespec="milliseconds")


def _print(*args):
    print(*args, flush=True)


def _pv_list(a):
    """(device, accessor, pv) to probe, in order, without duplicate PVs"""
    rv = []
    if a.wires or a.all_wires:
        rv.extend(_wire_pvs(a))
    if not a.no_system:
        rv.extend(_SYSTEM_PVS)
    rv.extend(("cli", "", x) for x in a.pv)
    if a.pv_file:
        with open(a.pv_file) as f:
            rv.extend(
                ("file", "", x.strip())
                for x in f
                if x.strip() and not x.lstrip().startswith("#")
            )
    s = set()
    return [x for x in rv if not (x[2] in s or s.add(x[2]))]


def _pva_fields(v):
    """value, severity and timestamp from a p4p Value (any NT type)"""
    d = v.todict()
    x = d.get("value")
    if isinstance(x, dict) and "choices" in x:
        i = x.get("index")
        c = x.get("choices") or []
        x = c[i] if isinstance(i, int) and 0 <= i < len(c) else i
    t = d.get("timeStamp") or {}
    return dict(
        value=_short(x),
        severity=(d.get("alarm") or {}).get("severity"),
        timestamp=_iso(t.get("secondsPastEpoch", 0) + t.get("nanoseconds", 0) * 1e-9),
    )


def _short(value):
    """value as a short string; arrays summarized"""
    if isinstance(value, (numpy.ndarray, list, tuple)) and not isinstance(value, str):
        a = numpy.asarray(value)
        if a.size == 0:
            return "[] (len 0)"
        if a.dtype.kind in "biuf":
            return (
                f"array len {a.size} min {numpy.nanmin(a):.6g}"
                + f" max {numpy.nanmax(a):.6g}"
            )
        return f"array len {a.size} first {str(a.flat[0])[:20]!r}"
    s = str(value)
    return s if len(s) <= _VALUE_WIDTH else s[: _VALUE_WIDTH - 3] + "..."


def _summary(results):
    c = collections.Counter(
        "pva" if r["pva_ok"] else "ca-only" if r["ca_ok"] else "unreachable"
        for r in results
    )
    _print(
        f"\n{len(results)} PVs: {c['pva']} over PVA, {c['ca-only']} CA-only,"
        + f" {c['unreachable']} unreachable over both"
    )
    n = sum(1 for r in results if r.get("pva_rpc_only"))
    if n:
        _print(
            f"{n} of the PVA failures were answered by an RPC-only PVA service"
            + " (e.g. AIDA-PVA), which serves no get or monitor"
        )
    # PVA support is per IOC, so group by device
    by = collections.defaultdict(collections.Counter)
    for r in results:
        by[r["device"]]["pva" if r["pva_ok"] else "ca" if r["ca_ok"] else "none"] += 1
    _print(f"\n{'device':14} {'PVA':>5} {'CA-only':>8} {'none':>5}")
    for d, n in by.items():
        _print(f"{d:14} {n['pva']:>5} {n['ca']:>8} {n['none']:>5}")
    for k, t in (("ca-only", "CA-only"), ("unreachable", "Unreachable")):
        x = [
            r["pv"]
            for r in results
            if not r["pva_ok"] and (r["ca_ok"] == (k == "ca-only"))
        ]
        if x:
            _print(f"\n{t} PVs:")
            for pv in x:
                _print(f"  {pv}")


def _wire_pvs(a):
    import slac_db.device

    w = list(a.wires)
    if a.all_wires:
        w.extend(
            n for n in slac_db.device.get_devices(device_type="WIRE") if n not in w
        )
    rv = []
    for n in w:
        rv.extend(_device_pvs(n, a))
        if a.no_related:
            continue
        m = slac_db.device.build_device(n)
        t = m.get("tmitloss") or {}
        for r in (
            # detectors are e.g. PMT756:LTUH; TMITLOSS is computed, not a device
            [x.split(":")[0] for x in m.get("detectors") or []]
            + list(m.get("jitter_bpms") or [])
            + list(m.get("charge_toroids") or [])
            + list(t.get("upstream") or [])
            + list(t.get("downstream") or [])
        ):
            if r == "TMITLOSS":
                continue
            try:
                rv.extend(_device_pvs(r, a))
            except Exception as e:
                _print(f"skipping {r} (related to {n}): {type(e).__name__}: {e}")
    return rv


def _write_csv(results, path):
    k = (
        "pv",
        "device",
        "accessor",
        "pva_ok",
        "pva_type",
        "pva_error",
        "pva_rpc_only",
        "pva_seconds",
        "ca_ok",
        "ca_type",
        "ca_error",
        "value",
        "severity",
        "timestamp",
    )
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=k, extrasaction="ignore")
        w.writeheader()
        w.writerows(results)


if __name__ == "__main__":
    main()
