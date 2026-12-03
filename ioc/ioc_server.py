"""Protocol-neutral PV specs and the interface each IOC server implements.

``wire_ioc.Sim`` defines its PVs as ``PvSpec``s and reads and writes them only
through a ``Server``, so the simulation does not depend on the protocol.
``MultiServer`` serves one set of PVs over several protocols with shared state.
"""
import abc
import asyncio
import dataclasses
from typing import Any, Awaitable, Callable

# Servers bind here only: they serve real production PV names.
INTERFACE = "127.0.0.1"


@dataclasses.dataclass(frozen=True)
class PvSpec:
    """One PV: its initial value, an optional put handler, and type hints.

    ``put`` is ``async put(value)``, called when a client writes the PV. It may
    return a replacement value to store, or raise ``ValueError`` to reject the
    put. ``choices`` makes the PV an enum of those strings; its value is the
    chosen string. ``max_length`` is the longest array the PV holds. The PV's
    type otherwise follows ``value``: str, int, float, or ndarray.
    """

    value: Any
    put: Callable[[Any], Awaitable[Any]] | None = None
    choices: tuple[str, ...] | None = None
    max_length: int | None = None


class Server(abc.ABC):
    """Serves ``specs`` ({name: PvSpec}) over one protocol."""

    def __init__(self, specs):
        self.specs = specs

    @abc.abstractmethod
    def get(self, name):
        """Current value of PV ``name``: str for strings and enums."""

    @abc.abstractmethod
    async def run(self):
        """Serve until cancelled."""

    @abc.abstractmethod
    async def set(self, name, value):
        """Store ``value`` in PV ``name`` and notify clients.

        Does not call the PV's put handler; only client writes do.
        """


class MultiServer(Server):
    """Serves the same PVs through several servers that share one state.

    Every PV gets a put handler that runs the PV's own handler (if any) once,
    then sets the stored value on every server, so a client write on one
    protocol is seen by clients of the others.
    """

    def __init__(self, specs, server_classes):
        super().__init__(specs)
        mirrored = {
            name: dataclasses.replace(s, put=self._mirror(name, s.put))
            for name, s in specs.items()
        }
        self._servers = [c(mirrored) for c in server_classes]

    def get(self, name):
        return self._servers[0].get(name)

    async def run(self):
        await asyncio.gather(*(s.run() for s in self._servers))

    async def set(self, name, value):
        for s in self._servers:
            await s.set(name, value)

    def _mirror(self, name, put):
        async def f(value):
            r = None if put is None else await put(value)
            await self.set(name, value if r is None else r)
            return r

        return f
