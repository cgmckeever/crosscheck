# CrossCheck (`crosscheck`)

**CrossCheck** is a self-driving, source-verified research runner built with Python 3.11+ stdlib and SQLite (`dependencies = []`, zero external runtime packages).

Instead of trusting unverified AI summaries, CrossCheck runs a strict, auditable **ask -> fetch -> verify -> source-check -> decide** loop where the tool itself:

- Fetches and hash-locks every source (`sha256`), enforces SSRF IP/redirect guards, caps size, and scrubs secrets before saving.
- Mechanically verifies every `sourced` quote verbatim against the hash-locked saved copy on disk.
- Requires an independent Source-Checker review (`reviewer != author`) before approving any report.
- Prevents epistemic inflation (*a guess stays a guess*, even across chained derivations or repeated reports) and deduplicates shared source origins via connected components (`final_url` or `sha256`).
- Drives recurring questions via a fake-clock, no-daemon `tick` engine (`--now <ISO8601>`).
- Governs autonomous multi-round research under an operator-approved **charter** with hard brakes (`max_rounds`, `max_open_questions`, `max_output_tokens`, two empty rounds) and clean stdin/stdout adapters for external agents and notifications.

---

## Core Mental Model

| Concept | Role |
|---|---|
| **Line** | A research thread with a title and goal holding a sequence of report tasks. |
| **Task** | One concrete question tied to a decision it serves. |
| **Source** | Raw UTF-8 text fetched by `crosscheck fetch`, secret-scrubbed, size-capped, and SHA-256 locked. |
| **Report** | Structured answer with findings marked `sourced`, `derived`, or `guess`, plus `load_bearing: true/false`. |
| **Review** | Independent Source-Checker verification (`reviewer != author`) that approves or returns a report. |
| **Synthesis** | Rollup over approved reports enforcing non-inflation and independent origin counting. |
| **Schedule** | A `daily`, `weekly`, or `monthly` recurring question evaluated atomically by `crosscheck tick`. |
| **Charter** | Operator-approved contract defining scope, follow-up rules, finish/escalation criteria, and hard brakes. |
| **Check-in** | Human approval/notification item opened when a line needs input, wants to fork, or hits a brake. |

---

## Installation & Offline Usage

CrossCheck requires **Python 3.11+** and zero third-party dependencies.

Run directly from the repository root with no install step:

```bash
python3 -m crosscheck --help
```

Optional editable install (if desired in an offline environment):

```bash
pip install --no-build-isolation --no-deps -e .
crosscheck --help
```

Run the full offline unit test suite:

```bash
python3 -m unittest discover -s tests
```

---

## Quickstart Walkthrough

### 1. Initialize workspace, create a line and task (E1)

```bash
python3 -m crosscheck init --root ./demo-data --json
LINE_ID=$(python3 -m crosscheck --root ./demo-data --json line create \
  --title "TLS 1.3 Adoption" \
  --goal "Verify whether our target vendors support TLS 1.3" | python3 -c "import sys,json; print(json.load(sys.stdin)['line_id'])")

TASK_ID=$(python3 -m crosscheck --root ./demo-data --json task create \
  --line "$LINE_ID" \
  --question "What TLS versions does the vendor spec require?" \
  --decision-for "Select compliant vendor" \
  --author alice | python3 -c "import sys,json; print(json.load(sys.stdin)['task_id'])")
```

Fetch a source (use `--allow-loopback` only for local offline fixtures), submit a report JSON, and submit an independent review:

```bash
python3 -m crosscheck --root ./demo-data --json fetch "$TASK_ID" "http://127.0.0.1:8080/spec.txt" --allow-loopback
python3 -m crosscheck --root ./demo-data --json report submit "$TASK_ID" report.json
python3 -m crosscheck --root ./demo-data --json review submit "$TASK_ID" --reviewer bob review.json
```

### 2. Fake-clock scheduling without a background daemon (E3)

Schedules start `pending_approval` and fire only when approved and `crosscheck tick` runs (e.g. from system `cron` or a CI job):

```bash
SCHED_ID=$(python3 -m crosscheck --root ./demo-data --now 2026-01-01T08:00:00Z --json schedule create \
  --line "$LINE_ID" \
  --question "Has vendor status changed?" \
  --decision-for "Weekly ops review" \
  --cadence daily --at 09:00 | python3 -c "import sys,json; print(json.load(sys.stdin)['schedule_id'])")

python3 -m crosscheck --root ./demo-data --now 2026-01-01T08:05:00Z --json schedule approve "$SCHED_ID"
python3 -m crosscheck --root ./demo-data --now 2026-01-01T09:00:00Z --json tick
```

For production cron usage, invoke `crosscheck tick` every minute (idempotent and concurrency-safe via SQLite `BEGIN IMMEDIATE`):

```cron
* * * * * cd /path/to/crosscheck && python3 -m crosscheck --root /var/lib/crosscheck tick --json >> /var/log/crosscheck-tick.log 2>&1
```

### 3. Autonomous chartered run with pluggable worker & notify adapters (E4)

```bash
python3 -m crosscheck --root ./demo-data --json charter set "$LINE_ID" charter.json
python3 -m crosscheck --root ./demo-data --json charter approve "$LINE_ID"
python3 -m crosscheck --root ./demo-data --json run "$LINE_ID" \
  --worker-cmd "python3 examples/mock_worker.py" \
  --notify-cmd "python3 examples/mock_notify.py" \
  --allow-loopback
```

Inspect metrics and workspace status at any time:

```bash
python3 -m crosscheck --root ./demo-data --json status
python3 -m crosscheck --root ./demo-data --json metrics --line "$LINE_ID"
```

---

## Documentation & Examples

- **[CLI & Protocol Reference](docs/cli.md)** — Complete command signatures, exit codes, JSON schemas, and worker/notify adapter protocols.
- **[Threat Model](docs/threat-model.md)** — Plain-English boundary between what CrossCheck enforces mechanically and what relies on agent/reviewer judgment.
- **Examples under `examples/`:**
  - [`examples/mock_worker.py`](examples/mock_worker.py) — Runnable offline stdlib worker stub (`write` / `review` / `decide`).
  - [`examples/mock_notify.py`](examples/mock_notify.py) — Runnable offline stdlib notification receiver.
  - [`examples/claude-worker.sh`](examples/claude-worker.sh) — Claude CLI worker adapter template.
  - [`examples/notify-slack.sh`](examples/notify-slack.sh) — Slack incoming webhook notification adapter template.
  - [`examples/notify-twilio.sh`](examples/notify-twilio.sh) — Twilio SMS alert adapter template.
