#!/usr/bin/env python3
"""voice_reader.py: the Voice Reader plugin's command line.

  voice_reader.py on|off [--all]     read replies aloud in this chat (or every chat with --all)
  voice_reader.py stop               silence the current reply and drop the queue
  voice_reader.py mac|claude         Mac voice only, or Claude's voice when the page is live (all chats)
  voice_reader.py status             is this chat on, is the page live, what is queued
  voice_reader.py test               say one short sentence in the Mac voice
  voice_reader.py setup [--no-desktop-config]
                                     checks, optional mic tool, the page bridge (registered in the
                                     Claude desktop app's config, with a backup)
  voice_reader.py page-path          path of the reader page to publish as an artifact
  voice_reader.py set-page <slug>    remember the user's own published page
  voice_reader.py hold [secs|off]    before republishing the page: replies wait for the new page
  voice_reader.py config [key value] show or set voice, rate, max_chars, page, all_chats
  voice_reader.py doctor [--json]    full health check with clear fixes
  voice_reader.py tidy [--quiet]     safe clean-up (run by the Stop hook every 2 min)
  voice_reader.py uninstall [--purge]
                                     undo setup (desktop config entry, bridge copy); --purge also
                                     deletes ~/.claude/voice-reader (flags, logs, config)

Standard library only. Mac only. Never touches anything outside ~/.claude/voice-reader except the
"voice-reader" entry of claude_desktop_config.json (setup/uninstall, always backed up first).
"""
import filecmp
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from vr_common import (BIN, CONFIG, CURRENT, D, DEFAULTS, DESKTOP_CFG, EPOCH, HEARTBEAT, PAGE_HOLD,  # noqa: E402
                       PLUGIN_ROOT, QUEUE, READER_LOG, SAFE_ID, SCRIPTS, SERVER_NAME, chat_flag, config,
                       new_epoch, read_json, save_config, write_json)

BRIDGE_SRC = SCRIPTS / "speak_reader_mcp.py"
BRIDGE = BIN / "speak_reader_mcp.py"
WAITER = str(SCRIPTS / "speak_wait.py")
MIC = BIN / "mic-in-use"
MIC_SRC = PLUGIN_ROOT / "native" / "mic-in-use.swift"
PAGE = PLUGIN_ROOT / "page" / "index.html"
STUCK_WAITER = 40 * 60   # 10 min queued + the longest reply (max_chars 10000) at the slowest rate
ORPHAN_WAITER = 90
STALE_QUEUE = 10 * 60
ORPHAN_SAY = 60


# ---------------------------------------------------------------- small helpers
def out(*lines):
    print("\n".join(lines))


def fail(msg, code=1):
    print("Voice Reader: " + msg, file=sys.stderr)
    sys.exit(code)


def need_mac():
    if sys.platform != "darwin":
        fail("this plugin works on macOS only (it uses the Mac's `say` voice).")
    if not shutil.which("say"):
        fail("the macOS `say` command is missing, so nothing can be spoken.")


def this_chat():
    c = chat_flag()
    if not c:
        fail("can't tell which chat this is (no CLAUDE_CODE_HOST_SESSION_ID or CLAUDE_CODE_SESSION_ID). "
             "Type \"voice on\" in the chat instead; the plugin's prompt hook knows the chat.")
    return c


def procs():
    r = subprocess.run(["ps", "-axww", "-o", "pid=,ppid=,etime=,command="], capture_output=True, text=True)
    res = []
    for line in r.stdout.splitlines():
        m = re.match(r"\s*(\d+)\s+(\d+)\s+(\S+)\s+(.*)", line)
        if not m:
            continue
        try:
            days, rest = (m[3].split("-", 1) + [""])[:2] if "-" in m[3] else ("0", m[3])
            parts = [int(x) for x in rest.split(":")]
            while len(parts) < 3:
                parts.insert(0, 0)
            age = int(days) * 86400 + parts[0] * 3600 + parts[1] * 60 + parts[2]
            res.append({"pid": int(m[1]), "ppid": int(m[2]), "age": age, "cmd": m[4]})
        except ValueError:
            pass
    return res


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except Exception:
        return True


_W = {WAITER, os.path.join(os.path.dirname(os.path.abspath(__file__)), "speak_wait.py")}
WAITER_PATHS = _W | {w[len("/private"):] for w in _W if w.startswith("/private/")}   # macOS /var = /private/var


def waiters(ps=None):
    """Waiters started from THIS copy of the plugin (exact script path, resolved or not)."""
    return [p for p in (ps or procs()) if any(w in p["cmd"] for w in WAITER_PATHS) and "python" in p["cmd"].lower()]


def silence():
    """Stop the current reply and drop the queue: new epoch, end our `say`, clear queue entries."""
    new_epoch()
    ps = procs()
    mine = {w["pid"] for w in waiters(ps)}
    for p in ps:   # only `say` processes our own waiters started (never anyone else's)
        if p["ppid"] in mine and "say" in [os.path.basename(x) for x in p["cmd"].split()[:2]]:
            try:
                os.kill(p["pid"], signal.SIGTERM)
            except OSError:
                pass
    try:
        for f in QUEUE.iterdir():
            f.unlink()
    except OSError:
        pass


def page_state():
    try:
        age = time.time() - HEARTBEAT.stat().st_mtime
    except OSError:
        return None, "not open"
    hb = read_json(HEARTBEAT) or {}
    sid = str(hb.get("speaking_id") or "")
    if "!v" in sid:
        sid = sid.rpartition("!v")[0]
    if age > 10:
        return age, "not polling (open the reader page and press Start)"
    return age, ("hidden or waiting for a tap" if sid == "~h" else
                 "loaded, waiting for Start" if sid.startswith("~s") else
                 "waiting for the hidden panel" if "~w" in sid else
                 "starting a reply" if sid.endswith(("~n", "~r")) else
                 "paused" if sid.endswith("~p") else
                 "reading" if sid else "listening")


# ---------------------------------------------------------------- on / off / stop / status
def cmd_on(args):
    need_mac()
    D.mkdir(parents=True, exist_ok=True)
    if "--all" in args:
        save_config(all_chats=True)
        return out("Voice on for every chat.")
    c = this_chat()
    (D / c).touch()
    out("Voice on for this chat.")


def cmd_off(args):
    D.mkdir(parents=True, exist_ok=True)
    if "--all" in args:
        save_config(all_chats=False)
        silence()
        return out("Voice off for every chat (chats switched on one by one stay on).")
    c = this_chat()
    try:
        (D / c).unlink()
    except OSError:
        pass
    silence()
    out("Voice off for this chat.")


def cmd_stop(args):
    D.mkdir(parents=True, exist_ok=True)
    silence()
    out("Stopped. Queued replies were dropped; new replies will play.")


def status_lines():
    cfg = config()
    c = chat_flag()
    on = cfg["all_chats"] or (c and (D / c).exists())
    age, page = page_state()
    try:
        q = len([f for f in QUEUE.iterdir() if "." in f.name])
    except OSError:
        q = 0
    chats = [f.name for f in D.iterdir() if f.is_file() and SAFE_ID.match(f.name) and f.name != "bin"] \
        if D.exists() else []
    return [f"This chat: {'on' if on else 'off'}" + (" (all chats on)" if cfg["all_chats"] else "")
            + f" | chats on: {len(chats)} | queued replies: {q}",
            f"Reader page: {page}" + (f" (heartbeat {age:.0f}s ago)" if age is not None and age < 600 else "")
            + (" | page published" if cfg["page_slug"] else " | page not set up (say \"set up my voice reader\")"),
            f"Voice mode: {'Claude voice when the page is live' if cfg['page'] is not False else 'Mac voice only'}"
            + f" | Mac voice: {cfg['voice'] or 'system voice'} at {cfg['rate']} wpm"
            + f" | mic wait: {'on' if MIC.exists() else 'off (optional, see setup)'}"]


def cmd_mac(args):
    save_config(page=False)
    out("Mac voice for all chats: replies skip the reader page. Say \"claude voice\" to switch back.")


def cmd_claude(args):
    save_config(page=True)
    out("Claude voice for all chats while the reader page is open and started (else the Mac voice).")


def cmd_status(args):
    out(*status_lines())


def cmd_test(args):
    need_mac()
    cfg = config()
    cmd = ["say", "-r", str(cfg["rate"])] + (["-v", cfg["voice"]] if cfg["voice"] else []) + ["--", "Voice Reader works."]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        fail("`say` failed: " + (r.stderr.strip() or f"exit {r.returncode}")
             + ". Check the voice name with: say -v '?'")
    out("Spoke a test sentence in the Mac voice.")


# ---------------------------------------------------------------- setup
def build_mic_tool():
    """Optional: a tiny Swift tool that tells whether a microphone is in use (replies wait meanwhile)."""
    if MIC.exists() and MIC.stat().st_mtime >= MIC_SRC.stat().st_mtime:
        return "mic wait: on (already built)"
    if subprocess.run(["xcode-select", "-p"], capture_output=True).returncode != 0:   # no dev tools: no dialog
        return ("mic wait: off (optional). Replies won't pause for dictation or calls. To turn it on, install "
                "Apple's Command Line Tools (xcode-select --install) and run setup again.")
    BIN.mkdir(parents=True, exist_ok=True)
    tries = [["xcrun", "swiftc"], ["swiftc"]]
    xcode = Path("/Applications/Xcode.app/Contents/Developer")
    last = ""
    for base in tries:
        if not shutil.which(base[0]):
            continue
        for env in ([None, dict(os.environ, DEVELOPER_DIR=str(xcode))] if xcode.exists() else [None]):
            try:
                r = subprocess.run(base + ["-O", str(MIC_SRC), "-o", str(MIC)], capture_output=True, text=True,
                                   timeout=300, env=env)
            except (OSError, subprocess.TimeoutExpired) as e:
                last = str(e)
                continue
            if r.returncode == 0 and MIC.exists():
                return "mic wait: on (built the mic-in-use helper)"
            last = (r.stderr or r.stdout).strip().splitlines()[-1:] or [""]
            last = last[0]
    return ("mic wait: off (optional). Replies won't pause for dictation or calls. To turn it on, install "
            "Apple's Command Line Tools (xcode-select --install) and run setup again."
            + (f" [{last[:120]}]" if last else ""))


def bridge_self_test(python, script):
    """Run the bridge against a throwaway folder: initialize + one reader_poll."""
    with tempfile.TemporaryDirectory(prefix="vr-test-") as tmp:
        msgs = (json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n"
                + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                              "params": {"name": "reader_poll", "arguments": {"wait": 0}}}) + "\n")
        try:
            r = subprocess.run([python, str(script)], input=msgs, capture_output=True, text=True, timeout=10,
                               env=dict(os.environ, VOICE_READER_DIR=tmp))
            got = r.stdout
        except subprocess.TimeoutExpired as e:
            got = (e.stdout or b"").decode() if isinstance(e.stdout, bytes) else (e.stdout or "")
        except OSError as e:
            return False, f"could not start it: {e}"
    ok = '"serverInfo"' in got and '"epoch"' in got
    return ok, "" if ok else "no answer to a test poll: " + (got.strip()[:100] or "nothing")


def register_bridge():
    """Copy the bridge to a stable path and add it to claude_desktop_config.json (backup first)."""
    BIN.mkdir(parents=True, exist_ok=True)
    shutil.copy2(BRIDGE_SRC, BRIDGE)
    python = stable_python()
    if not python:
        return False, "can't find a Python 3.8+ to register the bridge with."
    ok, why = bridge_self_test(python, BRIDGE)
    if not ok:
        return False, "the page bridge failed its self-test (" + why + "). Nothing was registered."
    entry = {"command": python, "args": [str(BRIDGE)]}
    cfg = {}
    if DESKTOP_CFG.exists():
        cfg = read_json(DESKTOP_CFG)
        if not isinstance(cfg, dict):
            return False, (f"{DESKTOP_CFG} is not valid JSON, so it was left alone. Fix or remove it, "
                           "then run setup again.")
    servers = cfg.get("mcpServers") if isinstance(cfg.get("mcpServers"), dict) else {}
    if SERVER_NAME in servers and not ours(servers[SERVER_NAME]):
        return False, (f"the Claude desktop app already has a different \"{SERVER_NAME}\" server, so it was "
                       "left alone. Rename or remove that entry, then run setup again.")
    if servers.get(SERVER_NAME) == entry:
        return True, "page bridge: already registered in the Claude desktop app (no change)"
    if DESKTOP_CFG.exists():
        bak = DESKTOP_CFG.with_name(DESKTOP_CFG.name + time.strftime(".bak-voice-reader-%Y%m%d-%H%M%S"))
        shutil.copy2(DESKTOP_CFG, bak)
    else:
        DESKTOP_CFG.parent.mkdir(parents=True, exist_ok=True)
        bak = None
    fresh = read_json(DESKTOP_CFG) if DESKTOP_CFG.exists() else {}   # re-read: keep any change the app just saved
    if not isinstance(fresh, dict):
        return False, f"{DESKTOP_CFG} changed while setup ran and is not valid JSON now; it was left alone."
    fresh.setdefault("mcpServers", {})
    if not isinstance(fresh["mcpServers"], dict):
        return False, "the desktop config's mcpServers is not a JSON object; it was left alone."
    fresh["mcpServers"][SERVER_NAME] = entry
    write_json(DESKTOP_CFG, fresh)
    if ((read_json(DESKTOP_CFG) or {}).get("mcpServers") or {}).get(SERVER_NAME) != entry:
        return False, "the desktop config did not keep the new entry (the app may have rewritten it). Run setup again."
    return True, ("page bridge: registered as \"" + SERVER_NAME + "\" in the Claude desktop app's config"
                  + (f" (backup: {bak.name})" if bak else "") + ". QUIT AND REOPEN the Claude app once to load it.")


def stable_python():
    """A Python 3.8+ path that survives upgrades: Apple's /usr/bin/python3 when its tools are installed."""
    cands = []
    if subprocess.run(["xcode-select", "-p"], capture_output=True).returncode == 0:
        cands.append("/usr/bin/python3")
    cands += ["/opt/homebrew/bin/python3", "/usr/local/bin/python3", sys.executable or ""]
    for py in cands:
        if py and os.access(py, os.X_OK):
            try:
                ok = subprocess.run([py, "-c", "import sys; sys.exit(sys.version_info < (3, 8))"],
                                    capture_output=True, timeout=20).returncode == 0
            except (OSError, subprocess.TimeoutExpired):
                ok = False
            if ok:
                return py
    return ""


def ours(entry):
    args = entry.get("args") if isinstance(entry, dict) else None
    return isinstance(args, list) and bool(args) and str(args[0]).endswith("voice-reader/bin/speak_reader_mcp.py")


def copy_cli():
    """A copy of this command line in ~/.claude/voice-reader/bin, for settings and uninstall from a shell."""
    BIN.mkdir(parents=True, exist_ok=True)
    for f in ("voice_reader.py", "vr_common.py"):
        shutil.copy2(SCRIPTS / f, BIN / f)


def cmd_setup(args):
    need_mac()
    if SCRIPTS == BIN.resolve():
        fail("run setup from the plugin (say \"set up my voice reader\" in a chat), not from this copy.")
    if sys.version_info < (3, 8):
        fail(f"needs Python 3.8 or newer (this is {platform.python_version()}).")
    D.mkdir(parents=True, exist_ok=True)
    if not CONFIG.exists():
        save_config(**{k: v for k, v in DEFAULTS.items() if k != "page_slug"})
    copy_cli()
    lines = ["Voice Reader setup:", f"- state folder: {D}", "- Mac voice: ready (`say`)"]
    if "--no-desktop-config" in args:
        lines.append("- page bridge: skipped (--no-desktop-config). Only the Mac voice will be used.")
    else:
        ok, msg = register_bridge()
        lines.append("- " + msg)
        if not ok:
            out(*lines)
            sys.exit(1)
    lines.append("- " + build_mic_tool())
    lines.append(f"- reader page to publish: {PAGE}")
    out(*lines)


def cmd_page_path(args):
    out(str(PAGE))


def cmd_set_page(args):
    slug = (args[0] if args else "").strip()
    if not re.match(r"^[0-9a-fA-F-]{36}$", slug):
        fail("set-page needs the artifact's slug (a UUID).")
    save_config(page_slug=slug)
    out("Saved: the reader page is artifact " + slug)


def cmd_hold(args):
    D.mkdir(parents=True, exist_ok=True)
    if args and args[0] == "off":
        try:
            PAGE_HOLD.unlink()
        except OSError:
            pass
        return out("Hold off.")
    try:
        secs = max(10, min(600, int(args[0]))) if args else 180
    except ValueError:
        fail("hold takes a number of seconds, or off.")
    write_json(PAGE_HOLD, {"until": int(time.time()) + secs})
    out(f"Replies wait up to {secs}s for the updated page (then the Mac voice reads them).")


def cmd_config(args):
    if not args:
        return out(json.dumps(config(), indent=2))
    if len(args) != 2 or args[0] not in DEFAULTS or args[0] == "page_slug":
        fail("usage: config <voice|rate|max_chars|page|all_chats> <value>")
    k, v = args
    if k in ("rate", "max_chars"):
        try:
            v = int(v)
        except ValueError:
            fail(f"{k} must be a whole number.")
        lo, hi = (90, 360) if k == "rate" else (200, 10000)
        if not lo <= v <= hi:
            fail(f"{k} must be between {lo} and {hi}.")
    elif k in ("page", "all_chats"):
        v = v.lower() in ("1", "true", "on", "yes")
    elif k == "voice":
        v = "" if v.lower() in ("", "default", "system") else v
        if v:
            names = subprocess.run(["say", "-v", "?"], capture_output=True, text=True).stdout
            if not re.search(r"^" + re.escape(v) + r"\s", names, re.M):
                fail(f"no Mac voice called \"{v}\". List them with: say -v '?'")
    save_config(**{k: v})
    out(f"{k} = {json.dumps(v)}")


# ---------------------------------------------------------------- doctor / tidy
def checks(fix=False):
    issues, fixes, notes = [], [], []
    now = time.time()
    if sys.platform != "darwin":
        issues.append("not macOS: this plugin needs a Mac")
    if not shutil.which("say"):
        issues.append("`say` missing")
    if not D.exists():
        notes.append("state folder not created yet: say \"voice on\" in a chat or run setup")
    ps = procs()

    # page bridge
    entry = ((read_json(DESKTOP_CFG) or {}).get("mcpServers") or {}).get(SERVER_NAME) \
        if isinstance(read_json(DESKTOP_CFG), dict) else None
    if not entry:
        notes.append("page bridge not registered (only needed for Claude's voice): run setup")
    else:
        py, script = entry.get("command", ""), (entry.get("args") or [""])[0]
        if not os.access(py, os.X_OK):
            issues.append(f"the bridge's Python ({py}) is gone: run setup again")
        elif not Path(script).exists():
            issues.append("the bridge script is missing: run setup again")
        else:
            if BRIDGE.exists() and not filecmp.cmp(BRIDGE, BRIDGE_SRC, shallow=False):
                issues.append("the bridge copy is older than the plugin: run setup again, then restart the Claude app")
            ok, why = bridge_self_test(py, script)
            if not ok:
                issues.append("the bridge failed its self-test: " + why)
            if not any(str(BRIDGE) in p["cmd"] for p in ps):
                notes.append("the bridge isn't running: quit and reopen the Claude app (needed once after setup)")

    # queue and waiters (safe repairs)
    mine = waiters(ps)
    by_pid = {w["pid"]: w for w in mine}
    qpids = set()
    try:
        qfiles = [f for f in QUEUE.iterdir() if "." in f.name]
    except OSError:
        qfiles = []
    for f in qfiles:
        try:
            pid = int(f.name.split(".", 1)[1])
            age = now - f.stat().st_mtime
        except (ValueError, OSError):
            continue
        qpids.add(pid)
        if not alive(pid) or (pid not in by_pid and age > STALE_QUEUE):
            if fix:
                try:
                    f.unlink()
                    fixes.append(f"removed stale queue entry {f.name}")
                except OSError:
                    pass
            else:
                issues.append(f"stale queue entry {f.name} (tidy removes it)")
    for w in mine:
        why = "stuck" if w["age"] > STUCK_WAITER else "orphaned" if w["age"] > ORPHAN_WAITER and w["pid"] not in qpids else ""
        if why:
            if fix:
                try:
                    os.kill(w["pid"], signal.SIGTERM)   # its handler cleans up
                    fixes.append(f"ended {why} waiter {w['pid']}")
                except OSError:
                    pass
            else:
                issues.append(f"{why} waiter {w['pid']} (tidy ends it)")

    # a page item no live waiter owns
    cur = read_json(CURRENT)
    if isinstance(cur, dict) and cur.get("id"):
        owned = any(len(w["cmd"].split()) > 2 and str(cur["id"]) in w["cmd"].split() for w in mine)
        try:
            cage = now - CURRENT.stat().st_mtime
        except OSError:
            cage = 0
        if not owned and cage > 20:
            if fix:
                try:
                    CURRENT.unlink()
                    fixes.append("removed an orphaned page item")
                except OSError:
                    pass
            else:
                issues.append("orphaned page item (tidy removes it)")

    # Mac volume left lowered for Claude's voice by a waiter that is gone
    rec = read_json(D / ".vol-restore.json")
    if isinstance(rec, dict):
        pid = rec.get("pid")
        if not (isinstance(pid, int) and alive(pid) and now - float(rec.get("t") or 0) < 1500):
            if fix:
                try:
                    o = subprocess.run(["/usr/bin/osascript", "-e", "get volume settings"], capture_output=True,
                                       text=True, timeout=5).stdout
                    m = re.search(r"output volume:(\d+).*output muted:(\w+)", o)
                    if m and m.group(2) == "false" and int(m.group(1)) == rec.get("set") \
                            and isinstance(rec.get("orig"), int):
                        subprocess.run(["/usr/bin/osascript", "-e", f"set volume output volume {int(rec['orig'])}"],
                                       timeout=5)
                        fixes.append(f"put the Mac volume back to {int(rec['orig'])}")
                    (D / ".vol-restore.json").unlink()
                except Exception:
                    pass
            else:
                issues.append("the Mac volume may be left lowered (tidy puts it back)")

    # placeholder `say` of a waiter that died (silent, reads stdin forever): only pids our waiters recorded
    by = {p["pid"]: p for p in ps}
    try:
        recs = list((D / ".placeholders").iterdir())
    except OSError:
        recs = []
    for r in recs:
        p = by.get(int(r.name)) if r.name.isdigit() else None
        if not p or p["cmd"].strip() not in ("say", "/usr/bin/say"):
            if fix:
                try:
                    r.unlink()   # gone (or the pid was reused by something else): forget it
                except OSError:
                    pass
            continue
        if p["ppid"] == 1 and p["age"] > ORPHAN_SAY:
            if fix:
                try:
                    os.kill(p["pid"], signal.SIGTERM)
                    r.unlink()
                    fixes.append(f"ended an orphaned silent say {p['pid']}")
                except OSError:
                    pass
            else:
                issues.append(f"orphaned silent say {p['pid']} (tidy ends it)")

    # reply texts a waiter never picked up
    try:
        for f in (D / ".texts").iterdir():
            if now - f.stat().st_mtime > STALE_QUEUE and fix:
                f.unlink()
    except OSError:
        pass
    return issues, fixes, notes


def log_line(s):
    try:
        lg = D / "tidy.log"
        if lg.exists() and lg.stat().st_size > 200_000:
            lg.replace(lg.with_suffix(".log.old"))
        with open(lg, "a") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + s + "\n")
    except OSError:
        pass


def cmd_tidy(args):
    if not D.exists():
        return
    issues, fixes, notes = checks(fix=True)
    for f in fixes:
        log_line("FIXED " + f)
    if "--quiet" not in args:
        out(*(fixes or ["Nothing to tidy."]))


def cmd_doctor(args):
    issues, fixes, notes = checks(fix=False)
    if "--json" in args:
        return out(json.dumps({"issues": issues, "notes": notes, "status": status_lines()}, indent=1))
    out("Voice Reader doctor", *status_lines(),
        *(["Problems:"] + ["  - " + i for i in issues] if issues else ["Problems: none"]),
        *(["Notes:"] + ["  - " + n for n in notes] if notes else []))


# ---------------------------------------------------------------- uninstall
def cmd_uninstall(args):
    lines = []
    slug = config().get("page_slug")
    if slug:
        lines.append(f"- your reader page is artifact {slug}: delete it if you no longer want it")
    if D.exists():
        silence()
        lines.append("- stopped any reply in progress")
    cfg = read_json(DESKTOP_CFG)
    if isinstance(cfg, dict) and isinstance(cfg.get("mcpServers"), dict) and SERVER_NAME in cfg["mcpServers"] \
            and not ours(cfg["mcpServers"][SERVER_NAME]):
        lines.append(f"- left the desktop config's \"{SERVER_NAME}\" entry alone: it isn't this plugin's")
    elif isinstance(cfg, dict) and SERVER_NAME in (cfg.get("mcpServers") or {}):
        bak = DESKTOP_CFG.with_name(DESKTOP_CFG.name + time.strftime(".bak-voice-reader-%Y%m%d-%H%M%S"))
        shutil.copy2(DESKTOP_CFG, bak)
        del cfg["mcpServers"][SERVER_NAME]
        write_json(DESKTOP_CFG, cfg)
        lines.append(f"- removed the \"{SERVER_NAME}\" entry from the Claude desktop app's config (backup: {bak.name})")
    if "--purge" in args and D.exists():
        shutil.rmtree(D)
        lines.append(f"- deleted {D}")
    elif BIN.exists():
        shutil.rmtree(BIN)
        lines.append(f"- deleted {BIN} (flags, logs and config kept in {D}; use --purge to delete them)")
    baks = sorted(DESKTOP_CFG.parent.glob(DESKTOP_CFG.name + ".bak-voice-reader-*"))
    if baks:
        lines.append(f"- {len(baks)} backup(s) of the desktop config are next to it ({DESKTOP_CFG.parent}), named "
                     f"{DESKTOP_CFG.name}.bak-voice-reader-*; delete them when you no longer need them")
    lines.append("Next: remove the plugin, quit and reopen the Claude app, and delete your reader page artifact "
                 "if you published one.")
    out("Voice Reader uninstall:", *lines)


COMMANDS = {"on": cmd_on, "off": cmd_off, "stop": cmd_stop, "mac": cmd_mac, "claude": cmd_claude, "status": cmd_status, "test": cmd_test,
            "setup": cmd_setup, "page-path": cmd_page_path, "set-page": cmd_set_page, "hold": cmd_hold,
            "config": cmd_config, "doctor": cmd_doctor, "tidy": cmd_tidy, "uninstall": cmd_uninstall}


def main():
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        out(__doc__.strip())
        sys.exit(0 if len(sys.argv) < 2 else 2)
    COMMANDS[sys.argv[1]](sys.argv[2:])


if __name__ == "__main__":
    main()
