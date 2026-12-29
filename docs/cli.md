# CrossCheck CLI & Adapter Protocol Reference

All commands run offline via `python3 -m crosscheck ...` (or `crosscheck ...` if installed).

---

## Global Flags & Environment Variables

Global flags are accepted **before or after** any subcommand:

| Flag | Environment Variable | Default | Description |
|---|---|---|---|
| `--root <dir>` | `CROSSCHECK_ROOT` | `./.crosscheck` | Workspace directory containing `crosscheck.db`, `sources/`, `reports/`. |
| `--json` | *(none)* | off | Emit a single valid JSON object to `stdout` on exit `0`. |
| `--now <ISO8601>` | `CROSSCHECK_NOW` | current UTC | Override clock. Must include timezone (`Z` or offset); naive timestamps exit `1`. Emitted UTC timestamps end in `Z`. |

Every command other than `init` exits `1` without creating files if `<root>/crosscheck.db` does not exist.

---

## Exit Codes

| Code | Meaning |
|---|---|
| `0` | Success, including valid brake trips and clean halts (`limit_rounds`, `limit_tokens`, `two_empty_rounds`, `worker_failed`, `max_steps`, `escalated`, `forked`, `stopped`, `finished`). |
| `1` | Validation or domain refusal. Writes error to `stderr`, nothing to `stdout`, and leaves DB & filesystem unchanged. |
| `2` | CLI argument syntax error (`argparse`). |

---

## Closed State Enums

- `line.status`: `open`, `pending_approval`, `paused`, `stopped`, `closed`
- `task.status`: `open`, `closed`
- `report.status`: `submitted`, `approved`, `returned`
- `schedule.status`: `pending_approval`, `active`, `paused`
- `charter.status`: `pending_approval`, `active`, `paused`
- `checkin.kind`: `decision`, `info`, `limit_rounds`, `limit_tokens`, `empty_rounds`, `fork_approval`, `unanswered_decisions`, `escalation`, `worker_failed`
- `checkin.status`: `open`, `resolved`
- `run.stop_reason`: `finished`, `stopped`, `limit_rounds`, `limit_tokens`, `two_empty_rounds`, `escalated`, `forked`, `max_steps`, `worker_failed`

---

## Commands

### Workspace & Epic 1 (Lines, Tasks, Fetch, Reports)

- `crosscheck init [--max-source-bytes <N>]`
  - JSON: `{"root", "db_path", "max_source_bytes"}`
- `crosscheck line create --title <str> --goal <str>`
  - JSON: `{"line_id", "title", "goal", "status": "open"}`
- `crosscheck line list`
  - JSON: `{"lines": [{"line_id", "title", "goal", "status", "parent_line_id", "parent_report_id", "parent_finding_id"}]}`
- `crosscheck line close <line-id>`
  - JSON: `{"line_id", "status": "closed"}`
- `crosscheck task create --line <line-id> --question <str> --decision-for <str> [--author <id>]`
  - JSON: `{"task_id", "line_id", "question", "decision_for", "author", "status": "open"}`
- `crosscheck task list [--line <line-id>]`
  - JSON: `{"tasks": [{"task_id", "line_id", "question", "decision_for", "author", "status", "scheduled", "schedule_id", "late"}]}`
- `crosscheck task show <task-id>`
  - JSON: `{"task": {...}, "sources": [...], "reports": [...]}`
- `crosscheck fetch <task-id> <url> [--allow-loopback] [--max-bytes <N>]`
  - JSON: `{"source_id", "task_id", "url", "final_url", "file_path", "sha256", "truncated", "redactions_count"}`
  - SSRF/scheme refusals exit `1` with `blocked_address` on `stderr`.
- `crosscheck report submit <task-id> <report.json> [--author <id>] [--changed | --no-changed]`
  - JSON: `{"report_id", "task_id", "author", "status": "submitted", "changed", "report_path"}`

### Epic 2 (Reviews, Check-ins, Synthesis)

- `crosscheck review submit <task-id> --reviewer <id> <review.json>`
  - JSON: `{"review_id", "report_id", "report_status", "needs_escalation", "single_source_warnings", "checkin_id"}`
- `crosscheck checkin list [--line <id>] [--status open|resolved]`
  - JSON: `{"checkins": [{"checkin_id", "line_id", "task_id", "report_id", "schedule_id", "kind", "status", "title", "summary", "action", "note"}]}`
- `crosscheck checkin approve <checkin-id> --action continue|approve|drop [--note <str>]`
  - JSON: `{"checkin_id", "line_id", "status": "resolved", "action", "line_status"}`
- `crosscheck synth due <line-id> [--threshold <N>]`
  - JSON: `{"line_id", "due", "reasons", "approved_since_last", "contradictions_since_last"}`
- `crosscheck synth submit <line-id> --author <id> <synth.json>`
  - JSON: `{"synth_id", "line_id", "independent_sources", "independent_author", "overlapping_authors"}`

### Epic 3 (Schedules & Atomic Tick)

- `crosscheck schedule create --line <line-id> --question <str> --decision-for <str> --cadence daily|weekly|monthly --at <HH:MM> [--weekday <0-6>] [--day <1-28>] [--pause-after <N>]`
  - JSON: `{"schedule_id", "line_id", "status": "pending_approval", "next_due_at"}`
- `crosscheck schedule approve <schedule-id>`
  - JSON: `{"schedule_id", "status": "active", "next_due_at"}`
- `crosscheck schedule update <schedule-id> [--question <str>] [--cadence daily|weekly|monthly] [--at <HH:MM>] [--weekday <0-6>] [--day <1-28>]`
  - JSON: `{"schedule_id", "status": "pending_approval", "approval_reset", "next_due_at"}`
- `crosscheck schedule pause <schedule-id> [--reason <str>]`
  - JSON: `{"schedule_id", "status": "paused", "pause_reason"}`
- `crosscheck schedule resume <schedule-id>`
  - JSON: `{"schedule_id", "status": "active", "next_due_at"}`
- `crosscheck schedule list [--line <line-id>]`
  - JSON: `{"schedules": [{"schedule_id", "line_id", "question", "cadence", "at", "status", "pause_reason", "last_run_at", "next_due_at"}]}`
- `crosscheck tick`
  - JSON: `{"now", "created_tasks": [{"task_id", "schedule_id", "late", "slots_covered"}], "skipped_open": [{"schedule_id", "open_task_id"}], "auto_paused": []}`
  - Atomic under `BEGIN IMMEDIATE`; safe to run concurrently from system `cron` with no standing daemon.

### Epic 4 (Charters, Decisions, Metrics, Status, Autonomous Runner)

- `crosscheck charter set <line-id> <charter.json>`
  - JSON: `{"line_id", "status", "approval_reset"}`
- `crosscheck charter approve <line-id>`
  - JSON: `{"line_id", "status": "active"}`
- `crosscheck charter show <line-id>`
  - JSON: `{"line_id", "status", "charter", "rounds_since_checkin", "output_tokens_since_checkin", "empty_rounds_streak"}`
- `crosscheck charter pause <line-id>`
  - JSON: `{"line_id", "status": "paused"}`
- `crosscheck decide <line-id> <decision.json> [--notify-cmd <cmd>] [--notify-timeout <sec>]`
  - JSON: `{"decision_id", "action", "stop_reason", "created_task_id", "forked_line_id", "fork_status", "report_path", "checkin_id", "line_status"}`
- `crosscheck tokens record --line <id> --role writer|reviewer|planner|synthesizer [--task <id>] [--tokens-in <N>] [--tokens-out <N|null>] [--tokens-cached <N>] [--duration-ms <N>] [--cost-usd <F>] [--adapter <str>] [--model <str>] [--outcome <str>] [--notify-cmd <cmd>] [--notify-timeout <sec>]`
  - JSON: `{"metric_id", "line_id", "output_tokens_since_checkin", "limit_tripped", "checkin_id", "line_status"}`
- `crosscheck metrics [--line <id>]`
  - JSON: `{"scope", "totals", "by_role", "by_task"}`
- `crosscheck status [--line <id>]`
  - JSON: `{"lines", "open_checkins", "active_schedules"}`
- `crosscheck run <line-id> [--worker-cmd <cmd>] [--writer-cmd <cmd>] [--reviewer-cmd <cmd>] [--planner-cmd <cmd>] [--notify-cmd <cmd>] [--allow-loopback] [--max-steps <N>] [--worker-timeout <sec>] [--notify-timeout <sec>]`
  - JSON: `{"line_id", "line_status", "rounds_completed", "steps_executed", "stop_reason", "checkin_id", "forked_lines", "report_path", "notifications_sent"}`

---

## Worker Adapter Protocol (`crosscheck run`)

Command precedence per role (`writer`, `reviewer`, `planner`):
`--<role>-cmd` > `--worker-cmd` > `CROSSCHECK_<ROLE>_CMD` > `CROSSCHECK_WORKER_CMD`.

Commands are parsed with `shlex.split` (`shell=False`, `start_new_session=True`) and killed by process group (`os.killpg`) on timeout.

### Worker `stdin` JSON

```json
{
  "role": "writer | reviewer | planner",
  "step": "write | review | decide",
  "line": {"line_id": "...", "title": "...", "goal": "..."},
  "charter": {},
  "task": {"task_id": "...", "question": "...", "decision_for": "..."},
  "sources": [
    {
      "source_id": "...",
      "url": "...",
      "final_url": "...",
      "sha256": "...",
      "truncated": false,
      "redactions_count": 0,
      "text": "..."
    }
  ],
  "report": null,
  "review": null,
  "retry_error": null
}
```

### Worker `stdout` JSON

- **Write (fetch request, at most once per write/revision):**
  `{"ok": true, "fetch_urls": ["http://..."], "metrics": {...}}`
- **Write (report submission):**
  `{"ok": true, "payload": <E1 report JSON>, "changed": true, "metrics": {...}}`
- **Review:**
  `{"ok": true, "payload": <E2 review JSON>, "metrics": {...}}`
- **Decide:**
  `{"ok": true, "payload": <E4 decision JSON>, "metrics": {...}}`
- **`metrics` object:**
  `{"tokens_in": 0, "tokens_out": 120, "tokens_cached": 0, "cost_usd": null, "adapter": "mock", "model": "mock-v1"}`
  *(Omitting `metrics` or setting `tokens_out: null` fails closed and trips `limit_tokens`.)*

---

## Notification Adapter Protocol (`notify_cmd`)

Precedence: `--notify-cmd` > `CROSSCHECK_NOTIFY_CMD`.

CrossCheck pipes one JSON object on `stdin` for events `checkin_needed`, `report_ready`, `line_forked`, `schedule_paused`, `line_finished`, and `line_stopped`:

```json
{
  "event": "checkin_needed",
  "timestamp": "2026-01-01T09:00:00Z",
  "line_id": "line_...",
  "task_id": null,
  "report_id": null,
  "parent_line_id": null,
  "title": "...",
  "summary": "...",
  "recommended_action": "...",
  "reply_cmd": "crosscheck checkin approve chk_... --action continue"
}
```

Every invocation is logged in SQLite (`notifications` table with `status` in `sent | failed | timeout` and `exit_code`). Notification failures never crash or block the caller.
