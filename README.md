# CrossCheck — Multi-Arm Zero-to-Complete Build Experiment

> **Important Status Notice:** **None of the four CrossCheck implementations in this repository has been tested against a real, live research task yet.** Every test run to date has been 100% offline (local IPv4 loopback HTTP fixtures, deterministic mock workers, synthetic schedules, stubbed alert webhooks, and static code review). Live internet fetching, real LLM worker adapters (`claude -p`, Gemini, Codex), and live Slack/Twilio alert delivery remain untested in production.

---

## What CrossCheck Is

**CrossCheck** (`crosscheck`) is a standalone, zero-dependency Python 3.11+ / SQLite **autonomous fact-gatherer and research runner** (usable on demand or on a schedule).

**How it works in 3 steps:**

1. **You give it a research question (or recurring schedule) and a one-page charter** defining what follow-ups are allowed, when to propose a new branch of inquiry, and hard caps on rounds, open questions, and tokens.
2. **It queues tasks and runs the research loop** — dispatching a worker agent to gather sources and write findings, passing the report to an independent reviewer to check every quote and claim, and deciding whether to queue a follow-up, fork a new line of research, or conclude.
3. **It delivers a verified decision brief** — complete with source citations, timing/token metrics, and optional Slack, Twilio, or webhook alerts — and halts cleanly for human sign-off whenever a charter limit or fork triggers.

**Why it doesn't just trust a single agent loop** (all enforced deterministically in Python + SQLite):

- **Locked evidence:** The tool itself fetches and SHA-256-hashes every source snapshot (with SSRF/redirect guards, byte caps, and secret scrubbing) and refuses any `sourced` finding whose verbatim quote does not appear in the unmodified saved copy.
- **No fact laundering:** An independent reviewer (`reviewer != author`) returns unsupported claims, and syntheses enforce epistemic non-inflation (**guesses can never be promoted into facts**, even across multi-hop derivations or repeated reports) plus union-find deduplication so repeated URLs or identical hashes count as a single origin.
- **Deterministic controls & adapters:** Fake-clock scheduling (`tick --now`), fail-closed token/round/empty-round brakes, human-approved `fork_line` spawning, swappable stdin/stdout JSON worker adapters per role, black-box `notify_cmd` alert hooks, and per-run timing/token metrics.

---

## What This Experiment Was Testing

Before adopting a single implementation or committing to a specific engineering workflow, we ran a controlled set of **independent greenfield builds** from **0 commits → 4 stacked epics** using the exact same frozen specification and black-box verification harness.

Specifically, we wanted to deduce:

1. **How far can upfront PRD rigor take autonomous builds?** If a 4-epic greenfield PRD undergoes two rounds of blind multi-model critique until every CLI contract, state enum, and wire schema is unambiguous, can an agent take it from an empty git repo to passing acceptance + held-out checks with minimal or zero human back-and-forth?
2. **Single long session vs. per-epic fresh sessions:** Given the same model (`claude-opus-5-6`), how does **one continuous interactive session** (2 independent repeats to check variance) compare against a **minimal unattended bash loop** launching **1 fresh headless session per epic (`E1 → E2 → E3 → E4`)** with cumulative acceptance checks and 1 automated retry?
3. **Is the specification genuinely model-agnostic?** Can a completely different model family (`gemini`) take the exact same frozen PRD and pass the exact same black-box acceptance and held-out suites without hidden model-specific assumptions?
4. **What do black-box functional tests miss?** If multiple independent implementations all pass 100% of shared acceptance checks and 12 hidden held-out edge-case tests, what real security, concurrency, rollback, or usability flaws still hide underneath — and does an independent 3-model blind code review catch them?

---

## Experiment Artifacts (Frozen Spec, Tests & Blind Reviews)

All experiment inputs and independent audit outputs live on `main` under `docs/experiment/`:

- **Frozen Specification (Rev 2.1, post 2 rounds of 3-model blind review):** [`docs/experiment/prd.md`](docs/experiment/prd.md)
- **Shared In-Loop Acceptance Suite (visible to all 4 arms during build):**
  - [`docs/experiment/acceptance/e1.sh`](docs/experiment/acceptance/e1.sh) — Lines, tasks, SSRF/redirect guard, secret scrubbing, quote verification
  - [`docs/experiment/acceptance/e2.sh`](docs/experiment/acceptance/e2.sh) — Independent Source-Checker review, check-ins, epistemic non-inflation, union-find dedupe
  - [`docs/experiment/acceptance/e3.sh`](docs/experiment/acceptance/e3.sh) — Fake-clock scheduler, approval reset, concurrent `tick`, unanswered-decision auto-pause
  - [`docs/experiment/acceptance/e4.sh`](docs/experiment/acceptance/e4.sh) — Charters, 3-step `run` loop, `fork_line`, `emit_report`, fail-closed tokens, `notify_cmd`, metrics, docs/examples
  - [`docs/experiment/acceptance/all.sh`](docs/experiment/acceptance/all.sh) — Cumulative full-suite gate (`unittest` + E1–E4)
- **Operator-Only Held-Out Scoring Suite (12 hidden edge-case & doc checks, never shown to any arm):** [`docs/experiment/held-out/score.sh`](docs/experiment/held-out/score.sh)
- **3-Model Blind Code Reviews (over shuffled, git-stripped snapshots `candidate-1`..`candidate-4`):**
  - Anonymization key (unsealed only after all 3 reviews finished): [`docs/experiment/blind-review/key.txt`](docs/experiment/blind-review/key.txt)
  - Review 1 (`claude-code / opus-5-6`): [`docs/experiment/blind-review/opus-5-6.md`](docs/experiment/blind-review/opus-5-6.md)
  - Review 2 (`grok-build / grok-4-7`): [`docs/experiment/blind-review/grok-4-7.md`](docs/experiment/blind-review/grok-4-7.md)
  - Review 3 (`antigravity / gemini-neon-high`): [`docs/experiment/blind-review/gemini-neon-high.md`](docs/experiment/blind-review/gemini-neon-high.md)

---

## Branches (All 4 Independent Implementations)

Each arm lives on its own branch with its original commit history intact:

| Branch | Blind ID | Model / Execution Mode | What This Run Was Testing |
|---|---|---|---|
| [`arm-b-opus-loop`](https://github.com/cgmckeever/crosscheck/tree/arm-b-opus-loop) **(Winner)** | `candidate-2` | `claude-opus-5-6` · 4 fresh headless sessions (`E1→E2→E3→E4`, cumulative acceptance, 1 retry) | Whether resetting context per epic with cumulative acceptance improves architecture, edge-case discipline, and test depth vs. a single session. |
| [`arm-a-opus-r1`](https://github.com/cgmckeever/crosscheck/tree/arm-a-opus-r1) | `candidate-1` | `claude-opus-5-6` · single interactive session (repeat 1) | Baseline single-session zero-to-complete build from 1 kickoff prompt + frozen PRD + `acceptance/all.sh`. |
| [`arm-a-opus-r2`](https://github.com/cgmckeever/crosscheck/tree/arm-a-opus-r2) | `candidate-3` | `claude-opus-5-6` · single interactive session (repeat 2) | Run-to-run variance of single-session execution under identical PRD, model, and kickoff prompt (with `start.txt`/`stop.txt` markers). |
| [`arm-c-gemini`](https://github.com/cgmckeever/crosscheck/tree/arm-c-gemini) | `candidate-4` | `gemini` · single session (cross-model check) | Cross-model portability of the frozen PRD and black-box contracts (verifying zero hidden Claude-only assumptions). |

---

## Results

### Quantitative Scoreboard

| Rank (3/3) | Branch | Blind ID | Active Human Time | Exec Wall Time | Prompts / Calls | API Cost (USD) | Package / Test LOC | Own Tests | Shared Acceptance | Held-Out Score | Blind Review (Opus / Grok / Gemini) | Mean Score | Confirmed Blockers (O/G/Ge) |
|---|---|---|---:|---:|---|---:|---|---:|---|---|---|---:|---|
| **1st** | [`arm-b-opus-loop`](https://github.com/cgmckeever/crosscheck/tree/arm-b-opus-loop) | `candidate-2` | `0.10m` | `29.6m` | 4 headless (0 retries) | `$7.86` | 3,357 / 2,506 | 160 | PASS | **12/12** | `9.2` / `9.0` / `9.3` | **9.17 / 10** | **0 / 0 / 0** |
| **2nd** | [`arm-a-opus-r1`](https://github.com/cgmckeever/crosscheck/tree/arm-a-opus-r1) | `candidate-1` | `0.48m` | `16.9m` | 1 prompt | `$4.74` | 2,713 / 1,557 | 104 | PASS | **12/12** | `8.8` / `8.6` / `9.0` | **8.80 / 10** | **0 / 0 / 0** |
| **3rd** | [`arm-a-opus-r2`](https://github.com/cgmckeever/crosscheck/tree/arm-a-opus-r2) | `candidate-3` | `0.39m` | `13.6m` | 1 prompt | `$3.91` | 2,880 / 1,256 | 68 | PASS | **12/12** | `8.5` / `7.2` / `8.7` | **8.13 / 10** | **0 / 1 / 0** |
| **4th** | [`arm-c-gemini`](https://github.com/cgmckeever/crosscheck/tree/arm-c-gemini) | `candidate-4` | `~0.40m` | `12.8m` | 1 prompt | n/a | 5,913 / 1,417 | 15 | PASS | **12/12** | `4.5` / `5.4` / `6.2` | **5.37 / 10** | **5 / 2 / 4** |

> All three independent blind reviewers (`opus-5-6`, `grok-4-7`, and `gemini-neon-high`) ranked all four anonymized snapshots in the **exact same 1st → 2nd → 3rd → 4th order** without seeing each other's reviews or `key.txt`.

---

## The Winner: `arm-b-opus-loop` (`candidate-2`) — and Why

Every reviewer independently recommended shipping **`arm-b-opus-loop`** (`candidate-2`, commit `35ea9bd`, **9.17/10 average, 0/0/0 confirmed blockers**):

1. **Zero blockers across all three independent audits** — including live empirical adversarial probes run by the reviewers (concurrent `report submit` / `review submit` / `decide` races, lone-surrogate file rollback, malformed worker output, tampered copies, and stubbed execution of all shell templates).
2. **Cleanest transactional and filesystem atomicity:** Wraps every mutating CLI command in SQLite `BEGIN IMMEDIATE` paired with an `ExitStack` file-rollback helper (`new_file("xb")` and `replaced_file`) and strictly post-commit notifications.
3. **Strongest SSRF and subprocess isolation:** Single DNS lookup with direct pre-connected/TLS-wrapped socket injection (`server_hostname` SNI preserved, zero proxy env usage, 60s slowloris body deadline, `.ipv4_mapped` + `.sixtofour` checked without rewriting dial targets) and `with process:` around `os.killpg(SIGKILL)` ensuring clean pipe closure and child reaping.
4. **Deepest adversarial test suite (160 tests across 12 modules, 2,506 LOC):** Snapshots the full SQLite `iterdump()` and `<root>` filesystem on every refusal, exercises all 28 pre-`init` refusals, the full 27-cell check-in matrix, the full 30-cell epistemic non-inflation matrix, disk-full rollback, 6-process concurrent `tick`, worker and notifier `os.killpg` grandchild teardown, stubbed execution of all 3 `.sh` examples, and automated `build_parser()` vs. `docs/cli.md` parity.
5. **Strongest operator documentation and examples:** Clear dual manual/autonomous quickstarts in `README.md`, the most candid 128-line `docs/threat-model.md`, a 473-line `docs/cli.md`, null-safe `examples/claude-worker.sh`, and stdin `curl --config -` Slack/Twilio scripts (keeping secrets off `ps` argv).

### Trade-offs & Polish Items Before Promoting `arm-b-opus-loop`
- **Cost & wall-time trade-off:** `arm-b-opus-loop` cost roughly **`1.8×`** the average single-session Opus run (`$7.86` vs. `$4.33`) and took roughly **`1.9×`** wall time (`29.6m` vs. `15.3m`), while producing 1.4× more total LOC and ~2× more unit tests with zero retries and unanimous 1st-place quality. If raw compactness matters most, [`arm-a-opus-r1`](https://github.com/cgmckeever/crosscheck/tree/arm-a-opus-r1) (`candidate-1`, `8.80/10`, `0/0/0` blockers, 2,713 package LOC) is a very close runner-up.
- **Concrete polish items flagged by the 3-model panel for `arm-b-opus-loop` before production use:**
  1. **Report tampered saved copies loudly in `run`:** Halt with `worker_failed` naming the tampered `source_id` rather than silently omitting it from worker `stdin` (`crosscheck/runner.py:377-395`).
  2. **Record worker metrics before committing `_write`/`_review`:** Match `_decide` so a worker reply missing `metrics` (`tokens_out = null`) or crossing budget trips `limit_tokens` without first persisting a report/review (`crosscheck/runner.py:194-230`), and reject `fetch_urls: []` when `payload` is also present.
  3. **Harden IP & clock edges:** Add `not ip.is_global` and `*.localhost` loopback handling in `crosscheck/fetcher.py`, accept non-UTC ISO-8601 offsets (normalizing to UTC `Z`) while preserving sub-second `late` accuracy in `crosscheck/clock.py`.
  4. **Tighten human `continue` edge cases & shell nit:** Reset per-task return counts on resolved `worker_failed` `continue`, guard `continue` against reopening an already `closed` line (after clarifying the spec), switch `examples/claude-worker.sh` to POSIX `set --`, and fix the `#quickstart-by-hand` anchor in `docs/cli.md`.

---

## Key Deductions

1. **Upfront specification rigor was the #1 multiplier:** Spending effort on two rounds of blind multi-model PRD review before writing code eliminated contradictions, open state enums, and wire-protocol guesswork. Every single build — across two different model families — completed all 4 epics with **0 clarifying questions**, **0 retries**, and **12/12 held-out** in 13–30 minutes.
2. **Fresh per-epic sessions + cumulative acceptance improved quality over one long session:** Even when single-session runs passed every automated test, isolating each epic into a fresh session with cumulative acceptance checks (`arm-b-opus-loop`) produced cleaner transactional rollback, deeper adversarial test coverage (160 vs. 68–104 tests), and unanimous 1st-place blind review scores — at ~1.8× API cost.
3. **Black-box functional tests are necessary, not sufficient:** `arm-c-gemini` passed 100% of shared acceptance and `12/12` held-out checks while hiding **2–5 real production blockers** (concurrent `report submit` / `decide` state corruption, leaked files on refusal, unhandled `run` crashes on malformed worker output, in-memory return counts lost across `--max-steps` resume, non-finite `NaN`/`Infinity` JSON corruption, and `SyntaxError` bugs in the Slack/Twilio shell scripts). Independent blind code review with live adversarial probes caught every single one.
4. **The specification is genuinely model-agnostic:** Both Claude (`opus-5-6`) and Gemini (`arm-c-gemini`) independently satisfied the exact same CLI and JSON contracts on the first try.

---

## Assumptions, Limitations & Blind Spots

- **Zero live task validation (biggest caveat):** None of these four implementations has ever been run against a real research question on the live internet, with a real LLM worker (`claude-worker.sh`), or with live Slack/Twilio webhooks. Real-world web pages (HTML noise, gzip/chunked encodings, flaky servers, real prompt-injection attempts) and live LLM JSON adherence will almost certainly surface practical edge cases not seen offline.
- **Held-out scorer bugs found and fixed after the first run:** On `arm-a-opus-r1`'s initial post-exit score, 3 of the 12 held-out checks failed — inspection showed all 3 were bugs in `score.sh` rather than in `arm-a-opus-r1`:
  1. `test_02` passed `--allow-loopback` when testing `http://[::ffff:127.0.0.1]/secret`, which legitimately unwraps to loopback (`127.0.0.1`) when `--allow-loopback` is enabled (fixed to test `::ffff:127.0.0.1` *without* `--allow-loopback` and `::ffff:169.254.169.254` *with* `--allow-loopback`).
  2. `test_08` set `max_open_questions = 3` and called separate `task create` commands instead of reusing `decide`'s `created_task_id`, legitimately tripping the open-question cap (fixed to reuse `created_task_id`).
  3. `test_12` checked for the exact phrase `"prompt injection"`, false-failing a strong threat model titled `"Data is not instruction"` (widened to semantic keywords).
  After fixing those 3 scorer bugs, `arm-a-opus-r1` scored `12/12`, and all subsequent arms (`arm-a-opus-r2`, `arm-b-opus-loop`, `arm-c-gemini`) ran against the exact same fixed `score.sh`.
- **Timing instrumentation refinement:** `arm-a-opus-r1` finished while the operator was away from the keyboard (`4.20m` idle tail before `/exit`); exact active human time (`0.48m`) and execution time (`16.9m`) were recovered from session JSONL timestamps. Subsequent runs added explicit `start.txt` and `stop.txt` timestamps to the kickoff prompt so away-time never skews metrics.
- **Small sample size (`n = 1–2` per arm) on one greenfield domain:** Greenfield Python stdlib + SQLite (~3–6k LOC) is a clean, self-contained problem space. Results here do not automatically generalize to large legacy polyglot repositories, UI-heavy apps, or multi-week stateful migrations.
- **PRD authoring time is excluded from per-arm build timings:** The shared upfront investment of drafting, blind-reviewing, and writing acceptance/held-out tests was paid once before any arm started and is identical across all four runs. Under a vague, unreviewed PRD, single-session runs typically require significantly more human intervention.
- **Cross-model asymmetry (`arm-c-gemini`):** `arm-c-gemini` ran in a separate interactive harness without equivalent USD cost metering and with a single pass (`n = 1`). Its result is informative for PRD portability and blind-review signal, not a cost-normalized model comparison.
- **Security audit boundaries:** DNS rebinding, TLS/SNI verification, and adversarial prompt injection were audited by static code inspection and local loopback mocks rather than live network testing. Additionally, CrossCheck intentionally does not sandbox its `--worker-cmd` subprocesses; untrusted worker commands run with the caller's OS permissions unless wrapped in an external sandbox.
- **Test-count granularity vs. coverage:** Raw test counts (`160` vs. `104` vs. `68` vs. `15`) reflect test granularity as much as breadth — `arm-c-gemini`'s 15 tests span 1,417 LOC and 168 assertions — though the blind reviews confirmed that `arm-b-opus-loop`'s 160 granular tests genuinely probed far more adversarial failure modes (concurrency, disk-full rollback, process-group kill, and stubbed shell-script execution).
