"""PV Access server for ``wire_ioc.Sim``, built on p4p."""
import asyncio
import sys
import time

import numpy as np
import p4p.nt
import p4p.server
import p4p.server.asyncio

import ioc_server


class PvaServer(ioc_server.Server):
    """Serves the specs as p4p ``SharedPV``s on ``ioc_server.INTERFACE``.

    Point clients at it with ``EPICS_PVA_ADDR_LIST=127.0.0.1
    EPICS_PVA_AUTO_ADDR_LIST=NO``; ``EPICS_PVAS_SERVER_PORT`` moves it off 5075.
    Enums are NTEnum; everything else is NTScalar or NTScalarArray.
    """

    def __init__(self, specs):
        super().__init__(specs)
        # SharedPV binds to the running event loop, so build inside it.
        self._pvs = {name: _shared_pv(s) for name, s in specs.items()}

    def get(self, name):
        return _from_wire(self.specs[name], self._pvs[name].current())

    async def run(self):
        conf = {
            "EPICS_PVAS_INTF_ADDR_LIST": ioc_server.INTERFACE,
            "EPICS_PVAS_BEACON_ADDR_LIST": ioc_server.INTERFACE,
            "EPICS_PVAS_AUTO_BEACON_ADDR_LIST": "NO",
        }
        with p4p.server.Server(providers=[self._pvs], conf=conf, useenv=True) as s:
            port = s.conf().get("EPICS_PVAS_SERVER_PORT", "?")
            sys.stdout.write(
                f"serving {len(self._pvs)} PVs over PVA on {ioc_server.INTERFACE}:{port}\n"
            )
            await asyncio.Event().wait()

    async def set(self, name, value):
        self._pvs[name].post(
            _to_wire(self.specs[name], value),
            timestamp=time.time(),
        )


class _Handler:
    """Runs a PV's put handler on client writes, then stores the result."""

    def __init__(self, spec):
        self._spec = spec

    async def put(self, pv, op):
        try:
            value = _from_wire(self._spec, op.value())
            r = None if self._spec.put is None else await self._spec.put(value)
            pv.post(
                _to_wire(self._spec, value if r is None else r),
                timestamp=time.time(),
            )
        except Exception as e:
            op.done(error=str(e))
            return
        op.done()


def _from_wire(spec, v):
    """Python value of a p4p unwrapped value, as ``Sim`` expects it."""
    if spec.choices is not None:
        i = int(v)
        if not 0 <= i < len(spec.choices):
            raise ValueError(f"invalid enum index {i}; {len(spec.choices)} choices")
        return spec.choices[i]
    if isinstance(spec.value, str):
        # p4p's ntstr.__str__ prepends the timestamp; str.__str__ gives the bare text.
        return str.__str__(v)
    if isinstance(spec.value, np.ndarray):
        return np.asarray(v, dtype=float)
    if isinstance(spec.value, int):
        return int(v)
    return float(v)


def _nt(spec):
    if spec.choices is not None:
        return p4p.nt.NTEnum()
    if isinstance(spec.value, str):
        return p4p.nt.NTScalar("s")
    if isinstance(spec.value, np.ndarray):
        return p4p.nt.NTScalar("ad")
    if isinstance(spec.value, int):
        return p4p.nt.NTScalar("i")
    return p4p.nt.NTScalar("d")


def _shared_pv(spec):
    if spec.choices is not None:
        initial = {"index": spec.choices.index(spec.value), "choices": list(spec.choices)}
    else:
        initial = _to_wire(spec, spec.value)
    return p4p.server.asyncio.SharedPV(
        handler=_Handler(spec),
        nt=_nt(spec),
        initial=initial,
    )


def _to_wire(spec, value):
    """Value to post: an enum's index, or the value in the PV's type."""
    if spec.choices is not None:
        if isinstance(value, str):
            return spec.choices.index(value)
        return int(value)
    if isinstance(spec.value, str):
        return str(value)
    if isinstance(spec.value, np.ndarray):
        return np.asarray(value, dtype=float)
    if isinstance(spec.value, int):
        return int(value)
    return float(value)
