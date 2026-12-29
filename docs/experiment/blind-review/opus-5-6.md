# Blind code review: CrossCheck, candidates 1 to 4

**Method.** I read the package source, ran each candidate's own tests on scratch copies (Python 3.15.3), and ran one identical set of probes against all four. The probes covered rollback, concurrency, hostile worker output, tampering, timeouts, resume and the shell templates (with stubbed `curl` and `claude`). Findings marked **[reproduced]** were observed running. The rest come from reading. No live internet, real Claude, Slack or Twilio call was made, and DNS rebinding was checked by reading only.

## 1. Summary ranking

| Rank | Candidate | Score (/10) | Confirmed Blockers | Minors | LOC / Modules | 1-line verdict |
|---|---|---|---|---|---|---|
| 1st | candidate-2 | 9.2 | 0 | 5 | 3,357 package / 23 files (6,961 total) | Best tested and most careful at the edges; a few human-override cases need polish. |
| 2nd | candidate-1 | 8.8 | 0 | 5 | 2,713 package / 21 files (5,136 total) | Smallest and cleanest package, but its quote rule is stricter than the PRD. |
| 3rd | candidate-3 | 8.5 | 0 | 6 | 2,880 package / 13 files (5,047 total) | Correct and compact, with denser modules and thinner tests. |
| 4th | candidate-4 | 4.5 | 5 | 8 | 5,913 package / 17 files (7,992 total) | Good happy path and SSRF guard, but unsafe writes, crashes on bad worker output and broken templates. |

LOC is physical lines. Package file counts include `__init__.py` and `__main__.py`. Totals include tests, docs and examples.

| Own test suite | c1 | c2 | c3 | c4 |
|---|---|---|---|---|
| Tests, all passing | 104 | 160 | 68 | 15 |
| Test LOC | 1,557 | 2,506 | 1,256 | 1,417 |

### Probe results that separate the candidates

| Probe | c1 | c2 | c3 | c4 |
|---|---|---|---|---|
| Refused report containing a lone surrogate leaves no file | pass | pass | pass | **fail** |
| Failed `emit_report` leaves no file | pass | pass | pass | **fail** |
| 8 simultaneous `report submit` calls on one task leave one live report (15 trials) | 15/15 | 15/15 | 15/15 | **9/15** |
| 8 simultaneous opposing reviews record one review (15 trials) | 15/15 | 15/15 | 15/15 | **11/15** |
| `run` handles a malformed fetch URL as `worker_failed` | pass | pass | pass | **exits 1, line left open** |
| 2nd return on a task halts across resumed runs | pass | pass | pass | **never halts** |
| Tampered saved copy is kept from the worker | pass, halts | pass, silent | pass, halts | **fail** |
| Slack and Twilio templates reach `curl` | pass | pass | pass | **fail** |
| Worker timeout kills grandchildren | pass | pass | pass | pass |

## 2. Per-candidate findings

### Candidate-1

**Confirmed Blockers:** none.

**Minors**
- **Quote rule is stricter than the PRD [reproduced].** `candidate-1/crosscheck/reports.py:19-33` refuses a verbatim quote that starts or ends inside a number. With `version 1.2.3` in the source, a quote ending `version 1.2` is refused. The PRD asks only for a verbatim substring. The rule is deliberate, documented (`candidate-1/docs/threat-model.md:36-38`) and blocks "8 percent" lifted from "18 percent", so I do not count it as a blocker. It should be an explicit product decision.
- **`synth due` can miss a report [reproduced].** `candidate-1/crosscheck/synthesis.py:24-26` compares report insertion order. A report submitted before a synthesis but approved after it is never counted. This fits the PRD's literal "inserted after", but the other three candidates count it.
- **Finished work is discarded on a token trip.** `candidate-1/crosscheck/runner.py:173-180` records tokens before applying the payload, so paid-for writer or reviewer output is lost.
- **`continue` does not reopen a closed line [reproduced].** `candidate-1/crosscheck/checkins.py:36-38` is sensible but departs from the exact PRD E2.2 matrix.
- **Small race.** `candidate-1/crosscheck/runner.py:133-134` can raise a refusal instead of halting cleanly if someone closes the line just as a worker fails.

**Strengths**
- One transaction helper covers the database, written files and post-commit notifications (`candidate-1/crosscheck/store.py:182-208`).
- The fetcher resolves once and dials only checked addresses, with no proxy path (`candidate-1/crosscheck/fetcher.py:68-107`). It unwraps mapped and 6to4 addresses (`:45-65`).
- All halts share one path in `candidate-1/crosscheck/brakes.py`. Epistemic logic is pure and separately tested (`candidate-1/tests/test_e2.py:20-32`).
- Tampered copies halt the run before a worker sees them (`candidate-1/tests/test_e4_run.py:236`).
- The README and threat model are accurate and plain. The walkthrough itself is tested (`candidate-1/tests/test_e4_run.py:244`).

### Candidate-2

**Confirmed Blockers:** none.

**Minors**
- **Tampered copies vanish silently [reproduced].** `candidate-2/crosscheck/runner.py:377-395` drops a modified or missing copy from worker input with no message. The worker never sees bad text, but the operator is not told why evidence disappeared.
- **`continue` gives no fresh revision.** `candidate-2/crosscheck/runner.py:233-236` counts every return in the task's history. After a person continues a `worker_failed` line, one more return fails it immediately. This is literal PRD behavior but makes `continue` weak.
- **`continue` reopens a line a person closed [reproduced].** `candidate-2/crosscheck/checkins.py:93-99` follows the PRD matrix exactly. Candidates 1 and 3 guard against it.
- **Planner cost has no task.** `candidate-2/crosscheck/runner.py:278` leaves planner metrics out of `by_task`, though they appear in the totals.
- **Counter jumps when a charter is added.** `candidate-2/crosscheck/metrics.py:101-108` reports all-time tokens for an unchartered line, then restarts at 0.

**Strengths**
- File creation and replacement are undone on failure (`candidate-2/crosscheck/store.py:296-320`), with direct failure tests (`candidate-2/tests/test_report.py:190`, `candidate-2/tests/test_decide.py:193`).
- Writer and reviewer work is applied before tokens are recorded, so a token halt keeps finished work (`candidate-2/crosscheck/runner.py:186-261`, tested at `candidate-2/tests/test_run.py:278`).
- The run rechecks that the line is runnable inside the transaction (`candidate-2/crosscheck/runner.py:318-337`).
- The fetcher opens the socket to a checked address itself and has a total body deadline (`candidate-2/crosscheck/fetcher.py:85-164`).
- Tests go well past the happy path: process-group kill (`candidate-2/tests/test_run.py:211`), a line closed mid-download (`candidate-2/tests/test_fetch.py:160`), transitive origins (`candidate-2/tests/test_review.py:107`) and secrets kept out of `curl` arguments (`candidate-2/tests/test_examples.py:82`).
- The threat model is the most candid. It covers URL-based data leaks, token overshoot and same-model reviewers (`candidate-2/docs/threat-model.md:40-41,79-125`).

### Candidate-3

**Confirmed Blockers:** none.

**Minors**
- **README command contradicts its text.** `candidate-3/README.md:101-105` says to use a scratch data folder, but the command has no `--root`. Followed as written, it creates future-dated tasks in the real `./.crosscheck`.
- **Unvalidated fields are stored.** `candidate-3/crosscheck/research.py:297` saves the raw report. A `quote` attached to a `guess` is stored without being checked and is passed to the reviewer. It did not reach the brief JSON in my probe.
- **Small race.** `candidate-3/crosscheck/runner.py:136-156` checks the line before opening the transaction, so a concurrent close could be overwritten with `paused`.
- **Finished work is discarded on a token trip.** `candidate-3/crosscheck/runner.py:205-219`. This is deliberate and commented.
- **`continue` does not reopen a closed line [reproduced].** `candidate-3/crosscheck/review.py:113-121`, with the same PRD departure as candidate-1.
- **Broad modules.** `candidate-3/crosscheck/charter.py` holds charters, decisions and the brief. `candidate-3/crosscheck/review.py` holds check-ins, reviews and synthesis. Tests are grouped by epic and are thinner than c1 and c2.

**Strengths**
- Address checks also cover 6to4 and Teredo (`candidate-3/crosscheck/fetcher.py:43-64`), and body reads have a total deadline (`:130-143`).
- One transaction helper undoes both database and file changes (`candidate-3/crosscheck/store.py:168-204`).
- `continue` resets the per-task return count, giving a real fresh start (`candidate-3/crosscheck/review.py:121`, tested at `candidate-3/tests/test_e4.py:315`).
- The threat model's table is the quickest to understand (`candidate-3/docs/threat-model.md:11-24`).

### Candidate-4

**Confirmed Blockers**

1. **Concurrent writes corrupt report and review state [reproduced].** `BEGIN IMMEDIATE` is used only for `tick` (`candidate-4/crosscheck/scheduler.py:431`). Elsewhere, state is checked before any write lock is taken.
   - `candidate-4/crosscheck/reports.py:161-169` checks for a live report, then inserts at `:319`. Eight simultaneous submissions left more than one live report on a task in 6 of 15 trials.
   - `candidate-4/crosscheck/reviews.py:223-230` checks for a submitted report, then writes at `:346-433`. Opposing reviews were both recorded in 4 of 15 trials. One trial left the report and task statuses contradicting each other. An earlier round produced a `returned` report on a `closed` task, which can no longer be revised.
   - The PRD names a concurrency guarantee only for `tick`. I count this as a blocker because it breaks the one-live-report rule and corrupts stored state.

2. **Refusals leave files behind [reproduced].** The PRD requires a refusal to leave the filesystem unchanged.
   - `candidate-4/crosscheck/reports.py:317` writes the Markdown before its cleanup `try` begins at `:318`. A report containing a lone surrogate (`"\ud800"`, valid JSON) exits 1 and leaves an orphan `rep_*.md`.
   - `candidate-4/crosscheck/decisions.py:179-180` writes the two brief files, but the rollback at `:799-801` restores only the database. A bad title, or a failure writing the JSON file, leaves an orphan `*-brief.md` for a line that is still open.

3. **Bad worker output crashes `run` [reproduced].** The PRD requires one retry and then a clean `worker_failed` halt with exit 0. The handlers at `candidate-4/crosscheck/runner.py:598,638,670,710` catch only `CrossCheckError`. These cases exit 1 with the line still open, no check-in and no notification:
   - A fetch URL with a non-ASCII path, an overlong host label or a malformed IPv6 host. `candidate-4/crosscheck/fetcher.py:122-124,242,280` misses `ValueError` and `UnicodeError`.
   - A payload containing a lone surrogate, which also leaves an orphan file.
   - A token count too large for SQLite. It is accepted at `candidate-4/crosscheck/runner.py:208-217` and then overflows on insert.

4. **The two-return limit resets on every run [reproduced].** `candidate-4/crosscheck/runner.py:289` keeps return counts in memory. The PRD calls the loop resume-safe and says a second return on a task triggers `worker_failed`. With `--max-steps 2` and a reviewer that always returns, four runs in a row ended in `max_steps` and produced four reports. The other three candidates halted on the second run.

5. **All three online templates are unusable [reproduced].** They pass `sh -n`, which is the only check made (`candidate-4/tests/test_e4.py:305-312`).
   - `candidate-4/examples/notify-slack.sh:20-23` and `candidate-4/examples/notify-twilio.sh:22` use backslashes inside f-string expressions. Both raised `SyntaxError` before calling `curl`. The same construct also failed on Python 3.13 and 3.14.
   - `candidate-4/examples/claude-worker.sh:24-25` prints the raw Claude CLI envelope. It has no top-level `ok`, so `candidate-4/crosscheck/runner.py:180` rejects every reply as `worker_failed`.

**Minors**
- **Tampered text reaches workers [reproduced].** `candidate-4/crosscheck/runner.py:55` reads saved copies without checking the hash, so a reviewer can judge altered evidence. The PRD places the check in `report submit`, so I count this as a serious minor.
- **Cut-off downloads are accepted [reproduced].** `candidate-4/crosscheck/fetcher.py:321` saves a body shorter than its `Content-Length` as complete. There is also no total read deadline.
- **Invalid JSON output [reproduced].** `candidate-4/crosscheck/metrics.py:69-73` accepts an infinite cost, and `metrics --json` then prints `Infinity`.
- **Guesses appear under "Verified Findings".** `candidate-4/crosscheck/decisions.py:129-136` lists every finding there with its raw mark. A `derived` claim resting on a guess is not flagged.
- **Alert reply commands omit `--root` [reproduced].** They fail or act on the wrong workspace when a custom root is used (for example `candidate-4/crosscheck/runner.py:327`).
- **Large and repetitive.** The package is about twice the size of the others. `execute_decision` runs about 650 lines (`candidate-4/crosscheck/decisions.py:184-834`), with near-identical halt blocks at `:353-425`, `:445-514` and `:516-581`.
- **Thin edge-case tests.** Fifteen long scenario tests miss every blocker above.
- **Docs are incomplete.** `candidate-4/docs/cli.md:160-164` refers to "E1 report JSON" and similar without defining the input formats. The quickstart needs `report.json`, `review.json`, `charter.json` and a local server that it never supplies (`candidate-4/README.md:77-79,106`).

**Strengths**
- The SSRF guard is sound for the PRD's cases: every address is checked, connections are pinned and proxies are bypassed (`candidate-4/crosscheck/fetcher.py:61-194`).
- `tick` is properly atomic (`candidate-4/crosscheck/scheduler.py:420-539`).
- Effective strength, union-find grouping and the approval-based synthesis watermark are correct (`candidate-4/crosscheck/synth.py:45-127`, `candidate-4/crosscheck/reviews.py:29-76`).
- Worker timeouts kill the whole process group (`candidate-4/crosscheck/runner.py:144-159`).

## 3. Ship recommendation

**Adopt candidate-2.**

- **Over candidate-1:** it follows the PRD quote rule exactly, counts late-approved reports in `synth due`, keeps finished work when the token limit trips and has the deeper tests. Candidate-1 is close, and is the better choice if a smaller codebase matters most.
- **Over candidate-3:** it has clearer module boundaries, more than twice as many tests and stronger documentation. Their core behavior is similarly sound.
- **Over candidate-4:** it has none of the five blockers. Fixing candidate-4 would mean reworking its transaction and file handling, not just patching it.

**Top 3 polish fixes for candidate-2**

1. **Report tampering loudly.** In `candidate-2/crosscheck/runner.py:377-395`, halt with `worker_failed` and name the affected `source_id` instead of dropping the copy.
2. **Make `continue` a real fresh start.** In `candidate-2/crosscheck/runner.py:233-236`, count returns since the last resolved `worker_failed` check-in.
3. **Decide what `continue` does to a closed line.** Keeping it closed in `candidate-2/crosscheck/checkins.py:93-99` is safer, but the PRD matrix says to reopen it. Amend the PRD first, then add the guard and a test.
