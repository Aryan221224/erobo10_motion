# eRoBo 10 — PLC cell program

Ladder / Structured Text cell controller that sequences an eRoBo 10 pick-and-place
station over **Modbus TCP** (`robot:1502`, unit id 1).

| File | What it is |
|---|---|
| `erobo_cell.st` | The cell program in IEC 61131-3 Structured Text — imports into CCW, TIA (SCL), CODESYS, OpenPLC |
| `README.md` | This file: ladder rungs, tag table, and how to build/run it against the simulator |
| `modbus_map.csv` | The register map as a tag-import table (paste into your PLC's tag editor) |

The full integration rationale, register map and safety caveats live in
[`../docs/PLC_INTEGRATION.md`](../docs/PLC_INTEGRATION.md).

---

## 1. Cell description

```
   infeed conveyor            eRoBo 10 cobot            outfeed conveyor
   ──────────────▶  [part]      (pick & place)      [part]  ──────────────▶
        │                            │                          ▲
   part-present sensor          Modbus TCP :1502            index pulse (DO)
        │                            │                          │
        └──────────────────▶  ┌──────────────┐  ◀───────────────┘
                              │     PLC      │
                              │ (this file)  │
                              └──────────────┘
```

Sequence: part arrives → PLC verifies the robot is safe *and* ready → PLC selects
and triggers the taught pick-place program → PLC watches the program run and
finish → PLC counts the part and indexes the outfeed conveyor → repeat.

---

## 2. Tag table

### Process I/O (physical terminals)

| Tag | Addr | Type | Description |
|---|---|---|---|
| `PartPresent` | %I0.0 | BOOL | Infeed part-present sensor |
| `GuardClosed` | %I0.1 | BOOL | Guard-door monitoring contact (status, **not** the safety channel) |
| `CycleStartPB` | %I0.2 | BOOL | Operator cycle-start pushbutton |
| `ResetPB` | %I0.3 | BOOL | Fault reset pushbutton |
| `OutfeedConveyor` | %Q0.0 | BOOL | Outfeed conveyor motor |
| `CellReadyLamp` | %Q0.1 | BOOL | Green lamp — cell ready |
| `FaultLamp` | %Q0.2 | BOOL | Red lamp — cell faulted |

### Robot status — Modbus **input registers** (FC04, read every scan → `IR[]`)

| Idx | Tag | Meaning |
|---|---|---|
| 0 | `IR_MODE` | 0 idle, 1 moving, 2 stopping, 3 estop, 4 hold, 5 freedrive |
| 1 | `IR_ENABLED` | drives enabled |
| 2 | `IR_ESTOP` | E-stop active |
| 3 | `IR_MOVING` | robot in motion |
| 8 | `IR_STOPBITS` | b0 safety · b1 contact · b2 self-collision |
| 9 | `IR_PROG_RUNNING` | program executing (the cycle signal) |
| 10 | `IR_PROG_CYCLES` | completed cycles of the running program |
| 13 | `IR_WD_STATE` | PLC link watchdog: 0 disarmed, 1 armed, **2 tripped** |

### Robot commands — Modbus **holding registers** (FC03/06/16 → `HR[]`)

| Idx | Tag | Meaning |
|---|---|---|
| 0 | `HR_SPEED` | speed override ×1000 (50–1000) |
| 1 | `HR_COMMAND` | 1 start program(HR2) · 2 stop · 3 enable · 4 disable · 5 reset · 6 E-STOP · 7/8 freedrive |
| 2 | `HR_PROGNUM` | program number (1-based, creation order) |
| 3 | `HR_RESULT` | last command result: 1 ok, 2 error |
| 4 | `HR_HEARTBEAT` | **write every scan** — arms and kicks the robot's link watchdog |
| 5 | `HR_WD_TIMEOUT` | watchdog timeout [ms], 0 = disarm |

---

## 3. The four rungs

### Rung 1 — Safety interlock (evaluated first, highest priority)

Any protective stop, E-stop, guard opening, comms loss or tripped link faults the
cell, drops the conveyor, cancels an in-flight request and **inhibits every start**.
Latched until the cause clears *and* the operator presses Reset.

```
     ModbusOnline  GuardClosed   /RobotEStop  /RobotProtStop  /LinkTripped        RobotSafe
 ──────┤ ├──────────┤ ├───────────┤/├───────────┤/├─────────────┤/├──────────────────( )────
                                                                                RobotSafe
 ──────┤/├──────────────────────────────────────────────────────────────────────────( S )───
                                                                                  Fault
        Fault        ResetPB      RobotSafe                                        Fault
 ──────┤ ├──────────┤ ├──────────┤ ├────────────────────────────────────────────────( R )───
                                                                            + HR1 := 5 (reset)
```

### Rung 2 — Link watchdog / heartbeat

The PLC proves it is alive by writing `HR4` every 100 ms. Plain Modbus TCP has no
link supervision (PROFINET gives you this for free), so if this PLC crashes or its
cable is pulled, **the robot's own watchdog stops it** — the cell never keeps
running unsupervised.

```
     ModbusOnline        TON  tHeartbeat (PT := T#100ms)
 ──────┤ ├────────────────[TON]───────────────┐
                                              │  Q
                                              ├──┤ ├──▶ HeartbeatCounter := +1
                                              │        HR4 := HeartbeatCounter
                                              │        WriteHeartbeat := TRUE   (FC06)
     ModbusOnline    /Configured              │
 ──────┤ ├─────────────┤/├────────────────────┴──▶ HR5 := 500 ms   (arm watchdog)
                                                   HR0 := 800      (80 % speed)
```

### Rung 3 — Start cycle

```
     PartPresent  CycleStartPB   RobotReady    /Fault      State = IDLE
 ──────┤ ├──────────┤ ├───────────┤ ├───────────┤/├───────────┤ ├──────────┐
                                                                           │
                                          HR2 := PICK_PLACE_PROGRAM  ◀─────┤
                                          HR1 := 1  (start program)  ◀─────┤   FC16
                                          State := START_REQ         ◀─────┘
```

`RobotReady = RobotSafe AND enabled AND idle AND not already running` — the robot
is re-checked at the instant of the write, not just when the part arrived.

### Rung 4 — Cycle complete, production count, and timeouts

```
  4a  START-REQUEST TIMEOUT
      State=START_REQ    IR9 (prog running)                    State := RUNNING
 ──────────┤ ├────────────────┤ ├────────────────────────────────────( )──────
      State=START_REQ    tStart.Q (3 s)                    Fault, FaultCode := 3
 ──────────┤ ├────────────────┤ ├────────────────────────────────────( S )────

  4b  CYCLE COMPLETE  (falling edge of "program running")
      State=RUNNING   ProgRunEdge   /IR9                PartsProduced := +1
 ──────────┤ ├───────────┤ ├────────┤/├────────────────────( CTU )────────────
                                                            OutfeedConveyor ( )
                                                            State := INDEXING
      State=RUNNING    tCycle.Q (60 s)                  Fault, FaultCode := 4
 ──────────┤ ├────────────────┤ ├────────────────────────────────────( S )────
                                                            + HR1 := 2 (stop)

  4c  CONVEYOR INDEX
      State=INDEXING   tIndex.Q (1 s)          OutfeedConveyor (R), State := IDLE
 ──────────┤ ├────────────────┤ ├────────────────────────────────────( )──────
```

**Fault codes:** 1 safety · 2 link/comms · 3 start timeout · 4 cycle timeout ·
5 command rejected by robot.

---

## 4. Build and run it against the simulator (no hardware needed)

The repo ships a full simulation mode, so the PLC program can be developed and
tested against a live Modbus slave on a laptop.

```bash
# 1. Build and start the simulated robot + controller (exposes Modbus on :1502)
cd <repo>
./scripts/build.sh
./scripts/run.sh                 # sim control plane + bridge
python3 controller/erobo_controld.py --shm /dev/shm/erobo10_shm   # Modbus TCP :1502

# 2. Verify the slave answers before touching the PLC software
python3 test/plc_handshake_test.py --dry-run
```

Then point the PLC at it:

| Software | Modbus client | Configuration |
|---|---|---|
| **Connected Components Workbench** (free) | `MSG_MODBUS2` | Target `127.0.0.1`, port `1502`, unit `1`. One msg block for the FC04 status poll (addr 0, len 16 → `IR[]`), one for the FC16 command write (addr 0, len 6 ← `HR[]`). |
| **TIA Portal + PLCSIM** | `MB_CLIENT` | `CONNECT` struct: `RemoteAddress 127.0.0.1`, `RemotePort 1502`. `MB_MODE 0`/`MB_DATA_ADDR 30001` for the FC04 poll, `MB_MODE 1`/`40001` for the write. |
| **CODESYS / OpenPLC** | Modbus TCP master device | Add a slave at `127.0.0.1:1502`, unit 1; map input regs 0–15 → `IR[]`, holding 0–5 → `HR[]`. |

Run `plc_handshake_test.py` (below) first — it plays the identical sequence in
Python, so if that passes and your ladder does not, the fault is in the PLC
configuration, not the robot.

---

## 5. Verification

```bash
python3 test/plc_handshake_test.py       # boots the sim stack and runs the full cycle
```

The test executes this exact rung logic programmatically: full production cycle,
safety-interlock abort, and the link-watchdog trip. See
[`../docs/PLC_INTEGRATION.md`](../docs/PLC_INTEGRATION.md) §6.

---

## 6. Safety

This program performs **process sequencing with safety-state interlocking**. The
protective-stop and E-stop registers it reads are *status*, and Modbus TCP is not
a safety-rated channel. Category-rated stop functions must be implemented in the
hardware E-stop / STO circuit through a safety relay or safety PLC per
ISO 10218-1 and ISO 13849. Nothing here may be relied on as a safety function.
