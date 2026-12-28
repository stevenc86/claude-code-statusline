#!/usr/bin/env python3
"""Claude Code statusline.

Layout (lines printed top → bottom):
    L1  🤖 model v · 🚀 fast · ⚡ effort 💭 · ⎇ branch · 🔀 #PR ✓ · 🧠 ctx · 📊 cache ❄HH:MM · ⏱ session · ⌛ last
    L2  💰 block/wk/mo · 💬 session · 🔥 burn →wk · ✎ session edits · ✓ todos · 🔧 tools · 🌐 bg · 🎨 style · 📝 last skill
    L3  👥 N · ├ agent A · ├ agent B · └ agent C       (only if agents > 0)
    ──  gradient divider ◆
    L4  5h    ████████  ##%  (reset countdown)
    L5  7d    ███       ##%  (reset countdown)
    L6+ Fable ██        ##%  (per-model weekly sub-limits, only when OMC reports them)

Performance:
- Rendering reads four JSON files (the transcript/git cache — keyed per session —
  the account-wide cost cache, the plan-usage cache, and settings.json) and is
  ~20 ms warm. The caches are refreshed by detached subprocesses, so the render
  path never blocks.
- The transcript and git index are re-scanned only when their mtime changes.
- ccusage re-reads every transcript on disk, so costs refresh on their own
  10-minute clock, in a separate worker running at background priority.
- Refreshes are single-flight: spawning a refresh worker is gated by an on-disk
  lock, so an active session can never pile up redundant refresh subprocesses.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# concurrent.futures / tempfile / timedelta are imported lazily inside the
# refresh path only; keeping them off the hot render path saves ~7 ms/render.

__version__ = "1.7.0"

# ---------- visual config ----------
BAR_WIDTH = 30
FILL_CHAR = "#"
RESET = "\033[0m"
DIM = "\033[2m"
BOLD = "\033[1m"
RED = "\033[38;2;255;100;100m"
GREEN = "\033[38;2;190;227;176m"

# Spring Garden macaron palette (gradient anchors: low→mid→high)
GREEN_RGB = (190, 227, 176)  # matcha #BEE3B0
AMBER_RGB = (251, 229, 166)  # lemon #FBE5A6
RED_RGB = (248, 180, 200)    # blossom #F8B4C8

# Warning thresholds
CTX_WARN_PCT = 80
BURN_PROJECTION_WARN_HRS = 24
BAR_DANGER_PCT = 90

# ---------- paths / TTL ----------
CLAUDE_DIR = Path(os.environ.get("CLAUDE_CONFIG_DIR") or (Path.home() / ".claude"))
USAGE_CACHE = CLAUDE_DIR / "plugins" / "oh-my-claudecode" / ".usage-cache-anthropic.json"
OMC_HUD = CLAUDE_DIR / "hud" / "omc-hud.mjs"
LOCAL_CACHE = CLAUDE_DIR / ".statusline-cache.json"
REFRESH_LOCK = CLAUDE_DIR / ".statusline-refresh.lock"
USAGE_LOCK = CLAUDE_DIR / ".statusline-usage.lock"
COST_CACHE = CLAUDE_DIR / ".statusline-cost-cache.json"
COST_LOCK = CLAUDE_DIR / ".statusline-cost.lock"
CACHE_STALE_SECS = 60
# Floor between two transcript/git refreshes of one session: a streaming session
# changes its transcript on every redraw.
SESSION_REFRESH_MIN_SECS = 5
# Every ccusage call re-reads all transcripts on disk — tens of CPU-seconds once
# ~/.claude/projects reaches several GB — so costs are recomputed this rarely.
COST_STALE_SECS = 10 * 60
# Generous because the calls run at background priority and yield to real work:
# 8 GB of transcripts took 102 s on a busy 12-core Mac. Stays below COST_STALE_SECS.
CCUSAGE_TIMEOUT = 480
TASKPOLICY = "/usr/sbin/taskpolicy"  # macOS only
BG_LOOKBACK_SECS = 30 * 60  # how far back to count bg Bash tool_uses
# A sub-agent with no result/notification after this long is assumed dead (e.g. the
# session was killed mid-run), so it can't haunt the agent line forever.
AGENT_LOOKBACK_SECS = 2 * 60 * 60
SCOPED_LABEL_MAX = 6  # per-model quota bar labels ("Fable") are truncated to this
# Lock TTLs: a lock older than this is treated as abandoned (worker died) and
# reclaimed. REFRESH must exceed the git timeouts (11 s in total) and COST the
# ccusage timeout, so a healthy worker is never pre-empted; USAGE only debounces
# the node HUD spawn.
REFRESH_LOCK_TTL = 45
COST_LOCK_TTL = CCUSAGE_TIMEOUT + 30
USAGE_LOCK_TTL = 15
# Account-wide ccusage fields, kept in COST_CACHE and shared by all sessions.
# Transcript / git fields live per session under "sessions" in LOCAL_CACHE. Two
# files because two workers write them, and neither may overwrite the other.
ACCOUNT_KEYS = ("block_cost", "burn", "monthly_cost", "plan_week_cost", "plan_week_reset")
SESSION_CACHE_TTL = 24 * 60 * 60  # drop a session's entry after a day without refresh
SESSION_CACHE_MAX = 30            # and keep at most this many session entries

# Tree characters for agent display
TREE_BRANCH = "├"
TREE_LAST = "└"


# ---------- helpers: color / format ----------
def _mix(a, b, t):
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


def rgb_at(pct):
    pct = max(0.0, min(100.0, pct))
    if pct < 50:
        return _mix(GREEN_RGB, AMBER_RGB, pct / 50)
    return _mix(AMBER_RGB, RED_RGB, (pct - 50) / 50)


def ansi(r, g, b):
    return f"\033[38;2;{r};{g};{b}m"


# Macaron text accents (Spring Garden family) — color status fields by meaning.
# Adjacent fields use different hues so a line reads with rhythm, not blur.
MATCHA = ansi(190, 227, 176)   # green  — identity / additions / done
MINT = ansi(153, 230, 201)     # teal   — "higher is better" gauges (cache)
LEMON = ansi(251, 229, 166)    # yellow — money / cost / pending
PEACH = ansi(255, 199, 154)    # orange — heat / energy (effort, burn)
BLOSSOM = ansi(248, 180, 200)  # pink   — creative / warm (style)
LAVENDER = ansi(201, 182, 228) # purple — system / meta / time
SKY = ansi(167, 211, 240)      # blue   — navigation / info counts


def render_bar(pct, width=BAR_WIDTH):
    fill = max(0, min(width, int(round(pct * width / 100))))
    parts = []
    for i in range(width):
        if i < fill:
            pos = (i / max(width - 1, 1)) * 100
            r, g, b = rgb_at(pos)
            parts.append(f"{ansi(r, g, b)}{FILL_CHAR}")
        else:
            parts.append(" ")
    parts.append(RESET)
    return "".join(parts)


def color_pct(pct):
    p = int(round(pct))
    if pct >= 100:
        r, g, b = 255, 0, 0
    else:
        r, g, b = rgb_at(pct)
    style = BOLD if pct >= BAR_DANGER_PCT else ""
    return f"{style}{ansi(r, g, b)}{p}%{RESET}"


def fmt_remaining(seconds):
    seconds = max(0, int(seconds))
    mins = seconds // 60
    if mins < 60:
        return f"{mins}m"
    hours = mins // 60
    if hours < 24:
        return f"{hours}h{mins % 60:02d}m"
    return f"{hours // 24}d{hours % 24:02d}h"


def fmt_duration_short(seconds):
    """Short duration: 45s / 2m / 1h32m."""
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    mins = seconds // 60
    if mins < 60:
        return f"{mins}m"
    return f"{mins // 60}h{mins % 60:02d}m"


def fmt_tokens(n):
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.0f}k"
    return str(n)


def parse_iso(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def seconds_until(ts):
    """Seconds from now until `ts`, clamped at 0. Accepts an ISO 8601 string
    (OMC plan cache) or a Unix epoch in seconds (stdin `rate_limits.resets_at`,
    which Claude Code derives from the `anthropic-ratelimit-unified-*-reset`
    headers)."""
    if not ts:
        return 0
    try:
        target = datetime.fromtimestamp(ts, timezone.utc) if isinstance(ts, (int, float)) else parse_iso(ts)
        return max(0, int((target - datetime.now(timezone.utc)).total_seconds()))
    except Exception:
        return 0


def to_epoch(iso_ts):
    if not iso_ts:
        return None
    try:
        return parse_iso(iso_ts).timestamp()
    except Exception:
        return None


def extract_cwd(data):
    """Resolve the working dir from statusline input, tolerating a null workspace."""
    ws = data.get("workspace")
    if not isinstance(ws, dict):
        ws = {}
    return data.get("cwd") or ws.get("current_dir", "") or ""


# ---------- effort ----------
def get_effort(data=None):
    """Reasoning effort level. Prefer the live, per-session value Claude Code
    passes on stdin (`effort.level`) — it reflects mid-session changes that the
    global settings.json `effortLevel` wouldn't. Settings is the fallback for
    builds that don't send the field."""
    if isinstance(data, dict):
        eff = data.get("effort")
        if isinstance(eff, dict) and eff.get("level"):
            return str(eff["level"])
    try:
        with open(CLAUDE_DIR / "settings.json") as f:
            return str(json.load(f).get("effortLevel", "-"))
    except Exception:
        return "-"


# ---------- single-pass transcript scanner ----------
_CMD_RE = re.compile(
    r"<command-(?:name|message)>([a-zA-Z][a-zA-Z0-9_:.\-]{1,40})</command-(?:name|message)>"
)
_TASK_DONE_RE = re.compile(r"<task-id>([a-zA-Z0-9]+)</task-id>")
_NOTIF_TOOL_RE = re.compile(r"<tool-use-id>([A-Za-z0-9_\-]+)</tool-use-id>")

# Sub-agent tool name: "Task" in older Claude Code builds, "Agent" in current ones.
AGENT_TOOLS = ("Task", "Agent")
# Entry types that are real conversation turns. Current builds also log debug
# records (`api-request-blob`, `api-request-shape`, ...) that replay earlier
# messages — scanning those would double-count tool calls and bg starts.
_TURN_TYPES = ("user", "assistant", "system")


def _is_async_launch(tool_use_result):
    """True when an Agent tool_result only acknowledges a *background* launch
    ("Async agent launched ..."): the agent is still running, and its completion
    arrives later as a <task-notification>."""
    return isinstance(tool_use_result, dict) and (
        tool_use_result.get("isAsync") is True
        or tool_use_result.get("status") == "async_launched"
    )


def _collect_notifications(line, notified_tool_ids, attributed_task_ids, unattributed_task_ids):
    """Harvest background-task completions from a raw transcript line.

    A <task-notification> block (bg Bash exit, async agent stop) can be carried
    by a user message with *string* content, a queued-command attachment, or a
    queue-operation record — so the raw line is scanned, not a parsed field.
    Current builds tag each block with the originating <tool-use-id>, which pins
    the completion to the exact tool_use; blocks without one (older builds) only
    yield a <task-id>, kept for the legacy count-based bg estimate."""
    for chunk in line.split("<task-notification>")[1:]:
        chunk = chunk.split("</task-notification>", 1)[0]
        tool_ids = _NOTIF_TOOL_RE.findall(chunk)
        task_ids = _TASK_DONE_RE.findall(chunk)
        if tool_ids:
            notified_tool_ids.update(tool_ids)
            attributed_task_ids.update(task_ids)
        else:
            unattributed_task_ids.update(task_ids)


def scan_transcript(transcript_path):
    """One file pass; returns all derived metrics.

    Empty/missing path returns sane defaults so callers don't crash.
    """
    out = {
        "last_slash": "-",
        "agents_running": 0,
        "agent_details": [],            # list of {name, start_unix}
        "session_start_unix": None,
        "last_user_unix": None,
        "last_assistant_end_unix": None,
        "last_latency_secs": None,
        "tool_count": 0,
        "cache_hit_pct": None,
        "todos_pending": 0,
        "todos_total": 0,
        "bg_count": 0,
    }
    if not transcript_path or not os.path.exists(transcript_path):
        return out

    task_started: dict[str, dict] = {}   # tool_use_id -> {name, start_unix}
    task_finished: set[str] = set()
    todos_created = 0
    todos_closed = 0
    cache_read_total = 0
    cache_create_total = 0
    input_token_total = 0
    bg_completed_in_msgs: set[str] = set()   # task-ids with no tool-use-id (legacy)
    attributed_task_ids: set[str] = set()    # task-ids pinned to a tool-use-id
    notified_tool_ids: set[str] = set()      # tool_use ids whose bg task stopped
    bg_recent: list = []                     # tool_use ids of recent bg Bash starts
    now_unix = time.time()

    try:
        with open(transcript_path, encoding="utf-8", errors="ignore") as f:
            for line in f:
                # Cheap rejection — skip lines that can't contain anything we want
                if ('"role"' not in line
                        and '"type"' not in line
                        and 'command-' not in line):
                    continue
                if "<task-notification>" in line:
                    _collect_notifications(line, notified_tool_ids,
                                           attributed_task_ids, bg_completed_in_msgs)
                try:
                    entry = json.loads(line)
                except Exception:
                    continue
                if not isinstance(entry, dict):
                    continue

                ts_unix = to_epoch(entry.get("timestamp"))
                if ts_unix and out["session_start_unix"] is None:
                    out["session_start_unix"] = ts_unix

                etype = entry.get("type")
                if etype not in _TURN_TYPES:
                    continue
                msg = entry.get("message") if isinstance(entry.get("message"), dict) else {}
                role = msg.get("role")
                content = msg.get("content") if isinstance(msg, dict) else None

                # Track conversational turn timing
                if etype == "user" and ts_unix:
                    out["last_user_unix"] = ts_unix
                if etype == "assistant" and ts_unix:
                    out["last_assistant_end_unix"] = ts_unix

                # Slash command (only from user text blocks; avoid bash strings)
                if etype == "user" and isinstance(content, list):
                    for c in content:
                        if isinstance(c, dict) and c.get("type") == "text":
                            for m in _CMD_RE.findall(c.get("text", "")):
                                out["last_slash"] = m

                # Aggregate usage (from assistant entries with .message.usage)
                usage = msg.get("usage") if isinstance(msg, dict) else None
                if isinstance(usage, dict):
                    cache_read_total += int(usage.get("cache_read_input_tokens", 0) or 0)
                    cache_create_total += int(usage.get("cache_creation_input_tokens", 0) or 0)
                    input_token_total += int(usage.get("input_tokens", 0) or 0)

                # Tool calls + agent detection + bg detection
                if isinstance(content, list):
                    for c in content:
                        if not isinstance(c, dict):
                            continue
                        ctype = c.get("type")
                        if ctype == "tool_use":
                            out["tool_count"] += 1
                            name = c.get("name")
                            tid = c.get("id")
                            inp = c.get("input") if isinstance(c.get("input"), dict) else {}

                            if name in AGENT_TOOLS and tid:
                                sub = (inp.get("name") or inp.get("subagent_type")
                                       or inp.get("description") or "agent")
                                task_started[tid] = {
                                    "name": str(sub)[:14],
                                    "start_unix": ts_unix or now_unix,
                                }
                            elif name == "TaskCreate":
                                todos_created += 1
                            elif name == "TaskUpdate":
                                status = inp.get("status")
                                if status in ("completed", "deleted"):
                                    todos_closed += 1
                            elif name == "Bash" and inp.get("run_in_background"):
                                if ts_unix and (now_unix - ts_unix) <= BG_LOOKBACK_SECS:
                                    bg_recent.append(tid)
                        elif ctype == "tool_result":
                            tid = c.get("tool_use_id")
                            # A background launch's result is only an ack — that
                            # agent stays running until its <task-notification>.
                            if (tid and tid in task_started
                                    and not _is_async_launch(entry.get("toolUseResult"))):
                                task_finished.add(tid)
                            # Look for <task-id>X</task-id> patterns in result text
                            txt = c.get("content")
                            if isinstance(txt, str):
                                for m in _TASK_DONE_RE.findall(txt):
                                    bg_completed_in_msgs.add(m)
                            elif isinstance(txt, list):
                                for it in txt:
                                    if isinstance(it, dict) and isinstance(it.get("text"), str):
                                        for m in _TASK_DONE_RE.findall(it["text"]):
                                            bg_completed_in_msgs.add(m)

                # System messages may contain task-notifications too
                if etype == "system" and isinstance(content, list):
                    for c in content:
                        if isinstance(c, dict) and isinstance(c.get("text"), str):
                            for m in _TASK_DONE_RE.findall(c["text"]):
                                bg_completed_in_msgs.add(m)
    except Exception:
        pass

    # Agent breakdown — only those with neither a result nor a stop notification,
    # and not so old that they must have died with an earlier process.
    running = []
    for tid, info in task_started.items():
        if tid in task_finished or tid in notified_tool_ids:
            continue
        if now_unix - info["start_unix"] > AGENT_LOOKBACK_SECS:
            continue
        running.append(info)
    out["agents_running"] = len(running)
    out["agent_details"] = running

    # Last response latency
    if out["last_user_unix"] and out["last_assistant_end_unix"]:
        diff = out["last_assistant_end_unix"] - out["last_user_unix"]
        if diff > 0:
            out["last_latency_secs"] = int(diff)

    # Cache hit rate over the whole session
    denom = cache_read_total + cache_create_total + input_token_total
    if denom > 0:
        out["cache_hit_pct"] = round(cache_read_total / denom * 100, 1)

    # Todos
    out["todos_total"] = todos_created
    out["todos_pending"] = max(0, todos_created - todos_closed)

    # bg count: recent bg Bash starts whose own tool-use-id hasn't been notified as
    # stopped, minus any completions older builds reported without a tool-use-id.
    bg_running = sum(1 for tid in bg_recent if tid not in notified_tool_ids)
    legacy_done = len(bg_completed_in_msgs - attributed_task_ids)
    out["bg_count"] = max(0, bg_running - legacy_done)
    return out


# ---------- git ----------
def get_git_status(cwd):
    """Branch + ahead/behind + uncommitted line diff. Empty dict on failure."""
    info = {"branch": None, "ahead": 0, "behind": 0, "added": 0, "removed": 0}
    if not cwd:
        return info
    try:
        head = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, timeout=3,
        )
        if head.returncode != 0:
            return info
        info["branch"] = head.stdout.strip()

        # Ahead/behind vs upstream
        ab = subprocess.run(
            ["git", "-C", cwd, "rev-list", "--left-right", "--count", "@{u}...HEAD"],
            capture_output=True, text=True, timeout=3,
        )
        if ab.returncode == 0:
            parts = ab.stdout.strip().split()
            if len(parts) == 2:
                info["behind"] = int(parts[0])
                info["ahead"] = int(parts[1])

        # Uncommitted line diff (vs HEAD; includes staged + unstaged but not untracked)
        ns = subprocess.run(
            ["git", "-C", cwd, "diff", "HEAD", "--numstat"],
            capture_output=True, text=True, timeout=5,
        )
        if ns.returncode == 0:
            for ln in ns.stdout.splitlines():
                cols = ln.split("\t")
                if len(cols) >= 2:
                    a, r = cols[0], cols[1]
                    if a.isdigit():
                        info["added"] += int(a)
                    if r.isdigit():
                        info["removed"] += int(r)
    except Exception:
        pass
    return info


def git_index_mtime(cwd):
    try:
        return os.path.getmtime(os.path.join(cwd, ".git", "index"))
    except Exception:
        return None


def transcript_mtime(path):
    try:
        return os.path.getmtime(path) if path else None
    except Exception:
        return None


# ---------- Anthropic plan-usage cache (maintained by OMC HUD) ----------
def _read_scoped_buckets(raw):
    """Per-model weekly buckets from the OMC cache's `scopedWeeklyBuckets`.

    OMC builds this from the usage API's `limits[]` (`kind: "weekly_scoped"`) for
    model families it doesn't special-case — today that's "Fable". Each entry is
    {id, label, percent, resetsAt, isActive}. Malformed entries are skipped.
    Returns [{"label", "pct", "reset"}]."""
    out = []
    if not isinstance(raw, list):
        return out
    for b in raw:
        if not isinstance(b, dict):
            continue
        try:
            pct = float(b.get("percent"))
        except (TypeError, ValueError):
            continue
        label = str(b.get("label") or b.get("id") or "").strip()
        if not label:
            continue
        out.append({"label": label[:SCOPED_LABEL_MAX], "pct": pct, "reset": b.get("resetsAt")})
    return out


def get_plan_usage():
    info = {
        "five_pct": None, "five_reset": None,
        "wk_pct": None, "wk_reset": None,
        # Per-model weekly sub-limits. Only the OMC usage cache carries these —
        # the statusline stdin's rate_limits exposes five_hour/seven_day only.
        "sonnet_pct": None, "sonnet_reset": None,
        "opus_pct": None, "opus_reset": None,
        "scoped": [],          # generic per-model buckets, e.g. Fable
        "cache_age": None,
    }
    try:
        cache = json.loads(USAGE_CACHE.read_text())
        data = cache.get("data") or {}
        info["five_pct"] = data.get("fiveHourPercent")
        info["five_reset"] = data.get("fiveHourResetsAt")
        info["wk_pct"] = data.get("weeklyPercent")
        info["wk_reset"] = data.get("weeklyResetsAt")
        info["sonnet_pct"] = data.get("sonnetWeeklyPercent")
        info["sonnet_reset"] = data.get("sonnetWeeklyResetsAt")
        info["opus_pct"] = data.get("opusWeeklyPercent")
        info["opus_reset"] = data.get("opusWeeklyResetsAt")
        info["scoped"] = _read_scoped_buckets(data.get("scopedWeeklyBuckets"))
        ts_ms = cache.get("timestamp")
        if ts_ms:
            info["cache_age"] = (time.time() * 1000 - ts_ms) / 1000
    except Exception:
        pass
    return info


def read_rate_limits(data):
    """Live 5h/7d plan quota from Claude Code's statusline input (`rate_limits`),
    shaped like get_plan_usage() output: pct 0-100, reset as a Unix epoch (secs).

    When present this drives the 5h/7d bars in real time (preferred over the OMC
    cache). It exposes `five_hour`/`seven_day` only — no per-model breakdown — so
    the Sonnet bar still comes from the OMC cache. Optional (only emitted on
    plans/builds with unified rate-limit headers); returns None when absent, and
    the OMC cache stays the fallback for 5h/7d."""
    rl = data.get("rate_limits")
    if not isinstance(rl, dict):
        return None

    def window(key):
        w = rl.get(key)
        if not isinstance(w, dict):
            return (None, None)
        pct = w.get("used_percentage")
        try:
            pct = float(pct) if pct is not None else None
        except (TypeError, ValueError):
            pct = None
        return (pct, w.get("resets_at"))

    five_pct, five_reset = window("five_hour")
    wk_pct, wk_reset = window("seven_day")
    if five_pct is None and wk_pct is None:
        return None
    return {"five_pct": five_pct, "five_reset": five_reset,
            "wk_pct": wk_pct, "wk_reset": wk_reset}


def refresh_usage_cache_async(input_json):
    if not OMC_HUD.exists():
        return
    try:
        p = subprocess.Popen(
            ["node", str(OMC_HUD)],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        if p.stdin:
            p.stdin.write(json.dumps(input_json).encode())
            p.stdin.close()
    except Exception:
        pass


# ---------- local cache ----------
def read_local_cache(path=LOCAL_CACHE):
    try:
        cache = json.loads(path.read_text())
    except Exception:
        return {}
    return cache if isinstance(cache, dict) else {}


def session_key(data):
    """This session's slot in the local cache: the stdin `session_id`, falling
    back to the transcript path, then a shared slot if both are absent."""
    if not isinstance(data, dict):
        return "_default"
    return str(data.get("session_id") or data.get("transcript_path") or "_default")


def session_view(cache, data):
    """Flatten the caches for one session.

    `cache` is LOCAL_CACHE overlaid with COST_CACHE: account-wide ccusage fields
    at the top level and every session's transcript / git fields under
    `sessions[<session_key>]`, so
    concurrent sessions no longer overwrite each other's tx_* numbers (and no
    longer thrash refreshes by fighting over one transcript_mtime). A legacy
    flat cache (pre-1.6) yields only its account fields, so another session's
    transcript data can't leak in; the next refresh rewrites it."""
    if not isinstance(cache, dict):
        return {}
    view = {k: cache[k] for k in ACCOUNT_KEYS if k in cache}
    sessions = cache.get("sessions")
    entry = sessions.get(session_key(data)) if isinstance(sessions, dict) else None
    if isinstance(entry, dict):
        view.update(entry)
    return view


def _prune_sessions(sessions, now):
    """Drop session entries idle longer than SESSION_CACHE_TTL, then keep only
    the SESSION_CACHE_MAX most recently refreshed."""
    live = {k: v for k, v in sessions.items()
            if isinstance(v, dict)
            and isinstance(v.get("timestamp"), (int, float))
            and now - v["timestamp"] <= SESSION_CACHE_TTL}
    if len(live) > SESSION_CACHE_MAX:
        newest = sorted(live, key=lambda k: live[k]["timestamp"], reverse=True)
        live = {k: live[k] for k in newest[:SESSION_CACHE_MAX]}
    return live


def write_local_cache_atomic(data, path=LOCAL_CACHE):
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        prefix=".statusline-cache.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except Exception:
            pass


# ---------- spawn locks (single-flight refresh) ----------
def try_acquire_lock(lock_path, ttl):
    """Atomically claim the right to spawn a background worker.

    Returns True if the caller may spawn. Uses an exclusive-create lock file; a
    lock older than *ttl* seconds is treated as abandoned (its worker died) and
    reclaimed. Fails open only when the lock directory itself is unusable, so a
    broken lock can never permanently disable refreshes.
    """
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        return True
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        os.close(fd)
        return True
    except FileExistsError:
        try:
            age = time.time() - os.path.getmtime(lock_path)
        except Exception:
            return False
        if age < ttl:
            return False
        # Stale lock: bump its mtime so concurrent renders still back off, then
        # let this caller reclaim it.
        try:
            os.utime(lock_path, None)
        except Exception:
            return False
        return True
    except Exception:
        return False


def release_lock(lock_path):
    try:
        os.unlink(lock_path)
    except Exception:
        pass


# ---------- ccusage callers (refresh only) ----------
def _run_ccusage(*args):
    """Run `ccusage <args> --json` and return the parsed output.

    `ccusage` is a node launcher around a native binary. Killing only the launcher
    on timeout would leave the binary running as an orphan at full CPU, so each
    call gets its own process group and the whole group is killed."""
    import signal
    p = subprocess.Popen(
        ["ccusage", *args, "--json"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, start_new_session=True,
    )
    try:
        out, _ = p.communicate(timeout=CCUSAGE_TIMEOUT)
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, signal.SIGKILL)
        p.communicate()
        raise
    return json.loads(out)


def _ccusage_blocks():
    blocks = _run_ccusage("blocks", "--active").get("blocks") or []
    if not blocks:
        return {"block_cost": None, "burn": None}
    b = blocks[0]
    burn = b.get("burnRate") or {}
    return {
        "block_cost": float(b.get("costUSD", 0)),
        "burn": float(burn.get("costPerHour", 0)),
    }


def _ccusage_monthly():
    period = datetime.now(timezone.utc).strftime("%Y-%m")
    months = _run_ccusage("monthly").get("monthly") or []
    for e in months:
        if e.get("period") == period:
            return {"monthly_cost": float(e.get("totalCost", 0))}
    # Timezone boundary or format drift: fall back to the most recent month
    # rather than reporting $0.
    if months:
        latest = max(months, key=lambda e: e.get("period", ""))
        return {"monthly_cost": float(latest.get("totalCost", 0))}
    return {"monthly_cost": 0.0}


def _ccusage_plan_week(reset_iso):
    from datetime import timedelta
    if not reset_iso:
        return {"plan_week_cost": 0.0, "plan_week_reset": None}
    reset_at = parse_iso(reset_iso)
    period_start = reset_at - timedelta(days=7)
    since = period_start.strftime("%Y%m%d")
    entries = _run_ccusage("daily", "--since", since).get("daily") or []
    total = sum(float(e.get("totalCost", 0)) for e in entries)
    return {"plan_week_cost": total, "plan_week_reset": reset_iso}


# ---------- refresh workers ----------
def refresh_cost_cache():
    """Parallel: 3 ccusage calls. Atomic write to COST_CACHE.

    A call that fails keeps its previous value. `attempted_at` is stamped either
    way, so a failing ccusage is retried on the normal clock, not in a loop.
    """
    from concurrent.futures import ThreadPoolExecutor
    try:
        prev = read_local_cache(COST_CACHE)
        if not needs_cost_refresh(prev):
            return  # another worker finished between the render's check and our spawn
        reset_iso = get_plan_usage().get("wk_reset")
        calls = (_ccusage_blocks, _ccusage_monthly, lambda: _ccusage_plan_week(reset_iso))
        output = {k: prev[k] for k in ACCOUNT_KEYS if k in prev}
        with ThreadPoolExecutor(max_workers=len(calls)) as ex:
            for fut in [ex.submit(fn) for fn in calls]:
                try:
                    output.update(fut.result())
                except Exception:
                    continue
        output["attempted_at"] = time.time()
        write_local_cache_atomic(output, COST_CACHE)
    except Exception:
        pass
    finally:
        release_lock(COST_LOCK)


def refresh_local_cache(input_json):
    """Parallel: transcript scan + git status. Atomic write to LOCAL_CACHE.

    The results belong to the session that spawned this worker and go under
    `sessions[session_key(input_json)]` (see session_view). Other sessions'
    entries are kept, minus any pruned as idle.

    Context is no longer fetched here — it comes live from the statusline input's
    `context_window` field on every render (see read_context_window), which is
    per-session, matches /context, and is correct on the 1M beta.

    Always releases REFRESH_LOCK on exit so the next mtime change can refresh.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed
    try:
        prev = read_local_cache()
        transcript = input_json.get("transcript_path", "")
        cwd = extract_cwd(input_json)

        tasks = {
            "transcript": lambda: scan_transcript(transcript),
            "git": lambda: get_git_status(cwd),
        }

        session_fields = {}
        with ThreadPoolExecutor(max_workers=len(tasks)) as ex:
            futs = {ex.submit(fn): name for name, fn in tasks.items()}
            for fut in as_completed(futs):
                tag = futs[fut]
                try:
                    res = fut.result()
                except Exception:
                    continue
                if tag == "transcript":
                    # Namespace transcript fields under tx_ for cache clarity
                    for k, v in res.items():
                        session_fields[f"tx_{k}"] = v
                else:
                    for k, v in res.items():
                        session_fields[f"git_{k}"] = v

        now = time.time()
        prev_sessions = prev.get("sessions") if isinstance(prev.get("sessions"), dict) else {}
        key = session_key(input_json)
        prev_entry = prev_sessions.get(key)
        # Start from this session's last entry so a task that failed this round
        # keeps its previous values instead of blanking the field.
        entry = dict(prev_entry) if isinstance(prev_entry, dict) else {}
        entry.update(session_fields)
        entry["timestamp"] = now
        entry["transcript_mtime"] = transcript_mtime(transcript)
        entry["git_index_mtime"] = git_index_mtime(cwd) if cwd else None
        sessions = _prune_sessions(prev_sessions, now)
        sessions[key] = entry

        # Rebuilt from scratch (not dict(prev)) so legacy top-level keys (costs
        # before 1.7, flat tx_*/git_*/ctx_* before 1.6) don't linger forever.
        write_local_cache_atomic({"sessions": sessions})
    except Exception:
        pass
    finally:
        release_lock(REFRESH_LOCK)


def refresh_cost_cache_async():
    """Spawn the detached cost worker. Returns True if the spawn started.

    It runs at background priority, which its ccusage children inherit, so it
    yields the CPU to whatever the user is actually doing."""
    background = [TASKPOLICY, "-b"] if os.path.exists(TASKPOLICY) else ["nice", "-n", "19"]
    try:
        subprocess.Popen(
            [*background, sys.executable or "python3", os.path.abspath(__file__),
             "--refresh-costs"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        return True
    except Exception:
        return False


def refresh_local_cache_async(input_json):
    """Spawn the detached refresh worker. Returns True if the spawn started."""
    try:
        p = subprocess.Popen(
            [sys.executable or "python3", os.path.abspath(__file__), "--refresh"],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        if p.stdin:
            p.stdin.write(json.dumps(input_json).encode())
            p.stdin.close()
        return True
    except Exception:
        return False


# ---------- render ----------
SEP = f" {DIM}·{RESET} "


def read_context_window(data):
    """Live, per-session context usage straight from Claude Code's statusline
    input (the `context_window` object it passes on stdin every render).

    This is exactly what `/context` shows: input-side tokens of the most recent
    response over the model's *real* limit (200k, or 1M on the extended-context
    beta) — so it is correct on 1M sessions and never bleeds across sessions the
    way the shared cache does. `ccusage` can't see either fact.

    Returns (tokens, pct, size); any field is None when absent or pre-first
    response (`context_window`/`current_usage` are null until the first API call
    and right after /compact).
    """
    cw = data.get("context_window")
    if not isinstance(cw, dict):
        return (None, None, None)
    try:
        tokens = int(cw["total_input_tokens"]) if cw.get("total_input_tokens") is not None else None
    except (TypeError, ValueError):
        tokens = None
    try:
        pct = float(cw["used_percentage"]) if cw.get("used_percentage") is not None else None
    except (TypeError, ValueError):
        pct = None
    size = cw.get("context_window_size")
    return (tokens, pct, size)


def _fmt_ctx_field(ctx_tokens, ctx_pct):
    if ctx_tokens is not None and ctx_pct is not None:
        body = f"{fmt_tokens(ctx_tokens)} ({int(round(ctx_pct))}%)"
    elif ctx_pct is not None:
        body = f"{int(round(ctx_pct))}%"
    else:
        return "🧠 -"
    if ctx_pct is not None and ctx_pct >= CTX_WARN_PCT:
        return f"{RED}⚠ 🧠 {body}{RESET}"
    if ctx_pct is None:
        return f"🧠 {body}"
    return f"{ansi(*rgb_at(ctx_pct))}🧠 {body}{RESET}"


def read_prompt_cache(data):
    """Live prompt-cache health for this session from stdin `prompt_cache`
    (present after the first API response; absent on older builds → None).

    `hit_ratio` is the same cache_read / (read + creation + uncached input) ratio
    the transcript scan estimates, but exact and per-session. `warm` and
    `expires_at` are computed by Claude Code at render time; `misses` counts
    requests whose cached prefix shrank without a compaction explaining it."""
    pc = data.get("prompt_cache")
    if not isinstance(pc, dict):
        return None
    try:
        hit_pct = float(pc["hit_ratio"]) * 100 if pc.get("hit_ratio") is not None else None
    except (TypeError, ValueError):
        hit_pct = None
    expires_at = pc.get("expires_at")
    if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
        expires_at = None
    try:
        misses = int(pc.get("misses") or 0)
    except (TypeError, ValueError):
        misses = 0
    return {"hit_pct": hit_pct, "warm": pc.get("warm") is True, "expires_at": expires_at,
            "observed": pc.get("caching_observed") is True, "misses": misses}


def fmt_clock(epoch):
    """Local wall-clock HH:MM for a Unix epoch; '' if unparseable."""
    try:
        return datetime.fromtimestamp(epoch).strftime("%H:%M")
    except Exception:
        return ""


def _fmt_cache_field(tx_hit_pct, pc):
    """📊 cache hit rate, plus when the cached prefix goes cold.

    The live stdin `prompt_cache` wins over the transcript-derived estimate. The
    expiry is shown as a wall-clock time (❄15:42 = "goes cold at 15:42") rather
    than a countdown: the statusline only re-renders on events, so a countdown
    would sit frozen while you're idle — exactly when you need to know whether
    the next message will pay for a full cache rebuild."""
    hit = pc["hit_pct"] if pc and pc["hit_pct"] is not None else tx_hit_pct
    if hit is None:
        return None
    parts = [f"{MINT}📊 {int(round(hit))}% cache{RESET}"]
    if pc and pc["observed"]:
        if pc["warm"] and pc["expires_at"]:
            clock = fmt_clock(pc["expires_at"])
            if clock:
                parts.append(f"{DIM}❄{clock}{RESET}")
        elif not pc["warm"]:
            parts.append(f"{SKY}❄ cold{RESET}")
    if pc and pc["misses"] > 0:
        parts.append(f"{PEACH}✗{pc['misses']}{RESET}")
    return " ".join(parts)


_PR_STATE = {
    "approved": (MATCHA, "✓"),
    "changes_requested": (PEACH, "✗"),
    "pending": (LEMON, "…"),
    "draft": (DIM, "draft"),
}


def _fmt_pr_field(data):
    """🔀 open PR / MR for the current branch, from stdin `pr` (mirrors Claude
    Code's footer badge): `#42` for GitHub, `!42` for a GitLab MR, plus a
    review-state mark. None when there's no PR."""
    pr = data.get("pr")
    if not isinstance(pr, dict):
        return None
    try:
        number = int(pr.get("number"))
    except (TypeError, ValueError):
        return None
    prefix = "!" if pr.get("kind") == "mr" else "#"
    out = f"{LAVENDER}🔀 {prefix}{number}{RESET}"
    state = _PR_STATE.get(pr.get("review_state"))
    if state:
        out += f" {state[0]}{state[1]}{RESET}"
    return out


def _fmt_git_field(cache):
    branch = cache.get("git_branch")
    if not branch:
        return None
    added = cache.get("git_added", 0) or 0
    removed = cache.get("git_removed", 0) or 0
    ahead = cache.get("git_ahead", 0) or 0
    behind = cache.get("git_behind", 0) or 0
    parts = [f"⎇ {branch}"]
    if added or removed:
        parts.append(f"+{added} -{removed}")
    if ahead:
        parts.append(f"↑{ahead}")
    if behind:
        parts.append(f"↓{behind}")
    return " ".join(parts)


def _fmt_burn_field(burn, wk_pct, plan_week_cost):
    if burn is None:
        return f"{PEACH}🔥 $-/h{RESET}"
    burn_str = f"{PEACH}🔥 ${burn:.2f}/h{RESET}"
    # Burn-rate projection: how many hours until weekly quota is full
    if (
        wk_pct is not None and burn and burn > 0
        and plan_week_cost is not None and plan_week_cost > 0
        and 0 < wk_pct < 100
    ):
        plan_total = plan_week_cost / (wk_pct / 100)
        remaining_budget = plan_total - plan_week_cost
        hrs_to_full = remaining_budget / burn
        # Only show projection when it's meaningful (< 7 days)
        if 0 < hrs_to_full < 7 * 24:
            tag = fmt_remaining(int(hrs_to_full * 3600))
            if hrs_to_full < BURN_PROJECTION_WARN_HRS:
                burn_str += f" {RED}→wk {tag}{RESET}"
            else:
                burn_str += f" {DIM}→wk {tag}{RESET}"
    return burn_str


def _fmt_bar(label, pct, reset):
    """One quota bar line: label · gradient bar · colored % · reset countdown.
    `label` is expected pre-padded so multiple bars align."""
    pct = pct if pct is not None else 0.0
    remain = seconds_until(reset)
    return (f"{GREEN}{label}{RESET}  {render_bar(pct)}  {color_pct(pct)}  "
            f"{DIM}({fmt_remaining(remain)}){RESET}")


def _fmt_divider(width):
    """A rule between the status text and the quota bars. The text fields and the
    bar labels share the macaron greens, so the eye reads the left edge as one
    block; this rule caps the text and marks where the bars begin.

    It carries the same green→amber→pink gradient as the bars (rgb_at by column),
    so it reads as the bars' header, with a small ◆ centered as a focal point.
    Width spans the label + bar track so it sits directly over the bars."""
    width = max(0, width)
    cells = [f"{ansi(*rgb_at((i / max(width - 1, 1)) * 100))}─" for i in range(width)]
    if width >= 3:
        mid = width // 2
        cells[mid] = f"{ansi(*rgb_at(50))}◆"
        cells[mid - 1] = " "  # breathing room around the focal point
        cells[mid + 1] = " "
    return "".join(cells) + RESET


def render(data, cache, plan):
    model = data.get("model", {}).get("display_name", "Claude")
    effort = get_effort(data)

    # Transcript-derived (from cache)
    last_slash = cache.get("tx_last_slash", "-")
    slash_field = f"/{last_slash}" if last_slash != "-" else "-"
    agents_running = cache.get("tx_agents_running", 0) or 0
    agent_details = cache.get("tx_agent_details", []) or []
    tool_count = cache.get("tx_tool_count", 0) or 0
    cache_hit = cache.get("tx_cache_hit_pct")
    todos_pending = cache.get("tx_todos_pending", 0) or 0
    todos_total = cache.get("tx_todos_total", 0) or 0
    bg_count = cache.get("tx_bg_count", 0) or 0
    session_start = cache.get("tx_session_start_unix")
    last_latency = cache.get("tx_last_latency_secs")

    # Live-computed
    session_dur = fmt_duration_short(time.time() - session_start) if session_start else "-"
    latency_str = fmt_duration_short(last_latency) if last_latency else "-"

    # Context comes live, per-session, from Claude Code's statusline input
    # (`context_window`): it matches /context exactly, is correct on the 1M beta,
    # and — unlike the old shared cache — never bleeds across sessions.
    ctx_tokens, ctx_pct, _ = read_context_window(data)

    # Live per-session signals straight from the statusline input.
    cost = data.get("cost") if isinstance(data.get("cost"), dict) else {}
    sess_cost = cost.get("total_cost_usd")
    sess_added = int(cost.get("total_lines_added") or 0)
    sess_removed = int(cost.get("total_lines_removed") or 0)
    version = data.get("version")
    thinking = data.get("thinking") if isinstance(data.get("thinking"), dict) else {}
    thinking_on = bool(thinking.get("enabled"))
    out_style = data.get("output_style") if isinstance(data.get("output_style"), dict) else {}
    style_name = out_style.get("name")
    exceeds_200k = bool(data.get("exceeds_200k_tokens"))
    fast_on = data.get("fast_mode") is True

    # Account-wide cost (from cache / ccusage): current block, plan week, month.
    block_cost = cache.get("block_cost")
    burn = cache.get("burn")
    plan_week_cost = cache.get("plan_week_cost")
    monthly_cost = cache.get("monthly_cost")

    block_str = f"${block_cost:.2f}" if block_cost is not None else "$-"
    wk_str = f"${plan_week_cost:.2f}" if plan_week_cost is not None else "$-"
    mo_str = f"${monthly_cost:.2f}" if monthly_cost is not None else "$-"

    # --- Line 1: identity + state ---
    model_str = f"{MATCHA}🤖 {model}{RESET}"
    if version:
        model_str += f" {DIM}v{version}{RESET}"
    effort_str = f"{PEACH}⚡ {effort}{RESET}"
    if thinking_on:
        effort_str += " 💭"
    l1_fields = [model_str]
    if fast_on:
        l1_fields.append(f"{LEMON}🚀 fast{RESET}")  # fast mode: quicker, pricier output
    l1_fields.append(effort_str)
    git_field = _fmt_git_field(cache)
    if git_field:
        l1_fields.append(f"{SKY}{git_field}{RESET}")
    pr_field = _fmt_pr_field(data)
    if pr_field:
        l1_fields.append(pr_field)
    # exceeds_200k_tokens is redundant with a live % (it just means >200k used),
    # so surface it only as a coarse signal when no context_window % is available.
    if ctx_pct is None and exceeds_200k:
        l1_fields.append(f"🧠 {DIM}>200k{RESET}")
    else:
        l1_fields.append(_fmt_ctx_field(ctx_tokens, ctx_pct))
    cache_field = _fmt_cache_field(cache_hit, read_prompt_cache(data))
    if cache_field:
        l1_fields.append(cache_field)
    if session_start:
        l1_fields.append(f"{LAVENDER}⏱ {session_dur}{RESET}")
    if last_latency:
        l1_fields.append(f"{LAVENDER}⌛ {latency_str}{RESET}")
    line1 = SEP.join(l1_fields)

    # --- Line 2: cost + activity ---
    l2_fields = [f"{LEMON}💰 {block_str} / {wk_str} / {mo_str}{RESET}"]
    if sess_cost is not None:
        l2_fields.append(f"{LEMON}💬 ${sess_cost:.2f}{RESET}")  # this conversation's spend
    l2_fields.append(_fmt_burn_field(burn, plan.get("wk_pct"), plan_week_cost))
    if sess_added or sess_removed:
        l2_fields.append(f"{MATCHA}✎ +{sess_added} -{sess_removed}{RESET}")  # Claude's edits this session
    if todos_total > 0:
        todo_clr = MATCHA if todos_pending == 0 else LEMON
        l2_fields.append(f"{todo_clr}✓ {todos_pending}/{todos_total} todo{RESET}")
    if tool_count > 0:
        l2_fields.append(f"{SKY}🔧 {tool_count}{RESET}")
    if bg_count > 0:
        l2_fields.append(f"{LAVENDER}🌐 {bg_count} bg{RESET}")
    if style_name and style_name not in ("default", "null"):
        l2_fields.append(f"{BLOSSOM}🎨 {style_name}{RESET}")
    l2_fields.append(f"{LAVENDER}📝 {slash_field}{RESET}")
    line2 = SEP.join(l2_fields)

    # --- Optional Line 3: agent tree ---
    line3 = None
    if agents_running > 0 and agent_details:
        nodes = []
        for i, a in enumerate(agent_details):
            char = TREE_LAST if i == len(agent_details) - 1 else TREE_BRANCH
            dur = fmt_duration_short(time.time() - a.get("start_unix", time.time()))
            nodes.append(f"{SKY}{char} {a.get('name', 'agent')}{RESET} {DIM}{dur}{RESET}")
        line3 = f"{LAVENDER}👥 {agents_running}{RESET}  " + "  ".join(nodes)

    # --- Bars ---
    # 5h + 7d (overall) always; per-model weekly sub-limits (Sonnet / Opus /
    # generic buckets such as Fable) only when the OMC usage cache provides them —
    # stdin rate_limits has no per-model breakdown.
    bar_specs = [
        ("5h", plan["five_pct"], plan["five_reset"]),
        ("7d", plan["wk_pct"], plan["wk_reset"]),
    ]
    if plan.get("sonnet_pct") is not None:
        bar_specs.append(("Son", plan["sonnet_pct"], plan["sonnet_reset"]))
    if plan.get("opus_pct") is not None:
        bar_specs.append(("Opus", plan["opus_pct"], plan["opus_reset"]))
    for bucket in plan.get("scoped") or []:
        bar_specs.append((bucket["label"], bucket["pct"], bucket["reset"]))
    pad = max(len(lbl) for lbl, _, _ in bar_specs)
    bars = [_fmt_bar(lbl.ljust(pad), pct, reset) for lbl, pct, reset in bar_specs]

    lines = [line1, line2]
    if line3:
        lines.append(line3)
    lines.append(_fmt_divider(pad + 2 + BAR_WIDTH))
    lines.extend(bars)
    return "\n".join(lines)


def needs_refresh(data, cache, plan):
    # `cache` is this session's flattened view (session_view), so the timestamp
    # and mtimes compared here are this session's own — another session's
    # refresh no longer makes this one look stale.
    # Time-based
    cache_ts = cache.get("timestamp")
    age = None if cache_ts is None else time.time() - cache_ts
    if age is None or age > CACHE_STALE_SECS:
        return True
    if 0 <= age < SESSION_REFRESH_MIN_SECS:
        return False
    # mtime-based: transcript / git index changed since last refresh
    transcript = data.get("transcript_path", "")
    cwd = extract_cwd(data)
    if transcript_mtime(transcript) != cache.get("transcript_mtime"):
        return True
    if cwd and git_index_mtime(cwd) != cache.get("git_index_mtime"):
        return True
    return False


def needs_cost_refresh(costs):
    attempted_at = costs.get("attempted_at")
    return attempted_at is None or not 0 <= time.time() - attempted_at <= COST_STALE_SECS


def main():
    if "--version" in sys.argv[1:]:
        # Handle before reading stdin so it never blocks when run interactively.
        print(f"claude-code-statusline {__version__}")
        return 0
    if "--refresh-costs" in sys.argv[1:]:  # account-wide: needs no stdin either
        refresh_cost_cache()
        return 0

    try:
        data = json.load(sys.stdin)
    except Exception:
        data = {}
    if not isinstance(data, dict):
        # Valid JSON that isn't an object ([], "x", null) would otherwise crash the
        # pre-render reads (data.get) outside render()'s try — and print a traceback.
        data = {}

    if "--refresh" in sys.argv[1:]:
        refresh_local_cache(data)
        return 0

    costs = read_local_cache(COST_CACHE)
    cache = session_view({**read_local_cache(), **costs}, data)
    plan = get_plan_usage()
    # Prefer live 5h/7d quota straight from stdin (real-time); the OMC cache
    # still supplies the per-model bars (Fable, Sonnet…), which stdin doesn't carry.
    live_rl = read_rate_limits(data)
    if live_rl:
        plan = {**plan, **live_rl}
    try:
        sys.stdout.write(render(data, cache, plan) + "\n")
    except Exception:
        # A statusline must never emit a traceback; degrade to a minimal line.
        try:
            model = (data.get("model") or {}).get("display_name", "Claude")
        except Exception:
            model = "Claude"
        sys.stdout.write(f"🤖 {model}\n")

    # Fire-and-forget refreshes, each gated by a single-flight lock so an active
    # session never piles up redundant workers.
    try:
        if needs_refresh(data, cache, plan) and try_acquire_lock(REFRESH_LOCK, REFRESH_LOCK_TTL):
            if not refresh_local_cache_async(data):
                release_lock(REFRESH_LOCK)
        if needs_cost_refresh(costs) and try_acquire_lock(COST_LOCK, COST_LOCK_TTL):
            if not refresh_cost_cache_async():
                release_lock(COST_LOCK)
        if (OMC_HUD.exists()
                and (plan["cache_age"] is None or plan["cache_age"] > CACHE_STALE_SECS)
                and try_acquire_lock(USAGE_LOCK, USAGE_LOCK_TTL)):
            # Keep the OMC usage cache fresh: it's the only source of the
            # per-model weekly sub-limits such as Fable (stdin rate_limits has no
            # per-model breakdown) and the 5h/7d fallback. The node HUD worker can't release our lock; it
            # expires via TTL.
            refresh_usage_cache_async(data)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
