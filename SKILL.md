---
name: routine-miner
description: Mines the user's local shell, browser, file and custom-log activity from the last two weeks for repeated routines, classifies each as full automation, half automation (human in the loop) or not worth automating, and writes a report plus verified automation scripts. Use when the user asks what they keep doing by hand, which routines or habits to automate, or for an automation audit of their own computer activity.
---

# Routine Miner

Finds work the user repeats across weeks and turns the stable parts into
scripts. All processing is local; the scripts read the user's own history
files and write only inside the current working directory.

Python 3.9+ standard library only. In the commands below:

- `PY` is `python3` on macOS and Linux and `py -3` on Windows. On Windows try
  `py -3` first: `python` and `python3` are often the Microsoft Store
  placeholder (prints "Python", exit code 9009).
- `SKILL_DIR` is the full path of this skill's folder (for a personal
  install, `~/.claude/skills/routine-miner`, on Windows
  `$HOME\.claude\skills\routine-miner`). Always call the scripts by full
  path; do not `cd` into the skill folder.
- `RM` is `routine-miner` inside the OS temp directory: `${TMPDIR:-/tmp}/routine-miner`
  on macOS and Linux, `$env:TEMP\routine-miner` on Windows. Raw traces,
  the digest and candidates go there, never into the skill folder or the
  user's project.

## When to use

- "What do I do over and over that I could automate?"
- "Look at my last two weeks and find routines."
- "Audit my shell/browser habits for automation."

Do not use it for analysing someone else's machine or data the user does not own.

## Workflow

### 1. Confirm scope before reading anything

Tell the user, in one short message, what will be read and ask which sources
to include:

- shell history (bash, zsh, fish, PowerShell)
- browser history of every Chrome / Edge / Brave / Vivaldi / Opera / Firefox
  profile (Safari on macOS if the terminal has Full Disk Access)
- names and times of files modified under Documents, Desktop, Downloads
  (contents are never read)
- any custom JSONL/CSV logs they point to

State that raw traces go to the temp folder `RM`, are redacted before they
are written (secrets, e-mail addresses, search text, sign-in, banking,
government and health sites), and should be deleted afterwards. Ask whether
any other site should be treated as sensitive (`--sensitive-domains`). Wait
for the user's answer.

### 2. Collect

```
PY "SKILL_DIR/scripts/collect_traces.py" --days 14 --sources shell,browser,files --out "RM/traces.jsonl"
```

Options: `--file-root DIR` (repeatable) to scan other folders, `--log FILE`
(repeatable) for custom logs, `--sensitive-domains a.com,b.org` for extra
sites to reduce to their host name, `--list-profiles` to show which browser
profiles were found. Warnings (unreadable databases, no history found,
malformed custom logs) are printed to stderr; report them, do not retry with
elevated rights. On Windows, PowerShell history has no timestamps, so it only
adds frequency counts; say so if shell routines are what the user expects.

### 3. Compress

```
PY "SKILL_DIR/scripts/compress_sessions.py" "RM/traces.jsonl" --out "RM/digest.md" --json-out "RM/candidates.json"
```

Read `RM/digest.md`. Do not read `traces.jsonl` into context
unless a specific pattern needs checking; the digest already holds the
ranked candidates, per-week counts, co-occurring actions and sessions.

### 4. Pick and classify routines

Start from the "Ranked candidates" and "Weekly candidates" tables, then
confirm each one against the chronological sessions. A candidate is a routine
only if it shows up on several days and in both weeks, or, for a weekly
candidate, in every week on the same weekday. Merge chains and pairs that
describe the same task into one routine. If the digest starts with the
single-week warning, tell the user the result cannot separate routines from
one-off work and offer to rerun with `--days 14`.

Classify every routine with `references/classification_rubric.md`. When the
rubric gives "Half", say which step stays with the human and why.

### 5. Write the outputs

Write everything into `routine-miner-output/` in the current directory:

- `routine-miner-output/report.md`, following
  `references/report_template.md` exactly (headings and table columns are
  checked by the verifier);
- one script per Full routine in `routine-miner-output/automations/`, in the
  user's shell language (PowerShell on Windows unless they use bash/WSL,
  bash/zsh on macOS and Linux, Python when logic is non-trivial);
- for Half routines, a script that does the mechanical part and stops with a
  clear prompt at the human step, or a blueprint in the report if no script
  is reasonable.

Script rules:

- no absolute personal paths: use `$HOME`, `~`, `$env:USERPROFILE`,
  `Path.home()` or a parameter;
- no secrets inline: read them from environment variables or the OS keychain;
- dry-run by default for anything that deletes, moves, sends or publishes;
  require an explicit `--apply` / `-Apply` flag;
- a header comment naming the routine it automates and how to run it.

### 6. Verify, fix, repeat

```
PY "SKILL_DIR/scripts/verify_output.py" all routine-miner-output
```

This compiles every script, checks the report structure and that each Full
row points to a real file, and scans all outputs for personal paths, the
local user and host name, e-mail addresses and secrets. Fix every failure and
run it again until it exits 0. A `skip` means the checker tool (bash, pwsh,
node) is not installed; mention it in the reply.

### 7. Reply (dual output)

The chat reply and the files have different jobs:

- **Chat reply**: the candidates table only (routine, frequency, estimated
  time per week, class), the verifier result line, and the path to
  `routine-miner-output/report.md`. No raw URLs, commands or file names from
  the traces beyond what the table needs.
- **Files**: full evidence, blueprints and scripts.

Then offer, as separate yes/no questions, to (a) delete the `RM` folder
and (b) schedule any of the Full scripts. Do not run, schedule or install a
generated script without an explicit yes for that script.

## Rules

- Never upload traces, the digest or the report anywhere.
- Never weaken redaction to "see more"; if a routine is hidden behind
  `[REDACTED]`, describe it at the level that is visible.
- Never automate login, payment, or sending messages to other people as
  Full; those are Half at most (see the rubric).
- If the digest shows fewer than 3 days of data, say the window is too short
  to separate routines from one-offs and stop after step 3.
