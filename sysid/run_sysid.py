#!/usr/bin/env python3
"""run_sysid.py -- end-to-end system identification.

MODES
  --self-test   Ground-truth validation with no hardware: perturb the model into a
                synthetic "real robot", generate excitation, simulate noisy
                measurements, identify, and check the recovered parameters against
                the truth on a HELD-OUT trajectory. This is what proves the
                pipeline works before it ever touches the arm.
  --plan        Generate and save an optimised excitation trajectory to run on the
                robot (writes JSON + a CSV of the sampled setpoints).
  --fit LOG     Fit measured data. LOG is a CSV with columns
                t, q1..q6, qd1..qd6, qdd1..qdd6, tau1..tau6
                (tau in Nm; see docs/SYSID.md for capturing it from the 1 kHz log).

Outputs identified parameters to JSON, and can push the identified friction
straight into the running controller's impedance layer.
"""
import argparse
import json
import os
import sys

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from robot_model import NJ, PARAMS_PER_LINK, RobotModel, link_masses, physically_consistent  # noqa: E402
from excitation import FourierTrajectory, optimise, condition_number  # noqa: E402
from identify import identify, validate, report, project_consistent, to_impedance_friction  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(ROOT, "run", "sysid")


def _perturb(model, rng, mass_pct=0.08, com_mm=8.0, inertia_pct=0.12):
    """Make a synthetic 'real' robot: the CAD model is never exactly the hardware.
    Cable bundles, paint, fasteners and tolerance shift mass and CoM by a few
    percent / millimetres, which is exactly the error identification removes."""
    th = model.theta_flat().reshape(NJ, PARAMS_PER_LINK).copy()
    for i in range(NJ):
        m = th[i, 0]
        c = th[i, 1:4] / m
        Io = np.array([[th[i, 4], th[i, 5], th[i, 6]],
                       [th[i, 5], th[i, 7], th[i, 8]],
                       [th[i, 6], th[i, 8], th[i, 9]]])
        Ic = Io - m * (float(c @ c) * np.eye(3) - np.outer(c, c))
        m2 = m * (1 + rng.normal(0, mass_pct))
        c2 = c + rng.normal(0, com_mm * 1e-3, 3)
        Ic2 = Ic * (1 + rng.normal(0, inertia_pct))
        Io2 = Ic2 + m2 * (float(c2 @ c2) * np.eye(3) - np.outer(c2, c2))
        th[i] = [m2, m2 * c2[0], m2 * c2[1], m2 * c2[2],
                 Io2[0, 0], Io2[0, 1], Io2[0, 2], Io2[1, 1], Io2[1, 2], Io2[2, 2]]
    return th.reshape(-1)


def _true_friction(rng):
    fc = rng.uniform(1.0, 4.0, NJ)          # Coulomb  [Nm]
    fv = rng.uniform(0.4, 2.0, NJ)          # viscous  [Nm s/rad]
    return fc, fv


def _simulate(model, theta_true, fc, fv, q, qd, qdd, noise_nm, rng):
    tau = model.rnea(q, qd, qdd, theta=theta_true.reshape(NJ, PARAMS_PER_LINK))
    tau = tau + fc * np.tanh(qd / 0.02) + fv * qd
    return tau + rng.normal(0, noise_nm, tau.shape)


def self_test(args):
    rng = np.random.default_rng(args.seed)
    model = RobotModel()
    print("model source:", os.path.relpath(model.source, ROOT))
    print("CAD masses [kg]:", np.round(link_masses(model.theta_flat()), 3))

    print("\n[1] synthesising a 'real' robot (CAD is never the hardware)")
    theta_true = _perturb(model, rng)
    fc, fv = _true_friction(rng)
    dm = link_masses(theta_true) - link_masses(model.theta_flat())
    print("    mass error vs CAD [kg]:", np.round(dm, 3), " (max %.1f%%)"
          % (100 * np.max(np.abs(dm / link_masses(model.theta_flat())))))
    ok, _ = physically_consistent(theta_true)
    print("    truth physically consistent:", ok)

    print("\n[2] optimising the excitation trajectory")
    traj, cond, rank = optimise(model, harmonics=args.harmonics, f_base=args.f_base,
                                iters=args.iters, seed=args.seed)
    print("    period %.1f s, limits respected: %s" % (traj.period, traj.limits_ok()))

    print("\n[3] simulating a %.0f s measurement at %d Hz (noise %.2f Nm rms)"
          % (traj.period, args.rate, args.noise))
    n = int(traj.period * args.rate)
    t = np.linspace(0, traj.period, n, endpoint=False)
    q, qd, qdd = traj.sample(t)
    tau = _simulate(model, theta_true, fc, fv, q, qd, qdd, args.noise, rng)

    print("\n[4] identification")
    sigma = np.full(NJ, max(args.noise, 1e-3))
    res = identify(model, q, qd, qdd, tau, sigma=sigma)
    theta_p, alpha = project_consistent(model, res)
    res["theta"] = theta_p
    res["theta_inertial"] = theta_p[:NJ * PARAMS_PER_LINK]
    res["theta_friction"] = theta_p[NJ * PARAMS_PER_LINK:]
    res["consistent"] = physically_consistent(res["theta_inertial"])[0]
    if alpha < 1.0:
        print("    per-link projection onto the physically consistent set (mean alpha = %.2f)" % alpha)

    print("\n[5] validation on a HELD-OUT trajectory (different excitation, unseen)")
    traj2, _, _ = optimise(model, harmonics=args.harmonics, f_base=args.f_base,
                           iters=max(40, args.iters // 3), seed=args.seed + 991, verbose=False)
    t2 = np.linspace(0, traj2.period, n, endpoint=False)
    q2, qd2, qdd2 = traj2.sample(t2)
    tau2 = _simulate(model, theta_true, fc, fv, q2, qd2, qdd2, args.noise, rng)
    val = validate(model, res, q2, qd2, qdd2, tau2)
    print()
    print(report(res, val))

    fr = res["theta_friction"].reshape(NJ, -1)
    ferr = np.abs(fr[:, 0] - fc).max(), np.abs(fr[:, 1] - fv).max()
    print("\nFriction recovery: max |Fc err| = %.3f Nm, max |Fv err| = %.3f Nm s/rad"
          % ferr)

    improve = val["overall_before"] / max(val["overall_after"], 1e-12)
    passed = (val["overall_after"] < val["overall_before"]) and improve > 2.0 and res["consistent"]
    print("\n%s: held-out torque error %.3f -> %.3f Nm (%.1fx better)"
          % ("PASS" if passed else "FAIL", val["overall_before"], val["overall_after"], improve))

    if args.out:
        os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
        json.dump({"theta": res["theta"].tolist(), "names": res["names"],
                   "friction": to_impedance_friction(res),
                   "validation": {k: (v.tolist() if isinstance(v, np.ndarray) else v)
                                  for k, v in val.items()}},
                  open(args.out, "w"), indent=2)
        print("wrote", args.out)
    return 0 if passed else 1


def plan(args):
    model = RobotModel()
    traj, cond, rank = optimise(model, harmonics=args.harmonics, f_base=args.f_base,
                                iters=args.iters, seed=args.seed)
    os.makedirs(OUT_DIR, exist_ok=True)
    jp = os.path.join(OUT_DIR, "excitation.json")
    json.dump({"trajectory": traj.to_dict(), "cond": cond, "identifiable": rank},
              open(jp, "w"), indent=2)
    n = int(traj.period * args.rate)
    t = np.linspace(0, traj.period, n, endpoint=False)
    q, qd, qdd = traj.sample(t)
    cp = os.path.join(OUT_DIR, "excitation_setpoints.csv")
    with open(cp, "w") as f:
        f.write("t," + ",".join("q%d" % (i + 1) for i in range(NJ)) + "," +
                ",".join("qd%d" % (i + 1) for i in range(NJ)) + "," +
                ",".join("qdd%d" % (i + 1) for i in range(NJ)) + "\n")
        for k in range(n):
            f.write("%.6f," % t[k] + ",".join("%.9g" % v for v in
                    np.concatenate([q[k], qd[k], qdd[k]])) + "\n")
    print("cond(Y) = %.1f over %d identifiable directions" % (cond, rank))
    print("wrote", jp)
    print("wrote", cp, "(%d samples, %.1f s at %d Hz)" % (n, traj.period, args.rate))
    print("\nRun it on the robot inside the safety envelope, log q/qd/tau at 1 kHz,")
    print("then:  python3 sysid/run_sysid.py --fit run/sysid/measured.csv")
    return 0


def fit(args):
    model = RobotModel()
    data = np.loadtxt(args.fit, delimiter=",", skiprows=1)
    q, qd, qdd, tau = data[:, 1:7], data[:, 7:13], data[:, 13:19], data[:, 19:25]
    print("loaded %d samples from %s" % (len(data), args.fit))
    cut = int(0.75 * len(data))
    sigma = np.std(tau[:200] - model.rnea(q[:200], qd[:200], qdd[:200]), axis=0)
    sigma = np.maximum(sigma, 1e-3)
    res = identify(model, q[:cut], qd[:cut], qdd[:cut], tau[:cut], sigma=sigma)
    theta_p, alpha = project_consistent(model, res)
    res["theta"] = theta_p
    res["theta_inertial"] = theta_p[:NJ * PARAMS_PER_LINK]
    res["theta_friction"] = theta_p[NJ * PARAMS_PER_LINK:]
    res["consistent"] = physically_consistent(res["theta_inertial"])[0]
    val = validate(model, res, q[cut:], qd[cut:], qdd[cut:], tau[cut:])
    print()
    print(report(res, val))
    os.makedirs(OUT_DIR, exist_ok=True)
    out = args.out or os.path.join(OUT_DIR, "identified.json")
    json.dump({"theta": res["theta"].tolist(), "names": res["names"],
               "friction": to_impedance_friction(res)}, open(out, "w"), indent=2)
    print("\nwrote", out)
    print("Apply the friction to the running controller with:")
    print("  python3 sysid/apply_friction.py", out)
    return 0


def main():
    ap = argparse.ArgumentParser(description="eRoBo system identification")
    ap.add_argument("--self-test", action="store_true", help="ground-truth validation, no hardware")
    ap.add_argument("--plan", action="store_true", help="generate an excitation trajectory")
    ap.add_argument("--fit", metavar="CSV", help="fit measured data")
    ap.add_argument("--harmonics", type=int, default=5)
    ap.add_argument("--f-base", type=float, default=0.1, help="fundamental frequency [Hz]")
    ap.add_argument("--rate", type=int, default=200, help="sample rate [Hz]")
    ap.add_argument("--iters", type=int, default=150)
    ap.add_argument("--noise", type=float, default=0.5, help="self-test torque noise [Nm rms]")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--out", help="output JSON")
    a = ap.parse_args()
    if a.fit:
        return fit(a)
    if a.plan:
        return plan(a)
    return self_test(a)


if __name__ == "__main__":
    sys.exit(main())
