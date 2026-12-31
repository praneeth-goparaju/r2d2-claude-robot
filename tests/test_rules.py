"""House rules that used to live only in prose, now checked on every push.

Each test names the sentence it replaces, so the sentence can go from the docs."""
import ast
import re
import unittest
from pathlib import Path
from typing import ClassVar

from robo import config

ROOT = Path(__file__).resolve().parent.parent
PY_FILES = sorted(p for d in ("robo", "programs") for p in (ROOT / d).glob("*.py"))

SAFETY_LIMITS = {
    "MAX_SPEED", "MAX_MOVE_SECONDS", "STOP_DISTANCE_CM", "REVERSE_MAX_SPEED", "REVERSE_MAX_SECONDS",
    "TURN_ANGLE_LIMIT", "CAM_PAN_LIMIT", "CAM_TILT_LIMIT", "BATTERY_HUNGRY_V", "BATTERY_EMPTY_V",
    "PATROL_MAX_SECONDS", "MAX_TURNS_PER_DAY", "NIGHT_START", "NIGHT_END",
}


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(), filename=str(path))


class SafetyLimitsStayPut(unittest.TestCase):
    def test_no_code_changes_a_safety_limit_at_run_time(self):
        """Replaces "Safety limits. Claude cannot change these." Only config.py sets them."""
        for path in PY_FILES:
            for node in ast.walk(_tree(path)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AugAssign | ast.AnnAssign) else []
                for t in (e for tgt in targets for e in (tgt.elts if isinstance(tgt, ast.Tuple) else [tgt])):
                    if isinstance(t, ast.Attribute) and t.attr in SAFETY_LIMITS:
                        self.fail(f"{path.relative_to(ROOT)}:{node.lineno} sets {t.attr}; change it in robo/config.py only")

    def test_no_tool_lets_claude_pass_a_limit(self):
        from robo.brain import SCHEMAS
        for name, schema in SCHEMAS.items():
            for prop in schema.get("properties", {}):
                self.assertNotIn(prop.upper(), SAFETY_LIMITS, f"tool {name} takes {prop}")


class OnlyTheCarTouchesTheMotors(unittest.TestCase):
    def test_only_car_py_imports_picarx(self):
        """Replaces "Claude never gets a raw motor call. It only gets the tools in robo/tools.py"."""
        for path in PY_FILES:
            if path.name == "car.py":
                continue
            for node in ast.walk(_tree(path)):
                mods = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
                for m in mods:
                    self.assertFalse(m.split(".")[0] == "picarx", f"{path.relative_to(ROOT)}:{node.lineno} imports {m}")

    def test_only_car_py_drives_the_wheels(self):
        for path in PY_FILES:
            if path.name == "car.py":
                continue
            for node in ast.walk(_tree(path)):
                if isinstance(node, ast.Attribute) and node.attr in ("px", "set_motor_speed", "set_dir_servo_angle"):
                    self.fail(f"{path.relative_to(ROOT)}:{node.lineno} uses .{node.attr}; move it through robo/car.py")


class OneToolboxForBothBrains(unittest.TestCase):
    def test_every_tool_has_a_schema_a_description_and_a_method(self):
        """Replaces "Both brains run the tools in robo/tools.py, so a new tool is written once"."""
        from robo.brain import SCHEMAS
        from robo.tools import DESCRIPTIONS, READ_ONLY, Toolbox
        methods = {n[2:] for n in dir(Toolbox) if n.startswith("t_")}
        self.assertEqual(set(SCHEMAS), set(DESCRIPTIONS))
        self.assertEqual(set(SCHEMAS), methods)
        self.assertLessEqual(READ_ONLY, set(SCHEMAS))

    def test_both_brains_offer_the_same_tools(self):
        src = (ROOT / "robo" / "brain_api.py").read_text()
        self.assertIn("for n in TOOL_NAMES", src, "the Messages API brain must build its tools from brain.SCHEMAS")


class Programs(unittest.TestCase):
    def test_every_program_takes_the_shared_flags(self):
        """Replaces "Every program takes --mock and, where it listens, --keyboard"."""
        for path in (ROOT / "programs").glob("[0-9][0-9]_*.py"):
            self.assertRegex(path.read_text(), r"from _common import args", path.name)


class NoSecretsInTheRepo(unittest.TestCase):
    KEY = re.compile(r"sk-ant-[A-Za-z0-9_-]{20,}|AIza[0-9A-Za-z_-]{35}")

    def test_no_api_key_is_committed(self):
        """Replaces "(never in the repo)" next to ANTHROPIC_API_KEY."""
        for path in ROOT.rglob("*"):
            if path.is_file() and ".git" not in path.parts and ".venv" not in path.parts and path.suffix not in (".png", ".jpg", ".wav"):
                self.assertIsNone(self.KEY.search(path.read_text(errors="ignore")), str(path.relative_to(ROOT)))
        self.assertIn(".robo.env", (ROOT / ".gitignore").read_text())


class DocsMatchTheCode(unittest.TestCase):
    """Numbers and names in the README are checked against the code, so they cannot drift."""
    DOCS = tuple(p for p in (ROOT / "README.md", ROOT / "AGENTS.md") if p.exists())

    def test_every_setting_named_in_the_docs_exists(self):
        for doc in self.DOCS:
            for name in set(re.findall(r"`([A-Z][A-Z0-9_]{3,})`", doc.read_text())):
                if name.endswith(("_KEY", "_ENV")) or name.startswith(("ROBO_", "ANTHROPIC_", "GOOGLE_API")):
                    continue
                self.assertTrue(hasattr(config, name), f"{doc.name} names {name}, which robo/config.py does not have")

    def test_every_default_in_the_docs_is_the_real_default(self):
        for doc in self.DOCS:
            for name, value in re.findall(r"`([A-Z][A-Z0-9_]{3,})` \((?:default )?([0-9][0-9.,]*)", doc.read_text()):
                self.assertAlmostEqual(float(value.replace(",", ".")), float(getattr(config, name)),
                                       msg=f"{doc.name} says {name} is {value}")

    def test_every_file_named_in_the_docs_exists(self):
        ignored = set((ROOT / ".gitignore").read_text().split())
        for doc in self.DOCS:
            for rel in set(re.findall(r"`((?:robo|programs|tests|docs)/[\w./-]+)`", doc.read_text())):
                self.assertTrue(rel in ignored or (ROOT / rel).exists(), f"{doc.name} names {rel}")


def _minimal_args(schema: dict) -> dict:
    """The smallest valid arguments for a tool schema: first enum value, minimum number."""
    out = {}
    for name in schema.get("required", []):
        p = schema["properties"][name]
        out[name] = p["enum"][0] if "enum" in p else p.get("minimum", 1) if p.get("type") in ("integer", "number") \
            else False if p.get("type") == "boolean" else "hello"
    return out


class NoToolMovesWhenItMustNot(unittest.TestCase):
    """Any tool, run at night, after "stop" or on an empty battery, must not move the wheels.
    Guards new multi-move tools (a turn, a dance) that forget to stop at the first refusal."""

    def _moves(self, night=False, stop=False, volts=7.9, only=None, distance=120.0, skip=()):
        from types import SimpleNamespace as NS
        from unittest.mock import patch

        from robo.brain import SCHEMAS
        from robo.camera import MockCamera
        from robo.car import STOP, MockCar
        from robo.face import MockFace
        from robo.tools import READ_ONLY, Toolbox

        class Spy(MockCar):
            def __init__(s):
                super().__init__(); s._volts, s.moved, s.blocked = volts, [], False
            def drive(s, direction, speed, seconds, steer_angle=0):
                if direction == "forward" and s.blocked:
                    s.moved.append("forward again after an obstacle stop")
                if direction == "forward" and distance < config.STOP_DISTANCE_CM:
                    s.blocked = True; return "stopped: obstacle at 20 cm"
                r = super().drive(direction, speed, seconds, steer_angle)
                if "completed" in r or "obstacle" in r: s.moved.append(r)
                return r
            def hold(s, direction, speed, steer_angle=0, seconds=0.1):
                r = super().hold(direction, speed, steer_angle, seconds)
                if r == "moving": s.moved.append(r)
                return r
        found = {}
        for name in only or sorted(set(SCHEMAS) - READ_ONLY - {"set_timer", "set_name", "become_character", *skip}):
            car = Spy()
            tb = Toolbox(car, MockCamera(), NS(say=lambda *a, **k: None), MockFace(quiet=True))
            if stop: STOP.set()
            try:
                with patch("robo.assistant.is_night", return_value=night), patch("time.sleep", lambda *_: None):
                    tb.run(name, _minimal_args(SCHEMAS[name]))
            finally:
                STOP.clear()
            if car.moved: found[name] = car.moved
        return found

    def test_no_motion_at_night(self):
        self.assertEqual(self._moves(night=True), {})

    def test_no_motion_after_stop(self):
        self.assertEqual(self._moves(stop=True), {})

    def test_no_motion_on_an_empty_battery(self):
        self.assertEqual(self._moves(volts=config.BATTERY_EMPTY_V - 0.3), {})

    def test_no_forward_move_after_an_obstacle_stop(self):
        moved = self._moves(distance=20.0, skip={"patrol"})
        self.assertEqual({name: m for name, m in moved.items() if "forward again after an obstacle stop" in m}, {})

    def test_the_spy_sees_a_normal_drive(self):
        self.assertIn("drive", self._moves(only=["drive"]))


class CarCodeUsesOnlyPublicLibraryCalls(unittest.TestCase):
    def test_no_digging_into_the_sunfounder_objects(self):
        """A fix that reads px's private parts or walks its attributes depends on library
        internals nobody here can test without the real HAT. Use the library's public calls."""
        for node in ast.walk(_tree(ROOT / "robo" / "car.py")):
            if isinstance(node, ast.Attribute) and node.attr.startswith("_") and not node.attr.startswith(("__", "_robo")) \
                    and not (isinstance(node.value, ast.Name) and node.value.id in ("self", "cls")):
                self.fail(f"robo/car.py:{node.lineno} uses the private .{node.attr} of another object")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("vars", "dir", "getattr", "setattr") \
                    and node.args and "px" in ast.unparse(node.args[0]).split(".") \
                    and not (node.func.id == "getattr" and isinstance(node.args[1], ast.Constant)):
                self.fail(f"robo/car.py:{node.lineno} looks inside px with {node.func.id}()")



def _functions_in(tree):
    return [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]


def _functions(path: Path):
    return _functions_in(_tree(path))


def _calls(node, names) -> list[ast.Call]:
    return [c for c in ast.walk(node) if isinstance(c, ast.Call)
            and (c.func.attr if isinstance(c.func, ast.Attribute) else getattr(c.func, "id", None)) in names]


class MovesAreOneRun(unittest.TestCase):
    def test_several_drives_go_through_car_moves(self):
        """Two drives in a row, or a drive in a loop, let another thread move the car in
        between and can carry on after a stop. car.moves() holds the body and stops
        at the first move that does not complete. Patrol roams on purpose."""
        for path in PY_FILES:
            if path.name == "patrol.py" or path.parent.name == "programs":
                continue
            for fn in _functions(path):
                if fn.name == "drive_moves":
                    continue
                drives = _calls(fn, {"drive"})
                looped = [c for loop in ast.walk(fn) if isinstance(loop, ast.For | ast.While) for c in _calls(loop, {"drive"})]
                if len(drives) > 1 or looped:
                    self.fail(f"{path.relative_to(ROOT)}:{fn.lineno} {fn.name} drives more than once; use car.moves([...])")


class OnlyTheCarResetsTheHat(unittest.TestCase):
    ALLOWED: ClassVar = {"reset_hat_mcu": {"__init__", "recover_hat"}, "reset_mcu": {"reset_hat_mcu"}, "Picarx": {"__init__"}}

    def test_hat_reset_and_picarx_setup_happen_only_in_their_place(self):
        """A reset or a second Picarx() while the car runs can cut off a move or a
        sensor reading. Car.recover_hat() resets safely; Picarx is made once at start."""
        for path in PY_FILES:
            tree = _tree(path)
            owner = {}
            for fn in sorted(_functions_in(tree), key=lambda f: f.lineno):
                for call in _calls(fn, set(self.ALLOWED)):
                    owner[call] = fn.name
            for call in _calls(tree, set(self.ALLOWED)):
                name = call.func.attr if isinstance(call.func, ast.Attribute) else call.func.id
                where = owner.get(call, "<module>")
                if not (path.name == "car.py" and where in self.ALLOWED[name]):
                    self.fail(f"{path.relative_to(ROOT)}:{call.lineno} calls {name}() in {where}; use Car.recover_hat()")


class TestsStayQuietAndOffline(unittest.TestCase):
    def test_a_player_makes_no_sound(self):
        import subprocess
        for player in ("afplay", "aplay", "say"):
            self.assertEqual(subprocess.run([player, "/does/not/exist"], check=False).returncode, 0, player)

    def test_the_internet_is_out_of_reach(self):
        import urllib.request

        from tests import UsedTheInternet
        with self.assertRaises(UsedTheInternet):
            urllib.request.urlopen("https://example.com", timeout=1)



if __name__ == "__main__":
    unittest.main()
