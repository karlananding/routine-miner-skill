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

## Pipeline

```
collect_traces.py  ->  .routine-miner/traces.jsonl   (redacted events)
compress_sessions.py -> .routine-miner/digest.md     (sessions, weekly counts, ranked candidates)
agent              ->  routine-miner-output/report.md + automations/*
verify_output.py   ->  pass/fail per file
```

### 1. Collect

```sh
python3 scripts/collect_traces.py --days 14 --sources shell,browser,files --out .routine-miner/traces.jsonl
```

```
wrote 1951 events (1781 dated) to .routine-miner/traces.jsonl
  shell    170
  browser  1778
  files    3
```

| Source | Where it reads | Timestamps |
|---|---|---|
| bash | `~/.bash_history` | only with `HISTTIMEFORMAT` set (`#1765900000` lines) |
| zsh | `~/.zsh_history`, `~/.histfile`, `$HISTFILE` | only with `EXTENDED_HISTORY` |
| fish | `~/.local/share/fish/fish_history` | yes |
| PowerShell | PSReadLine `ConsoleHost_history.txt` (Windows `%APPDATA%`, or `~/.local/share/powershell` elsewhere) | no |
| Chromium family | every profile (`Default`, `Profile N`) of Chrome, Edge, Brave, Vivaldi, Chromium, Opera | yes |
| Firefox | every profile under the OS's Firefox profiles directory, including snap | yes |
| Safari | `~/Library/Safari/History.db` (macOS, terminal needs Full Disk Access) | yes |
| Files | names and mtimes under Documents, Desktop, Downloads (or `--file-root`), depth 4; contents are never opened | yes |
| Custom | `--log file.jsonl` / `--log file.csv` with `timestamp`/`ts`/`time` plus optional `source`, `action`, `target`, `title` | yes |

Browsers keep their history database locked. The collector copies the
database and its `-wal`/`-journal` file to a temp directory and reads the
copy, so it works while the browser is open and includes rows that have not
been checkpointed yet. `--list-profiles` prints what it found, for example:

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
times are read as local time.

### 2. Compress

```sh
python3 scripts/compress_sessions.py .routine-miner/traces.jsonl --out .routine-miner/digest.md --json-out .routine-miner/candidates.json
```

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
7. Renders the tables, then the sessions, shrinking previews until the digest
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
| 2 | Weekly invoice export | pair `web:billing.example.com + file:.pdf@invoices` | Fridays | 15 min | Half | `automations/invoice_export.py` (stops before upload) |
| 3 | Checking three dashboards | chain3 of `web:` visits, 9 days | daily | 10 min | None | reading is the work |

Generated scripts default to a dry run for anything that deletes, moves,
sends or publishes. The agent does not run or schedule them unless you say yes
to that specific script.

### 4. Verify

```sh
python3 scripts/verify_output.py all routine-miner-output
```

Real output on Windows for a sample directory with one planted leak:

```
[PASS] report routine-miner-output\report.md  structure ok
[PASS] code   routine-miner-output\automations\clean_downloads.ps1  PowerShell parse ok
[PASS] leaks  routine-miner-output\automations\clean_downloads.ps1  no personal paths or secrets
[PASS] code   routine-miner-output\automations\invoice_export.py  python compile ok
[FAIL] leaks  routine-miner-output\automations\invoice_export.py  line 2: personal path '/Users/jdoe'
[PASS] code   routine-miner-output\automations\morning_sync.sh  bash -n ok
[PASS] leaks  routine-miner-output\automations\morning_sync.sh  no personal paths or secrets
[PASS] leaks  routine-miner-output\report.md  no personal paths or secrets
7/8 checks ok, FAILED
```

| Check | What it does |
|---|---|
| `code` | Python: `ast.parse` + `compile`. JSON: parse. Shell: `bash -n`. PowerShell: the PowerShell parser via `pwsh`/`powershell`. JS: `node --check`. AppleScript: `osacompile`. A missing tool gives `SKIP`, not `FAIL` (`--strict` turns skips into failures). |
| `leaks` | `C:\Users\<name>`, `/Users/<name>`, `/home/<name>`, the current user and host name, e-mail addresses (except `example.com`, reserved `.test`/`.example`/`.invalid` domains and `noreply`), provider API keys, JWTs, private keys, and string literals assigned to `password`/`token`/`api_key`/`secret`. A line with `leak-check: ignore` is skipped. |
| `report` | The four required headings, the exact candidates table header, Class in {Full, Half, None}, and every Full row's backticked script exists. |
| `skill` | `SKILL.md` frontmatter: `name` is lowercase-hyphenated, at most 64 characters, `description` at most 1024 characters, no angle brackets, and every `scripts/`/`references/` path in the body exists. |

Exit code is 0 only if nothing failed.

## Privacy

- All three scripts read local files and write only to the paths you pass
  (default `.routine-miner/` in the current directory). They make no network
  calls. `grep -nE "urllib\.request|http\.client|socket\." scripts/*.py`
  finds one line: `socket.gethostname()`, used by the leak check to look for
  the machine name in generated files.
- Redaction happens in the collector before anything is written:
  - API keys (OpenAI/Anthropic style, Google, GitHub, GitLab, AWS, Slack,
    Stripe, npm), JWTs, bearer tokens, PEM private keys;
  - `NAME_TOKEN=...`, `password: ...`, `--password ...` and `user:pass@` in URLs;
  - card numbers that pass the Luhn check, US SSNs, Korean resident numbers;
  - e-mail addresses become `[EMAIL]`;
  - URL query values whose key looks like a token, code, session or signature;
    fragments are dropped;
  - banking, payment, crypto, identity-provider and login/2FA pages keep only
    `scheme://host/[REDACTED]`, and their page titles are blanked;
  - the home directory becomes `~`; other `C:\Users\x`, `/Users/x`,
    `/home/x` segments become `<user>`.
- On macOS and Linux the traces file is created with mode 600.
- The digest is what the agent reads. With a hosted model, that digest is
  sent to the model provider as part of the conversation, the same as any
  file you open with the agent. Read `.routine-miner/digest.md` first if that
  matters to you.
- Delete `.routine-miner/` when you are done. The skill asks before deleting.

## Limitations

- Plain bash history without `HISTTIMEFORMAT`, zsh without
  `EXTENDED_HISTORY`, and PowerShell history have no timestamps. Those lines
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
python3 -m unittest discover -s tests -v
```

41 tests, standard library only (pytest also works). They cover: reading a
Chromium database under an exclusive SQLite lock and with un-checkpointed WAL
rows, profile discovery for Windows/macOS/Linux layouts, a corrupt profile,
shell history formats, redaction, file and custom-log collection, week
bucketing and idle-gap sessions, chain merging and pruning, digest budget,
the verifier, and a collect -> compress -> leak-check run on a fake home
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
