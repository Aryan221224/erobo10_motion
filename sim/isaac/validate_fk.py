#!/usr/bin/env python3
"""validate_fk.py -- the Phase 1 validation gate. Do not proceed on trust.

A URDF import that is subtly wrong produces a robot that trains beautifully and
transfers terribly, and the failure is invisible until hardware. So before any RL
work, the imported model is diffed against the C++ forward kinematics that the
real controller uses, over 1000+ random configurations.

    # runs anywhere (validates the Python model against the C++ control plane):
    python3 sim/isaac/validate_fk.py --oracle -n 2000

    # under Isaac (validates the imported USD against the same C++ reference):
    ./python.sh sim/isaac/validate_fk.py --usd sim/isaac/erobo10.usd -n 2000

GATE: max TCP position error must be sub-millimetre. The C++ FK is itself
validated to 1.7 um against the URDF, so anything above that threshold is a real
import bug -- wrong joint origin, wrong axis sign, a merged fixed joint, a unit
error -- not numerical noise.
"""
import argparse
import os
import subprocess
import sys
import tempfile

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "sysid"))

Q_LOWER = np.array([-3.141593, -3.054326, -3.054326, -3.054326, -3.141593, -3.141593])
Q_UPPER = np.array([3.141593, 3.054326, 3.054326, 3.054326, 3.141593, 3.141593])

FK_DUMPER = r"""
#include <cstdio>
#include "erm/kinematics.hpp"
using namespace erm;
int main(){ double v[6];
  while(scanf("%lf %lf %lf %lf %lf %lf",&v[0],&v[1],&v[2],&v[3],&v[4],&v[5])==6){
    JVec q; for(int i=0;i<6;i++) q[i]=v[i];
    Mat4 T=forwardKinematics(q);
    printf("%.17g %.17g %.17g %.17g %.17g %.17g %.17g %.17g %.17g %.17g %.17g %.17g\n",
      T(0,0),T(0,1),T(0,2),T(0,3), T(1,0),T(1,1),T(1,2),T(1,3), T(2,0),T(2,1),T(2,2),T(2,3)); } }
"""


def cpp_fk(q):
    """Reference forward kinematics from the C++ control plane."""
    d = tempfile.mkdtemp(prefix="erobo_fk_")
    src, exe = os.path.join(d, "fk.cpp"), os.path.join(d, "fk")
    open(src, "w").write(FK_DUMPER)
    r = subprocess.run(["g++", "-std=c++17", "-O2", "-I" + os.path.join(ROOT, "core", "include"),
                        src, "-o", exe], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("could not build the C++ FK reference:\n" + r.stderr)
    inp = "\n".join(" ".join("%.17g" % x for x in row) for row in q)
    out = subprocess.run([exe], input=inp, capture_output=True, text=True).stdout.strip().split("\n")
    M = np.array([[float(x) for x in l.split()] for l in out])
    T = np.tile(np.eye(4), (len(q), 1, 1))
    T[:, :3, :4] = M.reshape(-1, 3, 4)
    return T


def isaac_fk(usd, q):
    """Forward kinematics read out of the imported USD articulation."""
    try:
        from isaacsim import SimulationApp
    except ImportError:
        raise SystemExit("Isaac Sim not available -- use --oracle, or run with ./python.sh")
    app = SimulationApp({"headless": True})
    import omni.usd                                              # noqa: E402
    from omni.isaac.core import World                            # noqa: E402
    from omni.isaac.core.articulations import Articulation       # noqa: E402
    from omni.isaac.core.utils.stage import add_reference_to_stage  # noqa: E402

    world = World(stage_units_in_meters=1.0)
    add_reference_to_stage(usd, "/World/erobo10")
    art = Articulation("/World/erobo10")
    world.scene.add(art)
    world.reset()
    T = np.tile(np.eye(4), (len(q), 1, 1))
    for i, qi in enumerate(q):
        art.set_joint_positions(np.asarray(qi, dtype=np.float32))
        world.step(render=False)
        pos, quat = art.end_effector.get_world_pose() if hasattr(art, "end_effector") \
            else art.get_world_pose()
        w, x, y, z = [float(v) for v in quat]
        T[i, :3, 3] = pos
        T[i, :3, :3] = np.array([
            [1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)],
            [2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)],
            [2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)]])
    app.close()
    return T


def main():
    ap = argparse.ArgumentParser(description="Phase 1 FK validation gate")
    ap.add_argument("--usd", help="imported USD to validate (needs Isaac Sim)")
    ap.add_argument("--oracle", action="store_true",
                    help="validate the Python model against the C++ control plane (runs anywhere)")
    ap.add_argument("-n", type=int, default=1000, help="random configurations")
    ap.add_argument("--gate-mm", type=float, default=1.0, help="max allowed TCP error [mm]")
    ap.add_argument("--seed", type=int, default=0)
    a = ap.parse_args()
    if not a.usd and not a.oracle:
        ap.error("give --usd (Isaac) or --oracle")

    rng = np.random.default_rng(a.seed)
    q = rng.uniform(Q_LOWER, Q_UPPER, (a.n, 6))
    # always include the singular / limit configurations, where import bugs show up
    q[0] = 0.0
    q[1] = Q_LOWER * 0.999
    q[2] = Q_UPPER * 0.999

    print("configurations : %d" % a.n)
    ref = cpp_fk(q)
    print("reference      : C++ erm::forwardKinematics (validated to 1.7 um vs URDF)")

    if a.oracle:
        from robot_model import RobotModel
        model = RobotModel()
        test = model.fk(q)
        label = "python RobotModel (%s)" % os.path.basename(model.source)
    else:
        test = isaac_fk(a.usd, q)
        label = "Isaac USD (%s)" % os.path.basename(a.usd)
    print("under test     : %s" % label)

    dp = np.linalg.norm(test[:, :3, 3] - ref[:, :3, 3], axis=1)
    dR = np.einsum("nij,nkj->nik", test[:, :3, :3], ref[:, :3, :3])
    ang = np.arccos(np.clip((np.trace(dR, axis1=1, axis2=2) - 1) / 2, -1, 1))

    print()
    print("  position error : max %.6f mm   mean %.6f mm   p99 %.6f mm"
          % (dp.max() * 1e3, dp.mean() * 1e3, np.percentile(dp, 99) * 1e3))
    print("  rotation error : max %.6f mrad mean %.6f mrad"
          % (ang.max() * 1e3, ang.mean() * 1e3))

    ok = dp.max() * 1e3 < a.gate_mm
    print()
    if ok:
        print("GATE PASSED: max %.4f mm < %.1f mm -- proceed to Phase 2/3"
              % (dp.max() * 1e3, a.gate_mm))
    else:
        worst = int(np.argmax(dp))
        print("GATE FAILED: max %.4f mm >= %.1f mm" % (dp.max() * 1e3, a.gate_mm))
        print("  worst configuration q = %s" % np.round(q[worst], 4).tolist())
        print("  This is an import bug, not noise. Check joint origins, axis signs,")
        print("  merged fixed joints and unit scaling before doing anything else.")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
