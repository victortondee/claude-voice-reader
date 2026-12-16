#!/usr/bin/env python3
"""Sandbox tests for the Voice Reader plugin. Standard library only; macOS.

    python3 tests/test_plugin.py            # all tests
    python3 tests/test_plugin.py -k setup   # tests whose name contains "setup"

Everything runs in a temporary folder: a copy of the plugin, its own HOME, state folder and
desktop-app config, and a fake `say` that logs instead of speaking. Nothing outside the temp
folder is read or written, and only processes started from the temp copy are ever stopped.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent
FAKE_SAY = """#!/bin/sh
# fake say: log argv; text containing LONG takes 6 s; no args = silent placeholder
if [ $# -gt 0 ]; then
  echo "ARGV: $*" >> "$VOICE_READER_DIR/say.log"
  while [ $# -gt 0 ]; do case "$1" in -r|-v) shift 2;; -f) set -- "$(cat "$2")"; break;; --) shift; break;; *) break;; esac; done
  case "$*" in *LONG*) sleep 6;; *) sleep 0.3;; esac
  echo "SAY: $*" >> "$VOICE_READER_DIR/say.log"; exit 0
fi
exec cat > /dev/null
"""


class Sandbox:
    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vr-plugin-test-"))
        self.root = self.tmp / "plugin"
        shutil.copytree(SRC, self.root, ignore=shutil.ignore_patterns(".git", "__pycache__", "tests"))
        self.home = self.tmp / "home"
        self.d = self.home / ".claude" / "voice-reader"
        self.desk = self.tmp / "claude_desktop_config.json"
        b = self.tmp / "bin"
        b.mkdir(parents=True)
        (b / "say").write_text(FAKE_SAY)
        (b / "mic").write_text('#!/bin/sh\n[ -e "$VOICE_READER_DIR/mic-busy" ] && exit 0\nexit 1\n')
        for f in b.iterdir():
            f.chmod(0o755)
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("CLAUDE_CODE_HOST_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "VOICE_READER"))}
        self.env.update(HOME=str(self.home), VOICE_READER_DIR=str(self.d), VOICE_READER_DESKTOP_CONFIG=str(self.desk),
                        VOICE_READER_MIC_TOOL=str(b / "mic"), PATH=f"{b}:{os.environ['PATH']}",
                        VOICE_READER_OSASCRIPT="/usr/bin/true")
        self.home.mkdir(parents=True, exist_ok=True)

    def script(self, name):
        return str(self.root / "scripts" / name)

    def run(self, name, *args, stdin=None, env=None, timeout=60):
        e = dict(self.env, **(env or {}))
        return subprocess.run([sys.executable, self.script(name), *args], input=stdin, capture_output=True,
                              text=True, env=e, timeout=timeout)

    def cli(self, *args, **kw):
        return self.run("voice_reader.py", *args, **kw)

    def prompt(self, text, sid="sess-1", host="local_test1"):
        env = {"CLAUDE_CODE_HOST_SESSION_ID": host} if host else {}
        return self.run("voice_toggle.py", stdin=json.dumps({"session_id": sid, "prompt": text}), env=env)

    def transcript(self, *replies, name="t.jsonl"):
        p = self.tmp / name
        lines = []
        for i, r in enumerate(replies):
            lines.append({"type": "user", "uuid": f"u{i}", "message": {"content": f"question {i}"}})
            lines.append({"type": "assistant", "uuid": f"a{i}", "message": {"content": [{"type": "text", "text": r}]}})
            lines.append({"type": "system", "subtype": "stop_hook_summary"})
        p.write_text("\n".join(json.dumps(x) for x in lines) + "\n")
        return p

    def stop_hook(self, transcript, sid="sess-1", host="local_test1"):
        env = {"CLAUDE_CODE_HOST_SESSION_ID": host} if host else {}
        return self.run("speak_hook.py", stdin=json.dumps({"session_id": sid, "transcript_path": str(transcript)}),
                        env=env)

    def said(self):
        try:
            return (self.d / "say.log").read_text()
        except OSError:
            return ""

    def wait_for(self, fn, secs=12):
        end = time.time() + secs
        while time.time() < end:
            if fn():
                return True
            time.sleep(0.2)
        return False

    def cleanup(self):
        subprocess.run(["pkill", "-f", str(self.root)], capture_output=True)   # only this sandbox's processes
        shutil.rmtree(self.tmp, ignore_errors=True)


TESTS = []


def test(fn):
    TESTS.append(fn)
    return fn


def check(cond, msg):
    if not cond:
        raise AssertionError(msg)


@test
def toggle_on_off(s):
    r = s.prompt("voice on")
    check(r.returncode == 0, r.stderr)
    ctx = json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
    check("ON" in ctx, ctx)
    check((s.d / "host-local_test1").exists(), "flag not created")
    r = s.prompt("Voice Off.")
    check("OFF" in r.stdout, r.stdout)
    check(not (s.d / "host-local_test1").exists(), "flag not removed")


@test
def toggle_ignores_other_prompts(s):
    for text in ("voice on please", "turn the voice on", "what is voice on?", "", "voice onn"):
        r = s.prompt(text)
        check(r.stdout.strip() == "" and r.returncode == 0, f"reacted to {text!r}: {r.stdout}")
    check(not s.d.exists() or not any(s.d.iterdir()), "files written for an ordinary prompt")


@test
def toggle_without_host_uses_session(s):
    s.prompt("voice on", sid="abc-123", host="")
    check((s.d / "abc-123").exists(), "session flag missing")


@test
def toggle_rejects_unsafe_ids(s):
    r = s.prompt("voice on", sid="../../evil", host="")
    check("Could not tell" in r.stdout, r.stdout)
    check(not (s.tmp / "evil").exists() and not (s.home / "evil").exists(), "path escaped")
    r = s.prompt("voice on", sid="ok-1", host="../x")
    check((s.d / "ok-1").exists(), "bad host id should fall back to the session id")


@test
def speaks_cleaned_reply(s):
    s.prompt("voice on")
    t = s.transcript("Hello **world**.\n```py\nprint(1)\n```\nSee [the docs](https://example.com) now.")
    r = s.stop_hook(t)
    check(r.returncode == 0, r.stderr)
    check(s.wait_for(lambda: "SAY:" in s.said()), "nothing spoken: " + s.said())
    line = [l for l in s.said().splitlines() if l.startswith("SAY:")][0]
    check(line == "SAY: Hello world . See the docs now.", line)
    check("ARGV: -r 195 -f " in s.said(), "text not passed as a file: " + s.said())


@test
def dash_text_is_not_an_option(s):
    s.prompt("voice on")
    s.stop_hook(s.transcript("-o /tmp/x.aiff hello"))
    check(s.wait_for(lambda: "SAY:" in s.said()), "nothing spoken")
    check("SAY: -o /tmp/x.aiff hello" in s.said() and "ARGV: -r 195 -f " in s.said(), s.said())


@test
def silent_when_off(s):
    s.stop_hook(s.transcript("Should not be spoken."))
    time.sleep(2)
    check(s.said() == "", "spoke in a chat that is off")


@test
def unsafe_session_with_all_chats(s):
    s.cli("config", "all_chats", "true")
    r = s.stop_hook(s.transcript("Nope."), sid="../../x", host="")
    time.sleep(1.5)
    check(r.returncode == 0 and s.said() == "", "unsafe id was used")


@test
def all_chats_option(s):
    s.cli("config", "all_chats", "true")
    s.stop_hook(s.transcript("Every chat."), sid="other-chat", host="")
    check(s.wait_for(lambda: "SAY: Every chat." in s.said()), s.said())


@test
def queue_in_order_and_catch_up(s):
    s.prompt("voice on")
    t = s.transcript("First reply.")
    s.stop_hook(t)
    check(s.wait_for(lambda: "SAY: First reply." in s.said()), s.said())
    t = s.transcript("First reply.", "Second reply.", "Third reply.")
    s.stop_hook(t)   # one late hook run catches up on both
    check(s.wait_for(lambda: "SAY: Third reply." in s.said()), s.said())
    said = [l for l in s.said().splitlines() if l.startswith("SAY:")]
    check(said == ["SAY: First reply.", "SAY: Second reply.", "SAY: Third reply."], said)


@test
def stop_drops_queue(s):
    s.prompt("voice on")
    s.stop_hook(s.transcript("A LONG reply.", "Queued one.", name="a.jsonl"))
    # first run reads only the newest reply; queue a long one, then another
    s.stop_hook(s.transcript("A LONG reply.", "Queued one.", "Now a LONG one.", name="a.jsonl"))
    s.wait_for(lambda: s.said().count("ARGV:") >= 2)
    time.sleep(0.5)
    r = s.prompt("voice stop")
    check("stopped" in r.stdout.lower(), r.stdout)
    time.sleep(3)
    check(not s.wait_for(lambda: "SAY: Now a LONG one." in s.said(), 3), "stopped reply still finished")
    check((s.d / "host-local_test1").exists(), "stop must keep voice on")


@test
def setup_registers_bridge(s):
    s.desk.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "keep": 1}))
    r = s.cli("setup", timeout=400)
    check(r.returncode == 0, r.stdout + r.stderr)
    cfg = json.loads(s.desk.read_text())
    check(cfg["keep"] == 1 and "other" in cfg["mcpServers"], "other settings lost")
    e = cfg["mcpServers"]["voice-reader"]
    check(e["args"] == [str(s.d / "bin" / "speak_reader_mcp.py")], e)
    check(Path(e["command"]).exists(), "python path missing")
    check(list(s.tmp.glob("claude_desktop_config.json.bak-voice-reader-*")), "no backup")
    check("QUIT AND REOPEN" in r.stdout, r.stdout)
    r2 = s.cli("setup", timeout=400)
    check("no change" in r2.stdout, r2.stdout)
    d = s.cli("doctor")
    check(d.returncode == 0 and "self-test" not in d.stdout, d.stdout)
    u = s.cli("uninstall", "--purge")
    cfg = json.loads(s.desk.read_text())
    check("voice-reader" not in cfg["mcpServers"] and "other" in cfg["mcpServers"], cfg)
    check(not s.d.exists(), "state not purged: " + u.stdout)


@test
def setup_refuses_broken_config(s):
    s.desk.write_text("{not json")
    r = s.cli("setup", timeout=400)
    check(r.returncode == 1 and "not valid JSON" in r.stdout, r.stdout + r.stderr)
    check(s.desk.read_text() == "{not json", "broken config was changed")


@test
def bridge_serves_current_item(s):
    s.d.mkdir(parents=True)
    (s.d / ".stop-epoch").write_text("7")
    (s.d / ".page-current.json").write_text(json.dumps({"id": "123", "text": "Hi", "epoch": "7"}))
    msgs = "\n".join(json.dumps(m) for m in (
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "reader_poll", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "rm_rf", "arguments": {}}})) + "\n"
    r = s.run("speak_reader_mcp.py", stdin=msgs, timeout=15)
    got = {m["id"]: m for m in map(json.loads, r.stdout.splitlines())}
    check([t["name"] for t in got[2]["result"]["tools"]] == ["reader_poll"], got[2])
    check(got[3]["result"]["structuredContent"]["item"]["text"] == "Hi", got[3])
    check(got[4]["result"].get("isError"), got[4])
    check((s.d / ".page-heartbeat").exists(), "no heartbeat")


@test
def cli_misc(s):
    check(s.cli("config", "voice", "NoSuchVoiceXYZ").returncode != 0, "bad voice accepted")
    check(s.cli("config", "rate", "220").returncode == 0, "rate")
    check(json.loads((s.d / "config.json").read_text())["rate"] == 220, "rate not saved")
    check(s.cli("set-page", "not-a-slug").returncode != 0, "bad slug accepted")
    check(s.cli("set-page", "00000000-0000-4000-8000-000000000000").returncode == 0, "slug")
    check(s.cli("hold", "60").returncode == 0 and (s.d / ".page-hold").exists(), "hold")
    st = s.cli("status", env={"CLAUDE_CODE_HOST_SESSION_ID": "local_test1"})
    check("page published" in st.stdout, st.stdout)
    check(s.cli("bogus").returncode == 2, "unknown command")


@test
def tidy_removes_stale_queue(s):
    q = s.d / ".queue"
    q.mkdir(parents=True)
    (q / "123.999999").touch()          # pid that does not exist
    r = s.cli("tidy")
    check("stale queue entry" in r.stdout and not (q / "123.999999").exists(), r.stdout)


@test
def say_commands_stripped_and_text_private(s):
    s.prompt("voice on")
    s.stop_hook(s.transcript("Quiet [[volm 0]] zqxjunique LONG [[slnc 99999]] now."))
    check(s.wait_for(lambda: "ARGV:" in s.said()), "say never started")
    ps = subprocess.run(["ps", "-axww", "-o", "command="], capture_output=True, text=True).stdout
    seen = [l for l in ps.splitlines() if "zqxjunique" in l and "ps -axww" not in l]
    check(not seen, "reply text visible in the process list: " + "; ".join(seen)[:300])
    check(s.wait_for(lambda: "SAY:" in s.said()), "nothing spoken")
    check("[[" not in s.said(), s.said())
    time.sleep(0.5)
    check(not any((s.d / ".texts").iterdir()), "text file left behind")


@test
def tidy_spares_foreign_say(s):
    s.d.mkdir(parents=True)
    other = subprocess.Popen(["sleep", "30"])          # stands in for someone else's process
    (s.d / ".placeholders").mkdir()
    (s.d / ".placeholders" / str(other.pid)).touch()   # recorded pid, but not a `say`: must be forgotten, not killed
    s.cli("tidy")
    check(other.poll() is None, "killed a process that is not a plugin placeholder")
    check(not (s.d / ".placeholders" / str(other.pid)).exists(), "stale record kept")
    other.kill()


@test
def setup_keeps_mode_and_foreign_entry(s):
    s.desk.write_text(json.dumps({"mcpServers": {}}))
    s.desk.chmod(0o600)
    r = s.cli("setup", "--no-desktop-config")
    check(r.returncode == 0 and (s.d / "bin" / "voice_reader.py").exists(), r.stdout + r.stderr)
    r = s.cli("setup", timeout=400)
    check(r.returncode == 0, r.stdout + r.stderr)
    check(oct(s.desk.stat().st_mode & 0o777) == "0o600", "config mode changed")
    s.desk.write_text(json.dumps({"mcpServers": {"voice-reader": {"command": "x", "args": ["/elsewhere/srv.py"]}}}))
    r = s.cli("setup", timeout=400)
    check(r.returncode == 1 and "different" in r.stdout, r.stdout)
    r = subprocess.run([sys.executable, str(s.d / "bin" / "voice_reader.py"), "config", "rate", "999"],
                       capture_output=True, text=True, env=s.env)
    check(r.returncode != 0 and "between" in r.stderr, r.stderr)
    u = s.cli("uninstall")
    check("isn't this plugin's" in u.stdout, u.stdout)
    check("voice-reader" in json.loads(s.desk.read_text())["mcpServers"], "foreign entry removed")


def _kill_current_say(s):
    """Like a dictation key: end the `say` that is speaking (only this sandbox's fake say)."""
    for l in subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True).stdout.splitlines():
        pid, _, cmd = l.strip().partition(" ")
        if str(s.tmp / "bin" / "say") in cmd and " -f " in cmd:
            os.kill(int(pid), 15)


@test
def dictation_keeps_queue(s):
    """3 quick replies, a dictation (say killed + mic busy) during the first two: all three play."""
    s.prompt("voice on")
    s.stop_hook(s.transcript("One LONG reply.", name="d.jsonl"))
    check(s.wait_for(lambda: s.said().count("ARGV:") >= 1), "reply 1 never started")
    s.stop_hook(s.transcript("One LONG reply.", "Two LONG reply.", "Three reply.", name="d.jsonl"))
    for n in (1, 2):
        time.sleep(0.5)
        (s.d / "mic-busy").touch()        # the user starts dictating...
        _kill_current_say(s)             # ...and the voice is cut
        time.sleep(1.5)
        (s.d / "mic-busy").unlink()      # dictation over
        check(s.wait_for(lambda: s.said().count("ARGV:") >= n + 1, 15), f"reply {n + 1} never played: " + s.said())
    check(s.wait_for(lambda: "SAY: Three reply." in s.said(), 15), "reply 3 did not finish: " + s.said())
    log = (s.d / ".reader.log").read_text()
    check("dictation: queued replies kept" in log and "queue dropped" not in log, log[-600:])


@test
def outside_kill_without_mic_still_stops(s):
    """A kill with the mic idle is a stop, as before: the queue is dropped."""
    s.prompt("voice on")
    s.stop_hook(s.transcript("One LONG reply.", name="e.jsonl"))
    check(s.wait_for(lambda: s.said().count("ARGV:") >= 1), "reply 1 never started")
    s.stop_hook(s.transcript("One LONG reply.", "Two reply.", name="e.jsonl"))
    time.sleep(0.5)
    _kill_current_say(s)
    time.sleep(4)
    check("SAY: Two reply." not in s.said(), "queued reply played after a stop: " + s.said())


@test
def mac_voice_switch(s):
    """"mac voice" skips a live reader page for every chat; "claude voice" hands replies to it again."""
    s.prompt("voice on")
    r = s.prompt("Mac voice.")
    out = json.loads(r.stdout)
    check("MAC VOICE" in out["hookSpecificOutput"]["additionalContext"] and out.get("systemMessage"), r.stdout)
    check(json.loads((s.d / "config.json").read_text())["page"] is False, "config not switched")
    check("Mac voice only" in s.cli("status").stdout, "status doesn't show the mode")
    (s.d / ".page-heartbeat").write_text(json.dumps({"t": time.time(), "speaking_id": ""}))   # a live page
    s.stop_hook(s.transcript("Mac only."))
    check(s.wait_for(lambda: "SAY: Mac only." in s.said(), 8), s.said())
    check("handed to page" not in (s.d / ".reader.log").read_text(), "went to the page in Mac voice mode")
    r = s.prompt("claude voice")
    check("CLAUDE VOICE" in r.stdout and json.loads((s.d / "config.json").read_text())["page"] is True, r.stdout)
    (s.d / ".page-heartbeat").write_text(json.dumps({"t": time.time(), "speaking_id": ""}))
    s.stop_hook(s.transcript("Mac only.", "Page please."))
    check(s.wait_for(lambda: "handed to page" in (s.d / ".reader.log").read_text(), 8), "not offered to the page")
    check(s.prompt("mac voices").stdout == "" and s.prompt("use the mac voice").stdout == "", "caught other prompts")


def _replay(s, text, transcript, sid="sess-1", host="local_test1"):
    env = {"CLAUDE_CODE_HOST_SESSION_ID": host} if host else {}
    r = s.run("voice_toggle.py", stdin=json.dumps({"session_id": sid, "prompt": text,
                                                   "transcript_path": str(transcript)}), env=env)
    return json.loads(r.stdout) if r.stdout.strip() else None


def _ok(out):
    """Not blocked (the app shows a block as an error): Claude is told to answer with one fixed line."""
    return bool(out) and "decision" not in out and "Reply with exactly" in \
        out["hookSpecificOutput"]["additionalContext"]


@test
def replay_answer_not_read_aloud(s):
    """Claude's "Replaying." answer is skipped by the Stop hook; a second replay plays the real reply."""
    s.prompt("voice on")
    t = s.transcript("Real answer.")
    s.stop_hook(t)
    check(s.wait_for(lambda: "SAY: Real answer." in s.said(), 8), s.said())
    _replay(s, "replay", t)
    t = s.transcript("Real answer.", "Replaying.")
    s.stop_hook(t)
    check(s.wait_for(lambda: s.said().count("SAY: Real answer.") == 2, 8), s.said())
    _replay(s, "replay", t)   # replay twice in a row
    check(s.wait_for(lambda: s.said().count("SAY: Real answer.") == 3, 8), s.said())
    s.stop_hook(s.transcript("Real answer.", "Replaying.", "Replaying."))   # Claude's answer to the 2nd replay
    time.sleep(1.5)
    check("Replaying" not in s.said(), "read the Replaying. answer aloud")
    s.stop_hook(s.transcript("Real answer.", "Replaying.", "Replaying.", "Replaying."))   # no marker: read as usual
    check(s.wait_for(lambda: "SAY: Replaying." in s.said(), 8), "unmarked Replaying. was skipped")


@test
def replay_last_reply(s):
    """"replay" blocks the prompt (Claude writes nothing) and the last reply is read again (Mac voice)."""
    s.prompt("voice on")
    t = s.transcript("First answer.", "Second **answer**.")
    out = _replay(s, "Replay.", t)
    check(_ok(out) and "Mac voice" in out["systemMessage"], out)
    check(s.wait_for(lambda: "SAY: Second answer ." in s.said(), 8), s.said())
    check("First answer." not in s.said(), "replayed the wrong reply")
    for text in ("repeat", "Say it again!", "replay that", "please replay"):
        check(_ok(_replay(s, text, t)), text)
    for text in ("again", "try again", "do it again", "replay the video", "repeat after me"):
        check(_replay(s, text, t) is None, "caught " + text)


@test
def replay_when_off_or_empty(s):
    t = s.transcript("Some answer.")
    out = _replay(s, "replay", t)
    check(_ok(out) and "off in this chat" in out["systemMessage"], out)
    time.sleep(1.5)
    check(s.said() == "", "spoke although the chat is off")
    s.prompt("voice on")
    empty = s.tmp / "empty.jsonl"
    empty.write_text("")
    out = _replay(s, "replay", empty)
    check(_ok(out) and "no earlier reply" in out["systemMessage"], out)


@test
def replay_waits_behind_queue(s):
    """A replay asked while replies still play or wait goes to the back of the queue."""
    s.prompt("voice on")
    s.stop_hook(s.transcript("LONG one."))
    check(s.wait_for(lambda: "ARGV:" in s.said(), 8), "first reply never started")
    t = s.transcript("LONG one.", "Two.")
    s.stop_hook(t)
    out = _replay(s, "replay", t)
    check(_ok(out) and "after the 2 replies ahead" in out["systemMessage"], out)
    check(s.wait_for(lambda: s.said().count("SAY: Two.") == 2, 20), s.said())
    order = [l[5:] for l in s.said().splitlines() if l.startswith("SAY: ")]
    check(order == ["LONG one.", "Two.", "Two."], order)


@test
def replay_goes_to_page(s):
    """In Claude voice mode a live page gets the replay (same path as any reply)."""
    s.prompt("voice on")
    (s.d / "config.json").write_text(json.dumps({"page": True, "page_slug": "x"}))
    (s.d / ".page-heartbeat").write_text(json.dumps({"t": time.time(), "speaking_id": ""}))
    out = _replay(s, "replay", s.transcript("Page reply."))
    check(_ok(out) and "Claude voice" in out["systemMessage"], out)
    check(s.wait_for(lambda: "handed to page" in (s.d / ".reader.log").read_text()
                     if (s.d / ".reader.log").exists() else False, 8), "replay not offered to the page")


def main():
    only = sys.argv[sys.argv.index("-k") + 1] if "-k" in sys.argv else ""
    failed = 0
    for fn in TESTS:
        if only and only not in fn.__name__:
            continue
        s = Sandbox()
        try:
            fn(s)
            print(f"PASS {fn.__name__}")
        except Exception as e:
            failed += 1
            print(f"FAIL {fn.__name__}: {e}")
        finally:
            s.cleanup()
    print("all passed" if not failed else f"{failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
