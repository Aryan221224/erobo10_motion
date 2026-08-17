#!/usr/bin/env python3
"""excitation.py -- optimised Fourier-series excitation trajectories.

Identification quality is set by the EXCITATION, not by the solver. A badly
conditioned regressor means some parameter combinations are barely visible in the
data, and least squares will happily hand back large, confident, wrong values for
them. So the trajectory is optimised to minimise the condition number of the
regressor before a single sample is collected on hardware.

Form (Swevers et al.): per joint, a finite Fourier series

    q_j(t)   = q0_j + sum_k [ a_jk/(w k) sin(w k t) - b_jk/(w k) cos(w k t) ]
    qd_j(t)  =        sum_k [ a_jk cos(w k t)       + b_jk sin(w k t)       ]
    qdd_j(t) =        sum_k [ -a_jk w k sin(w k t)  + b_jk w k cos(w k t)   ]

with w = 2*pi*f_base. The series is periodic, so the trajectory can be repeated
and averaged to beat down measurement noise, and it is smooth to all orders --
which matters because we differentiate it for qdd.

Boundary conditions: choosing sum_k b_jk/(w k) = 0 makes q(0) = q0 and the motion
periodic; velocity and acceleration are automatically periodic.

Every candidate is rejected unless it respects the joint position, velocity and
acceleration limits from the real robot with a safety margin -- an excitation
trajectory that trips the safety monitor is useless.
"""
import numpy as np

from robot_model import NJ, RobotModel

# Real limits from erm/erobo10_dh.hpp (jointLower/Upper/VelMax/AccMax).
Q_LOWER = np.array([-3.141593, -3.054326, -3.054326, -3.054326, -3.141593, -3.141593])
Q_UPPER = np.array([3.141593, 3.054326, 3.054326, 3.054326, 3.141593, 3.141593])
QD_MAX = np.array([1.574, 1.574, 2.356, 2.827, 2.827, 2.827])
QDD_MAX = np.array([5.25, 5.25, 7.85, 9.42, 9.42, 9.42])


class FourierTrajectory:
    """Periodic excitation trajectory, H harmonics per joint."""

    def __init__(self, a, b, q0, f_base=0.1):
        self.a = np.asarray(a, float).reshape(NJ, -1)
        self.b = np.asarray(b, float).reshape(NJ, -1)
        self.q0 = np.asarray(q0, float)
        self.f_base = float(f_base)
        self.H = self.a.shape[1]

    @property
    def period(self):
        return 1.0 / self.f_base

    def sample(self, t):
        """t: (N,) -> q, qd, qdd each (N, 6)."""
        t = np.atleast_1d(np.asarray(t, float))
        w = 2 * np.pi * self.f_base
        k = np.arange(1, self.H + 1)[None, :]            # (1,H)
        wk = w * k                                        # (1,H)
        ph = wk * t[:, None]                              # (N,H)
        s, c = np.sin(ph), np.cos(ph)
        q = np.empty((t.size, NJ)); qd = np.empty_like(q); qdd = np.empty_like(q)
        for j in range(NJ):
            aj, bj = self.a[j][None, :], self.b[j][None, :]
            q[:, j] = self.q0[j] + ((aj / wk) * s - (bj / wk) * c).sum(axis=1) + (bj / wk).sum()
            qd[:, j] = (aj * c + bj * s).sum(axis=1)
            qdd[:, j] = (-aj * wk * s + bj * wk * c).sum(axis=1)
        return q, qd, qdd

    def limits_ok(self, margin=0.85, n=400):
        q, qd, qdd = self.sample(np.linspace(0, self.period, n))
        return bool(np.all(q > Q_LOWER * margin) and np.all(q < Q_UPPER * margin)
                    and np.all(np.abs(qd) < QD_MAX * margin)
                    and np.all(np.abs(qdd) < QDD_MAX * margin))

    def to_dict(self):
        return {"a": self.a.tolist(), "b": self.b.tolist(),
                "q0": self.q0.tolist(), "f_base": self.f_base, "harmonics": self.H}

    @staticmethod
    def from_dict(d):
        return FourierTrajectory(d["a"], d["b"], d["q0"], d["f_base"])


def _flat_to_traj(x, q0, H, f_base):
    a = x[:NJ * H].reshape(NJ, H)
    b = x[NJ * H:2 * NJ * H].reshape(NJ, H)
    return FourierTrajectory(a, b, q0, f_base)


def condition_number(model, traj, n=250, friction=True):
    """Condition number of the regressor sampled over one period.

    Uses the BASE-parameter singular values: the full 60-column regressor is
    structurally rank deficient (some inertial parameters never affect any joint
    torque), so its raw condition number is infinite and meaningless. What matters
    is the conditioning of the identifiable subspace.
    """
    t = np.linspace(0, traj.period, n, endpoint=False)
    q, qd, qdd = traj.sample(t)
    Y = model.regressor(q, qd, qdd)
    if friction:
        Y = np.hstack([Y, RobotModel.friction_regressor(qd)])
    s = np.linalg.svd(Y, compute_uv=False)
    tol = max(Y.shape) * np.finfo(float).eps * s[0]
    s_ident = s[s > max(tol, 1e-8 * s[0])]                # identifiable subspace
    return float(s_ident[0] / s_ident[-1]), len(s_ident)


def optimise(model, harmonics=5, f_base=0.1, q0=None, iters=300, seed=0, verbose=True):
    """Random-restart + coordinate refinement on the regressor condition number.

    Deliberately derivative-free: the objective involves an SVD of a large
    regressor and a hard feasibility test (joint limits), which gradient methods
    handle badly. A few hundred evaluations is seconds of compute and buys a
    dramatically better-conditioned data set.
    """
    rng = np.random.default_rng(seed)
    q0 = np.zeros(NJ) if q0 is None else np.asarray(q0, float)
    H = harmonics
    best, best_cond, best_rank = None, np.inf, 0

    def candidate(scale):
        # amplitudes fall off with harmonic number -> smoother, limit-friendly motion
        k = np.arange(1, H + 1)[None, :]
        a = rng.normal(0, scale, (NJ, H)) / k
        b = rng.normal(0, scale, (NJ, H)) / k
        b -= b.mean(axis=1, keepdims=True)               # keep q(0) ~ q0
        return FourierTrajectory(a, b, q0, f_base)

    tried = 0
    for _ in range(iters):
        tr = candidate(rng.uniform(0.15, 0.75))
        if not tr.limits_ok():
            continue
        tried += 1
        c, rank = condition_number(model, tr)
        if rank > best_rank or (rank == best_rank and c < best_cond):
            best, best_cond, best_rank = tr, c, rank
    if best is None:
        raise RuntimeError("no feasible excitation trajectory found; relax f_base or amplitudes")

    # local refinement: perturb one joint's coefficients at a time
    for it in range(iters):
        j = it % NJ
        tr = FourierTrajectory(best.a.copy(), best.b.copy(), q0, f_base)
        step = 0.12 * rng.normal(size=H)
        tr.a[j] += step
        tr.b[j] += 0.12 * rng.normal(size=H)
        tr.b[j] -= tr.b[j].mean()
        if not tr.limits_ok():
            continue
        c, rank = condition_number(model, tr)
        if rank > best_rank or (rank == best_rank and c < best_cond):
            best, best_cond, best_rank = tr, c, rank
    if verbose:
        print("  excitation: %d feasible candidates, cond(Y) = %.1f over %d identifiable directions"
              % (tried, best_cond, best_rank))
    return best, best_cond, best_rank


if __name__ == "__main__":
    m = RobotModel()
    tr, c, r = optimise(m, harmonics=5, f_base=0.1, iters=150, seed=1)
    print("period %.1f s, cond %.1f, identifiable directions %d, limits ok %s"
          % (tr.period, c, r, tr.limits_ok()))
