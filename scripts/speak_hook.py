#!/usr/bin/env python3
"""Voice Reader Stop hook: read Claude's finished reply aloud.

Only for chats that are switched on (type "voice on" in the chat, or
voice_reader.py on). Each reply is spoken once; replies queue up and play in
order (never cut off). A late run catches up on every reply since the last
spoken one (none are skipped). "voice stop" (or `pkill -x say`) silences the
current one and drops the queue. While a microphone is in use (dictation, a
call) the reply waits, via speak_wait.py. With the reader page open and
started, replies play in Claude's voice; otherwise in the Mac voice (`say`).
replay() (used by voice_toggle.py for "replay") queues the chat's last reply again.
Never fails the chat: always exits 0.
"""
import fcntl, json, os, re, subprocess, sys, time
from pathlib import Path

FLAGS = Path(os.environ.get("VOICE_READER_DIR") or Path.home() / ".claude" / "voice-reader")  # override for tests
STATE = FLAGS / ".state.json"
HOOK_LOCK = FLAGS / ".hook.lock"  # one hook run at a time (no double queueing)
SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,100}$")  # session ids become file names: nothing else gets through
MAX_CATCHUP = 6  # never queue more than this many missed replies at once
REPLAY_ANSWER = "Replaying."  # Claude's whole answer to a "replay" prompt: never read aloud (see skip_replaying)
OWN_ANSWERS = {"replaying", "readingaloudisoffinthischat", "nothingtoreplayyet"}   # replay() skips these turns
TIDY_EVERY = 120  # seconds between safe clean-ups (stale queue entries, stuck waiters)


def turns(path):
    """Every turn's final reply, oldest first: [(uuid, text, complete)].

    A turn starts at a real user message (not a tool result). Its reply is its last
    text block. complete = a later user message or a stop_hook_summary follows it.
    """
    out, uuid, text, closed = [], "", "", False

    def flush():
        if uuid and text:
            out.append([uuid, text, closed])

    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    o = json.loads(line)
                except Exception:
                    continue
                t = o.get("type")
                if t == "user":
                    c = o.get("message", {}).get("content")
                    if isinstance(c, str) or (isinstance(c, list) and any(
                            isinstance(x, dict) and x.get("type") == "text" for x in c)):
                        closed = True
                        flush()
                        uuid, text, closed = "", "", False
                elif t == "assistant":
                    for x in o.get("message", {}).get("content", []) or []:
                        if isinstance(x, dict) and x.get("type") == "text" and x.get("text", "").strip():
                            uuid, text, closed = o.get("uuid", uuid), x["text"], False
                elif t == "system" and o.get("subtype") == "stop_hook_summary" and text:
                    closed = True
    except OSError:
        pass
    flush()
    return out


def pending(path, last_spoken):
    """Replies not yet spoken, oldest first: [(uuid, text)].

    Catches up on every turn after the last spoken one, so a reply is never lost when
    this async hook reads the transcript late (the user's next message already appended). The newest turn counts only if it has ended or
    nothing older was pending (then this hook was fired for it).
    """
    ts = turns(path)
    if not ts:
        return []
    idx = next((i for i in range(len(ts) - 1, -1, -1) if ts[i][0] == last_spoken), None)
    if idx is None:  # first run for this chat, or transcript rewritten: newest reply only
        return [(ts[-1][0], ts[-1][1])]
    new = ts[idx + 1:][-MAX_CATCHUP:]
    if new and not new[-1][2] and len(new) > 1:
        new = new[:-1]  # newest turn still running (late hook): its own Stop hook takes it
    return [(u, t) for u, t, _ in new]


def cfg():
    try:
        c = json.loads((FLAGS / "config.json").read_text())
        return c if isinstance(c, dict) else {}
    except Exception:
        return {}


def max_chars(c):
    try:
        return max(200, min(10000, int(c.get("max_chars") or 3000)))
    except (TypeError, ValueError):
        return 3000


def tidy():
    """At most every TIDY_EVERY s: run voice_reader.py tidy (safe repairs), detached."""
    mark = FLAGS / ".tidy-at"
    try:
        if time.time() - mark.stat().st_mtime < TIDY_EVERY:
            return
    except OSError:
        pass
    try:
        mark.touch()
        subprocess.Popen([sys.executable, str(Path(__file__).with_name("voice_reader.py")), "tidy", "--quiet"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except OSError:
        pass


def _letters(t):
    return re.sub(r"[^a-z]", "", t.lower())


def skip_replaying(sid, text):
    """Claude's "Replaying." answer to a replay prompt is not read aloud: only when replay() left the
    marker .replay-skip/<sid> (under 10 min old); the marker is used up."""
    if _letters(text) != "replaying":
        return False
    m = FLAGS / ".replay-skip" / sid
    try:
        fresh = time.time() - m.stat().st_mtime < 600
        m.unlink()
    except OSError:
        return False
    return fresh


def clean(t, limit=3000):
    t = re.sub(r"```.*?```", " ", t, flags=re.S)
    t = re.sub(r"\[\[.*?\]\]", " ", t, flags=re.S)  # `say` commands such as [[volm 0]]: never from reply text
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)      # links -> link text
    t = re.sub(r"https?://\S+", " ", t)
    t = re.sub(r"`([^`]*)`", r"\1", t)
    t = re.sub(r"[*_#>|]+", " ", t)
    t = re.sub(r"^\s*\d+\.\s*", "", t, flags=re.M)      # drop "27." numbering
    t = re.sub(r"^Sources?:.*$", "", t, flags=re.M)
    t = t.replace("→", " to ").replace("›", ", ").replace("–", " to ")
    return re.sub(r"\s+", " ", t).strip()[:limit]


def enqueue(text, epoch, env):
    """Queue one text for speak_wait.py (call under HOOK_LOCK). Returns the ticket."""
    ticket = str(time.time_ns())
    tf = FLAGS / ".texts" / ticket   # the text goes in a private file, not on the command line
    fd = os.open(tf, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    p = subprocess.Popen([sys.executable, str(Path(__file__).with_name("speak_wait.py")), ticket, epoch, "@", str(tf)],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True, env=env)
    (FLAGS / ".queue" / f"{ticket}.{p.pid}").touch()
    time.sleep(0.002)  # distinct, increasing tickets
    return ticket


def live_queue():
    """How many replies are playing or waiting (live queue entries)."""
    n = 0
    for f in (FLAGS / ".queue").glob("*.*"):
        try:
            os.kill(int(f.name.split(".", 1)[1]), 0)
            n += 1
        except (ValueError, ProcessLookupError):
            pass
        except PermissionError:
            n += 1
    return n


def replay(data):
    """"replay": queue this chat's last reply again, exactly like a new reply (queue, page, Mac voice
    fallback, stop keys all apply). Returns ("off" | "empty" | "ok", replies ahead of it)."""
    sid = data.get("session_id", "")
    host = os.environ.get("CLAUDE_CODE_HOST_SESSION_ID", "")
    if not SAFE_ID.match(sid):
        sid = ""
    if not SAFE_ID.match(host):
        host = ""
    c = cfg()
    on_host = bool(host) and (FLAGS / ("host-" + host)).exists()
    if not (on_host or (sid and (c.get("all_chats") is True or (FLAGS / sid).exists()))):
        return "off", 0
    # skip the plugin's own fixed answers, so "replay" twice in a row plays the real reply again
    ts = [t for t in turns(data.get("transcript_path", "")) if _letters(t[1]) not in OWN_ANSWERS]
    text = clean(ts[-1][1], max_chars(c)) if ts else ""
    if not text:
        return "empty", 0
    FLAGS.joinpath(".queue").mkdir(parents=True, exist_ok=True)
    FLAGS.joinpath(".texts").mkdir(mode=0o700, exist_ok=True)
    env = dict(os.environ, SPEAK_CHAT=("host-" + host) if on_host else sid)
    with open(HOOK_LOCK, "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        ahead = live_queue()
        try:
            epoch = (FLAGS / ".stop-epoch").read_text().strip()
        except OSError:
            epoch = ""
        enqueue(text, epoch, env)
        if sid:   # the Stop hook skips Claude's "Replaying." answer to this prompt
            FLAGS.joinpath(".replay-skip").mkdir(mode=0o700, exist_ok=True)
            (FLAGS / ".replay-skip" / sid).write_text(str(time.time()))
    return "ok", ahead


def main():
    try:
        data = json.load(sys.stdin)
    except Exception:
        return
    sid = data.get("session_id", "")
    # Only the chat(s) switched on. The desktop app's chat id (host-<id>) stays the same after
    # compaction, unlike session_id. Ids are used as file names only after a safety check.
    host = os.environ.get("CLAUDE_CODE_HOST_SESSION_ID", "")
    if not SAFE_ID.match(sid):
        return
    if not SAFE_ID.match(host):
        host = ""
    c = cfg()
    on = c.get("all_chats") is True or (FLAGS / sid).exists() or (host and (FLAGS / ("host-" + host)).exists())
    if not on:
        return
    FLAGS.joinpath(".queue").mkdir(exist_ok=True)
    FLAGS.joinpath(".texts").mkdir(mode=0o700, exist_ok=True)
    tidy()
    limit = max_chars(c)
    # SPEAK_CHAT: which flag switched this chat on (shown in the reader log)
    chat = ("host-" + host) if host and (FLAGS / ("host-" + host)).exists() else sid
    env = dict(os.environ, SPEAK_CHAT=chat)
    with open(HOOK_LOCK, "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        try:
            st = json.loads(STATE.read_text())
        except Exception:
            st = {}
        try:
            epoch = (FLAGS / ".stop-epoch").read_text().strip()
        except OSError:
            epoch = ""
        # replies queue up (FIFO by ticket): speak_wait.py waits for its turn and an idle mic
        for uuid, raw in pending(data.get("transcript_path", ""), st.get(sid)):
            st[sid] = uuid
            text = clean(raw, limit)
            if not text or skip_replaying(sid, text):
                continue
            enqueue(text, epoch, env)
        try:
            tmp = STATE.with_name(STATE.name + f".tmp{os.getpid()}")
            tmp.write_text(json.dumps(st))
            os.replace(tmp, STATE)
        except OSError:
            pass

if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    sys.exit(0)
