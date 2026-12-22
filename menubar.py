#!/usr/bin/env python3
"""adhd menu-bar app: a macOS status-bar icon for the Claude Code monitor.

Lives in the menu bar and shows a badge with the number of sessions WAITING on
a permission/approval prompt — the ones that literally need your click. Open the
menu to jump straight to any session's window, or launch the full curses
dashboard (monitor.py) in a terminal.

It reads the same per-session state files as the dashboard and reuses its
session-loading and window-focus logic, so the two always agree.

Run it:   adhd-menu      (after install.py)
   or:    python3 menubar.py

Requires `rumps` (a small PyObjC wrapper):  pip3 install rumps
"""
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time

try:
    import rumps
except ImportError:
    sys.stderr.write(
        "adhd-menu needs the 'rumps' package:\n"
        "    pip3 install rumps\n"
        "(install.py installs it for you.)\n")
    sys.exit(1)

# Reuse the dashboard's data layer: loading + reaping + window focus all live in
# monitor.py. Importing it has no side effects (curses only runs under its own
# __main__), so the menu bar and the terminal dashboard never drift apart.
from monitor import (  # noqa: E402
    load_sessions, focus_session, fmt_age, dashboard_session,
    send_text_to_session, tool_tag)

HERE = os.path.dirname(os.path.abspath(__file__))
MONITOR = os.path.join(HERE, "monitor.py")
# Our own AppleScript applet that owns the notifications (built on first use).
# Living in ~/.adhd keeps the repo free of a binary .app bundle and lets it
# self-heal if deleted. It's what makes a banner click open adhd, not Script
# Editor — see ensure_notifier_app().
ADHD_HOME = os.path.join(os.path.expanduser("~"), ".adhd")
NOTIFIER_APP = os.path.join(ADHD_HOME, "adhd.app")
PENDING = os.path.join(ADHD_HOME, "pending_notify")  # one queued toast payload
# Persisted menu toggles. The app runs under launchd, which ignores your shell
# env — so ADHD_* vars never reach it and an in-memory toggle would reset on
# every restart. Storing the toggles here is the only thing that makes them
# stick across logins / KeepAlive restarts. See load_config()/save_config().
CONFIG_PATH = os.path.join(ADHD_HOME, "config.json")
REFRESH = 1.0  # seconds between badge/menu refreshes
# Menu-bar glyph shown next to the badge. Override with ADHD_MENU_ICON.
ICON = os.environ.get("ADHD_MENU_ICON", "◧")

# This process is an AppKit app (rumps). A fork()+exec() from its main thread —
# which is where the refresh timer and menu actions run — intermittently breaks
# the status item's link to the WindowServer, and the menu-bar icon silently
# vanishes (the recurring "icon is gone" bug; see monitor.live_ttys and commit
# d609fc3). CPython only avoids fork() when the exe is an absolute path AND
# close_fds is False, so every subprocess we launch from the AppKit thread must
# go through _spawn() with one of these absolute paths.
_OSASCRIPT = shutil.which("osascript") or "/usr/bin/osascript"
_OPEN = shutil.which("open") or "/usr/bin/open"


def _spawn(cmd):
    """Run cmd fork-free (posix_spawn), discard output, never raise.

    Requires cmd[0] to be an absolute path (e.g. _OSASCRIPT/_OPEN) so CPython
    takes the posix_spawn branch — see the note above.
    """
    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, close_fds=False)
    except Exception:
        pass
# Notifications on by default; set ADHD_NOTIFY=0 to start with them muted.
NOTIFY_DEFAULT = os.environ.get("ADHD_NOTIFY", "1") != "0"
# Repeat reminders on by default: a session left waiting on a prompt gets pinged
# again every REPEAT_AFTER seconds until you deal with it. Set ADHD_NOTIFY_REPEAT=0
# to start with repeats off; override the interval with ADHD_NOTIFY_REPEAT_SECS.
REPEAT_DEFAULT = os.environ.get("ADHD_NOTIFY_REPEAT", "1") != "0"
try:
    REPEAT_AFTER = max(1.0, float(os.environ.get("ADHD_NOTIFY_REPEAT_SECS", "600")))
except ValueError:
    REPEAT_AFTER = 600.0  # 10 minutes
# Auto-resume: when a session is stuck on a usage/rate limit, submit a short
# prompt to push it forward once the limit clears / the network is back. OFF by
# default — it types into your terminal, so you opt in. ADHD_RESUME_TEXT is what
# gets sent; ADHD_AUTO_RESUME_SECS is the retry cooldown (a still-limited session
# is nudged again after this, not every tick).
RESUME_DEFAULT = os.environ.get("ADHD_AUTO_RESUME", "0") == "1"
RESUME_TEXT = os.environ.get("ADHD_RESUME_TEXT", "continue")
try:
    RESUME_AFTER = max(10.0, float(os.environ.get("ADHD_AUTO_RESUME_SECS", "300")))
except ValueError:
    RESUME_AFTER = 300.0  # 5 minutes
NET_CACHE_SECS = 15.0  # how long a connectivity probe result is trusted
# Colored dot per state, used in the per-session menu rows.
DOT = {"waiting": "🔴", "limit": "🟣", "working": "🟡", "idle": "🟢", "done": "🟢"}
LABEL = {"waiting": "waiting", "limit": "rate-limited", "working": "working",
         "idle": "idle", "done": "idle"}


def _osa_escape(s):
    """Escape a Python string for embedding inside an AppleScript "..." literal."""
    return str(s).replace("\\", "\\\\").replace('"', '\\"')


RC_BADGE = "🌐"

# Claude Code keeps one file per running process here, e.g. 18436.json, with
# the live `bridgeSessionId`: a string while the session is linked to Remote
# Control, null when it is not. It updates on /remote-control connect and
# disconnect without firing any hook, so the menu reads it on every refresh.
CLAUDE_SESSIONS_DIR = os.path.join(os.path.expanduser("~"), ".claude", "sessions")


CLAUDE_PROJECTS_DIR = os.path.join(os.path.expanduser("~"), ".claude", "projects")

# Per-transcript scan state: path -> [offset, last_ts_ms, last_on]. The
# transcript is read once in full, then only the bytes appended since.
_rc_scan = {}
_RC_ON = '"subtype":"bridge_status"'
_RC_OFF = '"content":"Remote Control disconnected'


def _iso_ms(ts):
    """'2026-12-05T19:00:57.393Z' -> epoch ms, or 0."""
    try:
        import datetime
        dt = datetime.datetime.strptime(ts[:23], "%Y-%m-%dT%H:%M:%S.%f")
        return int(dt.replace(tzinfo=datetime.timezone.utc).timestamp() * 1000)
    except Exception:
        return 0


def _last_rc_event(sid):
    """(ts_ms, on) of the newest Remote Control connect/disconnect line in the
    session's transcript, or (0, None) if it has none.

    Connect is the `bridge_status` line ("/remote-control is active"),
    disconnect the informational "Remote Control disconnected — …" line.
    """
    st = _rc_scan.get(sid)
    if st is None:
        import glob
        paths = glob.glob(os.path.join(CLAUDE_PROJECTS_DIR, "*", sid + ".jsonl"))
        if not paths:
            return 0, None
        st = _rc_scan[sid] = [paths[0], 0, 0, None]
    path, off, last_ts, last_on = st
    try:
        with open(path, "rb") as f:
            f.seek(off)
            chunk = f.read()
    except OSError:
        return last_ts, last_on
    cut = chunk.rfind(b"\n") + 1  # keep a half-written last line for next time
    for raw in chunk[:cut].splitlines():
        line = raw.decode("utf-8", "replace")
        on = True if _RC_ON in line else False if _RC_OFF in line else None
        if on is None:
            continue
        try:
            ts = _iso_ms(json.loads(line).get("timestamp", ""))
        except Exception:
            continue
        last_ts, last_on = ts, on
    st[1:] = [off + cut, last_ts, last_on]
    return last_ts, last_on


def rc_session_ids():
    """Session ids that are linked to Remote Control right now.

    `bridgeSessionId` in ~/.claude/sessions/<pid>.json is set while Remote
    Control is linked, but Claude Code does not clear it on disconnect (e.g.
    code 4090). So a session with a bridgeSessionId still counts as off when
    its transcript's newest connect/disconnect line, written after this
    process started, is a disconnect. A resumed session can leave an older
    file from a dead pid with the same sessionId; the newest updatedAt wins.
    """
    newest = {}
    try:
        names = os.listdir(CLAUDE_SESSIONS_DIR)
    except OSError:
        return set()
    for name in names:
        if not name.endswith(".json"):
            continue
        try:
            with open(os.path.join(CLAUDE_SESSIONS_DIR, name)) as f:
                d = json.load(f)
        except Exception:
            continue
        sid = d.get("sessionId")
        if not sid:
            continue
        upd = d.get("updatedAt") or 0
        if sid not in newest or upd >= newest[sid][0]:
            newest[sid] = (upd, bool(d.get("bridgeSessionId")),
                           d.get("startedAt") or 0)
    out = set()
    for sid, (_, linked, started) in newest.items():
        if not linked:
            continue
        ts, on = _last_rc_event(sid)
        if on is False and ts >= started:
            continue
        out.add(sid)
    return out


def _clip(s, n):
    """Trim `s` to at most `n` chars, ending in an ellipsis when shortened."""
    s = str(s)
    return s if len(s) <= n else s[: max(0, n - 1)].rstrip() + "…"


def _session_label(s, rc_badge=False):
    """Build "proj · chat title" for a session, or just "proj" if untitled.

    With rc_badge, a session linked to Remote Control (rc_session_ids sets rc) gets
    🌐 right after the project name: "cc serjou 🌐 · title".
    """
    proj = "%s %s" % (tool_tag(s.get("tool")), s.get("project") or "?")
    if rc_badge and s.get("rc"):
        proj += " " + RC_BADGE
    chat = s.get("title")
    return "%s · %s" % (proj, _clip(chat, 36)) if chat else proj


def _repeat_label():
    """Menu label for the repeat toggle, showing the actual interval."""
    secs = int(REPEAT_AFTER)
    if secs % 60 == 0:
        return "Repeat reminders (%d min)" % (secs // 60)
    return "Repeat reminders (%ds)" % secs


# The applet that owns our banners. On launch it does one of two things:
#   - if a payload is queued (we're posting), it shows that banner, then exits;
#   - otherwise (the user clicked a banner, which relaunches us) it focuses a
#     waiting session via `menubar.py --focus`.
# A macOS notification is owned by whatever app issues `display notification`.
# Routing it through this bundle — instead of a bare `osascript`, which is owned
# by Script Editor — is the whole trick: clicking a banner now opens adhd.
# Fields are joined by US (\x1f) so titles/details can contain anything printable.
APPLET_SRC = r'''on doWork()
	set payload to ""
	try
		set payload to do shell script "f=\"$HOME/.adhd/pending_notify\"; if [ -f \"$f\" ]; then cat \"$f\"; rm -f \"$f\"; fi"
	end try
	if payload is not "" then
		set AppleScript's text item delimiters to (character id 31)
		set parts to text items of payload
		set AppleScript's text item delimiters to ""
		if (count of parts) is greater than or equal to 3 then
			display notification (item 2 of parts) with title (item 1 of parts) sound name (item 3 of parts)
		else
			display notification payload with title "adhd"
		end if
	else
		do shell script "__FOCUS_CMD__"
	end if
end doWork

on run
	try
		doWork()
	end try
	quit me
end run

on reopen
	try
		doWork()
	end try
	quit me
end reopen
'''


def ensure_notifier_app():
    """Build ~/.adhd/adhd.app once and return True if it's available.

    osacompile turns the AppleScript above into a real .app bundle. Because that
    bundle is the process that calls `display notification`, the banner is owned
    by it — so clicking opens adhd (which focuses a waiting session) instead of
    Script Editor. We rebrand it (stable bundle id, agent app, ad-hoc signature)
    so macOS attributes and relaunches it cleanly.
    """
    if os.path.isdir(NOTIFIER_APP):
        return True
    osacompile = shutil.which("osacompile")
    if not osacompile:
        return False
    os.makedirs(ADHD_HOME, exist_ok=True)
    focus_cmd = "%s %s --focus >/dev/null 2>&1 &" % (
        shlex.quote(sys.executable), shlex.quote(os.path.abspath(__file__)))
    src = APPLET_SRC.replace("__FOCUS_CMD__", _osa_escape(focus_cmd))
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(
                "w", suffix=".applescript", delete=False) as f:
            f.write(src)
            tmp = f.name
        ok = subprocess.run(
            [osacompile, "-o", NOTIFIER_APP, tmp],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=False).returncode == 0
    except Exception:
        ok = False
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)
    if not ok:
        return False
    _brand_notifier_app()
    return True


def _brand_notifier_app():
    """Give the applet a stable identity so macOS treats it as 'adhd'.

    A unique bundle id keeps banners from being grouped under Script Editor; the
    agent flag (LSUIElement) keeps it out of the Dock when it launches to post or
    focus; the ad-hoc signature satisfies recent macOS notification gating.
    """
    plist = os.path.join(NOTIFIER_APP, "Contents", "Info.plist")
    pb = "/usr/libexec/PlistBuddy"
    # osacompile applets ship without a CFBundleIdentifier, so `Add` it (Set only
    # edits existing keys). Running Add then Set is robust whether or not the key
    # is already there.
    for cmd in ("Add :CFBundleIdentifier string com.adhd.notifier",
                "Set :CFBundleIdentifier com.adhd.notifier",
                "Set :CFBundleName adhd",
                "Add :LSUIElement bool true"):
        subprocess.run([pb, "-c", cmd, plist],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       close_fds=False)
    # Re-sign ad-hoc *after* editing Info.plist, or the signature is invalidated.
    codesign = shutil.which("codesign") or "/usr/bin/codesign"
    subprocess.run([codesign, "--force", "--sign", "-", NOTIFIER_APP],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   close_fds=False)


def notify(title, message, sound="Glass"):
    """Show a macOS banner that, when clicked, opens adhd (not Script Editor).

    Queues the payload, then launches our applet (hidden, in the background) to
    post it. If the applet can't be built we fall back to a bare `osascript`
    toast — it still delivers; its click just opens Script Editor as before.
    """
    if not ensure_notifier_app():
        _spawn(
            [_OSASCRIPT, "-e",
             'display notification "%s" with title "%s" sound name "%s"' % (
                 _osa_escape(message), _osa_escape(title), sound)])
        return
    try:
        with open(PENDING, "w") as f:
            f.write("\x1f".join((title, message, sound)))
    except OSError:
        return
    # -g: don't steal focus, -j: launch hidden. The applet self-quits (`quit me`)
    # right after posting, so every notify() is a fresh `on run` that re-reads the
    # queued payload. This is load-bearing: a resident instance that stayed alive
    # would only get a `reopen` event, and if it wedged it silently stopped posting
    # (banners just stopped) — the exact failure this quit-on-post design prevents.
    _spawn([_OPEN, "-gj", NOTIFIER_APP])


def open_monitor():
    """Focus the dashboard if it's already open, else launch it. Single-instance.

    The dashboard records a marker (its pid + terminal) while it runs; if that
    window is still alive we just raise it instead of spawning a duplicate.
    Otherwise we start a fresh one — preferring the installed `adhd` command (on
    PATH, so its shell sources the profile), falling back to monitor.py under
    this interpreter.
    """
    existing = dashboard_session()
    if existing:
        focus_session(existing)
        return
    cmd = shutil.which("adhd") or "%s %s" % (sys.executable, MONITOR)
    # `do script` opens a new window and runs the command in it.
    script = (
        'tell application "Terminal"\n'
        '  activate\n'
        '  do script "exec %s"\n'
        'end tell' % cmd.replace('"', '\\"'))
    _spawn([_OSASCRIPT, "-e", script])


_net_cache = {"t": 0.0, "ok": False}


def network_up():
    """Best-effort: is the API reachable right now? Cached for NET_CACHE_SECS.

    A short TCP connect to api.anthropic.com:443. The cache keeps a whole tick of
    limited sessions to a single probe. On any error we report 'down', so
    auto-resume waits for the connection rather than nudging into a dead link.
    """
    now = time.time()
    if now - _net_cache["t"] < NET_CACHE_SECS:
        return _net_cache["ok"]
    ok = False
    try:
        socket.create_connection(("api.anthropic.com", 443), timeout=2).close()
        ok = True
    except OSError:
        ok = False
    _net_cache.update(t=now, ok=ok)
    return ok


def load_config():
    """Read persisted menu toggles. Missing/corrupt file -> {} (use defaults)."""
    try:
        with open(CONFIG_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_config(cfg):
    """Persist menu toggles atomically so they survive restarts/reboots."""
    try:
        os.makedirs(ADHD_HOME, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=ADHD_HOME, suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            json.dump(cfg, f)
        os.replace(tmp, CONFIG_PATH)
    except OSError:
        pass


class AdhdMenuApp(rumps.App):
    def __init__(self):
        # quit_button=None: we render our own Quit so it survives menu rebuilds.
        super().__init__("adhd", title=ICON, quit_button=None)
        # Toggles persist to config.json (env defaults only seed a first run) —
        # without this they'd reset every launchd restart, which is exactly why
        # auto-resume never appeared to work.
        cfg = load_config()
        self.notify_enabled = cfg.get("notify", NOTIFY_DEFAULT)
        # Re-ping sessions left waiting; off makes every prompt a one-shot toast.
        self.repeat_enabled = cfg.get("repeat", REPEAT_DEFAULT)
        # Auto-proceed sessions stuck on a usage/rate limit (types into them).
        self.resume_enabled = cfg.get("auto_resume", RESUME_DEFAULT)
        # Last-seen state per session id, so we can spot transitions worth
        # announcing (turn finished, or newly blocked on a prompt).
        self.prev_state = {}
        # When we last toasted about each session id, so a still-waiting prompt
        # can be nudged again after REPEAT_AFTER. Cleared when it stops waiting.
        self.last_notified = {}
        # Per-session limit bookkeeping for auto-resume: sid -> {last_try, tries}.
        # Present only while a session is in the 'limit' state.
        self.limited = {}
        # Menu items rumps still holds from the last build; see _drop_old_items().
        self.old_items = []
        self.timer = rumps.Timer(self.refresh, REFRESH)
        self.timer.start()
        self.refresh(None)

    def refresh(self, _):
        # The icon *is* self.title, so set a guaranteed floor before doing any
        # fallible work. If load_sessions()/notify/resume/menu-build raises this
        # tick, the icon stays put (just without its badge for one tick) instead
        # of vanishing — the long-standing "icon is gone" failure mode where an
        # exception landed before the title was ever assigned. rumps only redraws
        # after this callback returns, so the floor never visibly flickers.
        self.title = ICON
        try:
            sessions = load_sessions()
            rc_ids = rc_session_ids()
            for s in sessions:
                s["rc"] = s.get("session_id") in rc_ids
            self._maybe_notify(sessions)
            self._maybe_resume(sessions)
            counts = {"waiting": 0, "limit": 0, "working": 0, "idle": 0}
            for s in sessions:
                st = s.get("state", "idle")
                st = "idle" if st == "done" else st
                counts[st] = counts.get(st, 0) + 1

            waiting = counts["waiting"]
            # Badge counts only sessions blocked on YOU (approval prompts). Rate-
            # limited ones are stuck on the clock, not on an action, so they stay
            # out of the badge and just show their own row/dot in the menu.
            badge = "%s %d" % (ICON, waiting) if waiting else ICON
            # Menu-bar text is JUST the icon + waiting count (e.g. "◧ 2"), never
            # the chat title. On a notched Mac the menu bar has little room beside
            # the notch, and a wide title — especially CJK, which renders ~2× wide
            # — overflows it, so macOS hides status items (ours AND neighbouring
            # icons). The per-session chat title still shows in the dropdown rows
            # (proj · title) and the dashboard, where horizontal space is free.
            self.title = badge
            self._drop_old_items()
            self.menu.clear()
            self.menu.update(self._build_menu(sessions, counts))
        except Exception:
            # Never let a transient failure kill the timer or blank the icon; the
            # floor set above stands and the next tick retries from scratch.
            pass

    def _drop_old_items(self):
        """Make rumps forget the menu items of the build before the current one.

        rumps keeps every MenuItem ever given a callback in a class-level dict and
        never removes one, not even in menu.clear(). With a rebuild every second
        this process reached 21 GB in 5.8 days (2026-12-22). The current build's
        items stay until the next refresh, so a click already on its way still
        finds its callback.
        """
        registry = rumps.rumps.NSApp._ns_to_py_and_callback
        for item in self.old_items:
            registry.pop(item, None)
        self.old_items = list(registry)

    def _maybe_notify(self, sessions):
        """Fire on state changes, and re-ping prompts you haven't dealt with.

        Compares each session's current state to what we saw last tick. We seed
        prev_state silently on first sight so we never fire a burst of stale
        notifications on startup. A session that *stays* waiting on a prompt is
        nudged again every REPEAT_AFTER seconds while repeat reminders are on —
        so a toast you didn't act on comes back instead of being missed. Reaped
        sessions are dropped from both maps.
        """
        seen = set()
        now = time.time()
        for s in sessions:
            sid = s.get("session_id")
            seen.add(sid)
            st = "idle" if s.get("state") == "done" else s.get("state", "idle")
            prev = self.prev_state.get(sid)
            self.prev_state[sid] = st
            # A session that's no longer waiting has been dealt with: drop its
            # timer so a fresh prompt later starts the repeat clock over.
            if st != "waiting":
                self.last_notified.pop(sid, None)
            if prev is None or not self.notify_enabled:
                continue
            # Tag the toast title with the agent (cc/cx) so a banner tells you
            # whether it's Claude or Codex that needs you / finished, and with
            # the chat title so the banner says what the session is about, not
            # just where it lives (matches the "proj · title" menu rows).
            proj = _session_label(s)
            detail = s.get("detail") or ""
            if st == "waiting" and prev != "waiting":
                notify("🔴 %s needs you" % proj, detail or "waiting for approval",
                       sound="Funk")
                self.last_notified[sid] = now
            elif st == "limit" and prev != "limit":
                # One-shot: nothing to do but wait for the reset, so no repeat nag.
                notify("🟣 %s rate-limited" % proj,
                       detail or "waiting for usage limit to reset")
            elif st == "idle" and prev == "working":
                notify("✅ %s — done" % proj, detail or "turn finished")
            elif (st == "waiting" and self.repeat_enabled
                  and now - self.last_notified.get(sid, now) >= REPEAT_AFTER):
                notify("🔴 %s still needs you" % proj,
                       detail or "still waiting for approval", sound="Funk")
                self.last_notified[sid] = now
        # Forget sessions that have gone away so a restart re-seeds cleanly.
        for sid in list(self.prev_state):
            if sid not in seen:
                del self.prev_state[sid]
                self.last_notified.pop(sid, None)

    def _maybe_resume(self, sessions):
        """Auto-proceed sessions stuck on a usage/rate limit, when it's safe.

        For each session in the 'limit' state we hold off a cooldown (RESUME_AFTER)
        and confirm the network is reachable — so a limit caused by being offline
        resumes when the connection returns, and a usage cap resumes after it
        resets — then submit RESUME_TEXT into that session to push it forward.
        Sessions we can't target precisely (vscode/unknown) are skipped by the
        injector. The cooldown re-arms after each attempt, so a still-limited
        session is retried later instead of hammered every tick; we toast only the
        first nudge of an episode. Bookkeeping is dropped once it leaves 'limit'.
        """
        seen = set()
        now = time.time()
        for s in sessions:
            if s.get("state") != "limit":
                continue
            sid = s.get("session_id")
            seen.add(sid)
            rec = self.limited.get(sid)
            if rec is None:
                # Just hit the limit: arm the cooldown but don't retry yet — an
                # immediate nudge would only slam back into the same wall.
                self.limited[sid] = {"last_try": now, "tries": 0}
                continue
            if not self.resume_enabled or now - rec["last_try"] < RESUME_AFTER:
                continue
            if not network_up():
                continue  # offline: hold until the connection is back
            rec["last_try"] = now  # re-arm whether or not the nudge lands
            if send_text_to_session(s, RESUME_TEXT):
                rec["tries"] += 1
                if rec["tries"] == 1:
                    notify("↩️ %s %s — resuming" % (
                        tool_tag(s.get("tool")), s.get("project") or "?"),
                           "sent “%s” to clear the limit" % RESUME_TEXT)
        # Drop sessions no longer limited so a fresh limit re-arms from scratch.
        for sid in list(self.limited):
            if sid not in seen:
                del self.limited[sid]

    def _build_menu(self, sessions, counts):
        items = []

        summary = "%d waiting · %d limited · %d working · %d idle" % (
            counts["waiting"], counts.get("limit", 0),
            counts["working"], counts["idle"])
        header = rumps.MenuItem(summary)
        header.set_callback(None)  # disabled (grayed, non-clickable)
        items.append(header)
        items.append(rumps.separator)

        if sessions:
            now = time.time()
            for s in sessions:
                st = s.get("state", "idle")
                dot = DOT.get(st, "⚪️")
                detail = s.get("detail") or LABEL.get(st, st)
                age = fmt_age(now - s.get("updated", now))
                # Tag the folder with the agent (cc/cx) and, when known, the chat
                # title (proj · title) so rows say what each session is about.
                name = _session_label(s, rc_badge=True)
                title = "%s  %s — %s (%s)" % (dot, name, detail, age)
                item = rumps.MenuItem(title, callback=self._make_focus(s))
                items.append(item)
        else:
            none = rumps.MenuItem("No Claude Code sessions reporting")
            none.set_callback(None)
            items.append(none)

        items.append(rumps.separator)
        items.append(rumps.MenuItem(
            "Open adhd monitor…", callback=lambda _: open_monitor()))
        toggle = rumps.MenuItem("Notifications", callback=self._toggle_notify)
        toggle.state = 1 if self.notify_enabled else 0
        items.append(toggle)
        repeat = rumps.MenuItem(_repeat_label(), callback=self._toggle_repeat)
        repeat.state = 1 if self.repeat_enabled else 0
        items.append(repeat)
        resume = rumps.MenuItem(
            "Auto-resume rate-limited", callback=self._toggle_resume)
        resume.state = 1 if self.resume_enabled else 0
        items.append(resume)
        items.append(rumps.separator)
        items.append(rumps.MenuItem("Quit", callback=rumps.quit_application))
        return items

    def _toggle_notify(self, _):
        self.notify_enabled = not self.notify_enabled
        self._save_config()

    def _toggle_repeat(self, _):
        self.repeat_enabled = not self.repeat_enabled
        self._save_config()

    def _toggle_resume(self, _):
        self.resume_enabled = not self.resume_enabled
        self._save_config()

    def _save_config(self):
        save_config({"notify": self.notify_enabled,
                     "repeat": self.repeat_enabled,
                     "auto_resume": self.resume_enabled})

    def _make_focus(self, session):
        """Closure so each session row focuses its own window when clicked."""
        def cb(_):
            focus_session(session)
        return cb


def focus_waiting():
    """Focus the session most in need of attention, then exit.

    Invoked as `menubar.py --focus` by adhd.app when a notification banner is
    clicked. load_sessions() already sorts waiting-first, then most-recent, so
    the first row is the right target — the same one the banner was about in the
    common single-prompt case.
    """
    sessions = load_sessions()
    if sessions:
        focus_session(sessions[0])


def main():
    if "--focus" in sys.argv[1:]:
        focus_waiting()
        return
    AdhdMenuApp().run()


if __name__ == "__main__":
    main()
