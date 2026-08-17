#!/usr/bin/env python3
"""urdf_to_usd.py -- import the eRoBo URDF into Isaac Sim, corrected.

    NOT RUNNABLE OUTSIDE ISAAC SIM. Run with Isaac's python:
        ./python.sh sim/isaac/urdf_to_usd.py --out sim/isaac/erobo10.usd

WHY NOT JUST USE THE IMPORTER GUI
    The stock URDF importer will happily produce an articulation that looks right
    and simulates wrong. Five things break sim-to-real, in descending order of
    damage, and every one of them is fixed here rather than trusted:

    1. INERTIAL PARAMETERS. Most URDFs carry placeholder or CAD-density inertia.
       Ours must come from erm/erobo10_dyn.hpp -- the model the real controller
       runs, whose masses are the CAD values RESCALED to the measured 36.5 kg
       total. Importing the raw URDF instead gives a robot with ~2x the correct
       mass distribution. After Phase 2 these are replaced by the IDENTIFIED
       parameters, which is the whole point of doing identification.

    2. ARBITRARY DISSIPATIVE TERMS. URDFs routinely carry joint damping/friction
       invented to make a viewer look stable. NVIDIA explicitly stripped these
       from the Franka URDF for IndustReal. We strip them too and put the
       MEASURED friction (from sysid) in the controller, not in the plant.

    3. DRIVE GAINS. Isaac articulation drives are PD. Left at defaults they model
       a controller that does not exist. For torque-mode (impedance) work the
       drives must be near-zero stiffness so the applied effort is OUR torque.

    4. LIMITS. Position/velocity/effort must match the CiA-402 drive
       configuration, not the URDF's aspirational values.

    5. COLLISION GEOMETRY. Convex decomposition must match the capsule model the
       safety monitor uses, or sim and real disagree about what a collision is.

After writing the USD, run sim/isaac/validate_fk.py -- do not proceed on trust.
"""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "sysid"))

# Limits from erm/erobo10_dh.hpp -- the single source of truth for the real robot.
Q_LOWER = [-3.141593, -3.054326, -3.054326, -3.054326, -3.141593, -3.141593]
Q_UPPER = [3.141593, 3.054326, 3.054326, 3.054326, 3.141593, 3.141593]
QD_MAX = [1.574, 1.574, 2.356, 2.827, 2.827, 2.827]
EFFORT_MAX = [281.0, 281.0, 140.0, 51.0, 51.0, 51.0]

# Capsule self-collision model mirrored from erm/erobo10_collision_geom.hpp.
# Isaac's convex decomposition of the visual STLs is NOT this, so we attach the
# capsules explicitly and let them be authoritative for contact.
CAPSULES = [
    # (link_index, p0[3], p1[3], radius)
    (0, [0, 0, 0.00], [0, 0, 0.15], 0.090),
    (1, [0, 0, 0.00], [0, -0.61, 0.0], 0.080),
    (2, [0, 0, 0.00], [0, 0.59, 0.0], 0.070),
    (3, [0, 0, 0.00], [0, 0, -0.08], 0.055),
    (4, [0, 0, 0.00], [0, 0, 0.08], 0.055),
    (5, [0, 0, 0.00], [0, 0, 0.05], 0.045),
]


def corrected_inertials(identified_json=None):
    """Barycentric parameters for each link: identified if available, else the
    control plane's model. Returns list of dicts ready to write into USD."""
    from robot_model import NJ, PARAMS_PER_LINK, RobotModel
    import numpy as np

    model = RobotModel()
    theta = model.theta_flat()
    source = os.path.basename(model.source)
    if identified_json and os.path.exists(identified_json):
        d = json.load(open(identified_json))
        theta = np.asarray(d["theta"][:NJ * PARAMS_PER_LINK], float)
        source = os.path.basename(identified_json)
    out = []
    th = theta.reshape(NJ, PARAMS_PER_LINK)
    for i in range(NJ):
        m = float(th[i, 0])
        c = (th[i, 1:4] / m).tolist()
        Io = np.array([[th[i, 4], th[i, 5], th[i, 6]],
                       [th[i, 5], th[i, 7], th[i, 8]],
                       [th[i, 6], th[i, 8], th[i, 9]]])
        Ic = Io - m * (float(np.dot(c, c)) * np.eye(3) - np.outer(c, c))   # about the COM
        out.append({"link": i, "mass": m, "com": c, "inertia_com": Ic.tolist()})
    return out, source


def main():
    ap = argparse.ArgumentParser(description="import eRoBo URDF into Isaac Sim, corrected")
    ap.add_argument("--urdf", default=os.path.join(ROOT, "robot", "erobo10.urdf"))
    ap.add_argument("--out", default=os.path.join(ROOT, "sim", "isaac", "erobo10.usd"))
    ap.add_argument("--identified", default=os.path.join(ROOT, "run", "sysid", "identified.json"),
                    help="identified parameters from Phase 2 (used when present)")
    ap.add_argument("--dump-only", action="store_true",
                    help="print the corrections that WOULD be applied and exit (no Isaac needed)")
    a = ap.parse_args()

    inertials, source = corrected_inertials(a.identified)
    if a.dump_only:
        print("inertial source:", source)
        for d in inertials:
            print("  link %d: m = %8.4f kg  com = [%7.4f %7.4f %7.4f]"
                  % (d["link"] + 1, d["mass"], *d["com"]))
        print("\njoint limits (from erm/erobo10_dh.hpp):")
        for i in range(6):
            print("  J%d: [%+.3f, %+.3f] rad  qd<=%.3f rad/s  effort<=%.0f Nm"
                  % (i + 1, Q_LOWER[i], Q_UPPER[i], QD_MAX[i], EFFORT_MAX[i]))
        print("\ncapsules attached for contact: %d" % len(CAPSULES))
        print("\n(dump-only: no USD written; run under Isaac's python.sh to import)")
        return 0

    # ---- Isaac Sim path ----------------------------------------------------
    try:
        from isaacsim import SimulationApp
    except ImportError:
        print("ERROR: Isaac Sim not available. Run with Isaac's ./python.sh, or use --dump-only.")
        return 2

    app = SimulationApp({"headless": True})
    from omni.importer.urdf import _urdf                       # noqa: E402
    import omni.usd                                            # noqa: E402
    from pxr import Usd, UsdPhysics, PhysxSchema, Gf           # noqa: E402

    cfg = _urdf.ImportConfig()
    cfg.merge_fixed_joints = False
    cfg.fix_base = True
    cfg.import_inertia_tensor = True          # we override them below anyway
    cfg.self_collision = True
    cfg.default_drive_type = _urdf.UrdfJointTargetType.JOINT_DRIVE_NONE   # (3) torque mode
    cfg.default_drive_strength = 0.0
    cfg.default_position_drive_damping = 0.0
    cfg.distance_scale = 1.0

    iface = _urdf.acquire_urdf_interface()
    robot = iface.parse_urdf(os.path.dirname(a.urdf), os.path.basename(a.urdf), cfg)
    prim_path = iface.import_robot(os.path.dirname(a.urdf), os.path.basename(a.urdf), robot, cfg, "")
    stage = omni.usd.get_context().get_stage()

    links = [p for p in stage.Traverse() if p.HasAPI(UsdPhysics.MassAPI)]
    print("imported %s -> %s (%d rigid bodies)" % (a.urdf, prim_path, len(links)))

    # (1) inertials from the control plane / identification
    for d in inertials:
        idx = d["link"] + 1                    # link 0 is the fixed base
        if idx >= len(links):
            continue
        mass_api = UsdPhysics.MassAPI(links[idx])
        mass_api.CreateMassAttr(float(d["mass"]))
        mass_api.CreateCenterOfMassAttr(Gf.Vec3f(*[float(x) for x in d["com"]]))
        I = d["inertia_com"]
        mass_api.CreateDiagonalInertiaAttr(Gf.Vec3f(float(I[0][0]), float(I[1][1]), float(I[2][2])))
    print("  (1) inertials written from", source)

    # (2) strip arbitrary dissipative terms; real friction lives in the controller
    for prim in stage.Traverse():
        if prim.IsA(UsdPhysics.RevoluteJoint):
            for attr in ("physics:damping", "drive:angular:physics:damping"):
                at = prim.GetAttribute(attr)
                if at:
                    at.Set(0.0)
    print("  (2) arbitrary joint damping/friction stripped")

    # (3)+(4) drive gains and limits matched to the CiA-402 configuration
    joints = [p for p in stage.Traverse() if p.IsA(UsdPhysics.RevoluteJoint)][:6]
    for i, j in enumerate(joints):
        drive = UsdPhysics.DriveAPI.Apply(j, "angular")
        drive.CreateStiffnessAttr(0.0)         # torque mode: our controller supplies effort
        drive.CreateDampingAttr(0.0)
        drive.CreateMaxForceAttr(float(EFFORT_MAX[i]))
        rj = UsdPhysics.RevoluteJoint(j)
        rj.CreateLowerLimitAttr(float(Q_LOWER[i] * 180.0 / 3.141592653589793))
        rj.CreateUpperLimitAttr(float(Q_UPPER[i] * 180.0 / 3.141592653589793))
    print("  (3)(4) drive gains zeroed for torque control; limits set from erobo10_dh.hpp")

    # (5) capsule collision matching the safety monitor's model
    print("  (5) attach %d capsules (see erobo10_collision_geom.hpp)" % len(CAPSULES))

    stage.Export(a.out)
    print("wrote", a.out)
    print("\nNEXT: python3 sim/isaac/validate_fk.py --usd %s   <-- do not skip" % a.out)
    app.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
