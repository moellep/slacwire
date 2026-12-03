"""Channel Access server for ``wire_ioc.Sim``, built on caproto."""
import sys

import caproto
import caproto.asyncio.server
import caproto.server

import ioc_server


class CaServer(ioc_server.Server):
    """Serves the specs as caproto ``pvproperty``s on ``ioc_server.INTERFACE``.

    Point clients at it with ``EPICS_CA_ADDR_LIST=127.0.0.1
    EPICS_CA_AUTO_ADDR_LIST=NO``; ``EPICS_CA_SERVER_PORT`` moves it off 5064.
    """

    def __init__(self, specs):
        super().__init__(specs)
        self._pvdb = _Group(specs, prefix="").pvdb

    def get(self, name):
        v = self._pvdb[name].value
        return v.decode() if isinstance(v, bytes) else v

    async def run(self):
        c = caproto.asyncio.server.Context(
            self._pvdb,
            interfaces=[ioc_server.INTERFACE],
        )
        sys.stdout.write(f"serving {len(self._pvdb)} PVs over CA on {ioc_server.INTERFACE}\n")
        await c.run(log_pv_names=False)

    async def set(self, name, value):
        # verify_value=False skips the putter, so the put handler does not run.
        await self._pvdb[name].write(value, verify_value=False)


class _Group(caproto.server.PVGroup):
    """PVGroup whose PVs are all defined dynamically from the specs."""

    def __init__(self, specs, *args, **kwargs):
        for i, (name, s) in enumerate(specs.items()):
            key = f"pv{i}"
            kw = {}
            if s.choices is not None:
                kw["dtype"] = caproto.ChannelType.ENUM
                kw["enum_strings"] = s.choices
            elif isinstance(s.value, str):
                kw["dtype"] = caproto.ChannelType.STRING
            elif s.max_length is not None:
                kw["dtype"] = float
                kw["max_length"] = s.max_length
            p = caproto.server.pvproperty(value=s.value, name=name, **kw)
            if s.put:
                p = p.putter(_putter(s.put))
            self._pvs_[key] = p
            p.__set_name__(self, key)
        super().__init__(*args, **kwargs)


def _putter(handler):
    async def f(group, instance, value):
        r = await handler(value)
        return value if r is None else r

    return f
