# PLC Integration — eRoBo 10 in an automated cell

How a PLC sequences an eRoBo 10 over Modbus TCP: the cell scenario, the
register-to-rung mapping, the link watchdog, and the safety boundary.

Deliverables: [`plc/erobo_cell.st`](../plc/erobo_cell.st) (the cell program),
[`plc/README.md`](../plc/README.md) (ladder rungs + tag table),
[`test/plc_handshake_test.py`](../test/plc_handshake_test.py) (automated proof).

---

## 1. The cell

A single-station pick-and-place cell. The PLC is the **cell master** — it owns
sequencing, part tracking and the conveyors. The robot is a **motion resource**
that executes taught programs on request and reports its status.

```
   infeed conveyor            eRoBo 10 cobot            outfeed conveyor
   ──────────────▶  [part]      (pick & place)      [part]  ──────────────▶
        │                            │                          ▲
   part-present sensor          Modbus TCP :1502            index pulse (DO)
        │                            │                          │
        └──────────────────▶  ┌──────────────┐  ◀───────────────┘
                              │     PLC      │
                              └──────────────┘
```

This split is deliberate and matches industrial practice: motion detail stays in
the robot (where the kinematics, dynamics and safety monitors live), while cell
logic stays in the PLC (where the plant's I/O, interlocks and MES links live).
The fieldbus carries *intent and status*, not trajectories.

---

## 2. Why Modbus TCP, and what it does not give you

The controller exposes Modbus TCP because it is the lowest-common-denominator
fieldbus: every PLC brand can talk it without licensed option cards, which is what
makes an affordable cobot deployable in a mixed-vendor plant.

What it does **not** give you — and this matters — is the link supervision that
PROFINET/EtherNet-IP provide implicitly through their cyclic IO relationship. A
plain Modbus slave answers whoever asks and has no opinion about whether its
master is still alive. That gap is closed explicitly here (§4).

| | Modbus TCP (this controller) | PROFINET / EtherNet-IP | PROFIsafe / CIP Safety |
|---|---|---|---|
| Process data | ✅ | ✅ | ✅ |
| Link supervision | ⚠️ added explicitly (§4) | ✅ built in | ✅ built in |
| Safety-rated stop | ❌ never | ❌ | ✅ certified |
| Vendor lock-in | none | option card | safety PLC required |

---

## 3. Register ↔ rung mapping

Full map: [`INTEGRATION_API.md §3`](INTEGRATION_API.md) · importable tag table:
[`plc/modbus_map.csv`](../plc/modbus_map.csv).

| Rung | Reads | Writes | Purpose |
|---|---|---|---|
| **1 · Safety interlock** | IR2 e-stop · IR8 stop bits · IR13 watchdog | HR1 = 5 (reset) | Fault + inhibit all starts while any stop is latched |
| **2 · Link watchdog** | IR13 state | **HR4 heartbeat** · HR5 timeout · HR0 speed | Prove the PLC is alive every scan; push cell config once |
| **3 · Start cycle** | IR0/1/3 ready · IR9 running | HR2 program № · HR1 = 1 | Trigger the taught program when a part is present |
| **4 · Cycle complete** | IR9 falling edge · HR3 result | HR1 = 2 (stop, on timeout) | Count the part, index the conveyor, catch stalls |

Two details worth copying into any integration:

**Re-check readiness at the instant of the write.** Rung 3 evaluates
`RobotSafe AND enabled AND idle AND not running` in the same scan as the trigger
write — not when the part arrived. State can change in the milliseconds between.

**HR1 is a self-clearing trigger.** The robot executes the command, clears HR1 to
0 and reports the outcome in HR3 (1 ok / 2 error). A PLC writing 0 to reset its own
trigger — or an FC16 block write that carries a 0 — is a no-op, not a command.

---

## 4. The PLC link watchdog

**Problem.** If the PLC crashes or its cable is pulled mid-cycle, a plain Modbus
slave notices nothing. The robot would sit holding a part, mid-program, with no
one sequencing the cell — and the next thing to touch it would be a human.

**Solution.** Bidirectional supervision, implemented in
[`bridge/modbus_server.py`](../bridge/modbus_server.py) and
[`controller/erobo_controld.py`](../controller/erobo_controld.py):

1. The PLC writes **HR4** (heartbeat) every scan — typically every 100 ms — and sets
   the timeout in **HR5** (default 500 ms; 0 disarms).
2. The first write **arms** the watchdog. It stays disarmed until a PLC actually
   takes control, so a robot with no PLC attached is unaffected.
3. The controller polls at 20 Hz. The link is declared lost when **either** no write
   arrives within the timeout, **or** every Modbus connection drops — a pulled cable
   is caught immediately rather than after the timeout.
4. On the trip edge the controller issues an internal **E-STOP request**, logs a
   `PLC_LINK_LOST` alarm and increments `plc_watchdog_trips`.
5. The trip is **edge-triggered**: it fires once and re-arms automatically when the
   PLC starts writing again (logged as `PLC_LINK_OK`).

Observability — the link is visible from all three surfaces:

| Where | What |
|---|---|
| Input reg **13** | 0 disarmed · 1 armed · 2 **tripped** |
| Input reg **14 / 15** | ms since last PLC write · connected clients |
| `GET /api/v1/metrics` | `plc_link: {state_name, timeout_ms, since_write_ms, clients}` |
| Event log | `PLC_LINK_LOST` (alarm) · `PLC_LINK_OK` (info) |

Configure via `settings.json`:

```json
{ "modbus": { "enabled": true, "port": 1502, "watchdog_ms": 500 } }
```

Set `watchdog_ms` to `0` to disable (appropriate only for a read-only SCADA/MES
client that never commands motion). Choose a timeout of **3–5× the PLC's write
period**: too tight nuisance-trips on network hiccups, too loose leaves the cell
unsupervised for longer than a cycle.

---

## 5. Bring-up order

1. Start the stack; confirm the slave answers before touching PLC software:
   `python3 test/plc_handshake_test.py --dry-run`
2. Configure the PLC's Modbus client (CCW `MSG_MODBUS2`, TIA `MB_CLIENT`,
   CODESYS Modbus master) — see [`plc/README.md §4`](../plc/README.md).
3. Poll-only first: read IR0–15, confirm mode/enabled/e-stop track the pendant.
4. Add the heartbeat (HR4 + HR5). Confirm IR13 goes 0 → 1.
5. **Test the watchdog before writing any motion command**: stop the PLC and
   confirm IR13 → 2 and the robot stops. Verify recovery.
6. Only then enable rung 3 (program start), with the cell empty and speed
   override at 20 % (HR0 = 200).
7. Run the FAT/SAT sequence in [`FAT_SAT.md`](FAT_SAT.md).

---

## 6. Verification

```bash
python3 test/plc_handshake_test.py      # boots the sim stack, runs all three cases
```

| Case | What is proven |
|---|---|
| **A · Production cycle** | Readiness check → program start → running/complete edge detection → part counted → conveyor indexed, for 2 consecutive parts, with the correct HR3 acknowledgement |
| **B · Safety interlock** | A protective stop faults the cell, drops the conveyor and **blocks every start** while latched; recovery needs both the cause cleared and an operator reset |
| **C · Link watchdog** | PLC silence trips the link, the robot stops itself, the alarm and metric are recorded, the watchdog re-arms on return, and a dropped connection trips immediately |

The test implements the same rung logic as `plc/erobo_cell.st` in Python, so it
doubles as a reference implementation and as a bisector: if the test passes and
your ladder does not, the fault is in the PLC configuration, not the robot.

Two real defects were found by writing it, both now fixed: a blocking
`future.result()` in the Modbus command hook that stalled the controller's event
loop for up to 2 s (starving every other client), and a `0` written to the trigger
register being reported as a rejected command.

---

## 7. Safety boundary — read this before deploying

**This integration is process sequencing with safety-state interlocking. It is not
a safety function and must not be relied on as one.**

- The e-stop and protective-stop registers the PLC reads are **status**. They tell
  the cell logic what happened; they do not *implement* the stop.
- Modbus TCP is not a safety-rated protocol. It has no black-channel integrity
  measures, no sequence/timestamp protection and no certified failure rate. That is
  the domain of PROFIsafe, CIP Safety or FSoE.
- Category-rated stop functions — E-stop, guard interlocks, enabling devices,
  safe-limited speed — must be implemented in **hardware**: the E-stop chain and
  STO inputs of the drives, through a safety relay or safety PLC, per
  ISO 10218-1 and ISO 13849 with the PL/Cat determined by risk assessment.
- The link watchdog in §4 **improves availability and fault detection**. It is a
  functional interlock, not a safety-rated supervision channel.
- The guard-closed input in the example program is monitoring status only; the
  guard's safety contact must be in the hardware chain.

A collaborative application must additionally be validated per ISO/TS 15066
(power-and-force limiting), and this platform's contact detection is an
opt-in functional feature — see [`SAFETY.md`](SAFETY.md) and
[`CONTACT_DETECTION.md`](CONTACT_DETECTION.md).
