#!/usr/bin/env python3
"""policy_bridge.py -- run a learned policy against the real-time control plane.

    policy (here, 20-60 Hz)  --seqlock shm-->  PolicyGuard + impedance (1 kHz)
                                                     |
                                          independent safety monitor (1 kHz)

This process is deliberately DUMB about safety. It proposes small tool-frame
deltas and nothing else; every bound that matters -- per-axis clamp, liveness
watchdog, decay-to-stop, and the safety veto -- lives in the C++ real-time layer
where it can be reasoned about (erm/policy_rt.hpp). If this process crashes,
stalls on the GIL, or emits NaN, the arm stops. That property is what makes it
acceptable to put a neural network in this position at all.

Usage
    # built-in scripted policies (no ML deps needed):
    python3 policy/policy_bridge.py --policy spiral --duration 20
    python3 policy/policy_bridge.py --policy hold

    # a trained policy exported to TorchScript / ONNX:
    python3 policy/policy_bridge.py --policy torchscript --model runs/insert.pt

Observation vector (must match the Isaac Lab env, sim/isaac_lab/erobo_insertion_env.py):
    [ q(6), qd(6), tcp_pos_rel_goal(3), tcp_quat(4), contact_wrench(6), prev_action(6) ]  = 31
Action: delta TCP pose in the TOOL frame [dx,dy,dz,drx,dry,drz], bounded.
"""
import argparse
import math
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "bridge"))
from shm_layout import ShmClient  # noqa: E402

OBS_DIM = 31
ACT_DIM = 6
DEFAULT_MAX_STEP = [0.002, 0.002, 0.002, 0.0349, 0.0349, 0.0349]   # 2 mm, 2 deg


# ---------------------------------------------------------------------------
class Policy:
    """Interface every policy implements. Keep it this narrow on purpose."""
    def reset(self):
        pass

    def act(self, obs, t):
        raise NotImplementedError


class HoldPolicy(Policy):
    """Commands nothing. The control case: proves the plumbing moves no robot."""
    def act(self, obs, t):
        return [0.0] * ACT_DIM


class SpiralSearchPolicy(Policy):
    """Classical scripted spiral search -- the BASELINE that a learned insertion
    policy has to beat. Archimedean spiral in the tool XY plane with a steady
    push along tool -Z. This is what industry does today, and quoting a learned
    success rate without comparing against it is meaningless."""

    def __init__(self, pitch_mm=0.8, speed_mm_s=8.0, push_mm_s=5.0, rate=50.0):
        self.pitch = pitch_mm * 1e-3
        self.speed = speed_mm_s * 1e-3
        self.push = push_mm_s * 1e-3
        self.rate = rate
        self.theta = 0.0

    def reset(self):
        self.theta = 0.0

    def act(self, obs, t):
        dt = 1.0 / self.rate
        r = self.pitch * self.theta / (2 * math.pi)
        dtheta = self.speed * dt / max(r, 1e-4)
        self.theta += dtheta
        r2 = self.pitch * self.theta / (2 * math.pi)
        dx = r2 * math.cos(self.theta) - r * math.cos(self.theta - dtheta)
        dy = r2 * math.sin(self.theta) - r * math.sin(self.theta - dtheta)
        return [dx, dy, -self.push * dt, 0.0, 0.0, 0.0]


class TorchScriptPolicy(Policy):
    """A policy trained in Isaac Lab and exported with torch.jit.script/trace."""

    def __init__(self, path, device="cpu"):
        import torch                                    # imported lazily on purpose
        self.torch = torch
        self.net = torch.jit.load(path, map_location=device).eval()
        self.device = device
        self.prev = [0.0] * ACT_DIM

    def reset(self):
        self.prev = [0.0] * ACT_DIM

    def act(self, obs, t):
        import torch
        with torch.no_grad():
            x = torch.tensor([obs], dtype=torch.float32, device=self.device)
            a = self.net(x)[0].cpu().tolist()
        a = [max(-1.0, min(1.0, float(v))) for v in a]   # policies emit tanh-range actions
        self.prev = a
        return [a[i] * DEFAULT_MAX_STEP[i] for i in range(ACT_DIM)]


# ---------------------------------------------------------------------------
def build_observation(state, goal, prev_action):
    """Assemble the observation exactly as the training env does. Any mismatch here
    is the classic silent sim-to-real failure -- the policy sees a different world
    than it trained on and behaves plausibly but wrongly."""
    q = list(state["q"])[:6]
    qd = list(state["qd"])[:6]
    tcp = list(state.get("tcp_pos") or [0, 0, 0])
    quat = list(state.get("tcp_quat") or [1, 0, 0, 0])
    rel = [tcp[i] - goal[i] for i in range(3)]
    f = list(state.get("ext_force") or [0, 0, 0])
    wrench = f + [0.0, 0.0, 0.0]                    # moments not estimated: zero-filled
    obs = q + qd + rel + quat + wrench + list(prev_action)
    assert len(obs) == OBS_DIM, "observation dim %d != %d" % (len(obs), OBS_DIM)
    return obs


def make_policy(name, args):
    if name == "hold":
        return HoldPolicy()
    if name == "spiral":
        return SpiralSearchPolicy(rate=args.rate)
    if name == "torchscript":
        if not args.model:
            raise SystemExit("--policy torchscript needs --model PATH")
        return TorchScriptPolicy(args.model)
    raise SystemExit("unknown policy: " + name)


def main():
    ap = argparse.ArgumentParser(description="run a policy against the eRoBo RT control plane")
    ap.add_argument("--shm", default=os.environ.get("EROBO_SHM", "/dev/shm/erobo10_shm"))
    ap.add_argument("--policy", default="hold", choices=["hold", "spiral", "torchscript"])
    ap.add_argument("--model", help="TorchScript .pt for --policy torchscript")
    ap.add_argument("--rate", type=float, default=50.0, help="policy rate [Hz] (20-60 typical)")
    ap.add_argument("--duration", type=float, default=10.0, help="seconds")
    ap.add_argument("--goal", type=float, nargs=3, default=[0.4, 0.0, 0.2], help="hole position [m]")
    ap.add_argument("--watchdog-ms", type=float, default=100.0)
    ap.add_argument("--max-step", type=float, nargs=6, default=DEFAULT_MAX_STEP)
    ap.add_argument("--dry-run", action="store_true", help="compute actions but never arm the robot")
    a = ap.parse_args()

    c = ShmClient(a.shm)
    pol = make_policy(a.policy, a)
    pol.reset()

    c.configure_policy(max_step=a.max_step, watchdog_ms=a.watchdog_ms, rate_hz=a.rate)
    print("policy      : %s at %.0f Hz" % (a.policy, a.rate))
    print("authority   : %s (per step)" % ["%.1f mm" % (v * 1000) for v in a.max_step[:3]])
    print("watchdog    : %.0f ms -> RT layer ramps to a stop within %d ms of policy loss"
          % (a.watchdog_ms, 50))
    if a.dry_run:
        print("DRY RUN: not arming the policy stream")
    else:
        c.set_policy_enabled(True)

    dt = 1.0 / a.rate
    prev = [0.0] * ACT_DIM
    t0 = time.monotonic()
    n = 0
    try:
        while time.monotonic() - t0 < a.duration:
            tick = time.monotonic()
            st = c.read_state()
            obs = build_observation(st, a.goal, prev)
            act = pol.act(obs, tick - t0)
            act = [max(-a.max_step[i], min(a.max_step[i], float(act[i]))) for i in range(ACT_DIM)]
            if not a.dry_run:
                c.write_policy_action(act)
            prev = act
            n += 1
            if n % int(max(1, a.rate)) == 0:
                p = c.read_policy()
                print("  t=%5.1fs  steps=%4d  interventions=%d  clamped=%s  stale=%s  |d|=%.2f mm"
                      % (tick - t0, n, p["interventions"], p["clamped"], p["stale"],
                         1000 * math.sqrt(sum(v * v for v in act[:3]))))
            slp = dt - (time.monotonic() - tick)
            if slp > 0:
                time.sleep(slp)
    except KeyboardInterrupt:
        print("\ninterrupted")
    finally:
        if not a.dry_run:
            c.set_policy_enabled(False)
        p = c.read_policy()
        print("\nfinished: %d policy steps, %d safety interventions, stale=%s"
              % (n, p["interventions"], p["stale"]))
        print("policy stream disarmed; the RT layer is holding the last safe pose.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
