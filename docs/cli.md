# Command reference

Run commands as `python3 -m crosscheck COMMAND`. `--help` works on every command.

## Conventions

- `--root DIR`, `--json` and `--now ISO8601` work before or after the subcommand.
  See the [README](../README.md#behavior-shared-by-all-commands).
- Exit `0` is success. Exit `1` is a refusal and `2` a usage error; both write only
  to stderr and change nothing.
- Halting at a limit is not an error. `run`, `decide` and `tokens record` then save
  the new state, open a check-in and exit `0`.
- With `--json`, stdout is the single object shown under each command.
- IDs are opaque strings. Lists are in creation order.
- Names are compared ignoring case and surrounding spaces.

## Setup, lines and tasks

| Command | JSON result |
|---|---|
| `init [--max-source-bytes N]` | `root`, `db_path`, `max_source_bytes` |
| `line create --title T --goal G` | `line_id`, `title`, `goal`, `status` |
| `line list` | `lines`: `line_id`, `title`, `goal`, `status`, `parent_line_id`, `parent_report_id`, `parent_finding_id` |
| `line close LINE_ID` | `line_id`, `status` |
| `task create --line LINE_ID --question Q --decision-for D [--author A]` | `task_id`, `line_id`, `question`, `decision_for`, `author`, `status` |
| `task list [--line LINE_ID]` | `tasks`: the fields above plus `scheduled`, `schedule_id`, `late` |
| `task show TASK_ID` | `task`, `sources`, `reports` |
| `status [--line LINE_ID]` | `lines`: `line_id`, `title`, `status`, `charter_status`, `open_tasks`, `rounds_since_checkin`, `output_tokens_since_checkin`; and the counts `open_checkins`, `active_schedules` |

A line is `open`, `pending_approval` (a fork nobody has approved), `paused`, `stopped`
or `closed`. Only open lines take new work.

`init` is safe to repeat. Run it again after upgrading CrossCheck: it adds any
missing tables and keeps existing data.

## `fetch TASK_ID URL [--allow-loopback] [--max-bytes N]`

Saves a scrubbed, hash-locked copy of the URL. The task and its line must be open.

```json
{"source_id": "...", "task_id": "...", "url": "...", "final_url": "...",
 "file_path": "...", "sha256": "...", "truncated": false, "redactions_count": 0}
```

A blocked scheme or address prints `blocked_address`. See the
[threat model](threat-model.md#fetching-ssrf-guard).

## `report submit TASK_ID REPORT_JSON [--author A] [--changed | --no-changed]`

Verifies and stores a report. The README shows the
[input format](../README.md#quickstart).

```json
{"report_id": "...", "task_id": "...", "author": "...", "status": "submitted",
 "changed": true, "report_path": "..."}
```

## `review submit TASK_ID REVIEW_JSON --reviewer NAME`

Reviews the task's submitted report. The reviewer must not be its author.

```json
{
  "checks": [{"finding_id": "F1", "verdict": "holds", "note": "Matches in context"}],
  "counter_search_note": "Looked for contrary reports and found none",
  "overall_note": "",
  "contradicts_reports": ["REPORT_ID"]
}
```

- `checks` must cover every load-bearing finding, at most once each. `note` may be
  empty.
- `verdict` is `holds`, `overstated`, `not_supported` or `could_not_check`.
- `counter_search_note` must not be empty. `overall_note` may be.
- `contradicts_reports` is optional and lists approved reports in the same line.
  It counts toward `synth due` only if this review approves the report.

```json
{"review_id": "...", "report_id": "...", "report_status": "approved",
 "needs_escalation": false, "single_source_warnings": ["F1"], "checkin_id": "..."}
```

- **Returned** if any finding is `not_supported` or a load-bearing one is
  `overstated`. The task stays open for a new report.
- **Approved** otherwise. The task closes. If the line has no active charter, a
  check-in opens: `decision` if the report proposes a next task, `info` if its
  `next_task` is `none needed`. Otherwise `checkin_id` is null.
- `needs_escalation` is true if a load-bearing finding is `could_not_check`. It is
  advice only.
- `single_source_warnings` lists the load-bearing sourced findings when all their
  sources share one origin. Sources in a line share an origin if they have the same
  final URL or the same saved bytes, directly or through a chain of such matches.

## `checkin list [--line LINE_ID] [--status open|resolved]`

```json
{"checkins": [{"checkin_id": "...", "line_id": "...", "task_id": "...",
  "report_id": "...", "schedule_id": null, "kind": "decision", "status": "open",
  "title": "...", "summary": "...", "action": null, "note": null}]}
```

## `checkin approve CHECKIN_ID --action continue|approve|drop [--note TEXT]`

Resolves an open check-in and records the action and note.

```json
{"checkin_id": "...", "line_id": "...", "status": "resolved", "action": "approve",
 "line_status": "open"}
```

| Kind | Action | Effect |
|---|---|---|
| `limit_rounds`, `limit_tokens`, `empty_rounds`, `escalation`, `worker_failed` | `continue` | Reopens the line, resets its limit counters and resumes the schedules the halt paused |
| `unanswered_decisions` | `continue` | Resumes the schedule from its next future slot, if it is still paused for this reason |
| `fork_approval` | `approve` | Opens the forked line |
| `fork_approval` | `drop` | Stops the forked line |
| any other combination | | Resolves the check-in only |

Continuing does not start a run. Use `crosscheck run` again.

## Schedules

| Command | JSON result |
|---|---|
| `schedule create --line LINE_ID --question Q --decision-for D --cadence C --at HH:MM [--weekday 0-6] [--day 1-28] [--pause-after N]` | `schedule_id`, `line_id`, `status`, `next_due_at` |
| `schedule approve SCHEDULE_ID` | `schedule_id`, `status`, `next_due_at` |
| `schedule update SCHEDULE_ID [--question Q] [--cadence C] [--at HH:MM] [--weekday 0-6] [--day 1-28]` | `schedule_id`, `status`, `approval_reset`, `next_due_at` |
| `schedule pause SCHEDULE_ID [--reason TEXT]` | `schedule_id`, `status`, `pause_reason` |
| `schedule resume SCHEDULE_ID` | `schedule_id`, `status`, `next_due_at` |
| `schedule list [--line LINE_ID]` | `schedules`: `schedule_id`, `line_id`, `question`, `cadence`, `at`, `status`, `pause_reason`, `last_run_at`, `next_due_at` |

- `--cadence` is `daily`, `weekly` or `monthly`. `--at` is a zero-padded 24-hour
  UTC time.
- `--weekday` is for weekly schedules only: 0 is Monday (the default), 6 is Sunday.
  `--day` is for monthly schedules only and defaults to 1.
- `create` needs an open line. The schedule starts as `pending_approval`.
- `approve` needs `pending_approval`, `pause` needs `active` and `resume` needs
  `paused`. Any other status is refused.
- `update` needs at least one option and always returns the schedule to
  `pending_approval`. `approval_reset` is true if it was active.
- `next_due_at` is always later than the current time. Slots that pass while a
  schedule is paused or awaiting approval are dropped.

### Automatic pause

This applies to lines without an active charter. Approving a scheduled report that
proposes a next task opens a `decision` check-in. When a schedule's latest `N`
approved reports (`--pause-after`, default 3) all have that check-in still open,
the schedule pauses with reason `unanswered_decisions` and a check-in of that kind
opens. Resolving one of the decisions, or a report whose `next_task` is
`none needed`, breaks the run.

Continuing the schedule does not answer the decisions. If they stay open, the next
report that proposes a task pauses it again.

If `CROSSCHECK_NOTIFY_CMD` is set, it gets a `schedule_paused`
[event](#notify-protocol).

## `tick`

Creates tasks for active schedules on open lines that are due. Run it from
[cron](../README.md#recurring-questions); there is no daemon.

```json
{"now": "2026-12-05T12:00:00Z",
 "created_tasks": [{"task_id": "...", "schedule_id": "...", "late": true, "slots_covered": 3}],
 "skipped_open": [{"schedule_id": "...", "open_task_id": "..."}],
 "auto_paused": []}
```

- Each due schedule gets one task, however many slots were missed. `slots_covered`
  counts them.
- `late` is true if more than one slot is covered or the oldest is over 60 seconds
  past.
- If the schedule's previous task is still open, the slot is dropped and listed in
  `skipped_open`.
- Simultaneous ticks are safe: one creates the task and the others report nothing.
- `auto_paused` is always empty. Automatic pauses happen in `review submit`.
- Scheduled tasks have no author, so pass `--author` to `report submit`.

To test a schedule, pass `--now` to each command to act as the clock:

```sh
python3 -m crosscheck schedule approve SCHEDULE_ID --now 2026-12-01T08:00:00Z
python3 -m crosscheck tick --now 2026-12-01T09:00:00Z
```

## `synth due LINE_ID [--threshold N]`

Says whether the line needs a new synthesis.

```json
{"line_id": "...", "due": true, "reasons": ["threshold_reached", "contradiction_flagged"],
 "approved_since_last": 3, "contradictions_since_last": 1}
```

It is due after `N` approvals (default 3) or one flagged contradiction since the
last synthesis. A report counts from when it was approved, not when it was submitted.

## `synth submit LINE_ID SYNTH_JSON --author NAME`

Verifies and stores a synthesis of the line's approved reports.

```json
{
  "agreements": [
    {"id": "S1", "claim": "Output rose 18%", "mark": "sourced",
     "refs": [{"report_id": "REPORT_ID", "finding_id": "F1"}]}
  ],
  "contradictions": [
    {"claim": "Reports differ on Q4", "refs": [{"report_id": "REPORT_ID", "finding_id": "F3"}]}
  ],
  "unknowns": ["Q4 output"],
  "next_task": "none needed"
}
```

- Every agreement and contradiction needs at least one ref. Each ref must name a
  finding with verdict `holds` in an approved report of this line.
- An agreement's `mark` cannot be stronger than its weakest ref, in the order
  `guess`, `derived`, `sourced`. A finding derived from a guess, at any depth,
  counts as a guess.

```json
{"synth_id": "...", "line_id": "...", "independent_sources": {"S1": 1},
 "independent_author": true, "overlapping_authors": []}
```

- `independent_sources` counts the distinct origins behind each agreement, tracing
  derived findings back to their sources. It is 0 if there are none.
- `independent_author` is false if the author wrote any cited report. The synthesis
  is still accepted, and `overlapping_authors` names them.

## Charters

| Command | JSON result |
|---|---|
| `charter set LINE_ID CHARTER_JSON` | `line_id`, `status`, `approval_reset` |
| `charter approve LINE_ID` | `line_id`, `status` |
| `charter pause LINE_ID` | `line_id`, `status` |
| `charter show LINE_ID` | `line_id`, `status`, `charter`, `rounds_since_checkin`, `output_tokens_since_checkin`, `empty_rounds_streak` |

```json
{
  "goal": "Verify Q3 solar growth",
  "in_scope": ["Q3 2026 solar output"],
  "out_of_scope": ["Share prices"],
  "follow_up_rules": [
    {"id": "R-DEEPEN", "when": "A claim rests on one source", "action": "follow_up"}
  ],
  "finished_when": "The growth figure is confirmed or refuted",
  "must_escalate": ["Sources that contradict each other"],
  "max_rounds": 5,
  "max_open_questions": 3,
  "max_output_tokens": 20000
}
```

- `max_output_tokens` is required. `max_rounds` defaults to 5 and
  `max_open_questions` to 3. All are at least 1.
- A rule's `action` is `follow_up`, `fork_line`, `synthesize`, `emit_report`,
  `escalate` or `stop`.
- A new charter is `pending_approval`. `approve` accepts a pending or paused charter,
  and `pause` needs an active one.
- Changing an active charter returns it to `pending_approval`, with `approval_reset`
  true. The exception is a change that only lowers limits, which stays active.
- While a charter is active, `task create` is refused with `limit_open_questions` once
  the line has `max_open_questions` open tasks. Scheduled tasks are still created.

## `decide LINE_ID DECISION_JSON [--notify-cmd CMD] [--notify-timeout SEC]`

Applies one decision. The line must be open with an active charter.

```json
{"action": "follow_up", "rule_id": "R-DEEPEN", "source_report_id": "REPORT_ID",
 "rationale": "Only one source so far", "found_new": true,
 "question": "Does a second source agree?", "decision_for": "Capex plan"}
```

`found_new` defaults to true. The other fields above the action's own are required.

| Action | Own fields | Effect | Line becomes | `stop_reason` | Events |
|---|---|---|---|---|---|
| `follow_up` | `question`, `decision_for` | Creates a task | `open` | null | |
| `synthesize` | `question`, `decision_for` (both optional) | Creates a task | `open` | null | |
| `fork_line` | `fork_title`, `fork_goal`, optional `parent_finding_id` | Creates a line that waits for approval | `open` | `forked` | `line_forked` |
| `emit_report` | optional `title` | Writes the brief | `closed` | `finished` | `report_ready`, `line_finished` |
| `escalate` | `reason` | Opens an `escalation` check-in | `paused` | `escalated` | `checkin_needed` |
| `stop` | `reason` | Opens an `info` check-in | `stopped` | `stopped` | `line_stopped` |

What a decision must cite:

- `follow_up` and `fork_line` need a `rule_id` from the charter and an approved report
  of this line. If the line has no approved reports, `follow_up` must instead use
  `rule_id` `"goal"` and a null `source_report_id`.
- `synthesize` and `emit_report` need an approved report. For `escalate` and `stop`
  it may be null. Their `rule_id` is recorded but not checked.
- The rule's own `action` is guidance for the planner. It is not compared with the
  decision's action.

Limits are applied in this order:

1. If the cited report is new to the round count and was not submitted with
   `--no-changed`, its round is counted. Each report counts once.
2. Two counted rounds in a row with `found_new` false stop the line
   (`two_empty_rounds`), whatever the action was.
3. An action that would create work pauses the line instead if the token limit
   (`limit_tokens`) or round limit (`limit_rounds`) is reached. The result then has
   `action` `escalate`.
4. A new task beyond `max_open_questions` is refused with exit `1`, and the round is
   not counted.

Any halt that pauses or stops the line also pauses its active schedules.

```json
{"decision_id": "...", "action": "follow_up", "stop_reason": null,
 "created_task_id": "...", "forked_line_id": null, "fork_status": null,
 "report_path": null, "checkin_id": null, "line_status": "open"}
```

### The brief

`emit_report` writes `reports/LINE_ID-brief.md` and `reports/LINE_ID-brief.json`. The
JSON has `line_id`, `title`, `findings`, `sources`, `unknowns`, `forked_lines` and
`metrics`. Every finding of every approved report is listed, with the reviewer's
`verdict` (`unchecked` if there was none) and an `effective_mark`, which is `guess`
for anything derived from a guess. `sources` holds the cited ones.

## `run LINE_ID`

Works an open line with an active charter until something halts it.

| Option | Default | Meaning |
|---|---|---|
| `--writer-cmd`, `--reviewer-cmd`, `--planner-cmd` | see below | Command for one role |
| `--worker-cmd` | see below | Command for every other role |
| `--max-steps N` | 30 | Worker calls before stopping |
| `--worker-timeout SEC` | 30 | Time per call before the worker and its children are killed |
| `--allow-loopback` | off | Permit loopback fetches, for tests only |
| `--notify-cmd CMD`, `--notify-timeout SEC` | `$CROSSCHECK_NOTIFY_CMD`, 5 | Alert command |

A role's command is the first one set of: its own option, `--worker-cmd`,
`CROSSCHECK_WRITER_CMD` (or `_REVIEWER_CMD`, `_PLANNER_CMD`), then
`CROSSCHECK_WORKER_CMD`. All three roles need one before the run starts. Commands are
split like shell words but run without a shell.

Each iteration takes the first case that applies:

1. An open task has a submitted report: the reviewer reviews it.
2. A task is open: the writer writes its report.
3. Otherwise the planner decides, based on the latest approved report if there is one.

```json
{"line_id": "...", "line_status": "closed", "rounds_completed": 1, "steps_executed": 5,
 "stop_reason": "finished", "checkin_id": null, "forked_lines": [],
 "report_path": "...", "notifications_sent": 2}
```

`stop_reason` is one from the `decide` table, or `limit_rounds`, `limit_tokens`,
`two_empty_rounds`, `max_steps` or `worker_failed`. It is also `stopped`, with no
check-in, if someone halts the line or pauses its charter during the run.

All progress is stored, so another `run` resumes it. Run only one at a time per line.

### Worker protocol

The worker gets this on stdin:

```json
{
  "role": "writer", "step": "write",
  "line": {"line_id": "...", "title": "...", "goal": "..."},
  "charter": {},
  "task": {"task_id": "...", "question": "...", "decision_for": "..."},
  "sources": [{"source_id": "...", "url": "...", "final_url": "...", "sha256": "...",
    "truncated": false, "redactions_count": 0, "text": "..."}],
  "report": null, "review": null, "retry_error": null
}
```

| Role | `step` | `report` and `review` |
|---|---|---|
| `writer` | `write` | The returned report and its review when revising, else null |
| `reviewer` | `review` | The submitted report; `review` is null |
| `planner` | `decide` | The latest approved report and its review. With no approved report, these and `task` are null |

`report` is the submitted JSON plus `report_id`, `author`, `status` and `changed`.
`review` is the review JSON plus `review_id`, `reviewer`, `report_status`,
`needs_escalation` and `single_source_warnings`. A saved copy that no longer matches
its hash is left out of `sources`.

It exits `0` after printing one of these:

```json
{"ok": true, "fetch_urls": ["https://..."], "metrics": {}}
{"ok": true, "payload": {}, "changed": true, "metrics": {}}
```

- `payload` is the input of `report submit`, `review submit` or `decide`. `changed` is
  for reports only and defaults to true.
- A writer may ask for `fetch_urls` instead, once per report. It is then called again
  with the new `sources`.
- `metrics` has `tokens_in`, `tokens_out`, `tokens_cached`, `cost_usd`, `adapter` and
  `model`. All but `tokens_out` are optional. If `tokens_out` is missing or null, the
  line halts with `limit_tokens`.
- Reports are stored as `run:writer` and reviews as `run:reviewer`.

If a reply or fetch is refused, the worker is called once more with the reason in
`retry_error`. The line pauses with `worker_failed` after a second refusal in a row, a
second returned report on one task, a non-zero exit, a timeout, unusable JSON or
anything but `"ok": true`. The check-in quotes the end of the worker's stderr, with
known secret formats redacted.

If a call reaches the token limit, a report or review it returned is kept, but a
decision is not applied.

### Notify protocol

`--notify-cmd` overrides `CROSSCHECK_NOTIFY_CMD`; an empty value turns alerts off. The
command runs without a shell and gets one JSON object on stdin:

```json
{"event": "checkin_needed", "timestamp": "2026-12-05T13:00:00Z", "line_id": "...",
 "task_id": null, "report_id": "...", "parent_line_id": null, "title": "...",
 "summary": "...", "recommended_action": "...", "reply_cmd": "crosscheck ..."}
```

Events are `checkin_needed`, `report_ready`, `line_forked`, `schedule_paused`,
`line_finished` and `line_stopped`. For `line_forked`, `line_id` is the new line and
`parent_line_id` the one it came from.

The command is killed at the timeout. Its output is discarded, and each attempt is
logged in the `notifications` table as `sent`, `failed` or `timeout`. A failure never
affects the command that sent it.

## `tokens record --line LINE_ID --role ROLE`

Records one agent call. `run` does this itself; use it for work done outside `run`.

Options: `--task TASK_ID`, `--tokens-in N`, `--tokens-out N|null`, `--tokens-cached N`,
`--duration-ms N`, `--cost-usd F`, `--adapter`, `--model`, `--outcome`,
`--notify-cmd CMD`, `--notify-timeout SEC`. `ROLE` is `writer`, `reviewer`, `planner` or
`synthesizer`.

```json
{"metric_id": "...", "line_id": "...", "output_tokens_since_checkin": 950,
 "limit_tripped": false, "checkin_id": null, "line_status": "open"}
```

On an open line with an active charter, reaching `max_output_tokens` pauses the line
and opens a `limit_tokens` check-in. So does a null or omitted `--tokens-out`, because
unknown usage cannot be held to a limit. On other lines usage is only recorded.
Without a charter, `output_tokens_since_checkin` is the line's total so far.

## `metrics [--line LINE_ID]`

Totals for one line or all of them.

```json
{"scope": "all",
 "totals": {"duration_ms": 5200, "tokens_in": 500, "tokens_out": 250, "tokens_cached": 0,
   "cost_usd": 0.01, "reports_approved": 1, "reports_returned": 0, "rounds": 1, "forks": 0,
   "avg_tokens_out_per_report": 250.0, "avg_duration_ms_per_task": 3100.0},
 "by_role": {"writer": {"duration_ms": 2100, "tokens_in": 200, "tokens_out": 100,
   "tokens_cached": 0, "cost_usd": 0.004, "count": 2}},
 "by_task": [{"task_id": "...", "line_id": "...", "duration_ms": 3100, "tokens_in": 300,
   "tokens_out": 150, "tokens_cached": 0, "cost_usd": 0.006, "adapter": "...", "model": "..."}]}
```

- `cost_usd` is null if no call reported a cost, else the sum of those that did.
- Unknown output tokens add nothing to the totals, so they can be too low.
- `by_task` covers calls tied to a task. Planner calls in a `run` belong to the line and
  appear only in `totals` and `by_role`.
