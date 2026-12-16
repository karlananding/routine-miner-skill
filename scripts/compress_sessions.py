#!/usr/bin/env python3
"""Compress a multi-week trace file into a digest an agent can read in one pass.

Input is the JSONL written by ``collect_traces.py``. Output is a markdown
digest (default target 25k tokens, hard cap ``--max-tokens``) plus an optional
JSON file with the ranked candidate patterns.

Steps:

1. drop consecutive duplicates (page reloads, repeated identical commands,
   editor autosaves of the same file);
2. split the dated stream into sessions at idle gaps (default 10 min);
3. bucket each session into ``Week 1 (Days 1-7)``, ``Week 2 (Days 8-14)``, ...
   counted from the start of the window;
4. count, per week:
   * ordered action chains (2 and 3 steps) inside a session,
   * temporal co-occurrence: pairs of distinct actions that happen within
     ``--pair-window`` seconds of each other in the same session, order ignored,
   * time-of-day habits: the same action in the same hour slot on several days;
5. rank candidates that recur on several distinct days and in more than one
   week, so one-off bursts do not look like routines, plus weekly-cadence
   candidates (every week, same weekday, at most 2 days a week); overlapping chains with
   the same support are joined into longer chains, and pairs or habits that a
   chain already explains are dropped;
6. render the aggregates first, then chronological sessions, shrinking step
   previews until the digest fits the budget.

Example::

    python3 scripts/compress_sessions.py /tmp/routine-miner/traces.jsonl \\
        --out /tmp/routine-miner/digest.md --json-out /tmp/routine-miner/candidates.json
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import sys
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

DAY = 86_400
CHARS_PER_TOKEN = 4

# Tools whose first positional argument is a subcommand worth keeping
# ("git push" and "git pull" are different routines, "ls -la" and "ls" are not).
SUBCOMMAND_TOOLS = {
    "git", "gh", "glab", "npm", "pnpm", "yarn", "bun", "npx", "docker", "podman",
    "kubectl", "helm", "cargo", "go", "pip", "pip3", "uv", "poetry", "conda",
    "terraform", "make", "just", "dotnet", "brew", "apt", "apt-get", "dnf",
    "winget", "choco", "scoop", "systemctl", "az", "aws", "gcloud", "firebase",
    "vercel", "heroku", "flyctl", "rails", "mvn", "gradle", "composer", "claude",
}
WRAPPERS = {"sudo", "time", "nohup", "env", "command", "builtin", "exec"}


# ---------------------------------------------------------------- model
@dataclass
class Session:
    start: float
    end: float
    week: int          # 1-based
    day_index: int     # 1-based day of the window
    events: list[dict] = field(default_factory=list)

    @property
    def minutes(self) -> float:
        return max(0.0, (self.end - self.start) / 60)

    @property
    def sources(self) -> list[str]:
        seen: list[str] = []
        for e in self.events:
            k = e.get("app") or e.get("source") or ""
            if k and k not in seen:
                seen.append(k)
        return seen


@dataclass
class Digest:
    text: str
    est_tokens: int
    sessions: list[Session]
    candidates: list[dict]
    stats: dict


# -------------------------------------------------------------- helpers
def week_count(days: float) -> int:
    return max(1, math.ceil(days / 7))


def week_name(week: int, days: float) -> str:
    first = (week - 1) * 7 + 1
    last = min(week * 7, math.ceil(days))
    return f"Week {week} (Days {first}-{last})"


def bucket(ts: float, window_start: float, days: float) -> tuple[int, int]:
    """(week, day_index), both 1-based and clamped to the window."""
    total_days = max(1, math.ceil(days))
    day_index = int((ts - window_start) // DAY) + 1
    day_index = min(max(day_index, 1), total_days)
    return (day_index - 1) // 7 + 1, day_index


def short_url(url: str | None) -> str:
    """host + path, ids normalized: github.com/org/repo/pull/{id}."""
    if not url:
        return ""
    try:
        p = urlsplit(url)
    except ValueError:
        return url[:90]
    host = (p.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = re.sub(r"/(?:[0-9a-f]{8,}|[0-9a-f-]{36}|\d+)(?=/|$)", "/{id}", p.path or "", flags=re.I)
    path = path.rstrip("/")
    return (host + path)[:90] if host else url[:90]


def _preview(text: str | None, n: int) -> str:
    if not text:
        return ""
    t = re.sub(r"\s+", " ", text).strip()
    return t if len(t) <= n else t[: n - 1] + "..."


def command_signature(cmd: str) -> str:
    """'sudo FOO=1 /usr/bin/git push origin main' -> 'git push'."""
    first_line = cmd.strip().splitlines()[0] if cmd.strip() else ""
    first_seg = re.split(r"\s*(?:&&|\|\||;|\|)\s*", first_line, maxsplit=1)[0]
    try:
        # posix=False keeps Windows backslashes; quotes are stripped below
        toks = [t.strip("'\"") for t in shlex.split(first_seg, posix=False)]
    except ValueError:
        toks = first_seg.split()
    while toks and (toks[0] in WRAPPERS or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", toks[0])):
        toks.pop(0)
    if not toks:
        return "cmd:?"
    tool = re.split(r"[\\/]", toks[0])[-1].lower()
    for ext in (".exe", ".cmd", ".bat", ".ps1"):
        if tool.endswith(ext):
            tool = tool[: -len(ext)]
    if tool in ("python", "python3", "py") and len(toks) > 2 and toks[1] == "-m":
        return f"cmd:{tool} -m {toks[2]}"
    if tool in SUBCOMMAND_TOOLS:
        rest = toks[1:]
        while tool == "git" and len(rest) >= 2 and rest[0] in ("-C", "-c"):
            rest = rest[2:]  # git -C <dir> status -> status
        for t in rest:
            if not t.startswith("-"):
                if re.fullmatch(r"[a-z][a-z0-9:_-]*", t):
                    return f"cmd:{tool} {t}"
                break
    return f"cmd:{tool}"


def signature(e: dict) -> str:
    """Coarse action identity used for chains, pairs and habits."""
    src = e.get("source")
    if src == "shell":
        return command_signature(e.get("target") or "")
    if src == "browser":
        host = short_url(e.get("target")).split("/")[0]
        return f"{'submit' if e.get('kind') == 'form_submit' else 'web'}:{host or '?'}"
    if src == "file":
        target = (e.get("target") or "").replace("\\", "/")
        ext = Path(target).suffix.lower() or "(none)"
        parent = target.rsplit("/", 2)[-2] if target.count("/") >= 1 else ""
        return f"file:{ext}@{parent}"
    return f"{e.get('app') or src}:{e.get('kind') or 'event'}"


def describe(e: dict, preview_chars: int) -> str:
    src = e.get("source")
    if src == "shell":
        return f"$ {_preview(e.get('target'), preview_chars)}  ({e.get('app')})"
    if src == "browser":
        verb = "submit" if e.get("kind") == "form_submit" else "visit"
        title = _preview(e.get("title"), min(70, preview_chars))
        return f"{verb} {short_url(e.get('target'))}" + (f' "{title}"' if title else "")
    if src == "file":
        verb = "opened" if e.get("kind") == "file_opened" else "modified"
        return f"{verb} {_preview(e.get('target'), preview_chars)}"
    tail = _preview(e.get("target"), preview_chars)
    return f"[{e.get('app')}] {e.get('kind')} {tail}".strip()


def _dedup_key(e: dict) -> tuple:
    target = short_url(e.get("target")) if e.get("source") == "browser" else e.get("target")
    return (e.get("source"), e.get("app"), e.get("kind"), target)


COLLAPSE_WINDOW = {"browser": 120.0, "file": 300.0, "custom": 5.0}


def collapse_duplicates(events: list[dict]) -> list[dict]:
    """Drop an event identical to the previous one of the same source.

    Shell: identical consecutive commands are dropped at any distance.
    Browser: same page within 2 min (reloads, redirects). Files: same path
    within 5 min (autosave). Custom: identical within 5 s.
    """
    out: list[dict] = []
    last: dict[str, dict] = {}
    for e in events:
        src = e.get("source") or ""
        prev = last.get(src)
        if prev is not None and _dedup_key(prev) == _dedup_key(e):
            window = COLLAPSE_WINDOW.get(src)
            if window is None or e["ts"] - prev["ts"] <= window:
                if window is not None:
                    last[src] = e  # slide the window for runs of autosaves
                continue
        last[src] = e
        out.append(e)
    return out


def sessionize(events: list[dict], window_start: float, days: float, idle_gap_min: float = 10) -> list[Session]:
    sessions: list[Session] = []
    cur: Session | None = None
    for e in events:
        ts = e["ts"]
        if cur is None or ts - cur.end > idle_gap_min * 60:
            wk, di = bucket(ts, window_start, days)
            cur = Session(start=ts, end=ts, week=wk, day_index=di)
            sessions.append(cur)
        cur.events.append(e)
        cur.end = ts
    return sessions


# ----------------------------------------------------------- aggregates
def _runs(sigs: list[str]) -> list[str]:
    return [s for i, s in enumerate(sigs) if i == 0 or s != sigs[i - 1]]


def aggregates(sessions: list[Session], weeks: int, pair_window: float = 300) -> dict:
    per_week = lambda: {w: Counter() for w in range(1, weeks + 1)}  # noqa: E731
    chains3, chains2, pairs, sig_counts = per_week(), per_week(), per_week(), per_week()
    days_seen: dict[str, set[int]] = defaultdict(set)      # pattern -> day indexes
    habit_days: dict[str, dict[int, set[int]]] = defaultdict(lambda: defaultdict(set))
    # pattern -> week -> {day_index: (weekday, hour)}, for weekly cadence
    when_seen: dict[str, dict[int, dict[int, tuple[int, int]]]] = defaultdict(lambda: defaultdict(dict))
    source_counts: Counter = Counter()
    domains: Counter = Counter()

    for s in sessions:
        sigs = [signature(e) for e in s.events]
        for e, sig in zip(s.events, sigs):
            sig_counts[s.week][sig] += 1
            days_seen[f"sig|{sig}"].add(s.day_index)
            dt0 = datetime.fromtimestamp(e["ts"])
            when_seen[f"sig|{sig}"][s.week].setdefault(s.day_index, (dt0.weekday(), dt0.hour))
            source_counts[e.get("source")] += 1
            if e.get("source") == "browser":
                domains[short_url(e.get("target")).split("/")[0]] += 1
            dt = datetime.fromtimestamp(e["ts"])
            slot = f"{sig} @ {'weekday' if dt.weekday() < 5 else 'weekend'} {dt.hour:02d}:00"
            habit_days[slot][s.week].add(s.day_index)
        runs = _runs(sigs)
        for n, store in ((3, chains3), (2, chains2)):
            seen_here: set[str] = set()
            for i in range(len(runs) - n + 1):
                key = " > ".join(runs[i:i + n])
                if len(set(runs[i:i + n])) < 2:
                    continue
                store[s.week][key] += 1
                if key not in seen_here:
                    seen_here.add(key)
                    days_seen[f"chain{n}|{key}"].add(s.day_index)
                    st = datetime.fromtimestamp(s.start)
                    when_seen[f"chain{n}|{key}"][s.week].setdefault(s.day_index, (st.weekday(), st.hour))
        # temporal co-occurrence: distinct signatures within pair_window, counted once per session
        seen_pairs: set[str] = set()
        evs = s.events
        j0 = 0
        for i, e in enumerate(evs):
            while evs[j0]["ts"] < e["ts"] - pair_window:
                j0 += 1
            for j in range(j0, i):
                a, b = sigs[j], sigs[i]
                if a != b:
                    seen_pairs.add(" + ".join(sorted((a, b))))
        for key in seen_pairs:
            pairs[s.week][key] += 1
            days_seen[f"pair|{key}"].add(s.day_index)

    return {
        "weeks": weeks,
        "chains3": chains3,
        "chains2": chains2,
        "pairs": pairs,
        "signatures": sig_counts,
        "days_seen": days_seen,
        "habit_days": habit_days,
        "when_seen": when_seen,
        "sources": source_counts,
        "domains": domains,
    }


def rank_candidates(agg: dict, min_days: int = 3, min_weeks: int = 2, limit: int = 25) -> list[dict]:
    """Patterns seen on >= min_days distinct days and in >= min_weeks weeks.

    score = distinct days * steps; ties broken by total count. With a single-week
    window min_weeks is lowered to 1.
    """
    weeks = agg["weeks"]
    min_weeks = min(min_weeks, weeks)
    out: list[dict] = []
    for kind, store, steps in (("chain", agg["chains3"], 3), ("chain", agg["chains2"], 2), ("pair", agg["pairs"], 2)):
        prefix = f"chain{steps}" if kind == "chain" else "pair"
        total = Counter()
        for w in range(1, weeks + 1):
            total.update(store[w])
        for key, n in total.items():
            days = agg["days_seen"].get(f"{prefix}|{key}", set())
            per_week = [store[w][key] for w in range(1, weeks + 1)]
            active_weeks = sum(1 for x in per_week if x)
            if len(days) >= min_days and active_weeks >= min_weeks:
                out.append({"type": kind if kind == "pair" else f"chain{steps}", "pattern": key,
                            "days": len(days), "per_week": per_week, "total": n,
                            "score": len(days) * steps})
    for slot, wk in agg["habit_days"].items():
        per_week = [len(wk.get(w, ())) for w in range(1, weeks + 1)]
        days = sum(per_week)
        if days >= min_days and sum(1 for x in per_week if x) >= min_weeks:
            out.append({"type": "habit", "pattern": slot, "days": days, "per_week": per_week,
                        "total": days, "score": days})
    out.sort(key=lambda c: (-c["score"], -c["total"], c["pattern"]))
    return prune_candidates(out)[:limit]


WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def rank_weekly(agg: dict, frequent: list[dict], max_days_per_week: int = 2, limit: int = 10) -> list[dict]:
    """Weekly-cadence routines: seen in every week, on the same weekday, at most
    ``max_days_per_week`` days a week (so daily activity does not qualify).

    These fall below the distinct-day threshold of rank_candidates (a weekly task
    shows up on 2 days in a 14-day window) but are often the most tedious ones.
    """
    weeks = agg["weeks"]
    if weeks < 2:
        return []
    taken = {c["pattern"] for c in frequent}
    out: list[dict] = []
    for key, per in agg["when_seen"].items():
        kind, pattern = key.split("|", 1)
        if pattern in taken:
            continue
        if any(not per.get(w) for w in range(1, weeks + 1)):
            continue
        if any(len(per[w]) > max_days_per_week for w in range(1, weeks + 1)):
            continue
        # at least one step must itself be rare; a chain of everyday actions (search, video,
        # mail) lines up on the same weekday by chance and is not a weekly routine
        parts = [pattern] if kind == "sig" else pattern.split(" > ")
        if min(len(agg["days_seen"].get(f"sig|{x}", ())) for x in parts) > max_days_per_week * weeks:
            continue
        common = set.intersection(*({wd for wd, _ in per[w].values()} for w in range(1, weeks + 1)))
        if not common:
            continue
        wd = min(common)
        hours = sorted(h for w in range(1, weeks + 1) for d, h in per[w].values() if d == wd)
        steps = 1 if kind == "sig" else int(kind[-1])
        per_week = [len(per[w]) for w in range(1, weeks + 1)]
        out.append({"type": "weekly", "pattern": f"{pattern} @ {WEEKDAYS[wd]} ~{hours[len(hours) // 2]:02d}:00",
                    "steps": steps, "days": sum(per_week), "per_week": per_week, "total": sum(per_week),
                    "score": weeks * steps})
    # join overlapping 3-step chains on the same weekday (A>B>C + B>C>D -> A>B>C>D)
    by_slot: dict[str, list[dict]] = defaultdict(list)
    singles: list[dict] = []
    for c in out:
        body, slot = c["pattern"].rsplit(" @ ", 1)
        if c["steps"] == 3:
            by_slot[slot.split()[0]].append(dict(c, pattern=body, slot=slot))
        else:
            singles.append(c)
    out = singles
    for group in by_slot.values():
        for m in _merge_chains(group):
            steps = len(_steps(m))
            out.append(dict(m, type="weekly", pattern=f"{m['pattern']} @ {m['slot']}", steps=steps,
                            score=weeks * steps))
    for c in out:
        c.pop("slot", None)
    # keep the longest pattern for a given weekday; drop its sub-steps
    out.sort(key=lambda c: (-c["steps"], -c["total"], c["pattern"]))
    kept: list[dict] = []
    for c in out:
        body, slot = c["pattern"].rsplit(" @ ", 1)
        day = slot.split()[0]
        parts = body.split(" > ")
        if any(k["pattern"].rsplit(" @ ", 1)[1].split()[0] == day
               and all(x in k["pattern"].rsplit(" @ ", 1)[0].split(" > ") for x in parts) for k in kept):
            continue
        kept.append(c)
    for c in kept:
        c.pop("steps", None)
    return kept[:limit]


def _steps(c: dict) -> list[str]:
    return c["pattern"].split(" > ")


def _merge_chains(chains: list[dict]) -> list[dict]:
    """Join overlapping chains with identical support: A>B>C + B>C>D -> A>B>C>D."""
    chains = [dict(c) for c in chains]
    merged = True
    while merged:
        merged = False
        for x in chains:
            for y in chains:
                if x is y or x["days"] != y["days"] or x["per_week"] != y["per_week"]:
                    continue
                sx, sy = _steps(x), _steps(y)
                k = len(sx) - 1
                if sx[1:] == sy[:k] and sy[k:]:
                    steps = sx + sy[k:]
                    new = dict(x, pattern=" > ".join(steps), type=f"chain{len(steps)}",
                               score=x["days"] * len(steps))
                    chains = [c for c in chains if c is not x and c is not y] + [new]
                    merged = True
                    break
            if merged:
                break
    return chains


def prune_candidates(cands: list[dict]) -> list[dict]:
    """Remove candidates that a longer chain with at least the same support already explains.

    * overlapping 3-step chains with identical counts are joined into longer chains;
    * a 2-step chain or a co-occurring pair is dropped when all its actions sit
      in one chain seen on at least as many days;
    * a time-of-day habit is kept only for the first step of such a chain
      (that is the trigger time), or when no chain covers it.
    """
    chains = _merge_chains([c for c in cands if c["type"] == "chain3"])
    rest = [c for c in cands if c["type"] != "chain3"]

    def covered(sigs: list[str], days: int, first_ok: bool = False) -> bool:
        for ch in chains:
            st = _steps(ch)
            if ch["days"] >= days and all(s in st for s in sigs):
                return not (first_ok and st[0] == sigs[0])
        return False

    kept = list(chains)
    for c in rest:
        if c["type"] == "chain2" and covered(_steps(c), c["days"]):
            continue
        if c["type"] == "pair" and covered(c["pattern"].split(" + "), c["days"]):
            continue
        if c["type"] == "habit" and covered([c["pattern"].split(" @ ")[0]], c["days"], first_ok=True):
            continue
        kept.append(c)
    kept.sort(key=lambda c: (-c["score"], -c["total"], c["pattern"]))
    return kept


def _week_cols(per_week: list[int]) -> str:
    return " | ".join(str(x) for x in per_week)


def _table(title: str, weeks: int, rows: list[tuple[str, list[int], str]]) -> list[str]:
    head = " | ".join(f"W{w}" for w in range(1, weeks + 1))
    out = [f"## {title}", "", f"| Pattern | {head} | Days |", "|---|" + "---|" * weeks + "---|"]
    for pattern, per_week, days in rows:
        out.append(f"| `{pattern}` | {_week_cols(per_week)} | {days} |")
    if not rows:
        out.append("| (none) |" + " |" * weeks + " |")
    return out + [""]


# ---------------------------------------------------------------- render
SINGLE_WEEK_NOTE = ("Warning: the window is {days:g} days, a single week. Nothing below is checked across weeks, "
                    "so routines cannot be told apart from one-off bursts. Collect 14 days for a real result.")


def render(sessions: list[Session], undated: list[dict], agg: dict, candidates: list[dict],
           window_start: float, now: float, days: float, preview_chars: int, max_steps: int, top: int,
           weekly: list[dict] | None = None) -> str:
    weeks = agg["weeks"]
    fmt = "%Y-%m-%d %a %H:%M"
    per_week_sessions = Counter(s.week for s in sessions)
    out = [
        f"# Activity digest ({days:g} days)",
        "",
        f"Window: {datetime.fromtimestamp(window_start).strftime(fmt)} -> {datetime.fromtimestamp(now).strftime(fmt)} (local time)",
        "Weeks: " + ", ".join(week_name(w, days) for w in range(1, weeks + 1)) + ". Week 1 is the oldest.",
        f"Sessions: {len(sessions)} (" + ", ".join(f"W{w} {per_week_sessions[w]}" for w in range(1, weeks + 1)) + ").",
        "Secrets, card numbers, search text and sensitive sites were replaced with [REDACTED] "
        "(search result titles with [SEARCH]); the home directory is `~`.",
        "",
    ]
    if weeks < 2:
        out += [SINGLE_WEEK_NOTE.format(days=days), ""]
    out += [
        "## Event sources",
        "",
    ]
    out += [f"- {k}: {v}" for k, v in agg["sources"].most_common()]
    if undated:
        out.append(f"- undated shell history lines: {len(undated)}")
    out.append("")

    cand_rows = [(f"{c['type']}: {c['pattern']}", c["per_week"], str(c["days"])) for c in candidates[:top]]
    if weeks < 2:
        title = "Ranked candidates (single-week window: recur on several days, not checked across weeks)"
    else:
        title = "Ranked candidates (recur on several days and in more than one week)"
    out += _table(title, weeks, cand_rows)
    if weeks >= 2:
        weekly_rows = [(c["pattern"], c["per_week"], str(c["days"])) for c in (weekly or [])[:top]]
        out += _table("Weekly candidates (every week, same weekday, at most 2 days a week)", weeks, weekly_rows)

    def counter_rows(store: dict[int, Counter], prefix: str) -> list[tuple[str, list[int], str]]:
        total = Counter()
        for w in range(1, weeks + 1):
            total.update(store[w])
        rows = []
        for k, _ in total.most_common(top):
            d = agg["days_seen"].get(f"{prefix}|{k}", set())
            rows.append((k, [store[w][k] for w in range(1, weeks + 1)], str(len(d)) if d else "-"))
        return rows

    out += _table("Top actions", weeks, counter_rows(agg["signatures"], "sig"))
    out += _table("Recurring 3-step chains", weeks, counter_rows(agg["chains3"], "chain3"))
    out += _table("Co-occurring actions (within the pair window, any order)", weeks,
                  counter_rows(agg["pairs"], "pair"))

    if agg["domains"]:
        out += ["## Top web hosts", ""]
        out += [f"- {d}: {n}" for d, n in agg["domains"].most_common(top)]
        out.append("")

    if undated:
        freq = Counter(command_signature(e.get("target") or "") for e in undated)
        out += ["## Undated shell history (no timestamps; frequency only)", ""]
        out += [f"- `{k}`: {v}" for k, v in freq.most_common(top)]
        out.append("")

    out += ["## Chronological sessions", ""]
    for w in range(1, weeks + 1):
        out.append(f"### {week_name(w, days)}")
        for s in (x for x in sessions if x.week == w):
            out.append(f"[Day {s.day_index} {datetime.fromtimestamp(s.start).strftime(fmt)} "
                       f"{s.minutes:.0f}min] {', '.join(s.sources[:6])}")
            for i, e in enumerate(s.events[:max_steps], 1):
                out.append(f"  {i}. {datetime.fromtimestamp(e['ts']).strftime('%H:%M')} {describe(e, preview_chars)}")
            if len(s.events) > max_steps:
                out.append(f"  ... +{len(s.events) - max_steps} more steps")
        out.append("")
    return "\n".join(out)


# ------------------------------------------------------------------ main
def parse_jsonl(lines, warnings: list[str] | None = None) -> tuple[list[dict], dict]:
    """Events and the collector's _meta line. Malformed lines are skipped and counted in warnings."""
    events, meta = [], {}
    bad = 0
    for n, line in enumerate(lines, 1):
        line = line.strip().lstrip("\ufeff")
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            bad += 1
            continue
        if not isinstance(obj, dict):
            bad += 1
        elif "_meta" in obj:
            meta = obj["_meta"] if isinstance(obj["_meta"], dict) else {}
        elif obj.get("ts") is None or (isinstance(obj.get("ts"), (int, float)) and not isinstance(obj["ts"], bool)
                                      and math.isfinite(obj["ts"])):
            events.append(obj)
        else:
            bad += 1
    if bad and warnings is not None:
        warnings.append(f"{bad} malformed line(s) skipped")
    return events, meta


def load_jsonl(path: Path, warnings: list[str] | None = None) -> tuple[list[dict], dict]:
    """Read traces from a file, or from stdin when path is '-'."""
    if str(path) == "-":
        try:
            sys.stdin.reconfigure(encoding="utf-8-sig", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass
        before = len(warnings) if warnings is not None else 0
        out = parse_jsonl(sys.stdin, warnings)
        if os.name == "nt" and warnings is not None and len(warnings) > before:
            warnings.append("Windows PowerShell re-encodes piped text with the console code page; "
                            "pass the trace file path instead of piping it")
        return out
    with path.open(encoding="utf-8-sig", errors="replace") as fh:
        return parse_jsonl(fh, warnings)


def write_private(path: Path, text: str) -> None:
    """Write text; on POSIX the file is readable by the owner only (the digest is personal data)."""
    existed = path.parent.is_dir()
    path.parent.mkdir(parents=True, exist_ok=True)
    if os.name == "posix" and not existed:
        os.chmod(path.parent, 0o700)
    path.write_text(text, encoding="utf-8")
    if os.name == "posix":
        os.chmod(path, 0o600)


def build_digest(events: list[dict], now: float | None = None, days: float = 14, max_tokens: int = 25_000,
                 idle_gap_min: float = 10, pair_window: float = 300, min_days: int = 3) -> Digest:
    now = now or time.time()
    window_start = now - days * DAY
    weeks = week_count(days)
    dated = sorted((e for e in events if e.get("ts") is not None and window_start <= e["ts"] <= now),
                   key=lambda e: e["ts"])
    undated = [e for e in events if e.get("ts") is None and e.get("source") == "shell"]
    raw = len(dated)
    dated = collapse_duplicates(dated)
    sessions = sessionize(dated, window_start, days, idle_gap_min)
    agg = aggregates(sessions, weeks, pair_window)
    candidates = rank_candidates(agg, min_days=min_days)
    weekly = rank_weekly(agg, candidates)

    budgets = [(200, 60, 25), (140, 40, 20), (100, 25, 15), (60, 15, 12), (40, 10, 10), (24, 6, 8)]
    text = ""
    for preview, steps, top in budgets:
        text = render(sessions, undated, agg, candidates, window_start, now, days, preview, steps, top, weekly)
        if len(text) / CHARS_PER_TOKEN <= max_tokens:
            break
    if len(text) / CHARS_PER_TOKEN > max_tokens:
        text = text[: max_tokens * CHARS_PER_TOKEN] + "\n...[digest truncated to budget]"

    stats = {
        "raw_dated_events": raw,
        "collapsed_events": len(dated),
        "undated_events": len(undated),
        "sessions": len(sessions),
        "sessions_per_week": {f"week{w}": sum(s.week == w for s in sessions) for w in range(1, weeks + 1)},
        "candidates": len(candidates),
        "weekly_candidates": len(weekly),
        "single_week": weeks < 2,
    }
    return Digest(text=text, est_tokens=len(text) // CHARS_PER_TOKEN, sessions=sessions,
                  candidates=candidates + weekly, stats=stats)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Compress collected traces into a markdown digest.")
    ap.add_argument("traces", type=Path, help="JSONL from collect_traces.py, or - to read stdin")
    ap.add_argument("--out", type=Path, help="write digest here (default: stdout)")
    ap.add_argument("--json-out", type=Path, help="write ranked candidates and stats as JSON")
    ap.add_argument("--days", type=float, help="window length (default: value recorded by the collector, else 14)")
    ap.add_argument("--now", type=float, help="window end, epoch seconds (default: collection time)")
    ap.add_argument("--max-tokens", type=int, default=25_000)
    ap.add_argument("--idle-gap", type=float, default=10, help="minutes of inactivity that end a session")
    ap.add_argument("--pair-window", type=float, default=300, help="seconds for temporal co-occurrence")
    ap.add_argument("--min-days", type=int, default=3, help="distinct days a candidate must appear on")
    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass

    warnings: list[str] = []
    try:
        events, meta = load_jsonl(args.traces, warnings)
    except OSError as exc:
        print(f"error: cannot read {args.traces}: {exc.strerror or exc}", file=sys.stderr)
        return 1
    for w in warnings:
        print(f"warning: {w}", file=sys.stderr)
    if not events:
        print("warning: no events in the input; the digest will be empty", file=sys.stderr)
    days = args.days or meta.get("days") or 14
    if days <= 0:
        ap.error("--days must be greater than 0")
    now = args.now or meta.get("collected_at") or time.time()
    d = build_digest(events, now=now, days=days, max_tokens=args.max_tokens,
                     idle_gap_min=args.idle_gap, pair_window=args.pair_window, min_days=args.min_days)
    if args.out:
        write_private(args.out, d.text)
    else:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        print(d.text)
    if args.json_out:
        write_private(args.json_out, json.dumps({"stats": d.stats, "candidates": d.candidates},
                                                indent=2, ensure_ascii=False))
    print(f"digest: ~{d.est_tokens} tokens, {d.stats['sessions']} sessions, "
          f"{d.stats['candidates']} candidates, {d.stats['weekly_candidates']} weekly", file=sys.stderr)
    if d.stats["single_week"]:
        print("warning: " + SINGLE_WEEK_NOTE.format(days=days), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
