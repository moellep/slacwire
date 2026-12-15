#!/usr/bin/env python
"""Read-only CA vs PVA probe of EDEF, BSA, PNBN and history (HST) PVs."""
import sys

import epics

_BSA_SLOT = 21  # SC BSA slot to read (21..49)
_CA_TIMEOUT = 5.0
_EDEF_SLOT = 1  # CU EDEF slot to read (1..11)
_PVA_TIMEOUT = 5.0

# WS28144 bases whose history PVs slacwire reads
_HST_BASES = (
    "WIRE:LI28:144:POSN",
    "PMT:LI29:150:QDCRAW",
    "BPMS:LI27:201:TMIT",
    "BPMS:LI27:201:X",
)

_PVS = [
    # CU EDEF slot table
    f"EDEF:SYS0:{_EDEF_SLOT}:NAME",
    f"EDEF:SYS0:{_EDEF_SLOT}:USERNAME",
    # CU EDEF buffer control
    f"EDEF:SYS0:{_EDEF_SLOT}:AVGCNT",
    f"EDEF:SYS0:{_EDEF_SLOT}:MEASCNT",
    f"EDEF:SYS0:{_EDEF_SLOT}:CTRL",
    f"EDEF:SYS0:{_EDEF_SLOT}:FREE",
    f"EDEF:SYS0:{_EDEF_SLOT}:CNT",
    f"EDEF:SYS0:{_EDEF_SLOT}:CNTMAX",
    f"EDEF:SYS0:{_EDEF_SLOT}:BEAMCODE",
    f"EDEF:SYS0:{_EDEF_SLOT}:INCLUSION1",
    f"EDEF:SYS0:{_EDEF_SLOT}:EXCLUSION1",
    # CU mask names
    "PNBN:SYS0:1:NAME",
    "PNBN:SYS0:1:BITP",
    "PNBN:SYS0:140:NAME",
    "PNBN:SYS0:140:BITP",
    # CU reservation, for comparison (EDEFNAME PVA, EDEFAVAIL CA-only so far)
    "IOC:IN20:EV01:EDEFNAME",
    "IOC:IN20:EV01:EDEFAVAIL",
    # SC BSA slot table
    f"BSA:SYS0:1:{_BSA_SLOT}:NAME",
    f"BSA:SYS0:1:{_BSA_SLOT}:USERNAME",
    # SC BSA buffer control
    f"BSA:SYS0:1:{_BSA_SLOT}:AVGCNT",
    f"BSA:SYS0:1:{_BSA_SLOT}:MEASCNT",
    f"BSA:SYS0:1:{_BSA_SLOT}:CTRL",
    f"BSA:SYS0:1:{_BSA_SLOT}:FREE",
    f"BSA:SYS0:1:{_BSA_SLOT}:CNT",
    f"BSA:SYS0:1:{_BSA_SLOT}:HST_READY",
    f"BSA:SYS0:1:{_BSA_SLOT}:DESTMODE",
    f"BSA:SYS0:1:{_BSA_SLOT}:DESTMASK",
    f"BSA:SYS0:1:{_BSA_SLOT}:RATEMODE",
    f"BSA:SYS0:1:{_BSA_SLOT}:FIXEDRATE",
    f"BSA:SYS0:1:{_BSA_SLOT}:ACRATE",
    f"BSA:SYS0:1:{_BSA_SLOT}:DST0",
    f"BSA:SYS0:1:{_BSA_SLOT}:DST0.DESC",
    f"BSA:SYS0:1:{_BSA_SLOT}:TS1",
    # SC reservation, for comparison (both PVA so far)
    "BSA:SYS0:1:NFREEBSA",
    "BSA:SYS0:1:BSANAME",
]
# history: each base and the base itself, so the protocols can be compared
for b in _HST_BASES:
    _PVS += [b, f"{b}HST{_EDEF_SLOT}", f"{b}HST{_BSA_SLOT}"]


def main():
    ctx = _pva_context()
    for n in _PVS:
        sys.stdout.write(f"{n}\n  CA:  {_ca(n)}\n  PVA: {_pva(ctx, n)}\n")


def _ca(name):
    p = epics.PV(name, auto_monitor=False)
    try:
        if not p.wait_for_connection(timeout=_CA_TIMEOUT):
            return "FAIL connect timeout"
        v = p.get(as_string=True, use_monitor=False, timeout=_CA_TIMEOUT)
        if v is None:
            return "FAIL get timeout"
        t = _ca_once(name + ".RTYP")
        return f"OK value={_short(v)} type={p.type} count={p.count} rtyp={t} host={p.host}"
    finally:
        p.disconnect()


def _ca_once(name):
    """One read without a monitor; pyepics' caget would leave one open"""
    p = epics.PV(name, auto_monitor=False)
    try:
        if not p.wait_for_connection(timeout=_CA_TIMEOUT):
            return None
        return p.get(as_string=True, use_monitor=False, timeout=_CA_TIMEOUT)
    finally:
        p.disconnect()


def _pva(ctx, name):
    if ctx is None:
        return "SKIP p4p not installed"
    try:
        v = ctx.get(name, timeout=_PVA_TIMEOUT)
    except Exception as e:
        return f"FAIL {type(e).__name__}: {e}"
    return f"OK value={_short(v)} id={getattr(v, 'getID', lambda: '?')()}"


def _pva_context():
    try:
        import p4p.client.thread
    except ImportError:
        return None
    return p4p.client.thread.Context("pva")


def _short(v):
    """Waveforms are long; show the start"""
    s = repr(v)
    return s if len(s) <= 80 else s[:77] + "..."


if __name__ == "__main__":
    main()
