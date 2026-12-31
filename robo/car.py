"""Safe wrapper around the PiCar-X body, plus a mock for development on the Mac.

Claude never sees Picarx directly. Every method here clamps speed and duration,
polls the ultrasonic sensor while moving forward, and stops on a cliff reading.
"""
import contextlib
import threading
import time

from . import config

STOP = threading.Event()

ONE_MOVE_AT_A_TIME = threading.RLock()


@contextlib.contextmanager
def body(car):
    """The body for one movement. What the controller was holding ends first: its safety
    checks stand still while something else has the body."""
    with ONE_MOVE_AT_A_TIME:
        car.let_go()
        yield


HOLD_CHECK_MAX_S = 0.35
MOTOR_NOISE_AFTER_S = 0.4
_motors_on = False
_motors_off_at = 0.0


def motors(on: bool) -> None:
    global _motors_on, _motors_off_at
    if _motors_on and not on:
        _motors_off_at = time.time()
    _motors_on = on


def motor_noise(since: float | None = None) -> bool:
    """Are the motors audible now, or (with since) have they been at any moment from then on?"""
    return _motors_on or (time.time() if since is None else since) - _motors_off_at < MOTOR_NOISE_AFTER_S


I2C_BUS = threading.RLock()


def one_i2c_message_at_a_time(i2c_class, adc_class) -> None:
    """The controller thread reads the sensors while the brain or the idle thread
    moves a servo. All of that goes over one I2C bus to the Robot HAT, and reading
    a sensor is two messages (which sensor, then its value): a servo command from
    another thread in between would give a wrong reading or leave the HAT out of
    step. This makes SunFounder's classes take one lock around every exchange."""
    import functools
    if getattr(i2c_class, "_robo_locked", False):
        return
    lock = I2C_BUS

    def locked(fn):
        @functools.wraps(fn)
        def one_at_a_time(*args, **kwargs):
            with lock:
                return fn(*args, **kwargs)
        return one_at_a_time

    for name in ("write", "read", "mem_write", "mem_read"):
        setattr(i2c_class, name, locked(getattr(i2c_class, name)))
    adc_class.read = locked(adc_class.read)
    i2c_class._robo_locked = True


def reset_hat_mcu() -> bool:
    """Reset the Robot HAT's microcontroller (GPIO5). An I2C transfer cut off
    mid-way can leave it out of sync, so servos freeze and readings fail until
    it is reset. Harmless when it is fine. Returns False off the Pi."""
    try:
        from robot_hat import reset_mcu
        reset_mcu()
        time.sleep(0.2)
        return True
    except Exception:
        return False


def preflight(car, direction: str, speed, seconds) -> tuple[str | None, int, float]:
    """Checks shared by the real car and the mock. Returns (refusal or None, speed, seconds)."""
    from .assistant import is_night
    if direction not in ("forward", "backward"):
        return f"refused: unknown direction {direction!r}, use forward or backward", 0, 0.0
    if STOP.is_set():
        return "stopped: someone said stop", 0, 0.0
    if is_night():
        return f"night mode: no driving between {config.night_hours()}", 0, 0.0
    v = car.battery_volts()
    if 0 <= v < config.BATTERY_EMPTY_V:
        return f"refused: battery empty ({v:.1f} V), please charge me", 0, 0.0
    speed = max(0, min(config.MAX_SPEED, int(speed)))
    seconds = max(0.0, min(config.MAX_MOVE_SECONDS, float(seconds)))
    if direction == "backward":  # no rear sensor: slower and shorter
        speed = min(speed, config.REVERSE_MAX_SPEED)
        seconds = min(seconds, config.REVERSE_MAX_SECONDS)
    if 0 <= v < config.BATTERY_HUNGRY_V:
        seconds = min(seconds, 1.0)
    if direction == "forward" and no_echo_for_long(car):
        speed, seconds = min(speed, config.NO_ECHO_MAX_SPEED), min(seconds, 1.0)
    return None, speed, seconds


def no_echo_for_long(car) -> bool:
    return getattr(car, "readings_without_echo", 0) > config.NO_ECHO_READINGS_MAX


def drive_moves(car, moves) -> str:
    """Several moves as one: the body is held for the whole run, so no other thread
    (the controller, the idle head, a gesture) can move the car in between, and the
    run ends at the first move that does not complete (refused, stopped, obstacle,
    cliff). moves: (direction, speed, seconds, steer) each. Returns what happened."""
    done = []
    with body(car):
        for direction, speed, seconds, steer in moves:
            done.append(car.drive(direction, speed, seconds, steer))
            if not done[-1].endswith("completed"):
                break
    return "; ".join(done)


class Car:
    face = None
    readings_without_echo = 0
    _held_motion = None
    _road_checked_at = 0.0

    def __init__(self):
        import os
        import pwd
        # Picarx() calls os.getlogin(), which raises under systemd (no login session)
        os.getlogin = lambda: os.environ.get("SUDO_USER") or pwd.getpwuid(os.getuid()).pw_name
        from picarx import Picarx
        from robot_hat import ADC, I2C
        one_i2c_message_at_a_time(I2C, ADC)
        reset_hat_mcu()
        self.px = Picarx()
        self.px.DIR_MIN, self.px.DIR_MAX = -config.TURN_ANGLE_LIMIT, config.TURN_ANGLE_LIMIT
        time.sleep(0.5)
        self.px.reset()
        if config.CLIFF_REFERENCE is not None:
            self.px.set_cliff_reference(list(config.CLIFF_REFERENCE))
        self._held_motion = None

    def distance_cm(self, quick: bool = False) -> float:
        """Distance ahead. No reading at all (None or an error) counts as 0 cm, so
        forward drives refuse instead of driving blind. The SunFounder library
        returns -1 both for "nothing in range" and for an unplugged sensor, so -1
        stays "far"; after NO_ECHO_READINGS_MAX of them in a row the car drives
        only slowly and shortly, and the startup self-check warns. A line that is
        stuck makes one reading take very long and counts as 0 cm. The HC-SR04 also
        misses small or soft things, so the cliff stop and the speed and time caps
        are the real safety net, not this reading alone.

        quick is for the checks while moving: with nothing in range the library
        retries 10 times at 20 ms each, and the cliff sensor is not read meanwhile.
        Three tries keep that wait near 60 ms."""
        t0 = time.monotonic()
        try:
            sensor = getattr(self.px, "ultrasonic", None) if quick else None
            d = sensor.read(times=3) if sensor is not None else self.px.get_distance()
        except Exception:
            return 0.0
        if d is None:
            return 0.0
        if d >= 0:
            self.readings_without_echo = 0
            return float(d)
        self.readings_without_echo += 1
        return 0.0 if quick and time.monotonic() - t0 > 0.3 else 999.0

    def cliff(self) -> bool:
        return bool(self.px.get_cliff_status(self.px.get_grayscale_data()))

    def battery_volts(self) -> float:
        """Two 18650 cells in series, read by the HAT on A4: 8.4 V full, the pack
        cuts out at 6.0 V. See BATTERY_* in config. -1 when the HAT does not answer:
        its library then reports 0 V, which no pack that runs the Pi can have."""
        try:
            from robot_hat import utils
            volts = float(utils.get_battery_voltage())
        except Exception:
            return -1.0
        return volts if volts > 1.0 else -1.0

    def stop(self) -> None:
        """The library does not say when a stop did not reach the HAT, so ask the HAT
        for the battery afterwards. A reset cuts the power to the motors."""
        self._held_motion = None
        self.px.stop()
        if self.battery_volts() < 0 and self.battery_volts() < 0:
            config.log("car", f"after a stop: {self.recover_hat(motors_may_run=True)}")
            self.px.stop()
        motors(False)

    def let_go(self) -> None:
        """End what the controller is holding; anything else is left alone."""
        if self._held_motion:
            self.stop()

    def _watch_held_motion(self) -> None:
        while self._held_motion:
            if time.monotonic() - self._road_checked_at > HOLD_CHECK_MAX_S:
                self.stop()
                config.log("car", "nobody was checking the road, so I stopped")
                return
            time.sleep(0.05)

    def steer(self, angle: int, wait: bool = True) -> bool:
        """wait=False is for the controller: False at once when the body is busy."""
        angle = max(-config.TURN_ANGLE_LIMIT, min(config.TURN_ANGLE_LIMIT, int(angle)))
        if not ONE_MOVE_AT_A_TIME.acquire(blocking=wait):
            return False
        try:
            self.px.set_dir_servo_angle(angle)
        finally:
            ONE_MOVE_AT_A_TIME.release()
        return True

    def _blocked(self, direction: str) -> str | None:
        if STOP.is_set():
            return "stopped: someone said stop"
        if direction == "forward":
            if self.cliff():
                return "stopped: cliff detected"
            d = self.distance_cm(quick=True)
            if d < config.STOP_DISTANCE_CM:
                return f"stopped: obstacle at {d:.0f} cm"
            if self.cliff():
                return "stopped: cliff detected"
        return None

    def drive(self, direction: str, speed: int, seconds: float, steer_angle: int = 0) -> str:
        """Move for a bounded time. Returns a short status string for the brain."""
        refusal, speed, seconds = preflight(self, direction, speed, seconds)
        if refusal:
            return refusal
        note = " (my distance sensor hears no echo at all, so slow and short)" if direction == "forward" and no_echo_for_long(self) else ""
        with body(self):
            self.steer(steer_angle)
            reason = self._blocked(direction)
            t0 = time.time()
            if reason is None:
                motors(True)
                (self.px.forward if direction == "forward" else self.px.backward)(speed)
                reason = "completed"
            try:
                while reason == "completed" and time.time() - t0 < seconds:
                    reason = self._blocked(direction) or "completed"
                    if reason == "completed":
                        time.sleep(0.05)
            finally:
                self.stop()
                self.steer(0)
        return f"{direction} {speed}% for {time.time() - t0:.1f}s{note}, {reason}"

    def hold(self, direction: str, speed: int, steer_angle: int = 0, seconds: float = 0.1) -> str:
        """For the controller: keep moving for one short tick without stopping at the
        end, so holding a trigger is smooth. Safety checks run every tick; the caller
        must call stop() when the trigger is released."""
        refusal, speed, _ = preflight(self, direction, speed, seconds)
        if refusal:
            self.stop()
            return refusal
        if not ONE_MOVE_AT_A_TIME.acquire(blocking=False):
            self.let_go()
            return "busy: something else is moving the body"
        try:
            self.steer(steer_angle)
            reason = self._blocked(direction)
            if reason:
                self.stop()
                return reason
            self._road_checked_at = time.monotonic()
            if self._held_motion != (direction, speed):
                watched = self._held_motion is not None
                motors(True)
                self._held_motion = (direction, speed)
                (self.px.forward if direction == "forward" else self.px.backward)(speed)
                if not watched:
                    threading.Thread(target=self._watch_held_motion, daemon=True, name="held motion").start()
        finally:
            ONE_MOVE_AT_A_TIME.release()
        t0 = time.time()
        while time.time() - t0 < seconds:
            reason = self._blocked(direction)
            if reason:
                self.stop()
                return reason
            self._road_checked_at = time.monotonic()
            time.sleep(0.03)
        return "moving"

    def moves(self, moves) -> str:
        return drive_moves(self, moves)

    def recover_hat(self, motors_may_run: bool = False) -> str | None:
        """The HAT's microcontroller can hang when an I2C message is cut off: the
        battery reads nothing and the servos freeze. Reset it once, but never while
        the car is moving or busy, and with the bus held so no message is cut off
        again. None when the HAT answers and nothing needed doing.
        motors_may_run is for stop() alone: then cutting off the move is the point."""
        if self.battery_volts() >= 0:
            return None
        mine = ONE_MOVE_AT_A_TIME.acquire(blocking=False)
        try:
            if not motors_may_run and (self._held_motion or not mine):
                return "the HAT is not answering, but I am moving or busy, so I did not reset it"
            with I2C_BUS:
                ok = reset_hat_mcu()
        finally:
            if mine:
                ONE_MOVE_AT_A_TIME.release()
        if not ok:
            return "the HAT is not answering and I could not reset it: switch me off and on again"
        v = self.battery_volts()
        if v < 0:
            return "the HAT is not answering, even after a reset: switch me off and on again"
        return f"the HAT had stopped answering, so I reset it; battery {v:.1f} V. If my wheels or head still do not move, switch me off and on"

    def look(self, pan: int, tilt: int, settle: bool = True, wait: bool = True) -> bool:
        """settle waits for the servos before a photo; tricks and the controller skip it.
        wait=False is for the controller: False at once when the body is busy."""
        pan = max(-config.CAM_PAN_LIMIT, min(config.CAM_PAN_LIMIT, int(pan)))
        tilt = max(-config.CAM_TILT_LIMIT, min(config.CAM_TILT_LIMIT, int(tilt)))
        if not ONE_MOVE_AT_A_TIME.acquire(blocking=wait):
            return False
        try:
            self.px.set_cam_pan_angle(pan)
            self.px.set_cam_tilt_angle(tilt)
        finally:
            ONE_MOVE_AT_A_TIME.release()
        if self.face is not None:
            self.face.look_at(pan)
        if settle:
            time.sleep(0.4)
        return True

    def reset(self, wait: bool = True) -> None:
        self.let_go()
        if not ONE_MOVE_AT_A_TIME.acquire(blocking=wait):
            return
        try:
            self.px.reset()
        finally:
            ONE_MOVE_AT_A_TIME.release()

    def trick(self, name: str) -> str:
        with body(self):
            return _do_trick(self, name)

    def dance(self, seconds: float = 8.0) -> str:
        with body(self):
            return _do_dance(self, seconds)

    def gesture(self, feeling: str) -> None:
        """A short movement of the camera head to go with a face, while the robot
        talks. It runs on its own thread so the sentence is not held up, and is
        skipped when the body is busy with something else or the controller drives."""
        moves = GESTURES.get(feeling)
        if not moves:
            return

        def run():
            if self._held_motion or not ONE_MOVE_AT_A_TIME.acquire(blocking=False):
                return
            try:
                self.let_go()
                for pan, tilt, wait in moves:
                    self.look(pan, tilt, settle=False); time.sleep(wait)
                self.look(0, 0, settle=False)
            except Exception as e:
                print(f"[gesture] {e}")
            finally:
                ONE_MOVE_AT_A_TIME.release()

        threading.Thread(target=run, daemon=True, name="gesture").start()


class MockCar:
    """Prints what the real car would do. Distance shrinks as it drives forward."""
    face = None

    def __init__(self):
        self._distance = 120.0
        self._volts = 7.9
        print("[mock car] ready")

    def battery_volts(self) -> float:
        return self._volts

    def distance_cm(self) -> float:
        return self._distance

    def cliff(self) -> bool:
        return False

    def stop(self) -> None:
        print("[mock car] stop")

    def let_go(self) -> None:
        pass

    def steer(self, angle: int, wait: bool = True) -> bool:
        print(f"[mock car] steer {angle}")
        return True

    def drive(self, direction, speed, seconds, steer_angle=0) -> str:
        refusal, speed, seconds = preflight(self, direction, speed, seconds)
        if refusal:
            return refusal
        print(f"[mock car] {direction} speed={speed} steer={steer_angle} for {seconds}s")
        if direction == "forward":
            self._distance = max(10.0, self._distance - 30 * seconds)
            if self._distance < config.STOP_DISTANCE_CM:
                return f"forward {speed}% stopped: obstacle at {self._distance:.0f} cm"
        else:
            self._distance += 30 * seconds
        return f"{direction} {speed}% for {seconds:.1f}s, completed"

    def hold(self, direction, speed, steer_angle=0, seconds=0.1) -> str:
        refusal, speed, _ = preflight(self, direction, speed, seconds)
        if refusal:
            return refusal
        print(f"[mock car] holding {direction} speed={speed} steer={steer_angle}")
        return "moving"

    def moves(self, moves) -> str:
        return drive_moves(self, moves)

    def recover_hat(self) -> str | None:
        return None if self.battery_volts() >= 0 else "mock: the HAT is not answering, a real car would reset it"

    def look(self, pan, tilt, settle=True, wait=True) -> bool:
        print(f"[mock car] camera pan={pan} tilt={tilt}")
        if self.face is not None:
            self.face.look_at(pan)
        return True

    def reset(self, wait: bool = True) -> None:
        print("[mock car] reset")

    def trick(self, name: str) -> str:
        return _do_trick(self, name, fast=True)

    def gesture(self, feeling: str) -> None:
        if feeling in GESTURES:
            print(f"[mock car] gesture for {feeling}")

    def dance(self, seconds: float = 8.0) -> str:
        _do_dance(self, min(seconds, 1.0), fast=True)
        return f"danced for {seconds:g} seconds and bowed"


_P, _T = config.CAM_PAN_LIMIT, config.CAM_TILT_LIMIT
GESTURES = {
    "happy":      [(0, 12, 0.18), (0, -4, 0.18), (0, 10, 0.18)],
    "sad":        [(0, -_T // 2, 0.9)],
    "surprised":  [(0, _T * 2 // 3, 0.6)],
    "love":       [(-10, 8, 0.3), (10, 8, 0.3), (0, 12, 0.3)],
    "sleepy":     [(0, -8, 0.4), (0, -_T * 2 // 3, 0.6)],
    "thinking":   [(_P // 2, _T // 2, 0.9)],
    "wink":       [(12, 6, 0.25), (0, 0, 0.1)],
    "hungry":     [(0, -_T // 2, 0.7)],
    "angry":      [(-15, 0, 0.12), (15, 0, 0.12), (-15, 0, 0.12), (15, 0, 0.12)],
    "laughing":   [(0, 12, 0.1), (0, -6, 0.1), (0, 12, 0.1), (0, -6, 0.1), (0, 12, 0.1)],
    "silly":      [(_P // 2, _T // 3, 0.2), (-_P // 2, -_T // 3, 0.2), (_P // 3, -_T // 3, 0.2)],
    "cool":       [(-_P // 2, 4, 0.5), (_P // 2, 4, 0.5)],
    "dizzy":      [(_P // 2, 0, 0.14), (0, _T // 2, 0.14), (-_P // 2, 0, 0.14), (0, -_T // 2, 0.14), (_P // 2, 0, 0.14)],
    "crying":     [(0, -_T * 2 // 3, 0.4), (0, -_T // 2, 0.2), (0, -_T * 2 // 3, 0.3)],
    "starstruck": [(0, _T * 2 // 3, 0.35), (-8, _T * 2 // 3, 0.2), (8, _T * 2 // 3, 0.2)],
    "shy":        [(-_P * 2 // 3, -_T // 2, 0.9)],
    "kiss":       [(0, -8, 0.3), (0, 10, 0.4)],
    "confused":   [(_P // 3, _T // 2, 0.4), (-_P // 3, _T // 2, 0.5)],
    "scared":     [(0, _T * 2 // 3, 0.15), (4, _T // 2, 0.06), (-4, _T // 2, 0.06), (4, _T // 2, 0.06), (-4, _T // 2, 0.06), (0, -_T // 3, 0.3)],
    "robot":      [(-_P // 2, 0, 0.3), (0, 0, 0.15), (_P // 2, 0, 0.3)],
    "singing":    [(-12, 6, 0.3), (12, 6, 0.3), (-12, 6, 0.3)],
}


TRICKS = ["nod", "shake", "wiggle", "peekaboo", "bow", "twirl", "look_around",
          "sneeze", "dizzy", "shy", "curious", "celebrate", "fall_asleep", "wake_up",
          "double_take", "laugh", "scan", "scared", "cool", "kiss", "cry", "silly"]


def _do_trick(car, name: str, fast: bool = False) -> str:
    """Little physical gestures. Shared by the real car and the mock."""
    time_scale = 0.02 if fast else 1.0
    face = getattr(car, "face", None)
    if name == "nod":
        for _ in range(2):
            car.look(0, 20, settle=False); time.sleep(0.25 * time_scale); car.look(0, -10, settle=False); time.sleep(0.25 * time_scale)
        car.look(0, 0, settle=False)
    elif name == "shake":
        for _ in range(2):
            car.look(-35, 0, settle=False); time.sleep(0.25 * time_scale); car.look(35, 0, settle=False); time.sleep(0.25 * time_scale)
        car.look(0, 0, settle=False)
    elif name == "wiggle":
        for _ in range(4):
            car.steer(-25); time.sleep(0.15 * time_scale); car.steer(25); time.sleep(0.15 * time_scale)
        car.steer(0)
    elif name == "peekaboo":
        car.look(0, -30, settle=False)
        if face: face.show("sleepy", hold=None)
        time.sleep(1.2 * time_scale)
        car.look(0, 15, settle=False)
        if face: face.show("surprised")
    elif name == "bow":
        car.look(0, -30, settle=False); time.sleep(1.0 * time_scale); car.look(0, 0, settle=False)
    elif name == "twirl":
        return "twirl: " + car.moves([("forward", 30, 1.5, 30), ("backward", 30, 1.5, 30)])
    elif name == "look_around":
        for pan in (-config.CAM_PAN_LIMIT, config.CAM_PAN_LIMIT, 0):
            car.look(pan, 5, settle=False); time.sleep(0.4 * time_scale)
    elif name in _ACTS:
        from . import sounds

        def show(feeling, hold=4.0):
            if face: face.show(feeling, hold=hold)

        def sound(which):
            if not fast:
                try:
                    sounds.play(which)
                except Exception as e:
                    print(f"[sounds] {e}")

        def move(pan, tilt, wait=0.25):
            car.look(pan, tilt, settle=False); time.sleep(wait * time_scale)

        _ACTS[name](car, show, sound, move, time_scale)
        car.look(0, 0, settle=False); car.steer(0)
    else:
        return f"unknown trick {name}; choose from {', '.join(TRICKS)}"
    return f"did {name}"


PAN, TILT = config.CAM_PAN_LIMIT, config.CAM_TILT_LIMIT


def _sneeze(car, show, sound, move, time_scale):
    show("surprised")
    for tilt in (8, 16, 24):
        move(0, tilt, 0.3)
    show("silly"); sound("oops")
    move(0, -TILT, 0.15)
    move(0, 0, 0.4)


def _dizzy(car, show, sound, move, time_scale):
    show("dizzy", hold=6.0); sound("whistle_down")
    for _ in range(2):
        for pan, tilt in ((PAN, 0), (PAN * 2 // 3, TILT * 2 // 3), (0, TILT), (-PAN * 2 // 3, TILT * 2 // 3),
                          (-PAN, 0), (-PAN * 2 // 3, -TILT * 2 // 3), (0, -TILT), (PAN * 2 // 3, -TILT * 2 // 3)):
            move(pan, tilt, 0.12)
    for angle in (20, -20, 10, -10):
        car.steer(angle); time.sleep(0.12 * time_scale)


def _shy(car, show, sound, move, time_scale):
    show("shy", hold=5.0)
    move(-PAN, -TILT * 2 // 3, 1.2)
    move(-PAN // 2, -TILT // 3, 0.5)
    move(-PAN, -TILT * 2 // 3, 0.8)


def _curious(car, show, sound, move, time_scale):
    show("confused", hold=5.0); sound("whistle_up")
    move(PAN // 2, TILT * 2 // 3, 0.7); move(-PAN // 2, TILT * 2 // 3, 0.7); move(0, TILT // 2, 0.5)


def _celebrate(car, show, sound, move, time_scale):
    show("starstruck", hold=6.0); sound("tada")
    for _ in range(3):
        car.steer(25); move(PAN // 2, TILT // 2, 0.15)
        car.steer(-25); move(-PAN // 2, -TILT // 4, 0.15)
    sound("chirp")


def _fall_asleep(car, show, sound, move, time_scale):
    show("sleepy", hold=None); sound("whistle_down")
    for tilt in (-5, -12, -20, -TILT):
        move(0, tilt, 0.6)
        if tilt == -12:
            move(0, 0, 0.25)


def _wake_up(car, show, sound, move, time_scale):
    show("sleepy", hold=None); move(0, -TILT, 0.5)
    show("surprised"); sound("chirp")
    move(0, TILT // 2, 0.3); move(-PAN // 2, 0, 0.3); move(PAN // 2, 0, 0.3)
    show("happy")


def _double_take(car, show, sound, move, time_scale):
    move(PAN, 0, 0.7)
    move(PAN // 2, 0, 0.25)
    show("surprised"); sound("beep")
    move(-PAN // 3, 5, 0.12); move(0, 5, 0.8)


def _laugh(car, show, sound, move, time_scale):
    show("laughing", hold=5.0); sound("laugh")
    for _ in range(4):
        move(0, 12, 0.1); move(0, -6, 0.1)
    sound("laugh")


def _scan(car, show, sound, move, time_scale):
    show("robot", hold=6.0)
    for pan in range(-PAN, PAN + 1, PAN // 3 or 1):
        move(pan, 0, 0.2); sound("beep")
    sound("boop")


def _scared(car, show, sound, move, time_scale):
    show("scared", hold=5.0); sound("alarm")
    move(0, TILT, 0.2)
    for _ in range(6):
        move(4, TILT - 3, 0.05); move(-4, TILT - 3, 0.05)
    move(0, -TILT // 2, 0.5)


def _cool(car, show, sound, move, time_scale):
    show("cool", hold=6.0)
    move(-PAN // 2, 5, 0.6); move(PAN // 2, 5, 0.9)
    move(PAN // 2, 12, 0.2); move(PAN // 2, 2, 0.3)
    sound("boop")


def _kiss(car, show, sound, move, time_scale):
    show("kiss", hold=5.0)
    move(0, -8, 0.3); sound("chirp"); move(0, 10, 0.5)


def _cry(car, show, sound, move, time_scale):
    show("crying", hold=6.0); sound("whistle_down")
    move(0, -TILT * 2 // 3, 0.6)
    for _ in range(3):
        move(0, -TILT // 2, 0.18); move(0, -TILT * 2 // 3, 0.25)
    sound("oops")


def _silly(car, show, sound, move, time_scale):
    show("silly", hold=5.0); sound("chatter")
    for pan, tilt in ((PAN, TILT // 2), (-PAN, -TILT // 2), (PAN // 2, -TILT // 2), (-PAN // 2, TILT // 2)):
        car.steer(20 if pan > 0 else -20); move(pan, tilt, 0.2)


_ACTS = {"sneeze": _sneeze, "dizzy": _dizzy, "shy": _shy, "curious": _curious, "celebrate": _celebrate,
         "fall_asleep": _fall_asleep, "wake_up": _wake_up, "double_take": _double_take, "laugh": _laugh,
         "scan": _scan, "scared": _scared, "cool": _cool, "kiss": _kiss, "cry": _cry, "silly": _silly}


def _do_dance(car, seconds: float, fast: bool = False) -> str:
    from . import sounds
    time_scale = 0.02 if fast else 1.0
    face = getattr(car, "face", None)
    proc = sounds.play_background("dance")
    if face: face.show("happy", hold=None)
    t0, beat, i = time.time(), 0.3, 0
    while time.time() - t0 < seconds * time_scale and not STOP.is_set():
        car.steer(25 if i % 2 else -25)
        car.look(30 if i % 4 < 2 else -30, 15 if i % 2 else -5, settle=False)
        time.sleep(beat * time_scale); i += 1
    car.steer(0); car.look(0, 0, settle=False)
    if proc: proc.terminate()
    car.trick("bow")
    if face: face.show("love")
    return f"danced for {seconds:g} seconds and bowed"


def make_car(mock: bool):
    return MockCar() if mock else Car()


def exit_on_signals() -> None:
    """Make `systemctl stop` (SIGTERM) and a dropped SSH session (SIGHUP) end the
    program through its `finally` block, which stops the motors. By default Python
    dies on these at once, and the HAT keeps the motors at their last speed."""
    import signal
    import sys
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda *_: sys.exit(0))
