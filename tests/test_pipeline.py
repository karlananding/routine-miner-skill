"""Tests for collect -> compress -> verify. Standard library only.

Run:  python -m unittest discover -s tests -v
  or: python -m pytest tests
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import collect_traces as ct  # noqa: E402
import compress_sessions as cs  # noqa: E402
import verify_output as vo  # noqa: E402

DAY = 86_400
# Fixed window end: Wednesday 2026-12-16 18:00 local time.
NOW = datetime(2026, 12, 16, 18, 0).timestamp()
START = NOW - 14 * DAY

# Fake credentials, assembled at runtime so the source file itself does not
# look like it contains secrets (to scanners, and to verify_output.py).
FAKE_OPENAI = "sk-" + "proj-" + "abcdefghijklmnopqrstuvwxyz123456"
FAKE_BEARER = "Bear" + "er abcdefghijklmnop1234567890"
FAKE_URL_CREDS = "https://alice:" + "s3cretpw" + "@github.com/org/repo.git"
FAKE_GITHUB = "gh" + "p_" + "abcdefghijklmnopqrstuvwxyz0123456789"
FAKE_AWS = "AK" + "IA" + "ABCDEFGHIJKLMNOP"
FAKE_JWT = "ey" + "JhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abc"


def chrome_time(ts: float) -> int:
    return int((ts + ct.CHROME_EPOCH_OFFSET) * 1_000_000)


def make_chromium_db(path: Path, visits: list[tuple[float, str, str, int]], wal: bool = False) -> sqlite3.Connection:
    """Create a minimal Chromium History DB; returns the open connection."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), isolation_level=None)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE urls (id INTEGER PRIMARY KEY, url TEXT, title TEXT)")
    conn.execute("CREATE TABLE visits (id INTEGER PRIMARY KEY, url INTEGER, visit_time INTEGER, transition INTEGER)")
    for i, (ts, url, title, transition) in enumerate(visits, 1):
        conn.execute("INSERT INTO urls VALUES (?, ?, ?)", (i, url, title))
        conn.execute("INSERT INTO visits (url, visit_time, transition) VALUES (?, ?, ?)",
                     (i, chrome_time(ts), transition))
    return conn


def make_firefox_db(path: Path, visits: list[tuple[float, str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE moz_places (id INTEGER PRIMARY KEY, url TEXT, title TEXT)")
    conn.execute("CREATE TABLE moz_historyvisits (id INTEGER PRIMARY KEY, place_id INTEGER, visit_date INTEGER)")
    for i, (ts, url, title) in enumerate(visits, 1):
        conn.execute("INSERT INTO moz_places VALUES (?, ?, ?)", (i, url, title))
        conn.execute("INSERT INTO moz_historyvisits (place_id, visit_date) VALUES (?, ?)", (i, int(ts * 1e6)))
    conn.commit()
    conn.close()


class TempHome(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="rm-test-")
        self.home = Path(self._tmp) / "home"
        self.home.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)


# ------------------------------------------------------------- sqlite copy
class LockedSqliteCopyTest(TempHome):
    def test_exclusive_lock_blocks_direct_read_but_snapshot_works(self):
        db = self.home / "History"
        writer = make_chromium_db(db, [(NOW - 3600, "https://example.com/a", "A", 0)])
        writer.execute("BEGIN EXCLUSIVE")
        writer.execute("INSERT INTO urls VALUES (99, 'https://example.com/uncommitted', 'U')")
        try:
            direct = sqlite3.connect(str(db), timeout=0.1)
            with self.assertRaises(sqlite3.OperationalError):
                direct.execute("SELECT count(*) FROM urls").fetchone()
            direct.close()

            with tempfile.TemporaryDirectory() as tmp:
                conn = ct.open_snapshot(db, Path(tmp))
                rows = list(ct.read_chromium(conn, NOW - DAY))
                conn.close()
        finally:
            writer.execute("ROLLBACK")
            writer.close()
        self.assertEqual([r[1] for r in rows], ["https://example.com/a"])

    def test_wal_rows_not_yet_checkpointed_are_included(self):
        db = self.home / "History"
        writer = make_chromium_db(db, [(NOW - 7200, "https://example.com/old", "old", 0)], wal=True)
        writer.execute("INSERT INTO urls VALUES (50, 'https://example.com/new', 'new')")
        writer.execute("INSERT INTO visits (url, visit_time, transition) VALUES (50, ?, 0)", (chrome_time(NOW - 60),))
        self.assertTrue(Path(str(db) + "-wal").is_file())
        try:
            with tempfile.TemporaryDirectory() as tmp:
                conn = ct.open_snapshot(db, Path(tmp))
                urls = [r[1] for r in ct.read_chromium(conn, NOW - DAY)]
                conn.close()
        finally:
            writer.close()
        self.assertEqual(urls, ["https://example.com/old", "https://example.com/new"])

    def test_subframe_visits_skipped_and_form_submit_tagged(self):
        db = self.home / "History"
        make_chromium_db(db, [
            (NOW - 30, "https://example.com/page", "p", 0x30000000 | 1),
            (NOW - 20, "https://ads.example.net/frame", "f", 3),
            (NOW - 10, "https://example.com/form", "f", 7),
        ]).close()
        conn = sqlite3.connect(str(db))
        rows = list(ct.read_chromium(conn, NOW - DAY))
        conn.close()
        self.assertEqual([(r[1].rsplit("/", 1)[-1], r[3]) for r in rows], [("page", "visit"), ("form", "form_submit")])
        self.assertAlmostEqual(rows[0][0], NOW - 30, delta=0.01)


# ------------------------------------------------------ profile discovery
class ProfileDiscoveryTest(TempHome):
    def test_windows_layout_multiple_browsers_and_profiles(self):
        local = self.home / "AppData" / "Local"
        roaming = self.home / "AppData" / "Roaming"
        for prof in ("Default", "Profile 1", "Profile 3", "System Profile", "Guest Profile"):
            make_chromium_db(local / "Google" / "Chrome" / "User Data" / prof / "History", []).close()
        make_chromium_db(local / "Microsoft" / "Edge" / "User Data" / "Default" / "History", []).close()
        (local / "Google" / "Chrome" / "User Data" / "Crashpad").mkdir()
        make_chromium_db(roaming / "Opera Software" / "Opera Stable" / "History", []).close()
        make_firefox_db(roaming / "Mozilla" / "Firefox" / "Profiles" / "ab12.default-release" / "places.sqlite", [])
        make_firefox_db(roaming / "Mozilla" / "Firefox" / "Profiles" / "cd34.work" / "places.sqlite", [])

        found = ct.discover_browser_profiles(self.home, system="Windows", use_env=False)
        got = sorted((p["browser"], p["profile"]) for p in found)
        self.assertEqual(got, sorted([
            ("chrome", "Default"), ("chrome", "Profile 1"), ("chrome", "Profile 3"),
            ("edge", "Default"), ("opera", "Opera Stable"),
            ("firefox", "ab12.default-release"), ("firefox", "cd34.work"),
        ]))

    def test_linux_and_macos_layouts(self):
        make_chromium_db(self.home / ".config" / "google-chrome" / "Default" / "History", []).close()
        make_chromium_db(self.home / ".config" / "BraveSoftware" / "Brave-Browser" / "Profile 2" / "History", []).close()
        make_firefox_db(self.home / ".mozilla" / "firefox" / "x1.default" / "places.sqlite", [])
        linux = sorted((p["browser"], p["profile"]) for p in ct.discover_browser_profiles(self.home, "Linux", False))
        self.assertEqual(linux, [("brave", "Profile 2"), ("chrome", "Default"), ("firefox", "x1.default")])

        mac_home = Path(self._tmp) / "machome"
        base = mac_home / "Library" / "Application Support"
        make_chromium_db(base / "Google" / "Chrome" / "Profile 5" / "History", []).close()
        make_firefox_db(base / "Firefox" / "Profiles" / "z9.default" / "places.sqlite", [])
        mac = sorted((p["browser"], p["profile"]) for p in ct.discover_browser_profiles(mac_home, "Darwin", False))
        self.assertEqual(mac, [("chrome", "Profile 5"), ("firefox", "z9.default")])

    def test_collect_reads_every_profile(self):
        root = self.home / ".config" / "google-chrome"
        make_chromium_db(root / "Default" / "History", [(NOW - 100, "https://a.example.com/x", "A", 0)]).close()
        make_chromium_db(root / "Profile 1" / "History", [(NOW - 50, "https://b.example.com/y", "B", 0)]).close()
        make_firefox_db(self.home / ".mozilla" / "firefox" / "p.default" / "places.sqlite",
                        [(NOW - 10, "https://c.example.com/z", "C")])
        evs = list(ct.collect_browser(self.home, NOW - DAY, system="Linux", use_env=False))
        self.assertEqual(sorted(e["app"] for e in evs), ["chrome:Default", "chrome:Profile 1", "firefox:p.default"])

    def test_corrupt_profile_warns_and_continues(self):
        root = self.home / ".config" / "google-chrome"
        (root / "Default").mkdir(parents=True)
        (root / "Default" / "History").write_bytes(b"not a database")
        make_chromium_db(root / "Profile 1" / "History", [(NOW - 50, "https://ok.example.com/", "ok", 0)]).close()
        warnings: list[str] = []
        evs = list(ct.collect_browser(self.home, NOW - DAY, "Linux", False, warnings))
        self.assertEqual(len(evs), 1)
        self.assertTrue(any("chrome:Default" in w for w in warnings))


# --------------------------------------------------------------- redaction
class RedactionTest(unittest.TestCase):
    def test_secrets_in_commands(self):
        cases = {
            f"export OPENAI_API_KEY={FAKE_OPENAI}": "sk-proj",
            f"curl -H 'Authorization: {FAKE_BEARER}' https://api.example.com": "abcdefghijklmnop",
            "mysql --password=hunter22 -u root": "hunter22",
            f"git clone {FAKE_URL_CREDS}": "s3cretpw",
            f"echo {FAKE_GITHUB}": "gh" + "p_",
            f"aws configure set aws_access_key_id {FAKE_AWS}": FAKE_AWS,
            "DB_PASSWORD=topsecret ./run.sh": "topsecret",
            "pay 4111 1111 1111 1111 now": "4111",
            f"token {FAKE_JWT}": "eyJhbGci",
        }
        for raw, secret in cases.items():
            with self.subTest(raw=raw):
                out = ct.redact_text(raw)
                self.assertNotIn(secret, out)
                self.assertIn(ct.REDACTED, out)

    def test_email_addresses(self):
        self.assertEqual(ct.redact_text("Inbox (3) - jane.doe@corp.test - Mail"), "Inbox (3) - [EMAIL] - Mail")

    def test_non_card_numbers_survive(self):
        self.assertEqual(ct.redact_text("order 1234 5678 9012 3456"), "order 1234 5678 9012 3456")  # fails Luhn
        self.assertEqual(ct.redact_text("git log -n 20"), "git log -n 20")

    def test_home_and_personal_paths(self):
        home = r"C:\Users\alice"  # leak-check: ignore
        self.assertEqual(ct.redact_text(r"code C:\Users\alice\proj\main.py", home), r"code ~\proj\main.py")  # leak-check: ignore
        self.assertEqual(ct.redact_text("cd /Users/bob/src"), "cd /Users/<user>/src")  # leak-check: ignore
        self.assertEqual(ct.redact_text("ls /home/carol/x"), "ls /home/<user>/x")  # leak-check: ignore
        self.assertEqual(ct.redact_text(r"type D:\Users\dave\a.txt"), r"type D:\Users\<user>\a.txt")  # leak-check: ignore

    def test_urls(self):
        self.assertEqual(ct.redact_url("https://www.chase.com/accounts/123?x=1"),
                         f"https://www.chase.com/{ct.REDACTED}")
        self.assertEqual(ct.redact_url("https://app.example.com/login?next=/"),
                         f"https://app.example.com/{ct.REDACTED}")
        out = ct.redact_url("https://example.com/cb?code=abc123&page=2&access_token=zzz#frag")
        self.assertIn("page=2", out)
        self.assertNotIn("abc123", out)
        self.assertNotIn("zzz", out)
        self.assertNotIn("frag", out)

    def test_redact_event_blanks_title_on_sensitive_site(self):
        ev = {"ts": 1.0, "source": "browser", "app": "chrome:Default", "kind": "visit",
              "target": "https://mybank.com/statement", "title": "Statement for Alice, balance $5,000"}
        out = ct.redact_event(ev)
        self.assertEqual(out["title"], ct.REDACTED)
        self.assertNotIn("statement", out["target"])

    def test_collected_file_contains_no_secret(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".zsh_history").write_text(
                f": {int(NOW - 600)}:0;export GITHUB_TOKEN={FAKE_GITHUB}\n"
                f": {int(NOW - 500)}:0;cat {home}/notes.txt\n", encoding="utf-8")
            events, meta = ct.collect(home, 14, ["shell"], now=NOW, use_env=False, system="Linux")
            out = home / "out.jsonl"
            ct.write_jsonl(out, events, meta)
            text = out.read_text(encoding="utf-8")
        self.assertNotIn(FAKE_GITHUB, text)
        self.assertNotIn(str(home).replace("\\", "\\\\"), text)
        self.assertIn("cat ~/notes.txt", text)


# ------------------------------------------------------------ shell parsing
class ShellHistoryTest(unittest.TestCase):
    def test_zsh_extended_and_multiline(self):
        text = ": 1765900000:0;git status\n: 1765900010:3;for f in *; do \\\necho $f; done\nplain line\n"
        got = list(ct.parse_shell_history("zsh", text))
        self.assertEqual(got[0], (1765900000.0, "git status"))
        self.assertEqual(got[1][0], 1765900010.0)
        self.assertIn("echo $f", got[1][1])
        self.assertEqual(got[2], (None, "plain line"))

    def test_bash_with_and_without_timestamps(self):
        got = list(ct.parse_shell_history("bash", "#1765900000\nls -la\nmake build\n"))
        self.assertEqual(got, [(1765900000.0, "ls -la"), (None, "make build")])

    def test_fish(self):
        text = "- cmd: git push\n  when: 1765900000\n- cmd: echo a\\nb\n  when: 1765900100\n  paths:\n    - x\n"
        self.assertEqual(list(ct.parse_shell_history("fish", text)),
                         [(1765900000.0, "git push"), (1765900100.0, "echo a\nb")])

    def test_powershell_backtick_continuation(self):
        got = list(ct.parse_shell_history("pwsh", "Get-ChildItem `\n  -Recurse\nnpm test\n"))
        self.assertEqual(got, [(None, "Get-ChildItem `\n  -Recurse"), (None, "npm test")])

    def test_windows_psreadline_location(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            p = home / "AppData" / "Roaming" / "Microsoft" / "Windows" / "PowerShell" / "PSReadLine"
            p.mkdir(parents=True)
            (p / "ConsoleHost_history.txt").write_text("git pull\n", encoding="utf-8")
            files = ct.shell_history_files(home, "Windows", use_env=False)
        self.assertEqual([s for s, _ in files], ["pwsh"])


# ------------------------------------------------------ files + custom logs
class FilesAndCustomTest(TempHome):
    def test_recent_files_and_skips(self):
        docs = self.home / "Documents"
        (docs / "reports").mkdir(parents=True)
        (docs / "node_modules").mkdir()
        new = docs / "reports" / "q4.xlsx"
        old = docs / "reports" / "q1.xlsx"
        for f in (new, old, docs / "node_modules" / "x.js", docs / "~$lock.docx", docs / "a.tmp"):
            f.write_text("x")
        import os
        os.utime(old, (NOW - 30 * DAY, NOW - 30 * DAY))
        os.utime(new, (NOW - DAY, NOW - DAY))
        evs = list(ct.collect_files([docs], NOW - 14 * DAY))
        self.assertEqual([Path(e["target"]).name for e in evs], ["q4.xlsx"])

    def test_custom_jsonl_and_csv(self):
        jl = self.home / "app.jsonl"
        jl.write_text(json.dumps({"timestamp": "2026-12-15T09:00:00", "action": "export", "target": "report"}) + "\n"
                      + "garbage\n"
                      + json.dumps({"ts": (NOW - 60) * 1000, "source": "crm", "kind": "open"}) + "\n",
                      encoding="utf-8")
        cv = self.home / "tool.csv"
        cv.write_text("timestamp,action,target\n2026-12-14T08:00:00,deploy,site\n2020-01-01T00:00:00,old,x\n",
                      encoding="utf-8")
        warnings: list[str] = []
        evs = list(ct.collect_custom([jl, cv], NOW - 14 * DAY, warnings))
        self.assertEqual(sorted(e["kind"] for e in evs), ["deploy", "export", "open"])
        self.assertAlmostEqual([e for e in evs if e["kind"] == "open"][0]["ts"], NOW - 60, delta=0.01)
        self.assertEqual(len(warnings), 1)


# ------------------------------------------------------- week bucketing
def ev(ts: float, target: str, source: str = "shell", app: str = "zsh", kind: str = "command") -> dict:
    return {"ts": ts, "source": source, "app": app, "kind": kind, "target": target, "title": ""}


class WeekBucketingTest(unittest.TestCase):
    def test_boundaries(self):
        self.assertEqual(cs.bucket(START + 1, START, 14), (1, 1))
        self.assertEqual(cs.bucket(START + 7 * DAY - 1, START, 14), (1, 7))
        self.assertEqual(cs.bucket(START + 7 * DAY, START, 14), (2, 8))
        self.assertEqual(cs.bucket(NOW, START, 14), (2, 14))     # clamped
        self.assertEqual(cs.bucket(START - 5, START, 14), (1, 1))  # clamped
        self.assertEqual(cs.bucket(START + 20 * DAY, START, 21), (3, 21))

    def test_week_names(self):
        self.assertEqual(cs.week_name(1, 14), "Week 1 (Days 1-7)")
        self.assertEqual(cs.week_name(2, 14), "Week 2 (Days 8-14)")
        self.assertEqual(cs.week_name(2, 10), "Week 2 (Days 8-10)")

    def test_sessions_tagged_by_week(self):
        events = [ev(START + 2 * DAY, "ls"), ev(START + 9 * DAY, "ls")]
        sessions = cs.sessionize(events, START, 14)
        self.assertEqual([(s.week, s.day_index) for s in sessions], [(1, 3), (2, 10)])

    def test_idle_gap_splits_sessions(self):
        t = START + DAY
        sessions = cs.sessionize([ev(t, "a"), ev(t + 300, "b"), ev(t + 300 + 601, "c")], START, 14, idle_gap_min=10)
        self.assertEqual([len(s.events) for s in sessions], [2, 1])


# -------------------------------------------------------------- compressor
def synthetic_two_weeks() -> list[dict]:
    """Weekday 09:00 routine in both weeks + a one-off burst in week 1 only."""
    events: list[dict] = []
    for d in range(14):
        day0 = START + d * DAY
        dt = datetime.fromtimestamp(day0)
        if dt.weekday() >= 5:
            continue
        t = datetime(dt.year, dt.month, dt.day, 9, 0).timestamp()
        if not START <= t <= NOW:
            continue
        events += [
            ev(t, "git pull --ff-only"),
            ev(t + 40, "npm install"),
            ev(t + 120, "npm test"),
            ev(t + 125, "npm test"),  # immediate repeat, collapsed
            ev(t + 200, "https://github.com/org/app/pulls", "browser", "chrome:Default", "visit"),
            ev(t + 210, "https://github.com/org/app/pulls", "browser", "chrome:Default", "visit"),  # reload
        ]
    burst = START + 2 * DAY + 15 * 3600
    events += [ev(burst + i * 30, f"docker compose up svc{i}") for i in range(5)]
    events.append(ev(None, "make release"))  # type: ignore[arg-type]
    return events


class CompressorTest(unittest.TestCase):
    def test_command_signatures(self):
        self.assertEqual(cs.command_signature("sudo FOO=1 /usr/bin/git push origin main"), "cmd:git push")
        self.assertEqual(cs.command_signature("git -C repo status"), "cmd:git status")
        self.assertEqual(cs.command_signature("C:\\tools\\npm.cmd run build && echo ok"), "cmd:npm run")
        self.assertEqual(cs.command_signature("python -m pytest -q"), "cmd:python -m pytest")
        self.assertEqual(cs.command_signature("ls -la /tmp"), "cmd:ls")
        self.assertEqual(cs.command_signature('"C:\\Program Files\\Git\\bin\\git.exe" log'), "cmd:git log")
        self.assertEqual(cs.command_signature("echo 'unterminated"), "cmd:echo")

    def test_short_url_normalizes_ids(self):
        self.assertEqual(cs.short_url("https://www.github.com/org/app/pull/1234?x=1"), "github.com/org/app/pull/{id}")
        self.assertEqual(cs.short_url("https://x.io/a/550e8400-e29b-41d4-a716-446655440000/b"), "x.io/a/{id}/b")

    def test_collapse(self):
        t = START + DAY
        out = cs.collapse_duplicates([
            ev(t, "npm test"), ev(t + 1000, "npm test"),
            ev(t, "https://a.com/x", "browser", "c", "visit"), ev(t + 30, "https://a.com/x?y=1", "browser", "c", "visit"),
            ev(t + 500, "https://a.com/x", "browser", "c", "visit"),
            ev(t, "~/a.md", "file", "Documents", "file_modified"),
            ev(t + 200, "~/a.md", "file", "Documents", "file_modified"),
            ev(t + 450, "~/a.md", "file", "Documents", "file_modified"),  # within 5 min of the previous one
        ])
        self.assertEqual(sum(e["source"] == "shell" for e in out), 1)
        self.assertEqual(sum(e["source"] == "browser" for e in out), 2)
        self.assertEqual(sum(e["source"] == "file" for e in out), 1)

    def test_digest_finds_cross_week_routine_and_ignores_one_off(self):
        d = cs.build_digest(synthetic_two_weeks(), now=NOW, days=14)
        top = d.candidates[0]
        # overlapping 3-step chains with the same support are joined into one 4-step chain
        self.assertEqual(top["pattern"], "cmd:git pull > cmd:npm install > cmd:npm test > web:github.com")
        self.assertEqual(top["type"], "chain4")
        self.assertTrue(all(x > 0 for x in top["per_week"]))
        self.assertGreaterEqual(top["days"], 8)
        kinds = [(c["type"], c["pattern"]) for c in d.candidates]
        # pairs and later-step habits are explained by the chain and pruned
        self.assertFalse(any(t == "pair" for t, _ in kinds), kinds)
        self.assertIn(("habit", "cmd:git pull @ weekday 09:00"), kinds)
        self.assertNotIn(("habit", "cmd:npm test @ weekday 09:00"), kinds)
        # the week-1-only burst is not a candidate
        self.assertFalse(any("docker" in p for _, p in kinds))
        self.assertIn("Week 1 (Days 1-7)", d.text)
        self.assertIn("Week 2 (Days 8-14)", d.text)
        self.assertIn("Undated shell history", d.text)
        self.assertEqual(d.stats["undated_events"], 1)
        self.assertEqual(sum(d.stats["sessions_per_week"].values()), d.stats["sessions"])

    def test_prune_keeps_pair_with_more_support_than_chain(self):
        cands = [
            {"type": "chain3", "pattern": "a > b > c", "days": 4, "per_week": [2, 2], "total": 4, "score": 12},
            {"type": "chain3", "pattern": "b > c > d", "days": 5, "per_week": [2, 3], "total": 5, "score": 15},
            {"type": "pair", "pattern": "a + b", "days": 9, "per_week": [5, 4], "total": 9, "score": 18},
            {"type": "pair", "pattern": "b + c", "days": 4, "per_week": [2, 2], "total": 4, "score": 8},
        ]
        got = {c["pattern"] for c in cs.prune_candidates(cands)}
        # different support -> chains are not merged; a+b recurs more often than the chain, so it stays
        self.assertEqual(got, {"a > b > c", "b > c > d", "a + b"})

    def test_budget_shrinks_digest(self):
        events = []
        for i in range(1200):  # 15 min apart -> one session each
            events.append(ev(START + i * 900, f"echo {'x' * 150} {i}"))
        big = cs.build_digest(events, now=NOW, days=14, max_tokens=200_000)
        small = cs.build_digest(events, now=NOW, days=14, max_tokens=8_000)
        self.assertLess(small.est_tokens, big.est_tokens)
        self.assertLessEqual(small.est_tokens, 8_000 + 20)

    def test_cli_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            tr = Path(tmp) / "traces.jsonl"
            ct.write_jsonl(tr, synthetic_two_weeks(), {"collected_at": NOW, "days": 14})
            out, js = Path(tmp) / "digest.md", Path(tmp) / "c.json"
            self.assertEqual(cs.main([str(tr), "--out", str(out), "--json-out", str(js)]), 0)
            data = json.loads(js.read_text(encoding="utf-8"))
            self.assertTrue(out.read_text(encoding="utf-8").startswith("# Activity digest (14 days)"))
            self.assertGreater(len(data["candidates"]), 0)


# -------------------------------------------------------------- verification
GOOD_REPORT = """# Routine report

## Summary

- 1 routine.

## Candidates

| # | Routine | Evidence | Frequency | Est. time/week | Class | Output |
|---|---|---|---|---|---|---|
| 1 | Morning sync | chain3 `cmd:git pull > cmd:npm test` | weekdays | 20 min | Full | `automations/sync.py` |
| 2 | Dashboards | web visits | daily | 10 min | None | reading is the work |

## Implementation blueprints

### 1. Morning sync

## Not automated

| Pattern | Why |
|---|---|
"""


class VerifyTest(TempHome):
    def test_python_compile(self):
        good = self.home / "ok.py"
        bad = self.home / "bad.py"
        good.write_text("import sys\nprint(sys.argv)\n")
        bad.write_text("def f(:\n  pass\n")
        self.assertEqual(vo.check_code(good).status, "pass")
        r = vo.check_code(bad)
        self.assertEqual(r.status, "fail")
        self.assertIn("line 1", r.detail)

    def test_json_and_unknown(self):
        (self.home / "a.json").write_text("{bad")
        (self.home / "a.xyz").write_text("x")
        self.assertEqual(vo.check_code(self.home / "a.json").status, "fail")
        self.assertEqual(vo.check_code(self.home / "a.xyz").status, "skip")

    def test_leak_scan(self):
        bad = (
            'ROOT = r"C:\\Users\\alice\\Documents"\n'  # leak-check: ignore
            'OTHER = "/Users/bob/src"\n'  # leak-check: ignore
            'API_KEY = "abcd1234efgh5678"\n'  # leak-check: ignore
            'contact = "alice.smith@corp.com"\n'  # leak-check: ignore
            'key = "sk-ant-abcdefghijklmnopqrstuvwxyz"\n'  # leak-check: ignore
            'host = "workstation-42"\n'
        )
        found = vo.scan_text(bad, extra_names=["workstation-42"])
        joined = " ".join(found)
        for needle in ("personal path 'C:\\Users\\alice'", "/Users/bob", "hard-coded API_KEY",  # leak-check: ignore
                       "e-mail", "secret-like", "workstation-42"):
            self.assertIn(needle, joined)

    def test_leak_scan_allows_portable_code(self):
        ok = (
            "from pathlib import Path\n"
            "ROOT = Path.home() / 'Documents'\n"
            "TOKEN = os.environ['API_TOKEN']\n"
            'password = "<your-password>"\n'
            "# see /Users/<user>/Library or C:\\Users\\Public\n"
            "author = noreply@example.com\n"
        )
        self.assertEqual(vo.scan_text(ok, extra_names=[]), [])

    def test_repo_skill_md_is_valid(self):
        results = vo.check_skill(ROOT / "SKILL.md")
        self.assertEqual([r.status for r in results if r.status == "fail"], [], results[0].detail)

    def test_skill_validator_rejects_bad_frontmatter(self):
        s = self.home / "SKILL.md"
        s.write_text("no frontmatter\n")
        self.assertEqual(vo.check_skill(s)[0].status, "fail")
        s.write_text("---\nname: Bad_Name\ndescription: does <stuff>\n---\nUse `scripts/missing.py`.\n")
        detail = vo.check_skill(s)[0].detail
        self.assertIn("lowercase", detail)
        self.assertIn("< or >", detail)
        self.assertIn("scripts/missing.py", detail)
        s.write_text("---\nname: my-skill\ndescription: >\n  Folded description\n  over two lines.\n---\nBody.\n")
        self.assertEqual(vo.check_skill(s)[0].status, "pass")

    def test_report_and_output_dir(self):
        out = self.home / "routine-miner-output"
        (out / "automations").mkdir(parents=True)
        (out / "report.md").write_text(GOOD_REPORT, encoding="utf-8")
        self.assertIn("output file not found", vo.check_report(out / "report.md").detail)
        (out / "automations" / "sync.py").write_text("import subprocess\nsubprocess.run(['git', 'pull'])\n")
        self.assertEqual(vo.check_report(out / "report.md").status, "pass")
        results = vo.check_dir(out, extra_names=[])
        self.assertTrue(all(r.status == "pass" for r in results), [r.line() for r in results])

        (out / "automations" / "leaky.py").write_text('BASE = "/home/dave/data"\n')  # leak-check: ignore
        self.assertTrue(any(r.status == "fail" and r.check == "leaks" for r in vo.check_dir(out, extra_names=[])))

    def test_report_rejects_bad_class_and_missing_sections(self):
        r = self.home / "report.md"
        r.write_text(GOOD_REPORT.replace("| None |", "| Maybe |").replace("## Not automated", "## Other"),
                     encoding="utf-8")
        detail = vo.check_report(r).detail
        self.assertIn("Class 'Maybe'", detail)
        self.assertIn("## Not automated", detail)


# --------------------------------------------------------------- end to end
class EndToEndTest(TempHome):
    def test_collect_compress_verify(self):
        hist = []
        for d in range(14):
            t = START + d * DAY + 9 * 3600
            hist += [f": {int(t)}:0;git pull", f": {int(t + 30)}:0;npm install", f": {int(t + 90)}:0;npm test"]
        (self.home / ".zsh_history").write_text("\n".join(hist) + "\n", encoding="utf-8")
        root = self.home / ".config" / "google-chrome" / "Default" / "History"
        make_chromium_db(root, [(START + d * DAY + 9 * 3600 + 120, "https://ci.example.com/builds/12", "CI", 1)
                                for d in range(14)]).close()
        out = self.home / ".routine-miner" / "traces.jsonl"
        with tempfile.TemporaryDirectory() as cwd:
            old = Path.cwd()
            import os
            os.chdir(cwd)
            try:
                rc = ct.main(["--home", str(self.home), "--sources", "shell,browser", "--now", str(NOW),
                              "--platform", "Linux",
                              "--out", str(out)])
            finally:
                os.chdir(old)
        self.assertEqual(rc, 0)
        events, meta = cs.load_jsonl(out)
        self.assertEqual(meta["counts"], {"shell": 42, "browser": 14})
        d = cs.build_digest(events, now=meta["collected_at"], days=meta["days"])
        self.assertTrue(any("cmd:npm test" in c["pattern"] and "web:ci.example.com" in c["pattern"]
                            for c in d.candidates))
        digest = self.home / "digest.md"
        digest.write_text(d.text, encoding="utf-8")
        self.assertEqual(vo.check_leaks(digest, extra_names=[]).status, "pass")



# ----------------------------------------------------- hardening (2nd round)
class SensitiveSiteTest(unittest.TestCase):
    def tearDown(self) -> None:
        ct.EXTRA_SENSITIVE_DOMAINS[:] = []

    def test_sign_in_subdomains(self):
        for url in ("https://login.icims.com/oauth?nonce=abc123&ticket=t-999",
                    "https://signin-us.ultipro.com/x?nonce=zz11",
                    "https://sso.corp.example/saml", "https://auth.example.com/", "https://accounts.spotify.com/en/",
                    "https://oauth.example.org/authorize?client_id=1"):
            with self.subTest(url=url):
                host = url.split("/")[2]
                self.assertEqual(ct.redact_url(url), f"https://{host}/{ct.REDACTED}")
        self.assertFalse(ct.is_sensitive_url("https://authors.example.com/books"))
        self.assertFalse(ct.is_sensitive_url("https://login"))  # single label, not a sign-in subdomain

    def test_government_benefits_and_health(self):
        for url in ("https://unemployment.example.gov/claim/status", "https://claims.state.ca.us/weekly/certify",
                    "https://www.gov.uk/universal-credit", "https://www.hometax.go.kr/x",
                    "https://benefits.example.com/apply", "https://mychart.examplehealth.org/MyChart/Messages",
                    "https://www.myuhc.com/claims", "https://www.irs.gov/refunds"):
            with self.subTest(url=url):
                self.assertTrue(ct.is_sensitive_url(url))
                out = ct.redact_event({"ts": 1.0, "source": "browser", "app": "chrome:Default", "kind": "visit",
                                       "target": url, "title": "Weekly certification for Alice"})
                self.assertEqual(out["title"], ct.REDACTED)
                self.assertTrue(out["target"].endswith("/" + ct.REDACTED))
        self.assertFalse(ct.is_sensitive_url("https://govtech.example.com/blog"))

    def test_extra_sensitive_domains_option(self):
        url = "https://portal.myemployer.example/payroll/2026-12"
        self.assertFalse(ct.is_sensitive_url(url))
        with tempfile.TemporaryDirectory() as tmp:
            ct.collect(Path(tmp), 14, [], now=NOW, use_env=False, sensitive_domains=["myemployer.example"])
        self.assertEqual(ct.redact_url(url), f"https://portal.myemployer.example/{ct.REDACTED}")

    def test_query_keys(self):
        out = ct.redact_url("https://example.com/cb?nonce=n1n1n1&ticket=t2t2&csrf=c3c3&xsrf_token=x4x4"
                            "&state=s5s5&session_id=d6d6&sid=e7e7&auth=f8f8&page=2&side=left")
        for v in ("n1n1n1", "t2t2", "c3c3", "x4x4", "s5s5", "d6d6", "e7e7", "f8f8"):
            self.assertNotIn(v, out)
        self.assertIn("page=2", out)
        self.assertIn("side=left", out)

    def test_search_text_and_title(self):
        ev0 = {"ts": 1.0, "source": "browser", "app": "chrome:Default", "kind": "visit",
               "target": "https://www.google.com/search?q=divorce+lawyer+near+me&oq=divorce&ved=0ahUKEw&ei=abc"
                         "&gs_lcrp=EgZjaHJvbWU&sca_esv=123&sclient=gws-wiz&utm_source=x&hl=en",
               "title": "divorce lawyer near me - Google Search"}
        out = ct.redact_event(ev0)
        self.assertNotIn("divorce", out["target"] + out["title"])
        self.assertEqual(out["title"], ct.SEARCH_TITLE)
        for k in ("oq=", "ved=", "ei=", "gs_lcrp=", "sca_esv=", "sclient=", "utm_source="):
            self.assertNotIn(k, out["target"])
        self.assertIn("hl=en", out["target"])
        yt = ct.redact_url("https://www.youtube.com/results?search_query=kpop+dance&fbclid=1&gclid=2")
        self.assertNotIn("kpop", yt)
        self.assertNotIn("fbclid", yt)
        # a page without search text keeps its title
        plain = ct.redact_event(dict(ev0, target="https://docs.python.org/3/?q=", title="Python docs"))
        self.assertEqual(plain["title"], "Python docs")

    def test_file_urls_become_file_events(self):
        self.assertEqual(ct.file_url_to_path("file:///C:/Users/alice/My%20Docs/a.pdf"),  # leak-check: ignore
                         "C:/Users/alice/My Docs/a.pdf")  # leak-check: ignore
        self.assertEqual(ct.file_url_to_path("file:///home/bob/x.html"), "/home/bob/x.html")  # leak-check: ignore
        self.assertEqual(ct.file_url_to_path("file://server/share/r.pdf"), "//server/share/r.pdf")
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            db = home / ".config" / "google-chrome" / "Default" / "History"
            make_chromium_db(db, [(NOW - 100, f"file:///{home.as_posix().lstrip('/')}/Documents/plan.pdf", "plan.pdf", 1),
                                  (NOW - 50, "https://example.com/", "Example", 1)]).close()
            events, _ = ct.collect(home, 14, ["browser"], now=NOW, use_env=False, system="Linux")
        kinds = sorted((e["source"], e["kind"]) for e in events)
        self.assertEqual(kinds, [("browser", "visit"), ("file", "file_opened")])
        f = [e for e in events if e["source"] == "file"][0]
        self.assertEqual(f["target"], "~/Documents/plan.pdf")
        self.assertEqual(cs.signature(f), "file:.pdf@Documents")


class CollectorEdgeCaseTest(TempHome):
    def test_empty_home_exits_cleanly(self):
        out = self.home / "out" / "traces.jsonl"
        rc = ct.main(["--home", str(self.home), "--platform", "Windows", "--now", str(NOW), "--out", str(out)])
        self.assertEqual(rc, 0)
        events, meta = cs.load_jsonl(out)
        self.assertEqual(events, [])
        text = " ".join(meta["warnings"])
        self.assertIn("no bash, zsh, fish or PowerShell history", text)
        self.assertIn("no Chromium, Firefox or Safari profile", text)
        self.assertIn("no Documents, Desktop or Downloads", text)
        d = cs.build_digest(events, now=NOW, days=14)
        self.assertIn("# Activity digest", d.text)

    def test_list_profiles_none(self):
        import contextlib, io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = ct.main(["--home", str(self.home), "--platform", "Linux", "--list-profiles"])
        self.assertEqual(rc, 0)
        self.assertIn("no browser profiles found", buf.getvalue())

    def test_default_out_is_temp_dir(self):
        self.assertEqual(ct.default_work_dir(), Path(tempfile.gettempdir()) / "routine-miner")

    def test_custom_log_edge_cases(self):
        empty = self.home / "empty.jsonl"
        empty.write_text("", encoding="utf-8")
        bad = self.home / "bad.jsonl"
        bad.write_text('{"ts": 1\n[1,2]\n{"action": "no-time"}\n', encoding="utf-8")
        nocol = self.home / "nocol.csv"
        nocol.write_text("action,target\nexport,report\n", encoding="utf-8")
        bom = self.home / "excel.csv"  # Excel "CSV UTF-8" adds a BOM to the first header
        bom.write_text("\ufeffTimestamp,Action,Target\n2026-12-15T09:00:00,export,리포트\n", encoding="utf-8")
        missing = self.home / "missing.jsonl"
        warnings: list[str] = []
        evs = list(ct.collect_custom([empty, bad, nocol, bom, missing], NOW - 14 * DAY, warnings))
        self.assertEqual([(e["kind"], e["target"]) for e in evs], [("export", "리포트")])
        text = "\n".join(warnings)
        self.assertIn("empty.jsonl: empty file", text)
        self.assertIn("bad.jsonl:1: not JSON", text)
        self.assertIn("bad.jsonl: 1 row(s) without a readable timestamp", text)
        self.assertIn("nocol.csv: no timestamp/ts/time column", text)
        self.assertIn("missing.jsonl", text)

    def test_log_implies_custom_source(self):
        log = self.home / "deploys.jsonl"
        log.write_text(json.dumps({"ts": NOW - 60, "source": "ci", "action": "deploy"}) + "\n", encoding="utf-8")
        out = self.home / "t.jsonl"
        rc = ct.main(["--home", str(self.home), "--platform", "Linux", "--now", str(NOW), "--sources", "shell",
                      "--custom-log", str(log), "--out", str(out)])
        self.assertEqual(rc, 0)
        events, meta = cs.load_jsonl(out)
        self.assertEqual(meta["counts"].get("custom"), 1)

    def test_unicode_round_trip(self):
        (self.home / ".zsh_history").write_text(
            f": {int(NOW - 900)}:0;cp 보고서.xlsx 결과/\n: {int(NOW - 800)}:0;echo 日本語 café\n", encoding="utf-8")
        db = self.home / ".config" / "google-chrome" / "Default" / "History"
        make_chromium_db(db, [(NOW - 700, "https://ko.wikipedia.org/wiki/%EC%84%9C%EC%9A%B8", "서울 - 위키백과", 1)]).close()
        out = self.home / "t.jsonl"
        self.assertEqual(ct.main(["--home", str(self.home), "--platform", "Linux", "--now", str(NOW),
                                  "--sources", "shell,browser", "--out", str(out)]), 0)
        events, meta = cs.load_jsonl(out)
        targets = " ".join(e["target"] + e["title"] for e in events)
        for word in ("보고서", "日本語", "café", "서울"):
            self.assertIn(word, targets)
        digest = self.home / "d.md"
        self.assertEqual(cs.main([str(out), "--out", str(digest)]), 0)
        self.assertIn("보고서", digest.read_text(encoding="utf-8"))
        self.assertEqual(vo.check_leaks(digest, extra_names=[]).status, "pass")


class CompressorEdgeCaseTest(TempHome):
    def test_stdin_and_malformed_lines(self):
        import io
        lines = ["\ufeff" + json.dumps({"_meta": {"collected_at": NOW, "days": 14}}),
                 "not json", "[1]", json.dumps({"ts": "yesterday", "source": "shell"}),
                 json.dumps(ev(NOW - 3600, "git status"))]
        old = sys.stdin
        sys.stdin = io.StringIO("\n".join(lines) + "\n")
        try:
            warnings: list[str] = []
            events, meta = cs.load_jsonl(Path("-"), warnings)
        finally:
            sys.stdin = old
        self.assertEqual(len(events), 1)
        self.assertEqual(meta["days"], 14)
        self.assertEqual(warnings[0], "3 malformed line(s) skipped")

    def test_missing_input_file(self):
        self.assertEqual(cs.main([str(self.home / "nope.jsonl")]), 1)

    def test_weekly_cadence(self):
        events = synthetic_two_weeks()
        fridays = [d for d in range(14) if datetime.fromtimestamp(START + d * DAY).weekday() == 4]
        self.assertEqual(len(fridays), 2)
        for d in fridays:
            dt = datetime.fromtimestamp(START + d * DAY)
            t = datetime(dt.year, dt.month, dt.day, 16, 0).timestamp()
            events += [ev(t, "https://billing.example.com/invoices", "browser", "chrome:Default", "visit"),
                       ev(t + 60, "~/Downloads/invoices/inv.pdf", "file", "Downloads", "file_modified")]
        d = cs.build_digest(events, now=NOW, days=14)
        weekly = [c for c in d.candidates if c["type"] == "weekly"]
        self.assertEqual(len(weekly), 1, weekly)
        self.assertEqual(weekly[0]["pattern"], "web:billing.example.com > file:.pdf@invoices @ Fri ~16:00")
        self.assertEqual(weekly[0]["per_week"], [1, 1])
        self.assertIn("## Weekly candidates", d.text)
        # daily routines are not weekly candidates
        self.assertFalse(any("git pull" in c["pattern"] for c in weekly))

    def test_weekly_merges_chains_and_ignores_everyday_noise(self):
        events: list[dict] = []
        for d in range(14):
            dt = datetime.fromtimestamp(START + d * DAY)
            day = datetime(dt.year, dt.month, dt.day).timestamp()
            # everyday browsing at 21:00 on every day
            for i, h in enumerate(("search.example.com", "video.example.com", "search.example.com")):
                events.append(ev(day + 21 * 3600 + i * 60, f"https://{h}/", "browser", "chrome:Default", "visit"))
            if dt.weekday() == 6:  # Sunday benefits certification, four steps
                t0 = day + 10 * 3600
                for i, (url, kind) in enumerate((("https://claims.example.org/", "visit"),
                                                 ("https://pay.example.org/start", "visit"),
                                                 ("https://pay.example.org/submit", "form_submit"),
                                                 ("https://receipts.example.org/", "visit"))):
                    events.append(ev(t0 + i * 60, url, "browser", "chrome:Default", kind))
        weekly = [c for c in cs.build_digest(events, now=NOW, days=14).candidates if c["type"] == "weekly"]
        self.assertEqual([c["pattern"] for c in weekly],
                         ["web:claims.example.org > web:pay.example.org > submit:pay.example.org > "
                          "web:receipts.example.org @ Sun ~10:00"])

    def test_single_week_warning(self):
        events = [e for e in synthetic_two_weeks() if e["ts"] is None or e["ts"] >= NOW - 7 * DAY]
        d = cs.build_digest(events, now=NOW, days=7)
        self.assertTrue(d.stats["single_week"])
        self.assertIn("Warning: the window is 7 days, a single week", d.text)
        self.assertIn("not checked across weeks", d.text)
        self.assertNotIn("in more than one week", d.text)
        two = cs.build_digest(synthetic_two_weeks(), now=NOW, days=14)
        self.assertFalse(two.stats["single_week"])
        self.assertNotIn("Warning: the window", two.text)

    def test_undated_custom_rows_not_shown_as_shell(self):
        events = [ev(NOW - 60, "ls"), {"ts": None, "source": "custom", "app": "crm", "kind": "export", "target": ""}]
        d = cs.build_digest(events, now=NOW, days=14)
        self.assertNotIn("Undated shell history", d.text)


class VerifierEdgeCaseTest(TempHome):
    def test_utf8_bom_python_json_and_skill(self):
        py = self.home / "bom.py"
        py.write_bytes(b"\xef\xbb\xbfprint('ok')\n")
        js = self.home / "bom.json"
        js.write_bytes(b'\xef\xbb\xbf{"a": 1}')
        self.assertEqual(vo.check_code(py).status, "pass")
        self.assertEqual(vo.check_code(js).status, "pass")
        skill = self.home / "SKILL.md"
        skill.write_bytes(b"\xef\xbb\xbf---\nname: demo\ndescription: Demo skill.\n---\n\nBody.\n")
        self.assertEqual(vo.check_skill(skill)[0].status, "pass")

    def test_utf16_leak_is_caught(self):
        leak = r"$root = 'C:\Users\alice\Desktop'" + "\n"  # leak-check: ignore
        le = self.home / "le.ps1"
        le.write_bytes(b"\xff\xfe" + leak.encode("utf-16-le"))
        be = self.home / "be.ps1"
        be.write_bytes(b"\xfe\xff" + leak.encode("utf-16-be"))
        nobom = self.home / "nobom.txt"
        nobom.write_bytes(leak.encode("utf-16-le"))
        for f in (le, be, nobom):
            with self.subTest(f=f.name):
                r = vo.check_leaks(f, extra_names=[])
                self.assertEqual(r.status, "fail")
                self.assertIn("personal path", r.detail)

    def test_undecodable_file_fails(self):
        f = self.home / "latin1.md"
        f.write_bytes("caf\xe9 C:\\Users\\alice".encode("latin-1"))  # leak-check: ignore
        r = vo.check_leaks(f, extra_names=[])
        self.assertEqual(r.status, "fail")
        self.assertIn("not valid UTF-8", r.detail)

    def test_glob_and_missing_patterns(self):
        for name in ("a.py", "b.py"):
            (self.home / name).write_text("x = 1\n", encoding="utf-8")
        files, missing = vo.expand_paths([self.home / "*.py", self.home / "*.zzz"])
        self.assertEqual([f.name for f in files], ["a.py", "b.py"])
        self.assertEqual(len(missing), 1)
        self.assertEqual(vo.main(["code", str(self.home / "*.py")]), 0)
        self.assertEqual(vo.main(["code", str(self.home / "*.zzz")]), 1)

    def test_skill_directory_and_fenced_refs(self):
        d = self.home / "demo"
        (d / "scripts").mkdir(parents=True)
        (d / "scripts" / "run.py").write_text("print(1)\n", encoding="utf-8")
        body = "---\nname: demo\ndescription: Demo.\n---\n\n```\npython \"$SKILL_DIR/scripts/run.py\"\n```\n"
        (d / "SKILL.md").write_text(body, encoding="utf-8")
        self.assertEqual(vo.check_skill(d)[0].status, "pass")
        (d / "SKILL.md").write_text(body.replace("run.py", "gone.py"), encoding="utf-8")
        r = vo.check_skill(d)[0]
        self.assertEqual(r.status, "fail")
        self.assertIn("scripts/gone.py", r.detail)
        self.assertEqual(vo.check_skill(self.home / "nothing")[0].status, "fail")

    def test_git_bash_and_wsl_paths(self):
        found = vo.scan_text("cd /c/Users/alice/x && ls /mnt/d/Users/bob", extra_names=[])  # leak-check: ignore
        self.assertEqual(len([f for f in found if "personal path" in f]), 2)
        self.assertEqual(vo.scan_text("cd /c/Users/<user>/x", extra_names=[]), [])

    def test_all_on_missing_dir(self):
        self.assertEqual(vo.check_dir(self.home / "nope")[0].status, "fail")

    def test_repo_passes_its_own_leak_scan(self):
        files = [ROOT / "README.md", ROOT / "SKILL.md", *sorted((ROOT / "references").glob("*.md")),
                 *sorted((ROOT / "scripts").glob("*.py")), *sorted((ROOT / "tests").glob("*.py"))]
        failed = [r.line() for r in (vo.check_leaks(f, extra_names=[]) for f in files) if r.status != "pass"]
        self.assertEqual(failed, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
