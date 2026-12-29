# CLI reference

Run commands from the repository root as `python3 -m crosscheck COMMAND`. `--help` works at every
level.

- [Global rules](#global-rules)
- [Commands](#commands)
- [JSON inputs](#json-inputs)
- [Brakes and stop reasons](#brakes-and-stop-reasons)
- [Worker adapter protocol](#worker-adapter-protocol)
- [Notify adapter protocol](#notify-adapter-protocol)

## Global rules

These options work before or after the command:

| Option | Environment | Meaning |
|---|---|---|
| `--root DIR` | `CROSSCHECK_ROOT` | Data directory. Default `./.crosscheck` |
| `--json` | | Print one JSON object instead of text |
| `--now ISO8601` | `CROSSCHECK_NOW` | Pretend it is this time. A timezone is required |

The option wins over the environment variable. Printed times are UTC and end in `Z`.

| Exit code | Meaning |
|---|---|
| `0` | Done. This includes brakes and halts: the line is paused or stopped and the JSON says why |
| `1` | Refused. The reason is on stderr, stdout is empty, and nothing changed |
| `2` | The command line itself is wrong. Nothing changed |

Every command except `init` refuses if the data directory has not been initialized. IDs are opaque.
Lists are in insertion order.

`run` commits each step as it goes, so an unexpected system error in the middle of a run (a full
disk, for example) exits `1` but keeps the steps already completed.

## Commands

### Setup, lines and tasks

| Command | JSON output |
|---|---|
| `init [--max-source-bytes N]` | `root`, `db_path`, `max_source_bytes` |
| `line create --title T --goal G` | `line_id`, `title`, `goal`, `status` |
| `line list` | `lines[]`: `line_id`, `title`, `goal`, `status`, `parent_line_id`, `parent_report_id`, `parent_finding_id` |
| `line close LINE` | `line_id`, `status` |
| `task create --line LINE --question Q --decision-for D [--author A]` | `task_id`, `line_id`, `question`, `decision_for`, `author`, `status` |
| `task list [--line LINE]` | `tasks[]`: the fields above plus `scheduled`, `schedule_id`, `late` |
| `task show TASK` | `task`, `sources[]`, `reports[]` |

`init` can be repeated. It keeps the stored size cap (65536 bytes at first) unless you pass a new one.
`task create` fails with `limit_open_questions` when an active charter's limit is reached.

### Fetching

`fetch TASK URL [--allow-loopback] [--max-bytes N]` prints `source_id`, `task_id`, `url`, `final_url`,
`file_path`, `sha256`, `truncated` and `redactions_count`.

- A forbidden scheme or address, at first or after a redirect, fails with `blocked_address` on
  stderr. Other failures (DNS, timeout, HTTP errors, more than 5 redirects) do not contain that word.
- The body is saved as is, without removing HTML, after secrets are replaced by `[REDACTED]`. A body
  over the cap is cut and ends with `[TRUNCATED]`.
- `final_url` has no `#fragment`. URLs with a user name or password are refused.
- `--allow-loopback` is for tests only.

### Reports and reviews

| Command | JSON output |
|---|---|
| `report submit TASK report.json [--author A] [--changed \| --no-changed]` | `report_id`, `task_id`, `author`, `status`, `changed`, `report_path` |
| `review submit TASK review.json --reviewer R` | `review_id`, `report_id`, `report_status`, `needs_escalation`, `single_source_warnings`, `checkin_id` |

- The author is `--author`, or else the task's author. A task can have one live report. After a
  review returns it, you can submit another.
- `--no-changed` marks a scheduled report as "nothing new". It does not count as a round.
- A review returns the report if any finding is `not_supported` or a load-bearing one is
  `overstated`. Otherwise the report is approved and the task closes.
- `needs_escalation` is a warning: a load-bearing finding could not be checked.
- `single_source_warnings` lists the load-bearing sourced findings if they all come from one origin.
- Without an active charter, an approved report opens a check-in: `decision` if it proposes a next
  task, otherwise `info`.

### Check-ins

| Command | JSON output |
|---|---|
| `checkin list [--line LINE] [--status open\|resolved]` | `checkins[]`: `checkin_id`, `line_id`, `task_id`, `report_id`, `schedule_id`, `kind`, `status`, `title`, `summary`, `action`, `note` |
| `checkin approve CHECKIN --action continue\|approve\|drop [--note N]` | `checkin_id`, `line_id`, `status`, `action`, `line_status` |

| Kind | Action | Effect |
|---|---|---|
| `limit_rounds`, `limit_tokens`, `empty_rounds`, `escalation`, `worker_failed` | `continue` | Resets the counters, reopens the line, resumes the schedules that the halt paused |
| `unanswered_decisions` | `continue` | Resumes the schedule |
| `fork_approval` | `approve` | Opens the new line |
| `fork_approval` | `drop` | Stops the new line |
| anything else | any | Only resolves the check-in |

A line that was closed stays closed, whatever you answer.

### Synthesis

| Command | JSON output |
|---|---|
| `synth due LINE [--threshold N]` | `line_id`, `due`, `reasons`, `approved_since_last`, `contradictions_since_last` |
| `synth submit LINE synth.json --author A` | `synth_id`, `line_id`, `independent_sources`, `independent_author`, `overlapping_authors` |

A synthesis is due after `N` approved reports (default 3), or one flagged contradiction, since the
last one. Reports count by when they were submitted. `independent_sources` gives the number of
distinct origins behind each agreement.

### Schedules

| Command | JSON output |
|---|---|
| `schedule create --line LINE --question Q --decision-for D --cadence daily\|weekly\|monthly --at HH:MM [--weekday 0-6] [--day 1-28] [--pause-after N]` | `schedule_id`, `line_id`, `status`, `next_due_at` |
| `schedule approve SCHEDULE` | `schedule_id`, `status`, `next_due_at` |
| `schedule update SCHEDULE [--question Q] [--cadence C] [--at HH:MM] [--weekday 0-6] [--day 1-28]` | `schedule_id`, `status`, `approval_reset`, `next_due_at` |
| `schedule pause SCHEDULE [--reason R]` | `schedule_id`, `status`, `pause_reason` |
| `schedule resume SCHEDULE` | `schedule_id`, `status`, `next_due_at` |
| `schedule list [--line LINE]` | `schedules[]`: `schedule_id`, `line_id`, `question`, `cadence`, `at`, `status`, `pause_reason`, `last_run_at`, `next_due_at` |
| `tick` | `now`, `created_tasks[]`, `skipped_open[]`, `auto_paused` (always empty) |

- Times are UTC. `--weekday 0` is Monday (the default) and only goes with `weekly`. `--day` defaults
  to 1 and only goes with `monthly`.
- Every update needs a new approval. Slots that pass while a schedule is pending or paused are
  skipped, not saved up.
- `tick` creates at most one task per schedule. If several slots were missed, the task has
  `late: true` and `slots_covered` says how many. If the previous task is still open, the slot is
  skipped and listed in `skipped_open`.
- When the last `--pause-after` approved reports (default 3) all have an unanswered `decision`
  check-in, the schedule pauses with `unanswered_decisions`. Continuing it leaves those decisions
  open, so the next unanswered report pauses it again. Answer them to start afresh.
- To test a schedule, pass `--now` to each command. To run it for real, call `tick` from cron.

### Charters and decisions

| Command | JSON output |
|---|---|
| `charter set LINE charter.json` | `line_id`, `status`, `approval_reset` |
| `charter approve LINE` | `line_id`, `status` |
| `charter show LINE` | `line_id`, `status`, `charter`, `rounds_since_checkin`, `output_tokens_since_checkin`, `empty_rounds_streak` |
| `charter pause LINE` | `line_id`, `status` |
| `decide LINE decision.json [--notify-cmd CMD] [--notify-timeout SEC]` | `decision_id`, `action`, `stop_reason`, `created_task_id`, `forked_line_id`, `fork_status`, `report_path`, `checkin_id`, `line_status` |

An active charter stays active if you only lower limits or change nothing. Any other change needs
approval again. If a brake trips, `action` in the output is what happened (`escalate` or `stop`), not
what was asked for.

### Running

`run LINE [options]` prints `line_id`, `line_status`, `rounds_completed`, `steps_executed`,
`stop_reason`, `checkin_id`, `forked_lines`, `report_path` and `notifications_sent`.

| Option | Default | Meaning |
|---|---|---|
| `--writer-cmd`, `--reviewer-cmd`, `--planner-cmd` | | Command for one role |
| `--worker-cmd` | | Command for every role without its own option |
| `--max-steps N` | 30 | Worker calls in this run |
| `--worker-timeout SEC` | 30 | Limit for each worker call |
| `--notify-cmd CMD`, `--notify-timeout SEC` | 5 seconds | See [notify](#notify-adapter-protocol) |
| `--allow-loopback` | off | Tests only |

For each role the first match is used: the role's option, `--worker-cmd`, the role's variable
(`CROSSCHECK_WRITER_CMD`, `CROSSCHECK_REVIEWER_CMD`, `CROSSCHECK_PLANNER_CMD`), then
`CROSSCHECK_WORKER_CMD`. All three roles need a command before the run starts. The notify command is
`--notify-cmd`, then `CROSSCHECK_NOTIFY_CMD`.

A run can be repeated: it continues from the stored state. Do not start two runs on one line at the
same time. The data stays consistent, but they compete for the same tasks and one will probably stop
with `worker_failed`.

### Metrics

| Command | JSON output |
|---|---|
| `tokens record --line LINE --role writer\|reviewer\|planner\|synthesizer [options]` | `metric_id`, `line_id`, `output_tokens_since_checkin`, `limit_tripped`, `checkin_id`, `line_status` |
| `metrics [--line LINE]` | `scope`, `totals`, `by_role`, `by_task[]` |
| `status [--line LINE]` | `lines[]`, `open_checkins`, `active_schedules` |

Options of `tokens record`: `--task`, `--tokens-in`, `--tokens-out`, `--tokens-cached`,
`--duration-ms`, `--cost-usd`, `--adapter`, `--model`, `--outcome`, `--notify-cmd` and
`--notify-timeout`. On an open line with an active charter, leaving out `--tokens-out` or passing
`null` pauses the line. `cost_usd` is `null` when no cost is known.

## JSON inputs

Unknown fields are ignored and not stored. `NaN` and `Infinity` are refused.

**Report**

```json
{
  "question": "Did capacity rise?",
  "answer": "Yes, by 22 percent.",
  "findings": [
    {"id": "F1", "claim": "Capacity rose 22%", "mark": "sourced", "load_bearing": true,
     "source_id": "src_...", "read_date": "2026-12-29", "quote": "capacity increased by 22 percent"},
    {"id": "F2", "claim": "The target was met", "mark": "derived", "load_bearing": false,
     "derived_from": ["F1"], "derivation": "22 is more than the target of 20"},
    {"id": "F3", "claim": "2027 may be similar", "mark": "guess", "load_bearing": false}
  ],
  "confidence": "medium",
  "confidence_why": "One verified source",
  "not_found": ["Thermal limits"],
  "next_task": "none needed"
}
```

`confidence` is `low`, `medium` or `high`. A quote needs 12 characters or more and must match the
saved copy exactly, except for whitespace. It cannot contain `[REDACTED]` or `[TRUNCATED]`, or begin
or end in the middle of a number.

**Review**

```json
{
  "checks": [{"finding_id": "F1", "verdict": "holds", "note": "Read in context"}],
  "counter_search_note": "Looked for trials with lower numbers",
  "overall_note": "",
  "contradicts_reports": []
}
```

`verdict` is `holds`, `overstated`, `not_supported` or `could_not_check`. `contradicts_reports` is
optional and names approved reports in the same line.

**Synthesis**

```json
{
  "agreements": [{"id": "S1", "claim": "Capacity rose", "mark": "sourced",
                  "refs": [{"report_id": "rep_...", "finding_id": "F1"}]}],
  "contradictions": [{"claim": "Trials disagree on cost",
                      "refs": [{"report_id": "rep_...", "finding_id": "F2"}]}],
  "unknowns": ["Thermal limits"],
  "next_task": "none needed"
}
```

Agreements and contradictions both need at least one reference, and each must be to a finding
reviewed as `holds`.

**Charter:** see [examples/charter.json](../examples/charter.json). `max_output_tokens` is required.
`max_rounds` defaults to 5 and `max_open_questions` to 3.

**Decision**

```json
{
  "action": "follow_up",
  "rule_id": "R-DEEPEN",
  "source_report_id": "rep_...",
  "rationale": "Only one source so far",
  "found_new": true,
  "question": "Do other labs agree?",
  "decision_for": "Which pack to buy"
}
```

| Action | Extra fields | `source_report_id` | Result |
|---|---|---|---|
| `follow_up` | `question`, `decision_for` | required | New task |
| `synthesize` | optional `question`, `decision_for` | required | New task |
| `fork_line` | `fork_title`, `fork_goal`, optional `parent_finding_id` | required | New line, waiting for approval |
| `emit_report` | optional `title` | required | Writes `LINE-brief.md` and `LINE-brief.json`, closes the line |
| `escalate` | `reason` | optional (`null`) | Pauses the line |
| `stop` | `reason` | optional (`null`) | Stops the line |

`rule_id` is always a string. For `follow_up` and `fork_line` it must be a rule in the active charter.
The exception is the first question of a line: with no approved reports yet, `follow_up` uses
`"rule_id": "goal"` and `"source_report_id": null`.

## Brakes and stop reasons

A round is complete when a decision cites an approved, changed report for the first time. Each report
counts once. The brakes are checked in this order:

1. Two rounds in a row with `found_new: false` stop the line (`two_empty_rounds`), whatever the action.
2. Before creating a task or line: the token limit (`limit_tokens`), then the round limit
   (`limit_rounds`). Both pause the line.
3. Before creating a task: `max_open_questions`. This one is a refusal (exit `1`), and the round is
   not counted.

| `stop_reason` | Line afterwards | Check-in |
|---|---|---|
| `finished` | `closed` | none |
| `stopped` | `stopped` | `info` |
| `escalated` | `paused` | `escalation` |
| `forked` | `open` | `fork_approval`, on the new line |
| `limit_rounds` | `paused` | `limit_rounds` |
| `limit_tokens` | `paused` | `limit_tokens` |
| `two_empty_rounds` | `stopped` | `empty_rounds` |
| `worker_failed` | `paused` | `worker_failed` |
| `max_steps` | `open` | none |

If someone closes or pauses a line while it is running, the run ends with the closest of these
reasons.

## Worker adapter protocol

A worker is any command. It is split like a shell command line but run without a shell. It gets one
JSON object on stdin, prints one JSON object on stdout, and exits `0`.

**stdin**

```json
{
  "role": "writer",
  "step": "write",
  "line": {"line_id": "...", "title": "...", "goal": "..."},
  "charter": {},
  "task": {"task_id": "...", "question": "...", "decision_for": "..."},
  "sources": [{"source_id": "...", "url": "...", "final_url": "...", "sha256": "...",
               "truncated": false, "redactions_count": 0, "text": "..."}],
  "report": null,
  "review": null,
  "retry_error": null
}
```

| Role | Step | `report` and `review` |
|---|---|---|
| `writer` | `write` | `null`, or the returned report and its review when revising |
| `reviewer` | `review` | The submitted report, and `null` |
| `planner` | `decide` | The latest approved report and its review. All of `task`, `report` and `review` are `null` at the start of a line |

**stdout**

| Step | Reply |
|---|---|
| `write`, to get pages | `{"ok": true, "fetch_urls": ["https://..."], "metrics": {...}}` |
| `write` | `{"ok": true, "payload": REPORT, "changed": true, "metrics": {...}}` |
| `review` | `{"ok": true, "payload": REVIEW, "metrics": {...}}` |
| `decide` | `{"ok": true, "payload": DECISION, "metrics": {...}}` |

```json
{"tokens_in": 900, "tokens_out": 250, "tokens_cached": 0, "cost_usd": 0.01,
 "adapter": "my-adapter", "model": "my-model"}
```

- Always report `tokens_out`. If it is missing or `null`, the line pauses with `limit_tokens`.
- Metrics are recorded before the reply is used. If they trip the limit, that reply is discarded and
  the step is repeated after you continue.
- A writer can ask for pages once per report. It is then called again with `sources` filled in.
- If a fetch or payload is refused, the worker is called once more with the reason in `retry_error`.
  A second refusal, or a second returned review for one task, is a `worker_failed`.
- A non-zero exit, a timeout, invalid JSON, `"ok": false`, or a reply with both `fetch_urls` and
  `payload` is a `worker_failed` immediately. On timeout the whole process group is killed.
- During a run the author is `run:writer` and the reviewer is `run:reviewer`.

[examples/mock_worker.py](../examples/mock_worker.py) is a complete small worker.

## Notify adapter protocol

The notify command gets one event as JSON on stdin:

```json
{"event": "checkin_needed", "timestamp": "2026-12-29T09:00:00Z", "line_id": "...",
 "task_id": null, "report_id": null, "parent_line_id": null, "title": "...", "summary": "...",
 "recommended_action": "...", "reply_cmd": "python3 -m crosscheck ... checkin approve ..."}
```

| Event | Sent when |
|---|---|
| `checkin_needed` | A limit, escalation or worker failure paused a line |
| `line_forked` | A new line needs approval. `line_id` is the new line |
| `schedule_paused` | A schedule paused because decisions were not answered |
| `report_ready`, then `line_finished` | A brief was written and the line closed |
| `line_stopped` | A line stopped |

Events are sent after the change is saved. A notifier that fails, hangs or does not exist never blocks
the command. Each attempt is logged in the `notifications` table as `sent`, `failed` or `timeout`.
`review submit` uses `CROSSCHECK_NOTIFY_CMD`, because it has no notify option.
