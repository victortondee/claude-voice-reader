#!/usr/bin/env python3
"""Voice Reader UserPromptSubmit hook: "voice on", "voice off", "voice stop", "voice status".

Acts only when the WHOLE prompt is one of those phrases (case and a final . or ! ignored),
so ordinary messages that mention a voice are never touched. It switches the chat's flag
before Claude answers and tells Claude what happened, so the confirmation is one short line
(and, with voice on, that line is the first thing read aloud). Never fails the chat.
"""
import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from vr_common import D, chat_flag, config  # noqa: E402

PHRASE = re.compile(r"^\s*(?:voice|voice reader|read aloud)\s+(on|off|stop|status)\s*[.!]?\s*$", re.I)
CLI = str(Path(__file__).with_name("voice_reader.py"))


def say_back(text):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                             "additionalContext": "[voice-reader plugin] " + text}}))


def main():
    try:
        data = json.load(sys.stdin)
    except Exception:
        return
    m = PHRASE.match(str(data.get("prompt") or ""))
    if not m:
        return
    action = m.group(1).lower()
    if sys.platform != "darwin":
        return say_back("Voice Reader only works on macOS. Tell the user that in one short sentence.")
    chat = chat_flag(str(data.get("session_id") or ""))
    if not chat and action in ("on", "off"):
        return say_back("Could not tell which chat this is, so nothing changed. Say so in one short sentence.")
    D.mkdir(parents=True, exist_ok=True)
    if action == "on":
        (D / chat).touch()
        page = "the reader page is set up" if config().get("page_slug") else \
            "for Claude's own voice they can say \"set up my voice reader\""
        return say_back("Reading replies aloud is now ON for this chat (Mac voice; Claude's voice while the "
                        f"reader page is open and started; {page}). Confirm in one short sentence.")
    if action == "off":
        try:
            (D / chat).unlink()
        except OSError:
            pass
    if action in ("off", "stop"):
        subprocess.run([sys.executable, CLI, "stop"], capture_output=True, timeout=8)
        return say_back(("Reading aloud is now OFF for this chat. " if action == "off" else
                         "Speech stopped and queued replies dropped; voice stays on. ")
                        + "Confirm in a few words.")
    r = subprocess.run([sys.executable, CLI, "status"], capture_output=True, text=True, timeout=8)
    say_back("Voice Reader status (tell the user briefly, in plain words):\n" + r.stdout.strip())


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
