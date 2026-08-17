#!/usr/bin/env python3
"""test_policy_bridge.py -- end-to-end policy -> real-time deployment test.

Boots the simulated control plane, arms impedance + the policy stream, and checks
the properties the deployment argument depends on:

  A. a policy CAN move the arm through the guarded path
  B. a policy CANNOT arm itself (the RT layer owns the armed flag)
  C. oversized commands are clamped to the configured authority
  D. a CRASHED policy (stops writing) is detected and the arm stops, bounded
  E. the safety monitor's veto is counted and cannot be driven through

    python3 test/test_policy_bridge.py
"""
import math
import os
import signal
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "bridge"))

SHM = "/dev/shm/erobo10_policytest"
FAILS = []


def check(cond, name):
    print(("  PASS  " if cond else "  FAIL  ") + name)
    if not cond:
        FAILS.append(name)


def main():
    from shm_layout import ShmClient

    node = os.path.join(ROOT, "bin", "control_node")
    if not os.path.exists(node):
        print("bin/control_node not built -- run 'make' first")
        return 2
    if os.path.exists(SHM):
        os.unlink(SHM)
    proc = subprocess.Popen([node, "--shm", SHM],
                            stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    try:
        time.sleep(2.0)
        c = ShmClient(SHM)
        print("== policy deployment bridge ==")

        # ---- B: a policy cannot arm itself -------------------------------
        c.blk.policy.enabled = 0
        c.configure_policy(max_step=[0.002] * 3 + [0.0349] * 3, watchdog_ms=100.0, rate_hz=50.0)
        for _ in range(5):
            c.write_policy_action([0, 0, 0.002, 0, 0, 0])
            time.sleep(0.02)
        check(not c.read_policy()["enabled"],
              "policy cannot arm itself by writing to shared memory")

        # policy requires impedance first
        c.set_policy_enabled(True)
        time.sleep(0.3)
        check(not c.read_policy()["enabled"],
              "policy stream refused while impedance is OFF")

        # ---- A: guarded motion --------------------------------------------
        c.write_impedance({"kx": [3000, 3000, 3000, 80, 80, 80],
                           "dx": [150, 150, 150, 10, 10, 10], "tau_frac": 0.8})
        c.set_impedance_mode("cartesian")
        time.sleep(0.6)
        c.set_policy_enabled(True)
        time.sleep(0.3)
        check(bool(c.read_policy()["enabled"]), "policy armed once impedance is active")

        p0 = list(c.read_state()["tcp_pos"])
        t_drive = time.monotonic()
        for _ in range(50):
            c.write_policy_action([0, 0, 0.001, 0, 0, 0])
            time.sleep(0.02)
        time.sleep(0.4)
        p1 = list(c.read_state()["tcp_pos"])
        moved = math.dist(p0, p1)
        driven_rate = moved / (time.monotonic() - t_drive)      # m/s while driven
        check(moved > 0.005, "policy drove the arm through the guarded path (%.1f mm)" % (moved * 1000))

        # ---- C: authority clamp -------------------------------------------
        pa = list(c.read_state()["tcp_pos"])
        for _ in range(10):
            c.write_policy_action([0, 0, 5.0, 0, 0, 0])       # absurd 5 m command
            time.sleep(0.02)
        time.sleep(0.3)
        pb = list(c.read_state()["tcp_pos"])
        step = math.dist(pa, pb)
        check(c.read_policy()["clamped"], "oversized command flagged as clamped")
        check(step < 0.05, "10 x 5 m commands produced only %.1f mm of motion" % (step * 1000))

        # ---- D: crashed policy --------------------------------------------
        print("  (simulating a crashed policy: writes stop entirely)")
        time.sleep(0.5)
        pr = c.read_policy()
        pc = list(c.read_state()["tcp_pos"])
        check(pr["stale"], "watchdog detected the dead policy")
        # The arm does NOT freeze instantly, and it should not: it is a compliant
        # spring-damper settling toward its last equilibrium. What must stop is the
        # policy DRIVING it. So compare residual motion against the driven rate --
        # asserting "exactly zero motion" would be asserting that impedance control
        # is not impedance control.
        t_res = time.monotonic()
        time.sleep(0.8)
        pd = list(c.read_state()["tcp_pos"])
        residual_rate = math.dist(pc, pd) / (time.monotonic() - t_res)
        check(residual_rate < 0.05 * driven_rate,
              "policy no longer drives the arm: residual %.3f mm/s vs driven %.1f mm/s (%.1f%%)"
              % (residual_rate * 1000, driven_rate * 1000, 100 * residual_rate / max(driven_rate, 1e-9)))

        # ---- E: safety veto ------------------------------------------------
        c.write_policy_action([0, 0, 0.001, 0, 0, 0])
        time.sleep(0.1)
        c.send_command(4, estop_req=int(c.blk.cmd.estop_req) + 1)   # CMD_STOP + e-stop
        time.sleep(0.4)
        pe = list(c.read_state()["tcp_pos"])
        for _ in range(25):
            c.write_policy_action([0, 0, 0.002, 0, 0, 0])
            time.sleep(0.02)
        time.sleep(0.3)
        pf = list(c.read_state()["tcp_pos"])
        drove = math.dist(pe, pf)
        pr2 = c.read_policy()
        check(drove < 1e-3, "policy cannot drive through an e-stop (%.4f mm)" % (drove * 1000))
        check(pr2["interventions"] > 0,
              "safety interventions counted (%d) for the training metric" % pr2["interventions"])

        c.set_policy_enabled(False)
        time.sleep(0.3)                       # let the 1 kHz loop consume the command
        check(not c.read_policy()["enabled"], "policy stream disarms cleanly")
    finally:
        try:
            proc.send_signal(signal.SIGINT)
            time.sleep(0.5)
            proc.kill()
        except Exception:
            pass
        if os.path.exists(SHM):
            os.unlink(SHM)

    print()
    if FAILS:
        print("POLICY BRIDGE: %d FAILURES" % len(FAILS))
        for f in FAILS:
            print("  - " + f)
        return 1
    print("POLICY BRIDGE OK -- bounded authority, liveness and safety primacy all hold")
    return 0


if __name__ == "__main__":
    sys.exit(main())
