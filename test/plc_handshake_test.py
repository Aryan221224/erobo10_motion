#!/usr/bin/env python3
"""plc_handshake_test.py -- end-to-end PLC <-> robot handshake over Modbus TCP.

Runs the *exact* sequence implemented by the ladder program in plc/erobo_cell.st,
but in Python, against the real controller. Two things this buys us:

  1. A repeatable, CI-style proof that the fieldbus integration actually works --
     much stronger evidence than a one-off manual demo with a PLC on the bench.
  2. A working reference implementation of the rung logic, usable on any machine
     that does not have PLC simulator software installed.

Cases
  A. Production cycle  -- part present -> readiness check -> select + start program
                          -> watch "program running" rise and fall -> count part
                          -> index the outfeed conveyor. Repeated for 2 parts.
  B. Safety interlock  -- a protective stop is raised mid-sequence; the PLC must
                          abort, drop the conveyor and NEVER issue a start while
                          the stop is latched. Recovers on reset.
  C. Link watchdog     -- the PLC stops writing (crash / pulled cable). The robot
                          must notice within the timeout, flag the link TRIPPED
                          and drive itself to a safe state on its own.

Usage
  python3 test/plc_handshake_test.py             # boots its own simulated stack
  python3 test/plc_handshake_test.py --dry-run   # just probe a slave already on :1502
"""
import argparse
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "bridge"))

SHM = os.environ.get("EROBO_TEST_SHM", "/dev/shm/erobo10_plctest")
WS_PORT, HTTP_PORT, MB_PORT = 18766, 18081, 11503
FAILS = []

# ---- register map (mirrors plc/erobo_cell.st) -------------------------------
IR_MODE, IR_ENABLED, IR_ESTOP, IR_MOVING = 0, 1, 2, 3
IR_STOPBITS, IR_PROG_RUNNING, IR_PROG_CYCLES = 8, 9, 10
IR_WD_STATE, IR_WD_SINCE_MS, IR_WD_CLIENTS = 13, 14, 15
HR_SPEED, HR_COMMAND, HR_PROGNUM, HR_RESULT, HR_HEARTBEAT, HR_WD_TIMEOUT = 0, 1, 2, 3, 4, 5

CMD_START_PROGRAM, CMD_STOP, CMD_ENABLE, CMD_DISABLE, CMD_RESET, CMD_ESTOP = 1, 2, 3, 4, 5, 6
MODE_IDLE = 0
WD_DISARMED, WD_ARMED, WD_TRIPPED = 0, 1, 2

PICK_PLACE_PROGRAM = 1
PRODUCTION_SPEED = 800          # 80.0 %
WD_TIMEOUT_MS = 500
SCAN_MS = 100                   # PLC scan / heartbeat period


def check(cond, name):
    print(("  PASS  " if cond else "  FAIL  ") + name)
    if not cond:
        FAILS.append(name)


def http(method, path, body=None, token=None, port=None):
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port or HTTP_PORT, path), method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", "Bearer " + token)
    data = json.dumps(body).encode() if body is not None else None
    try:
        with urllib.request.urlopen(req, data, timeout=10) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"{}")


# ---------------------------------------------------------------------------
class PlcSim:
    """A Modbus TCP master that behaves like the ladder program.

    Holds ONE persistent connection, exactly like a real PLC: the robot's link
    watchdog treats a dropped connection as a lost PLC, so open/close-per-request
    would (correctly) trip it.
    """

    # cell states -- same names as erobo_cell.st
    FAULTED, IDLE, START_REQ, RUNNING, INDEXING = 0, 1, 2, 3, 4

    def __init__(self, host="127.0.0.1", port=MB_PORT, unit=1):
        self.s = socket.create_connection((host, port), timeout=5)
        self.s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.unit, self._tid = unit, 0
        self.IR = [0] * 16
        self.HR = [0] * 6
        # cell state
        self.state = self.IDLE
        self.fault = False
        self.fault_code = 0
        self.parts_produced = 0
        self.outfeed_conveyor = False
        self.starts_issued = 0
        self._prog_run_edge = False
        self._hb = 0
        self._t_state = time.time()
        self._configured = False

    # ---- raw Modbus ------------------------------------------------------
    def _txn(self, pdu):
        self._tid = (self._tid + 1) & 0xFFFF
        self.s.sendall(struct.pack(">HHHB", self._tid, 0, len(pdu) + 1, self.unit) + pdu)
        hdr = b""
        while len(hdr) < 7:
            hdr += self.s.recv(7 - len(hdr))
        _, _, ln, _ = struct.unpack(">HHHB", hdr)
        body = b""
        while len(body) < ln - 1:
            body += self.s.recv(ln - 1 - len(body))
        if body[0] & 0x80:
            raise IOError("modbus exception fc=%d code=%d" % (body[0] & 0x7F, body[1]))
        return body

    def read_input_regs(self, addr=0, count=16):
        body = self._txn(struct.pack(">BHH", 4, addr, count))
        n = body[1]
        return list(struct.unpack(">%dH" % (n // 2), body[2:2 + n]))

    def read_holding_regs(self, addr=0, count=6):
        body = self._txn(struct.pack(">BHH", 3, addr, count))
        n = body[1]
        return list(struct.unpack(">%dH" % (n // 2), body[2:2 + n]))

    def write_reg(self, addr, val):
        self._txn(struct.pack(">BHH", 6, addr, val & 0xFFFF))

    def write_regs(self, addr, vals):
        body = struct.pack(">BHHB", 16, addr, len(vals), 2 * len(vals))
        body += b"".join(struct.pack(">H", v & 0xFFFF) for v in vals)
        self._txn(body)

    def close(self):
        try:
            self.s.close()
        except Exception:
            pass

    # ---- decoded status (rung 1 terms) -----------------------------------
    @property
    def robot_estop(self):      return self.IR[IR_ESTOP] != 0

    @property
    def robot_prot_stop(self):  return self.IR[IR_STOPBITS] != 0

    @property
    def robot_enabled(self):    return self.IR[IR_ENABLED] != 0

    @property
    def robot_prog_running(self): return self.IR[IR_PROG_RUNNING] != 0

    @property
    def robot_idle(self):       return self.IR[IR_MODE] == MODE_IDLE and self.IR[IR_MOVING] == 0

    @property
    def link_tripped(self):     return self.IR[IR_WD_STATE] == WD_TRIPPED

    @property
    def robot_safe(self):
        return not (self.robot_estop or self.robot_prot_stop or self.link_tripped)

    @property
    def robot_ready(self):
        return (self.robot_safe and self.robot_enabled and self.robot_idle
                and not self.robot_prog_running)

    # ---- one PLC scan ----------------------------------------------------
    def scan(self, part_present=False, cycle_start=False, reset_pb=False):
        self.IR = self.read_input_regs(0, 16)
        self.HR = self.read_holding_regs(0, 6)

        # RUNG 2 -- configuration + heartbeat (always, even when faulted)
        if not self._configured:
            self.write_regs(HR_SPEED, [PRODUCTION_SPEED, 0, 0])   # speed, no command
            self.write_reg(HR_WD_TIMEOUT, WD_TIMEOUT_MS)          # arm the link watchdog
            self._configured = True
        self._hb = (self._hb + 1) % 32000
        self.write_reg(HR_HEARTBEAT, self._hb)

        # RUNG 1 -- safety interlock (highest priority)
        if not self.robot_safe:
            if not self.fault:
                self.fault = True
                self.fault_code = 2 if self.link_tripped else 1
            self.state = self.FAULTED
            self.outfeed_conveyor = False
        if self.fault and reset_pb and self.robot_safe:
            self.write_regs(HR_COMMAND, [CMD_RESET, 0])
            self.fault, self.fault_code, self.state = False, 0, self.IDLE

        # readiness: enable the drives if they are off and we are safe
        if not self.fault and self.robot_safe and not self.robot_enabled:
            self.write_regs(HR_COMMAND, [CMD_ENABLE, 0])

        # RUNGS 3 & 4 -- the sequencer
        if self.state == self.IDLE:
            self.outfeed_conveyor = False
            if part_present and cycle_start and self.robot_ready and not self.fault:
                self.write_regs(HR_PROGNUM, [PICK_PLACE_PROGRAM])      # HR2 first
                self.write_reg(HR_COMMAND, CMD_START_PROGRAM)          # then trigger
                self.starts_issued += 1
                self.state, self._t_state = self.START_REQ, time.time()

        elif self.state == self.START_REQ:
            if self.HR[HR_RESULT] == 2:
                self.fault, self.fault_code, self.state = True, 5, self.FAULTED
            elif self.robot_prog_running:
                self.state, self._t_state = self.RUNNING, time.time()
            elif time.time() - self._t_state > 3.0:
                self.write_regs(HR_COMMAND, [CMD_STOP, 0])
                self.fault, self.fault_code, self.state = True, 3, self.FAULTED

        elif self.state == self.RUNNING:
            if self._prog_run_edge and not self.robot_prog_running:     # falling edge
                self.parts_produced += 1
                self.outfeed_conveyor = True
                self.state, self._t_state = self.INDEXING, time.time()
            elif time.time() - self._t_state > 60.0:
                self.write_regs(HR_COMMAND, [CMD_STOP, 0])
                self.fault, self.fault_code, self.state = True, 4, self.FAULTED

        elif self.state == self.INDEXING:
            if time.time() - self._t_state > 1.0:
                self.outfeed_conveyor = False
                self.state = self.IDLE

        self._prog_run_edge = self.robot_prog_running
        return self.state

    def run_scans(self, seconds, **io):
        """Scan continuously for N seconds (keeps the heartbeat alive)."""
        end = time.time() + seconds
        while time.time() < end:
            self.scan(**io)
            time.sleep(SCAN_MS / 1000.0)

    def scan_until(self, pred, timeout, **io):
        """Scan until pred(self) is true. Returns True if it happened in time."""
        end = time.time() + timeout
        while time.time() < end:
            self.scan(**io)
            if pred(self):
                return True
            time.sleep(SCAN_MS / 1000.0)
        return False


# ---------------------------------------------------------------------------
def create_pick_place_program(token):
    """Teach a waypoint at the current pose and save a pick-place program."""
    http("POST", "/api/v1/command", {"cmd": "wp_save", "name": "plc-home"}, token=token)
    steps = [
        {"type": "set_do", "do": 0, "value": 1},     # close gripper
        {"type": "wait", "sec": 0.3},
        {"type": "set_do", "do": 0, "value": 0},     # release at place
        {"type": "wait", "sec": 0.3},
    ]
    code, r = http("POST", "/api/v1/programs",
                   {"name": "plc pick-place", "speed": 0.8, "steps": steps}, token=token)
    return code, r


def run_tests():
    print("\n== A. production cycle ==")
    code, r = http("POST", "/api/v1/auth/login", {"user": "admin", "pin": "1234"})
    token = r.get("token")
    check(bool(token), "REST login for program setup")
    code, r = create_pick_place_program(token)
    check(code in (200, 201), "pick-place program created (HTTP %d)" % code)

    plc = PlcSim()
    try:
        # settle: let the PLC configure, arm the watchdog and enable the drives
        plc.run_scans(1.5)
        check(plc.IR[IR_WD_CLIENTS] >= 1, "robot sees the PLC connected")
        check(plc.IR[IR_WD_STATE] == WD_ARMED,
              "link watchdog ARMED once the PLC writes (state=%d)" % plc.IR[IR_WD_STATE])
        check(plc.robot_enabled, "PLC enabled the drives via HR1=3")
        check(plc.robot_ready, "robot reports READY to the PLC")

        for part in (1, 2):
            started = plc.scan_until(lambda p: p.state == p.RUNNING, 6.0,
                                     part_present=True, cycle_start=True)
            check(started, "part %d: program START accepted, robot reports running" % part)
            done = plc.scan_until(lambda p: p.parts_produced == part, 30.0,
                                  part_present=True, cycle_start=True)
            check(done, "part %d: cycle-complete edge detected, part counted" % part)
            check(plc.outfeed_conveyor, "part %d: outfeed conveyor indexed on completion" % part)
            plc.scan_until(lambda p: p.state == p.IDLE, 4.0)     # finish the index pulse
            check(not plc.outfeed_conveyor, "part %d: conveyor pulse ended, back to IDLE" % part)

        check(plc.parts_produced == 2, "production counter = 2 (%d)" % plc.parts_produced)
        check(plc.HR[HR_RESULT] == 1, "robot acknowledged the last command OK (HR3=1)")
        check(not plc.fault, "no spurious faults during production")

        # ---- B. safety interlock -----------------------------------------
        print("\n== B. safety interlock ==")
        starts_before = plc.starts_issued
        plc.write_regs(HR_COMMAND, [CMD_ESTOP, 0])               # protective stop raised
        seen = plc.scan_until(lambda p: not p.robot_safe, 5.0)
        check(seen, "PLC observed the robot leaving the safe state")
        plc.run_scans(1.5, part_present=True, cycle_start=True)  # keep asking for a cycle
        check(plc.fault and plc.fault_code == 1,
              "cell FAULTED on the safety interlock (code=%d)" % plc.fault_code)
        check(plc.state == plc.FAULTED, "sequencer forced to FAULTED")
        check(not plc.outfeed_conveyor, "conveyor dropped on fault")
        check(plc.starts_issued == starts_before,
              "NO start issued while the stop is latched (%d starts)" % (plc.starts_issued - starts_before))

        plc.write_regs(HR_COMMAND, [CMD_RESET, 0])               # clear at the robot
        cleared = plc.scan_until(lambda p: p.robot_safe, 6.0)
        check(cleared, "robot cleared the protective stop after reset")
        recovered = plc.scan_until(lambda p: not p.fault, 4.0, reset_pb=True)
        check(recovered, "cell fault cleared by operator Reset (rung 1 latch)")
        restarted = plc.scan_until(lambda p: p.state == p.RUNNING, 8.0,
                                   part_present=True, cycle_start=True)
        check(restarted, "production resumes normally after recovery")
        plc.scan_until(lambda p: p.state == p.IDLE, 30.0, part_present=True, cycle_start=True)

        # ---- C. link watchdog --------------------------------------------
        print("\n== C. PLC link watchdog ==")
        check(plc.IR[IR_WD_STATE] == WD_ARMED, "watchdog armed before the fault injection")
        print("  (simulating a crashed PLC: no writes for %d ms)" % (3 * WD_TIMEOUT_MS))
        time.sleep(3 * WD_TIMEOUT_MS / 1000.0)                   # stop scanning entirely
        regs = plc.read_input_regs(0, 16)                        # read-only: no watchdog kick
        check(regs[IR_WD_STATE] == WD_TRIPPED,
              "robot TRIPPED the link watchdog on PLC silence (state=%d)" % regs[IR_WD_STATE])
        check(regs[IR_WD_SINCE_MS] >= WD_TIMEOUT_MS,
              "watchdog reports the silence gap (%d ms)" % regs[IR_WD_SINCE_MS])
        check(regs[IR_ESTOP] != 0 or regs[IR_MODE] in (2, 3),
              "robot drove itself to a safe state without the PLC (mode=%d estop=%d)"
              % (regs[IR_MODE], regs[IR_ESTOP]))
        code, met = http("GET", "/api/v1/metrics")
        link = (met or {}).get("plc_link") or {}
        check(link.get("state_name") == "tripped",
              "controller reports plc_link tripped on /metrics (%s)" % link.get("state_name"))
        check((met.get("counters") or {}).get("plc_watchdog_trips", 0) >= 1,
              "watchdog trip counted in controller metrics")
        code, evs = http("GET", "/api/v1/events?level=alarm&limit=50")
        codes = [e.get("code") for e in (evs or {}).get("events", [])]
        check("PLC_LINK_LOST" in codes, "PLC_LINK_LOST alarm recorded in the event log")

        # recovery: writing again must re-arm
        plc.write_reg(HR_HEARTBEAT, 1)
        regs = plc.read_input_regs(0, 16)
        check(regs[IR_WD_STATE] == WD_ARMED, "watchdog re-arms when the PLC comes back")
    finally:
        plc.close()

    # dropped connection is detected too (no timeout wait needed)
    plc2 = PlcSim()
    plc2.write_reg(HR_WD_TIMEOUT, WD_TIMEOUT_MS)
    plc2.write_reg(HR_HEARTBEAT, 1)
    plc2.close()
    time.sleep(0.4)
    probe = PlcSim()
    regs = probe.read_input_regs(0, 16)
    check(regs[IR_WD_STATE] == WD_TRIPPED, "dropped PLC connection trips the watchdog immediately")
    probe.close()


def dry_run(port):
    print("probing Modbus slave on 127.0.0.1:%d ..." % port)
    p = PlcSim(port=port)
    regs = p.read_input_regs(0, 16)
    hold = p.read_holding_regs(0, 6)
    print("  input regs 0-15 :", regs)
    print("  holding regs 0-5:", hold)
    print("  mode=%d enabled=%d estop=%d prog_running=%d watchdog=%d clients=%d"
          % (regs[IR_MODE], regs[IR_ENABLED], regs[IR_ESTOP],
             regs[IR_PROG_RUNNING], regs[IR_WD_STATE], regs[IR_WD_CLIENTS]))
    p.close()
    print("OK -- slave is answering; point your PLC's Modbus client here.")


def main():
    ap = argparse.ArgumentParser(description="PLC <-> eRoBo Modbus handshake test")
    ap.add_argument("--dry-run", action="store_true",
                    help="probe an already-running slave (default port 1502) and exit")
    ap.add_argument("--port", type=int, default=1502, help="Modbus port for --dry-run")
    args = ap.parse_args()

    if args.dry_run:
        try:
            dry_run(args.port)
            sys.exit(0)
        except Exception as e:
            print("FAILED: %s" % e)
            sys.exit(1)

    os.environ["EROBO_SHM"] = SHM
    run_dir = tempfile.mkdtemp(prefix="erobo_plctest_run_")
    os.environ["EROBO_RUN_DIR"] = run_dir
    print("run dir:", run_dir)
    if os.path.exists(SHM):
        os.unlink(SHM)
    procs = []

    def spawn(cmd, cwd=ROOT):
        p = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        procs.append(p)
        return p

    try:
        print("== booting simulated stack ==")
        spawn([os.path.join(ROOT, "bin", "control_node"), "--shm", SHM])
        time.sleep(0.6)
        spawn([os.path.join(ROOT, "bin", "motion_planner"), "--shm", SHM])
        spawn([os.path.join(ROOT, "bin", "ik_solver"), "--shm", SHM])
        time.sleep(0.6)
        spawn([sys.executable, os.path.join(ROOT, "controller", "erobo_controld.py"),
               "--shm", SHM, "--host", "127.0.0.1", "--modbus-port", str(MB_PORT),
               "--ws-port", str(WS_PORT), "--http-port", str(HTTP_PORT)])
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                urllib.request.urlopen("http://127.0.0.1:%d/api/v1/state" % HTTP_PORT, timeout=1)
                break
            except Exception:
                time.sleep(0.4)
        else:
            print("controller failed to come up")
            sys.exit(2)
        print("== running PLC handshake tests ==")
        run_tests()
    finally:
        for p in procs:
            try:
                p.send_signal(signal.SIGINT)
            except Exception:
                pass
        time.sleep(0.8)
        for p in procs:
            try:
                p.kill()
            except Exception:
                pass
        if os.path.exists(SHM):
            os.unlink(SHM)

    print()
    if FAILS:
        print("PLC HANDSHAKE: %d FAILURES:" % len(FAILS))
        for f in FAILS:
            print("  - " + f)
        sys.exit(1)
    print("PLC HANDSHAKE OK -- production cycle, safety interlock and link watchdog all verified")
    sys.exit(0)


if __name__ == "__main__":
    main()
