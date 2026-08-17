# Learned Assembly Skills under a Safety-Rated Envelope

Torque-mode compliance, an identified dynamic model, and a guarded path for
executing learned policies on the eRoBo 10 — with the safety envelope independent
of, and unoverridable by, the policy.

| Phase | What it is | Status | Verify with |
|---|---|---|---|
| 0 | Joint & Cartesian impedance control (CiA-402 CST) | **implemented, tested** | `make test-impedance` |
| 1 | URDF → Isaac Sim import + FK validation gate | import script written; **gate runs anywhere** | `python3 sim/isaac/validate_fk.py --oracle -n 2000` |
| 2 | System identification (excitation, regressor, WLS) | **implemented, tested** | `make test-sysid` |
| 3 | Isaac Lab peg-insertion RL environment | env + PPO config written (needs Isaac Lab + GPU) | `python3 sim/isaac_lab/erobo_insertion_env.py` |
| 4 | Policy → real-time deployment bridge | **implemented, tested** | `make test-policy` |
| 5 | Statistical evaluation harness | **implemented, runs** | `python3 test/policy_eval.py --trials 300` |

Phases 0, 2, 4 and 5 run and are covered by automated tests. Phases 1 and 3 are
written against the Isaac Sim / Isaac Lab APIs and **have not been executed** —
they need a CUDA GPU and an Isaac install. That distinction is marked in each file
and should be preserved in any description of this work.

---

## 1. Why impedance control is the foundation

Position-mode (CSP) control makes the arm stiff: it *rejects* contact rather than
absorbing it. Every contact-rich capability this platform wants is capped by that:

| Existing capability | What it actually needs underneath |
|---|---|
| Hand-guiding / freedrive | torque-level compliance |
| Sensorless contact detection | clean torque residual (needs friction compensation) |
| Collision *response* (not just e-stop) | compliant reaction, not stiff position hold |
| XR + haptic teleoperation | bilateral force reflection → torque control |
| Machine tending / assembly | insertion under tolerance stack-up |

It is also the prerequisite for the RL work: NVIDIA's IndustReal results (83–99%
zero-shot transfer) depend on impedance control, and NVIDIA explicitly notes this
"requires direct torque commands, which is not common for industrial robots."

**The law** (`core/include/erm/impedance.hpp`):

```
joint:      tau = Kp(q_d - q) + Kd(qd_d - qd) + tau_gravity + tau_friction
Cartesian:  tau = J^T (Kx dx + Dx dxdot) + tau_gravity + tau_friction + tau_null
```

Cartesian stiffness is **per axis in the tool frame**, because insertion needs
stiff lateral (holds alignment) and compliant axial (absorbs depth error). A
scalar stiffness cannot express that. Defaults `kx = [3000, 3000, 400, …]` give a
7.5:1 lateral:axial ratio.

Gravity compensation reuses the existing RNEA (`dynamics.hpp`) — this is reuse,
not new work.

### Verified properties

`make test-impedance` (16 checks) covers: equilibrium reduces to gravity torque;
spring and damping rates match commanded gains; `tau = J^T F` holds exactly;
tool-frame anisotropy is exactly the commanded ratio; torque clamps to
`tau_frac × jointEffortMax`; friction is continuous through zero velocity.

**Nullspace, stated correctly:** for a *non-redundant* 6-DOF arm away from a
singularity, `J` is square and full rank, so `N = I − J^T(JJ^T)^{-1}J` is exactly
zero — the posture term is correctly annihilated (measured: 96.6% suppression,
the remainder being the λ-damping artifact, which shrinks with λ). It engages only
as `J` loses rank near a singularity, which is precisely when posture control is
wanted. This is worth stating because the naive expectation ("nullspace control
should do something") is wrong here.

### Hardware path

`apps/ecat_control_node.cpp` already switched to CST (mode 10) for freedrive; the
impedance layer streams a computed torque to `0x6071` instead of zero.

> **Check on real hardware:** `0x6071` is per-mille of *rated* torque. This
> codebase's Nm ↔ %-of-rated convention uses `jointEffortMax()` as the reference
> (matching the `0x6077` read path). Verify against `0x6076` (motor rated torque)
> on the drives and correct the constant if they differ. This is flagged in the
> code, not buried.

---

## 2. Isaac Sim import — validate, don't trust

`sim/isaac/urdf_to_usd.py` fixes the five things that break sim-to-real, in
descending order of damage:

1. **Inertial parameters.** Taken from `erm/erobo10_dyn.hpp` — the model the real
   controller runs, whose masses are CAD values **rescaled to the measured 36.5 kg**
   (CAD was ~80.5 kg, uncalibrated density). Importing the raw URDF gives a robot
   with roughly twice the correct mass. After Phase 2, the *identified* parameters
   are used instead.
2. **Arbitrary dissipative terms** stripped — measured friction belongs in the
   controller, not the plant (same correction NVIDIA applied to the Franka URDF).
3. **Drive gains** zeroed: torque mode means our controller supplies the effort.
4. **Limits** from `erobo10_dh.hpp`, not the URDF's aspirational values.
5. **Collision geometry** matched to the capsule model the safety monitor uses.

### The gate

```
python3 sim/isaac/validate_fk.py --oracle -n 2000     # runs anywhere
./python.sh sim/isaac/validate_fk.py --usd sim/isaac/erobo10.usd -n 2000
```

2000 random configurations diffed against the C++ `forwardKinematics` (itself
validated to 1.7 µm vs URDF). **Gate: sub-millimetre.** Current oracle result:
max **0.0000 mm** position, 0.000056 mrad rotation. Anything above the gate is an
import bug — joint origin, axis sign, merged fixed joint, unit error — not noise.

---

## 3. System identification

CAD is never the hardware: cable bundles, paint, fasteners and tolerance move mass
and CoM by a few percent. For a fixed-base arm doing contact tasks, the sim-to-real
gap is dominated by **dynamics mismatch**, not visual gap — so this is the single
biggest lever, and it is the step most often skipped.

**Linear in barycentric parameters.** Per link
`θ = [m, h=m·c, Ixx, Ixy, Ixz, Iyy, Iyz, Izz]` (inertia about the *link origin*),
giving `tau = Y(q,q̇,q̈)·θ`. The regressor is built **numerically** — column *k* is
RNEA evaluated at `θ = e_k` — which is exact (verified to 5.7e-14) and avoids pages
of hand-derived symbolic terms.

**The Python model is the C++ model.** `sysid/robot_model.py` parses
`erobo10_dyn.hpp` directly, so identification cannot correct a model nobody runs.
Cross-validated to **5e-10 Nm** against `erm::inverseDynamics`. (Finding that
required fixing two real discrepancies: the wrong URDF, and gravity 9.80665 vs the
9.81 the C++ uses — a 0.03% bias that would otherwise be silently absorbed into
the identified parameters.)

**Excitation is optimised before touching hardware.** Fourier-series trajectories
(Swevers) with coefficients chosen to minimise the regressor condition number,
subject to the real joint limits with margin. Identifiable directions come out at
**48 = 36 base inertial + 12 friction**, the textbook count for a 6R arm.

**Only the identifiable subspace is solved.** A plain `pinv()` invents values for
the ~24 invisible parameter directions, which then matter in simulation. Those are
held at the CAD prior — the data genuinely contains no information about them.

**Physical consistency is enforced per link, and friction is never shrunk.** A set
with negative mass or a non-PSD inertia is not a rigid body; it fits torque data
and then diverges in a simulator. Projection shrinks *only* inconsistent links
toward the prior, leaving friction — the best-identified and most useful product —
untouched.

```
python3 sysid/run_sysid.py --self-test     # ground-truth validation, no hardware
python3 sysid/run_sysid.py --plan          # excitation to run on the robot
python3 sysid/run_sysid.py --fit run/sysid/measured.csv
python3 sysid/apply_friction.py run/sysid/identified.json    # -> impedance layer
```

**Result (ground-truth self-test, held-out trajectory):** torque prediction error
**3.570 → 0.515 Nm, 6.9×**, at a 0.5 Nm measurement-noise floor; friction recovered
to within 0.056 Nm. Per joint the improvement is 3.9× to 9.8×.

---

## 4. Deploying a policy under a safety envelope

**A learned policy is not certifiable.** You cannot enumerate its behaviour or
bound its output analytically. That is why RL rarely reaches industrial cells.

The answer is not to certify the policy — it is to make the policy **irrelevant to
safety**:

```
  policy (Python, 20-60 Hz)              <- may be arbitrarily wrong
       |  seqlock shared memory
  PolicyGuard + impedance (1 kHz, C++)   <- clamp, interpolate, watchdog
       |
  INDEPENDENT safety monitor (1 kHz)     <- measured state only; latches stops;
                                            policy CANNOT override
```

Three properties, each individually tested (`make test-policy`, 11 + 12 checks):

1. **Rate separation.** The policy runs an order of magnitude slower than the
   servo loop; the guard interpolates so the drives always see a smooth 1 kHz
   stream. Verified: one 50 Hz command is delivered *exactly* across 20 cycles.
2. **Bounded authority.** Every output is clamped per axis (2 mm / 2°) before it
   can become a setpoint. A 5 m command produces 2 mm. NaN/Inf are treated as
   faults, not commands.
3. **Liveness.** If the policy stops writing — crash, GIL stall, GPU hang — the
   watchdog fires and the commanded delta ramps **linearly** to zero. A linear ramp
   (not exponential) is deliberate: it gives a *bounded, statable* stop time —
   **motion ceases within 50 ms of policy loss** — rather than an asymptote that is
   never exactly zero.

Plus: a policy **cannot arm itself** (the RT layer owns the armed flag; writing to
shared memory does nothing), impedance must be active first, and every safety
intervention is counted — an intervention rate that is not falling during training
means the policy is learning to lean on the safety system rather than learning the
task.

> **What "stopped" means under impedance.** The arm is a spring-damper; after the
> policy dies it *settles* toward its last equilibrium rather than freezing. What
> stops is the policy driving it. Measured: residual 0.96 mm/s vs 38.0 mm/s driven
> — 2.5%. Asserting "exactly zero motion" would be asserting that impedance control
> is not impedance control.

**The training and deployment contract is checked automatically.** Action bounds
and observation dimension are identical across `policy_rt.hpp`, `policy_bridge.py`
and `erobo_insertion_env.py` — the classic silent sim-to-real bug, eliminated by
construction rather than by discipline.

---

## 5. Evaluation

```
python3 test/policy_eval.py --trials 300 --policy spiral
python3 test/policy_eval.py --robustness --trials 60
python3 test/policy_eval.py --ablation --trials 60
```

Every trial runs the full production path with the safety monitor live. Reported:
success rate with a **Wilson 95% confidence interval** (30 trials is an anecdote;
the Wilson interval is used because the normal approximation misbehaves near 0 and
1), mean time-to-locate, safety-intervention rate, a robustness curve vs injected
fixturing error, and ablations on clamp authority and lateral stiffness.

The scripted **spiral search baseline** is built in, because quoting a learned
success rate without comparing against what industry does today is meaningless.

### What this harness does *not* measure

The simulated control node integrates a diagonal-inertia model, **not a rigid-body
contact solver**. Success here is geometric — did the search *locate* the hole —
which measures the deployment path, search strategy, robustness to fixturing error
and cycle time. **Insertion-completion rates require contact physics (Isaac,
Phase 3) and ultimately hardware.** Reporting a number from this harness as a
physical insertion success rate would be dishonest.

---

## 6. Safety boundary

Everything above is **functional** control and interlocking. None of it is a
safety function.

- The torque clamp in `impedance.hpp` and the authority clamp in `policy_rt.hpp`
  are **control** limits.
- The safety monitor (`safety.hpp`) runs on measured state and is independent of
  both the impedance law and the policy — that independence is the entire
  deployment argument, and it must not be weakened for convenience.
- Category-rated stop functions — E-stop, guard interlocks, enabling devices,
  safe-limited speed — remain in **hardware**: the E-stop chain and the drives' STO
  inputs, through a safety relay or safety PLC, per ISO 10218-1 and ISO 13849 with
  PL/Category from risk assessment.
- A collaborative application must additionally be validated per ISO/TS 15066.
- **A policy operating inside a monitored envelope does not make the policy safe.**
  It makes the *envelope* the safety argument. Claiming more than that would be
  misrepresenting what has been built.

## 7. Attribution

Describe this work precisely. Phases 0, 2, 4, 5 are implemented and tested in
simulation; Phases 1 and 3 are written but unexecuted; nothing here has run on the
physical arm. If any of it ships to production, say so — and if it does not, say
that instead.

## 8. Further reading

- NVIDIA — *Bridging the Sim-to-Real Gap for Industrial Robotic Assembly Using Isaac Lab*
- IndustReal (Tang et al.) — SDF reward, sampling curriculum, policy-level action integrator
- Isaac Lab docs — Factory environments, URDF Importer
- Khalil & Dombre, *Modeling, Identification and Control of Robots* — ch. on dynamic parameter identification
- *Bridging the Sim-to-Real Gap with Dynamic Compliance Tuning for Industrial Insertion* (arXiv 2311.07499)
