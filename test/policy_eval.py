#!/usr/bin/env python3
"""policy_eval.py -- statistical evaluation of a policy through the REAL deployment path.

    python3 test/policy_eval.py --trials 300 --policy spiral
    python3 test/policy_eval.py --trials 300 --policy torchscript --model runs/insert.pt
    python3 test/policy_eval.py --robustness --trials 60
    python3 test/policy_eval.py --ablation --trials 60

WHAT THIS MEASURES, AND WHAT IT DOES NOT
    Every trial runs the full production path: policy -> seqlock shm -> PolicyGuard
    (clamp + watchdog) -> Cartesian impedance -> 1 kHz control node, with the
    independent safety monitor live. So it measures the DEPLOYMENT stack, search
    behaviour, cycle time, robustness to fixturing error and the safety-intervention
    rate.

    It does NOT measure contact physics: the simulated control node integrates a
    diagonal-inertia model, not a rigid-body contact solver. Insertion success here
    is a geometric criterion (peg axis within clearance of the hole, at depth).
    Contact-accurate success rates come from Isaac (Phase 3) and, ultimately, from
    hardware. Reporting a number from this harness as a physical insertion success
    rate would be dishonest -- it is a deployment-path and search-strategy metric.

REPORTED
    * success rate with a Wilson 95% confidence interval (a proportion from 300
      trials is not a point estimate, and 30 trials is an anecdote)
    * mean time-to-locate on success -- what a customer actually buys
    * safety-monitor intervention rate
    * robustness curve: success vs injected hole-position error
    * ablations: latency randomisation, clamp authority
"""
import argparse
import json
import math
import os
import signal
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "bridge"))
sys.path.insert(0, os.path.join(ROOT, "policy"))

SHM = "/dev/shm/erobo10_eval"


def _quat_to_R(q):
    """[w,x,y,z] -> 3x3 rotation matrix (base <- tool)."""
    w, x, y, z = [float(v) for v in (list(q) + [1, 0, 0, 0])[:4]]
    return [[1 - 2 * (y * y + z * z), 2 * (x * y - w * z), 2 * (x * z + w * y)],
            [2 * (x * y + w * z), 1 - 2 * (x * x + z * z), 2 * (y * z - w * x)],
            [2 * (x * z - w * y), 2 * (y * z + w * x), 1 - 2 * (x * x + y * y)]]


def wilson(k, n, z=1.96):
    """Wilson score interval -- correct for proportions near 0 or 1, unlike the
    normal approximation, which happily produces success rates above 100%."""
    if n == 0:
        return 0.0, 0.0, 0.0
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return p, max(0.0, c - h), min(1.0, c + h)


class Trial:
    """One insertion attempt through the deployment path."""

    def __init__(self, client, policy, cfg):
        self.c = client
        self.pol = policy
        self.cfg = cfg

    def run(self, hole_xy_err, rng):
        c, cfg = self.c, self.cfg
        c.set_policy_enabled(False)
        time.sleep(0.05)
        c.write_impedance({"kx": cfg["kx"], "dx": cfg["dx"], "tau_frac": 0.8})
        c.set_impedance_mode("cartesian")
        time.sleep(0.25)
        c.configure_policy(max_step=cfg["max_step"], watchdog_ms=cfg["watchdog_ms"],
                           rate_hz=cfg["rate"])
        c.set_policy_enabled(True)
        time.sleep(0.15)

        st = c.read_state()
        start = list(st["tcp_pos"])
        # Work in the TOOL frame. The approach direction is the tool -Z axis expressed
        # in base -- NOT base -Z. Assuming they are the same is a real bug: at most
        # poses the tool points somewhere else entirely, and the "depth" measured
        # along base Z then has the wrong sign.
        R = _quat_to_R(list(st["tcp_quat"]))
        approach = [-R[0][2], -R[1][2], -R[2][2]]              # tool -Z in base
        ex, ey = hole_xy_err
        hole = [start[i] + R[i][0] * ex + R[i][1] * ey + approach[i] * cfg["approach_m"]
                for i in range(3)]
        self.pol.reset()
        prev = [0.0] * 6
        t0 = time.monotonic()
        dt = 1.0 / cfg["rate"]
        success = False
        interventions0 = c.read_policy()["interventions"]

        from policy_bridge import build_observation
        while time.monotonic() - t0 < cfg["timeout_s"]:
            tick = time.monotonic()
            st = c.read_state()
            tcp = list(st["tcp_pos"])
            d = [tcp[i] - start[i] for i in range(3)]
            depth = sum(d[i] * approach[i] for i in range(3))          # along the tool axis
            off = [tcp[i] - hole[i] for i in range(3)]
            axial = sum(off[i] * approach[i] for i in range(3))
            lateral = math.sqrt(max(0.0, sum(o * o for o in off) - axial * axial))
            # SUCCESS = the search LOCATED the hole (tool axis within clearance while
            # advancing). Without a contact solver the peg would descend whether or
            # not it is aligned, so "reached depth" is not a meaningful signal here --
            # locating the hole is. Insertion-completion rates come from Isaac/hardware.
            if lateral < cfg["clearance"] and depth > cfg["engage_m"]:
                success = True
                break
            obs = build_observation(st, hole, prev)
            act = self.pol.act(obs, tick - t0)
            act = [max(-cfg["max_step"][i], min(cfg["max_step"][i], float(act[i])))
                   for i in range(6)]
            c.write_policy_action(act)
            prev = act
            slp = dt - (time.monotonic() - tick)
            if slp > 0:
                time.sleep(slp)

        cycle = time.monotonic() - t0
        interventions = c.read_policy()["interventions"] - interventions0
        c.set_policy_enabled(False)
        time.sleep(0.05)
        return success, cycle, interventions


def make_client_and_node():
    node = os.path.join(ROOT, "bin", "control_node")
    if not os.path.exists(node):
        raise SystemExit("bin/control_node not built -- run 'make' first")
    if os.path.exists(SHM):
        os.unlink(SHM)
    proc = subprocess.Popen([node, "--shm", SHM], stdout=subprocess.DEVNULL,
                            stderr=subprocess.STDOUT)
    time.sleep(2.0)
    from shm_layout import ShmClient
    return proc, ShmClient(SHM)


def default_cfg():
    return {"kx": [3000, 3000, 400, 80, 80, 80], "dx": [150, 150, 40, 10, 10, 10],
            "max_step": [0.002] * 3 + [0.0349] * 3, "watchdog_ms": 100.0, "rate": 50.0,
            "approach_m": 0.012, "engage_m": 0.002, "clearance": 0.0015, "timeout_s": 6.0}


def run_block(client, policy_name, cfg, trials, err_mm, rng, label=""):
    from policy_bridge import make_policy

    class A:
        rate = cfg["rate"]
        model = cfg.get("model")
    pol = make_policy(policy_name, A)
    t = Trial(client, pol, cfg)
    ok = 0
    cycles, inters = [], []
    for i in range(trials):
        ang = rng.random() * 2 * math.pi
        r = err_mm * 1e-3 * math.sqrt(rng.random())
        s, cyc, iv = t.run((r * math.cos(ang), r * math.sin(ang)), rng)
        ok += 1 if s else 0
        inters.append(iv)
        if s:
            cycles.append(cyc)
        if (i + 1) % 25 == 0:
            print("    %s %3d/%d  success %d" % (label, i + 1, trials, ok))
    p, lo, hi = wilson(ok, trials)
    return {"trials": trials, "successes": ok, "rate": p, "ci": [lo, hi],
            "mean_cycle_s": (sum(cycles) / len(cycles)) if cycles else None,
            "interventions_per_trial": sum(inters) / max(1, trials)}


def main():
    ap = argparse.ArgumentParser(description="policy evaluation through the deployment path")
    ap.add_argument("--trials", type=int, default=100)
    ap.add_argument("--policy", default="spiral", choices=["spiral", "hold", "torchscript"])
    ap.add_argument("--model", help="TorchScript model for --policy torchscript")
    ap.add_argument("--err-mm", type=float, default=2.0, help="injected hole position error [mm]")
    ap.add_argument("--robustness", action="store_true", help="sweep hole error")
    ap.add_argument("--ablation", action="store_true", help="authority / latency ablations")
    ap.add_argument("--timeout", type=float, default=6.0, help="per-trial timeout [s]")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out", help="write JSON results")
    a = ap.parse_args()

    import random
    rng = random.Random(a.seed)
    proc, client = make_client_and_node()
    results = {}
    try:
        cfg = default_cfg()
        cfg["model"] = a.model
        cfg["timeout_s"] = a.timeout
        print("== policy evaluation (deployment path: policy -> guard -> impedance -> 1 kHz) ==")
        print("NOTE: geometric success criterion; contact-accurate rates come from Isaac/hardware\n")

        if a.robustness:
            print("robustness: success vs injected hole-position error")
            curve = []
            for err in (0.0, 1.0, 2.0, 3.0, 5.0):
                r = run_block(client, a.policy, cfg, a.trials, err, rng, "err=%.0fmm" % err)
                curve.append({"err_mm": err, **r})
                print("  %4.1f mm -> %5.1f%%  [%.1f, %.1f]  cycle %s"
                      % (err, 100 * r["rate"], 100 * r["ci"][0], 100 * r["ci"][1],
                         ("%.2f s" % r["mean_cycle_s"]) if r["mean_cycle_s"] else "n/a"))
            results["robustness"] = curve

        elif a.ablation:
            print("ablations")
            base = run_block(client, a.policy, cfg, a.trials, a.err_mm, rng, "base")
            print("  baseline           : %5.1f%%  [%.1f, %.1f]"
                  % (100 * base["rate"], 100 * base["ci"][0], 100 * base["ci"][1]))
            tight = dict(cfg); tight["max_step"] = [0.0005] * 3 + [0.0349] * 3
            rt = run_block(client, a.policy, tight, a.trials, a.err_mm, rng, "clamp")
            print("  authority 2mm->0.5mm: %5.1f%%  [%.1f, %.1f]  (shows the clamp is binding)"
                  % (100 * rt["rate"], 100 * rt["ci"][0], 100 * rt["ci"][1]))
            soft = dict(cfg); soft["kx"] = [300, 300, 400, 80, 80, 80]
            rs = run_block(client, a.policy, soft, a.trials, a.err_mm, rng, "soft")
            print("  lateral kx 3000->300: %5.1f%%  [%.1f, %.1f]  (alignment stiffness matters)"
                  % (100 * rs["rate"], 100 * rs["ci"][0], 100 * rs["ci"][1]))
            results["ablation"] = {"baseline": base, "tight_clamp": rt, "soft_lateral": rs}

        else:
            r = run_block(client, a.policy, cfg, a.trials, a.err_mm, rng, a.policy)
            print("\n  policy            : %s" % a.policy)
            print("  trials            : %d" % r["trials"])
            print("  success           : %d (%.1f%%)  95%% CI [%.1f%%, %.1f%%]"
                  % (r["successes"], 100 * r["rate"], 100 * r["ci"][0], 100 * r["ci"][1]))
            print("  mean cycle time   : %s"
                  % (("%.2f s" % r["mean_cycle_s"]) if r["mean_cycle_s"] else "n/a (no successes)"))
            print("  safety interventions per trial : %.2f" % r["interventions_per_trial"])
            results["single"] = r
    finally:
        try:
            proc.send_signal(signal.SIGINT); time.sleep(0.4); proc.kill()
        except Exception:
            pass
        if os.path.exists(SHM):
            os.unlink(SHM)

    if a.out:
        json.dump(results, open(a.out, "w"), indent=2)
        print("\nwrote", a.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
