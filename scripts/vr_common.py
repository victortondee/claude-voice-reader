"""Shared paths and helpers for the Voice Reader plugin scripts (standard library only)."""
import json
import os
import re
import time
from pathlib import Path

HOME = Path.home()
# All state lives here (flags, queue, logs, the bridge copy, config). Override for tests.
D = Path(os.environ.get("VOICE_READER_DIR") or HOME / ".claude" / "voice-reader")
CONFIG = D / "config.json"
BIN = D / "bin"
EPOCH = D / ".stop-epoch"
QUEUE = D / ".queue"
HEARTBEAT = D / ".page-heartbeat"
CURRENT = D / ".page-current.json"
PAGE_HOLD = D / ".page-hold"
READER_LOG = D / ".reader.log"
# The Claude desktop app's own config (the reader page reaches the bridge through it).
DESKTOP_CFG = Path(os.environ.get("VOICE_READER_DESKTOP_CONFIG")
                   or HOME / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json")
SERVER_NAME = "voice-reader"        # the page calls it as host:voice-reader
SCRIPTS = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPTS.parent
SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,100}$")   # chat ids become file names: nothing else gets through
DEFAULTS = {"voice": "", "rate": 195, "max_chars": 3000, "page": True, "all_chats": False, "page_slug": ""}


def read_json(p):
    try:
        return json.loads(Path(p).read_text())
    except Exception:
        return None


def write_json(p, obj):
    """Atomic write that keeps the file's mode (a 0600 file stays 0600) and follows a symlink."""
    p = Path(os.path.realpath(p))
    try:
        mode = p.stat().st_mode & 0o777
    except OSError:
        mode = 0o600
    tmp = p.with_name(p.name + f".tmp{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as f:
        f.write(json.dumps(obj, indent=2) + "\n")
    os.chmod(tmp, mode)
    os.replace(tmp, p)


def config():
    c = read_json(CONFIG)
    out = dict(DEFAULTS)
    if isinstance(c, dict):
        out.update({k: v for k, v in c.items() if k in DEFAULTS})
    return out


def save_config(**kw):
    D.mkdir(parents=True, exist_ok=True)
    c = read_json(CONFIG)
    c = c if isinstance(c, dict) else {}
    c.update(kw)
    write_json(CONFIG, c)


def chat_flag(session_id="", host_id=""):
    """The flag name for a chat: host-<desktop chat id> (survives compaction) or the session id."""
    host_id = host_id or os.environ.get("CLAUDE_CODE_HOST_SESSION_ID", "")
    session_id = session_id or os.environ.get("CLAUDE_CODE_SESSION_ID", "")
    if host_id and SAFE_ID.match(host_id):
        return "host-" + host_id
    if session_id and SAFE_ID.match(session_id):
        return session_id
    return ""


def new_epoch():
    D.mkdir(parents=True, exist_ok=True)
    EPOCH.write_text(f"{time.time_ns()}-{os.getpid()}")
