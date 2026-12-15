#!/usr/bin/env python3
"""speak_wait: started (detached) by speak_hook.py for each reply.

Replies play one at a time, oldest first (FIFO). A new reply never cuts off the
one being spoken; it waits its turn.
  queue:  ~/.claude/voice-reader/.queue/<ticket>.<pid>  (written by the hook)
  lock:   ~/.claude/voice-reader/.speak.lock            (held while say runs)
  epoch:  ~/.claude/voice-reader/.stop-epoch            (changes on every stop)
A waiter speaks when its ticket is the oldest live one, the mic is idle, and the
stop epoch still matches the one the hook gave it. If its `say` is killed
(a stop key run `pkill -x say`), it changes the epoch, so every queued
reply exits without speaking. Replies sent after a stop play normally.
Gives up silently after 10 minutes. voice_reader.py stop also changes the epoch.

Page mode (Claude's own voice, 2026-12-10): when the "Claude Voice Reader" artifact
page is live (its local MCP server speak-reader wrote .page-heartbeat in the last
5 s) and page mode is on (config.json "page", default on), the reply is handed to the
page via .page-current.json instead of `say`. A silent placeholder `say` (reads
stdin, never gets any text) runs meanwhile, so `pkill -x say` (a stop key)
still stops it: the epoch changes and the page calls t.stop().
Dictation is not a stop: if `say` is killed from outside and a microphone goes busy right after
(the user started dictating), only the reply being heard ends; queued replies wait for the mic
and then play. "voice stop" and the page's Stop still drop the queue. If the page does
not pick the reply up within 8 s, or reports failed, `say` reads it as before.
Usage: speak_wait.py <ticket> <epoch> <text>   (env SPEAK_CHAT = flag name of the chat)
"""
import fcntl, json, os, re, signal, subprocess, sys, time
from pathlib import Path

D = Path(os.environ.get("VOICE_READER_DIR") or Path.home() / ".claude" / "voice-reader")  # state dir (override for tests)
QUEUE = D / ".queue"
LOCK = D / ".speak.lock"
EPOCH = D / ".stop-epoch"
MIC = os.environ.get("VOICE_READER_MIC_TOOL") or str(D / "bin" / "mic-in-use")  # built by setup (optional)
CAP = 600  # seconds
CURRENT = D / ".page-current.json"
HEARTBEAT = D / ".page-heartbeat"
DONE = D / ".page-done.json"
PAGE_LOCK = D / ".page.lock"  # shared with the speak-reader server
LOG = D / ".reader.log"
LIVE = 5       # heartbeat younger than this = page is live
PICKUP = 4     # page must confirm within this (or go stale), else `say` reads it
NOSOUND = 8    # 2026-12-13b: claimed but still no sound after this (page sends ~n, or ~r on its retry): `say` reads it
AWAY = 1.2     # 2026-12-13c: page says "~h" (hidden or waiting for the restore tap) for this long: `say` at once
# 2026-12-14 volume. The page's Volume slider (0-100 %, 100 = the Mac volume as set) rides on its reader_poll
# speaking_id as a "!v<n>" tag (on the ~n/~r/~p/~h polls and once after a slider move); the server stores it in
# .page-heartbeat unchanged. The last value is kept in .volume (also used when no page is open).
#   Mac `say`: the text starts with [[volm <n/100>]] (only say's own loudness changes).
#   Claude's voice (played by the Claude app, which has no volume option): the Mac output volume is set to
#   <n>% of what it was, for that reply only; .vol-restore.json {orig, set, pid} is written first, and the volume
#   is put back when the reply ends however it ends (done, Stop, stop keys, fallback, SIGTERM). Never put back if
#   the user changed the volume meanwhile (it's theirs then). A waiter that died without restoring: the next waiter,
#   and voice_reader.py tidy, put it back. Paused = full volume until resumed.
VOLUME = D / ".volume"
# Dictation != stop. Some setups end `say` when the user starts dictating (e.g. a key that kills `say`
# and starts dictation). A kill followed by a busy mic within DICT_WAIT s counts as dictation: only the
# reply being heard ends, one not heard yet waits for the mic, and every queued reply plays afterwards.
# A kill with the mic staying idle is a stop: the queue is dropped (as before).
DICT_GRACE = D / ".dictation-grace"  # unix time until which replies wait as if the mic were busy
GRACE = 4       # s: dictation takes the mic a moment after the kill; no reply may start in that gap
DICT_WAIT = 1.5
MIN_VOL = 10  # never quieter than this: a stray volume tag can't silence every reply
# 2026-12-14b (1) hidden mid-reply: the page sends "~w<at>" while it waits (up to 10 s) for the panel to come back
# after a chat switch cut the voice; at = character offset (JS, UTF-16) of the cut line. If the page then gives up
# (failed "... at=<n>") or this backstop fires, `say` reads only text from <at> on, not the whole reply again.
HIDEWAIT = 16  # page waits 10 s + 3.5 s for sound after coming back; this is the backstop
# (2) hold for a page update: the page sends "~s<load id>" while loaded but waiting for Start; .page-hold
# {"until": <unix time>} (written by `voice_reader.py hold` before a republish) covers the gap while no page polls.
# During either, a reply waits (silent placeholder `say` running, so the stop keys still drop it) until the page
# is started, up to HOLD_CAP from the start of that hold; then `say` reads it (and later replies don't wait again).
PAGE_HOLD = D / ".page-hold"
HOLD_SINCE = D / ".page-hold-since"
HOLD_CAP = float(os.environ.get("VOICE_READER_HOLD_CAP") or 120)  # override for tests
rest_at = 0  # set by via_page: `say` reads text from this UTF-16 offset
VOLSAVE = D / ".vol-restore.json"
OSA = os.environ.get("VOICE_READER_OSASCRIPT") or "/usr/bin/osascript"  # override for tests



def _config():
    try:
        c = json.loads((D / "config.json").read_text())
        return c if isinstance(c, dict) else {}
    except Exception:
        return {}


CFG = _config()
try:
    RATE = str(max(90, min(360, int(CFG.get("rate") or 195))))  # words per minute for the Mac voice
except (TypeError, ValueError):
    RATE = "195"
VOICE = str(CFG.get("voice") or "").strip()  # empty = the Mac's system voice (System Settings > Spoken Content)
def page_on():
    """Claude voice allowed? "mac voice" sets config "page": false (all chats), "claude voice" sets it back.
    Read on every check, so a switch also applies to replies already queued."""
    return _config().get("page", True) is not False


def log(msg):
    try:
        with open(LOG, "a") as f:
            f.write(f"{time.strftime('%H:%M:%S')} waiter[{os.getpid()}] {msg}\n")
    except OSError:
        pass

child = None
me = None


def epoch():
    try:
        return EPOCH.read_text().strip()
    except OSError:
        return ""


def bump_epoch():
    try:
        EPOCH.write_text(str(time.time_ns()))
    except OSError:
        pass


def mic_busy():
    try:  # right after a dictation kill the mic may not show busy yet
        if time.time() < float(DICT_GRACE.read_text().strip() or 0):
            return True
    except (OSError, ValueError):
        pass
    try:
        return subprocess.run([MIC], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                              timeout=3).returncode == 0
    except Exception:
        return False  # tool missing or stuck: don't block speech


def stop_kind(ticket):
    """After `say` was killed from outside: 'dictation' (a mic goes busy at once) or 'stop' (drop all)."""
    kind, t_end = "stop", time.time() + DICT_WAIT
    while time.time() < t_end:
        if mic_busy():
            kind = "dictation"
            break
        time.sleep(0.25)
    if kind == "dictation":
        try:
            DICT_GRACE.write_text(str(time.time() + GRACE))
        except OSError:
            pass
    log(f"{ticket} {'dictation: queued replies kept' if kind == 'dictation' else 'stopped from outside: queue dropped'}")
    return kind


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except Exception:
        return True


def head():
    """Name of the oldest live queue entry; stale entries are removed."""
    entries = []
    for f in QUEUE.glob("*.*"):
        try:
            t, p = f.name.split(".", 1)
            entries.append((int(t), int(p), f))
        except ValueError:
            continue
    for t, p, f in sorted(entries):
        if alive(p):
            return f.name
        try:
            f.unlink()
        except OSError:
            pass
    return None


def leave():
    if me:
        try:
            me.unlink()
        except OSError:
            pass


def on_term(*_):
    if child and child.poll() is None:
        child.kill()
    try:
        unduck()
    except Exception:
        pass
    clear_current()
    leave()
    os._exit(0)


def read_json(p):
    try:
        return json.loads(p.read_text())
    except Exception:
        return None


def heartbeat_age():
    try:
        return time.time() - HEARTBEAT.stat().st_mtime
    except OSError:
        return 1e9


def page_allowed():
    return chat_listed() and heartbeat_age() < LIVE


def clear_current():
    if me:
        cur = read_json(CURRENT)
        if isinstance(cur, dict) and cur.get("id") == me.name.split(".")[0]:
            try:
                CURRENT.unlink()
            except OSError:
                pass


def placeholder():
    # silent `say`: waits for text on stdin that never comes; EOF -> exits 0 quietly.
    # Its pid is recorded, so `voice_reader.py tidy` only ever ends placeholders this plugin started.
    p = subprocess.Popen(["say"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
    try:
        (D / ".placeholders").mkdir(exist_ok=True)
        (D / ".placeholders" / str(p.pid)).touch()
    except OSError:
        pass
    return p


def split_vol(sid):
    """2026-12-14: '<id>~n!v40' -> ('<id>~n', 40); no volume tag -> (sid, None)."""
    if not isinstance(sid, str):
        return sid, None
    base, sep, v = sid.rpartition("!v")
    if not sep:
        return sid, None
    try:
        return base, max(MIN_VOL, min(100, int(v)))
    except ValueError:
        return base, None


def saved_volume():
    try:
        return max(MIN_VOL, min(100, int(VOLUME.read_text().strip())))
    except Exception:
        return 100


def note_volume(hb):
    """Keep a volume tag seen in the heartbeat; returns it, or None if there is none."""
    v = split_vol(hb.get("speaking_id"))[1] if isinstance(hb, dict) else None
    if v is not None and v != saved_volume():
        try:
            VOLUME.write_text(str(v))
            log(f"volume set to {v}%")
        except OSError:
            pass
    return v


def osa(script):
    try:
        r = subprocess.run([OSA, "-e", script], capture_output=True, text=True, timeout=3)
        return r.stdout.strip() if r.returncode == 0 else None
    except Exception:
        return None


def mac_volume():
    """Mac output volume 0-100, or None (muted, no volume control on this output, or osascript failed)."""
    m = re.search(r"output volume:(\d+).*output muted:(\w+)", osa("get volume settings") or "")
    if not m or m.group(2) == "true":
        return None
    return int(m.group(1))


duck_state = None  # {"orig", "set"} while this waiter holds the Mac volume lowered


def drop_duck():
    global duck_state
    duck_state = None
    rec = read_json(VOLSAVE)
    if isinstance(rec, dict) and rec.get("pid") == os.getpid():
        try:
            VOLSAVE.unlink()
        except OSError:
            pass


def unduck():
    if duck_state is None:
        return
    now = mac_volume()
    if now == duck_state["set"]:
        osa(f"set volume output volume {duck_state['orig']}")
        log(f"mac volume put back to {duck_state['orig']}")
    else:
        log(f"mac volume left at {now} (changed by hand)")
    drop_duck()


def duck(pct):
    """Claude's voice at pct %: Mac output volume = pct % of what it was before this reply."""
    global duck_state
    if pct is None or pct >= 100:
        unduck()
        return
    now = mac_volume()
    if now is None:
        return
    if duck_state is None:
        orig = now
    elif now != duck_state["set"]:  # the user moved the volume himself: leave it to him
        log(f"mac volume changed by hand to {now}: not touched again")
        drop_duck()
        return
    else:
        orig = duck_state["orig"]
    target = round(orig * pct / 100)
    if target == now:
        return
    with open(VOLSAVE.with_name(VOLSAVE.name + f".tmp{os.getpid()}"), "w") as f:  # record first: a crash can be undone
        json.dump({"orig": orig, "set": target, "pid": os.getpid(), "t": time.time()}, f)
    os.replace(VOLSAVE.with_name(VOLSAVE.name + f".tmp{os.getpid()}"), VOLSAVE)
    osa(f"set volume output volume {target}")
    got = mac_volume()
    if got is not None and got != target:
        with open(VOLSAVE, "w") as f:
            json.dump({"orig": orig, "set": got, "pid": os.getpid(), "t": time.time()}, f)
    duck_state = {"orig": orig, "set": got if got is not None else target}
    log(f"mac volume {orig} -> {duck_state['set']} ({pct}%) for Claude's voice")


def recover_volume():
    """A waiter that lowered the Mac volume and died without putting it back: put it back now."""
    rec = read_json(VOLSAVE)
    if not isinstance(rec, dict):
        return
    pid = rec.get("pid")
    if pid == os.getpid() or (isinstance(pid, int) and alive(pid) and time.time() - float(rec.get("t") or 0) < 1500):
        return
    now = mac_volume()
    if now is not None and now == rec.get("set") and isinstance(rec.get("orig"), int):
        osa(f"set volume output volume {rec['orig']}")
        log(f"mac volume put back to {rec['orig']} (left lowered by waiter {pid})")
    try:
        VOLSAVE.unlink()
    except OSError:
        pass


def page_state(hb, ticket):
    """2026-12-13b: the page's speaking_id is '<ticket>' plus '~n' (claimed, no sound yet) or '~p'
    (paused/held). Returns None if the heartbeat is about another reply, else '', 'n' or 'p'.
    2026-12-14: a trailing "!v<volume>" tag is ignored here."""
    sid = split_vol(hb.get("speaking_id"))[0] if isinstance(hb, dict) else None
    if not isinstance(sid, str):
        return None
    base, _, st = sid.partition("~")
    return st if base == ticket else None


def page_away(hb):
    """2026-12-13c: the page sends speaking_id "~h" when it can't take replies (hidden, or waiting for
    the restore tap); a fresh heartbeat like that means `say` should read the reply without waiting."""
    return isinstance(hb, dict) and split_vol(hb.get("speaking_id"))[0] == "~h"


def others_waiting():
    """True if another live reply (any chat) is queued behind this one."""
    for f in QUEUE.glob("*.*"):
        if me and f.name == me.name:
            continue
        try:
            if alive(int(f.name.split(".", 1)[1])):
                return True
        except (ValueError, IndexError):
            continue
    return False


def withdraw_unless_started(ticket):
    """Atomically (vs the server): True if the page confirmed; else withdraw the item."""
    with open(PAGE_LOCK, "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        hb = read_json(HEARTBEAT)
        if page_state(hb, ticket) is not None:
            return True
        clear_current()
        return False


def chat_listed():
    """Every chat with voice on may use the reader page (unless config.json says "page": false)."""
    return bool(os.environ.get("SPEAK_CHAT", "")) and page_on()


def hold_reason():
    """2026-12-14b: (why, key) while replies should wait for the page to be started, else None."""
    if not chat_listed():
        return None
    if heartbeat_age() < LIVE:
        hb = read_json(HEARTBEAT)
        sid = split_vol(hb.get("speaking_id"))[0] if isinstance(hb, dict) else None
        if isinstance(sid, str) and sid.startswith("~s"):
            return "the page is waiting for Start", "s:" + sid
        return None  # a started page is polling
    h = read_json(PAGE_HOLD)
    try:
        until = float(h.get("until")) if isinstance(h, dict) else 0
    except (TypeError, ValueError):
        until = 0
    if until > time.time():
        return "the page is being updated", f"f:{until:.0f}"
    return None


def hold_window(key):
    """Start time of the hold `key` belongs to (one window per page load; the file hold flows into the new
    page's "~s" hold without restarting the clock)."""
    rec = read_json(HOLD_SINCE)
    if isinstance(rec, dict) and isinstance(rec.get("t"), (int, float)):
        k = str(rec.get("key") or "")
        if k == key or (k.startswith("f:") and key.startswith("s:") and time.time() - rec["t"] < HOLD_CAP):
            if k != key:
                try:
                    HOLD_SINCE.write_text(json.dumps({"key": key, "t": rec["t"]}))
                except OSError:
                    pass
            return rec["t"]
    t = time.time()
    try:
        HOLD_SINCE.write_text(json.dumps({"key": key, "t": t}))
    except OSError:
        pass
    return t


def hold_for_page(ticket, my_epoch, start):
    """'go' (no hold or the page is back), 'say' (held HOLD_CAP and the page isn't started) or 'stop'."""
    global child
    r = hold_reason()
    if r is None:
        if HOLD_SINCE.exists():
            try:
                HOLD_SINCE.unlink()
            except OSError:
                pass
        return "go"
    why, key = r
    t0 = hold_window(key)
    if time.time() - t0 >= HOLD_CAP:
        log(f"{ticket} {why}, held {HOLD_CAP:.0f}s already: say")
        return "say"
    log(f"{ticket} holding: {why} (up to {HOLD_CAP - (time.time() - t0):.0f}s more)")
    child = placeholder()
    try:
        while True:
            time.sleep(0.3)
            rc = child.poll()
            if rc is not None:
                if rc < 0:  # stopped from outside: drop this and every queued reply; dictation: wait, play later
                    log(f"{ticket} stop key while held")
                    if epoch() == my_epoch and stop_kind(ticket) == "dictation":
                        return "again"
                    bump_epoch()
                    return "stop"
                child = placeholder()
            if epoch() != my_epoch or time.time() - start > CAP:
                log(f"{ticket} dropped while held (epoch changed or 10 min cap)")
                return "stop"
            r = hold_reason()
            if r is None:
                log(f"{ticket} page started: hand it over")
                try:
                    HOLD_SINCE.unlink()
                except OSError:
                    pass
                return "go"
            if r[1] != key:
                why, key = r
                t0 = hold_window(key)
            if time.time() - t0 >= HOLD_CAP:
                log(f"{ticket} held {HOLD_CAP:.0f}s, page not started: say")
                return "say"
    finally:
        if child.poll() is None:
            try:
                child.stdin.close()
                child.wait(timeout=2)
            except Exception:
                child.kill()
        child = None


def rest_of(text, at):
    """text from the page's UTF-16 offset `at` on (the whole text if that leaves nothing)."""
    if not at or at <= 0:
        return text
    rest = text.encode("utf-16-le")[2 * at:].decode("utf-16-le", "ignore").strip()
    return rest or text


def via_page(ticket, my_epoch, text):
    """Hand the reply to the page. Returns 'fallback' if `say` should read it instead."""
    global child, rest_at
    rest_at = 0
    with open(PAGE_LOCK, "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        tmp = CURRENT.with_name(CURRENT.name + f".tmp{os.getpid()}")
        tmp.write_text(json.dumps({"id": ticket, "text": text, "epoch": my_epoch, "t": time.time(),
                                   "chat": os.environ.get("SPEAK_CHAT", "")}))
        os.replace(tmp, CURRENT)
    log(f"{ticket} handed to page ({len(text)} chars)")
    child = placeholder()
    t0, started, result = time.time(), False, "done"
    last_st = None  # page state at the last check ("n"/"r" = claimed, no sound yet)
    nosound_since, nosound_st, away_only = None, None, True
    wait_since, last_at = None, 0  # 2026-12-14b: page waiting for the hidden panel ("~w<at>")
    vol, applied = saved_volume(), 100
    try:
        while True:
            time.sleep(0.15)
            tag = note_volume(read_json(HEARTBEAT))
            if tag is not None:
                vol = tag
            d = read_json(DONE)
            if isinstance(d, dict) and d.get("id") == ticket:
                st = d.get("status")
                log(f"{ticket} page reports {st} {d.get('detail') or ''}")
                if st == "stopped":
                    bump_epoch()
                elif st == "failed":  # page heard nothing (tts off/unavailable): say reads it
                    result = "fallback"
                    m = re.search(r"\bat=(\d+)", str(d.get("detail") or ""))
                    if m:  # 2026-12-14b: part was heard in Claude's voice: `say` reads only the rest
                        rest_at = int(m.group(1))
                break
            rc = child.poll()
            if rc is not None:
                if rc < 0:  # killed the placeholder: stop page (+ drop queue unless dictation)
                    log(f"{ticket} stop key")
                    clear_current()  # the page stops at once (item gone), before we work out why
                    try:
                        unduck()
                    except Exception:
                        pass
                    if epoch() != my_epoch or stop_kind(ticket) != "dictation":
                        bump_epoch()
                    elif not started or last_st in ("n", "r"):  # not heard yet: play it after the dictation
                        log(f"{ticket} not heard yet: Mac voice reads it once the mic is idle")
                        result = "fallback"  # (the page never takes the same id twice, so not via the page)
                    break
                child = placeholder()  # exited on its own (unexpected): keep stop keys working
            if epoch() != my_epoch:  # voice_reader.py stop
                log(f"{ticket} epoch changed")
                break
            if not started:
                hb = read_json(HEARTBEAT)
                if page_state(hb, ticket) is not None:
                    started = True
                    log(f"{ticket} page confirmed")
                else:
                    # every heartbeat since the hand-off said "~h": no page will take it, don't make the user wait
                    away_only = away_only and page_away(hb) and heartbeat_age() < LIVE
                    early = away_only and time.time() - t0 >= AWAY
                    if early or heartbeat_age() > PICKUP or time.time() - t0 > PICKUP:
                        if withdraw_unless_started(ticket):
                            started = True
                            log(f"{ticket} page confirmed (late)")
                        else:
                            if early:
                                log(f"{ticket} page is hidden or waiting for a tap: say")
                            else:
                                log(f"{ticket} page did not confirm in {PICKUP}s (heartbeat {heartbeat_age():.1f}s old): say")
                            if not early and hold_reason():  # 2026-12-14b: the page is reloading: wait for it
                                log(f"{ticket} the page is reloading: hold instead")
                                result = "hold"
                                break
                            result = "fallback"
                            break
            if started:
                st = page_state(read_json(HEARTBEAT), ticket)
                last_st = st
                if st in ("n", "r"):  # claimed, no sound yet (r = page's own retry): the page hands it back; this is the backstop
                    if st != nosound_st:
                        nosound_since, nosound_st = time.time(), st
                    if time.time() - nosound_since > NOSOUND:
                        log(f"{ticket} page claimed it but no sound after {NOSOUND}s: say")
                        clear_current()  # the page sees it gone and stops trying
                        result = "fallback"
                        break
                else:
                    nosound_since = nosound_st = None
                if isinstance(st, str) and st[:1] == "w":  # 2026-12-14b: panel hidden mid-reply, page waits for it
                    if st[1:].isdigit():
                        last_at = int(st[1:])
                    if wait_since is None:
                        wait_since = time.time()
                    if time.time() - wait_since > HIDEWAIT:
                        log(f"{ticket} page waited {HIDEWAIT}s for the hidden panel: say reads the rest")
                        clear_current()
                        rest_at, result = last_at, "fallback"
                        break
                else:
                    wait_since = None
                want = 100 if st == "p" else vol  # paused: full volume until it plays again
                if want != applied:
                    duck(want)
                    applied = want
                if st == "p" and others_waiting():  # a pause holds only this reply: a newer one plays
                    log(f"{ticket} paused and a newer reply waits: ending this one")
                    clear_current()
                    t1 = time.time()
                    while time.time() - t1 < 4:  # let the page let go first, so the next reply is picked up
                        d = read_json(DONE)
                        if isinstance(d, dict) and d.get("id") == ticket:
                            log(f"{ticket} page reports {d.get('status')} {d.get('detail') or ''}")
                            break
                        time.sleep(0.15)
                    break
            if started and heartbeat_age() > 10:  # page vanished mid-reply (closed/frozen): say reads it (2026-12-13:
                log(f"{ticket} page went quiet while reading: say")  # silence was worse than a double)
                if wait_since is not None:
                    rest_at = last_at
                result = "fallback"
                break
            if time.time() - t0 > CAP:
                break
    finally:
        try:
            unduck()
        except Exception:
            pass
        clear_current()
        if child.poll() is None:
            try:
                child.stdin.close()  # EOF: placeholder exits silently with 0
                child.wait(timeout=2)
            except Exception:
                child.kill()
        child = None
    return result


def main():
    global child, me
    if len(sys.argv) < 4:
        return
    ticket, my_epoch, text = sys.argv[1], sys.argv[2], " ".join(sys.argv[3:]).strip()
    if len(sys.argv) == 5 and sys.argv[3] == "@":  # text in a private file (kept out of `ps`)
        tf = Path(sys.argv[4])
        try:
            text = tf.read_text(encoding="utf-8").strip() if tf.parent == D / ".texts" else ""
        except OSError:
            text = ""
        try:
            tf.unlink()
        except OSError:
            pass
    me = QUEUE / f"{ticket}.{os.getpid()}"
    signal.signal(signal.SIGTERM, on_term)
    if not text:
        return
    start = time.time()
    mic_logged = False
    log(f"{ticket} queued ({os.environ.get('SPEAK_CHAT', '?')})")
    try:
        recover_volume()
    except Exception:
        pass
    time.sleep(0.3)  # let the hook write our queue entry
    while True:
        if time.time() - start > CAP or epoch() != my_epoch:
            log(f"{ticket} dropped (epoch changed or 10 min cap)")
            return
        if head() != me.name:
            time.sleep(0.3)
            continue
        if mic_busy():
            if not mic_logged:
                log(f"{ticket} waiting: mic in use")
                mic_logged = True
            time.sleep(0.5)
            continue
        time.sleep(0.7)  # mic idle: settle, then recheck
        if mic_busy():
            continue
        with open(LOCK, "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            if epoch() != my_epoch:
                return
            fallback = again = False
            for _ in range(5):  # 2026-12-14b: hold while the page is being updated / waits for Start
                h = "go"
                try:
                    h = hold_for_page(ticket, my_epoch, start)
                except Exception as e:
                    log(f"{ticket} hold error {e!r}")
                if h == "stop":
                    return
                if h == "again":  # dictation while held (nothing heard yet): wait for the mic, keep our turn
                    again = True
                    break
                if h == "say":
                    fallback = True
                    break
                if not page_allowed():
                    break
                try:
                    r = via_page(ticket, my_epoch, text)
                    if epoch() != my_epoch:
                        return
                    if r == "hold":
                        continue
                    if r != "fallback":
                        return
                except Exception as e:
                    log(f"{ticket} page path error {e!r}")
                    if epoch() != my_epoch:
                        return
                fallback = True
                break
            if again:
                continue
            if fallback:
                # 2026-12-13: the page gave it back (voice never started / failed / hidden): Mac say
                # reads it, but still never over dictation or a call.
                waited = False
                while mic_busy():
                    if not waited:
                        log(f"{ticket} fallback waiting: mic in use")
                        waited = True
                    time.sleep(0.5)
                    if epoch() != my_epoch or time.time() - start > CAP:
                        log(f"{ticket} dropped (epoch changed or 10 min cap)")
                        return
                log(f"{ticket} say (page fallback)")
            else:
                log(f"{ticket} say (chat {os.environ.get('SPEAK_CHAT', '?')}, heartbeat {heartbeat_age():.0f}s old)")
            v = saved_volume()
            if v < 100:  # 2026-12-14: say's own volume, relative to the Mac volume
                log(f"{ticket} say volume {v}%")
            said = rest_of(text, rest_at)
            if said != text:  # 2026-12-14b: the start was heard in Claude's voice
                log(f"{ticket} say reads the rest from char {rest_at} ({len(said)} of {len(text)} chars)")
            spoken = f"[[volm {v / 100:.2f}]] {said}" if v < 100 else said
            tf = D / ".texts" / f"{ticket}.say"   # say reads a private file: the text stays out of `ps`
            try:
                (D / ".texts").mkdir(mode=0o700, exist_ok=True)
                fd = os.open(tf, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(spoken)
                src = ["-f", str(tf)]
            except OSError:
                src = ["--", spoken]   # "--": text is never an option
            cmd = ["say", "-r", RATE] + (["-v", VOICE] if VOICE else []) + src
            child = subprocess.Popen(cmd, stdin=subprocess.DEVNULL,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:  # never block the queue for ever: ~3x the expected reading time
                rc = child.wait(timeout=60 + len(said) * 60 / (5 * int(RATE)) * 3)
            except subprocess.TimeoutExpired:
                child.kill()
                rc = child.wait()
                log(f"{ticket} say ran too long, ended")
            log(f"{ticket} say finished rc={rc}")
            try:
                tf.unlink()
            except OSError:
                pass
            if rc < 0 and epoch() == my_epoch and stop_kind(ticket) != "dictation":  # stopped: drop the queue
                bump_epoch()
        return


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
    finally:
        leave()
