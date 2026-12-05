"""Build Z-only moves without relying on model-specific FORCE_MOVE macros."""

import math
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class ZMovePlan:
    script: str
    recovery: str
    timeout: int


def _number(value, name):
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"Invalid {name}") from None
    if not math.isfinite(result):
        raise ValueError(f"Invalid {name}")
    return result


def build_z_move(printer, distance, speed=2):
    status = printer.get_stat("toolhead")
    if not status or not isinstance(status.get("homed_axes"), str):
        raise ValueError("Printer position is unavailable. Refresh the printer status before moving.")
    if printer.get_stat("print_stats", "state") in ("printing", "paused"):
        raise ValueError("Finish or cancel the print before moving.")
    config = printer.get_config_section("printer") or {}
    z_config = printer.get_config_section("stepper_z") or {}
    steppers = sorted(name for name in printer.get_config_section_list("stepper_z")
                      if re.fullmatch(r"stepper_z\d*", name))
    if "stepper_z" not in steppers:
        raise ValueError("Z stepper configuration is unavailable.")
    distance = _number(distance, "Z distance")
    speed = min(_number(speed, "Z speed"),
                _number(config.get("max_z_velocity", config.get("max_velocity", 2)), "max_z_velocity"),
                _number(config.get("max_velocity", 2), "max_velocity"))
    accel = min(60, _number(config.get("max_z_accel", config.get("max_accel", 60)), "max_z_accel"),
                _number(config.get("max_accel", 60), "max_accel"))
    low = _number(z_config.get("position_min", 0), "Z minimum")
    high = _number(z_config.get("position_max"), "Z maximum")
    if not distance or speed <= 0 or accel <= 0 or high <= low or abs(distance) > high - low:
        raise ValueError("The requested Z move exceeds the configured travel or speed limits.")
    commands = {str(name).upper() for name in printer.available_commands}
    homed = "z" in status["homed_axes"].lower()
    has_macro = any(name.upper() == "GCODE_MACRO FORCE_MOVE"
                    for name in printer.get_config_section_list("gcode_macro "))
    # Native FORCE_MOVE moves only one stepper. Multi-Z must use the whole rail.
    coordinated = not homed and (len(steppers) > 1 or has_macro)
    if not homed and config.get("kinematics") not in ("cartesian", "corexy", "hybrid_corexy"):
        raise ValueError("This kinematics requires homing before a Z move.")
    if coordinated and "SET_KINEMATIC_POSITION_Z" not in commands:
        raise ValueError("Coordinated unhomed Z movement is not supported by this firmware.")
    if not homed and not coordinated and "FORCE_MOVE" not in commands:
        raise ValueError("Enable force_move in the printer configuration before moving.")

    state = "KS_Z_MOVE"
    restore = f"RESTORE_GCODE_STATE NAME={state} MOVE=0"
    script = [f"SAVE_GCODE_STATE NAME={state}"]
    recovery = ["M400"]
    if homed:
        position = status.get("position")
        if not isinstance(position, (list, tuple)) or len(position) < 3:
            raise ValueError("Printer position is unavailable. Refresh the printer status before moving.")
        target = _number(position[2], "Z position") + distance
        if not low <= target <= high:
            raise ValueError("The requested Z move exceeds the configured travel or speed limits.")
    else:
        script.extend(f"SET_STEPPER_ENABLE STEPPER={name} ENABLE=1" for name in steppers)
        script.append("G4 P2000")
    if coordinated:
        # Center both endpoints within the configured range, for either sign.
        # G91 makes this independent of G92/tool offsets and incoming G90/G91.
        start = (low + high - distance) / 2
        script.append(f"SET_KINEMATIC_POSITION_Z Z={start:.6f}")
        # The MINGDA Z-only positioning extension marks Z as homed. Match the
        # existing multi-Z macros' M18 Z cleanup so synthetic homing cannot leak.
        recovery.append("M18 Z")
    if homed or coordinated:
        script.extend(("G91", "M220 S100", f"G1 Z{distance:g} F{speed * 60:g}"))
    else:
        script.append(f"FORCE_MOVE STEPPER=stepper_z DISTANCE={distance:g} VELOCITY={speed:g} ACCEL={accel:g}")
    script.append("M400")
    if coordinated:
        script.append("M18 Z")
    script.append(restore)
    recovery.append(restore)
    return ZMovePlan("\n".join(script), "\n".join(recovery),
                     math.ceil(abs(distance) / speed + speed / accel + 62))


class ZMoveOperation:
    """Keep an in-flight move locked across panel navigation and late replies."""

    def __init__(self, ws, schedule, cancel):
        self.ws = ws
        self.schedule = schedule
        self.cancel = cancel
        self.state = "idle"
        self.message = ""
        self.timer = None
        self.listener = None
        self.serial = 0
        self.setup_complete = False
        self.purpose = None

    @property
    def locked(self):
        return self.state in ("moving", "recovering", "unknown")

    def _notify(self):
        if self.listener:
            self.listener()

    def _cancel_timer(self):
        if self.timer is not None:
            self.cancel(self.timer)
            self.timer = None

    def start(self, plan, purpose=None):
        if self.locked:
            return False
        self.serial += 1
        self.purpose = purpose
        serial = self.serial
        self.state, self.message = "moving", ""
        self._notify()
        self.timer = self.schedule(plan.timeout, self._timeout, serial)
        try:
            sent = self.ws.klippy.gcode_script(plan.script, self._reply, serial, plan)
        except Exception as error:
            # A transport exception may occur after the printer received it.
            self._cancel_timer()
            self.state, self.message = "unknown", str(error)
            self._notify()
            return False
        if not sent:
            self._cancel_timer()
            self.state = "failed"
            self.message = "The move was not sent. Check the connection and printer status."
            self._notify()
        return sent

    def _timeout(self, serial):
        self.timer = None
        if serial == self.serial and self.locked:
            self.state = "unknown"
            self.message = "Movement result is unknown. Do not repeat the move; check the printer."
            self._notify()
        return False

    def _reply(self, response, method, params, serial, plan):
        if serial != self.serial or self.state not in ("moving", "unknown"):
            return False
        self._cancel_timer()
        if response.get("result") == "ok" and "error" not in response:
            self.state, self.message = "complete", ""
            if self.purpose == "setup":
                self.setup_complete = True
            self._notify()
            return False
        error = response.get("error", {})
        self.message = str(error.get("message", error)) if isinstance(error, dict) else str(error)
        self.message = self.message or "The printer did not confirm the move."
        self.state = "recovering"
        self._notify()
        self.timer = self.schedule(60, self._timeout, serial)
        try:
            sent = self.ws.klippy.gcode_script(plan.recovery, self._recovered, serial)
        except Exception:
            sent = False
        if not sent:
            self._cancel_timer()
            self.state = "unknown"
            self._notify()
        return False

    def _recovered(self, response, method, params, serial):
        if serial != self.serial or self.state not in ("recovering", "unknown"):
            return False
        self._cancel_timer()
        self.state = "failed" if response.get("result") == "ok" and "error" not in response else "unknown"
        self._notify()
        return False


def get_z_move_operation(screen, schedule, cancel):
    operations = getattr(screen, "_z_move_operations", None)
    if operations is None:
        operations = screen._z_move_operations = {}
    key = screen.connected_printer
    operation = operations.get(key)
    if operation is None or (operation.ws is not screen._ws and not operation.locked):
        operation = operations[key] = ZMoveOperation(screen._ws, schedule, cancel)
    return operation
