"""What the robot hears, what it writes down, what it tells the children, and what it asks Claude."""
import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch

from robo import config, google_speech
from robo.car import STOP
from tests import test_fixes
from tests.test_fixes import Daytime

GOOGLE_KEY = {"GOOGLE_API_KEY": "AIza-not-a-real-key"}


def say(text): return NS(type="text", text=text)
def call(name, **args): return NS(type="tool_use", id="t1", name=name, input=args)


class KeptConversation(Daytime):
    def _ask_twice(self, first):
        from robo import memory
        brain, calls = test_fixes.Brains._direct(None, [first, NS(content=[say("Fine.")], stop_reason="end_turn")])
        with tempfile.TemporaryDirectory() as d, patch.object(memory, "DIARY", Path(d)), patch.object(memory, "STATE", Path(d) / "s.json"):
            brain.handle("tell me a long story"); brain.handle("and now?")
        return calls[1]["messages"]

    def test_a_reply_cut_off_inside_a_tool_call_leaves_no_unanswered_call_behind(self):
        for reason in ("max_tokens", "refusal"):
            sent = self._ask_twice(NS(content=[say("Once upon a time"), call("dance", seconds=5)], stop_reason=reason))
            kinds = [getattr(b, "type", None) or b.get("type") for m in sent if not isinstance(m["content"], str) for b in m["content"]]
            self.assertNotIn("tool_use", kinds, reason)
            self.assertEqual([m["role"] for m in sent], ["user", "assistant", "user"])

    def test_a_conversation_the_api_rejects_is_started_afresh(self):
        import anthropic

        from robo import memory
        bad = anthropic.BadRequestError("no", response=NS(status_code=400, headers={}, request=None), body=None)
        brain, _ = test_fixes.Brains._direct(None, [bad])
        brain.history, brain.turn_sizes = [{"role": "user", "content": "x"}], [1]
        with tempfile.TemporaryDirectory() as d, patch.object(memory, "DIARY", Path(d)):
            brain.handle("hello")
        self.assertEqual((brain.history, brain.turn_sizes), ([], []))


class Client:
    """Stands in for the Agent SDK's client; `during` runs while the request is under way."""
    during, result = None, None

    def __init__(self, options): self.options = options
    async def connect(self): pass
    async def disconnect(self): pass
    async def interrupt(self): pass
    async def query(self, text): pass

    async def receive_response(self):
        if Client.during:
            import asyncio
            await asyncio.to_thread(Client.during)
        if Client.result:
            yield Client.result


class ResultMessage:
    def __init__(self, **k): self.__dict__.update(k)


class LoginBrain(Daytime):
    """The brain that runs on the Claude Code login."""

    def setUp(self):
        super().setUp()
        from robo import memory
        from robo.brain import Brain
        from robo.camera import MockCamera
        from robo.car import MockCar
        sdk = NS(ClaudeAgentOptions=lambda **k: NS(**k), ClaudeSDKClient=Client, ToolAnnotations=lambda **k: None,
                 create_sdk_mcp_server=lambda **k: k, tool=lambda *a, **k: (lambda f: f),
                 AssistantMessage=type("AssistantMessage", (), {}), TextBlock=type("TextBlock", (), {}), ResultMessage=ResultMessage)
        folder = tempfile.TemporaryDirectory(); self.addCleanup(folder.cleanup)
        for p in (patch.dict(sys.modules, {"claude_agent_sdk": sdk}), patch.object(memory, "DIARY", Path(folder.name)),
                  patch.object(memory, "STATE", Path(folder.name) / "s.json")):
            p.start(); self.addCleanup(p.stop)
        Client.during, Client.result = None, ResultMessage(subtype="success", is_error=False, result="Hi")
        self.car = MockCar()
        self.brain = Brain(self.car, MockCamera(), NS(say=print)); self.addCleanup(self.brain.close)

    def test_settings_hooks_and_servers_of_the_pis_owner_are_left_out(self):
        self.assertEqual(self.brain.client.options.setting_sources, [])
        self.assertIs(self.brain.client.options.strict_mcp_config, True)

    def test_an_error_of_the_api_is_not_read_aloud_and_not_kept(self):
        from robo import memory
        Client.result = ResultMessage(subtype="success", is_error=True, result="API Error: 401 token expired")
        with patch("robo.memory.birthday_today", return_value="Leo"):
            self.assertNotIn("API Error", self.brain.handle("hello"))
            self.assertFalse(memory.celebrated_today("Leo"))

    def test_a_tool_still_running_after_a_timeout_is_ended_before_the_robot_goes_on(self):
        ended = threading.Event()

        def patrol(self, seconds=None):
            while not STOP.is_set():
                time.sleep(0.01)
            time.sleep(0.1); ended.set()
            return "patrolled"
        Client.during = lambda: self.brain.toolbox.run("patrol", {})
        with patch("robo.tools.Toolbox.t_patrol", patrol), patch.object(config, "REQUEST_TIMEOUT_S", 0.2):
            self.assertIn("took too long", self.brain.handle("explore"))
        self.assertTrue(ended.is_set())
        self.assertFalse(STOP.is_set())
        self.assertTrue(self.brain.toolbox.run("dance", {"seconds": 3})["is_error"], "a late call of the ended request")

    def test_when_claude_code_ends_during_a_patrol_the_patrol_ends_too(self):
        for crash in (None, RuntimeError("exit code 1")):
            with self.subTest(crash=crash):
                self._claude_code_ends_during_a_patrol(crash)

    def _claude_code_ends_during_a_patrol(self, crash):
        started, ended = threading.Event(), threading.Event()

        def patrol(self, seconds=None):
            started.set(); STOP.wait(5); ended.set()
            return "patrolled"

        def during():
            threading.Thread(target=self.brain.toolbox.run, args=("patrol", {})).start()
            started.wait(2)
            if crash:
                raise crash
        Client.during, Client.result = during, None
        broken = self.brain.client
        with patch("robo.tools.Toolbox.t_patrol", patrol):
            self.assertIn("hiccuped", self.brain.handle("explore"))
        self.assertTrue(ended.is_set())
        self.assertFalse(STOP.is_set())
        Client.during, Client.result = None, ResultMessage(subtype="success", is_error=False, result="Hi")
        self.assertEqual(self.brain.handle("hello"), "Hi")
        self.assertIsNot(self.brain.client, broken)

    def test_stop_stays_on_while_a_tool_does_not_end(self):
        from robo.main import StopWatcher
        let_go = threading.Event()
        Client.during = lambda: self.brain.toolbox.run("patrol", {})
        with patch("robo.tools.Toolbox.t_patrol", lambda self, seconds=None: let_go.wait(5) and "done"), \
                patch.object(config, "REQUEST_TIMEOUT_S", 0.1), patch.object(config, "TOOL_END_S", 0.1):
            self.brain.handle("explore")
            with StopWatcher(self.car, NS(), None, self.brain):
                self.assertTrue(STOP.is_set())
            let_go.set(); self.brain.toolbox.wait_until_done(2)
        with StopWatcher(self.car, NS(), None, self.brain):
            self.assertFalse(STOP.is_set())


class WakeWord(unittest.TestCase):
    def test_talk_about_the_robot_does_not_wake_it(self):
        from robo.main import heard_wake_word
        for text in ("i like how r2-d2 drives around", "who is r2-d2 in the film", "that is r2-d2"):
            self.assertIsNone(heard_wake_word(text), text)

    def test_talk_to_the_robot_does(self):
        from robo.main import heard_wake_word
        for text in ("r2-d2, come here", "okay r2-d2 come here", "hello r2-d2. come here", "mum, look: hey r2-d2, come here"):
            self.assertEqual(heard_wake_word(text), "come here", text)

    def test_the_name_at_the_end_of_a_follow_up_keeps_the_words(self):
        from robo.main import without_wake_word
        self.assertIn("what time is it", without_wake_word("what time is it r2-d2"))


def ears(pcm=b"\x01\x00" * 16000):
    from robo.voice import Voice
    v = Voice.__new__(Voice)
    v._calibrated, v.conversation_until, v.moonshine = time.time(), 0.0, None
    v._microphone = lambda during_motors=False: contextlib.nullcontext(None)
    v.sr = NS(WaitTimeoutError=TimeoutError)
    v.recognizer = NS(energy_threshold=100, listen=lambda *a, **k: NS(get_raw_data=lambda **k: pcm))
    v._wake_end = lambda pcm: None
    return v


class OverheardSpeech(unittest.TestCase):
    def _log(self, words, **kw):
        v = ears(); v._recognizer = lambda words_=(): NS(AcceptWaveform=lambda p: None, FinalResult=lambda: json.dumps({"text": words}))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), patch.object(config, "LISTEN_ENGINE", "vosk"):
            self.assertEqual(v.listen(**kw), words)
        return out.getvalue()

    def test_words_not_meant_for_the_robot_are_not_written_down(self):
        self.assertNotIn("mortgage", self._log("we talked about the mortgage"))

    def test_words_meant_for_it_are(self):
        self.assertIn("mortgage", self._log("what is a mortgage", timeout=6))
        self.assertIn("mortgage", self._log("r2-d2 what is a mortgage"))

    def test_no_recordings_are_kept_unless_someone_asks_for_them(self):
        self.assertEqual(config.KEEP_RECORDINGS, 0)

    def test_the_log_file_is_for_its_owner_only(self):
        for unit in ("robo.service", "robo-user.service"):
            self.assertIn("\nUMask=0077\n", (config.ROOT / unit).read_text(), unit)


class OwnVoice(unittest.TestCase):
    """A timer or battery notice spoken while the robot listens is not a request."""

    def _microphone(self, **kw):
        from robo import voice
        proc = NS(stdout=io.BytesIO(b"\x10\x27\xf0\xd8" * 8000), terminate=lambda: None, wait=lambda: None)
        with patch("subprocess.Popen", return_value=proc):
            return voice.arecord_microphone(NS(AudioSource=object), "hw:1", **kw).__enter__()

    def _speaker(self, during):
        from robo.voice import Speaker
        sp = Speaker.__new__(Speaker)
        sp._one_voice, sp._prepared, sp._prepared_lock = threading.Lock(), {}, threading.Lock()
        sp._start_making = lambda text: None
        sp.face = None
        sp._say = lambda text: during.append(self.mic.read(800))
        return sp

    def test_the_microphone_gives_silence_while_the_robot_speaks_and_shortly_after(self):
        self.mic, during = self._microphone(), []
        self.assertTrue(any(self.mic.read(800)))
        self._speaker(during).say("Timer: take the pizza out")
        self.assertFalse(any(during[0])); self.assertFalse(any(self.mic.read(800)))
        with patch("robo.voice.time.time", return_value=time.time() + 1):
            self.assertTrue(any(self.mic.read(800)))

    def test_an_answer_right_after_the_robots_question_is_heard_from_its_first_word(self):
        self.mic, during = self._microphone(), []
        self._speaker(during).say("What is the largest planet?")
        time.sleep(0.01)
        self.assertTrue(any(self._microphone().read(800)))

    def test_stop_is_heard_while_the_robot_speaks(self):
        self.mic, during = self._microphone(during_motors=True), []
        self._speaker(during).say("Timer: take the pizza out")
        self.assertTrue(any(during[0]))


class GoogleKey(unittest.TestCase):
    def test_the_key_never_reaches_a_message_or_the_address(self):
        from robo import selfcheck
        seen = []

        def refuse(request, timeout):
            seen.append(request)
            raise ValueError(f"cannot send {request.full_url} {request.headers}")
        for value in ("AIza-secret   (optional: README)", "AIza-secret\n", "AIza-secret"):
            with patch.dict(os.environ, {"GOOGLE_API_KEY": value}), patch("urllib.request.urlopen", refuse):
                _, ok, said = selfcheck.google_check()
            self.assertFalse(ok); self.assertNotIn("AIza", said)
            self.assertTrue(all("AIza" not in r.full_url for r in seen))

    def test_a_key_line_with_a_remark_is_refused_with_a_clear_message(self):
        with patch.dict(os.environ, {"GOOGLE_API_KEY": "AIza-secret (optional)"}), self.assertRaisesRegex(RuntimeError, "space"):
            google_speech.key()


class TruthfulExplanations(unittest.TestCase):
    def _all(self, topic):
        from robo.explain import explain
        return [explain(topic, level) for level in ("5", "10", "p")]

    def test_what_goes_to_google_is_said_at_every_level(self):
        with patch.dict(os.environ, GOOGLE_KEY), patch.object(config, "LISTEN_ENGINE", "google"), patch.object(config, "VOICE_ENGINE", "google"):
            for topic in ("ears", "voice"):
                for text in self._all(topic):
                    self.assertIn("Google", text, topic); self.assertNotIn("without the internet", text)
            self.assertIn("Google", self._all("overview")[1])

    def test_without_google_nothing_claims_it(self):
        with patch.dict(os.environ, {"GOOGLE_API_KEY": ""}), patch.object(config, "VOICE_ENGINE", "piper"):
            for topic in ("ears", "voice"):
                for text in self._all(topic):
                    self.assertNotIn("Google", text, topic)

    def test_the_microsoft_voice_is_named_when_it_speaks(self):
        with patch.dict(os.environ, {"GOOGLE_API_KEY": ""}), patch.object(config, "VOICE_ENGINE", "google"):
            self.assertIn("Microsoft", self._all("voice")[1])

    def test_the_brain_names_the_model_in_use_and_the_eyes_when_a_photo_is_sent(self):
        with patch.object(config, "MODEL", "claude-test-9"):
            self.assertIn("claude-test-9", self._all("brain")[2])
        self.assertNotIn("only on a look call", self._all("eyes")[2])


class ChildSafety(unittest.TestCase):
    def test_the_instructions_say_how_to_talk_with_children(self):
        from robo.brain import system_prompt
        said = system_prompt()
        section = said[said.index("Talking with children"):]
        for word in ("hurt", "fetch", "dangerous", "where someone is", "character"):
            self.assertIn(word, section)
