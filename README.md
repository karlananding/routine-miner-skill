# routine-miner-skill

An Agent Skill that reads two weeks of your local activity (shell history,
browser history, recently modified files, optional custom logs), finds the
sequences you repeat across both weeks, and writes a report plus scripts for
the parts that can be automated.

- Python 3.9+ standard library only. No daemon, no GUI, nothing to install
  beyond cloning the repo.
- Windows, macOS and Linux.
- Runs on demand inside Claude Code or any agent CLI that loads `SKILL.md`
  skills. The three scripts also work on their own from a terminal.
- Nothing leaves the machine. Raw traces are redacted before they are written
  to disk.

## Install

Claude Code looks for skills in `~/.claude/skills/<name>/SKILL.md` (personal)
or `.claude/skills/<name>/SKILL.md` (per project).

macOS / Linux:

```sh
git clone https://github.com/karlananding/routine-miner-skill.git ~/.claude/skills/routine-miner
```

Windows (PowerShell):

```powershell
git clone https://github.com/karlananding/routine-miner-skill.git "$HOME\.claude\skills\routine-miner"
```

Then ask the agent something like "find routines in my last two weeks that I
could automate". The agent follows `SKILL.md`: it asks which sources to read,
runs the three scripts, classifies each routine with
`references/classification_rubric.md`, writes `routine-miner-output/`, and
runs the verifier before replying.

Python: use `python3` on macOS and Linux. On Windows use `py -3` (the Python
launcher). A plain `python` or `python3` on Windows is often the Microsoft
Store placeholder, which prints "Python" and exits with code 9009.

### Updating

```sh
git -C ~/.claude/skills/routine-miner pull
```

```powershell
git -C "$HOME\.claude\skills\routine-miner" pull
```

### Uninstalling

```sh
rm -rf ~/.claude/skills/routine-miner "${TMPDIR:-/tmp}/routine-miner"
```

```powershell
Remove-Item -Recurse -Force "$HOME\.claude\skills\routine-miner", "$env:TEMP\routine-miner"
```

The second path is where traces and the digest are written; it is gone after
you delete it at the end of a run, so the command may report it missing.

## Pipeline

```
collect_traces.py    ->  <temp>/routine-miner/traces.jsonl  (redacted events)
compress_sessions.py ->  <temp>/routine-miner/digest.md     (sessions, weekly counts, ranked candidates)
agent                ->  routine-miner-output/report.md + automations/*
verify_output.py     ->  pass/fail per file
```

`<temp>` is the OS temp directory: `$TMPDIR` or `/tmp` on macOS and Linux,
`%TEMP%` on Windows. Traces never go into the skill folder or the project.
Commands below are run from the skill folder; the agent calls the scripts by
their full path instead.

### 1. Collect

macOS / Linux:

```sh
RM="${TMPDIR:-/tmp}/routine-miner"
python3 scripts/collect_traces.py --days 14 --sources shell,browser,files --out "$RM/traces.jsonl"
```

Windows (PowerShell):

```powershell
$RM = "$env:TEMP\routine-miner"
py -3 scripts\collect_traces.py --days 14 --sources shell,browser,files --out "$RM\traces.jsonl"
```

```
wrote 1951 events (1781 dated) to /tmp/routine-miner/traces.jsonl
  shell    170
  browser  1778
  files    3
```

| Source | Where it reads | Timestamps |
|---|---|---|
| bash | `~/.bash_history` | only with `HISTTIMEFORMAT` set (`#1765900000` lines) |
| zsh | `~/.zsh_history`, `~/.histfile`, `$HISTFILE` | only with `EXTENDED_HISTORY` |
| fish | `~/.local/share/fish/fish_history` | yes |
| PowerShell | PSReadLine `ConsoleHost_history.txt` (Windows `%APPDATA%`, or `~/.local/share/powershell` elsewhere) | no: frequency counts only, never chains or habits |
| Chromium family | every profile (`Default`, `Profile N`) of Chrome, Edge, Brave, Vivaldi, Chromium, Opera | yes |
| Firefox | every profile under the OS's Firefox profiles directory, including snap | yes |
| Safari | `~/Library/Safari/History.db` (macOS, terminal needs Full Disk Access) | yes |
| Files | names and mtimes under Documents, Desktop, Downloads (or `--file-root`), depth 4; contents are never opened | yes |
| Custom | `--log file.jsonl` / `--log file.csv` (alias `--custom-log`) with `timestamp`/`ts`/`time` plus optional `source`, `action`, `target`, `title` | yes; rows without one are skipped with a warning |

Browsers keep their history database locked. The collector copies the
database and its `-wal`/`-journal` file to a temp directory and reads the
copy, so it works while the browser is open and includes rows that have not
been checkpointed yet. Pages opened from disk (`file://` URLs) are recorded as file events, not
as web visits. `--list-profiles` prints what it found, for example:

```
chrome    Default
chrome    Profile 1
edge      Default
firefox   ab12.default-release
```

Custom log example (`deploys.jsonl`):

```json
{"timestamp": "2026-12-15T09:00:00", "source": "ci", "action": "deploy", "target": "staging"}
{"ts": 1765890000, "source": "crm", "action": "export", "target": "weekly-leads"}
```

Numeric timestamps may be seconds, milliseconds or microseconds. Naive ISO
times are read as local time. Passing `--log` turns on the custom source even
if `--sources` leaves it out. An empty file, a malformed JSONL line or a CSV
without a timestamp column produces a warning on stderr, not a crash. With no
history, no browser profiles and no files (a fresh machine or a container),
the collector still exits 0, writes an empty trace file and says which
sources it found nothing in.

### 2. Compress

```sh
python3 scripts/compress_sessions.py "$RM/traces.jsonl" --out "$RM/digest.md" --json-out "$RM/candidates.json"
```

```powershell
py -3 scripts\compress_sessions.py "$RM\traces.jsonl" --out "$RM\digest.md" --json-out "$RM\candidates.json"
```

`-` reads the traces from stdin. The trace file is ASCII-only JSON (other
characters are `\uXXXX` escapes), so a Windows PowerShell pipe, which
re-encodes text with the console code page, passes it through intact.

What it does:

1. Drops consecutive duplicates: repeated identical commands, page reloads
   within 2 minutes, autosaves of the same file within 5 minutes.
2. Splits the stream into sessions at 10 minutes of inactivity (`--idle-gap`).
3. Buckets sessions into `Week 1 (Days 1-7)` and `Week 2 (Days 8-14)`, counted
   from the start of the window (not calendar weeks). Longer windows get
   Week 3, 4, ...
4. Reduces each event to an action signature: `cmd:git push`,
   `cmd:python -m pytest`, `web:github.com`, `submit:forms.example.com`,
   `file:.xlsx@reports`, `crm:export`.
5. Counts per week: 2- and 3-step chains inside a session, pairs of actions
   within 5 minutes of each other in any order (`--pair-window`), and the same
   action in the same hour slot (weekday or weekend).
6. Keeps candidates seen on at least 3 distinct days (`--min-days`) and in
   both weeks. Overlapping chains with the same counts are joined; pairs and
   habits a chain already explains are dropped.
7. Separately lists weekly candidates: an action or chain seen in every week,
   on the same weekday, on at most 2 days a week (`W1 1 / W2 1`). A task done
   once a week shows up on only 2 days in 14 and would otherwise never pass
   step 6.
8. With `--days 7` or less there is only one week. The digest then starts
   with a warning and the candidates table says it was not checked across
   weeks.
9. Renders the tables, then the sessions, shrinking previews until the digest
   fits `--max-tokens` (default 25,000, estimated at 4 characters per token).

Sample digest (synthetic data from the test suite: a weekday 09:00
pull/install/test/review routine plus a one-off `docker compose` burst in week 1):

```
# Activity digest (14 days)

Window: 2026-12-02 Wed 18:00 -> 2026-12-16 Wed 18:00 (local time)
Weeks: Week 1 (Days 1-7), Week 2 (Days 8-14). Week 1 is the oldest.
Sessions: 10 (W1 6, W2 4).
```

| Pattern | W1 | W2 | Days |
|---|---|---|---|
| `chain4: cmd:git pull > cmd:npm install > cmd:npm test > web:github.com` | 5 | 4 | 9 |
| `habit: cmd:git pull @ weekday 09:00` | 5 | 4 | 9 |

The `docker compose` burst appears under "Top actions" (W1 5, W2 0, 1 day)
but not as a candidate. Session excerpt:

```
### Week 2 (Days 8-14)
[Day 8 2026-12-10 Thu 09:00 3min] zsh, chrome:Default
  1. 09:00 $ git pull --ff-only  (zsh)
  2. 09:00 $ npm install  (zsh)
  3. 09:02 $ npm test  (zsh)
  4. 09:03 visit github.com/org/app/pulls
```

### 3. Classify and generate

Done by the agent, following `SKILL.md`. Each routine is Full, Half (a human
keeps one step: sending, paying, logging in, deleting, judging content) or
None (too rare, too variable, or saves under 5 minutes a week). The report
format is fixed by `references/report_template.md`:

| # | Routine | Evidence | Frequency | Est. time/week | Class | Output |
|---|---|---|---|---|---|---|
| 1 | Morning repo sync and test run | chain4 `cmd:git pull > ... > web:github.com`, W1 5 / W2 4, 9 days | weekdays ~09:00 | 25 min | Full | `automations/morning_sync.sh` |
| 2 | Weekly invoice export | weekly `web:billing.example.com > file:.pdf@invoices @ Fri ~16:00`, W1 1 / W2 1 | Fridays | 15 min | Half | `automations/invoice_export.py` (stops before upload) |
| 3 | Checking three dashboards | chain3 of `web:` visits, 9 days | daily | 10 min | None | reading is the work |

Generated scripts default to a dry run for anything that deletes, moves,
sends or publishes. The agent does not run or schedule them unless you say yes
to that specific script.

### 4. Verify

```sh
python3 scripts/verify_output.py all routine-miner-output
```

Output on Windows for a sample directory with one planted leak (the planted
user name is shown as `<username>`):

```
[PASS] report routine-miner-output\report.md  structure ok
[PASS] code   routine-miner-output\automations\clean_downloads.ps1  PowerShell parse ok
[PASS] leaks  routine-miner-output\automations\clean_downloads.ps1  no personal paths or secrets
[PASS] code   routine-miner-output\automations\invoice_export.py  python compile ok
[FAIL] leaks  routine-miner-output\automations\invoice_export.py  line 2: personal path '/Users/<username>'
[PASS] code   routine-miner-output\automations\morning_sync.sh  bash -n ok
[PASS] leaks  routine-miner-output\automations\morning_sync.sh  no personal paths or secrets
[PASS] leaks  routine-miner-output\report.md  no personal paths or secrets
7/8 checks ok, FAILED
```

| Check | What it does |
|---|---|
| `code` | Python: `ast.parse` + `compile`. JSON: parse. Shell: `bash -n` (on Windows, Git Bash is found under Program Files even when it is not on PATH). PowerShell: the PowerShell parser via `pwsh`/`powershell`. JS: `node --check`. AppleScript: `osacompile`. A missing tool gives `SKIP`, not `FAIL` (`--strict` turns skips into failures). |
| `leaks` | `C:\Users\<name>`, `/Users/<name>`, `/home/<name>`, `/c/Users/<name>` (Git Bash, WSL), the current user and host name, e-mail addresses (except `example.com`, reserved `.test`/`.example`/`.invalid` domains and `noreply`), provider API keys, JWTs, private keys, and string literals assigned to `password`/`token`/`api_key`/`secret`. A line with `leak-check: ignore` is skipped. |
| `report` | The four required headings, the exact candidates table header, Class in {Full, Half, None}, and every Full row's backticked script exists. |
| `skill` | `SKILL.md` (or a folder containing it, e.g. `skill .`) frontmatter: `name` is lowercase-hyphenated, at most 64 characters, `description` at most 1024 characters, no angle brackets, and every `scripts/`/`references/` path in the body exists, including paths inside fenced code blocks. |

All checks read UTF-8 with or without a BOM and UTF-16 (what Windows
PowerShell 5.1 `Set-Content -Encoding utf8`, `>` and `Out-File` write). A
file that cannot be decoded fails the leak check instead of being skipped.
`code` and `leaks` expand `*`, `?` and `**` themselves, so
`py -3 scripts\verify_output.py code scripts\*.py` works in PowerShell.

Exit code is 0 only if nothing failed.

## Privacy

- All three scripts read local files and write only to the paths you pass
  (default `routine-miner/` in the OS temp directory). They make no network
  calls. `grep -nE "urllib\.request|http\.client|socket\." scripts/*.py`
  finds one line: `socket.gethostname()`, used by the leak check to look for
  the machine name in generated files.
- Redaction happens in the collector before anything is written:
  - API keys (OpenAI/Anthropic style, Google, GitHub, GitLab, AWS, Slack,
    Stripe, npm), JWTs, bearer tokens, PEM private keys;
  - `NAME_TOKEN=...`, `password: ...`, `--password ...` and `user:pass@` in URLs;
  - card numbers that pass the Luhn check, US SSNs, Korean resident numbers;
  - e-mail addresses become `[EMAIL]`;
  - URL query values whose key looks like a token, code, session, signature,
    nonce, ticket or CSRF value; fragments are dropped;
  - search text: `q`, `query`, `search_query`, `search`, `keywords` (and a few
    engine-specific keys) become `[REDACTED]`, and the title of the results
    page, which repeats the search, becomes `[SEARCH]`;
  - tracking parameters (`utm_*`, `fbclid`, `gclid`, Google's `ved`, `ei`,
    `gs_lcrp`, `oq`, `sca_esv`, ...) are removed;
  - banking, payment, crypto, identity-provider and login/2FA pages keep only
    `scheme://host/[REDACTED]`, and their page titles are blanked. The same
    applies to sign-in hosts (`login.*`, `signin*`, `sso.*`, `auth.*`,
    `accounts.*`, `oauth.*`), government portals (`*.gov`, `*.gov.uk`,
    `*.state.nj.us`, ...), unemployment and benefits sites, health insurers
    and patient portals, and any domain passed with
    `--sensitive-domains example.org,intranet.example.com`;
  - the home directory becomes `~`; other `C:\Users\x`, `/Users/x`,
    `/home/x` segments become `<user>`.
- On macOS and Linux the traces, digest and candidates files are created with
  mode 600 and a new `routine-miner/` directory with mode 700.
- The digest is what the agent reads. With a hosted model, that digest is
  sent to the model provider as part of the conversation, the same as any
  file you open with the agent. Read `<temp>/routine-miner/digest.md` first if
  that matters to you.
- Delete `<temp>/routine-miner/` when you are done. The skill asks before
  deleting.

## Limitations

- Plain bash history without `HISTTIMEFORMAT`, zsh without
  `EXTENDED_HISTORY`, and PowerShell history have no timestamps. PSReadLine
  has no option to record them, so on Windows shell commands only add to
  frequency counts and routines come from browser, file and custom-log
  activity. Those lines
  are only counted by frequency ("Undated shell history") and cannot form
  chains, weekly counts or habits. Enable timestamps now to get useful data
  in two weeks:
  `export HISTTIMEFORMAT='%F %T '` (bash), `setopt EXTENDED_HISTORY` (zsh).
- Browser history records page visits, not clicks, typing or time spent on a
  page. Single-page apps that do not change the URL look like one visit.
- No GUI application activity (which app had focus, clicks inside native
  apps). Use a custom log if you have another source for it.
- File events come from the current modification time only, so a file edited
  on several days shows up once, on the last day. Creation, rename, delete
  and reads are not seen.
- Chromium may keep up to a few seconds of visits in memory before writing
  them. Firefox `places.sqlite` and Safari need the browser to have flushed
  its history; very recent visits can be missing.
- Safari needs Full Disk Access for the terminal; without it the database is
  skipped with a warning.
- Week buckets start at the window start time (for example Wednesday 18:00),
  not at Monday 00:00. Habit slots use local time; a timezone change during the
  window shifts them.
- Command signatures keep a subcommand only for a known list of tools (`git`,
  `npm`, `docker`, `kubectl`, ...). For others, `mytool deploy` and
  `mytool status` are the same action. Options with values before the
  subcommand (`npm --prefix web run build`) confuse the parser; `git -C dir` is
  handled.
- Sensitive-site detection is a list plus host patterns. A portal on an
  ordinary `.com` domain that is not on the list keeps its path and title;
  add it with `--sensitive-domains`.
- Redaction is pattern based. It catches common key formats and
  `NAME=value` secrets, not a password typed as a bare positional argument
  (`mysql -psecret` is caught only as `--password`). Review the digest if your
  history contains such commands.
- The token estimate is characters / 4. Digests with a lot of non-Latin text
  use more real tokens than estimated.
- The skill finds candidates; deciding whether a routine is worth a script and
  writing a correct one is the agent's job, checked by syntax and leak checks
  only. The verifier does not run the generated scripts.

## Tests

```sh
python3 -m unittest discover -s tests -v      # macOS / Linux
py -3 -m unittest discover -s tests -v        # Windows
```

67 tests, standard library only (pytest also works). They cover: reading a
Chromium database under an exclusive SQLite lock and with un-checkpointed WAL
rows, profile discovery for Windows/macOS/Linux layouts, a corrupt profile,
shell history formats, redaction (sign-in, government and health sites,
search text, tracking parameters, `file://` pages), file and custom-log
collection including empty and malformed logs, an empty home directory,
Korean/Japanese/accented text end to end, week bucketing and idle-gap
sessions, chain merging and pruning, weekly-cadence candidates, the
single-week warning, stdin input, digest budget, the verifier (UTF-8 BOM and
UTF-16 files, globs, folders, fenced references, Git Bash paths), the repo's
own leak scan, and a collect -> compress -> leak-check run on a fake home
directory.

## Layout

```
SKILL.md                         agent instructions
scripts/collect_traces.py        collector + redaction
scripts/compress_sessions.py     sessions, weekly counts, candidates, digest
scripts/verify_output.py         code / leaks / report / skill checks
references/classification_rubric.md
references/report_template.md
tests/test_pipeline.py
```

## License

MIT. See `LICENSE`.
