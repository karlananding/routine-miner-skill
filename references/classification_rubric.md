# Classification rubric

Every routine gets exactly one class: **Full**, **Half** or **None**.
Work through the gates in order; the first gate that decides wins.

## Gate 1: Is it a routine at all?

Class **None** if any of these is true:

| Condition | Why |
|---|---|
| Seen on fewer than 3 distinct days, and not a weekly candidate (every week, same weekday) | Not enough evidence to tell a habit from a project burst. |
| Seen in only one week of a two-week window, or the window is a single week | Likely tied to a one-off task; a single-week window cannot tell. |
| Estimated saving under 5 minutes per week | Script maintenance costs more than it saves. |
| Steps change every time (different tools, different order) | There is nothing stable to encode. |

## Gate 2: Does a step need a human?

Class **Half** (human in the loop) if any step:

| Step property | Example | Human keeps |
|---|---|---|
| Sends something to another person or system outside the machine | e-mail, chat post, PR comment, form submit to a third party | review and the send action |
| Moves money, buys, trades or signs | payments, checkout, e-signature | the whole step |
| Needs credentials typed or an MFA prompt | login pages, `ssh` with passphrase, `sudo` password | authentication |
| Is irreversible without backup | `rm -rf`, `git push --force`, dropping a table, emptying trash | confirmation |
| Requires judgment on content | choosing which tickets to close, writing a reply, picking a candidate | the decision |
| Depends on a GUI with no API or CLI | clicking through a vendor portal | that GUI step (script prepares inputs, opens the page) |

The script does everything before and after that step, then stops and prints
exactly what the user needs to do.

## Gate 3: Full automation

Class **Full** only if all of these hold:

| Requirement | Check in the digest |
|---|---|
| Inputs are deterministic or derivable (dates, folder contents, git state) | Same targets or the same shape of targets across days |
| Every step has a CLI, API, file operation or scriptable app | Commands and file events, not only page visits |
| Outcome is local and reversible, or idempotent | Re-running causes no harm |
| Stable in both weeks | Per-week counts are both non-zero and of similar size |
| No secret needs to be embedded | Secrets come from env vars or the keychain |

## Estimating time per week

`occurrences per week x minutes per occurrence`. Take minutes from session
durations in the digest; when a routine is part of a longer session, use the
time between its first and last step. Round to whole minutes and say it is an
estimate.

## Tie-breakers

- When a routine is Full except for one outward-facing step, make it Half and
  automate the rest; do not drop it.
- When two candidates are the same task seen through different sources
  (a `git push` chain and a visit to the same repo's pull requests), merge them.
- A browser-only routine (visit A, visit B, visit C) is usually Half or None:
  the visits are reading, and reading is the work. Automate only if the pages
  are dashboards whose data has an export or API.

## Examples

| Routine | Class | Reason |
|---|---|---|
| Every weekday 09:00: `git fetch`, `git pull`, `npm install`, `npm test` in the same repo | Full | All CLI, local, idempotent |
| Download CSV from bank portal, rename, move to `~/Documents/finance/2026/` | Half | Login and download stay manual; rename/move is scripted |
| Open Jira, then the team calendar, then mail | None | Reading, no stable output |
| Export report, attach to e-mail, send to manager on Fridays | Half | Export and draft are scripted; send stays manual |
| Clear `~/Downloads/*.dmg` older than 7 days | Full | Local; script defaults to dry run |
