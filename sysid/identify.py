#!/usr/bin/env python3
"""identify.py -- weighted least squares identification of inertial + friction parameters.

THE PROBLEM WITH NAIVE LEAST SQUARES HERE
    The regressor is structurally rank deficient. For a 6R arm only ~36 of the 60
    inertial parameters (linear combinations called BASE parameters) affect joint
    torque at all; the rest are invisible no matter how good the excitation. Solving
    with a plain pinv() silently invents values for the invisible directions, and
    those values are then written into a simulator where they DO matter (they change
    the mass matrix seen by contact dynamics). The result is a model that fits the
    identification data beautifully and behaves wrongly in Isaac.

    So: solve in the identifiable subspace, and hold the unidentifiable directions
    at the CAD prior. That is the honest answer -- the data genuinely contains no
    information about them.

PHYSICAL CONSISTENCY
    An identified set with negative mass or a non-PSD inertia tensor is not a rigid
    body. Such a set can fit torque data well and then produce a divergent or
    non-physical simulation. We check, report, and optionally project back onto the
    feasible set by shrinking toward the prior until consistency is restored.
"""
import numpy as np

from robot_model import NJ, PARAMS_PER_LINK, RobotModel, physically_consistent


def build_regressor(model, q, qd, qdd, stribeck=False, vs=0.1):
    """[Y_inertial | Y_friction] and a label for each column."""
    Y = model.regressor(q, qd, qdd)
    Yf = RobotModel.friction_regressor(qd, stribeck=stribeck, vs=vs)
    names = []
    plabel = ["m", "hx", "hy", "hz", "Ixx", "Ixy", "Ixz", "Iyy", "Iyz", "Izz"]
    for i in range(NJ):
        names += ["L%d.%s" % (i + 1, p) for p in plabel]
    flabel = ["Fc", "Fv"] + (["Fs"] if stribeck else [])
    for j in range(NJ):
        names += ["J%d.%s" % (j + 1, f) for f in flabel]
    return np.hstack([Y, Yf]), names


def identify(model, q, qd, qdd, tau, stribeck=False, vs=0.1, sigma=None,
             ridge=1e-6, rcond=1e-6, verbose=True):
    """Weighted least squares in the identifiable subspace.

    sigma: per-joint torque noise std [Nm] for weighting; None = unweighted.
           Weighting matters when joints have very different torque scales --
           without it, J1/J2 (281 Nm) dominate and the wrist parameters are fit
           essentially to noise.
    Returns dict with theta_full, theta_prior, base-space info and fit stats.
    """
    Y, names = build_regressor(model, q, qd, qdd, stribeck=stribeck, vs=vs)
    n_in = NJ * PARAMS_PER_LINK
    nf = (3 if stribeck else 2) * NJ
    prior = np.concatenate([model.theta_flat(), np.zeros(nf)])
    tau_v = np.asarray(tau, float).reshape(-1)

    # ---- weighting ---------------------------------------------------------
    if sigma is None:
        w = np.ones(tau_v.size)
    else:
        s = np.asarray(sigma, float).reshape(NJ)
        w = 1.0 / np.tile(s, tau_v.size // NJ)
    Yw = Y * w[:, None]
    rw = (tau_v - Y @ prior) * w                      # fit the RESIDUAL from the prior

    # ---- identifiable subspace via SVD -------------------------------------
    U, S, Vt = np.linalg.svd(Yw, full_matrices=False)
    tol = max(S[0] * rcond, 1e-12)
    keep = S > tol
    n_base = int(keep.sum())
    Sinv = np.where(keep, S / (S ** 2 + ridge), 0.0)   # ridge only inside the kept subspace
    dtheta = Vt.T @ (Sinv * (U.T @ rw))
    theta = prior + dtheta

    # ---- report ------------------------------------------------------------
    pred0 = Y @ prior
    pred1 = Y @ theta
    rms0 = float(np.sqrt(np.mean((tau_v - pred0) ** 2)))
    rms1 = float(np.sqrt(np.mean((tau_v - pred1) ** 2)))
    ok, why = physically_consistent(theta[:n_in])
    if verbose:
        print("  identifiable directions: %d / %d columns" % (n_base, Y.shape[1]))
        print("  fit RMS: %.4f -> %.4f Nm" % (rms0, rms1))
        print("  physically consistent: %s%s" % (ok, "" if ok else " -- " + "; ".join(why)))
    return dict(theta=theta, theta_inertial=theta[:n_in], theta_friction=theta[n_in:],
                prior=prior, names=names, n_base=n_base, rms_prior=rms0, rms_fit=rms1,
                consistent=ok, consistency_detail=why, stribeck=stribeck, vs=vs)


def _link_consistent(theta_link):
    """Physical consistency of ONE link's 10 barycentric parameters."""
    th = np.asarray(theta_link, float).reshape(1, PARAMS_PER_LINK)
    full = np.tile(th, (NJ, 1)).reshape(-1)          # replicate: checker works per link
    m = th[0, 0]
    if m <= 0:
        return False
    c = th[0, 1:4] / m
    Io = np.array([[th[0, 4], th[0, 5], th[0, 6]],
                   [th[0, 5], th[0, 7], th[0, 8]],
                   [th[0, 6], th[0, 8], th[0, 9]]])
    Ic = Io - m * (float(c @ c) * np.eye(3) - np.outer(c, c))
    ev = np.linalg.eigvalsh(Ic)
    if ev.min() < -1e-9:
        return False
    a, b, cc = np.sort(ev)
    return bool(a + b >= cc - 1e-9)


def project_consistent(model, res, steps=60):
    """Restore physical consistency with the LIGHTEST possible touch.

    Two rules that matter:
      * Only INERTIAL parameters are projected. Friction is identified
        independently and extremely well; shrinking it because some link's
        inertia tensor came out slightly non-PSD would throw away the single most
        useful product of the whole procedure.
      * Shrinkage is PER LINK. One bad wrist tensor must not discard a good
        shoulder fit. Each link keeps the largest alpha that is still a valid
        rigid body.

    Returns (theta, mean_alpha_over_inconsistent_links).
    """
    prior, theta = res["prior"].copy(), res["theta"].copy()
    n_in = NJ * PARAMS_PER_LINK
    P = prior[:n_in].reshape(NJ, PARAMS_PER_LINK)
    T = theta[:n_in].reshape(NJ, PARAMS_PER_LINK)
    out = T.copy()
    alphas = []
    for i in range(NJ):
        if _link_consistent(T[i]):
            alphas.append(1.0)
            continue
        chosen = 0.0
        for a in np.linspace(1.0, 0.0, steps + 1)[1:]:
            cand = P[i] + a * (T[i] - P[i])
            if _link_consistent(cand):
                chosen = float(a)
                out[i] = cand
                break
        else:
            out[i] = P[i]
        if chosen == 0.0:
            out[i] = P[i]
        alphas.append(chosen)
    theta[:n_in] = out.reshape(-1)                    # friction block left untouched
    return theta, float(np.mean(alphas))


def validate(model, res, q, qd, qdd, tau, label="held-out"):
    """Torque prediction error on data NOT used for fitting -- the only number
    that means anything. Reported per joint and overall."""
    Y, _ = build_regressor(model, q, qd, qdd, stribeck=res["stribeck"], vs=res["vs"])
    tau_v = np.asarray(tau, float).reshape(-1)
    e0 = (tau_v - Y @ res["prior"]).reshape(-1, NJ)
    e1 = (tau_v - Y @ res["theta"]).reshape(-1, NJ)
    tv = tau_v.reshape(-1, NJ)
    scale = np.maximum(np.abs(tv).mean(axis=0), 1e-9)
    out = dict(label=label,
               rms_before=np.sqrt((e0 ** 2).mean(axis=0)),
               rms_after=np.sqrt((e1 ** 2).mean(axis=0)),
               pct_before=100 * np.sqrt((e0 ** 2).mean(axis=0)) / scale,
               pct_after=100 * np.sqrt((e1 ** 2).mean(axis=0)) / scale,
               overall_before=float(np.sqrt((e0 ** 2).mean())),
               overall_after=float(np.sqrt((e1 ** 2).mean())))
    return out


def report(res, val):
    lines = []
    lines.append("System identification report")
    lines.append("=" * 64)
    lines.append("identifiable directions : %d of %d columns" % (res["n_base"], len(res["names"])))
    lines.append("physically consistent   : %s" % res["consistent"])
    lines.append("")
    lines.append("Torque prediction error on the %s trajectory:" % val["label"])
    lines.append("  joint |   before        |   after         |  improvement")
    lines.append("  ------+-----------------+-----------------+-------------")
    for j in range(NJ):
        lines.append("   J%d   | %7.3f Nm %5.1f%% | %7.3f Nm %5.1f%% | %5.1fx"
                     % (j + 1, val["rms_before"][j], val["pct_before"][j],
                        val["rms_after"][j], val["pct_after"][j],
                        val["rms_before"][j] / max(val["rms_after"][j], 1e-12)))
    lines.append("  ------+-----------------+-----------------+-------------")
    lines.append("  all   | %7.3f Nm       | %7.3f Nm       | %5.1fx"
                 % (val["overall_before"], val["overall_after"],
                    val["overall_before"] / max(val["overall_after"], 1e-12)))
    lines.append("")
    fr = res["theta_friction"].reshape(NJ, -1)
    lines.append("Identified friction (Coulomb Fc [Nm], viscous Fv [Nm s/rad]):")
    for j in range(NJ):
        lines.append("   J%d  Fc = %7.3f   Fv = %7.3f" % (j + 1, fr[j, 0], fr[j, 1]))
    return "\n".join(lines)


def to_impedance_friction(res):
    """Identified friction -> the dict bridge/shm_layout.write_impedance() expects,
    so the controller can immediately use it for friction compensation."""
    fr = res["theta_friction"].reshape(NJ, -1)
    d = dict(on=True, eps=0.02,
             fc=fr[:, 0].tolist(), fv=fr[:, 1].tolist(),
             fs=(fr[:, 2].tolist() if fr.shape[1] > 2 else [0.0] * NJ),
             vs=([res["vs"]] * NJ if fr.shape[1] > 2 else [0.0] * NJ))
    return d
