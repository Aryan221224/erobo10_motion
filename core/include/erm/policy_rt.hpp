// erm/policy_rt.hpp -- the real-time guard between a learned policy and the drives.
//
// THE DEPLOYMENT PROBLEM
//   A learned policy is not certifiable. You cannot enumerate its behaviour, you
//   cannot bound its output analytically, and you cannot write a proof obligation
//   for a neural network the way you can for a trajectory generator. That is the
//   reason RL rarely reaches industrial cells.
//
//   The answer is not to certify the policy. It is to make the policy IRRELEVANT to
//   safety: run it strictly inside an envelope enforced by something that IS
//   analysable, and that the policy cannot influence.
//
//       policy (Python, 20-60 Hz)            <- may be arbitrarily wrong
//            |  shared memory (seqlock)
//       THIS GUARD + impedance law (1 kHz)   <- clamps, rate-limits, watchdogs
//            |
//       independent safety monitor (1 kHz)   <- measured state only; latches stops
//                                               and CANNOT be overridden by either
//
//   Three properties make this hold:
//     1. RATE SEPARATION. The policy runs an order of magnitude slower than the
//        servo loop; the guard interpolates between its commands so the drives
//        always see a smooth 1 kHz stream regardless of policy jitter.
//     2. BOUNDED AUTHORITY. Every policy output is clamped per axis before it can
//        become a setpoint. A policy that outputs NaN, a huge step, or nothing at
//        all cannot produce a large motion.
//     3. LIVENESS. If the policy stops writing -- crash, GIL stall, GPU hang -- the
//        watchdog fires, the guard decays the commanded delta to zero and the arm
//        holds. Silence is treated as "stop", never as "keep doing the last thing".
//
// Header-only, allocation-free, safe to call from the 1 kHz thread.
#pragma once
#include <array>
#include <cmath>
#include <cstdint>

#include "erm/shm_layout.hpp"

namespace erm {

struct PolicyStep {
    bool     active = false;      // a fresh, in-bounds policy command is being applied
    bool     stale = false;       // watchdog fired: the policy is not writing
    bool     clamped = false;     // the last command hit an axis clamp
    bool     blocked = false;     // safety monitor is not permitting policy motion
    std::array<double, 6> delta{};// per-CYCLE delta to apply (tool frame): m / rad
};

// Default per-axis authority. Deliberately small: an insertion policy needs
// millimetres, and anything larger is not a policy command, it is a fault.
inline std::array<double, 6> defaultMaxStep() {
    return {0.002, 0.002, 0.002, 0.0349, 0.0349, 0.0349};   // 2 mm, 2 deg per policy step
}

class PolicyGuard {
public:
    static constexpr double DECAY_S = 0.05;   // bounded stop time after policy loss [s]

    void reset(double now) {
        last_seq_ = 0; t_last_ = now; have_ = false;
        interventions_ = 0; decay_ = 0.0;
        for (auto& v : held_) v = 0.0;
    }

    uint32_t interventions() const { return interventions_; }

    // Consume the policy region for one 1 kHz cycle.
    //   now        monotonic seconds
    //   dt         control period [s]
    //   safety_ok  false if the safety monitor / estop / contact forbids motion
    PolicyStep step(const PolicyRegion& p, double now, double dt, bool safety_ok) {
        PolicyStep out;
        if (!p.enabled) { reset(now); return out; }

        // ---- liveness ------------------------------------------------------
        const double wd_s = (p.watchdog_ms > 0 ? p.watchdog_ms : 100.0) * 1e-3;
        if (p.seq_count != last_seq_) {
            last_seq_ = p.seq_count;
            t_last_ = now;
            have_ = true;
            // Latch the freshly received command and spread it over one policy
            // period, so the drives see interpolated motion rather than a step.
            const double rate = (p.rate_hz > 1.0 ? p.rate_hz : 30.0);
            steps_ = (dt > 1e-9) ? std::fmax(1.0, 1.0 / (rate * dt)) : 1.0;
            auto lim = limits(p);
            bool cl = false;
            for (int i = 0; i < 6; ++i) {
                double v = p.delta_pose[i];
                if (!std::isfinite(v)) { v = 0.0; cl = true; }      // NaN/Inf is a fault, not a command
                if (v > lim[i]) { v = lim[i]; cl = true; }
                else if (v < -lim[i]) { v = -lim[i]; cl = true; }
                held_[i] = v;
            }
            clamped_ = cl;
            decay_ = 1.0;
        }
        out.clamped = clamped_;

        if (!have_) return out;

        if (now - t_last_ > wd_s) {
            // Policy went quiet. Ramp what is left LINEARLY to zero over DECAY_S and
            // hold. A linear ramp (not an exponential) is deliberate: it gives a
            // bounded, statable stop time -- "commanded motion ceases within 50 ms of
            // policy loss" -- rather than an asymptote that is never exactly zero.
            out.stale = true;
            decay_ -= dt / DECAY_S;
            if (decay_ < 0.0) decay_ = 0.0;
        }

        if (!safety_ok) {
            // The monitor wins, always. Count it -- a policy whose intervention rate
            // is not falling during training is not learning the task, it is learning
            // to lean on the safety system.
            ++interventions_;
            out.blocked = true;
            decay_ = 0.0;
            return out;
        }

        for (int i = 0; i < 6; ++i) out.delta[i] = held_[i] * decay_ / steps_;
        out.active = !out.stale && decay_ > 0.0;
        return out;
    }

private:
    static std::array<double, 6> limits(const PolicyRegion& p) {
        auto d = defaultMaxStep();
        for (int i = 0; i < 6; ++i)
            if (p.max_step[i] > 0.0) d[i] = p.max_step[i];
        return d;
    }
    uint32_t last_seq_ = 0;
    double   t_last_ = 0.0;
    bool     have_ = false;
    bool     clamped_ = false;
    double   steps_ = 1.0;
    double   decay_ = 0.0;
    uint32_t interventions_ = 0;
    std::array<double, 6> held_{};
};

}  // namespace erm
