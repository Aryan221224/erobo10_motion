#!/usr/bin/env python3
"""apply_friction.py -- push identified friction into the running controller.

Closes the loop between Phase 2 (identification) and Phase 0 (impedance control):
the identified Coulomb/viscous terms become the friction compensation the torque
controller applies, which is what makes hand-guiding light and makes the contact
residual clean enough to detect a gentle touch.

    python3 sysid/apply_friction.py run/sysid/identified.json [--shm /dev/shm/erobo10_shm]
    python3 sysid/apply_friction.py --off          # disable compensation
"""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "bridge"))
from shm_layout import ShmClient  # noqa: E402


def main():
    ap = argparse.ArgumentParser(description="apply identified friction to the controller")
    ap.add_argument("json_file", nargs="?", help="identified.json from run_sysid.py")
    ap.add_argument("--shm", default=os.environ.get("EROBO_SHM", "/dev/shm/erobo10_shm"))
    ap.add_argument("--off", action="store_true", help="disable friction compensation")
    a = ap.parse_args()

    c = ShmClient(a.shm)
    if a.off:
        cur = c.read_impedance()
        fr = dict(cur["friction"]); fr["on"] = False
        c.write_impedance({"friction": fr})
        print("friction compensation DISABLED")
        return 0

    if not a.json_file:
        ap.error("give an identified.json (or --off)")
    d = json.load(open(a.json_file))
    fr = d.get("friction")
    if not fr:
        print("no 'friction' block in", a.json_file)
        return 1
    out = c.write_impedance({"friction": fr})
    print("applied friction compensation from", a.json_file)
    for j in range(6):
        print("  J%d  Fc = %7.3f Nm   Fv = %7.3f Nm s/rad"
              % (j + 1, out["friction"]["fc"][j], out["friction"]["fv"][j]))
    print("enabled:", out["friction"]["on"])
    print("\nCompare hand-guiding force before/after with erm::handGuideForce "
          "(see docs/SYSID.md).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
