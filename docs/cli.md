# CLI reference

Run commands as `python3 -m crosscheck COMMAND`, or `crosscheck COMMAND` if installed. Every command
also has `--help`.

- [Basics](#basics)
- [Lines, tasks and sources](#lines-tasks-and-sources)
- [Reports](#reports)
- [Reviews](#reviews)
- [Check-ins](#check-ins)
- [Synthesis](#synthesis)
- [Schedules](#schedules)
- [Charters](#charters)
- [Decisions](#decisions)
- [Run](#run)
- [Worker protocol](#worker-protocol)
- [Notify protocol](#notify-protocol)
- [Metrics and status](#metrics-and-status)

## Basics

Global options go before or after the subcommand:

| Option | Meaning |
|---|---|
| `--root DIR` | Data folder. Falls back to `CROSSCHECK_ROOT`, then `./.crosscheck`. |
| `--json` | Print one JSON object. Without it, output is plain text for people. |
| `--now TIME` | Use this time as the clock, such as `2026-12-01T09:00:00Z`. Falls back to `CROSSCHECK_NOW`, then the real time. A timezone is required. |

| Exit code | Meaning |
|---|---|
| `0` | Done. This includes clean halts such as `limit_rounds` or `worker_failed`: read `stop_reason`. |
| `1` | Refused. The reason is on stderr, stdout is empty and nothing changed. |
| `2` | Command line error, such as a missing option. |

The data folder holds `crosscheck.db`, `sources/` and `reports/`. Every command except `init`
refuses to run until the database exists. IDs are opaque strings. Times are UTC and end in `Z`.

| Environment variable | Same as |
|---|---|
| `CROSSCHECK_ROOT`, `CROSSCHECK_NOW` | `--root`, `--now` |
| `CROSSCHECK_NOTIFY_CMD` | `--notify-cmd`. Also used by `review submit`, which has no such option. |
| `CROSSCHECK_WORKER_CMD` | `--worker-cmd` |
| `CROSSCHECK_WRITER_CMD`, `CROSSCHECK_REVIEWER_CMD`, `CROSSCHECK_PLANNER_CMD` | `--writer-cmd`, `--reviewer-cmd`, `--planner-cmd` |

### `init [--max-source-bytes N]`

Creates the data folder. Safe to repeat. The size cap for saved copies starts at 65536 bytes and
changes only when you pass the option.

Output: `root`, `db_path`, `max_source_bytes`

## Lines, tasks and sources

| Command | Output |
|---|---|
| `line create --title T --goal G` | `line_id`, `title`, `goal`, `status` |
| `line list` | `lines`: those fields plus `parent_line_id`, `parent_report_id`, `parent_finding_id` |
| `line close LINE` | `line_id`, `status` |
| `task create --line LINE --question Q --decision-for D [--author A]` | `task_id`, `line_id`, `question`, `decision_for`, `author`, `status` |
| `task list [--line LINE]` | `tasks`: those fields plus `scheduled`, `schedule_id`, `late` |
| `task show TASK` | `task`, `sources`, `reports` |

Line status is `open`, `pending_approval`, `paused`, `stopped` or `closed`. Task status is `open` or
`closed`. New tasks need an open line. With an active charter, a line at its `max_open_questions`
refuses new ones with `limit_open_questions` on stderr.

### `fetch TASK URL [--allow-loopback] [--max-bytes N]`

Downloads a page into a saved copy. The task and its line must be open.

Output: `source_id`, `task_id`, `url`, `final_url`, `file_path`, `sha256`, `truncated`,
`redactions_count`

- A forbidden scheme or address, at the start or after a redirect, puts `blocked_address` on stderr.
  Other failures do not.
- At most 5 redirects are followed. Anything but a 2xx answer is refused.
- The text is saved as received, with no HTML stripping. Secrets become `[REDACTED]`, and a page over
  the cap ends with `[TRUNCATED]`.
- URL fragments (`#part`) are dropped from `final_url`.

## Reports

### `report submit TASK report.json [--author A] [--changed | --no-changed]`

Output: `report_id`, `task_id`, `author`, `status`, `changed`, `report_path`

The author defaults to the task's author, and one of them is required. A task takes a new report
only if it has none yet or the latest was returned. `--no-changed` marks a scheduled report that
found nothing new.

### Report JSON

```json
{
  "question": "Did pack capacity rise in 2026?",
  "answer": "Yes, by 22 percent in trials.",
  "findings": [
    {"id": "F1", "claim": "Capacity rose 22 percent", "mark": "sourced", "load_bearing": true,
     "source_id": "src_...", "read_date": "2026-12-01",
     "quote": "Battery pack capacity increased by 22 percent"},
    {"id": "F2", "claim": "The target was met", "mark": "derived", "load_bearing": false,
     "derived_from": ["F1"], "derivation": "22 is above the 15 percent target"},
    {"id": "F3", "claim": "2027 may improve again", "mark": "guess", "load_bearing": false}
  ],
  "confidence": "medium",
  "confidence_why": "One direct source",
  "not_found": ["Results from a second lab"],
  "next_task": "none needed"
}
```

- `confidence` is `low`, `medium` or `high`. `not_found` may be empty.
- `load_bearing` marks findings that the answer depends on. The reviewer must check each one.
- A quote needs 12 characters or more after spacing is normalized, must match word for word, and
  cannot contain `[REDACTED]` or `[TRUNCATED]`. The source must belong to this task and be unmodified.
- `derived_from` links must stay inside the report and cannot form a loop.

## Reviews

### `review submit TASK review.json --reviewer R`

Output: `review_id`, `report_id`, `report_status`, `needs_escalation`, `single_source_warnings`,
`checkin_id`

```json
{
  "checks": [{"finding_id": "F1", "verdict": "holds", "note": "Read in context"}],
  "counter_search_note": "Looked for trials with lower figures, found none",
  "overall_note": "",
  "contradicts_reports": []
}
```

Verdicts are `holds`, `overstated`, `not_supported` and `could_not_check`.

- The report is `returned` if any finding is `not_supported`, or a load-bearing one is `overstated`.
  Otherwise it is `approved` and the task closes.
- `needs_escalation` is true if a load-bearing finding is `could_not_check`. It is advice only.
- `single_source_warnings` lists the load-bearing sourced findings when all of them rest on one
  origin. Two sources share an origin if they share a final URL or identical content.
- `contradicts_reports` is optional and names earlier approved reports in the same line.
- Without an active charter, approval opens a check-in: `decision` if the report proposes a next
  task, `info` if it says `none needed`.

## Check-ins

| Command | Output |
|---|---|
| `checkin list [--line LINE] [--status open\|resolved]` | `checkins`: `checkin_id`, `line_id`, `task_id`, `report_id`, `schedule_id`, `kind`, `status`, `title`, `summary`, `action`, `note` |
| `checkin approve CHECKIN --action continue\|approve\|drop [--note N]` | `checkin_id`, `line_id`, `status`, `action`, `line_status` |

| Kind | Action | Effect |
|---|---|---|
| `limit_rounds`, `limit_tokens`, `empty_rounds`, `escalation`, `worker_failed` | `continue` | Counters reset, the line opens, and schedules that paused with it resume. A line you closed meanwhile stays closed. |
| `unanswered_decisions` | `continue` | The schedule resumes. |
| `fork_approval` | `approve` | The new line opens. |
| `fork_approval` | `drop` | The new line stops. |
| anything else | any | The check-in is resolved and nothing else changes. |

## Synthesis

### `synth due LINE [--threshold N]`

Output: `line_id`, `due`, `reasons`, `approved_since_last`, `contradictions_since_last`

Due after 3 newly approved reports (`threshold_reached`) or any contradiction flagged by an approving
review (`contradiction_flagged`). A report counts from its approval.

### `synth submit LINE synth.json --author A`

Output: `synth_id`, `line_id`, `independent_sources`, `independent_author`, `overlapping_authors`

```json
{
  "agreements": [{"id": "S1", "claim": "Capacity rose", "mark": "sourced",
                  "refs": [{"report_id": "rep_...", "finding_id": "F1"}]}],
  "contradictions": [{"claim": "Labs disagree on heat", "refs": []}],
  "unknowns": ["Results from a second lab"],
  "next_task": "none needed"
}
```

- Every reference must be a finding that a review marked `holds`, in an approved report of this line.
- An agreement needs at least one reference and cannot be marked stronger than the weakest one. A
  derived finding that rests on a guess counts as a guess.
- `independent_sources` gives the number of separate origins behind each agreement.

## Schedules

| Command | Output |
|---|---|
| `schedule create --line LINE --question Q --decision-for D --cadence C --at HH:MM [--weekday 0-6] [--day 1-28] [--pause-after N]` | `schedule_id`, `line_id`, `status`, `next_due_at` |
| `schedule approve SCHEDULE` | `schedule_id`, `status`, `next_due_at` |
| `schedule update SCHEDULE [--question Q] [--cadence C] [--at HH:MM] [--weekday 0-6] [--day 1-28]` | `schedule_id`, `status`, `approval_reset`, `next_due_at` |
| `schedule pause SCHEDULE [--reason R]` | `schedule_id`, `status`, `pause_reason` |
| `schedule resume SCHEDULE` | `schedule_id`, `status`, `next_due_at` |
| `schedule list [--line LINE]` | `schedules`: `schedule_id`, `line_id`, `question`, `cadence`, `at`, `status`, `pause_reason`, `last_run_at`, `next_due_at` |

Cadence is `daily`, `weekly` or `monthly`. Weekday 0 is Monday. Times are UTC. A schedule starts as
`pending_approval`, and any update sends it back there. Slots missed while pending or paused are
not made up.

### `tick`

Output: `now`, `created_tasks`, `skipped_open`, `auto_paused`

Creates one task for each active schedule that is due on an open line. Several missed slots become
one task, with `slots_covered` giving the number and `late` set. If the schedule's last task is still
open, nothing is created and it appears in `skipped_open`. `auto_paused` is always empty.

Run it from cron. There is no background service, and simultaneous ticks never create duplicates.
Use `--now` to rehearse a schedule without waiting.

On a line without an active charter, a schedule pauses itself after `--pause-after` (default 3)
approved reports in a row whose decisions nobody answered, and opens an `unanswered_decisions`
check-in.

## Charters

| Command | Output |
|---|---|
| `charter set LINE charter.json` | `line_id`, `status`, `approval_reset` |
| `charter approve LINE` | `line_id`, `status`. For pending or paused charters. |
| `charter show LINE` | `line_id`, `status`, `charter`, `rounds_since_checkin`, `output_tokens_since_checkin`, `empty_rounds_streak` |
| `charter pause LINE` | `line_id`, `status`. For active charters. |

See [examples/charter.json](../examples/charter.json). Required: `goal`, `in_scope`, `out_of_scope`,
`follow_up_rules` (each with `id`, `when`, `action`), `finished_when`, `must_escalate` and
`max_output_tokens`. Optional: `max_rounds` (5) and `max_open_questions` (3).

Changing an active charter sends it back to `pending_approval`, unless the only change is lower limits.

## Decisions

### `decide LINE decision.json [--notify-cmd CMD] [--notify-timeout SEC]`

Output: `decision_id`, `action`, `stop_reason`, `created_task_id`, `forked_line_id`, `fork_status`,
`report_path`, `checkin_id`, `line_status`

The line must be open with an active charter.

```json
{
  "action": "follow_up",
  "rule_id": "R-DEEPEN",
  "source_report_id": "rep_...",
  "rationale": "Heat limits are still unknown",
  "found_new": true,
  "question": "What are the heat limits?",
  "decision_for": "Safety review"
}
```

| Action | Extra fields | Effect | `stop_reason` |
|---|---|---|---|
| `follow_up` | `question`, `decision_for` | New task | `null` |
| `synthesize` | `question` (optional) | New task | `null` |
| `fork_line` | `fork_title`, `fork_goal`, `parent_finding_id` (optional) | New line awaiting approval | `forked` |
| `emit_report` | `title` (optional) | Writes the brief and closes the line | `finished` |
| `escalate` | `reason` | Pauses the line | `escalated` |
| `stop` | `reason` | Stops the line | `stopped` |

`follow_up` and `fork_line` must cite a charter rule and an approved report. The one exception is the
first question on a line with no approved report: `follow_up` with `rule_id` `"goal"` and a null
`source_report_id`. `synthesize` and `emit_report` need an approved report. For `escalate` and `stop`
it may be null.

The brief is `reports/LINE-brief.md`, with the same content in `LINE-brief.json` (`line_id`, `title`,
`findings`, `sources`, `unknowns`, `forked_lines`, `metrics`).

**Rounds.** An approved report counts as one round the first time a decision cites it. Reports
submitted with `--no-changed` never count. `found_new: false` on two rounds in a row stops the line
with `two_empty_rounds`, whatever the action was.

**Limits.** Before `follow_up`, `fork_line` or `synthesize`, the token limit is checked, then the round
limit. If either is reached, the line pauses with `action: "escalate"` and `stop_reason` `limit_tokens`
or `limit_rounds`, and no task is created.

## Run

### `run LINE [options]`

Repeats write, review and decide until something stops it.

| Option | Meaning |
|---|---|
| `--worker-cmd CMD` | Command for every role |
| `--writer-cmd`, `--reviewer-cmd`, `--planner-cmd` | Command for one role; wins over `--worker-cmd` |
| `--notify-cmd CMD`, `--notify-timeout SEC` | Where events go, and how long to wait (5) |
| `--max-steps N` | Most worker calls in this run (30) |
| `--worker-timeout SEC` | Limit for one worker call (30). Real models often need more. |
| `--allow-loopback` | For tests only |

Options win over environment variables. All three roles need a command, or `run` refuses.

Output: `line_id`, `line_status`, `rounds_completed`, `steps_executed`, `stop_reason`, `checkin_id`,
`forked_lines`, `report_path`, `notifications_sent`

| `stop_reason` | Line becomes | To go on |
|---|---|---|
| `finished` | `closed` | Read the brief |
| `forked` | `open` | Approve or drop the new line, then run again |
| `max_steps` | `open` | Run again |
| `limit_rounds`, `limit_tokens`, `escalated`, `worker_failed` | `paused` | `checkin approve CHECKIN --action continue`, then run again |
| `two_empty_rounds` | `stopped` | The same |
| `stopped` | `stopped` | Nothing: the line is over |

If you halt the line or pause its charter during a run, the run ends at its next step.

Do not start two runs on the same line at once. They would redo each other's work.

## Worker protocol

A worker is any command. It is started once per step, without a shell, gets one JSON object on
stdin and must print one JSON object on stdout and exit 0. Its stderr is discarded.

Request:

| Field | Content |
|---|---|
| `role`, `step` | `writer`/`write`, `reviewer`/`review` or `planner`/`decide` |
| `line` | `line_id`, `title`, `goal` |
| `charter` | The active charter |
| `task` | `task_id`, `question`, `decision_for`, or null on the first decision |
| `sources` | The task's saved copies: `source_id`, `url`, `final_url`, `sha256`, `truncated`, `redactions_count`, `text` |
| `report` | The report under review, the latest approved report when deciding, or the returned one when rewriting. Else null. |
| `review` | The review of that report, or null |
| `retry_error` | Why the last answer was refused, or null |

Answers:

```json
{"ok": true, "fetch_urls": ["https://example.com/page"], "metrics": {"tokens_out": 40}}
{"ok": true, "payload": {}, "changed": true, "metrics": {"tokens_out": 900}}
```

`payload` is the [report](#report-json), [review](#reviews) or [decision](#decisions) JSON for the step.
A writer may ask for `fetch_urls` once per report instead of sending a payload, and is then called
again with the pages in `sources`. `changed` applies to writers only and defaults to true.

`metrics` takes `tokens_in`, `tokens_out`, `tokens_cached`, `cost_usd`, `adapter` and `model`. If
`tokens_out` is missing or null, the line pauses with `limit_tokens`, because a limit that cannot be
measured cannot be kept. Tokens are counted before an answer is used, so the answer that breaks the
limit is discarded.

A refused answer or failed fetch gets one retry. The line pauses with `worker_failed` after a second
refusal in a row, a second returned report on one task, a crash, a timeout, invalid JSON, or
`ok` that is not true. A timed-out worker is killed along with its child processes.

In a run, the author is `run:writer` and the reviewer is `run:reviewer`.

[examples/mock_worker.py](../examples/mock_worker.py) is a complete offline worker.

## Notify protocol

The notify command is started once per event and gets this on stdin:

`event`, `timestamp`, `line_id`, `task_id`, `report_id`, `parent_line_id`, `title`, `summary`,
`recommended_action`, `reply_cmd`

| Event | When |
|---|---|
| `checkin_needed` | A line paused and needs you |
| `line_forked` | A new line awaits approval |
| `report_ready`, `line_finished` | A brief was written, in this order |
| `line_stopped` | A line stopped |
| `schedule_paused` | A schedule paused over unanswered decisions |

Fields that do not apply are null. `reply_cmd` is a suggested command to run after you have read the
check-in. Each attempt is logged in the `notifications` table as `sent`, `failed` or `timeout`. A
broken notifier never stops anything.

[examples/mock_notify.py](../examples/mock_notify.py) is a complete offline receiver.

## Metrics and status

### `tokens record --line LINE --role ROLE [options]`

Records a call made outside `run`. Roles are `writer`, `reviewer`, `planner` and `synthesizer`.

Options: `--task`, `--tokens-in`, `--tokens-out N|null`, `--tokens-cached`, `--duration-ms`,
`--cost-usd`, `--adapter`, `--model`, `--outcome`, `--notify-cmd`, `--notify-timeout`

Output: `metric_id`, `line_id`, `output_tokens_since_checkin`, `limit_tripped`, `checkin_id`,
`line_status`

On an open line with an active charter, reaching `max_output_tokens` or leaving out `--tokens-out`
pauses the line.

### `metrics [--line LINE]`

Output: `scope`, `totals`, `by_role`, `by_task`

`totals` has `duration_ms`, `tokens_in`, `tokens_out`, `tokens_cached`, `cost_usd`,
`reports_approved`, `reports_returned`, `rounds`, `forks`, `avg_tokens_out_per_report` and
`avg_duration_ms_per_task`. `cost_usd` is null if no call reported a cost. Planner calls count toward
the task whose report they decide on.

### `status [--line LINE]`

Output: `lines` (`line_id`, `title`, `status`, `charter_status`, `open_tasks`,
`rounds_since_checkin`, `output_tokens_since_checkin`), `open_checkins`, `active_schedules`
