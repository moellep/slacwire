from __future__ import annotations

import logging

import slac_devices.element

logger = logging.getLogger("wire_scan_logger")


class DiagnosticsMixin:
    """Read-only inspection of the control system channels open in a session.

    Channels come from `slac_devices.element.channels`, which lists the
    channels opened by slac-devices, including slac-timing's. The "EDEF" and
    "BSA" groups hold a reserved buffer's control PVs while it is open. History
    reads open and close their channels within one call, so they are not
    listed.
    """

    def channel_info(self) -> dict:
        """Return counts of the open channels.

        Returns a dict with keys:
            total: number of open channels
            connected: how many are connected
            monitoring: how many have a monitor
            per_device: Dict mapping wire name -> count of its channels. Also
                contains "EDEF", "BSA" and "_unmatched" keys (see
                `channel_names`).
        """
        c = slac_devices.element.channels()
        return {
            "total": len(c),
            "connected": sum(1 for x in c if x.connected),
            "monitoring": sum(1 for x in c if x.monitoring),
            "per_device": {
                k: len(v) for k, v in self._group([x.name for x in c]).items()
            },
        }

    def channel_names(self) -> dict[str, list[str]]:
        """Return the open channels' PV names, grouped by device.

        Returns a dict mapping wire name -> sorted list of PV names.
        Additional keys "EDEF" and "BSA" group PVs belonging to those
        subsystems. "_unmatched" contains PVs that don't match any configured
        wire device or subsystem.
        """
        return {
            k: sorted(v)
            for k, v in self._group(
                [x.name for x in slac_devices.element.channels()]
            ).items()
        }

    def channel_summary(self) -> str:
        """Return a formatted summary of the open channels."""
        i = self.channel_info()
        lines = [
            "Channel Diagnostics",
            f"  Open:           {i['total']}",
            f"  Connected:      {i['connected']}",
            f"  Monitoring:     {i['monitoring']}",
            "  Per device:",
        ]
        for wire, count in sorted(i["per_device"].items()):
            lines.append(f"    {wire:12s}  {count}")
        return "\n".join(lines)

    def _group(self, names: list[str]) -> dict[str, list[str]]:
        grouped: dict[str, list[str]] = {wire: [] for wire in self.devices}
        grouped["EDEF"] = []
        grouped["BSA"] = []
        grouped["_unmatched"] = []
        ctrl_map = {w: self.devices[w].meta.cs_name for w in self.devices}
        for name in names:
            if "EDEF" in name:
                grouped["EDEF"].append(name)
            elif "BSA" in name:
                grouped["BSA"].append(name)
            else:
                for wire_name, ctrl in ctrl_map.items():
                    if ctrl in name:
                        grouped[wire_name].append(name)
                        break
                else:
                    grouped["_unmatched"].append(name)
        return grouped
