#!/usr/bin/env python3
"""Checks run on everything the skill produces before it is shown to the user.

Subcommands:

  code   FILE...   syntax check: Python (ast + compile), JSON, and, when the
                   tool is installed, bash -n, PowerShell parser, node --check
  leaks  FILE...   personal paths (C:\\Users\\name, /Users/name, /home/name),
                   the current user/host name, e-mail addresses, API keys and
                   hard-coded secrets
  skill  SKILL.md  frontmatter and referenced-file validation
  report FILE      report structure (see references/report_template.md) and
                   that every Full-automation row points to a file that exists
  all    DIR       report + code + leaks over a whole output directory

Exit code 0 when everything passes, 1 when anything fails. A line containing
``leak-check: ignore`` is not scanned for leaks.

Example::

    python scripts/verify_output.py all routine-miner-output
"""
from __future__ import annotations

import argparse
import ast
import getpass
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from collect_traces import SECRET_PATTERNS  # noqa: E402


@dataclass
class Result:
    check: str
    path: str
    status: str  # pass | fail | skip
    detail: str = ""

    def line(self) -> str:
        tail = f"  {self.detail}" if self.detail else ""
        return f"[{self.status.upper():4}] {self.check:<6} {self.path}{tail}"


# ------------------------------------------------------------------- text
class Unreadable(Exception):
    pass


def read_text(path: Path) -> str:
    """Decode a text file the way editors and shells write it on every OS.

    UTF-8 (BOM stripped), UTF-16 LE/BE with BOM (Windows PowerShell 5.1 ``>``
    and ``Out-File``), and BOM-less UTF-16 detected from NUL bytes. Anything
    else raises Unreadable, which the checks report as a failure.
    """
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise Unreadable(f"cannot read: {exc.strerror or exc}") from exc
    try:
        if data.startswith(b"\xef\xbb\xbf"):
            return data[3:].decode("utf-8")
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            return data.decode("utf-16")
        if len(data) >= 4 and b"\x00" in data[:200]:
            even, odd = data[0:200:2].count(0), data[1:200:2].count(0)
            if odd > even:
                return data.decode("utf-16-le")
            if even > odd:
                return data.decode("utf-16-be")
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise Unreadable(f"not valid UTF-8 or UTF-16 text ({exc.reason} at byte {exc.start})") from exc


# ------------------------------------------------------------------- code
def _run(cmd: list[str], env: dict | None = None, timeout: int = 60) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           env={**os.environ, **(env or {})})
    except (OSError, subprocess.TimeoutExpired) as exc:
        return -1, str(exc)
    return p.returncode, (p.stdout + p.stderr).strip()


def python_error(source: str, name: str = "<generated>") -> str | None:
    try:
        tree = ast.parse(source, filename=name)
        compile(tree, name, "exec")
    except SyntaxError as exc:
        return f"line {exc.lineno}: {exc.msg}"
    except ValueError as exc:  # null bytes etc.
        return str(exc)
    return None


def _usable_bash() -> str | None:
    bash = shutil.which("bash")
    # On Windows, System32\bash.exe is the WSL launcher and cannot read Windows paths directly.
    if bash and not (os.name == "nt" and "system32" in bash.lower()):
        return bash
    if os.name == "nt":  # Git for Windows is often installed but not on PATH
        for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramW6432"),
                     os.environ.get("ProgramFiles(x86)"),
                     os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs")):
            if base:
                cand = Path(base) / "Git" / "bin" / "bash.exe"
                if cand.is_file():
                    return str(cand)
    return None


PS_PARSE = (
    "$e=$null; $t=$null; "
    "[void][System.Management.Automation.Language.Parser]::ParseFile($env:RM_VERIFY_FILE,[ref]$t,[ref]$e); "
    "if ($e) { $e | ForEach-Object { 'line ' + $_.Extent.StartLineNumber + ': ' + $_.Message }; exit 1 }"
)


def check_code(path: Path) -> Result:
    ext = path.suffix.lower()
    p = str(path)
    if not path.is_file():
        return Result("code", p, "fail", "file not found")
    if ext in (".py", ".pyw", ".json"):
        try:
            text = read_text(path)
        except Unreadable as exc:
            return Result("code", p, "fail", str(exc))
        if ext == ".json":
            try:
                json.loads(text)
                return Result("code", p, "pass", "json ok")
            except json.JSONDecodeError as exc:
                return Result("code", p, "fail", str(exc))
        err = python_error(text, path.name)
        return Result("code", p, "fail" if err else "pass", err or "python compile ok")
    if ext in (".sh", ".bash", ".zsh"):
        bash = _usable_bash()
        if not bash:
            return Result("code", p, "skip", "bash not available")
        rc, out = _run([bash, "-n", path.as_posix()])
        return Result("code", p, "pass" if rc == 0 else "fail", out or "bash -n ok")
    if ext in (".ps1", ".psm1"):
        exe = shutil.which("pwsh") or shutil.which("powershell")
        if not exe:
            return Result("code", p, "skip", "PowerShell not available")
        rc, out = _run([exe, "-NoProfile", "-NonInteractive", "-Command", PS_PARSE],
                       env={"RM_VERIFY_FILE": str(path.resolve())})
        return Result("code", p, "pass" if rc == 0 else "fail", out or "PowerShell parse ok")
    if ext in (".js", ".mjs", ".cjs"):
        node = shutil.which("node")
        if not node:
            return Result("code", p, "skip", "node not available")
        rc, out = _run([node, "--check", p])
        return Result("code", p, "pass" if rc == 0 else "fail", out or "node --check ok")
    if ext in (".applescript", ".scpt"):
        osa = shutil.which("osacompile")
        if not osa:
            return Result("code", p, "skip", "osacompile not available")
        rc, out = _run([osa, "-o", os.devnull, p])
        return Result("code", p, "pass" if rc == 0 else "fail", out or "osacompile ok")
    return Result("code", p, "skip", f"no checker for {ext or 'files without extension'}")


# ------------------------------------------------------------------ leaks
NAME = r"[A-Za-z0-9][A-Za-z0-9._-]*"
ALLOWED_USERS = {"<user>", "user", "username", "name", "<name>", "x", "public", "default", "shared", "you", "me",
                 "runner", "example", "$user", "${user}", "%username%"}
PATH_PATTERNS = [
    re.compile(rf"(?i)\b[A-Z]:[\\/]+Users[\\/]+({NAME})"),
    re.compile(rf"(?i)(?<![\w.])(?:/mnt)?/[a-z]/Users/({NAME})"),  # Git Bash / WSL: /c/Users/x
    re.compile(rf"(?<![\w.])/Users/({NAME})"),
    re.compile(rf"(?<![\w.])/home/({NAME})"),
]
EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
# RFC 2606 reserved names and no-reply addresses are not personal data
EMAIL_OK = re.compile(r"(?i)(@example\.(com|org|net)$|\.(test|example|invalid|localhost)$|^noreply@"
                      r"|@users\.noreply\.github\.com$)")
HARDCODED_SECRET = re.compile(
    r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|secret|client[_-]?secret|password|passwd|token)"
    r"\s*[:=]\s*(['\"])([^'\"]{8,})\2"
)
PLACEHOLDER = re.compile(r"(?i)(redacted|your[_-]|changeme|example|placeholder|xxxx|\$\{|%\w+%|<[^>]+>|\.\.\.)")


def _local_identity() -> list[str]:
    names = []
    for getter in (getpass.getuser, socket.gethostname):
        try:
            v = getter()
        except Exception:  # noqa: BLE001 - getuser can raise several types
            continue
        if v and len(v) >= 3 and v.lower() not in ALLOWED_USERS:
            names.append(v)
    return names


def scan_text(text: str, extra_names: list[str] | None = None) -> list[str]:
    """Return human-readable findings ('line N: ...') for one text."""
    findings: list[str] = []
    names = [n for n in (extra_names if extra_names is not None else _local_identity()) if n]
    name_res = [re.compile(rf"(?i)(?<![A-Za-z0-9]){re.escape(n)}(?![A-Za-z0-9])") for n in names]
    for n, line in enumerate(text.splitlines(), 1):
        if "leak-check: ignore" in line:
            continue
        for pat in PATH_PATTERNS:
            for m in pat.finditer(line):
                if m.group(1).lower() not in ALLOWED_USERS:
                    findings.append(f"line {n}: personal path '{m.group(0)}'")
        for m in EMAIL.finditer(line):
            if not EMAIL_OK.search(m.group(0)):
                findings.append(f"line {n}: e-mail address '{m.group(0)}'")
        for pat in SECRET_PATTERNS:
            if pat.search(line):
                findings.append(f"line {n}: secret-like value ({pat.pattern[:24]}...)")
        for m in HARDCODED_SECRET.finditer(line):
            if not PLACEHOLDER.search(m.group(3)):
                findings.append(f"line {n}: hard-coded {m.group(1)}")
        for rx, name in zip(name_res, names):
            if rx.search(line):
                findings.append(f"line {n}: local user/host name '{name}'")
    return findings


TEXT_EXT = {".py", ".pyw", ".sh", ".bash", ".zsh", ".ps1", ".psm1", ".js", ".mjs", ".cjs", ".ts",
            ".json", ".md", ".txt", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".csv", ".applescript",
            ".bat", ".cmd", ".html", ".xml", ".plist", ".service", ".timer", ".desktop"}


def check_leaks(path: Path, extra_names: list[str] | None = None) -> Result:
    try:
        text = read_text(path)
    except Unreadable as exc:
        # an unreadable file cannot be shown to be clean
        return Result("leaks", str(path), "fail", str(exc))
    found = scan_text(text, extra_names)
    if found:
        shown = "; ".join(found[:5]) + (f"; +{len(found) - 5} more" if len(found) > 5 else "")
        return Result("leaks", str(path), "fail", shown)
    return Result("leaks", str(path), "pass", "no personal paths or secrets")


# ------------------------------------------------------------------ skill
NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
REF_RE = re.compile(r"`((?:scripts|references|assets)/[A-Za-z0-9_./-]+)`")
# bare paths anywhere in the body, fenced code blocks included: python "$SKILL_DIR/scripts/x.py"
BARE_REF_RE = re.compile(r"(?<![\w.-])((?:scripts|references|assets)/[A-Za-z0-9_][A-Za-z0-9_./-]*\.[A-Za-z0-9]+)")


def parse_frontmatter(text: str) -> tuple[dict[str, str] | None, str]:
    if not text.startswith("---"):
        return None, text
    lines = text.splitlines()
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        return None, text
    data: dict[str, str] = {}
    key = None
    for line in lines[1:end]:
        m = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if m:
            key, val = m.group(1), m.group(2).strip()
            if val in (">", "|", ">-", "|-"):
                val = ""
            data[key] = val.strip("'\"") if len(val) >= 2 and val[0] == val[-1] and val[0] in "'\"" else val
        elif key and line.startswith((" ", "\t")):
            data[key] = (data[key] + " " + line.strip()).strip()
    return data, "\n".join(lines[end + 1:])


def check_skill(path: Path) -> list[Result]:
    if path.is_dir():
        path = path / "SKILL.md"
    p = str(path)
    if not path.is_file():
        return [Result("skill", p, "fail", "file not found")]
    try:
        text = read_text(path)
    except Unreadable as exc:
        return [Result("skill", p, "fail", str(exc))]
    fm, body = parse_frontmatter(text)
    if fm is None:
        return [Result("skill", p, "fail", "missing YAML frontmatter delimited by ---")]
    problems: list[str] = []
    name = fm.get("name", "")
    desc = fm.get("description", "")
    if not name:
        problems.append("name is missing")
    elif not NAME_RE.match(name) or len(name) > 64:
        problems.append(f"name '{name}' must be lowercase letters, digits and hyphens, <= 64 chars")
    elif "anthropic" in name or "claude" in name:
        problems.append("name must not contain 'anthropic' or 'claude'")
    if not desc:
        problems.append("description is missing")
    elif len(desc) > 1024:
        problems.append(f"description is {len(desc)} chars (max 1024)")
    if re.search(r"[<>]", name + desc):
        problems.append("name/description must not contain < or >")
    if not body.strip():
        problems.append("body is empty")
    refs = set(REF_RE.findall(body)) | {r.rstrip(".") for r in BARE_REF_RE.findall(body)}
    for ref in sorted(refs):
        if not (path.parent / ref).exists():
            problems.append(f"referenced file missing: {ref}")
    results = [Result("skill", p, "fail" if problems else "pass", "; ".join(problems) or f"name={name}")]
    if len(body.splitlines()) > 500:
        results.append(Result("skill", p, "skip", "body over 500 lines; move detail into references/"))
    return results


# ----------------------------------------------------------------- report
REPORT_HEADINGS = ["## Summary", "## Candidates", "## Implementation blueprints", "## Not automated"]
TABLE_HEADER = ["#", "Routine", "Evidence", "Frequency", "Est. time/week", "Class", "Output"]
CLASSES = {"full", "half", "none"}


def _cells(row: str) -> list[str]:
    return [c.strip() for c in row.strip().strip("|").split("|")]


def check_report(path: Path) -> Result:
    p = str(path)
    if not path.is_file():
        return Result("report", p, "fail", "file not found")
    try:
        text = read_text(path)
    except Unreadable as exc:
        return Result("report", p, "fail", str(exc))
    problems = [f"missing heading '{h}'" for h in REPORT_HEADINGS if not re.search(rf"(?m)^{re.escape(h)}\s*$", text)]
    lines = text.splitlines()
    header_i = next((i for i, ln in enumerate(lines) if ln.startswith("|") and _cells(ln) == TABLE_HEADER), None)
    if header_i is None:
        problems.append("candidates table header must be: | " + " | ".join(TABLE_HEADER) + " |")
    else:
        rows = []
        for ln in lines[header_i + 2:]:
            if not ln.startswith("|"):
                break
            rows.append(_cells(ln))
        if not rows:
            problems.append("candidates table has no rows")
        for r in rows:
            if len(r) != len(TABLE_HEADER):
                problems.append(f"row '{r[0]}' has {len(r)} cells, expected {len(TABLE_HEADER)}")
                continue
            cls = r[5].strip("*").lower()
            if cls not in CLASSES:
                problems.append(f"row {r[0]}: Class '{r[5]}' must be Full, Half or None")
            if cls == "full":
                files = re.findall(r"`([^`]+)`", r[6])
                if not files:
                    problems.append(f"row {r[0]}: Full automation must name its script in Output (in backticks)")
                for f in files:
                    if not (path.parent / f).is_file():
                        problems.append(f"row {r[0]}: output file not found: {f}")
    return Result("report", p, "fail" if problems else "pass", "; ".join(problems) or "structure ok")


# -------------------------------------------------------------------- all
CODE_EXT = {".py", ".pyw", ".json", ".sh", ".bash", ".zsh", ".ps1", ".psm1", ".js", ".mjs", ".cjs",
            ".applescript"}


def check_dir(root: Path, extra_names: list[str] | None = None) -> list[Result]:
    if not root.is_dir():
        return [Result("all", str(root), "fail", "not a directory")]
    results: list[Result] = []
    report = root / "report.md"
    if report.is_file():
        results.append(check_report(report))
    else:
        results.append(Result("report", str(report), "fail", "report.md not found in output directory"))
    for f in sorted(x for x in root.rglob("*") if x.is_file()):
        if "__pycache__" in f.parts:
            continue
        if f.suffix.lower() in CODE_EXT:
            results.append(check_code(f))
        if f.suffix.lower() in TEXT_EXT:
            results.append(check_leaks(f, extra_names))
    return results


def expand_paths(items: list[Path]) -> tuple[list[Path], list[str]]:
    """Expand * ? [] and ** ourselves: Windows shells pass them through unexpanded.

    A directory expands to the files in it. Returns (files, patterns that matched nothing).
    """
    files: list[Path] = []
    missing: list[str] = []
    for item in items:
        s = str(item)
        if any(ch in s for ch in "*?[") and not item.exists():
            hits = sorted(Path(h) for h in glob.glob(s, recursive=True) if Path(h).is_file())
            if hits:
                files += hits
            else:
                missing.append(s)
        elif item.is_dir():
            files += sorted(f for f in item.rglob("*") if f.is_file() and "__pycache__" not in f.parts
                            and ".git" not in f.parts)
        else:
            files.append(item)
    return files, missing


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Verify generated scripts, reports and SKILL.md files.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("code", "leaks"):
        sp = sub.add_parser(name)
        sp.add_argument("files", nargs="+", type=Path)
    sp = sub.add_parser("skill")
    sp.add_argument("file", type=Path, nargs="?", default=Path(__file__).resolve().parent.parent / "SKILL.md")
    sp = sub.add_parser("report")
    sp.add_argument("file", type=Path)
    sp = sub.add_parser("all")
    sp.add_argument("dir", type=Path)
    for sp in sub.choices.values():
        sp.add_argument("--strict", action="store_true", help="treat skipped checks as failures")
    args = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except (AttributeError, ValueError):
            pass

    if args.cmd in ("code", "leaks"):
        files, missing = expand_paths(args.files)
        check = check_code if args.cmd == "code" else check_leaks
        results = [check(f) for f in files]
        results += [Result(args.cmd, m, "fail", "no file matches") for m in missing]
    elif args.cmd == "skill":
        results = check_skill(args.file)
    elif args.cmd == "report":
        results = [check_report(args.file)]
    else:
        results = check_dir(args.dir)

    for r in results:
        print(r.line())
    failed = [r for r in results if r.status == "fail" or (args.strict and r.status == "skip")]
    print(f"{len(results) - len(failed)}/{len(results)} checks ok" + (", FAILED" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
