// test_policy_rt.cpp -- unit tests for the policy -> real-time guard (Phase 4).
//
// These are the guarantees the deployment argument rests on, so they are tested
// directly: bounded authority, liveness, rate separation, and safety primacy.
#include <cmath>
#include <cstdio>
#include <limits>
#include <string>

#include "erm/policy_rt.hpp"

using namespace erm;

static int g_fail = 0;
static void check(bool ok, const std::string& name) {
    std::printf("  %s  %s\n", ok ? "PASS" : "FAIL", name.c_str());
    if (!ok) ++g_fail;
}

static PolicyRegion mk() {
    PolicyRegion p{};
    p.enabled = 1; p.rate_hz = 50.0; p.watchdog_ms = 100.0;
    auto d = defaultMaxStep();
    for (int i = 0; i < 6; ++i) p.max_step[i] = d[i];
    return p;
}

int main() {
    std::printf("== policy -> RT guard ==\n");
    const double dt = 1e-3;

    // [1] Disarmed policy produces no motion at all.
    {
        PolicyGuard g; g.reset(0.0);
        PolicyRegion p = mk(); p.enabled = 0;
        p.delta_pose[0] = 1.0; p.seq_count = 1;
        auto r = g.step(p, 0.0, dt, true);
        check(!r.active && r.delta[0] == 0.0, "disarmed policy commands nothing");
    }

    // [2] Rate separation: one 50 Hz command is spread over ~20 cycles of 1 kHz,
    //     and the total delivered equals the command (no gain, no loss).
    {
        PolicyGuard g; g.reset(0.0);
        PolicyRegion p = mk();
        p.delta_pose[0] = 0.001;            // 1 mm
        p.seq_count = 1;
        double total = 0, t = 0;
        int active = 0;
        for (int k = 0; k < 20; ++k, t += dt) {
            auto r = g.step(p, t, dt, true);
            total += r.delta[0];
            if (r.active) ++active;
        }
        check(std::fabs(total - 0.001) < 1e-9,
              "one 50 Hz command delivered exactly over 20 cycles (" +
                  std::to_string(total * 1000) + " mm)");
        check(active == 20, "command interpolated across every cycle, not stepped");
    }

    // [3] Bounded authority: an oversized command is clamped.
    {
        PolicyGuard g; g.reset(0.0);
        PolicyRegion p = mk();
        p.delta_pose[0] = 5.0;              // 5 m -- absurd
        p.seq_count = 1;
        auto r = g.step(p, 0.0, dt, true);
        double per_cycle_max = p.max_step[0] / (1.0 / (p.rate_hz * dt));
        check(r.clamped && r.delta[0] <= per_cycle_max + 1e-12,
              "5 m command clamped to the 2 mm axis limit");
    }

    // [4] NaN / Inf are faults, not commands.
    {
        PolicyGuard g; g.reset(0.0);
        PolicyRegion p = mk();
        p.delta_pose[1] = std::numeric_limits<double>::quiet_NaN();
        p.delta_pose[2] = std::numeric_limits<double>::infinity();
        p.seq_count = 1;
        auto r = g.step(p, 0.0, dt, true);
        check(r.clamped && r.delta[1] == 0.0 && std::isfinite(r.delta[2]),
              "NaN/Inf policy output rejected, not propagated to the drives");
    }

    // [5] Liveness: a policy that stops writing decays to zero and stays there.
    {
        PolicyGuard g; g.reset(0.0);
        PolicyRegion p = mk();
        p.delta_pose[0] = 0.001; p.seq_count = 1;
        double t = 0;
        for (int k = 0; k < 50; ++k, t += dt) g.step(p, t, dt, true);   // 50 ms of life
        bool went_stale = false; double late = 0;
        for (int k = 0; k < 400; ++k, t += dt) {                        // then silence
            auto r = g.step(p, t, dt, true);
            if (r.stale) went_stale = true;
            if (k > 350) late += std::fabs(r.delta[0]);
        }
        check(went_stale, "watchdog fires when the policy stops writing");
        check(late == 0.0, "commanded motion decays to exactly zero and holds");
    }

    // [6] Safety primacy: the monitor blocks motion and the block is counted.
    {
        PolicyGuard g; g.reset(0.0);
        PolicyRegion p = mk();
        p.delta_pose[0] = 0.001; p.seq_count = 1;
        auto r = g.step(p, 0.0, dt, false);                             // safety says no
        check(r.blocked && r.delta[0] == 0.0, "safety monitor blocks policy motion");
        check(g.interventions() == 1, "intervention counted for the training metric");
        // ... and stays blocked while the condition persists
        p.seq_count = 2;
        double t = dt; bool moved = false;
        for (int k = 0; k < 30; ++k, t += dt) {
            auto s = g.step(p, t, dt, false);
            if (s.delta[0] != 0.0) moved = true;
        }
        check(!moved, "policy cannot drive through a persistent safety block");
    }

    // [7] Recovery: after the safety condition clears and the policy writes again,
    //     control resumes normally.
    {
        PolicyGuard g; g.reset(0.0);
        PolicyRegion p = mk();
        p.delta_pose[0] = 0.001; p.seq_count = 1;
        g.step(p, 0.0, dt, false);
        p.seq_count = 2;
        auto r = g.step(p, dt, dt, true);
        check(r.active && r.delta[0] > 0.0, "policy control resumes after the block clears");
    }

    std::printf(g_fail ? "\nPOLICY RT: %d FAILURES\n" : "\nPOLICY RT OK\n", g_fail);
    return g_fail ? 1 : 0;
}
