#!/usr/bin/env python3
"""test_sysid.py -- regression tests for the system-identification pipeline.

The critical invariant is that the Python dynamics used for identification is the
SAME model the C++ control plane runs. If those drift apart, identification will
faithfully correct a model nobody uses.

    python3 test/test_sysid.py
"""
import os
import subprocess
import sys
import tempfile

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "sysid"))
from robot_model import NJ, PARAMS_PER_LINK, RobotModel, physically_consistent  # noqa: E402
from excitation import optimise, condition_number  # noqa: E402
from identify import identify, validate, project_consistent  # noqa: E402

FAILS = []
DUMPER_SRC = r"""
#include <cstdio>
#include "erm/dynamics.hpp"
using namespace erm;
int main(){ double v[18];
  while(scanf("%lf %lf %lf %lf %lf %lf %lf %lf %lf %lf %lf %lf %lf %lf %lf %lf %lf %lf",
    &v[0],&v[1],&v[2],&v[3],&v[4],&v[5],&v[6],&v[7],&v[8],&v[9],
    &v[10],&v[11],&v[12],&v[13],&v[14],&v[15],&v[16],&v[17])==18){
    std::array<double,6> q,qd,qdd;
    for(int i=0;i<6;i++){q[i]=v[i];qd[i]=v[6+i];qdd[i]=v[12+i];}
    auto t=inverseDynamics(q,qd,qdd);
    printf("%.17g %.17g %.17g %.17g %.17g %.17g\n",t[0],t[1],t[2],t[3],t[4],t[5]); } }
"""


def check(cond, name):
    print(("  PASS  " if cond else "  FAIL  ") + name)
    if not cond:
        FAILS.append(name)


def build_cpp_dumper():
    d = tempfile.mkdtemp(prefix="erobo_sysid_")
    src, exe = os.path.join(d, "dump.cpp"), os.path.join(d, "dump")
    open(src, "w").write(DUMPER_SRC)
    r = subprocess.run(["g++", "-std=c++17", "-O2", "-I" + os.path.join(ROOT, "core", "include"),
                        src, "-o", exe], capture_output=True, text=True)
    return exe if r.returncode == 0 else None


def main():
    print("== system identification ==")
    model = RobotModel()
    check(os.path.basename(model.source) == "erobo10_dyn.hpp",
          "model reads the generated header the C++ control plane uses")

    rng = np.random.default_rng(11)
    N = 250
    q = rng.uniform(-2.5, 2.5, (N, NJ))
    qd = rng.uniform(-2.0, 2.0, (N, NJ))
    qdd = rng.uniform(-4.0, 4.0, (N, NJ))

    # [1] Python RNEA == C++ inverseDynamics (the invariant that matters most).
    exe = build_cpp_dumper()
    if exe is None:
        check(False, "could not build the C++ dynamics dumper (need g++)")
    else:
        inp = "\n".join(" ".join("%.17g" % x for x in np.concatenate([q[i], qd[i], qdd[i]]))
                        for i in range(N))
        out = subprocess.run([exe], input=inp, capture_output=True, text=True).stdout.strip().split("\n")
        tau_cpp = np.array([[float(x) for x in l.split()] for l in out])
        err = np.abs(tau_cpp - model.rnea(q, qd, qdd)).max()
        check(err < 1e-9, "Python RNEA matches C++ inverseDynamics (max err %.2e Nm)" % err)

    # [2] The regressor is exactly linear in the barycentric parameters.
    Y = model.regressor(q[:60], qd[:60], qdd[:60])
    lin = np.abs((Y @ model.theta_flat()).reshape(60, NJ) - model.rnea(q[:60], qd[:60], qdd[:60])).max()
    check(lin < 1e-9, "regressor is exact: max |Y*theta - RNEA| = %.2e" % lin)

    # [3] Identifiable subspace has the textbook dimension for a 6R arm:
    #     36 base inertial parameters + 12 friction (Fc, Fv per joint) = 48.
    traj, cond, rank = optimise(model, harmonics=4, f_base=0.1, iters=60, seed=3, verbose=False)
    check(rank == 48, "identifiable directions = %d (expect 36 base inertial + 12 friction)" % rank)
    check(traj.limits_ok(), "excitation trajectory respects joint position/velocity/accel limits")
    check(cond < 1e4, "regressor condition number %.1f is usable" % cond)

    # [4] End-to-end recovery against a known ground truth.
    th_true = model.theta_flat().reshape(NJ, PARAMS_PER_LINK).copy()
    for i in range(NJ):
        th_true[i, 0] *= (1 + rng.normal(0, 0.06))
        th_true[i, 1:4] *= (1 + rng.normal(0, 0.06))
    fc_true = rng.uniform(1.0, 3.0, NJ)
    fv_true = rng.uniform(0.4, 1.5, NJ)
    t = np.linspace(0, traj.period, 1200, endpoint=False)
    qq, qdq, qddq = traj.sample(t)
    noise = 0.4
    tau = (model.rnea(qq, qdq, qddq, theta=th_true)
           + fc_true * np.tanh(qdq / 0.02) + fv_true * qdq
           + rng.normal(0, noise, (len(t), NJ)))
    res = identify(model, qq, qdq, qddq, tau, sigma=np.full(NJ, noise), verbose=False)
    theta_p, alpha = project_consistent(model, res)
    res["theta"] = theta_p
    res["theta_inertial"] = theta_p[:NJ * PARAMS_PER_LINK]
    res["theta_friction"] = theta_p[NJ * PARAMS_PER_LINK:]
    check(physically_consistent(res["theta_inertial"])[0],
          "identified parameters are a physically valid rigid body")

    fr = res["theta_friction"].reshape(NJ, -1)
    check(np.abs(fr[:, 0] - fc_true).max() < 0.35,
          "Coulomb friction recovered (max err %.3f Nm)" % np.abs(fr[:, 0] - fc_true).max())
    check(np.abs(fr[:, 1] - fv_true).max() < 0.35,
          "viscous friction recovered (max err %.3f Nm s/rad)" % np.abs(fr[:, 1] - fv_true).max())

    # [5] Held-out validation -- the only number that means anything.
    traj2, _, _ = optimise(model, harmonics=4, f_base=0.1, iters=40, seed=777, verbose=False)
    t2 = np.linspace(0, traj2.period, 1200, endpoint=False)
    q2, qd2, qdd2 = traj2.sample(t2)
    tau2 = (model.rnea(q2, qd2, qdd2, theta=th_true)
            + fc_true * np.tanh(qd2 / 0.02) + fv_true * qd2
            + rng.normal(0, noise, (len(t2), NJ)))
    val = validate(model, res, q2, qd2, qdd2, tau2)
    imp = val["overall_before"] / max(val["overall_after"], 1e-12)
    check(imp > 2.0, "held-out torque error %.3f -> %.3f Nm (%.1fx better)"
          % (val["overall_before"], val["overall_after"], imp))
    # The residual does NOT reach the raw noise floor, and should not be expected to:
    # per-link projection deliberately gives up some fit to keep every link a valid
    # rigid body, and this test uses a short, lightly-optimised excitation. Assert the
    # achievable bound and report the projection strength so the number is explained
    # rather than tuned away.
    check(val["overall_after"] < 4.0 * noise,
          "residual %.3f Nm within 4x the %.2f Nm noise floor (projection alpha = %.2f)"
          % (val["overall_after"], noise, alpha))

    print()
    if FAILS:
        print("SYSID: %d FAILURES" % len(FAILS))
        for f in FAILS:
            print("  - " + f)
        return 1
    print("SYSID OK -- model matches the control plane, regressor exact, parameters recovered")
    return 0


if __name__ == "__main__":
    sys.exit(main())
