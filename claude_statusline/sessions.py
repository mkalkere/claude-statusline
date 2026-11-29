"""Session analytics — daily cost, session count, tool calls.

Reads ~/.claude/ data files to provide aggregate metrics across sessions.
Uses file-based caching to avoid expensive filesystem scans on every render.
"""

import datetime
import hashlib
import json
import math
import os
import re
import stat
import tempfile
import time

_CACHE_TTL = 30  # seconds — longer than git cache since this is heavier
_TOOL_CACHE_TTL = 10  # seconds — shorter for active session metrics
_ACTIVITY_CACHE_TTL = 5  # seconds — shortest, this metric is "right now"
# cache_age (#92) measures wall-clock time since the last assistant
# message. Cache the *timestamp* (not the derived age) for 5s: the
# timestamp is stable between reads, and the renderer recomputes the
# age from it against the current clock every render, so the displayed
# value stays live-to-the-second even while the underlying transcript
# read is cached. Matches the activity metric's "right now" TTL.
_CACHE_AGE_CACHE_TTL = 5
# Longer TTL for the "gave up — turn larger than 1 MiB window" case.
# This is a per-render 1 MiB tail read that will keep failing the
# same way until the user sends the next prompt. 30s caps the worst-
# case cost; if the user IS sending prompts every 5s the cache still
# expires naturally on the next legitimate parse-success.
_ACTIVITY_GAVE_UP_TTL = 30

# Maximum bytes to tail-read from the session transcript JSONL when
# counting tool calls since the last user message. 64 KiB is the
# first attempt; if the tail doesn't reach back to a user message we
# retry with the expanded cap below. The two-step strategy keeps the
# render hot path cheap for typical turns (single small reads) but
# still recovers a correct count when one assistant turn produced
# very large output (e.g. a long tool_result block).
_TRANSCRIPT_TAIL_BYTES = 64 * 1024
# Expanded tail when the initial read missed the preceding user
# message. 1 MiB comfortably covers a single turn that contains
# multiple ~100 KiB tool_result blocks — rare but real. Going wider
# would let pathological transcripts dominate render latency, so we
# cap here and accept undercount in that extreme edge.
_TRANSCRIPT_TAIL_BYTES_EXPANDED = 1024 * 1024

_CLAUDE_DIR = os.path.join(os.path.expanduser("~"), ".claude")
# Resolved variant used only by the transcript_path security check:
# users who relocate Claude state via `~/.claude -> /Volumes/x/claude`
# (common on macOS / NAS setups / devs who symlink dotdirs) would
# otherwise see their legitimate transcripts rejected by the prefix
# check, because os.path.realpath(transcript_path) resolves the
# symlink but the unresolved _CLAUDE_DIR doesn't. Resolving once at
# module load lets the check work for both direct and symlinked
# layouts. Falls back to _CLAUDE_DIR itself when the dir doesn't
# exist yet — realpath of a missing path just returns the path
# unchanged on every platform we support, so the fallback is silent.
try:
    _CLAUDE_DIR_REAL = os.path.realpath(_CLAUDE_DIR)
except (OSError, ValueError):
    _CLAUDE_DIR_REAL = _CLAUDE_DIR
_SESSIONS_DIR = os.path.join(_CLAUDE_DIR, "sessions")
_PROJECTS_DIR = os.path.join(_CLAUDE_DIR, "projects")

# Valid session IDs contain only alphanumeric chars, hyphens, and underscores.
_SESSION_ID_RE = re.compile(r"^[a-zA-Z0-9_-]+$")


def _short_hash(text, length):
    """Hex digest prefix used to turn paths and IDs into cache file
    names. md5 is refused by Python builds running in FIPS mode
    (ValueError); sha256 is always allowed there, so it is used
    instead. Not a security function: only the names change."""
    data = text.encode("utf-8", errors="replace")
    try:
        digest = hashlib.md5(data)
    except ValueError:
        digest = hashlib.sha256(data)
    return digest.hexdigest()[:length]


def _is_private_dir(path):
    """Whether `path` is safe to keep this user's cache in.

    POSIX: a real directory (not a symlink to one), owned by the
    current user, and not writable by group or others. Anything else
    could have been created — or still be writable — by another local
    user, who could then plant files this program reads (and shows in
    the user's terminal) or swap in a symlink for a file it writes.

    Without os.geteuid (Windows) the temp directory, %TEMP%, is
    already private to each user, so being a directory is enough.
    """
    if not hasattr(os, "geteuid"):
        return os.path.isdir(path)
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return (stat.S_ISDIR(st.st_mode)
            and st.st_uid == os.geteuid()
            and not st.st_mode & 0o022)


def _make_private_dir(path):
    """Create `path` with mode 0o700 if needed, tighten it if it is
    ours, and report whether it can be trusted (_is_private_dir).

    Permissions are only changed on a real directory this user owns:
    os.chmod follows symlinks, so calling it on whatever is at a
    predictable path in a shared directory could change the mode of a
    file somewhere else.
    """
    try:
        os.makedirs(path, mode=0o700, exist_ok=True)
    except OSError:
        return False
    if hasattr(os, "geteuid"):
        try:
            st = os.lstat(path)
            if stat.S_ISDIR(st.st_mode) and st.st_uid == os.geteuid():
                # makedirs ignores `mode` for an existing directory and
                # applies the umask to a new one; set it explicitly.
                os.chmod(path, 0o700)
        except OSError:
            pass
    return _is_private_dir(path)


def _home_cache_dir():
    """The per-user cache location under the home directory:
    $XDG_CACHE_HOME/claude-status, else ~/.cache/claude-status.

    None when no absolute location can be formed (expanduser leaves
    "~" as-is when it cannot find a home directory, which would make
    the result relative to whatever the current directory is).
    """
    base = os.environ.get("XDG_CACHE_HOME")
    if not (isinstance(base, str) and os.path.isabs(base)):
        home = os.path.expanduser("~")
        if not os.path.isabs(home):
            return None
        base = os.path.join(home, ".cache")
    return os.path.join(base, "claude-status")


def _cache_dir():
    """Return this user's private cache directory.

    First choice is a directory in the system temp directory, named
    from a hash of the home path (fast local storage, cleaned by the
    OS). That name is predictable, so on a multi-user machine another
    user could create it first; it is only used after
    _make_private_dir has confirmed it is ours and closed to others.
    If it is not, the cache moves to the home directory
    (_home_cache_dir), which other users cannot pre-create.

    Last resort, when neither can be made private, the shared temp
    root itself is returned. Every caller treats that as "no cache":
    _read_cache and _write_cache do nothing there, the stale-file
    cleanup does not run there, and the daily-spend ledger refuses it
    (record_and_get_daily_spend). The same "no cache" answer is given
    if an OSError or ValueError escapes from the steps here, so a
    caching problem can never blank the status line. Tests redirect
    this function.
    """
    try:
        user_hash = _short_hash(os.path.expanduser("~"), 8)
        path = os.path.join(tempfile.gettempdir(),
                            "claude_sl_{}".format(user_hash))
        if _make_private_dir(path):
            return path
        fallback = _home_cache_dir()
        if fallback is not None and _make_private_dir(fallback):
            return fallback
    except (OSError, ValueError):
        pass
    return tempfile.gettempdir()


def _cache_is_shared(cache_dir):
    """True when _cache_dir() could only offer the shared temp root,
    where nothing should be read from or written to."""
    return cache_dir == tempfile.gettempdir()


def _cache_path(name):
    """Return a cache file path for a named metric."""
    return os.path.join(_cache_dir(), name)


def _read_cache(name, ttl=None):
    """Read a cached JSON value if still fresh.

    Returns None — a miss — when the only cache location available is
    the shared temp root (_cache_is_shared): a file there could have
    been planted by another user.
    """
    try:
        cache_dir = _cache_dir()
        if _cache_is_shared(cache_dir):
            return None
        path = os.path.join(cache_dir, name)
        stat = os.stat(path)
        if time.time() - stat.st_mtime > (ttl or _CACHE_TTL):
            return None
        with open(path, "r") as f:
            return json.load(f)
    except (OSError, IOError, json.JSONDecodeError, ValueError):
        return None


_last_cleanup = 0


def _write_cache(name, value):
    """Write a JSON value to the named cache file atomically.

    Periodically cleans up stale cache files (at most once per hour).
    """
    global _last_cleanup
    cache_dir = _cache_dir()
    if _cache_is_shared(cache_dir):
        return  # nowhere private to write: see _read_cache
    target = os.path.join(cache_dir, name)
    # Per-process temp name: two sessions writing the same entry at
    # once must not truncate each other's half-written file.
    tmp = "{}.{}.tmp".format(target, os.getpid())
    try:
        with open(tmp, "w") as f:
            json.dump(value, f)
        os.replace(tmp, target)
    except (OSError, IOError):
        try:
            os.unlink(tmp)
        except OSError:
            pass

    # Periodic cleanup (at most once per hour)
    now = time.time()
    if now - _last_cleanup > 3600:
        _last_cleanup = now
        _cleanup_stale_cache()


def _cleanup_stale_cache():
    """Remove cache files older than 2 days, and temp files older than
    an hour, to prevent accumulation. Temp files carry the writer's
    process ID, so one left by a process killed mid-write is never
    reused; no write takes an hour, so an older one is an orphan."""
    try:
        cache_dir = _cache_dir()
        if _cache_is_shared(cache_dir):
            # Never sweep the shared temp root: everything there that
            # this user can delete is not ours to delete.
            return
        now = time.time()
        for entry in os.scandir(cache_dir):
            if not entry.is_file():
                continue
            max_age = 3600 if entry.name.endswith(".tmp") else 172800
            try:
                if now - entry.stat().st_mtime > max_age:
                    os.unlink(entry.path)
            except OSError:
                pass
    except OSError:
        pass


def _today_str():
    """Return today's date as YYYY-MM-DD string."""
    t = time.localtime()
    return "{:04d}-{:02d}-{:02d}".format(t.tm_year, t.tm_mon, t.tm_mday)


def get_today_session_count():
    """Count sessions started today by reading ~/.claude/sessions/*.json.

    Each file contains a JSON object with a 'startedAt' timestamp (ms epoch).
    Uses os.scandir with mtime filtering to skip stale files efficiently.

    Returns:
        Number of sessions started today, or 0 on error.
    """
    today = _today_str()
    cache_key = "sessions_{}".format(today)
    cached = _read_cache(cache_key)
    if cached is not None:
        return cached.get("count", 0)

    count = 0

    try:
        if not os.path.isdir(_SESSIONS_DIR):
            _write_cache(cache_key, {"count": 0})
            return 0

        now = time.time()
        for entry in os.scandir(_SESSIONS_DIR):
            if not entry.name.endswith(".json") or not entry.is_file():
                continue
            # Skip files not modified in the last 24h
            try:
                if now - entry.stat().st_mtime > 86400:
                    continue
            except OSError:
                continue
            try:
                with open(entry.path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                started_at = data.get("startedAt")
                if started_at:
                    session_date = time.strftime(
                        "%Y-%m-%d", time.localtime(started_at / 1000)
                    )
                    if session_date == today:
                        count += 1
            except (json.JSONDecodeError, OSError, IOError,
                    ValueError, TypeError, AttributeError):
                continue
    except OSError:
        pass

    _write_cache(cache_key, {"count": count})
    return count


def get_session_tool_count(session_id):
    """Count tool_use entries in a session's JSONL file.

    Scans all project directories for the session JSONL and counts
    lines containing tool_use content.

    Args:
        session_id: The session UUID string.

    Returns:
        Number of tool calls in the session, or 0 if not found.
    """
    if not session_id:
        return 0

    # Validate session_id to prevent path traversal
    if not _SESSION_ID_RE.match(session_id):
        return 0

    cache_key = "tools_{}".format(_short_hash(session_id, 12))
    cached = _read_cache(cache_key, ttl=_TOOL_CACHE_TTL)
    if cached is not None:
        return cached.get("count", 0)

    count = 0
    jsonl_name = "{}.jsonl".format(session_id)

    try:
        if not os.path.isdir(_PROJECTS_DIR):
            return 0

        for project in os.listdir(_PROJECTS_DIR):
            fpath = os.path.join(_PROJECTS_DIR, project, jsonl_name)
            if os.path.isfile(fpath):
                try:
                    with open(fpath, "r", encoding="utf-8",
                              errors="replace") as f:
                        for line in f:
                            # Quick pre-filter before expensive JSON parse
                            if '"tool_use"' not in line:
                                continue
                            try:
                                entry = json.loads(line)
                            except (json.JSONDecodeError, ValueError):
                                continue
                            # Count tool_use in message content array
                            msg = entry.get("message") or {}
                            content = msg.get("content")
                            if isinstance(content, list):
                                for block in content:
                                    if (isinstance(block, dict)
                                            and block.get("type") == "tool_use"):
                                        count += 1
                except (OSError, IOError):
                    pass
                break  # Session only exists in one project
    except OSError:
        pass

    _write_cache(cache_key, {"count": count})
    return count


def get_session_activity_count(transcript_path):
    """Count tool_use entries in the *current assistant turn* of a session.

    Differs from ``get_session_tool_count`` (which counts the whole
    session): this counts only since the most recent ``role: "user"``
    line, so it answers "how many tool calls is the assistant making
    *right now*." The count resets to 0 when the user sends the next
    message and ticks up as the assistant uses tools to respond.

    Reads only the tail of the transcript file (last
    ``_TRANSCRIPT_TAIL_BYTES``), which:
      - keeps the render hot path in single-digit ms even on multi-MB
        sessions;
      - tolerates the rare case where the user message preceding the
        current turn was further back than the tail window (in which
        case we'd undercount — but the alternative is full-file scan
        on every render, which we explicitly do not want);
      - tolerates the transcript file being rotated, truncated, or
        absent entirely (all errors silently swallowed → return 0).

    Args:
        transcript_path: Path to the session transcript JSONL, taken
            directly from Claude Code's stdin JSON. Validated as a
            real, regular file before any read.

    Returns:
        Count of ``tool_use`` content blocks on assistant messages
        since the most recent user message. 0 when the path is
        invalid, the file can't be read, parsing fails, or no user
        message exists in the tail (in which case the count is
        meaningless and 0 is the safe degrade).
    """
    if not transcript_path or not isinstance(transcript_path, str):
        return 0

    # Defense-in-depth: transcript_path comes from external JSON. A
    # buggy upstream or malicious wrapper could pass an arbitrary
    # path or a symlink that resolves elsewhere. Claude Code writes
    # transcripts under ~/.claude/ (typically projects/<slug>/...),
    # so we require the resolved real path to live there. Matches the
    # _SESSION_ID_RE regex pattern already used for session IDs.
    #
    # Compare both sides resolved (_CLAUDE_DIR_REAL) so users who
    # relocated ~/.claude via symlink aren't silently locked out.
    try:
        real = os.path.realpath(transcript_path)
        if not real.startswith(_CLAUDE_DIR_REAL + os.sep) and real != _CLAUDE_DIR_REAL:
            return 0
    except (OSError, ValueError):
        return 0

    # Cache by hashed path. Two distinct keys for two TTL regimes:
    # the standard short-TTL key for "live activity" caching, and a
    # separate long-TTL "gave up" key that prevents re-reading 1 MiB
    # on every render of a single huge assistant turn. The gave-up
    # key is checked first so a long turn doesn't trigger a 1 MiB
    # read just to discover what we already know.
    path_hash = _short_hash(transcript_path, 12)
    cache_key = "activity_{}".format(path_hash)
    gave_up_key = "activity_gaveup_{}".format(path_hash)

    gave_up = _read_cache(gave_up_key, ttl=_ACTIVITY_GAVE_UP_TTL)
    if gave_up is not None:
        return 0

    cached = _read_cache(cache_key, ttl=_ACTIVITY_CACHE_TTL)
    if cached is not None:
        return cached.get("count", 0)

    count, status = _count_activity_with_status(transcript_path)
    # Cache strategy:
    #   - count > 0: stable signal (active turn keeps producing
    #     tool_uses), cache for the standard short TTL.
    #   - count == 0 with "gave up" status (single assistant turn
    #     larger than 1 MiB): write to the long-TTL gave_up key so
    #     subsequent renders short-circuit without the 1 MiB read.
    #     Worst-case staleness is one render cycle after the user
    #     sends the next prompt (the gave_up cache entry returns 0
    #     on that render, then expires).
    #   - count == 0 with any other status: transient (file
    #     missing / parse error / no activity yet), do NOT cache —
    #     recovery should be immediate, not blocked for 5s.
    if count > 0:
        _write_cache(cache_key, {"count": count})
    elif status.startswith("no user message in 1 MiB"):
        _write_cache(gave_up_key, {"count": 0})
    return count


def get_last_assistant_timestamp_ms(transcript_path):
    """Epoch-ms timestamp of the most recent assistant message, or None.

    Powers the ``cache_age`` section (#92): "how long since the last
    assistant turn." The renderer derives a live age by subtracting
    this from the current clock every render, which is why we cache the
    *timestamp* rather than the age — the timestamp is stable between
    transcript reads, so a 5s read cache never makes the displayed age
    stale (the age is recomputed against ``time.time()`` each render).

    Reads only the tail of the transcript (same windowing, path
    validation, and error-swallowing contract as
    :func:`get_session_activity_count`). Returns None — never raises —
    on any degrade path (invalid/missing/unreadable file, no assistant
    message in the tail window, unparseable timestamp), so the renderer
    hides the section rather than crash.

    Args:
        transcript_path: Path to the session transcript JSONL from
            Claude Code's stdin JSON. Validated as a real regular file
            under ~/.claude/ before any read, identical to the
            activity reader's defense-in-depth check.

    Returns:
        int epoch-milliseconds of the newest assistant message's
        ``timestamp`` field, or None when unavailable. Future-dated or
        otherwise implausible timestamps are returned as-is; the
        renderer clamps a negative age to hidden so a clock skew can't
        render a nonsense ``cache_age:-3s``.
    """
    if not transcript_path or not isinstance(transcript_path, str):
        return None

    # Defense-in-depth path check — identical rationale to
    # get_session_activity_count: transcript_path is external input, so
    # require the resolved real path to live under ~/.claude/ (resolved
    # on both sides so relocated-via-symlink layouts still work).
    try:
        real = os.path.realpath(transcript_path)
        if not real.startswith(_CLAUDE_DIR_REAL + os.sep) and real != _CLAUDE_DIR_REAL:
            return None
    except (OSError, ValueError):
        return None

    path_hash = _short_hash(transcript_path, 12)
    cache_key = "cache_age_ts_{}".format(path_hash)

    cached = _read_cache(cache_key, ttl=_CACHE_AGE_CACHE_TTL)
    if cached is not None:
        # A cached miss (no assistant message found) is stored as the
        # sentinel {"ts": None} so we don't re-read the tail every
        # render during a long user-only pause. `.get` returns None for
        # both "sentinel miss" and "malformed cache entry" — both mean
        # "hide," so collapsing them is correct.
        return cached.get("ts")

    ts_ms = _last_assistant_timestamp_from_tail(transcript_path)
    # Cache both hit and miss for the short TTL: a miss is a legitimate
    # steady state (user hasn't sent a prompt whose response reached the
    # tail window yet) and re-reading the tail every render for 5s buys
    # nothing. Unlike the activity gave-up path, there's no 1 MiB retry
    # here, so the read is always cheap and a flat 5s TTL is sufficient.
    _write_cache(cache_key, {"ts": ts_ms})
    return ts_ms


def _last_assistant_timestamp_from_tail(transcript_path):
    """Tail-read the transcript and return the newest assistant
    message's epoch-ms timestamp, or None.

    Pure function (no caching) — the caching wrapper is
    :func:`get_last_assistant_timestamp_ms`. Walks the tail lines
    backwards and returns the first assistant message's parsed
    ``timestamp``. Uses the same single 64 KiB tail as the activity
    reader's first pass: the most-recent assistant message is, by
    definition, at the very end of the file, so a small tail always
    reaches it (unlike the activity reader, which must reach back to a
    possibly-distant *user* message and therefore needs the 1 MiB
    retry). No expanded retry is needed here.
    """
    try:
        if not os.path.isfile(transcript_path):
            return None
        size = os.path.getsize(transcript_path)
        if size <= 0:
            return None
    except (OSError, IOError):
        return None

    try:
        start = max(0, size - _TRANSCRIPT_TAIL_BYTES)
        with open(transcript_path, "rb") as f:
            f.seek(start)
            chunk = f.read()
    except (OSError, IOError):
        return None

    try:
        text = chunk.decode("utf-8", errors="replace")
    except (UnicodeDecodeError, AttributeError):
        return None

    lines = text.split("\n")
    # Drop the leading partial line when we started mid-file (same guard
    # as _parse_transcript_tail): if the chunk doesn't begin at a line
    # boundary, lines[0] is a truncated fragment we must not parse.
    if start > 0 and lines and not chunk.startswith(b"\n"):
        lines = lines[1:]

    for i in range(len(lines) - 1, -1, -1):
        line = lines[i]
        # Cheap pre-filter before json.loads on every line: an
        # assistant message line must mention both keys. Avoids parsing
        # user/tool_result lines that dominate a transcript.
        if '"timestamp"' not in line or '"assistant"' not in line:
            continue
        try:
            entry = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(entry, dict):
            continue
        # role lives on the inner message object on most schema
        # versions, with an outer-envelope fallback (mirrors the
        # activity reader's dual-location handling).
        msg = entry.get("message")
        is_assistant = (
            (isinstance(msg, dict) and msg.get("role") == "assistant")
            or entry.get("role") == "assistant"
        )
        if not is_assistant:
            continue
        ts = _parse_iso8601_ms(entry.get("timestamp"))
        if ts is not None:
            return ts
    return None


def _parse_iso8601_ms(value):
    """Parse a Claude Code transcript ISO-8601 timestamp to epoch ms.

    Transcript timestamps look like ``2026-07-02T23:00:49.920Z`` (UTC,
    trailing Z). Returns int epoch-milliseconds, or None for any input
    that isn't a well-formed string timestamp — a non-string, empty
    string, or unparseable value all degrade to None so the caller
    hides the section rather than crash.

    Uses ``datetime.fromisoformat`` (stdlib, no deps). Python 3.11+
    parses the trailing ``Z`` directly; for 3.10 and earlier we swap
    ``Z`` for ``+00:00`` first, since ``fromisoformat`` there raises
    ``ValueError`` on a bare ``Z``. This project supports Python 3.8+
    (see ``requires-python`` in pyproject.toml), so the swap is
    REQUIRED — not optional — for correct parsing on 3.8–3.10.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        text = value[:-1] + "+00:00" if value.endswith("Z") else value
        dt = datetime.datetime.fromisoformat(text)
        # A naive timestamp (no offset) is assumed UTC — Claude Code
        # always emits the trailing Z, so this only guards a malformed
        # upstream that dropped it; treating it as UTC is the least-
        # surprising degrade.
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp() * 1000)
    except (ValueError, OverflowError, OSError):
        return None


def _count_activity_from_transcript(transcript_path):
    """Pure-function tail-read + parse. Returns int count (>= 0).

    Thin wrapper around :func:`_count_activity_with_status`. Use the
    `_with_status` form when you need to distinguish "no activity"
    from "parse failed / window too small" (e.g. --doctor probe).
    """
    count, _status = _count_activity_with_status(transcript_path)
    return count


def _count_activity_with_status(transcript_path):
    """Tail-read + parse, returning (count, status_string).

    Status disambiguates count==0:
      - "parsed (... ; 0 tool_use(s) since last user)" — legitimate idle
      - "file missing or not a regular file"           — transient
      - "file is empty"                                — transient
      - "stat error: <ErrorClass>"                     — transient
      - "no user message in 1 MiB tail (...)"          — gave up
    Used by --doctor so users can distinguish silent-section-empty
    from genuinely-no-activity. ``get_session_activity_count``
    discards the status and just returns the count.

    Reads the last _TRANSCRIPT_TAIL_BYTES; if the preceding user
    message wasn't in that window, retries once with the expanded cap
    so single-turn output up to ~1 MiB still produces a correct count.
    """
    try:
        if not os.path.isfile(transcript_path):
            return 0, "file missing or not a regular file"
        size = os.path.getsize(transcript_path)
        if size <= 0:
            return 0, "file is empty"
    except (OSError, IOError) as exc:
        return 0, "stat error: {}".format(type(exc).__name__)

    # First attempt: cheap 64 KiB tail. Covers the vast majority of
    # turns. Only retry with the expanded cap if no user message was
    # found in the initial window.
    count = _parse_transcript_tail(transcript_path, size, _TRANSCRIPT_TAIL_BYTES)
    if count is not None:
        return count, "parsed (64 KiB tail; {} tool_use(s) since last user)".format(count)

    # Expanded retry — but only if the file is bigger than the first
    # cap (otherwise the result is identical and we'd waste a read).
    if size > _TRANSCRIPT_TAIL_BYTES:
        count = _parse_transcript_tail(
            transcript_path, size, _TRANSCRIPT_TAIL_BYTES_EXPANDED)
        if count is not None:
            return count, "parsed (1 MiB expanded tail; {} tool_use(s))".format(count)

    # Two reads still couldn't find a user message. Two distinct
    # cases need distinct diagnostics:
    #   - file is bigger than 64 KiB AND we tried the 1 MiB expanded
    #     retry: a single assistant turn larger than 1 MiB (or
    #     malformed JSONL).
    #   - file is smaller than 64 KiB: we already read the WHOLE
    #     file in the first pass and skipped the 1 MiB retry as
    #     pointless. The "1 MiB tail" wording would be misleading
    #     here — the user sees `--doctor` reporting "1 MiB tail" on
    #     a 12 KB file.
    if size > _TRANSCRIPT_TAIL_BYTES:
        return 0, "no user message in 1 MiB tail (turn exceeds window or malformed file)"
    return 0, "no user message in {} byte file (truncated or schema mismatch)".format(size)


def _parse_transcript_tail(transcript_path, size, tail_bytes):
    """Read tail_bytes from the end of transcript_path and count
    tool_use blocks since the most recent user message.

    Returns:
      - int >= 0: a user message was found in the window and this
        many tool_use blocks followed it.
      - None: no user message in this window (caller should retry
        with a wider window if available) OR the read failed
        transiently (file rotated mid-read, etc). The caller
        cannot meaningfully distinguish these — both end with the
        same "give up cleanly" behavior — but read errors must NOT
        be conflated with "0 tool_uses since user found," which is
        a genuine parse-success signal the caller uses for its
        Parse: status string.
    """
    try:
        start = max(0, size - tail_bytes)
        with open(transcript_path, "rb") as f:
            f.seek(start)
            chunk = f.read()
    except (OSError, IOError):
        # Conflating this with "0 tool_uses since user" would make
        # --doctor falsely report "parsed; 0 tool_use(s)" on a file
        # that wasn't actually parsed. Return None so the caller's
        # status string correctly says "no user message in ..." —
        # less precise but not misleading.
        return None

    try:
        text = chunk.decode("utf-8", errors="replace")
    except (UnicodeDecodeError, AttributeError):
        return None

    # Discard the first (possibly truncated) line when we started
    # mid-file. The special case: if the very first byte of our chunk
    # is '\n', the previous line ended exactly at `start - 1` and our
    # `lines[0]` is the empty string — no truncation, no discard
    # needed. Without this guard we'd drop a real complete line.
    lines = text.split("\n")
    if start > 0 and lines and not chunk.startswith(b"\n"):
        lines = lines[1:]

    # Walk backwards: find the most recent user message. Pre-filter
    # on a cheap substring to avoid json.loads on every line (a
    # session JSONL can be thousands of lines).
    last_user_idx = -1
    for i in range(len(lines) - 1, -1, -1):
        line = lines[i]
        if '"role"' not in line or '"user"' not in line:
            continue
        try:
            entry = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        # Claude Code's transcript wraps the role on the inner message
        # object, not the outer envelope, on most schema versions.
        if isinstance(entry, dict):
            msg = entry.get("message")
            if isinstance(msg, dict) and msg.get("role") == "user":
                last_user_idx = i
                break
            # Fallback: some schema versions put role at the outer envelope.
            if entry.get("role") == "user":
                last_user_idx = i
                break

    # No user message in this window — signal the caller that a wider
    # read might find one.
    if last_user_idx < 0:
        return None

    # Count tool_use blocks on assistant messages between the user
    # message and EOF.
    count = 0
    for line in lines[last_user_idx + 1:]:
        if '"tool_use"' not in line:
            continue
        try:
            entry = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(entry, dict):
            continue
        msg = entry.get("message") or {}
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                count += 1
    return count


def _read_status_config():
    """Read ~/.claude/claude-status-budget.json once, cache all values.

    Returns:
        Dict with 'budget', 'threshold', 'disabled', 'clickable_links',
        'budget_scope' and 'spill'.
    """
    cached = _read_cache("status_config")
    if cached is not None:
        return cached

    result = {
        "budget": None,
        "threshold": None,
        "disabled": [],
        "clickable_links": False,
        "budget_scope": "daily",
        "spill": None,
    }
    path = os.path.join(_CLAUDE_DIR, "claude-status-budget.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        # Read first, before the float() conversions below: one of
        # those raising on a malformed neighbour (a budget of "abc")
        # must not silently discard an explicit opt-out.
        # Tri-state: a literal true/false overrides the theme's own
        # setting; anything else (absent, null, "yes", 1) leaves the
        # theme in charge.
        spill = data.get("spill_overflow")
        if isinstance(spill, bool):
            result["spill"] = spill
        budget = data.get("daily_budget_usd")
        if budget is not None:
            result["budget"] = float(budget)
        # Escape hatch for users who calibrated daily_budget_usd as a
        # per-SESSION ceiling under the pre-v0.12.0 behavior: scope
        # "session" restores the old chip (session cost vs budget, no
        # "day:" prefix). Anything other than the literal "session"
        # falls through to the daily default — the documented
        # semantics of the config key's own name.
        if data.get("budget_scope") == "session":
            result["budget_scope"] = "session"
        threshold = data.get("compaction_threshold_pct")
        if threshold is not None:
            threshold = float(threshold)
            if 0 < threshold <= 100:
                result["threshold"] = threshold
        disabled = data.get("disabled_sections")
        if isinstance(disabled, list):
            result["disabled"] = [s for s in disabled if isinstance(s, str)]
        result["clickable_links"] = bool(data.get("clickable_links", False))
    except (OSError, IOError, json.JSONDecodeError,
            ValueError, TypeError, AttributeError):
        # AttributeError covers non-dict JSON (null, list, scalar) —
        # data.get(...) would otherwise raise. Matches the pattern
        # used by get_today_session_count and get_effort_level.
        pass
    _write_cache("status_config", result)
    return result


def get_budget_config():
    """Read daily budget threshold from ~/.claude/claude-status-budget.json.

    Expected format: {"daily_budget_usd": 10.0}
    Uses 30s cache shared with compaction config to avoid redundant file reads.

    Returns:
        Budget in USD as float, or None if not configured.
    """
    config = _read_status_config()
    val = config.get("budget")
    return float(val) if val is not None else None


def get_budget_scope():
    """Return "daily" (default) or "session" from budget_scope config.

    .get with a default (not [] indexing) because the 30s shared config
    cache may hold a dict written by an older claude-status version
    that predates the key — upgrades must not KeyError for up to 30s.
    """
    scope = _read_status_config().get("budget_scope", "daily")
    return scope if scope == "session" else "daily"


def _ledger_path(cache, day, session_id):
    """Path in `cache` (the directory the caller already resolved and
    checked) for one session's daily spend ledger file. Taking it as
    an argument rather than calling _cache_dir() again means the file
    can only land in the directory that passed the ledger_usable check.

    The session_id is hashed (same convention as the activity cache) so
    raw IDs never become filenames.
    """
    sid12 = _short_hash(session_id, 12)
    return os.path.join(cache, "spend_{}_{}.json".format(day, sid12))


def _read_ledger(path):
    """Raw ledger read: parsed dict or None. NO freshness check.

    Deliberately NOT _read_cache: ledger files are records, not
    caches — _read_cache's TTL would report "no file" after any pause
    longer than 30s, the writer would then re-capture the attribution
    base at the current cumulative, and the day total would sawtooth
    toward zero after every think-break. (Adversarial design review
    caught this before it shipped; do not "simplify" this back.)
    """
    try:
        with open(path, "r") as f:
            entry = json.load(f)
        return entry if isinstance(entry, dict) else None
    except (OSError, IOError, json.JSONDecodeError, ValueError):
        return None


def record_and_get_daily_spend(session_id, cost, duration_ms, _now=None):
    """Update this session's daily-spend ledger, return today's total.

    Powers the `budget` section's daily semantics (v0.12.0). One call
    does writer-then-reader in a single pass so the reader always sees
    the just-written own-session entry — there is no cross-step
    ordering problem to work around (both run in this process).

    Ledger model: one file per (local day, session), storing the
    session's cumulative cost ("cost", monotonic via max) and an
    attribution base ("base"). The session's contribution to the day
    is max(0, cost - base):

      - Session STARTED TODAY (start ≈ now - duration_ms falls on
        today's local date): base = 0 — its whole cumulative belongs
        to today. This also makes upgrade day honest: a mid-session
        upgrade shows the session's real spend, not $0.
      - Session started BEFORE today (spans midnight): base = the
        cumulative at first sight today, so only growth counts.
      - Duration missing/garbage: base = cumulative at first sight
        (conservative: undercounts one turn, never overcounts).

    Known, documented limitations (adversarial review, accepted):
      - A temp-dir wipe mid-day permanently drops that day's PRIOR
        spend from the total (the base re-captures); undercount only.
      - A resumed session whose upstream counter jumps to a HIGHER
        historical baseline mid-day (same session_id) over-attributes
        the jump to today. Not detectable from stdin; "never
        overcounts" holds only absent such a baseline change. The
        same class covers a --resume of a PRIOR-day conversation
        where upstream carries the old cumulative cost but resets
        total_duration_ms: it classifies as started-today and the
        prior days' spend lands on today.
      - Two live processes sharing one session_id can transiently
        regress each other's "cost" via max() races; self-heals on
        the next write. Totals are per-machine.
      - A backwards local-date change mis-files spend across days.
        Within any one day's total it never double-counts, but the
        same increment can appear in the rolled-back day AND remain in
        the already-written later-day file once the clock returns —
        wrong-day placement, bounded by the clock excursion.

    Args:
        session_id: Raw session id from stdin (""/non-string -> writer
            skips the file; the live contribution is still computed
            in memory. Any non-empty string is accepted — _ledger_path
            hashes it, so no filename validation is needed).
        cost: Session cumulative cost in USD (already _safe_num'd by
            _normalize on the cli call path; clamped to >= 0 here).
        duration_ms: Session duration in ms (already _safe_num'd), used
            only to decide whether the session started today.
        _now: Test seam for the current epoch seconds; None = real time.

    Returns:
        Tuple (total, found_any). total is today's summed spend across
        this machine's sessions, ALWAYS including the live session's
        contribution when a cost exists (from its ledger file, or in
        memory when the sid is unusable, the write failed, or the
        ledger was skipped for the shared-tempdir fallback). found_any
        False means no daily signal at all (no ledger entries AND no
        live cost) — the caller hides the chip.
    """
    now = time.time() if _now is None else _now
    t = time.localtime(now)
    today = "{:04d}-{:02d}-{:02d}".format(t.tm_year, t.tm_mon, t.tm_mday)

    # Fallback guard: when _cache_dir() degrades to the SHARED temp
    # root (its last resort when neither the temp nor the home location
    # can be made private), skip ledger file IO
    # entirely — writing would put spend records world-readable in
    # /tmp, and READING would sum spend_* files plantable by any
    # local user directly into the displayed total. The own-session
    # in-memory contribution below still works, so the chip degrades
    # to an honest partial total instead of a poisonable one.
    cache = _cache_dir()
    ledger_usable = not _cache_is_shared(cache)

    def _started_today():
        # try/except because _safe_num guarantees FINITE, not
        # time-range-sane: a garbage duration like 9e18 ms puts the
        # computed epoch outside time_t and localtime raises
        # OverflowError (or OSError on Windows for pre-1970 values) —
        # which would escape into render() and blank the whole
        # statusline. Unclassifiable -> False -> conservative
        # base = cur (undercount, never crash).
        if duration_ms is not None and duration_ms >= 0:
            try:
                s = time.localtime(now - duration_ms / 1000.0)
            except (OverflowError, OSError, ValueError):
                return False
            return (s.tm_year, s.tm_mon, s.tm_mday) == \
                   (t.tm_year, t.tm_mon, t.tm_mday)
        return False

    # --- writer (own session) -----------------------------------------
    # own_contrib is ALWAYS computed in memory when a cost exists —
    # even when the sid is unusable or the write fails — so the reader
    # can guarantee the live session is never silently missing from a
    # chip labeled "day:". (Silent-failure review: a failed write with
    # other sessions' files present used to render a day total that
    # EXCLUDED the live session — day:$2 beside a $99 cost chip.)
    own_contrib = None
    own_name = None
    if cost is not None:
        cur = max(0.0, float(cost))
        if ledger_usable and session_id and isinstance(session_id, str):
            path = _ledger_path(cache, today, session_id)
            own_name = os.path.basename(path)
            entry = _read_ledger(path)
            base = _safe_entry_num(entry, "base") if entry else None
            prev = _safe_entry_num(entry, "cost") if entry else None
            if prev is None or base is None:
                # First sight today (or corrupt entry — recapture
                # rather than trust garbage). Base per the start-day
                # rule above.
                base = 0.0 if _started_today() else cur
                prev = cur
                _write_ledger(path, {"cost": cur, "base": base})
            elif cur > prev:
                prev = cur
                _write_ledger(path, {"cost": cur, "base": base})
            own_contrib = max(0.0, max(prev, cur) - base)
        else:
            # No usable sid / ledger unusable: in-memory only, same
            # attribution rule. Nothing on disk to double-count.
            base = 0.0 if _started_today() else cur
            own_contrib = max(0.0, cur - base)

    # --- reader (all sessions, today) ----------------------------------
    total = 0.0
    found = False
    own_seen = False
    prefix = "spend_{}_".format(today)
    if ledger_usable:
        try:
            for fentry in os.scandir(cache):
                name = fentry.name
                if not (name.startswith(prefix) and name.endswith(".json")):
                    continue
                entry = _read_ledger(fentry.path)
                if entry is None:
                    continue
                c = _safe_entry_num(entry, "cost")
                if c is None:
                    continue
                b = _safe_entry_num(entry, "base")
                contrib = max(0.0, c - (b if b is not None else 0.0))
                if name == own_name:
                    # Substitution in CONTRIBUTION units (not cumulative
                    # — the round-1 design-review units-mismatch), for
                    # the race where our write landed then a sibling
                    # process regressed the file between write and scan.
                    contrib = max(contrib, own_contrib or 0.0)
                    own_seen = True
                total += contrib
                found = True
        except OSError:
            pass
    if own_contrib is not None and not own_seen:
        # Own write failed, sid unusable, or ledger skipped — the live
        # session still counts, in memory.
        total += own_contrib
        found = True
    return total, found


def _safe_entry_num(entry, key):
    """Finite float from a ledger dict key, else None (garbage-proof)."""
    try:
        num = float(entry.get(key))
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _write_ledger(path, value):
    """Atomic ledger write (per-process tmp + os.replace),
    best-effort."""
    tmp = "{}.{}.tmp".format(path, os.getpid())
    try:
        with open(tmp, "w") as f:
            json.dump(value, f)
        os.replace(tmp, path)
    except (OSError, IOError):
        try:
            os.unlink(tmp)
        except OSError:
            pass


def get_compaction_threshold():
    """Read compaction threshold from ~/.claude/claude-status-budget.json.

    Expected format: {"compaction_threshold_pct": 62}
    Uses 30s cache shared with budget config to avoid redundant file reads.

    Returns:
        Compaction threshold as float (0-100), or None if not configured.
    """
    config = _read_status_config()
    val = config.get("threshold")
    return float(val) if val is not None else None


# Accepted effort levels in stdin and settings.json.
#
# Live statusline docs (observed 2026-06-04) document the enum as
# low/medium/high/xhigh/max with an explicit note that "ultracode"
# is not a distinct level — it reports as `xhigh`.
#
# `ultra` is retained in the accepted set as a silent alias for
# `xhigh`. Background: v0.6.2 (2026-05-29) added `ultra` as a 6th
# level on the strength of a docs snapshot taken the same day that
# described `effort.level: "ultra"` as the stored value Claude Code
# emits for `/effort ultracode`. Live docs since then describe the
# enum as 5 values with ultracode collapsed into xhigh. Two real
# users could be affected by removing `ultra` outright:
#   1. anyone whose `~/.claude/settings.json` has `effortLevel: "ultra"`
#      because v0.6.2 told them it was valid
#   2. anyone whose claude-status disk cache (`effort_level`) was
#      written by v0.6.2 with the value `"ultra"`
# Keeping `ultra` accepted but aliased lets both groups upgrade
# cleanly to v0.6.3 and see `effort:xhigh` (the documented label),
# without losing the section. The alias is applied at every place
# the set is checked — see `_canonical_effort()` below.
_VALID_EFFORT_LEVELS = frozenset({
    "low", "medium", "high", "xhigh", "max", "ultra",
})

# Map of accepted-but-not-canonical input values to the canonical
# value claude-status renders. Today only `ultra` -> `xhigh`. Kept
# as a module-private constant so future aliases land in one place.
_EFFORT_ALIASES = {"ultra": "xhigh"}


def _canonical_effort(level):
    """Return the canonical (post-alias) effort level for `level`.

    Pass-through for values already canonical (low/medium/high/
    xhigh/max). For `ultra`, returns `xhigh`. For unknown values,
    returns the input unchanged — callers must membership-check
    against `_VALID_EFFORT_LEVELS` before or after calling.

    Invariant for any future alias added to `_EFFORT_ALIASES`:
    the alias target MUST NOT be `medium`. `medium` is the hidden
    default — `get_effort_level()` and the renderer both treat it
    as "no effort section shown". An alias mapping to `medium`
    would silently hide the section for users who explicitly chose
    a non-default level, which is exactly the bug we are fixing for
    `ultra`. Add an explicit test in `tests/test_ultra_effort.py`
    if a future alias is added.
    """
    return _EFFORT_ALIASES.get(level, level)


def get_effort_level():
    """Read thinking effort level from ~/.claude/settings.json.

    Valid values: "low", "medium", "high", "xhigh", "max". `ultra`
    is accepted as a silent alias for `xhigh` (see the comment block
    above `_VALID_EFFORT_LEVELS`). Returns None if not configured,
    invalid, or set to the default "medium". Uses a 30s cache to
    avoid hitting disk on every render.

    The alias is applied at all three layers `ultra` could enter
    through:
      - cached-read return (catches v0.6.2's stale on-disk cache)
      - settings.json fresh-read normalization
      - the stdin path in cli._normalize (see the comment there)

    Returns:
        Canonical effort level string ("low", "high", "xhigh",
        or "max"), or None if medium/absent.
    """
    cached = _read_cache("effort_level")
    if cached is not None:
        val = cached.get("effort")
        if val in _VALID_EFFORT_LEVELS and val != "medium":
            return _canonical_effort(val)
        return None

    settings_path = os.path.join(_CLAUDE_DIR, "settings.json")
    effort = None
    try:
        with open(settings_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
        raw = data.get("effortLevel", "")
        if isinstance(raw, str) and raw.lower() in _VALID_EFFORT_LEVELS:
            effort = _canonical_effort(raw.lower())
    except (OSError, IOError, json.JSONDecodeError, ValueError,
            TypeError, AttributeError):
        # Don't cache failure — retry next cycle
        return None

    # Only return non-default levels (medium is the default, skip it)
    if effort == "medium":
        effort = None
    _write_cache("effort_level", {"effort": effort})
    return effort


def get_disabled_sections():
    """Read disabled sections from ~/.claude/claude-status-budget.json.

    Expected format: {"disabled_sections": ["cache", "latency"]}
    Uses 30s cache shared with budget/compaction config.

    Returns:
        List of section name strings to hide, or empty list.
    """
    config = _read_status_config()
    return config.get("disabled", [])


def get_spill_override():
    """Read the user's override for moving overflow sections up a row.

    Expected format: {"spill_overflow": false} (or true)
    Uses 30s cache shared with budget/compaction config.

    Returns:
        True or False when the config file says so explicitly, None
        when it does not (the theme's own "spill" setting then applies).
    """
    config = _read_status_config()
    value = config.get("spill")
    return value if isinstance(value, bool) else None


def read_spill_setting_raw():
    """The `spill_overflow` value exactly as written, for --doctor.

    Bypasses the shared config cache and the bool check on purpose:
    the point is to show the user what is in the file, including a
    value that get_spill_override() ignores (a quoted "false", a 0).

    Returns:
        (state, value). `state` is "absent" when there is no config
        file or no such key, "unreadable" when the file exists but is
        not a JSON object this module can parse (in which case NONE of
        its settings apply, whatever it appears to say), and "present"
        with the raw value otherwise.
    """
    path = os.path.join(_CLAUDE_DIR, "claude-status-budget.json")
    if not os.path.isfile(path):
        return "absent", None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, RecursionError):
        return "unreadable", None
    if not isinstance(data, dict):
        return "unreadable", None
    if "spill_overflow" not in data:
        return "absent", None
    return "present", data["spill_overflow"]


def get_clickable_links_enabled():
    """Read whether OSC 8 clickable links are enabled.

    Expected format: {"clickable_links": true}
    Defaults to False because OSC 8 escape sequences confuse Claude Code's
    Ink TUI renderer and can cause Line 2 of the status line to disappear.
    Opt-in for users who run claude-status in a supporting terminal
    outside of Claude Code (iTerm2, Kitty, WezTerm).

    Returns:
        True if opted in, False otherwise (default).
    """
    # _read_status_config() already coerces to bool and defaults to False,
    # so we trust the parser's contract and return the value directly.
    config = _read_status_config()
    return config.get("clickable_links", False)
