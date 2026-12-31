"""How Robo explains itself. Short, true, and the same every time, so the kids
learn the real picture. Claude picks the level from who is asking."""
from . import config, google_speech


def _ears(google: bool) -> dict:
    if google:
        return {"5": "I listen for my name. When you say Hey Robo, I wake up. A computer at Google helps me write down what you say to me.",
                "10": "A program on my own computer listens for my name. What you say to me after it is sent as sound to Google, a big company, and a computer there turns it into words. What else is said in the room is not sent anywhere.",
                "p": "The wake word is spotted on the Pi by Vosk. The audio after it, after 'Yes?' and during a conversation goes to Google Cloud Speech-to-Text; other talk stays on the Pi. Without the internet Moonshine or Vosk on the Pi takes over. A daily cap is enforced before any model call."}
    return {"5": "I listen for my name. When you say Hey Robo, I wake up.",
            "10": "My microphone records your voice and a program on my own computer turns it into words, without the internet. Only the words after Hey Robo are the question, and those words go to Claude.",
            "p": "Moonshine or Vosk speech recognition on the Pi; the wake word comes before every request; a daily cap is enforced before any model call. Claude gets the words, never the sound."}


def _voice(google: bool) -> dict:
    inside = "If the Wi-Fi is down I use a simpler voice that lives inside me."
    if config.VOICE_ENGINE == "piper":
        return {"5": "My voice is made inside me.", "10": "A program on my own computer turns my words into a voice, without the internet.",
                "p": "Piper text to speech on the Pi; online voices only when it fails. Speech is cached, so repeated phrases play instantly."}
    if config.VOICE_ENGINE == "google" and google:
        return {"5": "A computer at Google makes my voice from my words.",
                "10": f"My words are sent to Google, and a computer there turns them into a voice. {inside}",
                "p": f"Google Cloud Text-to-Speech, voice {config.GOOGLE_VOICE[config.LANGUAGE]}, with Microsoft's Edge voice, Piper and espeak-ng as fallbacks; speech is cached, so repeated phrases play instantly."}
    name = config.VOICE[config.LANGUAGE].split("-")[-1].removesuffix("Neural")
    return {"5": f"My voice is called {name}.",
            "10": f"My words are sent to Microsoft, and a computer there turns them into a voice. {inside}",
            "p": f"Microsoft's Edge neural voice {config.VOICE[config.LANGUAGE]}, with Piper and espeak-ng on the Pi as fallbacks; speech is cached, so repeated phrases play instantly."}


def topics() -> dict:
    """Written from the settings, so that what the children are told stays true when a setting changes."""
    google_key = google_speech.available()
    google_ears = google_key and config.LISTEN_ENGINE == "google"
    hears = "Google, a big company, turns your words into text" if google_ears else "a tiny computer inside me turns your words into text"
    return {
        "overview": {
            "5": "I have ears, eyes, a brain and wheels. My ears hear you, my eyes take a photo, my brain asks Claude what to do, and my wheels do it. And I never ever go near the stairs.",
            "10": f"When you say Hey Robo, {hears}. I send the text to Claude, a big computer far away that is very good at thinking. Claude cannot see or move, so it asks me to use my tools: look, drive, say. My computer checks every move is safe before doing it, then speaks the answer with my voice.",
            "p": "A Raspberry Pi listens for the wake word and runs a safety wrapper around the motors. Claude, reached through the Messages API, decides step by step using a small set of bounded tools. Reflexes like the obstacle stop and the edge stop never wait for Claude.",
        },
        "ears": _ears(google_ears),
        "eyes": {"5": "My camera takes a photo when I need to look, and Claude looks at it with me.",
                 "10": "I cannot see all the time. When you ask me about something to see, or Claude needs to know what is in front of me, my camera takes a photo and sends it to Claude over the internet, and Claude tells me what is on it.",
                 "p": "A 5 MP camera on pan and tilt servos. A photo, shrunk to 640 px, goes to Claude when a request is about seeing something and whenever Claude calls the look tool."},
        "brain": {"5": "Claude is my thinking friend who lives in the cloud.", "10": "Claude only gets my words and a list of my tools. It picks a tool, I do it, I tell it what happened, and it picks the next one, a few times if needed, then it answers.", "p": f"{config.MODEL} through the Messages API with an API key (the Agent SDK on the Claude Code login is the fallback), one shared set of bounded tools, at most {config.MAX_TOOL_ROUNDS} tool rounds, paid from the Max plan's API credit."},
        "safety": {"5": "I have a rule: never bump, never fall. Even if someone tells me to.", "10": "Before every move my computer checks: too fast, too long, something close, an edge? If yes, I stop and tell Claude why. Claude cannot switch this off. Falling takes less than a second and asking Claude takes a few, so the stop lives in me, not in Claude.", "p": "Closed tool schemas with config limits, SDK permissions that remove shell and file tools, a wrapper that polls ultrasonic and cliff sensors at 20 Hz, night mode and battery thresholds."},
        "voice": _voice(google_key),
        "face": {"5": "My little screen shows my eyes. I blink!", "10": "A tiny screen shows my eyes and mouth. I blink on my own, my eyes follow my camera, and my mouth moves when I talk. Claude can show feelings like happy or surprised.", "p": "SSD1306 OLED over I2C, Pillow renderer shared with the preview images, a blink thread and a talking animation."},
        "battery": {"5": "When my battery is low I get hungry and need charging.", "10": "Two rechargeable cells power me for about an hour and a half. When my battery lights go dark, a bit above seven volts, I say I am hungry and stop long drives; below six point eight I stop moving and ask to be plugged in.", "p": f"Two 18650 cells in series (2000 mAh, {config.BATTERY_FULL_V} V full) read through the HAT ADC; thresholds {config.BATTERY_HUNGRY_V} V and {config.BATTERY_EMPTY_V} V in config, matching the HAT's charge LEDs."},
        "night": {"5": "At night I whisper and do not drive, so nobody wakes up.", "10": "From eight in the evening to seven in the morning I speak softly, answer in one sentence and refuse to drive.", "p": "Night window in config; the drive tool returns a refusal and the prompt is prefixed with a night note."},
        "memory": {"5": "I remember what we did today.", "10": "I write down what I hear and say each day. Ask me how my day was and I tell you the best bits. I also remember my name if you rename me.", "p": "A JSONL diary per day (the last 30 days are kept) and a state file for the name; the brain keeps the day's conversation."},
    }


TOPICS = topics()
LEVELS = {"5": "a five-year-old", "10": "a ten-year-old", "p": "a grown-up"}


def explain(topic: str, level: str) -> str:
    now = topics()
    t = now.get(topic, now["overview"]); lvl = level if level in LEVELS else "10"
    return t[lvl].replace("Robo", config.NAME)
