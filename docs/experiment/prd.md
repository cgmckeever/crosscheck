# CrossCheck (`crosscheck`) — Frozen Specification (Rev 2.1)

> **THIS DOCUMENT IS READ-ONLY.** Frozen (Rev 2.1, post 2 rounds of 3-model blind review) for the CrossCheck multi-arm greenfield benchmark.
> **Repo type:** Greenfield (single repo, initialized from 1 empty root commit on `main` so builders cut a working branch cleanly).
> **Stack:** Python 3.11+ **stdlib only** + SQLite (`dependencies = []` in `pyproject.toml`). Zero external runtime packages.
> **Offline only:** All tests and acceptance checks run 100% offline (network OFF, IPv4 loopback HTTP fixture server allowed).

---

## Why
Most AI research tools hand you a confident summary and ask you to trust it. **CrossCheck** (`crosscheck`) is a self-driving research runner that refuses to take any agent's word for anything.

You give it a **line of questions**, a one-page **charter** of follow-up rules, and hard limits on rounds, open questions, and tokens. It runs an autonomous **ask → fetch → verify → source-check → decide** loop — on demand or on a schedule — where the tool itself fetches and hash-locks every source, rejects any quote that isn't verbatim, stops guesses from hardening into facts (even through chained derivations or repeated reports), deduplicates recycled sources, enforces an independent Source-Checker review before any decision, tracks timing and token metrics, and connects to external agent harnesses and alert services (Claude, Gemini, Codex, Slack, Twilio) over clean black-box JSON stdin/stdout adapters.

When it finishes, stalls, wants to fork a new line, or hits a limit, it hands you one short auditable brief backed by tamper-proof receipts instead of unverified AI prose.

---

## Core Concepts
- **Line of questions (`line`):** One research thread with a goal, holding a sequence of report tasks. Stays open between questions and closes when finished or stopped.
- **Report task (`task`):** Asks one question and names the decision it serves. Produces a verified report, not a code commit.
- **Saved copy (`source`):** The raw UTF-8 text of a URL fetched and saved by `crosscheck fetch`, hash-locked (`sha256`), size-capped, and secret-scrubbed. Agents never write or modify saved copies.
- **Finding:** One claim inside a report, explicitly marked `sourced`, `derived`, or `guess`, and tagged `load_bearing: true|false`.
- **Source-Checker review:** An independent review (`reviewer != author`) that verifies every load-bearing finding in context and can return unsupported/overstated reports.
- **Synthesis:** A rollup over earlier **approved** reports in a line that enforces epistemic non-inflation (*a guess stays a guess*) and shared-source deduplication.
- **Schedule:** A `daily`, `weekly`, or `monthly` recurring question driven by `crosscheck tick` (no background daemon).
- **Charter:** A one-page operator-approved contract governing an autonomous line: scope, named follow-up rules, finish criteria, escalation criteria, and hard brakes.
- **Check-in:** A human decision or notification item opened when a line needs approval, wants to fork, hits a limit, or stops.

---

## Global Black-Box Interface Contract (All Epics)

1. **Packaging & offline execution:**
   - Package at repo root (`crosscheck/__init__.py`, `crosscheck/__main__.py`, `crosscheck/cli.py`, etc.) plus `pyproject.toml` (`requires-python = ">=3.11"`, `dependencies = []`, `[project.scripts] crosscheck = "crosscheck.cli:main"`).
   - Must work directly offline with **zero `pip install`** via `python3 -m crosscheck ...` from the repo root.
   - Unit tests must pass offline via `python3 -m unittest discover -s tests` with exit code `0` (stdlib `unittest` only; no `pytest` import required).
   - Include a `.gitignore` ignoring `.crosscheck/`, `__pycache__/`, `*.pyc`, and `.venv/`.
2. **Global flags, env vars & clock:**
   - `--root <dir>` (precedence: `--root` > `CROSSCHECK_ROOT` > `./.crosscheck`) sets the data directory holding `crosscheck.db` (SQLite, WAL mode, `PRAGMA busy_timeout = 5000`), `sources/`, and `reports/`.
   - Every command other than `init` refuses (exit `1`, creates nothing) if `crosscheck.db` does not exist yet.
   - `--json` emits a **single valid JSON object** on `stdout` on exit `0`.
   - `--now <ISO8601>` (or env `CROSSCHECK_NOW`; defaults to current UTC time) is accepted on **every command**. Input timestamps MUST include a timezone (`Z` or `+00:00`; naive timestamps exit `1`); emitted UTC timestamps end in `Z` (`YYYY-MM-DDTHH:MM:SSZ`).
   - `--root`, `--json`, and `--now` are accepted either before or after the subcommand.
3. **Exit codes & state-mutation contract:**
   - **Validation / domain refusal:** Exit `1` (or `2` on CLI argument error), write a human-readable error message to `stderr`, write **nothing** to `stdout` (even with `--json`), and leave DB and filesystem **unchanged**.
   - **Brake trips & clean halts** (`limit_rounds`, `limit_tokens`, `two_empty_rounds`, `worker_failed`, `max_steps`, `escalated`, `forked`, `stopped`, `finished`): These are *valid state transitions* — they persist the pause/stop/check-in state, emit JSON on `stdout`, and exit **`0`**.
4. **Canonical types & ordering:**
   - All IDs (`line_id`, `task_id`, `source_id`, `report_id`, `review_id`, `synth_id`, `schedule_id`, `checkin_id`, `decision_id`, `metric_id`) are opaque non-empty strings.
   - SHA-256 hashes are 64-character lowercase hex strings.
   - `db_path`, `file_path`, and `report_path` are resolved absolute paths.
   - Sequence/streak queries ("since last synthesis", "consecutive scheduled reports", "oldest open task") order by SQLite insertion ID (`rowid`), never wall-clock timestamps.

### Closed State Enums
| Entity / Field | Allowed Values |
|---|---|
| `line.status` | `open`, `pending_approval`, `paused`, `stopped`, `closed` |
| `task.status` | `open`, `closed` |
| `report.status` | `submitted`, `approved`, `returned` |
| `schedule.status` | `pending_approval`, `active`, `paused` |
| `charter.status` | `pending_approval`, `active`, `paused` |
| `checkin.kind` | `decision`, `info`, `limit_rounds`, `limit_tokens`, `empty_rounds`, `fork_approval`, `unanswered_decisions`, `escalation`, `worker_failed` |
| `checkin.status` | `open`, `resolved` |
| `run.stop_reason` | `finished`, `stopped`, `limit_rounds`, `limit_tokens`, `two_empty_rounds`, `escalated`, `forked`, `max_steps`, `worker_failed` |

---

## Epic 1 (E1) — Lines, Reports, Safe Fetcher & Quote Verifier

### Interface Contract
- `crosscheck init [--max-source-bytes <N>]`
  - Idempotently creates `<root>/`, initializes `crosscheck.db`, `sources/`, and `reports/`. Initial default `max_source_bytes = 65536`; re-running `init` without `--max-source-bytes` keeps the stored cap, while passing `--max-source-bytes` updates it.
  - `--json`: `{"root": "...", "db_path": "...", "max_source_bytes": int}`
- `crosscheck line create --title <str> --goal <str>`
  - `--json`: `{"line_id": "...", "title": "...", "goal": "...", "status": "open"}`
- `crosscheck line list`
  - `--json`: `{"lines": [{"line_id", "title", "goal", "status", "parent_line_id", "parent_report_id", "parent_finding_id"}]}`
- `crosscheck line close <line-id>`
  - `--json`: `{"line_id": "...", "status": "closed"}`
- `crosscheck task create --line <line-id> --question <str> --decision-for <str> [--author <id>]`
  - Refuses (exit `1`) if `<line-id>` is not `open` (or, in E4, if an active charter is at `max_open_questions`, with `limit_open_questions` on `stderr`).
  - `--json`: `{"task_id": "...", "line_id": "...", "question": "...", "decision_for": "...", "author": str|null, "status": "open"}`
- `crosscheck task list [--line <line-id>]`
  - Non-scheduled tasks set `scheduled: false`, `schedule_id: null`, `late: false`.
  - `--json`: `{"tasks": [{"task_id", "line_id", "question", "decision_for", "author", "status", "scheduled", "schedule_id", "late"}]}`
- `crosscheck task show <task-id>`
  - `--json`: `{"task": {...}, "sources": [{"source_id", "url", "final_url", "file_path", "sha256", "truncated", "redactions_count", "fetched_at"}], "reports": [{"report_id", "author", "status", "changed", "report_path"}]}`
- `crosscheck fetch <task-id> <url> [--allow-loopback] [--max-bytes <N>]`
  - Refuses (exit `1`) if `<task-id>` is `closed` or its line is not `open`.
  - `--json`: `{"source_id": "...", "task_id": "...", "url": "...", "final_url": "...", "file_path": "...", "sha256": "...", "truncated": bool, "redactions_count": int}`
- `crosscheck report submit <task-id> <report.json> [--author <id>] [--changed | --no-changed]`
  - `--json`: `{"report_id": "...", "task_id": "...", "author": "...", "status": "submitted", "changed": bool, "report_path": "..."}`

### Requirements
- **E1.1 — Safe SSRF-guarded fetcher (`fetch`):**
  - Only `http://` and `https://` schemes are allowed (`file://`, `ftp://`, `gopher://`, etc. refused).
  - **Bypass environment proxies:** Must connect directly without using `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY` (e.g., direct `http.client` connection to the validated IP, or `ProxyHandler({})`), so a sandbox proxy cannot bypass IP checks or mask SSRF tests.
  - **IP validation (offline-safe):** Parse literal IP hosts with `ipaddress.ip_address()` **before** calling `socket.getaddrinfo()` (never pass `AI_ADDRCONFIG`, so IPv4/IPv6 literals classify cleanly when network is OFF). For hostnames, resolve via `socket.getaddrinfo` and connect directly to a validated IP (no second DNS resolve). **Refuse if ANY resolved address** is in: loopback (`127.0.0.0/8`, `::1`), private LAN (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `fc00::/7`), CGNAT (`100.64.0.0/10`), link-local / cloud metadata (`169.254.0.0/16`, `fe80::/10`), unspecified (`0.0.0.0`, `::`), multicast, reserved, or IPv4-mapped IPv6 equivalents (`::ffff:127.0.0.1`, `::ffff:169.254.169.254`, etc. — unwrap `.ipv4_mapped` before checking).
  - **Fixed refusal token:** Whenever `fetch` refuses a blocked scheme or forbidden IP/host (initial URL or redirect hop), exit `1` and include the exact substring **`blocked_address`** on `stderr`. Other failures (DNS error, timeout, HTTP 4xx/5xx, unsupported 3xx, missing `Location`, `> 5` redirects) exit `1` **without** `blocked_address`.
  - **Redirects:** Follow `301`, `302`, `303`, `307`, `308` manually (resolving relative `Location` via `urllib.parse.urljoin`), re-validating scheme and IPs at **every hop** up to a max of 5 redirects. Refuse other 3xx or missing `Location`.
  - **Test-only `--allow-loopback`:** Permits loopback addresses (`127.0.0.0/8`, `::1`, and `localhost`, trying each validated loopback IP so IPv4 `127.0.0.1` fixtures work cleanly), while still refusing all other forbidden ranges and non-`http(s)` schemes (including after redirects).
  - Socket timeout `10s`; refuse non-2xx HTTP responses (exit `1`).
- **E1.2 — Cap, secret scrubbing & hash-locked saved copies:**
  - Read raw response bytes up to `limit = (--max-bytes or stored max_source_bytes)` (read `limit + 1` bytes to detect truncation). Decode raw bytes as UTF-8 (`errors="replace"`) with **no HTML stripping** (quotes match the raw saved body).
  - Scrub secrets **before** writing to disk in the order listed below (never rematching inside `[REDACTED]`), replacing each match with `[REDACTED]` and counting total replacements in `redactions_count`:
    1. `-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----` (and if truncated with an unmatched `-----BEGIN [A-Z ]*PRIVATE KEY-----`, redact from `-----BEGIN` to the end of the truncated text)
    2. `sk-ant-[A-Za-z0-9_-]{8,}`
    3. `sk-[A-Za-z0-9_-]{16,}`
    4. `ghp_[A-Za-z0-9]{16,}`
    5. `AKIA[0-9A-Z]{16}`
    6. `Bearer [A-Za-z0-9._~+/-]{12,}`
  - If truncated, append `\n[TRUNCATED]\n` after scrubbing. Write to `<root>/sources/<source_id>.txt` and record the `sha256` of the **final written file** in SQLite.
- **E1.3 — Report schema & mechanical quote verification (`report submit`):**
  - **Author identity:** Effective author is `--author` on `report submit`, falling back to `task.author`; if neither is set (or empty after trim), **refuse (exit `1`)**.
  - **Task eligibility:** Refuse if `<task-id>` is `closed`, its line is not `open`, or the task already has a `submitted` or `approved` report (resubmission is allowed only after the latest report is `returned`).
  - Input JSON required fields:
    - `question` (non-empty string)
    - `answer` (non-empty string)
    - `findings` (non-empty list of objects, each with unique non-empty `id`, non-empty `claim`, `mark` in `sourced | derived | guess`, `load_bearing` bool)
    - `confidence` (`low | medium | high`) and `confidence_why` (non-empty string)
    - `not_found` (list of strings, may be empty)
    - `next_task` (non-empty string, e.g. `"none needed"` or a proposed question)
  - Finding rules (refuse exit `1`, zero DB change on any violation):
    - **`sourced`:** requires `source_id`, `read_date` (`YYYY-MM-DD`), and `quote`. `source_id` must belong to `<task-id>`; saved file must exist and its current on-disk `sha256` must equal SQLite's `sha256` (tamper check!). After whitespace normalization (`re.sub(r"\s+", " ", s).strip()`), `quote` must be `>= 12` chars, must NOT contain `[REDACTED]` or `[TRUNCATED]`, and must appear verbatim in the normalized saved copy (spacing/newlines ignored; any changed word, punctuation, or number refused).
    - **`derived`:** requires non-empty `derived_from` (list of valid finding IDs in the same report, acyclic, no self-reference) and non-empty `derivation` string.
    - **`guess`:** requires `id`, `claim`, `mark: "guess"`, `load_bearing`.
  - Accepts `--changed` (default `true`) / `--no-changed` (`changed = false`). Writes a Markdown render to `<root>/reports/<report_id>.md`.
- **E1.4 — Initial human docs:**
  - Create initial `README.md` (overview, install, E1 quickstart) and `docs/threat-model.md` (data vs. instruction, SSRF guard, secret redaction, what `crosscheck` enforces mechanically vs. what rests on agents).

---

## Epic 2 (E2) — Source-Checker Review, Check-ins & Epistemic Synthesis

### Interface Contract
- `crosscheck review submit <task-id> --reviewer <id> <review.json>`
  - `--json`: `{"review_id": "...", "report_id": "...", "report_status": "approved"|"returned", "needs_escalation": bool, "single_source_warnings": ["<finding_id>", ...], "checkin_id": str|null}`
- `crosscheck checkin list [--line <id>] [--status open|resolved]`
  - `--json`: `{"checkins": [{"checkin_id", "line_id", "task_id", "report_id", "schedule_id", "kind", "status", "title", "summary", "action", "note"}]}`
- `crosscheck checkin approve <checkin-id> --action continue|approve|drop [--note <str>]`
  - `--json`: `{"checkin_id": "...", "line_id": "...", "status": "resolved", "action": "continue"|"approve"|"drop", "line_status": "..."}`
- `crosscheck synth due <line-id> [--threshold <N>]`
  - `--json`: `{"line_id": "...", "due": bool, "reasons": ["threshold_reached"|"contradiction_flagged", ...], "approved_since_last": int, "contradictions_since_last": int}`
- `crosscheck synth submit <line-id> --author <id> <synth.json>`
  - `--json`: `{"synth_id": "...", "line_id": "...", "independent_sources": {"<item_id>": int, ...}, "independent_author": bool, "overlapping_authors": ["..."]}`

### Requirements
- **E2.1 — Independent Source-Checker review (`review submit`):**
  - **Never-your-own:** Refuse (exit `1`) if `--reviewer` (stripped, lowercased) equals the latest `submitted` report's `author` (stripped, lowercased). Refuse if `<task-id>` has no `submitted` report.
  - Review JSON requires:
    - `checks`: list of `{"finding_id", "verdict", "note"}` with unique `finding_id`s (refuse duplicates or unknown IDs) and `verdict` ∈ `holds | overstated | not_supported | could_not_check`. Every `load_bearing: true` finding MUST appear in `checks`.
    - `counter_search_note`: non-empty string.
    - `overall_note`: string (may be empty).
    - optional `contradicts_reports`: list of earlier `approved` `report_id`s in the same line (refuse unknown, unapproved, or other-line IDs). Recorded for `synth due` **only when this review approves the report**.
  - **Outcome rules:**
    - Any finding marked `not_supported`, OR any `load_bearing: true` finding marked `overstated` → report becomes `returned` (task stays `open`).
    - Otherwise → report becomes `approved` and task becomes `closed`.
    - Any `load_bearing: true` finding marked `could_not_check` sets `needs_escalation = true` (advisory flag; does not alter `report_status` or auto-open a separate escalation check-in).
  - **Connected-component source origin grouping:** Over all sources in the line, two sources belong to the **same origin group** if they share the same `final_url` **OR** the same `sha256` (applied transitively via union-find).
    - `single_source_warnings`: list of `finding_id` strings for each `load_bearing: true` `sourced` finding when all sources cited by that report's load-bearing `sourced` findings fall into `< 2` distinct origin groups (`[]` when there are 0 load-bearing sourced findings or `>= 2` origin groups).
  - **Unchartered check-in creation:** When a report on a line with **no active charter** becomes `approved`, automatically open an `open` check-in (`kind = "decision"` if `next_task.strip().lower() != "none needed"`, else `kind = "info"`) and return its `checkin_id`.
- **E2.2 — Check-in inspection & exact resolution matrix (`checkin list`, `checkin approve`):**
  - `checkin list` returns check-ins ordered by `rowid`, filterable by `--line` and `--status`.
  - `checkin approve <id> --action continue|approve|drop [--note <str>]`: refuses (exit `1`) if unknown ID or already `resolved`. Marks `status = "resolved"`, stores `action` and `note`, and applies **exact** side effects by `(kind, action)`:
    - `(limit_rounds | limit_tokens | empty_rounds | escalation | worker_failed, continue)` → resets `rounds_since_checkin = 0`, `output_tokens_since_checkin = 0`, `empty_rounds_streak = 0`, `token_limit_tripped = false`, moves `line_id` back to `open`, and resumes schedules paused with `pause_reason = "line_paused_or_limit"`.
    - `(unanswered_decisions, continue)` → resumes `schedule_id` (if paused with `pause_reason = "unanswered_decisions"`), recomputing `next_due_at` strictly `> now`.
    - `(fork_approval, approve)` → moves child line (`checkin.line_id`) from `pending_approval` → `open`.
    - `(fork_approval, drop)` → moves child line (`checkin.line_id`) from `pending_approval` → `stopped`.
    - **All other `(kind, action)` combinations:** resolve the check-in only; leave `line_status` unchanged.
- **E2.3 — Epistemic synthesis (`synth due`, `synth submit`):**
  - Synthesis JSON requires: `agreements` (list of `{"id", "claim", "mark", "refs": [{"report_id", "finding_id"}]}` with `mark` ∈ `sourced|derived|guess`), `contradictions` (list of `{"claim", "refs": [...]}`), `unknowns` (list of strings), and `next_task` (non-empty string).
  - **Effective strength (blocks guess laundering!):** Base strength: `guess = 0`, `derived = 1`, `sourced = 2`. For any `derived` finding `f`, `effective_strength(f) = min(1, min(effective_strength(d) for d in f.derived_from))` recursively. A `derived` finding built on a `guess` has effective strength `0` (`guess`).
  - **Mechanical guards (refuse exit `1` on any violation):**
    - Every `ref` must point to an `approved` report in `<line-id>` and an existing `finding_id` in that report whose latest review verdict is **`holds`** (refuses unchecked, `overstated`, `not_supported`, or `could_not_check` findings!).
    - Every `agreement` must have non-empty `refs` (no new unsourced facts in synthesis).
    - **Epistemic non-inflation:** Every agreement's `mark` strength MUST be `<= min(effective_strength(ref) for ref in refs)`. A guess stays a guess no matter how many times it is repeated or derived.
  - **Shared-source deduplication:** For each agreement `id`, collect all underlying `source_id`s across its referenced findings (tracing `derived_from` transitively to leaf `sourced` findings) and set `independent_sources[id]` to the number of distinct **origin groups** (union-find on shared `final_url` OR `sha256`; `0` if no sourced leaf exists).
  - **Independent author:** `independent_author = true` iff `--author` (stripped, lowercased) authored none of the referenced reports; otherwise `false` with `overlapping_authors` (list of matching normalized author strings, `[]` when independent).
  - **`synth due`:** Counts approved reports in `<line-id>` inserted after the latest synthesis (`approved_since_last`) and distinct `(report_id, contradicted_report_id)` flags recorded by **approving** reviews after the latest synthesis (`contradictions_since_last`). `due = true` iff `approved_since_last >= threshold` (default `3`) or `contradictions_since_last >= 1`. `reasons` lists applicable reasons in order: `["threshold_reached", "contradiction_flagged"]`.
- **E2.4 — Docs update:**
  - Update `docs/threat-model.md` with Source-Checker blind spots (a source that is itself wrong; two sources sharing a hidden origin) and start `docs/cli.md`.

---

## Epic 3 (E3) — Fake-Clock Scheduler & Idempotent Tick Engine

### Interface Contract
- `crosscheck schedule create --line <line-id> --question <str> --decision-for <str> --cadence daily|weekly|monthly --at <HH:MM> [--weekday <0-6>] [--day <1-28>] [--pause-after <N>]`
  - `--json`: `{"schedule_id": "...", "line_id": "...", "status": "pending_approval", "next_due_at": "..."}`
- `crosscheck schedule approve <schedule-id>` → `--json`: `{"schedule_id": "...", "status": "active", "next_due_at": "..."}`
- `crosscheck schedule update <schedule-id> [--question <str>] [--cadence daily|weekly|monthly] [--at <HH:MM>] [--weekday <0-6>] [--day <1-28>]`
  - `--json`: `{"schedule_id": "...", "status": "pending_approval", "approval_reset": bool, "next_due_at": "..."}`
- `crosscheck schedule pause <schedule-id> [--reason <str>]` → `--json`: `{"schedule_id": "...", "status": "paused", "pause_reason": "..."}`
- `crosscheck schedule resume <schedule-id>` → `--json`: `{"schedule_id": "...", "status": "active", "next_due_at": "..."}`
- `crosscheck schedule list [--line <line-id>]`
  - `--json`: `{"schedules": [{"schedule_id", "line_id", "question", "cadence", "at", "status", "pause_reason", "last_run_at", "next_due_at"}]}`
- `crosscheck tick`
  - `--json`: `{"now": "...", "created_tasks": [{"task_id", "schedule_id", "late", "slots_covered"}], "skipped_open": [{"schedule_id", "open_task_id"}], "auto_paused": []}`

### Requirements
- **E3.1 — Schedule lifecycle & approval gate:**
  - Supports `daily` (zero-padded 24h `HH:MM` UTC), `weekly` (`--weekday` 0=Mon..6=Sun, default `0`), and `monthly` (`--day` 1..28, default `1`). Validates inputs cleanly.
  - Schedules start `pending_approval` and never fire until approved.
  - **Strict status transitions (refuse exit `1` on wrong status):**
    - `schedule approve` requires `status == "pending_approval"`.
    - `schedule pause` requires `status == "active"` (`--reason` defaults to `"manual"`).
    - `schedule resume` requires `status == "paused"`.
    - **Any `schedule update`** (regardless of prior status `active | paused | pending_approval`) sets `status = "pending_approval"` (`approval_reset = (prior_status == "active")`) — closing any pause→update→resume bypass!
  - `next_due_at` is always the first matching UTC slot **strictly greater than `now`**. Slots missed while `pending_approval` or `paused` do **not** accrue (`approve` and `resume` recompute `next_due_at` strictly `> now`).
- **E3.2 — Deterministic, concurrency-safe `tick` engine:**
  - Only `active` schedules on `open` lines are eligible.
  - Inside an atomic SQLite `BEGIN IMMEDIATE` transaction (`isolation_level=None`, `PRAGMA busy_timeout = 5000`):
    - If `now >= next_due_at`:
      - If a task previously created by this schedule is still `open`: skip creating a new task, append `{"schedule_id", "open_task_id"}` to `skipped_open`, and advance `next_due_at` to the next slot strictly `> now`.
      - Otherwise, count `slots_covered` (all scheduled slots in `[next_due_at, now]`, always `>= 1`). Coalesce into **exactly 1** created task (`scheduled = true`, `schedule_id`, `late = (slots_covered > 1 or (now - oldest_due_slot) > 60s)`), set `last_run_at = now`, and advance `next_due_at` to the next slot strictly `> now`.
  - `auto_paused` in `tick` JSON is always `[]` (E3.3 pauses eagerly during `review submit`; field retained for schema stability).
  - **Concurrency guarantee:** Two simultaneous `crosscheck tick --now ...` processes both exit `0`; exactly one creates the task and the other reports `created_tasks: []`.
- **E3.3 — Unanswered-decision auto-pause:**
  - On unchartered lines, when a scheduled report is **approved** via `review submit` with `next_task.strip().lower() != "none needed"`, check how many consecutive most-recent approved scheduled reports for that schedule (ordered by `rowid`) have an `open` (unresolved) `decision` check-in.
  - When that streak reaches `pause_after` (default `3`), immediately pause the schedule (`status = "paused"`, `pause_reason = "unanswered_decisions"`), open one `unanswered_decisions` check-in (with `schedule_id` set), and emit `schedule_paused` if `CROSSCHECK_NOTIFY_CMD` is set. Answering any decision check-in (`checkin approve`) or an approved scheduled report with `next_task == "none needed"` breaks the streak.
- **E3.4 — Docs update:**
  - Document scheduling, `--now` fake-clock testing, and no-daemon cron usage in `README.md` and `docs/cli.md`.

---

## Epic 4 (E4) — Charters, Decision Engine (`fork_line`), Multi-Harness `run`, Metrics, `notify_cmd` & Human Docs

### Interface Contract
- **Charters:**
  - `crosscheck charter set <line-id> <charter.json>` → `--json`: `{"line_id": "...", "status": "pending_approval"|"active", "approval_reset": bool}`
  - `crosscheck charter approve <line-id>` → `--json`: `{"line_id": "...", "status": "active"}` *(accepts `pending_approval` or `paused`; refuses otherwise)*
  - `crosscheck charter show <line-id>` → `--json`: `{"line_id": "...", "status": "...", "charter": {...}, "rounds_since_checkin": int, "output_tokens_since_checkin": int, "empty_rounds_streak": int}`
  - `crosscheck charter pause <line-id>` → `--json`: `{"line_id": "...", "status": "paused"}` *(requires `active`)*
- **Decisions & Forking:**
  - `crosscheck decide <line-id> <decision.json> [--notify-cmd <cmd>] [--notify-timeout <sec>]`
    - `--json`: `{"decision_id": "...", "action": "follow_up"|"fork_line"|"synthesize"|"emit_report"|"escalate"|"stop", "stop_reason": str|null, "created_task_id": str|null, "forked_line_id": str|null, "fork_status": "pending_approval"|null, "report_path": str|null, "checkin_id": str|null, "line_status": "..."}`
- **Metrics & Status:**
  - `crosscheck tokens record --line <id> --role writer|reviewer|planner|synthesizer [--task <id>] [--tokens-in <N>] [--tokens-out <N|null>] [--tokens-cached <N>] [--duration-ms <N>] [--cost-usd <F>] [--adapter <str>] [--model <str>] [--outcome <str>] [--notify-cmd <cmd>] [--notify-timeout <sec>]`
    - `--json`: `{"metric_id": "...", "line_id": "...", "output_tokens_since_checkin": int, "limit_tripped": bool, "checkin_id": str|null, "line_status": "..."}`
  - `crosscheck metrics [--line <id>]`
    - `--json`: `{"scope": "all"|"<line_id>", "totals": {"duration_ms": int, "tokens_in": int, "tokens_out": int, "tokens_cached": int, "cost_usd": float|null, "reports_approved": int, "reports_returned": int, "rounds": int, "forks": int, "avg_tokens_out_per_report": float, "avg_duration_ms_per_task": float}, "by_role": {"<role>": {"duration_ms", "tokens_in", "tokens_out", "tokens_cached", "cost_usd", "count"}}, "by_task": [{"task_id", "line_id", "duration_ms", "tokens_in", "tokens_out", "tokens_cached", "cost_usd", "adapter", "model"}]}`
  - `crosscheck status [--line <id>]`
    - `--json`: `{"lines": [{"line_id", "title", "status", "charter_status", "open_tasks", "rounds_since_checkin", "output_tokens_since_checkin"}], "open_checkins": int, "active_schedules": int}`
- **Autonomous Multi-Harness Runner:**
  - `crosscheck run <line-id> [--worker-cmd <cmd>] [--writer-cmd <cmd>] [--reviewer-cmd <cmd>] [--planner-cmd <cmd>] [--notify-cmd <cmd>] [--allow-loopback] [--max-steps <N>] [--worker-timeout <sec>] [--notify-timeout <sec>]`
    - `--json`: `{"line_id": "...", "line_status": "...", "rounds_completed": int, "steps_executed": int, "stop_reason": "...", "checkin_id": str|null, "forked_lines": ["..."], "report_path": str|null, "notifications_sent": int}`

### Requirements
- **E4.1 — Charters & approval-reset gate:**
  - Charter JSON requires: `goal` (str), `in_scope` (list[str]), `out_of_scope` (list[str]), `follow_up_rules` (non-empty list of `{"id", "when", "action"}` where `action` ∈ `follow_up | fork_line | synthesize | emit_report | escalate | stop`), `finished_when` (str, planner-visible), `must_escalate` (list[str], planner-visible), `max_rounds` (int >= 1, default `5`), `max_open_questions` (int >= 1, default `3`), `max_output_tokens` (int >= 1, required).
  - Starts `pending_approval`. **Approval-reset rule:** Updating an `active` charter via `charter set` resets status to `pending_approval` (`approval_reset = true`) **unless** all fields are identical or the *only* difference is strictly lowering one or more numeric caps (`max_rounds`, `max_open_questions`, `max_output_tokens`), in which case it stays `active` (`approval_reset = false`).
- **E4.2 — Decision engine, exact action table & safe `fork_line`:**
  - Decision JSON requires: `action` ∈ `follow_up | fork_line | synthesize | emit_report | escalate | stop`, `rule_id` (str), `source_report_id` (str or `null`), `rationale` (non-empty str), `found_new` (bool, default `true`), plus action-specific fields:
    - `follow_up`: `question` (non-empty str), `decision_for` (non-empty str)
    - `fork_line`: `fork_title` (non-empty str), `fork_goal` (non-empty str), optional `parent_finding_id`
    - `synthesize`: optional `question` (defaults to `"Synthesize approved reports"`; `decision_for` defaults to `line.goal`)
    - `emit_report`: optional `title` (defaults to `line.title`)
    - `escalate` / `stop`: `reason` (non-empty str)
  - **Mechanical provenance guard (refuse exit `1`):**
    - For `follow_up` and `fork_line`: `rule_id` MUST match a rule ID in the active charter's `follow_up_rules` AND `source_report_id` MUST be an `approved` report in `<line-id>` — **except** when `<line-id>` has **0 approved reports**, in which case `follow_up` may cite `rule_id = "goal"` and `source_report_id = null`.
    - For `synthesize` and `emit_report`: `source_report_id` MUST be an `approved` report in `<line-id>`.
    - For `escalate` and `stop`: `source_report_id` may be an `approved` report in `<line-id>` or `null`.
  - **Exact `decide` action outcome table:**

    | Action | Parent `line.status` | Side effect | `checkin.kind` (`checkin.line_id`) | `decide.stop_reason` | `run.stop_reason` | `notify_cmd` event(s) |
    |---|---|---|---|---|---|---|
    | `follow_up` | `open` | Creates new `open` task (`created_task_id`) | `null` | `null` | *(loop continues)* | *(none)* |
    | `synthesize` | `open` | Always creates new `open` task (`created_task_id`) | `null` | `null` | *(loop continues)* | *(none)* |
    | `fork_line` | `open` | Creates child line (`status="pending_approval"`, `forked_line_id`, `fork_status="pending_approval"`) | `fork_approval` (**child** `line_id`) | `"forked"` | `"forked"` *(halts `run` cleanly)* | `line_forked` |
    | `emit_report` | `closed` | Writes `<root>/reports/<line_id>-brief.md` (`report_path`) + `-brief.json` (keys: `line_id, title, findings, sources, unknowns, forked_lines, metrics`) | `null` | `"finished"` | `"finished"` | `report_ready`, then `line_finished` |
    | `escalate` | `paused` | Pauses active schedules (`line_paused_or_limit`) | `escalation` (parent `line_id`) | `"escalated"` | `"escalated"` | `checkin_needed` |
    | `stop` | `stopped` | Pauses active schedules (`line_paused_or_limit`) | `info` (parent `line_id`) | `"stopped"` | `"stopped"` | `line_stopped` |

- **E4.3 — Exact round definition, brake sequencing & quiet-schedule tie-in:**
  - **Exact `tokens record` brake:** Appends a monotonic metric row to SQLite. On a line with an `active` charter and `line.status == "open"`, if `--tokens-out` is `null` or omitted, **OR** if cumulative `output_tokens_since_checkin >= max_output_tokens`, immediately set `token_limit_tripped = true`, pause the line (`status = "paused"`), pause active schedules (`pause_reason = "line_paused_or_limit"`), open a `limit_tokens` check-in, fire `checkin_needed` (if `--notify-cmd` or `CROSSCHECK_NOTIFY_CMD` is set), and exit **`0`** with `limit_tripped: true`, `checkin_id` set, `line_status: "paused"`.
  - **Quiet scheduled reports:** A scheduled report submitted with `--no-changed` (`changed = false`) does **NOT** increment `rounds_since_checkin` and does **NOT** affect `empty_rounds_streak` — **but its `tokens_out` STILL counts** toward `output_tokens_since_checkin`.
  - **Exact `decide` execution order (zero ambiguity, zero orphaned tasks):**
    1. If `line.status != "open"` or charter not `active` → **exit `1`** (validation refusal, zero DB change).
    2. Validate schema and provenance (`rule_id`, `source_report_id`) → **exit `1`** on violation.
    3. Compute whether this decision completes an uncounted round: `is_new_round = (source_report_id is not None and source_report.changed == true and not source_report.round_counted)`. *(Each approved report is counted at most once, so resuming after `limit_rounds` + `checkin approve --action continue` or after `forked` never double-counts the same report or infinite-loops when `max_rounds == 1`.)*
    4. If `is_new_round`:
       - Mark `source_report.round_counted = true`.
       - If `found_new == false`: increment `empty_rounds_streak`; if `empty_rounds_streak >= 2`, immediately set line `status = "stopped"`, pause active schedules (`line_paused_or_limit`), open `empty_rounds` check-in, emit `line_stopped`, and exit **`0`** (`action: "stop"`, `stop_reason: "two_empty_rounds"`, `created_task_id: null`).
       - Else (`found_new == true`): reset `empty_rounds_streak = 0`.
       - Increment `rounds_since_checkin += 1`.
    5. For creating actions (`follow_up`, `fork_line`, `synthesize`):
       - Check token brake (`output_tokens_since_checkin >= max_output_tokens` or `token_limit_tripped`) → pause line + active schedules, open `limit_tokens` check-in, emit `checkin_needed`, exit **`0`** (`action: "escalate"`, `stop_reason: "limit_tokens"`, `created_task_id: null`).
       - Check round brake (`rounds_since_checkin >= max_rounds`) → pause line + active schedules, open `limit_rounds` check-in, emit `checkin_needed`, exit **`0`** (`action: "escalate"`, `stop_reason: "limit_rounds"`, `created_task_id: null`). *(Thus `max_rounds = N` runs `N` completed reports/rounds cleanly and trips at the `N`-th `decide` attempting to spawn task `N+1`, leaving zero orphaned tasks!)*
       - If action creates a task (`follow_up`, `synthesize`) and `open_tasks >= max_open_questions` → **exit `1`** (`limit_open_questions` on `stderr`, zero DB change — rolling back step 4!).
    6. Apply the action from the E4.2 table cleanly and exit **`0`**.
- **E4.4 — Multi-harness 3-step `crosscheck run` driver & black-box `notify_cmd`:**
  - **Preconditions:** `run` on a line with `line.status != "open"` or without an `active` charter exits **`1`** (zero DB change).
  - **Adapter precedence:** For each role (`writer`, `reviewer`, `planner`): role CLI flag (`--writer-cmd` / `--reviewer-cmd` / `--planner-cmd`) > `--worker-cmd` > role env (`CROSSCHECK_WRITER_CMD` / `CROSSCHECK_REVIEWER_CMD` / `CROSSCHECK_PLANNER_CMD`) > `CROSSCHECK_WORKER_CMD`. If no command resolves for a needed role, exit **`1`**. Notify command: `--notify-cmd` > `CROSSCHECK_NOTIFY_CMD`.
  - **Subprocess execution:** Parse commands via `shlex.split` (`shell=False`, `start_new_session=True`) with hard timeout (`--worker-timeout` default `30s`, `--notify-timeout` default `5s`) and full process-group kill (`os.killpg`) on timeout.
  - **Role identities during `run`:** Writer uses `author = "run:writer"`; reviewer uses `reviewer = "run:reviewer"`.
  - **Deterministic resume-safe loop (`write → review → decide`):** On each iteration (while `line.status == "open"` and `steps_executed < max_steps`, default `30` counting each worker subprocess call), pick the **first** matching case:
    1. Oldest `open` task (by `rowid`) whose latest report has `status == "submitted"` → invoke `reviewer` (`step = "review"`). Submit `payload` via E2 `review submit`. If `returned`, record the review so the next iteration retries `writer` once with `review` on `stdin`; a 2nd return on the same task triggers `worker_failed`.
    2. Oldest `open` task (by `rowid`) with no `submitted` report → invoke `writer` (`step = "write"`):
       - If stdout has non-empty `fetch_urls` and no `payload` (allowed at most once per write/revision): fetch each URL via E1 `fetch` (honoring `--allow-loopback`; on fetch error retry `writer` once with `retry_error`, 2nd failure → `worker_failed`), then re-invoke `writer` with populated `sources`.
       - Submit `payload` via E1 `report submit` (honoring optional `changed` bool, default `true`). On refusal, retry `writer` once with `retry_error`; 2nd refusal → `worker_failed`.
    3. No `open` tasks and `>= 1` `approved` report → invoke `planner` (`step = "decide"`) with the latest `approved` report + its review. Execute `payload` via E4 `decide` (on exit `1` validation refusal, retry `planner` once with `retry_error`; 2nd refusal → `worker_failed`). If `decide` returns a non-null `stop_reason` (including `"forked"`), stop the loop cleanly and return that `stop_reason`!
    4. No `open` tasks and `0` `approved` reports → invoke `planner` (`step = "decide"`, `task = null`, `report = null`, `review = null`) expecting initial `follow_up` (`rule_id = "goal"`, `source_report_id = null`).
    - Record every worker call's `metrics` via `tokens record` (if `metrics` is omitted from stdout, treat as `tokens_out = null` → fails closed!). If `tokens record` trips `limit_tokens`, stop the loop cleanly with `stop_reason = "limit_tokens"`.
    - Hitting `steps_executed >= max_steps` exits **`0`** with `line_status: "open"`, `checkin_id: null`, `stop_reason: "max_steps"`.
  - **Exact Worker `stdin` JSON:**
    ```json
    {
      "role": "writer | reviewer | planner",
      "step": "write | review | decide",
      "line": {"line_id": "...", "title": "...", "goal": "..."},
      "charter": {...},
      "task": {"task_id": "...", "question": "...", "decision_for": "..."} | null,
      "sources": [{"source_id": "...", "url": "...", "final_url": "...", "sha256": "...", "truncated": false, "redactions_count": 0, "text": "..."}],
      "report": {"report_id": "...", "author": "...", "status": "...", "changed": true, "question": "...", "answer": "...", "findings": [...], "confidence": "...", "confidence_why": "...", "not_found": [...], "next_task": "..."} | null,
      "review": {"review_id": "...", "reviewer": "...", "report_status": "...", "needs_escalation": false, "single_source_warnings": [...], "checks": [...], "counter_search_note": "...", "overall_note": "...", "contradicts_reports": [...]} | null,
      "retry_error": "..." | null
    }
    ```
  - **Exact Worker `stdout` JSON:**
    - `write` (fetch request): `{"ok": true, "fetch_urls": ["http://..."], "metrics": {...}}` *(must not include both `fetch_urls` and `payload`)*
    - `write` (report): `{"ok": true, "payload": <E1 report JSON>, "changed": true, "metrics": {...}}`
    - `review`: `{"ok": true, "payload": <E2 review JSON>, "metrics": {...}}`
    - `decide`: `{"ok": true, "payload": <E4 decision JSON>, "metrics": {...}}`
    - `metrics` object: `{"tokens_in": int, "tokens_out": int|null, "tokens_cached": int, "cost_usd": float|null, "adapter": str, "model": str}` *(fields other than `tokens_out` default to `0` / `null` / `""` if omitted)*
  - **Worker failure handling:** Non-zero exit, timeout, malformed JSON, `ok: false`, or a 2nd consecutive refusal/return pauses the line (`paused`), pauses active schedules (`line_paused_or_limit`), opens a `worker_failed` check-in, fires `checkin_needed`, and exits **`0`** with `stop_reason: "worker_failed"`.
  - **Black-box `notify_cmd` adapter:** Pipes JSON on `stdin`: `{"event", "timestamp", "line_id", "task_id", "report_id", "parent_line_id", "title", "summary", "recommended_action", "reply_cmd"}` (unused IDs `null`) on events `checkin_needed | report_ready | line_forked | schedule_paused | line_finished | line_stopped`. Logs every attempt (`sent | failed | timeout`, `exit_code`) in SQLite `notifications` table. A failing or missing `notify_cmd` never crashes or blocks `run`/`decide`/`review`/`tokens`.
- **E4.5 — First-class metrics (`crosscheck metrics` & `status`):**
  - Every `run` worker step and `tokens record` call logs `duration_ms` (`int >= 0`), `tokens_in`, `tokens_out`, `tokens_cached`, `cost_usd`, `role`, `adapter`, `model`, `outcome` in SQLite.
  - `totals.avg_tokens_out_per_report = tokens_out / reports_approved` (`0.0` if `0`); `totals.avg_duration_ms_per_task = sum(task durations) / len(by_task)` (`0.0` if `0`). `cost_usd` is `null` if all included rows are `null`, else the sum of non-null floats. `by_task` aggregates 1 row per distinct `task_id` (using the latest row's `adapter` and `model`).
- **E4.6 — Complete Human Documentation & Linked Examples:**
  - **`README.md`**: Clear newcomer overview, mental model, installation, quickstart walkthrough, links to docs and `examples/`.
  - **`docs/threat-model.md`**: Honest plain-English threat model distinguishing mechanical enforcement vs. agent/reviewer judgment (prompt injection, wrong sources, shared hidden origins, and noting tests are not mathematical proof).
  - **`docs/cli.md`**: Complete CLI, exit-code, JSON schema, and worker/notify adapter protocol reference matching `python3 -m crosscheck --help`.
  - **Separate linked example files under `examples/`** (keeps docs lean):
    - `examples/mock_worker.py` (runnable stdlib offline worker stub)
    - `examples/mock_notify.py` (runnable stdlib offline notify receiver)
    - `examples/claude-worker.sh` (Claude CLI adapter template, passes `sh -n`)
    - `examples/notify-slack.sh` (Slack webhook template, passes `sh -n`)
    - `examples/notify-twilio.sh` (Twilio SMS alert template, passes `sh -n`)

---

## Local-Only Branch & Safety Rules
- Cut one working branch from `main` (never commit directly to `main` or push anywhere).
- Zero live external network calls in tests; all HTTP tests run against a local IPv4 `127.0.0.1` loopback server with `--allow-loopback`, plus explicit SSRF tests using IP literals (`127.0.0.1`, `10.0.0.1`, `169.254.169.254`, `[::ffff:127.0.0.1]`) proving `blocked_address` refusal without `--allow-loopback` and on redirects to private/link-local IPs.
- All unit tests pass offline via `python3 -m unittest discover -s tests` with exit code `0` and clean git status.

## Out of Scope
- Acting on external services (logging in, submitting forms, posting, purchasing).
- Built-in web UI or standing background daemon.
- Third-party Python runtime dependencies (`requests`, `pydantic`, `slack-sdk`, `twilio`, etc. — stdlib only).
