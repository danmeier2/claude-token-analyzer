# Claude Token Analyzer

You know *how much* you spend on Claude tokens. You don't know *what on*.

This is one file, zero dependencies, that reads your local Claude logs and shows you —
every **Claude Code** and **Claude Cowork** thread for a given day, ranked by cost, with
a timeline of when you were active. Unlike `ccusage`, it also finds Cowork's nested
conversational threads (the chats that live three directories deeper than any tool looks),
so it sees roughly **2×** the usage ccusage reports.

```
  Claude Token Analyzer  ·  2026-06-14  ·  23 threads

╭────────────────┬────────────────┬────────────────┬────────────────╮
│ Spend          │ Tokens         │ Active         │ Cache-read     │
│ $249           │ 248.4M         │ 8.5h           │ 95%            │
╰────────────────┴────────────────┴────────────────┴────────────────╯

 when active   09:00    11:00    13:00    15:00    17:00    19:00    21:00
   Claude Code                     ██      █  ██ ███████ █ ████   ███
 Claude Cowork    █   ███   ██████      ███ ████ ██ ██████    ███

Claude Code  —  $186.27  ·  6 threads
  ██████████████   $56.29  63.9M  Productization plan
  ...
```

## Run it (no install — only needs `python3`, which you already have)

```bash
curl -fsSL https://raw.githubusercontent.com/danmeier2/claude-token-analyzer/main/claude-token-analyzer.py | python3 -
```

Add a date for a past day: `… | python3 - 2026-06-14`. Prefer to read it before running?

```bash
curl -fsSL https://raw.githubusercontent.com/danmeier2/claude-token-analyzer/main/claude-token-analyzer.py -o claude-token-analyzer.py && python3 claude-token-analyzer.py
```

## Options

```
[DATE]        YYYY-MM-DD (default: today)
--path P[,P]  scan custom dir(s) if auto-discovery misses your setup
--json        machine-readable output
--no-color    plain output (also automatic when piped)
--ascii       ASCII-only, for terminals without unicode
-h, --help
```

It auto-finds your data via `CLAUDE_CONFIG_DIR`, `~/.claude` / `~/.config/claude`, and the
Cowork app dir (macOS / Windows / Linux). If it finds nothing it tells you where it
looked — point it with `--path`.

## Caveat

Dollar figures use Anthropic's **public list prices** (in the `PRICES` table at the top of
the file, verified 2026-06-15 — edit if they change). Cache cost is computed exactly from
the 5-min/1-hour TTL split the logs record (read 0.1×, 5m-write 1.25×, 1h-write 2×); the
1M-context `[1m]` variant bills at standard rates. On a Claude Max subscription these
figures are notional, not billed. ~95% of tokens are cache re-reads, which is normal.
