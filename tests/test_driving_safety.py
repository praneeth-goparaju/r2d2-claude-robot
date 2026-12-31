"""What must stop the motors, whatever else the robot is doing."""
import re
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from robo import config
from robo import controller as ctl
from robo.car import MOTOR_NOISE_AFTER_S, ONE_MOVE_AT_A_TIME, STOP  # noqa: F401
from tests.test_fixes import Daytime, FakePx, real_car

ROOT = Path(__file__).resolve().parent.parent


def running(px) -> bool:
    """Are the wheels turning after everything in the log?"""
    last = next((e for e in reversed(px.log) if e[0] in ("forward", "backward", "stop", "reset")), ("stop",))
    return last[0] in ("forward", "backward")


class Pad:
    def __init__(self, **axes):
        self.axes = {ctl.AXIS_FORWARD: -1.0, ctl.AXIS_BACK: -1.0}
        self.buttons = set()

    def get_axis(self, n): return self.axes.get(n, 0.0)
    def get_button(self, n): return n in self.buttons


def controller_for(car, pad, **kw):
    control = ctl.Controller(car, None, pad, **kw)
    control._removed = lambda: False
    return control


class HeldMotion(Daytime):
    def held(self):
        px = FakePx(); car = real_car(px)
        self.assertEqual(car.hold("forward", 30, seconds=0.01), "moving")
        self.assertTrue(running(px))
        return px, car

    def test_a_trick_or_a_dance_first_ends_what_the_controller_holds(self):
        for act in (lambda c: c.trick("nod"), lambda c: c.dance(0.1)):
            px, car = self.held()
            with patch("robo.sounds.play_background", return_value=None), patch("time.sleep"):
                act(car)
            first_move = next(i for i, e in enumerate(px.log) if e[0] in ("pan", "tilt"))
            self.assertIn(("stop",), px.log[:first_move])

    def test_a_game_and_a_character_first_end_it_too(self):
        from robo.car import body
        px, car = self.held()
        with body(car):
            self.assertFalse(running(px))

    def test_a_head_gesture_leaves_the_body_to_the_controller(self):
        px, car = self.held()
        before = len(px.log)
        car.gesture("sad"); time.sleep(0.05)
        self.assertFalse([e for e in px.log[before:] if e[0] in ("pan", "tilt")])
        car.stop()

    def test_the_motors_stop_when_nobody_checks_the_road_any_more(self):
        px, _ = self.held()
        time.sleep(0.8)
        self.assertFalse(running(px))

    def test_the_controller_stops_a_held_motion_when_something_else_has_the_body(self):
        px, car = self.held()
        taken, done = threading.Event(), threading.Event()
        other = threading.Thread(target=lambda: (ONE_MOVE_AT_A_TIME.acquire(), taken.set(), done.wait(), ONE_MOVE_AT_A_TIME.release()))
        other.start(); taken.wait()
        try:
            t0 = time.time()
            self.assertIn("busy", car.hold("forward", 30, seconds=0.01))
            self.assertLess(time.time() - t0, 0.2)
            self.assertFalse(running(px))
        finally:
            done.set(); other.join()

    def test_a_drive_by_the_brain_is_not_cut_short_by_the_controllers_old_hold(self):
        px, car = self.held()
        brain = threading.Thread(target=lambda: car.drive("forward", 40, 0.4))
        brain.start(); time.sleep(0.15)
        car.hold("forward", 30, seconds=0.01)
        self.assertTrue(running(px), "the brain's own drive goes on")
        brain.join()
        self.assertFalse(running(px))


class ButtonB(Daytime):
    def test_b_stops_the_brains_drive_also_after_the_stick_was_touched(self):
        px = FakePx(); car = real_car(px); pad = Pad()
        control = controller_for(car, pad, busy=lambda: True)
        brain = threading.Thread(target=lambda: car.drive("forward", 40, 2.0))
        brain.start(); time.sleep(0.1)
        pad.axes[ctl.AXIS_STEER] = 0.8
        t0 = time.time()
        control.tick(); pad.buttons.add(ctl.BUTTON_B); control.tick()
        brain.join(timeout=1)
        self.assertLess(time.time() - t0, 0.6)
        self.assertFalse(running(px))

    def test_b_ends_a_patrol_that_outlived_its_request(self):
        ended = []
        control = controller_for(real_car(FakePx()), Pad(), busy=lambda: True, end_request=lambda: ended.append(1))
        control.pad.buttons.add(ctl.BUTTON_B)
        control.tick()
        self.assertEqual(ended, [1])


class ShutDown(Daytime):
    def test_the_controller_cannot_start_the_motors_again(self):
        from robo import main
        px = FakePx(); car = real_car(px); pad = Pad(); pad.axes[ctl.AXIS_FORWARD] = -1.0
        ending = threading.Event()
        with patch.object(ctl, "open_pad", return_value=pad), patch.object(ctl.Controller, "_removed", return_value=False), \
                patch("importlib.util.find_spec", return_value=object()):
            pad.get_name = lambda: "pad"
            thread = ctl.run_in_background(car, None, ending=ending)
            time.sleep(0.15); pad.axes[ctl.AXIS_FORWARD] = 1.0; time.sleep(0.3)
            self.assertTrue(running(px))
            closed = []
            part = lambda name: SimpleNamespace(close=lambda: closed.append(name))
            main.shut_down(car, part("camera"), part("brain"), part("face"), ending, thread)
        self.assertFalse(thread.is_alive())
        time.sleep(0.2)
        self.assertFalse(running(px))
        self.assertEqual(px.log[-1], ("stop",))
        self.assertEqual(sorted(closed), ["brain", "camera", "face"])

    def test_a_part_that_fails_to_close_does_not_keep_the_motors_on(self):
        from robo import main
        px = FakePx(); car = real_car(px); px.log.append(("forward", 30))

        def broken(): raise RuntimeError("no camera")
        bad = SimpleNamespace(close=broken)
        main.shut_down(car, bad, bad, bad, threading.Event(), None)
        self.assertEqual(px.log[-1], ("stop",))

    def test_an_exit_while_starting_up_also_stops_the_car(self):
        from robo import main
        px = FakePx(); car = real_car(px)
        with patch.object(main, "make_car", return_value=car), patch.object(main, "exit_on_signals"), \
                patch.object(main, "make_camera", side_effect=SystemExit(0)), patch("robo.selfcheck.log_computer"), \
                self.assertRaises(SystemExit):
            main.run(main.parse_args(["--mock", "--keyboard", "--mock-brain"]))
        self.assertEqual(px.log[-1], ("stop",))

    def test_both_services_reset_the_hat_after_a_crash(self):
        for unit in ("robo.service", "robo-user.service"):
            text = (ROOT / unit).read_text()
            self.assertRegex(text, r"(?m)^ExecStopPost=.*reset_hat_mcu\(\)", unit)


class LostContact(Daytime):
    def test_a_stop_the_hat_did_not_answer_resets_it(self):
        px = FakePx(); car = real_car(px, volts=-1.0)
        with patch("robo.car.reset_hat_mcu", return_value=True) as reset:
            car.stop()
        self.assertEqual(reset.call_count, 1)
        self.assertEqual(px.log.count(("stop",)), 2)

    def test_a_normal_stop_resets_nothing(self):
        with patch("robo.car.reset_hat_mcu") as reset:
            real_car(FakePx(), volts=7.9).stop()
        reset.assert_not_called()

    def test_zero_volts_means_the_hat_does_not_answer(self):
        import sys

        from robo.car import Car
        utils = SimpleNamespace(get_battery_voltage=lambda: 0.0)
        with patch.dict(sys.modules, {"robot_hat": SimpleNamespace(utils=utils)}):
            car = Car.__new__(Car)
            self.assertLess(car.battery_volts(), 0)
            utils.get_battery_voltage = lambda: 7.4
            self.assertEqual(car.battery_volts(), 7.4)


class DistanceSensor(Daytime):
    def test_a_stuck_sensor_line_counts_as_something_right_in_front(self):
        px = FakePx(); car = real_car(px)
        px.ultrasonic = SimpleNamespace(read=lambda times: time.sleep(0.35) or -1)
        self.assertEqual(car.distance_cm(quick=True), 0.0)

    def test_without_any_echo_for_long_the_car_drives_slow_and_short_and_says_so(self):
        px = FakePx(); px.distance = -1; car = real_car(px)
        for _ in range(config.NO_ECHO_READINGS_MAX + 1):
            car.distance_cm()
        said = car.drive("forward", 100, 9)
        self.assertLessEqual(max(e[1] for e in px.log if e[0] == "forward"), config.NO_ECHO_MAX_SPEED)
        self.assertIn("distance sensor", said)
        self.assertTrue(said.endswith("completed"), said)
        px.distance = 200; car.distance_cm()
        self.assertNotIn("distance sensor", car.drive("forward", 30, 0.05))


class Screen(unittest.TestCase):
    def test_an_error_of_the_screens_own_kind_does_not_end_the_blinking(self):
        from robo.face import Face
        face = Face.__new__(Face)
        face._lock = threading.Lock(); face.frame = lambda *a: None; face.failed_frames = 0

        class DeviceNotFoundError(Exception): pass

        def display(_): raise DeviceNotFoundError("glitch")
        face.device = SimpleNamespace(display=display)
        face._draw()
        self.assertEqual(face.failed_frames, 1)


class HouseRules(unittest.TestCase):
    def test_whoever_moves_the_body_takes_it_through_body(self):
        """body() ends what the controller holds; the bare lock does not."""
        for path in (ROOT / "robo").glob("*.py"):
            if path.name != "car.py":
                self.assertIsNone(re.search(r"with [^\n]*ONE_MOVE_AT_A_TIME", path.read_text()), path.name)

    def test_the_speech_model_is_only_moved_into_place_when_complete(self):
        setup = (ROOT / "setup_pi.sh").read_text()
        block = setup[setup.index("== 6."):setup.index("== 7.")]
        self.assertRegex(block, r"unzip -q [^\n]*-d ")
        self.assertRegex(block, r"(?m)^\s*mv \"?unpacking/")

    def test_setup_writes_key_lines_that_hold_nothing_but_the_key(self):
        setup = (ROOT / "setup_pi.sh").read_text()
        lines = re.findall(r'echo "# (\w+_API_KEY=[^"]*)"', setup)
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertNotRegex(line, r"\s", line)
