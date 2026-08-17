// erm/impedance.hpp -- joint & Cartesian impedance control (CiA-402 CST / torque mode).
//
// WHY THIS EXISTS
//   Position-mode (CSP) control makes the arm stiff: it rejects contact instead of
//   absorbing it. Every contact-rich capability the platform wants -- quality
//   hand-guiding, sensitive contact detection, compliant collision reaction,
//   bilateral haptic teleoperation, and insertion under tolerance stack-up --
//   needs the arm to behave like a programmable spring-damper about a moving
//   equilibrium instead. That is impedance control, and it requires direct torque
//   commands (0x6071) in Cyclic Synchronous Torque mode, which the EtherCAT node
//   already switches to for freedrive.
//
// THE LAW
//   joint:      tau = Kp (q_d - q) + Kd (qd_d - qd) + tau_gravity + tau_friction
//   Cartesian:  tau = J^T ( Kx dx + Dx dxdot ) + tau_gravity + tau_friction + tau_null
//
//   Cartesian stiffness is expressed PER AXIS IN THE TOOL FRAME, because that is
//   what contact tasks need: an insertion wants stiff lateral (to keep alignment)
//   and compliant axial (to absorb depth error). A single scalar stiffness cannot
//   express that.
//
// SAFETY
//   Every torque returned here is clamped to a fraction of the per-joint effort
//   limit. This clamp is a CONTROL limit, not a safety function -- the independent
//   safety monitor (safety.hpp) still runs on measured state at 1 kHz and can
//   latch a protective stop that this controller cannot override.
//
// Header-only, no allocation in the hot path except the 6x6 solves (bounded).
#pragma once
#include <array>
#include <cmath>
#include <cstdint>
#include <vector>

#include "erm/dynamics.hpp"
#include "erm/erobo10_dh.hpp"
#include "erm/kinematics.hpp"
#include "erm/linalg.hpp"

namespace erm {

enum ImpMode : uint32_t { IMP_OFF = 0, IMP_JOINT = 1, IMP_CART = 2 };

using JVec6 = std::array<double, NJ>;
using Jac = std::array<std::array<double, NJ>, 6>;

// ---------------------------------------------------------------------------
// Friction model. Coulomb + viscous, with an optional Stribeck term for the
// low-velocity regime. Parameters come from system identification (sysid/);
// zero-initialised means "no compensation", which is the safe default.
struct FrictionParams {
    double fc[NJ]{};      // Coulomb  [Nm]
    double fv[NJ]{};      // viscous  [Nm s/rad]
    double fs[NJ]{};      // Stribeck (static-minus-Coulomb) [Nm]
    double vs[NJ]{};      // Stribeck velocity [rad/s]; <=0 disables the term
    double eps = 0.02;    // smoothing width [rad/s] -- see smoothSign()
};

// A hard sign() at zero velocity makes a torque controller chatter: the command
// flips full-scale between servo cycles around standstill. tanh gives the same
// asymptotic behaviour with a continuous crossing.
inline double smoothSign(double v, double eps) {
    return (eps > 1e-12) ? std::tanh(v / eps) : (v > 0 ? 1.0 : (v < 0 ? -1.0 : 0.0));
}

inline JVec6 frictionCompensation(const JVec6& qd, const FrictionParams& f) {
    JVec6 tau{};
    for (int i = 0; i < NJ; ++i) {
        const double s = smoothSign(qd[i], f.eps);
        double t = f.fc[i] * s + f.fv[i] * qd[i];
        if (f.vs[i] > 1e-9)                       // Stribeck: extra break-away torque near zero
            t += f.fs[i] * s * std::exp(-std::fabs(qd[i]) / f.vs[i]);
        tau[i] = t;
    }
    return tau;
}

// ---------------------------------------------------------------------------
struct ImpedanceGains {
    // Joint-space
    double kp[NJ]{60, 60, 40, 20, 20, 12};        // [Nm/rad]
    double kd[NJ]{6, 6, 4, 2, 2, 1.2};            // [Nm s/rad]
    // Cartesian, TOOL frame: 0..2 translation [N/m], 3..5 rotation [Nm/rad]
    double kx[6]{1500, 1500, 300, 40, 40, 40};
    double dx[6]{80, 80, 35, 6, 6, 6};
    // Nullspace posture (redundancy / elbow placement).
    // NOTE for a 6-DOF arm: away from singularities J is square and full rank, so
    // J^T (J J^T)^-1 J = I and the projector N = I - that is EXACTLY ZERO -- there
    // is no nullspace to exploit and the posture term correctly vanishes. It only
    // becomes active as J loses rank near a singularity, where a real nullspace
    // opens up; that is precisely when posture control is wanted. The small
    // residual seen away from singularities is the damping (lambda) artifact.
    double k_null = 4.0;
    double d_null = 0.8;
    // Torque clamp as a fraction of jointEffortMax(). Control limit, not safety.
    double tau_frac = 0.6;
    // Damped-pseudo-inverse damping for the nullspace projector.
    double lambda = 0.05;
};

// Clamp to +/- tau_frac * effort limit. Returns true if any joint was clamped
// (the caller should log this: sustained clamping means the gains are infeasible).
inline bool clampTorques(JVec6& tau, double frac) {
    const double* lim = jointEffortMax();
    bool clamped = false;
    for (int i = 0; i < NJ; ++i) {
        const double m = std::fabs(frac) * lim[i];
        if (tau[i] > m) { tau[i] = m; clamped = true; }
        else if (tau[i] < -m) { tau[i] = -m; clamped = true; }
    }
    return clamped;
}

// ---------------------------------------------------------------------------
// Joint-space impedance. The arm behaves as an independent spring-damper per
// joint about (q_d, qd_d), floating on gravity compensation.
inline JVec6 jointImpedanceTorque(const JVec6& q, const JVec6& qd,
                                  const JVec6& q_d, const JVec6& qd_d,
                                  const ImpedanceGains& g,
                                  double payload = 0.0,
                                  const Vec3a& cog = {0, 0, 0},
                                  const FrictionParams* fric = nullptr) {
    JVec6 tau = gravityTorque(q, payload, cog);
    for (int i = 0; i < NJ; ++i)
        tau[i] += g.kp[i] * (q_d[i] - q[i]) + g.kd[i] * (qd_d[i] - qd[i]);
    if (fric) {
        const JVec6 tf = frictionCompensation(qd, *fric);
        for (int i = 0; i < NJ; ++i) tau[i] += tf[i];
    }
    clampTorques(tau, g.tau_frac);
    return tau;
}

// ---------------------------------------------------------------------------
// Cartesian impedance about a desired TCP pose, with per-axis TOOL-frame gains.
//
//   p_d, R_d   desired TCP pose (base frame)
//   v_d        desired TCP twist [vx,vy,vz, wx,wy,wz] (base frame); usually zero
//   tool       T_flange->tcp (identity = control the flange)
//   q_posture  nullspace posture target
//
// Errors are rotated into the tool frame, scaled by the per-axis gains there, and
// the resulting wrench is rotated back to base before J^T maps it to torque.
inline JVec6 cartesianImpedanceTorque(const JVec6& q, const JVec6& qd,
                                      const Vec3& p_d, const Mat3& R_d,
                                      const std::array<double, 6>& v_d,
                                      const ImpedanceGains& g,
                                      const Mat4& tool = Mat4::identity(),
                                      const JVec6* q_posture = nullptr,
                                      double payload = 0.0,
                                      const Vec3a& cog = {0, 0, 0},
                                      const FrictionParams* fric = nullptr,
                                      std::array<double, 6>* wrench_out = nullptr) {
    // --- current TCP pose and Jacobian at the TCP -----------------------------
    const Mat4 T_tcp = forwardKinematics(q) * tool;
    const Vec3 p = T_tcp.pos();
    const Mat3 R = T_tcp.rot();
    const Jac J = jacobianAt(q, p);

    // --- current TCP twist ----------------------------------------------------
    std::array<double, 6> v{};
    for (int r = 0; r < 6; ++r) { double s = 0; for (int c = 0; c < NJ; ++c) s += J[r][c] * qd[c]; v[r] = s; }

    // --- pose error, expressed in the TOOL frame ------------------------------
    const Vec3 e_p_base = p_d - p;
    const Vec3 e_r_base = orientationError(R, R_d);          // rotation vector, base frame
    const Mat3 Rt = R.transpose();
    const Vec3 e_p = Rt * e_p_base;
    const Vec3 e_r = Rt * e_r_base;
    const Vec3 ev_base{v_d[0] - v[0], v_d[1] - v[1], v_d[2] - v[2]};
    const Vec3 ew_base{v_d[3] - v[3], v_d[4] - v[4], v_d[5] - v[5]};
    const Vec3 e_v = Rt * ev_base;
    const Vec3 e_w = Rt * ew_base;

    // --- wrench in the tool frame, then back to base --------------------------
    const Vec3 f_tool{g.kx[0] * e_p.x + g.dx[0] * e_v.x,
                      g.kx[1] * e_p.y + g.dx[1] * e_v.y,
                      g.kx[2] * e_p.z + g.dx[2] * e_v.z};
    const Vec3 m_tool{g.kx[3] * e_r.x + g.dx[3] * e_w.x,
                      g.kx[4] * e_r.y + g.dx[4] * e_w.y,
                      g.kx[5] * e_r.z + g.dx[5] * e_w.z};
    const Vec3 f = R * f_tool;
    const Vec3 m = R * m_tool;
    const std::array<double, 6> F{f.x, f.y, f.z, m.x, m.y, m.z};
    if (wrench_out) *wrench_out = F;

    // --- tau = J^T F + gravity ------------------------------------------------
    JVec6 tau = gravityTorque(q, payload, cog);
    for (int c = 0; c < NJ; ++c) { double s = 0; for (int r = 0; r < 6; ++r) s += J[r][c] * F[r]; tau[c] += s; }

    // --- nullspace posture: tau += N * (k(q_post - q) - d qd),
    //     N = I - J^T (J J^T + lambda^2 I)^-1 J   (damped, singularity-safe)
    if (q_posture) {
        JVec6 tau_p{};
        for (int i = 0; i < NJ; ++i) tau_p[i] = g.k_null * ((*q_posture)[i] - q[i]) - g.d_null * qd[i];
        std::vector<std::vector<double>> A(6, std::vector<double>(6, 0.0));
        for (int i = 0; i < 6; ++i)
            for (int j = 0; j < 6; ++j) {
                double s = 0; for (int k = 0; k < NJ; ++k) s += J[i][k] * J[j][k];
                A[i][j] = s + (i == j ? g.lambda * g.lambda : 0.0);
            }
        std::vector<double> Jtp(6, 0.0);
        for (int i = 0; i < 6; ++i) { double s = 0; for (int k = 0; k < NJ; ++k) s += J[i][k] * tau_p[k]; Jtp[i] = s; }
        std::vector<double> y;
        if (solveLinearSystem(A, Jtp, y)) {
            for (int c = 0; c < NJ; ++c) {
                double s = 0; for (int r = 0; r < 6; ++r) s += J[r][c] * y[r];
                tau[c] += tau_p[c] - s;                       // (I - J^T (JJ^T+l^2)^-1 J) tau_p
            }
        }
    }

    if (fric) {
        const JVec6 tf = frictionCompensation(qd, *fric);
        for (int i = 0; i < NJ; ++i) tau[i] += tf[i];
    }
    clampTorques(tau, g.tau_frac);
    return tau;
}

// ---------------------------------------------------------------------------
// VALIDATION HELPERS
//
// The task-space stiffness realised by a JOINT-space impedance law is
//     K_task = (J Kq^-1 J^T)^-1
// which is configuration dependent -- the same joint gains feel very different
// across the workspace. This is the quantity to compare against a force-gauge
// measurement ("commanded vs achieved endpoint stiffness"), and the reason a
// contact task should use Cartesian impedance rather than joint gains.
//
// Returns the 6x6 task-space COMPLIANCE C = J Kq^-1 J^T (base frame). Invert for
// stiffness; compliance is returned because it always exists (stiffness does not,
// at a singularity, which is itself the useful diagnostic).
inline std::array<std::array<double, 6>, 6> taskCompliance(const JVec6& q, const double kp[NJ],
                                                           const Mat4& tool = Mat4::identity()) {
    const Mat4 T = forwardKinematics(q) * tool;
    const Jac J = jacobianAt(q, T.pos());
    std::array<std::array<double, 6>, 6> C{};
    for (int i = 0; i < 6; ++i)
        for (int j = 0; j < 6; ++j) {
            double s = 0;
            for (int k = 0; k < NJ; ++k) if (kp[k] > 1e-12) s += J[i][k] * J[j][k] / kp[k];
            C[i][j] = s;
        }
    return C;
}

// Predicted static deflection of the TCP under an applied wrench, for a
// joint-impedance law: dx = C F. Compare against a dial-indicator measurement.
inline std::array<double, 6> predictDeflection(const JVec6& q, const double kp[NJ],
                                               const std::array<double, 6>& F,
                                               const Mat4& tool = Mat4::identity()) {
    const auto C = taskCompliance(q, kp, tool);
    std::array<double, 6> dx{};
    for (int i = 0; i < 6; ++i) { double s = 0; for (int j = 0; j < 6; ++j) s += C[i][j] * F[j]; dx[i] = s; }
    return dx;
}

// Gravity-compensation residual: the torque still required to hold the arm after
// the model's contribution is removed. With a perfect model this is zero; what is
// left is what the operator feels when hand-guiding. Report in Nm per joint.
inline JVec6 gravityResidual(const JVec6& q, const JVec6& tau_measured,
                             double payload = 0.0, const Vec3a& cog = {0, 0, 0}) {
    const JVec6 g = gravityTorque(q, payload, cog);
    JVec6 r{};
    for (int i = 0; i < NJ; ++i) r[i] = tau_measured[i] - g[i];
    return r;
}

// Equivalent force a human must apply at the TCP to hold the arm against a joint
// torque residual: f = (J^T)^+ tau, via the damped least-squares transpose.
// This is THE number that sells impedance control internally -- hand-guiding
// force before vs. after.
inline double handGuideForce(const JVec6& q, const JVec6& tau_residual,
                             const Mat4& tool = Mat4::identity(), double lambda = 0.05) {
    const Mat4 T = forwardKinematics(q) * tool;
    const Jac J = jacobianAt(q, T.pos());
    std::vector<std::vector<double>> A(6, std::vector<double>(6, 0.0));
    for (int i = 0; i < 6; ++i)
        for (int j = 0; j < 6; ++j) {
            double s = 0; for (int k = 0; k < NJ; ++k) s += J[i][k] * J[j][k];
            A[i][j] = s + (i == j ? lambda * lambda : 0.0);
        }
    std::vector<double> b(6, 0.0);
    for (int i = 0; i < 6; ++i) { double s = 0; for (int k = 0; k < NJ; ++k) s += J[i][k] * tau_residual[k]; b[i] = s; }
    std::vector<double> F;
    if (!solveLinearSystem(A, b, F)) return 0.0;
    return std::sqrt(F[0] * F[0] + F[1] * F[1] + F[2] * F[2]);
}

}  // namespace erm
