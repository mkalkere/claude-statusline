# Architecture

This document describes the internal structure of claude-status for contributors and tooling.

## Module Overview

```
claude_statusline/
├── __init__.py        # Version string (__version__)
├── __main__.py        # Entry point for python -m
├── cli.py             # CLI commands, data normalization, section rendering
├── bar.py             # Progress bar with adaptive coloring
├── colors.py          # ANSI color constants and colorize() helper
├── formatters.py      # Human-readable formatting (tokens, cost, duration)
├── git.py             # Git branch detection and extras (stash, ahead/behind)
├── sessions.py        # Session analytics, budget/effort config, cache management
└── themes.py          # 8 built-in themes + custom theme loader
```

## Data Flow

```
┌─────────────┐     stdin      ┌──────────────┐     stdout     ┌─────────────┐
│ Claude Code  │ ──── JSON ───→│ claude-status │ ──── ANSI ───→│  Terminal    │
│ (host app)   │               │  (this tool)  │    text        │ (status bar)│
└─────────────┘               └──────────────┘               └─────────────┘
```

### Render Pipeline

1. **`main()`** reads JSON from stdin
2. **`_normalize(data)`** flattens the nested Claude Code JSON into a flat dict, handling both old and new schema formats
3. **`_apply_responsive(sections, term_width)`** coarse pre-filter — filters sections based on terminal width buckets (150+/100-149/<100 cols), skipping the heaviest sections on terminals where they won't fit
4. **`_render_sections_named(normalized, order, theme)`** renders each section name into a `(name, rendered_string)` pair (skipping sections whose data is absent)
5. **`_fit_to_width(items, sep_width, term_width, drop_priority)`** precise post-render fit — measures actual visible width (stripping ANSI/OSC 8) and drops sections in priority order until the line fits the terminal width minus a confidence-scaled safety margin (`_FIT_SAFETY_MARGIN`; zero when the width is pinned via `CLAUDE_STATUSLINE_WIDTH`, wider when no probe won and the width is a fallback guess) — Claude Code renders the status line inside a padded panel, so the usable row is narrower than the reported terminal width
6. **`render(data, theme_name)`** orchestrates steps 2–5 and joins surviving sections with themed separators into 1-2 lines
7. Output is printed to stdout

### Section Rendering

Each section in the theme's `line1`/`line2` list maps to a conditional renderer in `_render_sections()`. Sections only render when their data is present — missing data means the section is silently hidden, never an error.

## Design Principles

### Zero Dependencies
Pure Python stdlib only. No pip packages, no compilation, no runtime downloads. This ensures sub-2-second installs and zero supply chain risk.

### Never Crash
The status line runs on every prompt render. A crash means the user's terminal shows a Python traceback instead of useful metrics. Every external data source (stdin JSON, git subprocess, config files, cache files) is wrapped in exception handling that degrades gracefully to empty output.

- `_normalize()` uses `isinstance()` checks before `.get()` on external JSON
- `_safe_num()` coerces external numeric values or returns `None`
- `_first()` provides zero-safe fallback (unlike `or` which drops `0`)
- `render()` call in `main()` is wrapped in try/except as defense-in-depth
- Render errors emit to stderr, never to stdout

### File-Based Caching

Git and session data is cached to temp files to avoid expensive subprocess/filesystem operations on every render cycle.

| Data | TTL | Why |
|------|-----|-----|
| Git branch | 5s | Changes frequently during development |
| Git not available | 60s | Avoids repeated subprocess timeouts |
| Tool call count | 10s | Changes during active sessions |
| Session count | 30s | Only changes when new sessions start |
| Budget/compaction config | 30s | Rarely changes |
| Effort level | 30s | Toggles are infrequent |

Cache files are:
- **User-scoped and private** — stored in a `claude_sl_<user_hash>/` subdirectory of the system temp dir. That name is predictable, so on POSIX the directory is only used once it is confirmed to be a real directory (not a symlink), owned by the current user, and not writable by group or others (`sessions._is_private_dir`); permissions are only ever changed on a directory the user owns. If the check fails the cache moves to `$XDG_CACHE_HOME/claude-status` (or `~/.cache/claude-status`). If neither can be made private, nothing is cached: reads miss, writes are skipped, and the stale-file sweep and the daily-spend ledger do not run. Git results use the same directory.
- **Atomic** — written via `os.replace()` to prevent partial reads
- **Self-cleaning** — files older than 2 days are removed periodically

### Responsive Layout

Staged adaptation (two stages always, a third on wide terminals) prevents Line 2 truncation under Claude Code's `wrap:"truncate"` Ink behavior (anthropics/claude-code#28750) while still showing as much detail as the terminal can hold.

**Stage 1 — coarse pre-filter** (`_apply_responsive`) picks an eligible section list by terminal-width bucket. Sections in `_COMPACT_DROP` are skipped before rendering on terminals where they won't fit, avoiding the cost of git subprocess calls and file scans on narrow terminals:

- **150+ cols**: Full layout (all sections eligible)
- **100-149 cols**: Compact (drops git_extras, version, cc_version, clock, worktree, sessions, tools, latency, context_size, session_name, rate_limits, output_style, added_dirs, effort, git_worktree, speed, git_state, commit_age)
- **<100 cols**: Narrow (additionally drops cache, burn, lines, budget, agent, model)

**Stage 2 — precise width-aware fit** (`_fit_to_width`) measures the actual rendered width of each line (stripping invisible ANSI SGR + OSC 8 escapes) and drops sections in `_FIT_DROP_PRIORITY` order — one at a time — until the line fits the terminal width minus a confidence-scaled safety margin (`_FIT_SAFETY_MARGIN`; zero when the width is pinned via `CLAUDE_STATUSLINE_WIDTH`, wider when no probe won and the width is a fallback guess) — Claude Code renders the status line inside a padded panel, so the usable row is narrower than the reported terminal width. `_FIT_DROP_PRIORITY` extends `_COMPACT_DROP` with last-resort drops (vim, agent, lines, duration, burn, model, cache, budget) so the precise stage can always reach a fitting result, even in the compact band with heavy data.

Truly essential sections (bar, tokens, cost, branch, ctx_warning) are deliberately omitted from `_FIT_DROP_PRIORITY` and never dropped — losing those would defeat the statusline's purpose.

**Stage 3 — overflow spill** (`_spill_dropped`, gated by `_spill_enabled`) shows sections stage 2 dropped on a row above that has room. Stages 1 and 2 treat each row on its own, which left Line 1 with unused columns while Line 2 shed sections. Candidates are tried in reverse drop order (most important first); each goes to the nearest row above with room and is appended after that row's native sections. The row a section came from is left exactly as stage 2 produced it — stage 3 only ever adds to rows above. It never moves a section down, never fills a row stage 2 left empty, never exceeds the fitted width, never moves a section in `_SPILL_HOME_ONLY` (the branch's companions and the unlabelled sections), and on a row that receives a section moves that row's context warning to the end. It is a pure function of the payload and the width — no state is kept between renders.

Stage 3 runs only when all three hold: the relaxed-layout gate passes (`_relaxed_layout_gate`: Claude Code 2.1.141+ and a width a real probe reported), the terminal is at least `_SPILL_MIN_COLS` (160) wide, and spill is on — the theme's `spill` flag (true on the six full themes, unset on `minimal` / `focus`, and reset to false for custom themes unless the theme file sets it), or the `spill_overflow` override in `claude-status-budget.json`. `--doctor` reports the override as written and the width conditions.

## Themes

Each theme is a dict with:
- `name` — theme identifier
- `separator` — string between sections (e.g., ` │ `)
- `bar_filled`, `bar_empty`, `bar_left`, `bar_right` — progress bar characters
- `bar_width` — bar character width (default: 20, focus: 12)
- `line1`, `line2` — ordered lists of section names to render
- `spill` — optional; `True` lets stage 3 move overflow sections up a row (see Responsive Layout)
- `colors` — dict mapping color keys to ANSI escape codes

Custom themes override any keys from a base theme via `~/.claude/claude-status-theme.json`.

## Configuration Files

| File | Purpose |
|------|---------|
| `~/.claude/settings.json` | Claude Code settings, includes `statusLine` config |
| `~/.claude/claude-status-budget.json` | Daily budget limit, compaction threshold, disabled sections, clickable links, overflow-spill override |
| `~/.claude/claude-status-theme.json` | Custom theme overrides |
| `~/.claude/sessions/*.json` | Session metadata (startedAt, pid, entrypoint) |
| `~/.claude/projects/<slug>/*.jsonl` | Session conversation data (tool call counting) |

## Testing

- **Framework**: stdlib `unittest` only (no pytest, no mock library)
- **Strategy**: test behavior via rendered output, not implementation details
- **Edge cases**: present, absent, empty, zero, non-dict, non-list, corrupted JSON
- **Isolation**: monkey-patch at `cli_mod` level for section rendering tests; clear cache files before config tests
- **CI**: 21-job matrix (3 OS x 7 Python versions: 3.8-3.14)
