# CrossCheck blind code review

Frozen spec: `prd.md` (Rev 2.1). All four candidates already passed the shared acceptance suite and the 12 held-out functional tests. This review inspects source, tests, and docs past those passing checks.

**Blocker** means a real security hole, data-corruption/rollback bug, spec violation, or crash bug. Style and extra-strict checks are **Minor**.

Reproduction notes (temporary data dirs, candidate trees unmodified):

- Candidate-3 `decide` with `action=synthesize`, `question="Synth Q"`, `decision_for="Custom decision"` created a task whose `decision_for` was the line goal `"Find out"`.
- Candidate-4: 24 concurrent `report submit` calls on one open task produced **4** `submitted` reports. 12 concurrent `decide follow_up` calls on one approved report produced **3** new open tasks.

Candidates 1–3 each accepted exactly one of 16 concurrent `report submit` calls.

## 1. Summary ranking

| Rank | Candidate | Score (/10) | Confirmed Blockers | Minors | LOC / Modules | 1-line verdict |
|---|---|---|---|---|---|---|
| 1st | candidate-2 | 9.0 | 0 | 6 | 3357 py / 23 | Strongest overall: pinned SSRF, `BEGIN IMMEDIATE` on every mutation, deepest edge-case tests, honest docs. |
| 2nd | candidate-1 | 8.6 | 0 | 5 | 2713 py / 21 | Tight, well-factored implementation with correct isolation and state machine; quote matcher is stricter than the PRD. |
| 3rd | candidate-3 | 7.2 | 1 | 5 | 2880 py / 13 | Compact and transactionally sound, but `synthesize` drops a supplied `decision_for`. |
| 4th | candidate-4 | 5.4 | 2 | 8 | 5913 py / 17 | Passes the serial suite, but most commands check-then-act without a write lock, so concurrent CLI use corrupts task/report state. |

LOC counts are `crosscheck/*.py` only.

## 2. Per-candidate findings

### candidate-1

**Confirmed Blockers:** none.

Security and isolation hold up under source inspection. Literal IPs are parsed before `getaddrinfo` (`candidate-1/crosscheck/fetcher.py:70-81`). Forbidden addresses include `not ip.is_global`, CGNAT, and unwrapped IPv4-mapped / 6to4 forms (`candidate-1/crosscheck/fetcher.py:45-65`). The HTTP client connects to the already validated address list (`candidate-1/crosscheck/fetcher.py:101-107`, `136-137`). Redirects are followed manually and revalidated (`candidate-1/crosscheck/fetcher.py:172-182`). Proxies are unused because the connection is a pinned `http.client` socket. Truncated PEM is redacted only when the body was truncated (`candidate-1/crosscheck/fetcher.py:195-203`). Fetch writes the saved copy inside `store.tx()` and re-checks task eligibility after the download (`candidate-1/crosscheck/fetcher.py:230-238`). Subprocesses use `shlex.split`, `start_new_session=True`, and `os.killpg` on timeout (`candidate-1/crosscheck/procs.py:35-44`).

Epistemic and brake logic matches the PRD. `effective_strength` is recursive and caps derived findings at 1 (`candidate-1/crosscheck/findings.py:25-33`). Origin groups are union-find on `final_url` OR `sha256` (`candidate-1/crosscheck/findings.py:47-62`). `decide` counts a changed uncounted report once, applies empty-round / token / round brakes, and rolls back `limit_open_questions` with the rest of the transaction (`candidate-1/crosscheck/decisions.py:128-146`, `candidate-1/crosscheck/store.py:181-198`). `tick` runs inside `BEGIN IMMEDIATE` (`candidate-1/crosscheck/schedules.py:159-189`, `candidate-1/crosscheck/store.py:188`). Missing `tokens_out` trips the token brake (`candidate-1/crosscheck/metrics.py:40-46`). Quiet `--no-changed` reports are excluded from round counting (`candidate-1/crosscheck/decisions.py:137`).

**Notable Minors / Strengths**

- Strength: schema CHECK enums, WAL, `busy_timeout=5000`, and file unlink on rollback (`candidate-1/crosscheck/store.py:17-98`, `141-146`, `193-198`).
- Strength: unit tests cover proxy bypass, redirect revalidation, truncated PEM, concurrent ticks, round rollback, and process-level run failures (`candidate-1/tests/test_e1_fetch.py:135-160`, `candidate-1/tests/test_e3.py:130`, `candidate-1/tests/test_e4_decide.py:263`, `candidate-1/tests/test_e4_run.py:180-211`).
- Strength: README, threat model, and CLI reference are accurate about mechanical vs judgment limits (`candidate-1/docs/threat-model.md:16-23`, `candidate-1/README.md:47-72`).
- Minor: quote matching rejects a verbatim substring that cuts a number, e.g. `"8 percent"` inside `"18 percent"` (`candidate-1/crosscheck/reports.py:19-33`). The PRD requires a verbatim normalized substring (`prd.md` E1.3). This is extra-strict, and the candidate’s own test locks it in (`candidate-1/tests/test_e1_reports.py:106-110`).
- Minor: `*.localhost` is treated as loopback (`candidate-1/crosscheck/fetcher.py:73-75`), which is stricter than the PRD’s `localhost` wording.
- Minor: `synth due` watermarks by report insertion `seq` (`candidate-1/crosscheck/synthesis.py:24-26`). That matches “inserted after” more literally than approval-time watermarks used elsewhere.
- Minor: two-empty-rounds halt returns before incrementing `rounds_since_checkin` (`candidate-1/crosscheck/decisions.py:71-74`, `138-141`). The line is already stopped, so this is a counter nit shared with the other candidates.

### candidate-2

**Confirmed Blockers:** none.

SSRF handling pins the socket after a single resolution and never consults proxy env (`candidate-2/crosscheck/fetcher.py:117-135`, `162-164`). Literals skip the resolver (`candidate-2/crosscheck/fetcher.py:67-71`). IPv4-mapped addresses are unwrapped, and 6to4 embeddings are rechecked (`candidate-2/crosscheck/fetcher.py:43-55`). Redirect hops are revalidated (`candidate-2/crosscheck/fetcher.py:154-183`). `blocked_address` is prefixed on scheme/IP refusals (`candidate-2/crosscheck/errors.py:5-8`). Scrub order matches E1.2, including truncated PEM (`candidate-2/crosscheck/scrub.py:8-31`). Fetch re-checks eligibility and writes the file under the transaction (`candidate-2/crosscheck/commands.py:164-172`). Process teardown kills the process group on timeout or interrupt (`candidate-2/crosscheck/process.py:25-38`).

State-machine code is explicit. `trace()` computes recursive effective strength (`candidate-2/crosscheck/evidence.py:15-35`). Origin groups union source, URL, and hash nodes (`candidate-2/crosscheck/evidence.py:38-60`). Every mutating command uses `BEGIN IMMEDIATE` (`candidate-2/crosscheck/store.py:233-242`, `288`). `decide` records a round in `counted_rounds`, applies brakes, and rolls back on `limit_open_questions` (`candidate-2/crosscheck/decisions.py:113-122`, `146-157`, `197-198`). `tick` holds the write lock for the due-set (`candidate-2/crosscheck/schedules.py:168-198`). Null `tokens_out` fails closed (`candidate-2/crosscheck/metrics.py:51-57`).

**Notable Minors / Strengths**

- Strength: the unit suite is the deepest of the four: resolver pinning, mixed DNS answers, proxy ignore, truncation boundary, killpg of children, check-in matrix, quiet rounds, and rollback of a counted round (`candidate-2/tests/test_fetch.py:126-176`, `candidate-2/tests/test_run.py:211`, `candidate-2/tests/test_decide.py:257-266`, `candidate-2/tests/test_checkin.py:67`).
- Strength: docs distinguish mechanical checks from reviewer judgment, including hidden shared origins and prompt injection (`candidate-2/docs/threat-model.md:7-20`, `40-50`).
- Strength: examples are linked and covered by tests (`candidate-2/tests/test_examples.py:31-110`).
- Minor: `is_allowed` never asks `not ip.is_global` (`candidate-2/crosscheck/fetcher.py:48-64`). The listed PRD ranges are covered by the current flags plus the explicit CGNAT check, including TEST-NET via `is_private` on this Python. A future non-global range that is not private/reserved would slip through.
- Minor: only the exact name `localhost` is special-cased (`candidate-2/crosscheck/fetcher.py:73-74`). `foo.localhost` depends on resolver answers.
- Minor: `synth due` counts approving reviews after the last synthesis (`candidate-2/crosscheck/synthesis.py:143-149`), while the PRD says approved reports inserted after the latest synthesis. A report inserted before a synthesis and approved after it would count here.
- Minor: `read_body` stops at the caller-supplied cap; `fetch` passes `limit + 1`, so truncation detection still works (`candidate-2/crosscheck/fetcher.py:138-151`, `168`).
- Minor: schema stores round accounting in `counted_rounds` rather than `reports.round_counted` (`candidate-2/crosscheck/store.py:133-136`). Behavior is equivalent if every decide path uses that table, which it does (`candidate-2/crosscheck/decisions.py:153-157`).
- Minor: two-empty-rounds does not increment `rounds_since_checkin` (`candidate-2/crosscheck/decisions.py:160-164`).

### candidate-3

**Confirmed Blockers**

1. **`synthesize` ignores a supplied `decision_for` (spec violation).**  
   PRD E4.2: synthesize accepts optional `question` (default `"Synthesize approved reports"`) and `decision_for` defaults to `line.goal` when omitted.  
   `candidate-3/crosscheck/charter.py:196-198` always creates the task with `line["goal"]`:
   ```python
   question = decision.get("question") or "Synthesize approved reports"
   result["created_task_id"] = add_task(app, line_id, question.strip(), line["goal"])
   ```
   Failure scenario: after an approved report and an active charter, `decide` with `"question": "Synth Q"` and `"decision_for": "Custom decision"` returns success, but `task show` reports `decision_for: "Find out"` (the line goal). The custom decision target is discarded. Held-out tests only check the default (`candidate-3/tests/test_e4.py:96-98`).

**Notable Minors / Strengths**

- Strength: pinned connections, mapped/6to4/Teredo checks, `not is_global`, proxy-free dial, truncated PEM, and post-download eligibility recheck (`candidate-3/crosscheck/fetcher.py:43-64`, `98-114`, `179-187`, `210-223`).
- Strength: every command uses `BEGIN IMMEDIATE` and restores overwritten files on rollback (`candidate-3/crosscheck/store.py:168-204`). Concurrent `report submit` stayed single-winner in the race above.
- Strength: recursive guess-laundering is blocked by leaf marks (`candidate-3/crosscheck/review.py:306-310`), union-find origins are transitive (`candidate-3/crosscheck/review.py:26-42`), and `decide` follows the E4.3 order including open-question rollback (`candidate-3/crosscheck/charter.py:158-190`, `candidate-3/tests/test_e4.py:175-182`).
- Strength: worker metrics fail closed on unusable `tokens_out` (`candidate-3/crosscheck/runner.py:41-45`). Notify/worker processes use `start_new_session=True` and `os.killpg` (`candidate-3/crosscheck/notify.py:17-30`).
- Minor: 13 modules keep the tree small, but `research.py`, `review.py`, `charter.py`, and `runner.py` each carry several epics, which raises the cost of later edits.
- Minor: contradiction `refs` may be empty (`candidate-3/crosscheck/review.py:392-394`). The PRD requires non-empty `refs` for agreements; empty contradiction refs are underspecified, but they skip the holds check.
- Minor: `synth submit` stores a global `MAX(seq) FROM reviews` watermark (`candidate-3/crosscheck/review.py:412`). Per-line `synth due` still filters by `line_id`, so this is a bookkeeping smell rather than a miscount.
- Minor: tests are solid but thinner than candidate-2 (1256 test LOC vs 2506), with fewer CLI/docs contract checks.
- Minor: two-empty-rounds returns before incrementing `rounds_since_checkin` (`candidate-3/crosscheck/charter.py:162-168`).

### candidate-4

**Confirmed Blockers**

1. **Concurrent `report submit` can insert multiple live reports for one task (data corruption / spec violation).**  
   Eligibility is checked with autocommit reads (`candidate-4/crosscheck/reports.py:147-169`), then the Markdown file is written and the row inserted (`candidate-4/crosscheck/reports.py:317-345`). The connection default is `isolation_level=""` (`candidate-4/crosscheck/db.py:253-260`), so the check is outside a reserved write lock. There is no unique constraint that would stop a second `submitted` row (`candidate-4/crosscheck/db.py:82-101`).  
   Failure scenario: 24 processes released together against one open task produced four `submitted` reports. PRD E1.3 refuses submit when the task already has a `submitted` or `approved` report. Candidates 1–3 serialize this path with `BEGIN IMMEDIATE` (`candidate-1/crosscheck/reports.py:136-138`, `candidate-2/crosscheck/commands.py:193`, `candidate-3/crosscheck/research.py:274-275`).

2. **Concurrent `decide` can create multiple follow-up tasks from one approved report (data corruption / spec violation).**  
   `execute_decision` validates, counts the round, checks brakes, and inserts the new task without `BEGIN IMMEDIATE` (`candidate-4/crosscheck/decisions.py:198-214`, `344-350`, `603-614`, `798`).  
   Failure scenario: 12 concurrent `follow_up` decisions on the same approved report produced three successful decisions and three new open `"next"` tasks. The line then has more open questions than a serial decide would create, and `max_open_questions` is not a reliable cap under concurrency. The same missing write lock is why tick is the only command that opens with `isolation_level=None` and `BEGIN IMMEDIATE` (`candidate-4/crosscheck/scheduler.py:420-431`).

**Notable Minors / Strengths**

- Strength: SSRF pins the validated IP, sets Host/SNI to the original host, bypasses proxies, revalidates redirects, and emits `blocked_address` (`candidate-4/crosscheck/fetcher.py:155-194`, `205-250`, `278-311`, `candidate-4/crosscheck/errors.py:10-16`).
- Strength: scrub order and truncated PEM match E1.2 (`candidate-4/crosscheck/fetcher.py:253-267`). Recursive effective strength and union-find origins are implemented (`candidate-4/crosscheck/synth.py:82-108`, `candidate-4/crosscheck/reviews.py:29-76`).
- Strength: serial `decide` follows E4.3 order, and `limit_open_questions` rolled back `round_counted` in a single-process check (`candidate-4/crosscheck/decisions.py:328-333`, `583-591`, `799-801`).
- Strength: worker timeout uses `shlex.split`, `shell=False`, `start_new_session=True`, and `os.killpg` (`candidate-4/crosscheck/runner.py:119-147`). Missing `tokens_out` fails closed (`candidate-4/crosscheck/runner.py:186-217`, `candidate-4/crosscheck/metrics.py:133-135`).
- Minor: `fetch` writes the saved copy before the INSERT and does not re-check that the task/line stayed open during the download (`candidate-4/crosscheck/fetcher.py:349-356`, `388-410`).
- Minor: schema columns for status/kind have no CHECK enums (`candidate-4/crosscheck/db.py:21-31`, `82-90`).
- Minor: `localhost` is not classified before DNS (`candidate-4/crosscheck/fetcher.py:104-123`); the threat model says `--allow-loopback` permits `localhost` (`candidate-4/docs/threat-model.md:24`).
- Minor: 6to4/Teredo embeddings are not unwrapped (`candidate-4/crosscheck/fetcher.py:61-87`). The PRD names IPv4-mapped forms specifically; this is defense-in-depth the other candidates mostly added.
- Minor: `docs/cli.md` is a short schema dump (192 lines) compared with the other CLI references, and the README quickstart points at `report.json` / `review.json` / `charter.json` without shipping those files (`candidate-4/README.md:76-79`, `106`). `examples/` has the five required adapters and no sample source.
- Minor: tests hit the main SSRF literals and one concurrent-tick case (`candidate-4/tests/test_e1.py:108-185`, `candidate-4/tests/test_e3.py:97`), but they do not race `report submit` or `decide`, which is how the blockers above escaped.
- Minor: package size is about 2× candidate-1 for the same CLI, with long procedural functions in `decisions.py` (863 lines) and `runner.py` (741 lines).
- Minor: review approval commits before the unanswered-decision pause (`candidate-4/crosscheck/reviews.py:412-425`), so a crash between those commits can leave an approved scheduled report without the E3.3 pause.

## 3. Ship recommendation

Adopt **candidate-2** as the standalone repository.

It is the only candidate that combines all of the following: pinned SSRF with a single DNS lookup, secret scrubbing in PRD order, `BEGIN IMMEDIATE` plus file rollback on every mutation, recursive effective strength, union-find origin dedupe, fail-closed `tokens_out`, process-group kill, and a unit suite that actually exercises those edges. Candidate-1 is close and also has zero confirmed blockers; candidate-2 wins on test depth, check-in/decide rollback coverage, and documentation that a new operator can follow without reading the PRD. Candidate-3 is the smallest clean tree, but it drops synthesize `decision_for`. Candidate-4 is the largest tree and the only one whose serial happy path hides concurrent corruption of reports and decisions.

Top 3 polish fixes before shipping candidate-2:

1. Classify `*.localhost` the same way as `localhost` before calling `getaddrinfo` (`candidate-2/crosscheck/fetcher.py:73-74`), matching the loopback fixture behavior operators will expect from `--allow-loopback`.
2. Add `not ip.is_global` to `is_allowed` (`candidate-2/crosscheck/fetcher.py:56-64`) so a non-global address that is not currently flagged private/reserved/CGNAT cannot be fetched.
3. Make `synth due` count approved reports by report insertion `seq` after the latest synthesis (`candidate-2/crosscheck/synthesis.py:143-149`), which is the PRD’s “inserted after” rule, and add a regression test for a report inserted before synthesis and approved after it.
