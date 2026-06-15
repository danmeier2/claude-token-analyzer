#!/usr/bin/env python3
"""Claude Token Analyzer — see what you actually spend your Claude tokens on. Zero deps.

    python3 claude-token-analyzer.py              # today
    python3 claude-token-analyzer.py 2026-06-14   # a specific day
    python3 claude-token-analyzer.py --help

You already know *how much* you spend on tokens. This shows *what on* — every Claude
Code and Cowork thread, ranked by cost. Unlike ccusage it also finds Cowork's nested
chats. Dollar figures are estimates (public list prices); on a Max plan they're notional.
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import os
import platform
import shutil
import sys
from dataclasses import dataclass, field

# Per 1M tokens: (input, output), verified against platform.claude.com (2026-06-15).
# Cache is derived from the input rate via Anthropic's multipliers (below), and the
# logs carry the exact 5m/1h split, so cache cost is computed precisely — not guessed.
# The 1M-context "[1m]" variant bills at standard rates. Checked most-specific first.
PRICES = (
    ("fable", (10, 50)), ("mythos", (10, 50)),
    ("opus-4-1", (15, 75)), ("opus-4-0", (15, 75)), ("opus-4-2025", (15, 75)),  # deprecated Opus 4/4.1
    ("opus", (5, 25)), ("sonnet", (3, 15)), ("haiku", (1, 5)),
)
CACHE_READ, WRITE_5M, WRITE_1H = 0.1, 1.25, 2.0  # multipliers on the base input rate
TOOLS = ("Claude Code", "Claude Cowork")


def model_rate(model: str):
    name = (model or "").lower()
    for key, prices in PRICES:
        if key in name:
            return prices
    return (5, 25)


@dataclass
class Thread:
    title: str = ""
    tool: str = "Claude Code"
    input: int = 0
    output: int = 0
    cache_write: int = 0
    cache_read: int = 0
    cost: float = 0.0
    quarters: set = field(default_factory=set)  # active 15-minute slots (minute // 15)

    @property
    def tokens(self) -> int:
        return self.input + self.output + self.cache_write + self.cache_read


# --- discovery -----------------------------------------------------------------
def cowork_app_dir() -> str:
    home = os.path.expanduser("~")
    system = platform.system()
    if system == "Darwin":
        return os.path.join(home, "Library", "Application Support", "Claude")
    if system == "Windows":
        return os.path.join(os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming"), "Claude")
    return os.path.join(home, ".config", "Claude")


def discover(paths):
    """Return (jsonl_files, cowork_app_dir_or_None, patterns_searched)."""
    home = os.path.expanduser("~")
    app_dir = None
    if paths:
        patterns = [os.path.join(os.path.expanduser(p), "**", "*.jsonl") for p in paths]
    else:
        roots = [os.path.expanduser(p.strip())
                 for p in os.environ.get("CLAUDE_CONFIG_DIR", "").split(",") if p.strip()]
        roots += [os.path.join(home, ".config", "claude"), os.path.join(home, ".claude")]
        patterns = [os.path.join(r, "projects", "**", "*.jsonl") for r in roots]
        app_dir = cowork_app_dir()  # Cowork's conversational threads live nested under here
        patterns += [os.path.join(app_dir, sub, "**", ".claude", "projects", "**", "*.jsonl")
                     for sub in ("local-agent-mode-sessions", "claude-code-sessions")]
    files = set()
    for pattern in patterns:
        for path in glob.glob(pattern, recursive=True):
            if "subagents" not in path.replace("\\", "/").split("/"):
                files.add(os.path.realpath(path))
    return files, app_dir, patterns


def thread_titles(app_dir):
    """Map cliSessionId -> (title, tool) from Cowork's session-wrapper files."""
    titles = {}
    if not app_dir:
        return titles
    for sub in ("local-agent-mode-sessions", "claude-code-sessions"):
        for path in glob.glob(os.path.join(app_dir, sub, "**", "local_*.json"), recursive=True):
            norm = path.replace("\\", "/")
            if "/.claude/" in norm or "/outputs/" in norm:  # skip the nested transcripts themselves
                continue
            try:
                data = json.load(open(path, encoding="utf-8"))
            except (OSError, ValueError):
                continue
            sid = data.get("cliSessionId")
            if sid:
                tool = "Claude Code" if (data.get("completedTurns") or 0) else "Claude Cowork"
                titles[sid] = (data.get("title") or "untitled", tool)
    return titles


# --- parsing -------------------------------------------------------------------
def iso_local(ts: str):
    try:
        return dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()
    except (ValueError, AttributeError):
        return None


def first_prompt(message) -> str:
    """The opening line of a human turn, used as a title when no Cowork title exists."""
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = next((b.get("text", "") for b in content
                     if isinstance(b, dict) and b.get("type") == "text"), "")
    else:
        return ""
    text = " ".join(text.split())
    if not text or text.startswith("<") or "tool_result" in text:
        return ""
    return text[:46]


def add_usage(thread: Thread, usage: dict, model: str, when) -> None:
    in_rate, out_rate = model_rate(model)
    inp = usage.get("input_tokens", 0)
    out = usage.get("output_tokens", 0)
    writes = usage.get("cache_creation_input_tokens", 0)
    reads = usage.get("cache_read_input_tokens", 0)
    split = usage.get("cache_creation") or {}
    write_5m = split.get("ephemeral_5m_input_tokens", 0)
    write_1h = split.get("ephemeral_1h_input_tokens", 0)
    write_1h += max(0, writes - write_1h - write_5m)  # unclassified writes -> 1h (the default)
    thread.input += inp
    thread.output += out
    thread.cache_write += writes
    thread.cache_read += reads
    thread.cost += (inp * in_rate + out * out_rate + reads * in_rate * CACHE_READ
                    + write_5m * in_rate * WRITE_5M + write_1h * in_rate * WRITE_1H) / 1e6
    thread.quarters.add((when.hour * 60 + when.minute) // 15)


def scan(date: str, files):
    """Aggregate a day's usage into {session_id: Thread}, plus {session_id: first_prompt}."""
    seen, threads, prompts = set(), {}, {}
    for path in files:
        fallback_sid = os.path.basename(path)[:-6]
        try:
            handle = open(path, encoding="utf-8", errors="ignore")
        except OSError:
            continue
        with handle:
            for line in handle:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                when = iso_local(rec.get("timestamp", ""))
                if when is None or when.strftime("%Y-%m-%d") != date:
                    continue
                sid = (rec.get("sessionId") or fallback_sid)[:36]
                if rec.get("type") == "user" and sid not in prompts:
                    text = first_prompt(rec.get("message"))
                    if text:
                        prompts[sid] = text
                msg = rec.get("message")
                if not isinstance(msg, dict):
                    continue
                usage, mid = msg.get("usage"), msg.get("id")
                if not usage or not mid or mid in seen:  # dedup streamed-duplicate usage rows
                    continue
                seen.add(mid)
                add_usage(threads.setdefault(sid, Thread()), usage, msg.get("model"), when)
    return threads, prompts


# --- rendering -----------------------------------------------------------------
TEAL, AMBER, DIM, BOLD = "38;2;29;158;117", "38;2;186;117;23", "2", "1"
EIGHTHS = ["", "▏", "▎", "▍", "▌", "▋", "▊", "▉"]


def tool_color(tool: str) -> str:
    return TEAL if tool == "Claude Code" else AMBER


def human(n: int) -> str:
    if n >= 1e6:
        return f"{n / 1e6:.1f}M"
    if n >= 1e3:
        return f"{n / 1e3:.0f}K"
    return str(int(n))


class Style:
    def __init__(self, color: bool, ascii_: bool):
        self.color = color
        self.full = "#" if ascii_ else "█"
        glyphs = "+ + + + - | + +" if ascii_ else "╭ ╮ ╰ ╯ ─ │ ┬ ┴"
        self.tl, self.tr, self.bl, self.br, self.h, self.v, self.jt, self.jb = glyphs.split()

    def paint(self, code: str, text: str) -> str:
        return f"\x1b[{code}m{text}\x1b[0m" if self.color else text

    def bar(self, frac: float, width: int) -> str:
        frac = max(0.0, min(1.0, frac))
        if self.full == "#":
            return ("#" * round(frac * width)).ljust(width)
        whole = int(frac * width)
        tail = EIGHTHS[int((frac * width - whole) * 8)] if whole < width else ""
        return (self.full * whole + tail).ljust(width)


def metric_strip(cells, st: Style, width: int):
    inner = max(12, (min(width, 72) - 5) // 4)
    seg = st.h * inner
    top = st.tl + st.jt.join([seg] * 4) + st.tr
    bottom = st.bl + st.jb.join([seg] * 4) + st.br

    def row(values, code):
        cell = [st.paint(code, f" {v}") + " " * max(0, inner - len(v) - 1) for v in values]
        return st.v + st.v.join(cell) + st.v

    return [top, row([c[0] for c in cells], DIM), row([c[1] for c in cells], BOLD), bottom, ""]


def timeline(threads, st: Style, width: int):
    quarters = set().union(*(t.quarters for t in threads))
    if width < 60 or not quarters:
        return []
    start = min(quarters) * 15 // 60 * 60
    end = (max(quarters) * 15 // 60 + 1) * 60
    span = max(60, end - start)
    cols = max(20, width - 16)
    col_of = lambda minute: int((minute - start) / span * cols)

    axis, last = [" "] * (cols + 6), -99
    for hour in range(start, end + 1, 60):
        col = min(cols - 1, col_of(hour))
        if col < last + 6:  # keep hour labels from colliding
            continue
        for i, ch in enumerate(f"{hour // 60 % 24:02d}:00"):
            if col + i < len(axis):
                axis[col + i] = ch
        last = col

    lines = [st.paint(DIM, " when active   " + "".join(axis).rstrip())]
    for tool in TOOLS:
        grid = [" "] * cols
        for t in threads:
            if t.tool == tool:
                for q in t.quarters:
                    grid[col_of(q * 15)] = st.full
        lines.append(st.paint(DIM, tool.rjust(14) + " ") + st.paint(tool_color(tool), "".join(grid)))
    return lines + [""]


def breakdown(threads, st: Style, width: int):
    top_cost = max(t.cost for t in threads)
    bar_w = 14 if width >= 70 else 8
    lines = []
    for tool in TOOLS:
        group = [t for t in threads if t.tool == tool]
        if not group:
            continue
        subtotal = sum(t.cost for t in group)
        lines.append(st.paint(f"{BOLD};{tool_color(tool)}", tool)
                     + st.paint(DIM, f"  —  ${subtotal:.2f}  ·  {len(group)} threads"))
        for t in group:
            bar = st.paint(tool_color(tool), st.bar(t.cost / top_cost, bar_w))
            cost = st.paint(BOLD, f"${t.cost:.2f}".rjust(8))
            toks = st.paint(DIM, human(t.tokens).rjust(6))
            lines.append(f"  {bar} {cost} {toks}  {t.title[:max(24, width - bar_w - 20)]}")
        lines.append("")
    return lines


def totals(threads):
    """Return (total_tokens, cache_read_tokens, active_minutes)."""
    tokens = sum(t.tokens for t in threads)
    reads = sum(t.cache_read for t in threads)
    active = set().union(*(t.quarters for t in threads))
    return tokens, reads, len(active) * 15


def render(date: str, threads, st: Style, width: int) -> str:
    tokens, reads, active_min = totals(threads)
    cells = [("Spend", f"${sum(t.cost for t in threads):.0f}"),
             ("Tokens", human(tokens)),
             ("Active", f"{active_min / 60:.1f}h"),
             ("Cache-read", f"{reads / tokens * 100:.0f}%" if tokens else "0%")]
    header = st.paint(BOLD, "  Claude Token Analyzer") + st.paint(DIM, f"  ·  {date}  ·  {len(threads)} threads")
    body = metric_strip(cells, st, width) + timeline(threads, st, width) + breakdown(threads, st, width)
    return "\n".join(["", header, ""] + body).rstrip()


def render_json(date: str, threads) -> str:
    tokens, reads, active_min = totals(threads)
    return json.dumps({
        "date": date,
        "total_cost": round(sum(t.cost for t in threads), 2),
        "total_tokens": tokens,
        "cache_read_pct": round(reads / tokens * 100, 1) if tokens else 0,
        "active_minutes": active_min,
        "threads": [{"title": t.title, "tool": t.tool, "cost": round(t.cost, 4),
                     "input": t.input, "output": t.output,
                     "cache_write": t.cache_write, "cache_read": t.cache_read} for t in threads],
    }, indent=2)


# --- entry point ---------------------------------------------------------------
def parse_args(argv):
    p = argparse.ArgumentParser(prog="claude-token-analyzer",
                                description="See what you actually spend your Claude tokens on.")
    p.add_argument("date", nargs="?", help="YYYY-MM-DD (default: today)")
    p.add_argument("--path", help="scan custom dir(s), comma-separated, instead of auto-discovery")
    p.add_argument("--json", action="store_true", dest="as_json", help="machine-readable output")
    p.add_argument("--no-color", action="store_true", help="plain output (automatic when piped)")
    p.add_argument("--ascii", action="store_true", help="ASCII only (no unicode blocks)")
    return p.parse_args(argv)


def main(argv) -> int:
    args = parse_args(argv)
    date = args.date or dt.datetime.now().astimezone().strftime("%Y-%m-%d")
    paths = [p for p in args.path.split(",") if p] if args.path else None

    files, app_dir, searched = discover(paths)
    if not files:
        print("No Claude transcripts found. Looked in:", file=sys.stderr)
        for pattern in searched:
            print("  " + pattern, file=sys.stderr)
        print("Point me at your data with:  claude-token-analyzer.py --path /your/dir", file=sys.stderr)
        return 0

    threads, prompts = scan(date, files)
    titles = thread_titles(app_dir)
    for sid, thread in threads.items():
        thread.title, thread.tool = titles.get(sid, (prompts.get(sid, sid[:8]), "Claude Code"))
    ranked = sorted(threads.values(), key=lambda t: -t.cost)

    if not ranked:
        print(f"No usage on {date}. ({len(files)} transcript files scanned.)")
        return 0
    print(render_json(date, ranked) if args.as_json else
          render(date, ranked,
                 Style(not args.no_color and sys.stdout.isatty() and not os.environ.get("NO_COLOR"),
                       args.ascii),
                 shutil.get_terminal_size((80, 24)).columns))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
