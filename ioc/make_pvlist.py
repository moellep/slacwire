#!/usr/bin/env python
"""Write pvlist-<WIRE>.json: every PV the IOC serves for one wire, resolved from slac-db.

Needs slac-db and slac-devices importable. wire_ioc.py --wire WIRE reads
pvlist-<WIRE>.json from its own directory.

    python make_pvlist.py              # WS28144
    python make_pvlist.py --wire WS32  # an LTUH wire, downstream of BYKIK
"""
import argparse
import importlib.resources
import json
import pathlib
import sys

import slac_devices.element
import slac_devices.element.bpm
import slac_devices.element.lblm
import slac_devices.element.pmt
import slac_devices.element.reader
import slac_devices.element.toroid
import yaml

_DB = importlib.resources.files("slac_db") / "package_data/yaml"
_WIRE = "WS28144"


def main():
    a = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    a.add_argument("--wire", default=_WIRE, help=f"slac-db wire name (default {_WIRE})")
    wire = a.parse_args().wire
    w = _find_wire(wire)
    m = w["metadata"]
    d = _load(f"{m['area']}.yaml")
    bpms = {
        k: {
            "control_name": v["controls_information"]["control_name"],
            "z": v["metadata"]["sum_l_meters"],
        }
        for k, v in d["bpms"].items()
    }
    lblms, pmts, toroids = _measured(m, bpms)
    # TMITLoss reads TMITHST from every BPM on the beampath, in every area; serve HXR and SXR.
    # POSIT: same iteration as slac_measurements.tmit_loss._get_bpm_data, whose
    # area collections include BPMs that are not on the CU_SXR beampath.
    tmit = {
        v.meta.cs_name: k
        for bp in ("CU_HXR", "CU_SXR")
        for a in slac_devices.element.reader.create_beampath(
            bp, device_types={"bpms"}
        ).areas.values()
        for k, v in a.get_devices("bpms").items()
    }
    r = {
        "area": m["area"],
        "wire": wire,
        "wire_pvs": w["controls_information"]["PVs"],
        "wire_control_name": w["controls_information"]["control_name"],
        "bpms": bpms,
        "lblms": lblms,
        "pmts": pmts,
        "tmit_bpms": tmit,
        "tmitloss": m.get("tmitloss") or {"downstream": [], "upstream": []},
        "toroids": toroids,
        "jitter_bpms": m["jitter_bpms"],
        "charge_toroids": m["charge_toroids"],
        "default_detector": _cu(m["default_detector"]),
    }
    p = pathlib.Path(__file__).with_name(f"pvlist-{wire}.json")
    p.write_text(json.dumps(r, indent=1, sort_keys=True))
    sys.stdout.write(
        f"{p}: {len(r['wire_pvs'])} wire pvs, {len(bpms)} bpms, {len(tmit)} tmit bpms,"
        f" {len(pmts)} pmts, {len(lblms)} lblms, {len(toroids)} toroids\n"
    )


def _cu(v):
    """CU entry of a metadata field that LTU wires split into {"CU": ..., "SC": ...}."""
    return v["CU"] if isinstance(v, dict) else v


def _find_wire(name):
    for p in sorted(_DB.iterdir()):
        if p.name.endswith(".yaml"):
            w = (yaml.safe_load(p.read_text()) or {}).get("wires", {})
            if name in w:
                return w[name]
    raise ValueError(f"wire {name} not found in {_DB}")


def _load(name):
    return yaml.safe_load((_DB / name).read_text())


def _measured(meta, bpms):
    """Sort the devices the measurement creates by kind; add its BPMs to bpms.

    POSIT: same names and skips as
    slac_measurements.wires.collection.base._create_device_dictionary, which
    reads X and Y from every BPM and TMIT from every toroid. Those BPMs may be
    outside the wire's area (e.g. BPM2 in GUN for WS02).

    Returns:
        tuple: ({lblm: control_name}, {pmt: control_name}, {toroid: control_name})
    """
    lblms = {}
    pmts = {}
    toroids = {}
    for n in (
        [s.split(":")[0] for s in _cu(meta["detectors"])]
        + (meta.get("jitter_bpms") or [])
        + (meta.get("charge_toroids") or [])
    ):
        if n == "TMITLOSS":
            continue
        try:
            d = slac_devices.element.reader.create_device(n)
        except slac_devices.element.DeviceError as e:
            sys.stdout.write(f"skipping {n}: {e}\n")
            continue
        c = d.meta.cs_name
        if isinstance(d, slac_devices.element.bpm.BPM):
            bpms.setdefault(n, {"control_name": c, "z": d.meta.sum_l_meters})
        elif isinstance(d, slac_devices.element.lblm.LBLM):
            lblms[n] = c
        elif isinstance(d, slac_devices.element.pmt.PMT):
            pmts[n] = c
        elif isinstance(d, slac_devices.element.toroid.Toroid):
            toroids[n] = c
        else:
            raise ValueError(f"unexpected device {n}: {type(d).__name__}")
    return lblms, pmts, toroids



if __name__ == "__main__":
    main()
