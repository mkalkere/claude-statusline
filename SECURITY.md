# Security Policy

## Reporting a Vulnerability

If you discover a security vulnerability, please report it privately:

1. **Do NOT open a public issue**
2. Email the maintainer directly (see GitHub profile)
3. Include steps to reproduce and potential impact

You should receive a response within 48 hours. Security fixes will be released as patch versions.

## Scope

This package reads from stdin and writes to stdout. It also:
- Reads/writes `~/.claude/settings.json` (via `--install`, `--uninstall` and `--setup`), atomically and with a backup
- Reads its own optional config files in `~/.claude/` (`claude-status-budget.json`, `claude-status-theme.json`)
- Reads the tail of the session transcript named on stdin, only when it resolves to a path inside `~/.claude/`
- Runs `git` subprocesses (branch, status, stash, log, remote) and, for terminal-width detection, `stty`/`tput` — always as an argument list, never through a shell
- Keeps cache files (including a per-day spend ledger) in a private per-user cache directory: in the system temp directory when that location is verified to belong to the user and be closed to others, otherwise under `~/.cache/claude-status`

It makes no network requests and has no third-party dependencies. Text taken from stdin, git or cache files is stripped of control characters before it is printed, so it cannot carry terminal escape sequences.

These are the only system interactions and the primary attack surface.
