#!/usr/bin/env python3
"""Collect local activity traces into one redacted JSONL file.

Standard library only. Runs on Windows, macOS and Linux. Reads, never writes,
the user's own data sources:

* shell history: bash, zsh, fish, PowerShell (PSReadLine)
* browser history: Chromium-family profiles (Chrome, Edge, Brave, Vivaldi,
  Opera, Chromium), Firefox profiles, Safari (macOS, needs Full Disk Access)
* files: recently modified files under a few roots (default: Documents,
  Desktop, Downloads)
* custom logs: JSONL or CSV files with a ``timestamp`` column

Browser databases are locked while the browser runs, so each one is copied
(with its -wal / -journal sidecar) into a temp directory and read from there.

Every event passes through ``redact_event`` before it is written: secrets,
card numbers, tokens and sensitive URLs are replaced with ``[REDACTED]`` and
e-mail addresses become ``[EMAIL]`` and the home directory is rewritten
to ``~``.

Output schema, one JSON object per line::

    {"ts": 1765900000.0 | null, "source": "shell|browser|file|custom",
     "app": "zsh", "kind": "command", "target": "git status", "title": ""}

``ts`` is null when the source has no timestamps (plain bash history without
HISTTIMEFORMAT, PowerShell history). Those lines are still useful for
frequency counts but cannot be placed in a week.

Example::

    python3 scripts/collect_traces.py --days 14 --out /tmp/routine-miner/traces.jsonl
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import platform
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Iterable, Iterator
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

DAY = 86_400
REDACTED = "[REDACTED]"
CHROME_EPOCH_OFFSET = 11_644_473_600  # seconds between 1601-01-01 and 1970-01-01
SAFARI_EPOCH_OFFSET = 978_307_200  # seconds between 1970-01-01 and 2001-01-01

# ---------------------------------------------------------------- redaction
SENSITIVE_DOMAINS = (
    "paypal.com", "venmo.com", "wise.com", "revolut.com", "stripe.com",
    "squareup.com", "cash.app", "payoneer.com",
    "chase.com", "bankofamerica.com", "wellsfargo.com", "citi.com",
    "capitalone.com", "americanexpress.com", "discover.com", "usbank.com",
    "schwab.com", "fidelity.com", "vanguard.com", "hsbc.com", "barclays.co.uk",
    "coinbase.com", "binance.com", "kraken.com",
    "accounts.google.com", "login.microsoftonline.com", "login.live.com",
    "account.microsoft.com", "appleid.apple.com", "okta.com", "auth0.com",
    "onelogin.com", "duosecurity.com", "1password.com", "bitwarden.com",
    "lastpass.com", "irs.gov", "ssa.gov",
    # health insurers, patient portals, labs and pharmacies
    "mychart.com", "mychart.org", "kp.org", "followmyhealth.com", "healow.com", "athenahealth.com",
    "patientportal.com", "onemedical.com", "zocdoc.com", "teladoc.com", "myuhc.com", "uhc.com",
    "aetna.com", "cigna.com", "anthem.com", "bcbs.com", "humana.com", "labcorp.com",
    "questdiagnostics.com", "goodrx.com", "healthcare.gov", "nhs.uk",
)
SENSITIVE_HOST_KEYWORDS = ("bank", "banking", "creditunion", "brokerage", "mychart", "patientportal",
                           "unemployment", "benefits")
# first DNS label of sign-in hosts: login.example.com, signin-us.example.com, sso.corp.example
SENSITIVE_HOST_LABELS = ("login", "sso", "auth", "accounts", "oauth")
SENSITIVE_HOST_LABEL_PREFIXES = ("signin", "login")
# government and state portals: *.gov, *.gov.uk, *.go.kr, *.state.nj.us, *.mil
GOV_HOST = re.compile(r"(?:^|\.)(?:gov|mil)(?:\.[a-z]{2})?$|(?:^|\.)go\.(?:kr|jp)$|(?:^|\.)state\.[a-z]{2}\.us$")
SENSITIVE_PATH_KEYWORDS = (
    "/login", "/signin", "/sign-in", "/password", "/reset-password",
    "/2fa", "/mfa", "/oauth", "/checkout/payment", "/billing/payment",
)
SENSITIVE_QUERY_KEYS = re.compile(
    r"(token|key|secret|password|passwd|pwd|auth|session|sig|signature|code|state|otp"
    r"|nonce|ticket|csrf|xsrf|saml|assertion|jwt|credential)|(?:^|_)sid$", re.I
)
# search text: what the user typed into a search box
SEARCH_QUERY_KEYS = {"q", "query", "search_query", "search", "keywords", "p", "wd", "text"}
# tracking and session-noise parameters: dropped entirely
TRACKING_KEYS = {
    "ved", "ei", "gs_lcrp", "gs_lp", "gs_ssp", "oq", "aqs", "sclient", "sca_esv", "sca_upv", "sxsrf",
    "iflsig", "uact", "rlz", "sourceid", "ie", "bih", "biw", "dpr", "fbclid", "gclid", "dclid",
    "gbraid", "wbraid", "msclkid", "yclid", "mc_cid", "mc_eid", "igshid", "_ga", "_gl", "trk",
    "trackingid", "refid", "lipi", "ebp", "spm", "pvq", "adurl", "nclid", "mstk", "srsltid",
    "gad_source", "gad_campaignid", "_hsenc", "_hsmi", "mkt_tok",
}
# set from --sensitive-domains; matched like SENSITIVE_DOMAINS
EXTRA_SENSITIVE_DOMAINS: list[str] = []

SECRET_PATTERNS: list[re.Pattern] = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}(?:\.[A-Za-z0-9_-]+)?"),  # JWT
    re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}"),           # OpenAI / Anthropic style
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),                        # Google API key
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b"),      # GitHub
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b"),                     # GitLab
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),                     # AWS access key id
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"),                  # Slack
    re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}\b"),   # Stripe
    re.compile(r"\bnpm_[A-Za-z0-9]{36}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}", re.I),
    re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),                             # US SSN
    re.compile(r"\b\d{6}-[1-4]\d{6}\b"),                              # KR resident number
    # credentials embedded in a URL: the user and password before '@'
    re.compile(r"(?<=://)[^/\s:@]+:[^/\s@]+(?=@)"),  # leak-check: ignore
]

# NAME=value / --password value / -p value style secrets (keeps the key name)
KV_SECRET = re.compile(
    r"(?i)\b([A-Z0-9_]*(?:api[_-]?key|access[_-]?key|secret|token|passwd|password|pwd|credential)[A-Z0-9_]*)"
    r"(\s*[:=]\s*)(['\"]?)[^\s'\"&]{3,}\3"
)
FLAG_SECRET = re.compile(
    r"(?i)(--(?:password|passwd|token|api-key|apikey|secret|client-secret|auth)(?:=|\s+))(['\"]?)[^\s'\"]+\2"
)
EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
EMAIL_TOKEN = "[EMAIL]"
CARD_CANDIDATE = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")
PERSONAL_PATH = [
    (re.compile(r"(?i)\b([A-Z]:[\\/]+Users[\\/]+)(?!<user>|Public\b|Default\b)[^\\/\s\"']+"), r"\1<user>"),
    (re.compile(r"(/Users/)(?!<user>|Shared\b)[^/\s\"']+"), r"\1<user>"),
    (re.compile(r"(/home/)(?!<user>)[^/\s\"']+"), r"\1<user>"),
]


def luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


def redact_text(text: str | None, home: str | None = None) -> str | None:
    """Replace secrets and personal path segments inside free text."""
    if not text:
        return text
    out = text
    if home:
        for variant in {home, home.replace("\\", "/"), home.replace("/", "\\")}:
            if len(variant) > 3:
                out = re.sub(re.escape(variant) + r"(?=$|[\\/\s\"'])", "~", out, flags=re.I)
    for pat in SECRET_PATTERNS:
        out = pat.sub(REDACTED, out)
    out = KV_SECRET.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", out)
    out = FLAG_SECRET.sub(lambda m: f"{m.group(1)}{REDACTED}", out)

    def _card(m: re.Match) -> str:
        digits = re.sub(r"\D", "", m.group(0))
        return REDACTED if 13 <= len(digits) <= 19 and luhn_ok(digits) else m.group(0)

    out = CARD_CANDIDATE.sub(_card, out)
    out = EMAIL.sub(EMAIL_TOKEN, out)  # mail and calendar tabs put the address in the title
    for pat, repl in PERSONAL_PATH:
        out = pat.sub(repl, out)
    return out


def _domain_match(host: str, domains: Iterable[str]) -> bool:
    for d in domains:
        d = d.strip().lower().lstrip(".")
        if d and (host == d or host.endswith("." + d)):
            return True
    return False


def is_sensitive_host(host: str) -> bool:
    host = host.lower().rstrip(".")
    if not host:
        return False
    if _domain_match(host, SENSITIVE_DOMAINS) or _domain_match(host, EXTRA_SENSITIVE_DOMAINS):
        return True
    if any(k in host for k in SENSITIVE_HOST_KEYWORDS):
        return True
    first = host.split(".", 1)[0]
    if host.count(".") >= 1 and (first in SENSITIVE_HOST_LABELS or first.startswith(SENSITIVE_HOST_LABEL_PREFIXES)):
        return True
    return bool(GOV_HOST.search(host))


def is_sensitive_url(url: str) -> bool:
    try:
        p = urlsplit(url)
        host = (p.hostname or "").lower()
    except ValueError:
        return False
    if not host:
        return False
    if is_sensitive_host(host):
        return True
    path = (p.path or "").lower()
    return any(k in path for k in SENSITIVE_PATH_KEYWORDS)


def _clean_url(url: str) -> tuple[str, bool, bool]:
    """(redacted url, sensitive site, search text removed)."""
    try:
        p = urlsplit(url)
        host = p.hostname or ""
        port = p.port
    except ValueError:
        return redact_text(url) or "", False, False
    if p.scheme not in ("http", "https"):
        return redact_text(url) or "", False, False
    if port:
        host = f"{host}:{port}"
    if is_sensitive_url(url):
        return f"{p.scheme}://{host}/{REDACTED}", True, False
    query, searched = [], False
    for k, v in parse_qsl(p.query, keep_blank_values=True):
        lk = k.lower()
        if lk in TRACKING_KEYS or lk.startswith("utm_"):
            continue
        if lk in SEARCH_QUERY_KEYS:
            searched = searched or bool(v.strip())
            query.append((k, REDACTED if v else v))
        elif SENSITIVE_QUERY_KEYS.search(k):
            query.append((k, REDACTED))
        else:
            query.append((k, v))
    clean = urlunsplit((p.scheme, host, p.path, urlencode(query, safe="[]"), ""))
    return redact_text(clean) or "", False, searched


def redact_url(url: str | None) -> str | None:
    """Drop secret query values, search text, tracking parameters, fragments and user:pass.

    Sensitive sites (banking, sign-in, government, health) keep only scheme + host.
    """
    if not url:
        return url
    return _clean_url(url)[0]


def file_url_to_path(url: str) -> str:
    """file:///C:/Users/x/a%20b.pdf -> C:/Users/x/a b.pdf (redacted later like any path)."""
    try:
        p = urlsplit(url)
    except ValueError:
        return url
    path = unquote(p.path or "")
    if re.match(r"^/[A-Za-z]:", path):
        path = path[1:]
    if p.netloc and p.netloc.lower() != "localhost":
        path = f"//{p.netloc}{path}"
    return path


SEARCH_TITLE = "[SEARCH]"


def redact_event(ev: dict, home: str | None = None) -> dict:
    """Return a redacted copy of an event.

    Sensitive URLs blank the title; search result pages replace it, since the
    title repeats the search text.
    """
    out = dict(ev)
    target = out.get("target")
    if out.get("source") == "browser" and target:
        clean, sensitive, searched = _clean_url(target)
        out["target"] = clean
        if sensitive:
            out["title"] = REDACTED
        elif searched and out.get("title"):
            out["title"] = SEARCH_TITLE
    else:
        out["target"] = redact_text(target, home)
    if out.get("title") and out["title"] != REDACTED:
        out["title"] = redact_text(out["title"], home)
    if out.get("app"):
        out["app"] = redact_text(out["app"], home)
    return out


# ------------------------------------------------------------- locations
def os_name(system: str | None = None) -> str:
    return system or platform.system()


def appdata_dirs(home: Path, system: str, use_env: bool) -> tuple[Path, Path]:
    """(roaming, local) application data dirs on Windows."""
    if use_env:
        roaming = Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming")
        local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
        return roaming, local
    return home / "AppData" / "Roaming", home / "AppData" / "Local"


def shell_history_files(home: Path, system: str | None = None, use_env: bool = True) -> list[tuple[str, Path]]:
    system = os_name(system)
    cands: list[tuple[str, Path]] = [
        ("bash", home / ".bash_history"),
        ("zsh", home / ".zsh_history"),
        ("zsh", home / ".histfile"),
        ("fish", home / ".local" / "share" / "fish" / "fish_history"),
        ("pwsh", home / ".local" / "share" / "powershell" / "PSReadLine" / "ConsoleHost_history.txt"),
    ]
    if use_env and os.environ.get("HISTFILE"):
        cands.insert(0, ("bash" if "bash" in os.environ.get("SHELL", "") else "zsh", Path(os.environ["HISTFILE"])))
    if system == "Windows":
        roaming, _ = appdata_dirs(home, system, use_env)
        psr = roaming / "Microsoft" / "Windows" / "PowerShell" / "PSReadLine"
        cands.append(("pwsh", psr / "ConsoleHost_history.txt"))
        cands.append(("pwsh", psr / "Visual Studio Code Host_history.txt"))
    seen: set[str] = set()
    out = []
    for shell, p in cands:
        key = str(p).lower()
        if key not in seen and p.is_file():
            seen.add(key)
            out.append((shell, p))
    return out


def chromium_roots(home: Path, system: str | None = None, use_env: bool = True) -> list[tuple[str, Path]]:
    system = os_name(system)
    if system == "Windows":
        roaming, local = appdata_dirs(home, system, use_env)
        return [
            ("chrome", local / "Google" / "Chrome" / "User Data"),
            ("edge", local / "Microsoft" / "Edge" / "User Data"),
            ("brave", local / "BraveSoftware" / "Brave-Browser" / "User Data"),
            ("vivaldi", local / "Vivaldi" / "User Data"),
            ("chromium", local / "Chromium" / "User Data"),
            ("opera", roaming / "Opera Software" / "Opera Stable"),
        ]
    if system == "Darwin":
        base = home / "Library" / "Application Support"
        return [
            ("chrome", base / "Google" / "Chrome"),
            ("edge", base / "Microsoft Edge"),
            ("brave", base / "BraveSoftware" / "Brave-Browser"),
            ("vivaldi", base / "Vivaldi"),
            ("chromium", base / "Chromium"),
            ("opera", base / "com.operasoftware.Opera"),
        ]
    base = home / ".config"
    return [
        ("chrome", base / "google-chrome"),
        ("edge", base / "microsoft-edge"),
        ("brave", base / "BraveSoftware" / "Brave-Browser"),
        ("vivaldi", base / "vivaldi"),
        ("chromium", base / "chromium"),
        ("opera", base / "opera"),
    ]


def firefox_roots(home: Path, system: str | None = None, use_env: bool = True) -> list[Path]:
    system = os_name(system)
    if system == "Windows":
        roaming, _ = appdata_dirs(home, system, use_env)
        return [roaming / "Mozilla" / "Firefox" / "Profiles"]
    if system == "Darwin":
        return [home / "Library" / "Application Support" / "Firefox" / "Profiles"]
    return [home / ".mozilla" / "firefox", home / "snap" / "firefox" / "common" / ".mozilla" / "firefox"]


SKIP_CHROMIUM_PROFILES = {"System Profile", "Guest Profile"}


def discover_browser_profiles(home: Path, system: str | None = None, use_env: bool = True) -> list[dict]:
    """Every history database found, one entry per browser profile."""
    found: list[dict] = []
    for browser, root in chromium_roots(home, system, use_env):
        if not root.is_dir():
            continue
        if (root / "History").is_file():  # Opera keeps the profile in the root
            found.append({"browser": browser, "profile": root.name, "kind": "chromium", "db": root / "History"})
        for sub in sorted(root.iterdir()):
            if sub.is_dir() and sub.name not in SKIP_CHROMIUM_PROFILES and (sub / "History").is_file():
                found.append({"browser": browser, "profile": sub.name, "kind": "chromium", "db": sub / "History"})
    for root in firefox_roots(home, system, use_env):
        if not root.is_dir():
            continue
        for sub in sorted(root.iterdir()):
            if sub.is_dir() and (sub / "places.sqlite").is_file():
                found.append({"browser": "firefox", "profile": sub.name, "kind": "firefox",
                              "db": sub / "places.sqlite"})
    if os_name(system) == "Darwin":
        safari = home / "Library" / "Safari" / "History.db"
        if safari.is_file():
            found.append({"browser": "safari", "profile": "default", "kind": "safari", "db": safari})
    return found


# ----------------------------------------------------------------- sqlite
def snapshot_sqlite(db: Path, dest_dir: Path) -> Path:
    """Copy a (possibly locked) SQLite file and its sidecars into dest_dir.

    The browser keeps the database open. Copying the bytes works on all three
    OSes because SQLite's Windows locks sit on a byte range past the end of
    small files and POSIX locks are advisory. The -wal file is copied too so
    recently committed rows that are not yet checkpointed are included.
    """
    dest = dest_dir / db.name
    shutil.copyfile(db, dest)
    for suffix in ("-wal", "-journal"):
        side = db.with_name(db.name + suffix)
        if side.is_file():
            try:
                shutil.copyfile(side, dest.with_name(dest.name + suffix))
            except OSError:
                pass
    return dest


def open_snapshot(db: Path, tmp: Path) -> sqlite3.Connection:
    """Open a private copy of db. Falls back to an immutable read-only open if copying fails."""
    try:
        copy = snapshot_sqlite(db, tmp)
        return sqlite3.connect(str(copy))
    except (OSError, sqlite3.Error):
        uri = db.resolve().as_uri() + "?mode=ro&immutable=1"
        return sqlite3.connect(uri, uri=True)


CHROMIUM_SKIP_TRANSITIONS = {3, 4}  # AUTO_SUBFRAME, MANUAL_SUBFRAME
CHROMIUM_FORM_SUBMIT = 7


def read_chromium(conn: sqlite3.Connection, since: float) -> Iterator[tuple[float, str, str, str]]:
    since_chrome = int((since + CHROME_EPOCH_OFFSET) * 1_000_000)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(visits)")}
    trans = "v.transition" if "transition" in cols else "0"
    rows = conn.execute(
        f"SELECT v.visit_time, u.url, u.title, {trans} FROM visits v JOIN urls u ON u.id = v.url "
        "WHERE v.visit_time >= ? ORDER BY v.visit_time", (since_chrome,))
    for vt, url, title, transition in rows:
        core = (transition or 0) & 0xFF
        if core in CHROMIUM_SKIP_TRANSITIONS:
            continue
        kind = "form_submit" if core == CHROMIUM_FORM_SUBMIT else "visit"
        yield vt / 1_000_000 - CHROME_EPOCH_OFFSET, url, title or "", kind


def read_firefox(conn: sqlite3.Connection, since: float) -> Iterator[tuple[float, str, str, str]]:
    rows = conn.execute(
        "SELECT hv.visit_date, p.url, p.title FROM moz_historyvisits hv JOIN moz_places p "
        "ON p.id = hv.place_id WHERE hv.visit_date >= ? ORDER BY hv.visit_date", (int(since * 1_000_000),))
    for vd, url, title in rows:
        yield vd / 1_000_000, url, title or "", "visit"


def read_safari(conn: sqlite3.Connection, since: float) -> Iterator[tuple[float, str, str, str]]:
    rows = conn.execute(
        "SELECT v.visit_time, i.url, v.title FROM history_visits v JOIN history_items i "
        "ON i.id = v.history_item WHERE v.visit_time >= ? ORDER BY v.visit_time",
        (since - SAFARI_EPOCH_OFFSET,))
    for vt, url, title in rows:
        yield vt + SAFARI_EPOCH_OFFSET, url, title or "", "visit"


READERS = {"chromium": read_chromium, "firefox": read_firefox, "safari": read_safari}


def collect_browser(home: Path, since: float, system: str | None = None, use_env: bool = True,
                    warnings: list[str] | None = None) -> Iterator[dict]:
    warnings = warnings if warnings is not None else []
    for prof in discover_browser_profiles(home, system, use_env):
        app = f"{prof['browser']}:{prof['profile']}"
        with tempfile.TemporaryDirectory(prefix="routine-miner-") as tmp:
            conn = None
            try:
                conn = open_snapshot(prof["db"], Path(tmp))
                rows = list(READERS[prof["kind"]](conn, since))
            except (sqlite3.Error, OSError) as exc:
                warnings.append(f"browser {app}: {exc.__class__.__name__}: {exc}")
                continue
            finally:
                if conn is not None:
                    conn.close()
        for ts, url, title, kind in rows:
            if not url or url.startswith(("chrome://", "edge://", "about:", "brave://", "data:", "blob:",
                                          "chrome-extension://", "moz-extension://", "view-source:")):
                continue
            if url[:7].lower() == "file://":
                # a local file opened in the browser is file activity, not a web host
                yield {"ts": round(ts, 3), "source": "file", "app": app, "kind": "file_opened",
                       "target": file_url_to_path(url), "title": ""}
                continue
            yield {"ts": round(ts, 3), "source": "browser", "app": app, "kind": kind,
                   "target": url, "title": title}


# ------------------------------------------------------------------ shell
ZSH_EXT = re.compile(r"^: (\d{9,11}):\d+;(.*)$")


def parse_shell_history(shell: str, text: str) -> Iterator[tuple[float | None, str]]:
    """Yield (timestamp or None, command). Multi-line commands are joined with ' \\n '."""
    if shell == "fish":
        cmd: str | None = None
        for line in text.splitlines():
            if line.startswith("- cmd: "):
                if cmd is not None:
                    yield None, cmd
                cmd = line[7:].replace("\\n", "\n")
            elif line.strip().startswith("when:") and cmd is not None:
                try:
                    yield float(line.split(":", 1)[1].strip()), cmd
                except ValueError:
                    yield None, cmd
                cmd = None
        if cmd is not None:
            yield None, cmd
        return
    if shell == "zsh":
        pending_ts: float | None = None
        buf: list[str] = []
        for line in text.splitlines():
            m = ZSH_EXT.match(line)
            if m:
                if buf:
                    yield pending_ts, "\n".join(buf)
                pending_ts, buf = float(m.group(1)), [m.group(2)]
            elif buf and buf[-1].endswith("\\"):
                buf.append(line)
            else:
                if buf:
                    yield pending_ts, "\n".join(buf)
                pending_ts, buf = None, [line]
        if buf:
            yield pending_ts, "\n".join(buf)
        return
    if shell == "bash":
        ts: float | None = None
        for line in text.splitlines():
            if re.fullmatch(r"#\d{9,11}", line.strip()):
                ts = float(line.strip()[1:])
                continue
            yield ts, line
            ts = None
        return
    # PowerShell: one command per line, backtick continuation, no timestamps
    buf = []
    for line in text.splitlines():
        buf.append(line)
        if not line.endswith("`"):
            yield None, "\n".join(buf)
            buf = []
    if buf:
        yield None, "\n".join(buf)


def collect_shell(home: Path, since: float, system: str | None = None, use_env: bool = True,
                  max_undated: int = 2000) -> Iterator[dict]:
    for shell, path in shell_history_files(home, system, use_env):
        text = path.read_bytes().decode("utf-8", errors="replace")
        undated: list[str] = []
        for ts, cmd in parse_shell_history(shell, text):
            cmd = cmd.strip()
            if not cmd:
                continue
            if ts is None:
                undated.append(cmd)
            elif ts >= since:
                yield {"ts": ts, "source": "shell", "app": shell, "kind": "command", "target": cmd, "title": ""}
        # Untimestamped history: keep only the tail, it is the most recent.
        for cmd in undated[-max_undated:]:
            yield {"ts": None, "source": "shell", "app": shell, "kind": "command", "target": cmd, "title": ""}


# ------------------------------------------------------------------ files
SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", ".tox",
    ".cache", ".idea", ".vscode", "dist", "build", ".next", "target", "AppData",
    "Library", ".Trash", "$RECYCLE.BIN",
}
SKIP_SUFFIXES = {".tmp", ".crdownload", ".part", ".lock", ".ds_store", ".swp"}


def default_file_roots(home: Path) -> list[Path]:
    return [p for p in (home / "Documents", home / "Desktop", home / "Downloads") if p.is_dir()]


def collect_files(roots: Iterable[Path], since: float, max_depth: int = 4, max_files: int = 5000) -> Iterator[dict]:
    count = 0
    for root in roots:
        stack = [(Path(root), 0)]
        while stack:
            d, depth = stack.pop()
            try:
                entries = list(os.scandir(d))
            except OSError:
                continue
            for ent in entries:
                name = ent.name
                try:
                    if ent.is_dir(follow_symlinks=False):
                        if depth < max_depth and name not in SKIP_DIRS and not name.startswith("."):
                            stack.append((Path(ent.path), depth + 1))
                        continue
                    if not ent.is_file(follow_symlinks=False) or name.startswith(("~$", ".")):
                        continue
                    if Path(name).suffix.lower() in SKIP_SUFFIXES:
                        continue
                    mtime = ent.stat(follow_symlinks=False).st_mtime
                except OSError:
                    continue
                if mtime >= since:
                    yield {"ts": round(mtime, 3), "source": "file", "app": Path(root).name,
                           "kind": "file_modified", "target": ent.path, "title": ""}
                    count += 1
                    if count >= max_files:
                        return


# ------------------------------------------------------------ custom logs
def parse_ts(value) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        v = float(value)
    else:
        s = str(value).strip()
        try:
            v = float(s)
        except ValueError:
            try:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            except ValueError:
                return None
            if dt.tzinfo is None:
                dt = dt.astimezone()  # naive -> local time
            return dt.timestamp()
    if v > 1e14:      # microseconds
        v /= 1_000_000
    elif v > 1e11:    # milliseconds
        v /= 1000
    return v


def collect_custom(paths: Iterable[Path], since: float, warnings: list[str] | None = None) -> Iterator[dict]:
    """JSONL or CSV. Recognized fields: timestamp|ts|time, source, app, action|kind, target, title."""
    warnings = warnings if warnings is not None else []
    for path in paths:
        path = Path(path)
        try:
            raw = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError as exc:
            warnings.append(f"custom log {path.name}: {exc.__class__.__name__}: {exc.strerror or exc}")
            continue
        if not raw.strip():
            warnings.append(f"custom log {path.name}: empty file")
            continue
        if path.suffix.lower() == ".csv":
            reader = csv.DictReader(raw.splitlines())
            fields = {(f or "").strip().lower() for f in (reader.fieldnames or [])}
            if not fields & {"timestamp", "ts", "time"}:
                warnings.append(f"custom log {path.name}: no timestamp/ts/time column, skipped")
                continue
            rows: Iterable[dict] = ({(k or "").strip().lower(): v for k, v in r.items()} for r in reader)
        else:
            rows = []
            for n, line in enumerate(raw.splitlines(), 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    warnings.append(f"custom log {path.name}:{n}: not JSON, skipped")
                    continue
                if isinstance(obj, dict):
                    rows.append(obj)
        undated = 0
        for r in rows:
            ts = parse_ts(r.get("timestamp", r.get("ts", r.get("time"))))
            if ts is None:
                undated += 1  # undated rows would be mistaken for shell history downstream
                continue
            if ts < since:
                continue
            yield {
                "ts": ts,
                "source": "custom",
                "app": str(r.get("source") or r.get("app") or path.stem),
                "kind": str(r.get("action") or r.get("kind") or "event"),
                "target": str(r.get("target") or ""),
                "title": str(r.get("title") or ""),
            }
        if undated:
            warnings.append(f"custom log {path.name}: {undated} row(s) without a readable timestamp, skipped")


# ------------------------------------------------------------------- main
def default_work_dir() -> Path:
    """Where traces go by default: <OS temp>/routine-miner, never the skill folder."""
    return Path(tempfile.gettempdir()) / "routine-miner"


def private_dir(path: Path) -> None:
    """Create path; on POSIX make a new directory readable by the owner only (shared /tmp)."""
    existed = path.is_dir()
    path.mkdir(parents=True, exist_ok=True)
    if os.name == "posix" and not existed:
        os.chmod(path, 0o700)


def safe_console() -> None:
    """Never crash on a console code page (cp949, cp1252) that cannot show a character."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass


ALL_SOURCES = ("shell", "browser", "files", "custom")


def collect(home: Path, days: float, sources: Iterable[str], now: float | None = None,
            file_roots: list[Path] | None = None, logs: list[Path] | None = None,
            system: str | None = None, use_env: bool = True,
            sensitive_domains: Iterable[str] | None = None) -> tuple[list[dict], dict]:
    if sensitive_domains is not None:
        EXTRA_SENSITIVE_DOMAINS[:] = [d.strip().lower() for d in sensitive_domains if d.strip()]
    now = now or time.time()
    since = now - days * DAY
    sources = set(sources)
    warnings: list[str] = []
    events: list[dict] = []
    counts: dict[str, int] = {}

    def add(name: str, it: Iterable[dict]) -> None:
        n = 0
        try:
            for ev in it:
                events.append(redact_event(ev, str(home)))
                n += 1
        except OSError as exc:
            warnings.append(f"{name}: {exc}")
        counts[name] = n

    if "shell" in sources:
        if not shell_history_files(home, system, use_env):
            warnings.append("shell: no bash, zsh, fish or PowerShell history file found")
        add("shell", collect_shell(home, since, system, use_env))
    if "browser" in sources:
        if not discover_browser_profiles(home, system, use_env):
            warnings.append("browser: no Chromium, Firefox or Safari profile found")
        add("browser", collect_browser(home, since, system, use_env, warnings))
    if "files" in sources:
        roots = file_roots if file_roots is not None else default_file_roots(home)
        missing = [r for r in roots if not Path(r).is_dir()]
        for r in missing:
            warnings.append(f"files: {redact_text(str(r), str(home))} is not a directory")
        if not roots:
            warnings.append("files: no Documents, Desktop or Downloads folder found (use --file-root)")
        add("files", collect_files(roots, since))
    if "custom" in sources and logs:
        add("custom", collect_custom(logs, since, warnings))
    events.sort(key=lambda e: (e["ts"] is None, e["ts"] or 0))
    meta = {
        "collected_at": now,
        "window_start": since,
        "days": days,
        "platform": os_name(system),
        "counts": counts,
        "warnings": warnings,
    }
    return events, meta


def write_jsonl(path: Path, events: list[dict], meta: dict) -> None:
    private_dir(path.parent)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        # ASCII-only JSON (\\uXXXX escapes): survives console code pages and PowerShell pipes,
        # and U+2028 inside a page title cannot split a line
        fh.write(json.dumps({"_meta": meta}) + "\n")
        for ev in events:
            fh.write(json.dumps(ev) + "\n")
    if os.name == "posix":
        os.chmod(path, 0o600)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Collect redacted local activity traces into JSONL.")
    ap.add_argument("--days", type=float, default=14, help="look-back window in days (default 14)")
    ap.add_argument("--sources", default="shell,browser,files,custom",
                    help="comma list from: shell,browser,files,custom")
    ap.add_argument("--out", type=Path, default=default_work_dir() / "traces.jsonl",
                    help="output JSONL (default: routine-miner/traces.jsonl in the OS temp directory)")
    ap.add_argument("--home", type=Path, help="treat this directory as the home directory")
    ap.add_argument("--file-root", type=Path, action="append",
                    help="directory to scan for modified files (repeatable)")
    ap.add_argument("--log", "--custom-log", dest="log", type=Path, action="append", default=[],
                    help="custom JSONL/CSV log with a timestamp column (repeatable); implies the custom source")
    ap.add_argument("--sensitive-domains", action="append", default=[],
                    help="comma list of extra domains to treat like banking/sign-in sites: host only, "
                         "title blanked (repeatable)")
    ap.add_argument("--now", type=float, help="override current time (epoch seconds)")
    ap.add_argument("--platform", choices=("Windows", "Darwin", "Linux"),
                    help="use another OS's file layout (for testing against a copied home directory)")
    ap.add_argument("--list-profiles", action="store_true", help="print discovered browser profiles and exit")
    args = ap.parse_args(argv)
    safe_console()
    if args.days <= 0:
        ap.error("--days must be greater than 0")

    home = (args.home or Path.home()).expanduser()
    use_env = args.home is None
    extra = [d for chunk in args.sensitive_domains for d in chunk.split(",") if d.strip()]
    if args.list_profiles:
        profiles = discover_browser_profiles(home, args.platform, use_env)
        for p in profiles:
            print(f"{p['browser']:<9} {p['profile']:<20} {redact_text(str(p['db']), str(home))}")
        if not profiles:
            print("no browser profiles found (Chrome, Edge, Brave, Vivaldi, Chromium, Opera, Firefox, Safari)")
        return 0
    sources = [s.strip() for s in args.sources.split(",") if s.strip()]
    bad = [s for s in sources if s not in ALL_SOURCES]
    if bad:
        ap.error(f"unknown source(s): {', '.join(bad)}")
    if args.log and "custom" not in sources:
        sources.append("custom")
    events, meta = collect(home, args.days, sources, args.now, args.file_root, args.log,
                           system=args.platform, use_env=use_env, sensitive_domains=extra)
    try:
        write_jsonl(args.out, events, meta)
    except OSError as exc:
        print(f"error: cannot write {args.out}: {exc.strerror or exc}", file=sys.stderr)
        return 1
    dated = sum(e["ts"] is not None for e in events)
    print(f"wrote {len(events)} events ({dated} dated) to {args.out}", file=sys.stderr)
    for k, v in meta["counts"].items():
        print(f"  {k:<8} {v}", file=sys.stderr)
    for w in meta["warnings"]:
        print(f"  warning: {w}", file=sys.stderr)
    if not events:
        print("  no activity found in the window: nothing to analyse. Check --sources, --days, "
              "--file-root, or point --log at a custom log.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
