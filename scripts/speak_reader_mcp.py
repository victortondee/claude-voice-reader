#!/usr/bin/env python3
"""voice-reader bridge: local MCP server (stdio) for the "Claude Voice Reader" artifact page.

The page reaches it as `host:voice-reader` (`voice_reader.py setup` registers it in the
Claude desktop app's claude_desktop_config.json -> mcpServers -> "voice-reader").

It is a thin bridge. All queue logic stays in speak_wait.py (in the plugin):
  - the waiter whose turn it is (FIFO, mic idle, stop epoch unchanged) writes
    ~/.claude/voice-reader/.page-current.json  {id, text, epoch, chat}
    and keeps a silent placeholder `say` process alive, so a stop key
    (`pkill -x say`) still works as a stop: the waiter then bumps .stop-epoch.
  - this server, on each reader_poll call:
      * touches .page-heartbeat (the hook only hands replies to the page while
        the heartbeat is fresh, ~5 s; otherwise it uses `say` as before)
      * records done/stopped/failed for an item in .page-done.json
      * returns the current stop epoch and the item cleared to play (or null).
reader_poll long-polls (wait up to 3 s) so the page stays under the app's 30
host calls a minute yet reacts at once to a new reply or a stop. Log: .reader.log.
One tool only. No third-party packages. Never writes anything but those files.
"""
import fcntl
import json
import os
import sys
import threading
import time
from pathlib import Path

D = Path(os.environ.get("VOICE_READER_DIR") or Path.home() / ".claude" / "voice-reader")
CURRENT = D / ".page-current.json"
HEARTBEAT = D / ".page-heartbeat"
DONE = D / ".page-done.json"
EPOCH = D / ".stop-epoch"
LOCK = D / ".page.lock"   # shared with speak-wait.py: hand-off decisions are atomic
LOG = D / ".reader.log"
CMD = D / ".page-cmd.json"   # optional remote control: {n, cmd, t} written by a local helper (none ships in v1)
CMD_TTL = 6.0                 # a command older than this is never delivered (a page that reloads skips it)
OUT_LOCK = threading.Lock()

TOOLS = [{
    "name": "reader_poll",
    "title": "Voice Reader poll",
    "description": "Internal to the Claude Voice Reader page; chats should not call it. "
                   "Marks the page as live, reports a finished reply, and returns the next "
                   "reply that is cleared to be spoken (or null) plus the current stop epoch.",
    "inputSchema": {"type": "object", "properties": {
        "speaking_id": {"type": "string", "description": "Id of the reply the page is speaking now."},
        "done_id": {"type": "string", "description": "Id of a reply the page has finished."},
        "status": {"type": "string", "enum": ["done", "stopped", "failed"],
                   "description": "How done_id ended: done, stopped by the viewer, or failed (tts unavailable)."},
        "detail": {"type": "string", "description": "Optional error code for failed."},
        "known_id": {"type": "string", "description": "Last reply id the page has seen."},
        "known_epoch": {"type": "string", "description": "Stop epoch the page knows."},
        "wait": {"type": "number", "description": "Long-poll: seconds (max 3) to wait for a change."},
        "known_cmd": {"type": "string", "description": "Last remote command number the page has acted on."},
    }},
    # Only touches the reader's own state files; marked read-only so the app does not
    # ask the user to confirm every one-second poll.
    "annotations": {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
                    "openWorldHint": False},
}]


def read_json(p):
    try:
        return json.loads(p.read_text())
    except Exception:
        return None


def write_json(p, obj):
    tmp = p.with_name(p.name + f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(obj))
    os.replace(tmp, p)


def epoch():
    try:
        return EPOCH.read_text().strip()
    except OSError:
        return ""


def log(msg):
    try:
        if LOG.exists() and LOG.stat().st_size > 300_000:
            LOG.replace(LOG.with_suffix(".log.old"))
        with open(LOG, "a") as f:
            f.write(f"{time.strftime('%H:%M:%S')} server[{os.getpid()}] {msg}\n")
    except OSError:
        pass


def snapshot(speaking_id, done_id):
    """Under the shared lock: refresh the heartbeat and read the current item."""
    with open(LOCK, "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        write_json(HEARTBEAT, {"t": time.time(), "speaking_id": speaking_id})
        ep = epoch()
        cur = read_json(CURRENT)
    item = None
    if isinstance(cur, dict) and cur.get("id") and cur.get("epoch", "") == ep and cur.get("id") != done_id:
        item = {"id": str(cur["id"]), "text": str(cur.get("text", "")), "queued_at": cur.get("t")}
    return ep, item


def remote_cmd(known):
    """Newest remote command not yet seen by the page (or None)."""
    c = read_json(CMD)
    if not isinstance(c, dict) or not c.get("n") or not c.get("cmd"):
        return None
    if str(c["n"]) == known or time.time() - float(c.get("t") or 0) > CMD_TTL:
        return None
    return {"n": str(c["n"]), "cmd": str(c["cmd"])[:20]}


def poll(args):
    D.mkdir(parents=True, exist_ok=True)
    done_id = str(args.get("done_id") or "")
    speaking_id = str(args.get("speaking_id") or "")
    known_id = str(args.get("known_id") or "")
    known_epoch = args.get("known_epoch")
    known_cmd = args.get("known_cmd")   # sent only by pages that understand "cmd"
    try:
        wait = max(0.0, min(3.0, float(args.get("wait") or 0)))
    except (TypeError, ValueError):
        wait = 0.0
    if done_id:
        status = args.get("status") if args.get("status") in ("done", "stopped", "failed") else "done"
        write_json(DONE, {"id": done_id, "status": status, "detail": str(args.get("detail") or "")[:80],
                          "t": time.time()})
        log(f"done {done_id} {status} {args.get('detail') or ''}")
        wait = 0.0
    deadline = time.time() + wait
    while True:
        ep, item = snapshot(speaking_id, done_id)
        cmd = remote_cmd(str(known_cmd)) if known_cmd is not None else None
        changed = (cmd is not None or (item is not None and item["id"] not in (known_id, speaking_id))
                   or (known_epoch is not None and str(known_epoch) != ep)
                   or (speaking_id and (item is None or item["id"] != speaking_id)))
        if changed or time.time() >= deadline:
            break
        time.sleep(0.25)
    if item and item["id"] != known_id and item["id"] != speaking_id:
        log(f"deliver {item['id']}")
    if speaking_id and wait == 0 and not done_id:
        log(f"claim {speaking_id} (item {'present' if item and item['id'] == speaking_id else 'gone'})")
    out = {"epoch": ep, "item": item, "server_time": time.time()}
    if cmd:
        out["cmd"] = cmd
        log(f"cmd {cmd['n']} {cmd['cmd']}")
    return out


def reply(id_, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": id_}
    if error:
        msg["error"] = error
    else:
        msg["result"] = result
    with OUT_LOCK:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()


def handle(msg):
    method, id_ = msg.get("method"), msg.get("id")
    if id_ is None:
        return  # notification
    if method == "initialize":
        pv = (msg.get("params") or {}).get("protocolVersion") or "2025-06-18"
        reply(id_, {"protocolVersion": pv, "capabilities": {"tools": {}},
                    "serverInfo": {"name": "voice-reader", "version": "0.1.0"}})
    elif method == "ping":
        reply(id_, {})
    elif method == "tools/list":
        reply(id_, {"tools": TOOLS})
    elif method == "tools/call":
        p = msg.get("params") or {}
        if p.get("name") != "reader_poll":
            reply(id_, {"content": [{"type": "text", "text": "Unknown tool"}], "isError": True})
            return
        try:
            out = poll(p.get("arguments") or {})
            reply(id_, {"content": [{"type": "text", "text": json.dumps(out)}], "structuredContent": out})
        except Exception as e:
            reply(id_, {"content": [{"type": "text", "text": f"reader_poll failed: {e}"}], "isError": True})
    elif method in ("resources/list", "prompts/list"):
        reply(id_, {method.split("/")[0]: []})
    else:
        reply(id_, error={"code": -32601, "message": f"Method not found: {method}"})


def main():
    running = []
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        # each request on its own thread: a long-poll never blocks other calls
        th = threading.Thread(target=safe_handle, args=(msg,), daemon=True)
        th.start()
        running.append(th)
        running[:] = [t for t in running if t.is_alive()]
    for th in running:   # input closed: answer what is still open (a long-poll ends within 3 s)
        th.join(timeout=4)


def safe_handle(msg):
    try:
        handle(msg)
    except Exception as e:
        if isinstance(msg, dict) and msg.get("id") is not None:
            reply(msg["id"], error={"code": -32603, "message": str(e)})


if __name__ == "__main__":
    main()
