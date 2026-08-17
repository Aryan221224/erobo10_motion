// test_impedance.cpp -- unit tests for the impedance control layer (Phase 0).
//
// Verifies the control law itself, not the drives: equilibrium behaviour, spring
// rates, tool-frame anisotropy, the J^T wrench mapping, nullspace projection,
// torque clamping, friction smoothness and the validation helpers.
#include <cmath>
#include <cstdio>
#include <string>
#include <vector>

#include "erm/impedance.hpp"

using namespace erm;

static int g_fail = 0;
static void check(bool ok, const std::string& name) {
    std::printf("  %s  %s\n", ok ? "PASS" : "FAIL", name.c_str());
    if (!ok) ++g_fail;
}
static bool close(double a, double b, double tol) { return std::fabs(a - b) <= tol; }

int main() {
    std::printf("== impedance control ==\n");
    const JVec6 q{0.2, -0.4, 0.8, 0.1, 0.6, -0.3};
    const JVec6 zero{};
    ImpedanceGains g;   // defaults

    // [1] At equilibrium with zero velocity the law reduces to gravity compensation.
    {
        ImpedanceGains g0 = g;
        JVec6 tau = jointImpedanceTorque(q, zero, q, zero, g0);
        JVec6 tg = gravityTorque(q);
        bool ok = true;
        for (int i = 0; i < NJ; ++i) ok = ok && close(tau[i], tg[i], 1e-9);
        check(ok, "joint impedance at equilibrium == gravity torque");
    }

    // [2] Spring rate: a joint displacement produces Kp * error restoring torque.
    {
        JVec6 qd_des = q; qd_des[2] += 0.10;                 // 0.1 rad below the target
        JVec6 tau = jointImpedanceTorque(q, zero, qd_des, zero, g);
        JVec6 tg = gravityTorque(q);
        double got = tau[2] - tg[2], want = g.kp[2] * 0.10;
        check(close(got, want, 1e-9), "joint spring rate matches Kp (" + std::to_string(got) + " Nm)");
    }

    // [3] Damping opposes velocity.
    {
        JVec6 qd{0, 0, 0.5, 0, 0, 0};
        JVec6 tau = jointImpedanceTorque(q, qd, q, zero, g);
        JVec6 tg = gravityTorque(q);
        double got = tau[2] - tg[2], want = -g.kd[2] * 0.5;
        check(close(got, want, 1e-9), "joint damping opposes motion (" + std::to_string(got) + " Nm)");
    }

    // [4] Torque clamp holds at the configured fraction of the effort limit.
    {
        ImpedanceGains gh = g;
        for (int i = 0; i < NJ; ++i) gh.kp[i] = 1e6;          // absurd gains
        gh.tau_frac = 0.5;
        JVec6 far = q; for (int i = 0; i < NJ; ++i) far[i] += 1.0;
        JVec6 tau = jointImpedanceTorque(q, zero, far, zero, gh);
        const double* lim = jointEffortMax();
        bool ok = true;
        for (int i = 0; i < NJ; ++i) ok = ok && std::fabs(tau[i]) <= 0.5 * lim[i] + 1e-9;
        check(ok, "torque clamped to tau_frac * effort limit");
    }

    // [5] Cartesian: at the current pose with zero error, only gravity remains.
    {
        Mat4 T = forwardKinematics(q);
        std::array<double, 6> vz{};
        JVec6 tau = cartesianImpedanceTorque(q, zero, T.pos(), T.rot(), vz, g);
        JVec6 tg = gravityTorque(q);
        bool ok = true;
        for (int i = 0; i < NJ; ++i) ok = ok && close(tau[i], tg[i], 1e-7);
        check(ok, "Cartesian impedance at zero pose error == gravity torque");
    }

    // [6] A tool-frame +Z offset produces a wrench of kx[2]*e along tool Z, and
    //     tau = J^T F exactly.
    {
        Mat4 T = forwardKinematics(q);
        Mat3 R = T.rot();
        const double e = 0.005;                               // 5 mm along tool +Z
        Vec3 p_d = T.pos() + R * Vec3{0, 0, e};
        std::array<double, 6> vz{}, F{};
        JVec6 tau = cartesianImpedanceTorque(q, zero, p_d, R, vz, g, Mat4::identity(),
                                             nullptr, 0.0, {0, 0, 0}, nullptr, &F);
        Vec3 f_tool = R.transpose() * Vec3{F[0], F[1], F[2]};
        check(close(f_tool.z, g.kx[2] * e, 1e-6) && close(f_tool.x, 0, 1e-6) && close(f_tool.y, 0, 1e-6),
              "tool-frame +Z error -> pure tool +Z force (" + std::to_string(f_tool.z) + " N)");

        auto J = jacobianAt(q, T.pos());
        JVec6 tg = gravityTorque(q);
        bool ok = true;
        for (int c = 0; c < NJ; ++c) {
            double s = 0; for (int r = 0; r < 6; ++r) s += J[r][c] * F[r];
            ok = ok && close(tau[c] - tg[c], s, 1e-7);
        }
        check(ok, "tau = J^T F + gravity (wrench mapping exact)");
    }

    // [7] Per-axis anisotropy -- the property insertion needs: stiff lateral,
    //     compliant axial. Equal displacements must give unequal forces.
    {
        Mat4 T = forwardKinematics(q);
        Mat3 R = T.rot();
        const double e = 0.004;
        std::array<double, 6> vz{}, Fx{}, Fz{};
        cartesianImpedanceTorque(q, zero, T.pos() + R * Vec3{e, 0, 0}, R, vz, g,
                                 Mat4::identity(), nullptr, 0.0, {0, 0, 0}, nullptr, &Fx);
        cartesianImpedanceTorque(q, zero, T.pos() + R * Vec3{0, 0, e}, R, vz, g,
                                 Mat4::identity(), nullptr, 0.0, {0, 0, 0}, nullptr, &Fz);
        double lat = norm(Vec3{Fx[0], Fx[1], Fx[2]});
        double ax = norm(Vec3{Fz[0], Fz[1], Fz[2]});
        check(close(lat / ax, g.kx[0] / g.kx[2], 1e-6),
              "lateral/axial stiffness ratio = " + std::to_string(lat / ax) + " (commanded " +
                  std::to_string(g.kx[0] / g.kx[2]) + ")");
    }

    // [8] Orientation error produces a moment, not a force.
    {
        Mat4 T = forwardKinematics(q);
        Mat3 R = T.rot();
        Mat3 R_d = R * rotVecToMat3(Vec3{0, 0, 0.02});        // 20 mrad about tool Z
        std::array<double, 6> vz{}, F{};
        cartesianImpedanceTorque(q, zero, T.pos(), R_d, vz, g, Mat4::identity(),
                                 nullptr, 0.0, {0, 0, 0}, nullptr, &F);
        Vec3 m_tool = R.transpose() * Vec3{F[3], F[4], F[5]};
        check(norm(Vec3{F[0], F[1], F[2]}) < 1e-6 && close(m_tool.z, g.kx[5] * 0.02, 1e-4),
              "orientation error -> pure tool +Z moment (" + std::to_string(m_tool.z) + " Nm)");
    }

    // [9] Nullspace projector. For a NON-REDUNDANT 6-DOF arm away from a
    //     singularity, J is square and full rank, so N = I - J^T(JJ^T)^-1 J is
    //     exactly zero: the posture torque MUST be annihilated, not passed
    //     through. Anything that leaks is the lambda-damping artifact, and it
    //     must shrink as lambda shrinks.
    {
        Mat4 T = forwardKinematics(q);
        JVec6 posture{0, 0, 0, 0, 0, 0};
        std::array<double, 6> vz{};
        auto residual = [&](double lam) {
            ImpedanceGains gn = g; gn.k_null = 20.0; gn.d_null = 0.0;
            gn.tau_frac = 10.0; gn.lambda = lam;                 // avoid clamping
            JVec6 t0 = cartesianImpedanceTorque(q, zero, T.pos(), T.rot(), vz, gn);
            JVec6 t1 = cartesianImpedanceTorque(q, zero, T.pos(), T.rot(), vz, gn,
                                                Mat4::identity(), &posture);
            double dn = 0; for (int i = 0; i < NJ; ++i) { double d = t1[i] - t0[i]; dn += d * d; }
            return std::sqrt(dn);
        };
        double tp = 0;
        for (int i = 0; i < NJ; ++i) { double t = 20.0 * (0.0 - q[i]); tp += t * t; }
        tp = std::sqrt(tp);
        const double r_big = residual(0.05), r_small = residual(0.005);
        check(r_big < 0.10 * tp,
              "nullspace of a full-rank 6-DOF Jacobian is empty: posture torque suppressed " +
                  std::to_string(100 * (1 - r_big / tp)) + "%");
        check(r_small < r_big,
              "residual is the damping artifact and shrinks with lambda (" +
                  std::to_string(r_big) + " -> " + std::to_string(r_small) + " Nm)");
    }

    // [9b] Near a singularity the Jacobian loses rank, a real nullspace opens up,
    //      and the posture term becomes active -- which is when it is wanted.
    {
        JVec6 qs{0.0, 0.0, 0.0, 0.0, 0.0, 0.0};                  // outstretched: wrist/elbow aligned
        Mat4 Ts = forwardKinematics(qs);
        JVec6 posture{0.3, 0.3, 0.3, 0.3, 0.3, 0.3};
        std::array<double, 6> vz{};
        ImpedanceGains gn = g; gn.k_null = 20.0; gn.d_null = 0.0; gn.tau_frac = 10.0;
        JVec6 t0 = cartesianImpedanceTorque(qs, zero, Ts.pos(), Ts.rot(), vz, gn);
        JVec6 t1 = cartesianImpedanceTorque(qs, zero, Ts.pos(), Ts.rot(), vz, gn,
                                            Mat4::identity(), &posture);
        double dn = 0; for (int i = 0; i < NJ; ++i) { double d = t1[i] - t0[i]; dn += d * d; }
        dn = std::sqrt(dn);
        auto Js = jacobianAt(qs, Ts.pos());
        check(dn > 1e-9 && manipulability(Js) < manipulability(jacobianAt(q, forwardKinematics(q).pos())),
              "near singularity a nullspace opens and posture control engages (|dtau|=" +
                  std::to_string(dn) + " Nm)");
    }

    // [10] Task compliance is symmetric, and predicted deflection follows the push.
    {
        auto C = taskCompliance(q, g.kp);
        bool sym = true;
        for (int i = 0; i < 6; ++i) for (int j = 0; j < 6; ++j) sym = sym && close(C[i][j], C[j][i], 1e-12);
        std::array<double, 6> F{10, 0, 0, 0, 0, 0};           // 10 N along base +X
        auto dx = predictDeflection(q, g.kp, F);
        check(sym && dx[0] > 0, "task compliance symmetric; 10 N push deflects " +
                                    std::to_string(dx[0] * 1000) + " mm along +X");
    }

    // [11] Friction model: continuous through zero, saturates to Coulomb.
    {
        FrictionParams f; for (int i = 0; i < NJ; ++i) { f.fc[i] = 2.0; f.fv[i] = 0.5; }
        JVec6 a{}, b{}; a[0] = -1e-6; b[0] = 1e-6;
        JVec6 ta = frictionCompensation(a, f), tb = frictionCompensation(b, f);
        JVec6 hi{}; hi[0] = 5.0;
        JVec6 th = frictionCompensation(hi, f);
        check(std::fabs(tb[0] - ta[0]) < 1e-3 && close(th[0], 2.0 + 0.5 * 5.0, 1e-6),
              "friction continuous at zero crossing, Coulomb+viscous at speed");
    }

    // [12] Hand-guide force: zero residual -> zero force; a residual maps to a
    //      sensible force magnitude at the TCP.
    {
        JVec6 r0{};
        check(close(handGuideForce(q, r0), 0.0, 1e-9), "zero gravity residual -> zero hand-guide force");
        JVec6 r1{}; r1[1] = 10.0;                              // 10 Nm left on J2
        double F = handGuideForce(q, r1);
        check(F > 0.5 && F < 500.0, "10 Nm J2 residual -> " + std::to_string(F) + " N at the TCP");
    }

    std::printf(g_fail ? "\nIMPEDANCE: %d FAILURES\n" : "\nIMPEDANCE OK\n", g_fail);
    return g_fail ? 1 : 0;
}
