#!/usr/bin/env python3
"""Voice Reader UserPromptSubmit hook: "voice on", "voice off", "voice stop", "voice status",
"mac voice" / "claude voice", and "replay" (say this chat's last reply again; Claude answers just
"Replaying.", which the Stop hook does not read aloud).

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
MODE = re.compile(r"^\s*(mac|claude)\s+voice\s*[.!]?\s*$", re.I)   # "mac voice" / "claude voice": all chats
# "replay": say this chat's last reply again. Narrow on purpose ("again" / "try again" stay normal messages).
REPLAY = re.compile(r"^\s*(?:please\s+)?(?:replay|repeat|replay that|repeat that|replay it|replay the last reply|"
                    r"say it again|say that again|read it again|read that again)(?:\s+please)?\s*[.!?]?\s*$", re.I)
CLI = str(Path(__file__).with_name("voice_reader.py"))


def say_back(text, note=""):
    out = {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                  "additionalContext": "[voice-reader plugin] " + text}}
    if note:
        out["systemMessage"] = note
    print(json.dumps(out))


def replay(data):
    """Queue the last reply again. Not blocked (the app shows a block as an error): Claude is told to answer
    with one fixed line, and the Stop hook skips that "Replaying." answer, so nothing is read twice."""
    def answer(note, reply):
        print(json.dumps({"systemMessage": note, "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": f"[voice-reader plugin] {note} Reply with exactly \"{reply}\" and nothing else. "
                                 "Do not repeat the earlier reply in text and do nothing else."}}))
    if sys.platform != "darwin":
        return answer("Voice Reader only works on macOS.", "Voice Reader only works on macOS.")
    import speak_hook
    status, ahead = speak_hook.replay(data)
    if status == "off":
        return answer("Replay: reading aloud is off in this chat, so nothing was played (type \"voice on\").",
                      "Reading aloud is off in this chat.")
    if status == "empty":
        return answer("Replay: there is no earlier reply in this chat to play.", "Nothing to replay yet.")
    c = config()
    voice = "Claude voice" if c.get("page") and c.get("page_slug") else "Mac voice"
    when = "" if not ahead else f", after the {ahead} repl{'y' if ahead == 1 else 'ies'} ahead of it"
    answer(f"Replaying the last reply ({voice}{when}).", speak_hook.REPLAY_ANSWER)


def main():
    try:
        data = json.load(sys.stdin)
    except Exception:
        return
    prompt = str(data.get("prompt") or "")
    if REPLAY.match(prompt):
        return replay(data)
    mm = MODE.match(prompt)
    if mm:
        if sys.platform != "darwin":
            return say_back("Voice Reader only works on macOS. Tell the user that in one short sentence.")
        mac = mm.group(1).lower() == "mac"
        r = subprocess.run([sys.executable, CLI, "mac" if mac else "claude"], capture_output=True, text=True,
                           timeout=8)
        if r.returncode != 0:
            return say_back("Switching the voice failed: " + (r.stderr or r.stdout).strip()[:200]
                            + " Tell the user in one short sentence.")
        if mac:
            return say_back("Voice mode is now MAC VOICE for all chats: replies are read by the Mac voice, not "
                            "the reader page. Confirm in one short sentence.", "Voice Reader: Mac voice (all chats)")
        return say_back("Voice mode is now CLAUDE VOICE for all chats: replies go to the reader page while it is "
                        "open and started, else the Mac voice. Confirm in one short sentence.",
                        "Voice Reader: Claude voice (all chats)")
    m = PHRASE.match(prompt)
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
