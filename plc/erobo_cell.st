(*=====================================================================
  erobo_cell.st -- IEC 61131-3 Structured Text cell controller for an
  eRoBo 10 pick-and-place station driven over Modbus TCP.

  TARGETS
    * Rockwell Connected Components Workbench (Micro8xx) -- paste as an ST
      Program; Modbus via MSG_MODBUS2.
    * Siemens TIA Portal (S7-1200/1500) -- paste as an SCL block; Modbus via
      MB_CLIENT. Rename ':=' initialisers if your SCL version objects.
    * Any IEC 61131-3 runtime (CODESYS, OpenPLC) -- compiles as-is.

  CELL
    Infeed conveyor delivers a part -> part-present sensor -> PLC verifies the
    robot is safe + ready -> PLC commands the pick-place program -> watches the
    program run and finish -> increments the production counter and indexes the
    outfeed conveyor -> waits for the next part.

  ROBOT INTERFACE (Modbus TCP slave, robot:1502, unit id 1)
    Input registers  (FC04, read)   -> IR[]  : robot status, read every scan
    Holding registers(FC03/06, r/w) -> HR[]  : commands to the robot
    See docs/PLC_INTEGRATION.md and docs/INTEGRATION_API.md for the full map.

  SAFETY NOTE
    This is PROCESS/SEQUENCING logic with safety-state interlocking. The
    protective-stop and E-stop bits read here are STATUS, not a safety-rated
    channel. Category-rated stop functions must be wired through the hardware
    E-stop / STO circuit and a safety relay or safety PLC (ISO 10218-1,
    ISO 13849). Nothing in this file may be relied on as a safety function.
=====================================================================*)

PROGRAM erobo_cell
VAR CONSTANT
    (* ---- Modbus register indices (see docs/PLC_INTEGRATION.md) ---- *)
    IR_MODE            : INT := 0;    (* 0 idle,1 moving,2 stopping,3 estop,4 hold,5 freedrive *)
    IR_ENABLED         : INT := 1;
    IR_ESTOP           : INT := 2;
    IR_MOVING          : INT := 3;
    IR_STOPBITS        : INT := 8;    (* b0 safety  b1 contact  b2 self-collision *)
    IR_PROG_RUNNING    : INT := 9;
    IR_PROG_CYCLES     : INT := 10;
    IR_WD_STATE        : INT := 13;   (* 0 disarmed, 1 armed, 2 TRIPPED *)

    HR_SPEED           : INT := 0;    (* speed override x1000 (50..1000) *)
    HR_COMMAND         : INT := 1;    (* 1 start prog(HR2) 2 stop 3 enable 4 disable
                                         5 reset 6 E-STOP 7/8 freedrive on/off *)
    HR_PROGNUM         : INT := 2;    (* program number, 1-based creation order *)
    HR_RESULT          : INT := 3;    (* 0 none, 1 ok, 2 error *)
    HR_HEARTBEAT       : INT := 4;    (* write every scan: arms/kicks the link watchdog *)
    HR_WD_TIMEOUT      : INT := 5;    (* watchdog timeout [ms], 0 = disarm *)

    CMD_START_PROGRAM  : INT := 1;
    CMD_STOP           : INT := 2;
    CMD_ENABLE         : INT := 3;
    CMD_RESET          : INT := 5;

    MODE_IDLE          : INT := 0;

    (* ---- cell tuning ---- *)
    PICK_PLACE_PROGRAM : INT := 1;      (* program number taught on the robot   *)
    PRODUCTION_SPEED   : INT := 800;    (* 80.0 % speed override                *)
    WD_TIMEOUT_MS      : INT := 500;    (* robot stops if we go quiet this long *)
    HEARTBEAT_MS       : TIME := T#100ms;
    START_TIMEOUT      : TIME := T#3s;  (* program must start within this       *)
    CYCLE_TIMEOUT      : TIME := T#60s; (* program must finish within this      *)
    CONVEYOR_INDEX     : TIME := T#1s;  (* outfeed index pulse                  *)

    (* ---- cell state machine ---- *)
    ST_FAULTED         : INT := 0;
    ST_IDLE            : INT := 1;
    ST_START_REQ       : INT := 2;
    ST_RUNNING         : INT := 3;
    ST_INDEXING        : INT := 4;
END_VAR

VAR
    (* ---- process I/O (map to physical terminals) ---- *)
    PartPresent        : BOOL;      (* %I0.0  infeed part sensor              *)
    GuardClosed        : BOOL;      (* %I0.1  guard-door monitoring contact   *)
    CycleStartPB       : BOOL;      (* %I0.2  operator start pushbutton       *)
    ResetPB            : BOOL;      (* %I0.3  fault reset pushbutton          *)
    OutfeedConveyor    : BOOL;      (* %Q0.0  outfeed conveyor motor          *)
    CellReadyLamp      : BOOL;      (* %Q0.1  green: cell ready               *)
    FaultLamp          : BOOL;      (* %Q0.2  red: cell faulted               *)

    (* ---- Modbus data (filled/consumed by the comms blocks) ---- *)
    IR                 : ARRAY[0..15] OF INT;    (* FC04 poll, every scan  *)
    HR                 : ARRAY[0..5]  OF INT;    (* FC06/FC16 writes       *)
    ModbusOnline       : BOOL;                   (* comms block: no error  *)
    WriteCommand       : BOOL;                   (* pulse -> send HR_COMMAND *)
    WriteHeartbeat     : BOOL;                   (* pulse -> send HR_HEARTBEAT *)

    (* ---- derived robot status ---- *)
    RobotEStop         : BOOL;
    RobotProtStop      : BOOL;
    RobotEnabled       : BOOL;
    RobotIdle          : BOOL;
    RobotProgRunning   : BOOL;
    RobotSafe          : BOOL;
    RobotReady         : BOOL;
    LinkTripped        : BOOL;

    (* ---- sequencing ---- *)
    State              : INT := 1;               (* ST_IDLE *)
    Fault              : BOOL;
    FaultCode          : INT;                    (* 1 safety 2 link 3 start TO
                                                    4 cycle TO 5 cmd reject     *)
    PartsProduced      : DINT;
    ProgRunEdge        : BOOL;                   (* previous IR_PROG_RUNNING    *)
    Configured         : BOOL;

    tHeartbeat         : TON;
    tStart             : TON;
    tCycle             : TON;
    tIndex             : TON;
    HeartbeatCounter   : INT;
END_VAR

(*---------------------------------------------------------------------
  Decode robot status (read from the FC04 poll performed by the comms block)
---------------------------------------------------------------------*)
RobotEStop       := (IR[IR_ESTOP] <> 0);
RobotProtStop    := (IR[IR_STOPBITS] <> 0);            (* any of safety/contact/collision *)
RobotEnabled     := (IR[IR_ENABLED] <> 0);
RobotProgRunning := (IR[IR_PROG_RUNNING] <> 0);
RobotIdle        := (IR[IR_MODE] = MODE_IDLE) AND (IR[IR_MOVING] = 0);
LinkTripped      := (IR[IR_WD_STATE] = 2);

(* Robot is SAFE only when nothing is latched and our link is healthy *)
RobotSafe  := ModbusOnline AND GuardClosed
              AND NOT RobotEStop AND NOT RobotProtStop AND NOT LinkTripped;
RobotReady := RobotSafe AND RobotEnabled AND RobotIdle AND NOT RobotProgRunning;

(*=====================================================================
  RUNG 1 -- SAFETY INTERLOCK  (highest priority, evaluated first)
  Any protective stop, E-stop, guard opening or comms loss faults the cell,
  cancels any in-flight request and inhibits every start. Latched until the
  condition clears AND the operator presses Reset.
=====================================================================*)
IF NOT RobotSafe THEN
    IF NOT Fault THEN
        Fault := TRUE;
        IF NOT ModbusOnline OR LinkTripped THEN FaultCode := 2; ELSE FaultCode := 1; END_IF;
    END_IF;
    State           := ST_FAULTED;
    OutfeedConveyor := FALSE;
    tStart.IN       := FALSE;
    tCycle.IN       := FALSE;
    tIndex.IN       := FALSE;
END_IF;

IF Fault AND ResetPB AND RobotSafe THEN
    (* operator acknowledged and the cause is gone: clear the robot's latch too *)
    HR[HR_COMMAND] := CMD_RESET;
    WriteCommand   := TRUE;
    Fault          := FALSE;
    FaultCode      := 0;
    State          := ST_IDLE;
END_IF;

(*=====================================================================
  RUNG 2 -- LINK WATCHDOG / CONFIGURATION
  We must prove to the robot that this PLC is alive: writing HR_HEARTBEAT arms
  and kicks its link watchdog. If we stop (crash, cable pull), the robot's own
  supervisor stops it -- we do not rely on the robot noticing on its own.
  Configuration (speed + watchdog timeout) is pushed once on first healthy scan.
=====================================================================*)
IF ModbusOnline AND NOT Configured THEN
    HR[HR_WD_TIMEOUT] := WD_TIMEOUT_MS;
    HR[HR_SPEED]      := PRODUCTION_SPEED;
    Configured        := TRUE;                 (* comms block writes HR0..HR5 *)
END_IF;

tHeartbeat(IN := ModbusOnline, PT := HEARTBEAT_MS);
IF tHeartbeat.Q THEN
    tHeartbeat(IN := FALSE);                   (* restart the timer            *)
    HeartbeatCounter := HeartbeatCounter + 1;
    IF HeartbeatCounter > 32000 THEN HeartbeatCounter := 0; END_IF;
    HR[HR_HEARTBEAT] := HeartbeatCounter;
    WriteHeartbeat   := TRUE;                  (* comms block: FC06 -> HR4     *)
END_IF;

(*=====================================================================
  RUNG 3 -- START CYCLE
  Part present + robot ready + operator enabled + no fault  ->  select the
  program (HR2) and trigger it (HR1 := 1). The robot self-clears HR1 and
  reports the outcome in HR3.
=====================================================================*)
CASE State OF

ST_IDLE:
    OutfeedConveyor := FALSE;
    IF PartPresent AND CycleStartPB AND RobotReady AND NOT Fault THEN
        HR[HR_PROGNUM] := PICK_PLACE_PROGRAM;
        HR[HR_COMMAND] := CMD_START_PROGRAM;
        WriteCommand   := TRUE;                (* comms block: FC16 -> HR1..HR2 *)
        tStart(IN := FALSE, PT := START_TIMEOUT);
        State          := ST_START_REQ;
    END_IF;

(*---------------------------------------------------------------------
  RUNG 4a -- START-REQUEST TIMEOUT
  A command that is accepted but never actually starts the program is a real
  failure mode (bad program number, robot disabled between check and write).
  Fault instead of waiting forever.
---------------------------------------------------------------------*)
ST_START_REQ:
    tStart(IN := TRUE, PT := START_TIMEOUT);
    IF HR[HR_RESULT] = 2 THEN                          (* robot rejected the command *)
        Fault := TRUE; FaultCode := 5; State := ST_FAULTED;
    ELSIF RobotProgRunning THEN
        tStart(IN := FALSE);
        tCycle(IN := FALSE, PT := CYCLE_TIMEOUT);
        State := ST_RUNNING;
    ELSIF tStart.Q THEN
        Fault := TRUE; FaultCode := 3; State := ST_FAULTED;
        HR[HR_COMMAND] := CMD_STOP; WriteCommand := TRUE;
    END_IF;

(*---------------------------------------------------------------------
  RUNG 4b -- CYCLE COMPLETE -> COUNT + INDEX CONVEYOR
  Falling edge of "program running" is the completion signal.
---------------------------------------------------------------------*)
ST_RUNNING:
    tCycle(IN := TRUE, PT := CYCLE_TIMEOUT);
    IF ProgRunEdge AND NOT RobotProgRunning THEN       (* falling edge = cycle done *)
        tCycle(IN := FALSE);
        PartsProduced   := PartsProduced + 1;
        OutfeedConveyor := TRUE;
        tIndex(IN := FALSE, PT := CONVEYOR_INDEX);
        State           := ST_INDEXING;
    ELSIF tCycle.Q THEN
        Fault := TRUE; FaultCode := 4; State := ST_FAULTED;
        HR[HR_COMMAND] := CMD_STOP; WriteCommand := TRUE;
    END_IF;

ST_INDEXING:
    tIndex(IN := TRUE, PT := CONVEYOR_INDEX);
    IF tIndex.Q THEN
        tIndex(IN := FALSE);
        OutfeedConveyor := FALSE;
        State           := ST_IDLE;
    END_IF;

ST_FAULTED:
    OutfeedConveyor := FALSE;

END_CASE;

(* edge memory for the program-running signal *)
ProgRunEdge := RobotProgRunning;

(* operator lamps *)
CellReadyLamp := RobotReady AND NOT Fault;
FaultLamp     := Fault;

END_PROGRAM
