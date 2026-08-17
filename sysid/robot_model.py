#!/usr/bin/env python3
"""robot_model.py -- URDF kinematics + barycentric RNEA for system identification.

WHY BARYCENTRIC PARAMETERS
    Inverse dynamics is LINEAR in the "barycentric" (or standard) inertial
    parameters of each link:

        theta_i = [ m, h_x, h_y, h_z, Ixx, Ixy, Ixz, Iyy, Iyz, Izz ]
                    m = mass, h = m*c (first moment), I about the LINK ORIGIN

    so the whole model can be written  tau = Y(q, qd, qdd) * theta  and identified
    by least squares. That linearity is the entire reason identification is
    tractable; it is destroyed if you parameterise by (m, com, I_com) directly.

    The regressor Y is built NUMERICALLY here -- column k is RNEA evaluated with
    theta = e_k. Because RNEA is exactly linear in theta this is not an
    approximation, and it avoids pages of hand-derived symbolic terms that are
    very easy to get subtly wrong.

Everything is vectorised over samples: q/qd/qdd are (N, 6) and RNEA returns
(N, 6), so building a 60-column regressor over 20 000 samples costs 60 vectorised
passes, not 1.2 M scalar calls.

Cross-validated against the C++ erm::inverseDynamics -- see test_sysid.py.
"""
import os
import re
import xml.etree.ElementTree as ET

import numpy as np

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_URDF = os.path.join(ROOT, "robot", "erobo10.urdf")
# THE source of truth for dynamics: the auto-generated header the C++ control plane
# actually runs (erm/dynamics.hpp reads dynModel()). Its masses are the CAD values
# RESCALED to the measured 36.5 kg total, so they differ from the raw URDF -- which
# is exactly why identification must target this model, not the URDF.
DEFAULT_DYN_HPP = os.path.join(ROOT, "core", "include", "erm", "erobo10_dyn.hpp")
# Must match erm/dynamics.hpp exactly (it seeds the recursion with a_base = {0,0,9.81}).
# Using 9.80665 here instead costs ~0.03% -- small, but it would be silently absorbed
# into the identified parameters as a systematic bias, which is precisely the kind of
# error identification is supposed to remove.
GRAVITY = np.array([0.0, 0.0, -9.81])
NJ = 6
PARAMS_PER_LINK = 10


def _rpy(r, p, y):
    cr, sr, cp, sp, cy, sy = np.cos(r), np.sin(r), np.cos(p), np.sin(p), np.cos(y), np.sin(y)
    return np.array([[cy * cp, cy * sp * sr - sy * cr, cy * sp * cr + sy * sr],
                     [sy * cp, sy * sp * sr + cy * cr, sy * sp * cr - cy * sr],
                     [-sp,     cp * sr,                cp * cr]])


def _axis_rot(axis, q):
    """Rodrigues rotation about `axis` by angle array q -> (N,3,3)."""
    a = np.asarray(axis, float)
    a = a / np.linalg.norm(a)
    K = np.array([[0, -a[2], a[1]], [a[2], 0, -a[0]], [-a[1], a[0], 0]])
    q = np.atleast_1d(np.asarray(q, float))
    s, c = np.sin(q)[:, None, None], (1 - np.cos(q))[:, None, None]
    return np.eye(3)[None, :, :] + s * K[None] + c * (K @ K)[None]


def _skew(v):
    """v: (N,3) -> (N,3,3)"""
    N = v.shape[0]
    S = np.zeros((N, 3, 3))
    S[:, 0, 1] = -v[:, 2]; S[:, 0, 2] = v[:, 1]
    S[:, 1, 0] = v[:, 2];  S[:, 1, 2] = -v[:, 0]
    S[:, 2, 0] = -v[:, 1]; S[:, 2, 1] = v[:, 0]
    return S


def _cross(a, b):
    return np.cross(a, b)


class RobotModel:
    """Serial-chain model parsed from the URDF: kinematics + barycentric RNEA."""

    def __init__(self, urdf=DEFAULT_URDF, dyn_hpp=DEFAULT_DYN_HPP):
        """Kinematics + inertials are read from the generated dynamics header when
        available, so this model is identical BY CONSTRUCTION to the one the C++
        control plane runs. The URDF path is only a fallback."""
        if dyn_hpp and os.path.exists(dyn_hpp):
            self._from_dyn_hpp(dyn_hpp)
            self.source = dyn_hpp
            return
        self.source = urdf
        self._from_urdf(urdf)

    def _from_dyn_hpp(self, path):
        txt = open(path).read()
        body = txt[txt.index("static const DynLink M[6]"):]
        nums = lambda s: [float(x) for x in re.findall(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", s)]
        self.origin_R, self.origin_p, self.axis = [], [], []
        self.theta_urdf = np.zeros((NJ, PARAMS_PER_LINK))
        # each entry: { {R x9}, {p x3}, {axis x3}, mass, {com x3}, {I x9} }
        entries = re.findall(r"\{\s*\{([^{}]*)\}\s*,\s*\{([^{}]*)\}\s*,\s*\{([^{}]*)\}\s*,"
                             r"\s*([-+0-9.eE]+)\s*,\s*\{([^{}]*)\}\s*,\s*\{([^{}]*)\}\s*\}", body)
        assert len(entries) >= NJ, "could not parse %d DynLink entries from %s" % (NJ, path)
        for i, (R, p, ax, m, com, I) in enumerate(entries[:NJ]):
            self.origin_R.append(np.array(nums(R)).reshape(3, 3))
            self.origin_p.append(np.array(nums(p)))
            a = np.array(nums(ax)); self.axis.append(a / np.linalg.norm(a))
            mass = float(m)
            c = np.array(nums(com))
            Ic = np.array(nums(I)).reshape(3, 3)                       # about the COM
            Io = Ic + mass * (float(c @ c) * np.eye(3) - np.outer(c, c))   # -> link origin
            self.theta_urdf[i] = [mass, mass * c[0], mass * c[1], mass * c[2],
                                  Io[0, 0], Io[0, 1], Io[0, 2], Io[1, 1], Io[1, 2], Io[2, 2]]

    def _from_urdf(self, urdf):
        root = ET.parse(urdf).getroot()

        self.origin_R, self.origin_p, self.axis = [], [], []
        joints = [j for j in root.findall("joint") if j.get("type") in ("revolute", "continuous")]
        for j in joints[:NJ]:
            o = j.find("origin")
            xyz = np.array([float(v) for v in (o.get("xyz") or "0 0 0").split()])
            rpy = np.array([float(v) for v in (o.get("rpy") or "0 0 0").split()])
            ax = np.array([float(v) for v in j.find("axis").get("xyz").split()])
            self.origin_R.append(_rpy(*rpy))
            self.origin_p.append(xyz)
            self.axis.append(ax / np.linalg.norm(ax))
        assert len(self.origin_R) == NJ, "expected %d revolute joints, got %d" % (NJ, len(self.origin_R))

        # Link inertials, in the order the moving links appear (skip the base link).
        links = root.findall("link")
        self.theta_urdf = np.zeros((NJ, PARAMS_PER_LINK))
        moving = [l for l in links if l.find("inertial") is not None][1:NJ + 1]
        for i, l in enumerate(moving):
            inr = l.find("inertial")
            m = float(inr.find("mass").get("value"))
            o = inr.find("origin")
            c = np.array([float(v) for v in ((o.get("xyz") if o is not None else None) or "0 0 0").split()])
            rp = np.array([float(v) for v in ((o.get("rpy") if o is not None else None) or "0 0 0").split()])
            it = inr.find("inertia")
            Ic = np.array([[float(it.get("ixx")), float(it.get("ixy")), float(it.get("ixz"))],
                           [float(it.get("ixy")), float(it.get("iyy")), float(it.get("iyz"))],
                           [float(it.get("ixz")), float(it.get("iyz")), float(it.get("izz"))]])
            R = _rpy(*rp)
            Ic = R @ Ic @ R.T                                     # into the link frame
            Io = Ic + m * (float(c @ c) * np.eye(3) - np.outer(c, c))   # parallel axis -> link origin
            self.theta_urdf[i] = [m, m * c[0], m * c[1], m * c[2],
                                  Io[0, 0], Io[0, 1], Io[0, 2], Io[1, 1], Io[1, 2], Io[2, 2]]

    # ---- kinematics --------------------------------------------------------
    def joint_transforms(self, q):
        """q: (N,6) -> list of (R (N,3,3), p (3,)) for each joint's fixed origin * rotation."""
        q = np.atleast_2d(np.asarray(q, float))
        out = []
        for i in range(NJ):
            Rj = _axis_rot(self.axis[i], q[:, i])
            out.append((self.origin_R[i][None] @ Rj, self.origin_p[i]))
        return out

    def fk(self, q):
        """Flange pose. q: (N,6) -> (N,4,4)"""
        q = np.atleast_2d(np.asarray(q, float))
        N = q.shape[0]
        T = np.tile(np.eye(4), (N, 1, 1))
        for i in range(NJ):
            A = np.tile(np.eye(4), (N, 1, 1))
            A[:, :3, :3] = self.origin_R[i][None] @ _axis_rot(self.axis[i], q[:, i])
            A[:, :3, 3] = self.origin_p[i]
            T = T @ A
        return T

    # ---- dynamics ----------------------------------------------------------
    def rnea(self, q, qd, qdd, theta=None, gravity=GRAVITY):
        """Barycentric recursive Newton-Euler. All arrays (N,6); returns tau (N,6).

        theta: (6,10) barycentric parameters; defaults to the URDF values.
        Linear in theta -- which is what makes the regressor below exact.
        """
        q = np.atleast_2d(np.asarray(q, float))
        qd = np.atleast_2d(np.asarray(qd, float))
        qdd = np.atleast_2d(np.asarray(qdd, float))
        th = self.theta_urdf if theta is None else np.asarray(theta, float).reshape(NJ, PARAMS_PER_LINK)
        N = q.shape[0]

        R = []          # rotation from link i-1 frame to link i frame
        p = []          # origin of link i in link i-1 frame
        for i in range(NJ):
            R.append(self.origin_R[i][None] @ _axis_rot(self.axis[i], q[:, i]))
            p.append(np.tile(self.origin_p[i], (N, 1)))

        z = [np.tile(a, (N, 1)) for a in self.axis]
        w = np.zeros((N, 3)); wd = np.zeros((N, 3))
        a = np.tile(-gravity, (N, 1))            # seeding with -g folds gravity into the recursion
        W, WD, A = [], [], []
        for i in range(NJ):
            Rt = np.transpose(R[i], (0, 2, 1))   # parent -> child
            w_p = np.einsum("nij,nj->ni", Rt, w)
            wd_p = np.einsum("nij,nj->ni", Rt, wd)
            a_p = np.einsum("nij,nj->ni", Rt, a + _cross(wd, p[i]) + _cross(w, _cross(w, p[i])))
            zq = z[i] * qd[:, i:i + 1]
            w_i = w_p + zq
            wd_i = wd_p + z[i] * qdd[:, i:i + 1] + _cross(w_p, zq)
            W.append(w_i); WD.append(wd_i); A.append(a_p)
            w, wd, a = w_i, wd_i, a_p

        f = np.zeros((N, 3)); n = np.zeros((N, 3))
        tau = np.zeros((N, NJ))
        for i in range(NJ - 1, -1, -1):
            m = th[i, 0]
            h = th[i, 1:4]
            Io = np.array([[th[i, 4], th[i, 5], th[i, 6]],
                           [th[i, 5], th[i, 7], th[i, 8]],
                           [th[i, 6], th[i, 8], th[i, 9]]])
            wi, wdi, ai = W[i], WD[i], A[i]
            # Barycentric Newton-Euler (Khalil & Dombre): linear in (m, h, Io).
            F = m * ai + _cross(wdi, np.tile(h, (N, 1))) + _cross(wi, _cross(wi, np.tile(h, (N, 1))))
            M = (Io[None] @ wdi[:, :, None])[:, :, 0] + _cross(wi, (Io[None] @ wi[:, :, None])[:, :, 0]) \
                + _cross(np.tile(h, (N, 1)), ai)
            if i + 1 < NJ:
                Rc = R[i + 1]
                f_c = np.einsum("nij,nj->ni", Rc, f)
                n_c = np.einsum("nij,nj->ni", Rc, n)
                f = F + f_c
                n = M + n_c + _cross(p[i + 1], f_c)
            else:
                f, n = F, M
            tau[:, i] = np.einsum("ni,ni->n", n, z[i])
        return tau

    # ---- regressor ---------------------------------------------------------
    def regressor(self, q, qd, qdd, gravity=GRAVITY):
        """Y such that tau = Y @ theta_flat.  Returns (N*6, 60).

        Exact, because RNEA is linear in the barycentric parameters: column k is
        simply the model evaluated with theta = e_k.
        """
        q = np.atleast_2d(np.asarray(q, float))
        N = q.shape[0]
        n_par = NJ * PARAMS_PER_LINK
        Y = np.zeros((N * NJ, n_par))
        e = np.zeros((NJ, PARAMS_PER_LINK))
        for k in range(n_par):
            e.flat[:] = 0.0
            e.flat[k] = 1.0
            Y[:, k] = self.rnea(q, qd, qdd, theta=e, gravity=gravity).reshape(-1)
        return Y

    @staticmethod
    def friction_regressor(qd, stribeck=False, vs=0.1):
        """Columns for tau_f = Fc*sign(qd) + Fv*qd (+ Fs*sign(qd)*exp(-|qd|/vs)).

        Friction is per JOINT, so the block is block-diagonal in the stacked
        (N*6) torque vector. Returns (N*6, 6*ncol).
        """
        qd = np.atleast_2d(np.asarray(qd, float))
        N = qd.shape[0]
        ncol = 3 if stribeck else 2
        Yf = np.zeros((N * NJ, NJ * ncol))
        for j in range(NJ):
            rows = np.arange(N) * NJ + j
            s = np.tanh(qd[:, j] / 0.02)                 # same smooth sign as the controller
            Yf[rows, j * ncol + 0] = s
            Yf[rows, j * ncol + 1] = qd[:, j]
            if stribeck:
                Yf[rows, j * ncol + 2] = s * np.exp(-np.abs(qd[:, j]) / vs)
        return Yf

    def theta_flat(self):
        return self.theta_urdf.reshape(-1).copy()


def link_masses(theta_flat):
    return np.asarray(theta_flat).reshape(NJ, PARAMS_PER_LINK)[:, 0]


def physically_consistent(theta_flat, tol=-1e-9):
    """Check mass > 0 and inertia (about the COM) positive semi-definite.

    An identified parameter set that violates these is not a robot -- it will
    produce a plausible torque fit and then diverge the moment it is used in a
    simulator or a model-based controller.
    """
    th = np.asarray(theta_flat).reshape(NJ, PARAMS_PER_LINK)
    ok = True
    detail = []
    for i in range(NJ):
        m = th[i, 0]
        if m <= 0:
            ok = False
            detail.append("link %d: mass %.4f <= 0" % (i, m))
            continue
        c = th[i, 1:4] / m
        Io = np.array([[th[i, 4], th[i, 5], th[i, 6]],
                       [th[i, 5], th[i, 7], th[i, 8]],
                       [th[i, 6], th[i, 8], th[i, 9]]])
        Ic = Io - m * (float(c @ c) * np.eye(3) - np.outer(c, c))
        ev = np.linalg.eigvalsh(Ic)
        if ev.min() < tol:
            ok = False
            detail.append("link %d: I_com not PSD (min eig %.3e)" % (i, ev.min()))
        # triangle inequality on the principal moments
        a, b, cc = np.sort(ev)
        if a + b < cc - 1e-9:
            ok = False
            detail.append("link %d: principal moments violate the triangle inequality" % i)
    return ok, detail


if __name__ == "__main__":
    m = RobotModel()
    print("model source:", m.source)
    print("link masses [kg]:", np.round(link_masses(m.theta_flat()), 4))
    q = np.zeros((1, NJ))
    print("gravity torque at zero pose [Nm]:", np.round(m.rnea(q, q, q)[0], 3))
    ok, why = physically_consistent(m.theta_flat())
    print("URDF parameters physically consistent:", ok, why)
