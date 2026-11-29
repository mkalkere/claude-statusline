"""Git branch detection with cross-platform caching."""

import hashlib
import json
import os
import re
import subprocess
import time

from . import sessions as _sessions

_CACHE_TTL = 5  # seconds
_NO_GIT_CACHE_TTL = 60  # seconds — longer TTL when git is not available

# A branch name is shown in the user's terminal. git itself refuses
# control characters in ref names, but the value can also come back
# from the cache file, so it is cleaned on the way out either way.
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _cwd_suffix():
    """Short hash of the working directory, so sessions in different
    repos do not share cache entries."""
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = ""
    return hashlib.md5(cwd.encode("utf-8", errors="replace")).hexdigest()[:12]


def _git_cache_path(prefix):
    """Path for a git cache file in this user's private cache
    directory (sessions._cache_dir, looked up at call time so tests
    can redirect it), or None when only the shared temp root is
    available — git results are then simply not cached."""
    cache_dir = _sessions._cache_dir()
    if _sessions._cache_is_shared(cache_dir):
        return None
    return os.path.join(cache_dir, "{}_{}".format(prefix, _cwd_suffix()))


def _cache_file():
    """Return the branch cache file path for the current directory."""
    return _git_cache_path("branch")


def _atomic_write(target, text):
    """Write `text` to `target` via a per-process temp file and
    os.replace, so concurrent sessions never publish each other's
    half-written file."""
    tmp = "{}.{}.tmp".format(target, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, target)
    except (OSError, IOError):
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _read_cache():
    """Read cached git branch if still fresh.

    Uses a longer TTL for empty values (git not available) to avoid
    repeated subprocess timeouts on systems without git.
    """
    path = _cache_file()
    if path is None:
        return None
    try:
        st = os.stat(path)
        with open(path, "r", encoding="utf-8") as f:
            value = _CONTROL_CHARS_RE.sub("", f.read()).strip()
        # Use longer TTL when git is not available (empty cache)
        ttl = _NO_GIT_CACHE_TTL if not value else _CACHE_TTL
        if time.time() - st.st_mtime > ttl:
            return None
        return value
    except (OSError, IOError, ValueError):
        return None


def _write_cache(branch):
    """Write branch name to cache file."""
    path = _cache_file()
    if path is not None:
        _atomic_write(path, branch)


def get_branch():
    """Get current git branch name.

    Uses a file-based cache with 5s TTL to avoid subprocess overhead
    on every statusline render.

    Returns:
        Branch name string, or empty string if not in a git repo.
    """
    cached = _read_cache()
    if cached is not None:
        return cached

    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if result.returncode == 0:
            branch = _CONTROL_CHARS_RE.sub("", result.stdout).strip()
            _write_cache(branch)
            return branch
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass

    _write_cache("")
    return ""


def _extras_cache_file():
    """Return the git extras cache file path for the current
    directory, or None when there is no private cache directory."""
    return _git_cache_path("extras")


def _read_extras_cache():
    """Read cached git extras if still fresh."""
    path = _extras_cache_file()
    if path is None:
        return None
    try:
        st = os.stat(path)
        if time.time() - st.st_mtime > _CACHE_TTL:
            return None
        with open(path, "r", encoding="utf-8") as f:
            value = json.load(f)
        return value if isinstance(value, dict) else None
    except (OSError, IOError, ValueError):
        return None


def _write_extras_cache(data):
    """Write git extras to cache file atomically."""
    path = _extras_cache_file()
    if path is not None:
        _atomic_write(path, json.dumps(data))


def get_git_extras():
    """Get stash count and ahead/behind remote tracking info.

    Uses fast, index-only git operations with 5s TTL cache.
    Returns early with zeros if not in a git repo (avoids wasted
    subprocess calls for non-git or non-VCS projects).

    Returns:
        Dict with keys 'stash' (int), 'ahead' (int), 'behind' (int).
    """
    cached = _read_extras_cache()
    if cached is not None and "stash" in cached:
        return cached

    result = {"stash": 0, "ahead": 0, "behind": 0}

    # Quick check: skip if not in a git repo
    if not get_branch():
        _write_extras_cache(result)
        return result

    # Stash count
    try:
        proc = subprocess.run(
            ["git", "stash", "list"],
            capture_output=True, text=True, timeout=2,
        )
        if proc.returncode == 0:
            lines = proc.stdout.strip().splitlines()
            result["stash"] = len(lines) if lines and lines[0] else 0
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass

    # Ahead/behind remote
    try:
        proc = subprocess.run(
            ["git", "rev-list", "--count", "--left-right", "HEAD...@{u}"],
            capture_output=True, text=True, timeout=2,
        )
        if proc.returncode == 0:
            parts = proc.stdout.strip().split()
            if len(parts) == 2:
                result["ahead"] = int(parts[0])
                result["behind"] = int(parts[1])
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError, ValueError):
        pass

    cached = _read_extras_cache() or {}
    cached.update(result)
    _write_extras_cache(cached)
    return result


def get_git_state():
    """Detect if the repo is in a merge, rebase, or has conflicts.

    Uses file-existence checks after resolving .git dir via subprocess.
    Cached with 5s TTL.

    Returns:
        String: 'merge', 'rebase', 'conflict', or empty string.
    """
    cached = _read_extras_cache()
    if cached is not None and "git_state" in cached:
        return cached.get("git_state", "")

    state = ""

    if not get_branch():
        return state

    try:
        # Find .git directory
        proc = subprocess.run(
            ["git", "rev-parse", "--git-dir"],
            capture_output=True, text=True, timeout=2,
        )
        if proc.returncode != 0:
            return state
        git_dir = proc.stdout.strip()

        # Check for merge, rebase, cherry-pick, or revert
        if os.path.isfile(os.path.join(git_dir, "MERGE_HEAD")):
            state = "merge"
        elif (os.path.isdir(os.path.join(git_dir, "rebase-merge"))
              or os.path.isdir(os.path.join(git_dir, "rebase-apply"))):
            state = "rebase"
        elif os.path.isfile(os.path.join(git_dir, "CHERRY_PICK_HEAD")):
            state = "cherry-pick"
        elif os.path.isfile(os.path.join(git_dir, "REVERT_HEAD")):
            state = "revert"

        # Check for conflicts (during merge or rebase)
        if state:
            try:
                proc = subprocess.run(
                    ["git", "diff", "--name-only", "--diff-filter=U"],
                    capture_output=True, text=True, timeout=2,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    state = "conflict"
            except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
                pass

    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass

    # Write to cache
    cached = _read_extras_cache() or {}
    cached["git_state"] = state
    _write_extras_cache(cached)
    return state


def get_last_commit_age_ms():
    """Get milliseconds since the last commit.

    Cached with 5s TTL via the shared extras cache.

    Returns:
        Milliseconds since last commit, or None if unavailable.
    """
    cached = _read_extras_cache()
    if cached is not None and "commit_age_ms" in cached:
        val = cached.get("commit_age_ms")
        return val

    if not get_branch():
        return None

    try:
        proc = subprocess.run(
            ["git", "log", "-1", "--format=%ct"],
            capture_output=True, text=True, timeout=2,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            commit_epoch = int(proc.stdout.strip())
            age_ms = int((time.time() - commit_epoch) * 1000)
            result = max(0, age_ms)
            cached = _read_extras_cache() or {}
            cached["commit_age_ms"] = result
            _write_extras_cache(cached)
            return result
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError, ValueError):
        pass

    return None


def get_remote_url():
    """Get the HTTPS URL of the git remote origin.

    Converts SSH URLs to HTTPS. Cached with 5s TTL via shared extras cache.

    Returns:
        HTTPS URL string, or empty string if unavailable.
    """
    cached = _read_extras_cache()
    if cached is not None and "remote_url" in cached:
        return cached.get("remote_url", "")

    url = ""
    if not get_branch():
        return url

    try:
        proc = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            capture_output=True, text=True, timeout=2,
        )
        if proc.returncode == 0:
            raw = proc.stdout.strip()
            # Convert SSH to HTTPS
            if raw.startswith("git@"):
                raw = raw.replace(":", "/", 1).replace("git@", "https://", 1)
            if raw.endswith(".git"):
                raw = raw[:-4]
            if raw.startswith("https://"):
                url = raw
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass

    cached = _read_extras_cache() or {}
    cached["remote_url"] = url
    _write_extras_cache(cached)
    return url
