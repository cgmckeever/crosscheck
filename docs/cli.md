# Command reference

Run commands as `python3 -m crosscheck COMMAND`. `--help` works on every command.

## Conventions

- `--root DIR`, `--json` and `--now ISO8601` work before or after the subcommand.
  See the [README](../README.md#behavior-shared-by-all-commands).
- Exit `0` is success. Exit `1` is a refusal and `2` a usage error; both write only
  to stderr and change nothing.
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
- **Approved** otherwise. The task closes and a check-in opens: `decision` if the
  report proposes a next task, `info` if its `next_task` is `none needed`.
  `checkin_id` is null for a returned report.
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
| `unanswered_decisions` | `continue` | Resumes the schedule from its next future slot |
| `fork_approval` | `approve` | Opens the forked line |
| `fork_approval` | `drop` | Stops the forked line |
| any other combination | | Resolves the check-in only |

At present only `decision` and `info` check-ins are created. The other kinds belong
to scheduling and the autonomous runner, which are not implemented yet.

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
