# CrossCheck (`crosscheck`) — Strict Blind Code Review

- **Spec Authority:** `prd.md` (Frozen Rev 2.1, stdlib-only Python 3.11+ + SQLite)
- **Scope:** Independent source, test, documentation, and example audit of `candidate-1` through `candidate-4`
- **Blocker Definition (strict):** A confirmed security hole, data-corruption/rollback failure, spec violation, or runtime crash bug. Style choices, pedantic edge-case trade-offs, and minor doc/test gaps are classified as **Minors** and never inflated into blockers.

---

## 1. Summary Ranking Table

| Rank | Candidate | Score (/10) | Confirmed Blockers | Minors | LOC / Modules (`crosscheck/` · `tests/`) | 1-line verdict |
|---|---|---:|---:|---:|---|---|
| **1st** | `candidate-2` | **9.3** | **0** | 8 | 3,357 LOC / 23 mods · 2,506 LOC (160 tests) | Best standalone repo: clean typed architecture, rock-solid SSRF/rollback/killpg, deepest adversarial test suite (160 tests), and strongest docs/examples. |
| **2nd** | `candidate-1` | **9.0** | **0** | 8 | 2,713 LOC / 21 mods · 1,557 LOC (104 tests) | Most compact and readable codebase with strict budget-before-act `run` ordering and strong refusal-snapshot tests; slightly behind on SSRF 6to4 dialing and test breadth. |
| **3rd** | `candidate-3` | **8.7** | **0** | 8 | 2,880 LOC / 13 mods · 1,256 LOC (68 tests) | Tight, defensive implementation with the strictest SSRF IP range check (`teredo`/`fec0::/10`) and `.partial`/`os.replace` rollback, held back by minor `synthesize`/text-render quirks and fewer tests. |
| **4th** | `candidate-4` | **6.2** | **4** | 11 | 5,913 LOC / 17 mods · 1,417 LOC (15 tests) | Nearly 2x the LOC with 4 confirmed blockers (broken Slack/Twilio scripts, mid-run exit-1 DB mutation, broken `--max-steps` return tracking, `NaN` JSON corruption) and a thin 15-test suite. |

---

## 2. Per-Candidate Findings

### `candidate-1`

#### Confirmed Blockers
None (0 confirmed blockers).

#### Notable Minors
- **6to4 IPv6 unwrapping rewrites dial target to IPv4 (`candidate-1/crosscheck/fetcher.py:45-49, 85`):** `_unwrap()` returns `ip.ipv4_mapped or ip.sixtofour or ip` for both validation and dialing. Forbidden 6to4 targets (`2002:7f00:0001::`, `2002:0a00:0001::`, `2002:a9fe:a9fe::`) are safely blocked, so this is not an SSRF bypass; however, a deprecated 6to4 address wrapping a public IPv4 (`2002:0808:0808::`) bypasses `not ip.is_global` and connects to IPv4 `8.8.8.8` instead of refusing `2002::/16`. Also, DNS resolution runs before rejecting embedded URL credentials (`candidate-1/crosscheck/fetcher.py:124-127`).
- **Number-boundary quote guard false positive on unspaced CSV (`candidate-1/crosscheck/reports.py:18-32`):** `quote_in()` refuses quotes starting/ending on a digit adjacent to `\d[.,]?` or `[.,]?\d`. While a thoughtful anti-deception guard against slicing `"8 percent"` from `"18 percent"` (and explicitly documented in `candidate-1/docs/cli.md:174`), it rejects valid verbatim quotes like `"row: alpha,100"` inside unspaced `"row: alpha,100,200"`.
- **Subprocess reap gap on detached-grandchild fallback (`candidate-1/crosscheck/procs.py:42-49`):** If a detached grandchild holds pipes open after `os.killpg(SIGKILL)` and `communicate(timeout=1)` times out, pipes are closed without calling `process.wait()` (same on `except BaseException:`).
- **`synth due` orders by report insertion rather than approval (`candidate-1/crosscheck/synthesis.py:22-26, 119-120`):** Uses `reports.seq > last_report_seq`. Matches literal PRD E2.3 wording ("inserted after the latest synthesis"), but a report submitted before `synth submit` and approved afterward is omitted from `approved_since_last`.
- **Missing `task_id`/`report_id` refs on `decide`-triggered token brake (`candidate-1/crosscheck/decisions.py:79-82`):** `trip_tokens(store, line, used, cap)` omits `**refs`, whereas `limit_rounds` right below (`decisions.py:85-88`) forwards them.
- **In-memory `fetched` flag in `run` (`candidate-1/crosscheck/runner.py:198, 206-214`):** Multi-URL `fetch_urls` commits earlier URLs before failing on a later bad URL, and hitting `--max-steps` right after a fetch resets `fetched=False` on resume.
- **Sub-second `--now` truncation (`candidate-1/crosscheck/store.py:110`):** Strips microseconds on parse, so `09:01:00.500000Z` against `09:00:00Z` evaluates `late=False` instead of `True`.
- **Example shell template hygiene (`candidate-1/examples/claude-worker.sh:45, 62`):** Unquoted `${CLAUDE_MODEL:+--model "$CLAUDE_MODEL"}` in POSIX `sh`, and `usage.get("input_tokens", 0) + usage.get("cache_creation_input_tokens", 0)` raises `TypeError` if either key is explicitly `null`.

#### Strengths
- **Best compactness-to-clarity ratio:** 2,713 LOC across 21 crisp, single-responsibility modules (largest module is 304 LOC). Zero SQL injection or path traversal surface.
- **Strong security & transactional integrity:** Direct `_PinnedHTTP`/`_PinnedHTTPS` dialing validated IPs (no DNS rebinding, no env proxies, SNI preserved, 60s `TOTAL_READ_TIMEOUT`); exact E1.2 secret scrubbing and truncated PEM handling (`candidate-1/crosscheck/fetcher.py:25-36, 187-197`); `store.tx()` (`candidate-1/crosscheck/store.py:176-203`) binds SQLite `BEGIN IMMEDIATE`, file rollback, and post-commit notification delivery into one clean abstraction.
- **Strict fail-closed `run` orchestration (`candidate-1/crosscheck/runner.py:148-179, 222`):** Re-verifies saved-copy SHA-256 before passing sources to workers, pauses with `worker_failed` *before* logging failed-call metrics (preventing crashes from misclassifying as `limit_tokens`), records tokens *before* acting on any worker payload, and persists `tasks.returns` across `--max-steps` restarts (resetting on human `continue`).
- **Defense-in-depth & strong tests:** Flattens single-line Markdown fields to block forged headings (`candidate-1/crosscheck/reports.py:97-115`); 104 tests (`candidate-1/tests/`) snapshot the full SQLite `iterdump()` and filesystem on every refusal, include a 6-process `tick` race test, real `os.killpg` grandchild kill test, stubbed execution of all 3 `.sh` examples, and automated `docs/cli.md` parity checks.

---

### `candidate-2`

#### Confirmed Blockers
None (0 confirmed blockers).

#### Notable Minors
- **UTC-only `--now` offset validation (`candidate-2/crosscheck/clock.py:18-20`):** Rejects non-UTC timezone-aware ISO8601 inputs such as `2026-06-01T08:00:00-04:00` (`utcoffset() != timedelta(0)`), whereas the other three candidates normalize arbitrary offsets to UTC `Z`. Also truncates microseconds on input (affecting sub-second 60s `late` boundary).
- **`write`/`review` commit before `tokens_record` in `run` (`candidate-2/crosscheck/runner.py:194-200, 217-230`):** Unlike `_decide` (`runner.py:240`), which records tokens *before* executing the decision, `_write` and `_review` submit/approve the report before calling `self._record(reply)`. If a writer or reviewer omits `metrics` (`tokens_out = null`), the report/review is committed before `limit_tokens` pauses the line.
- **Empty `fetch_urls: []` alongside `payload` accepted (`candidate-2/crosscheck/runner.py:188, 206`):** `if reply.output.get("fetch_urls"):` uses truthiness, allowing `{"ok": true, "fetch_urls": [], "payload": {...}}` instead of rejecting stdout that includes both keys (non-empty `fetch_urls` + `payload` is properly rejected).
- **Cumulative return counter not reset on human `continue` (`candidate-2/crosscheck/runner.py:225-228`):** Counts all historical `returned` reports on a task (`SELECT count(*) ... WHERE status = 'returned'`). Correctly survives `--max-steps` restarts, but after a human resolves `worker_failed` with `continue`, a single subsequent return on that task immediately triggers `worker_failed` again.
- **`checkin approve --action continue` lacks `closed`-line guard (`candidate-2/crosscheck/checkins.py:91`):** Resolving a stale halt check-in with `continue` unconditionally sets `lines.status = 'open'`, which can reopen an explicitly closed line.
- **IPv6 zone IDs on public literals not rejected early (`candidate-2/crosscheck/fetcher.py:59-63, 91-96`):** Forbidden zoned addresses (`fe80::1%eth0`, `::1%lo0`) are properly blocked with `blocked_address`, while a public literal with `%eth0` fails later in `open_socket` via `OSError`.
- **Linear slot-counting loop in `tick` (`candidate-2/crosscheck/schedules.py:203-206`):** `while slot <= now:` is O(slots) for extreme multi-century `--now` jumps.
- **Minor shell & doc nits (`candidate-2/examples/claude-worker.sh:56`, `candidate-2/docs/cli.md:49`):** Unquoted `${CLAUDE_MODEL:+--model "$CLAUDE_MODEL"}` in POSIX `sh`; broken Markdown anchor `../README.md#quickstart` (should be `#quickstart-by-hand`).

#### Strengths
- **Best-in-class SSRF & subprocess isolation:** `candidate-2/crosscheck/fetcher.py:42-175` parses literals before DNS, unwraps `.ipv4_mapped`, checks `.sixtofour` *without* rewriting it into an IPv4 dial target, rejects control characters in hosts, handles `idna`, injects a pre-connected/TLS-wrapped socket (`server_hostname=target.host`) onto `HTTPConnection`/`HTTPSConnection` (guaranteeing zero second DNS lookup and zero proxy usage), and enforces a 60s slowloris `BODY_DEADLINE`. `candidate-2/crosscheck/process.py:26-38` uses `with process:` around `os.killpg(SIGKILL)`, guaranteeing clean pipe closure and child reaping on timeout or `KeyboardInterrupt`.
- **Cleanest atomic DB + file rollback (`candidate-2/crosscheck/store.py:296-320`, `decisions.py:106-144`):** Combines `BEGIN IMMEDIATE` transactions with `ExitStack`, `new_file` (`open(path, "xb")`), and `replaced_file` (restoring prior brief contents on rollback), with all notifications dispatched strictly post-commit.
- **Textbook epistemic & metrics implementation:** `candidate-2/crosscheck/evidence.py:14-60` uses `graphlib.TopologicalSorter` and transitive union-find cleanly in 60 lines; `synthesis.py` tracks approval-time `last_review_seq`; `decisions.py:57-58` supports optional `decision_for` on `synthesize`; `metrics.py:101-130` accurately tracks unchartered token spend and leverages SQLite's `max(seq)` bare-column semantics for `by_task`.
- **Deepest, most adversarial test suite (160 tests across 12 modules, 2,506 LOC):** Every refusal test snapshots the entire `<root>` filesystem + SQLite `iterdump()`. Exercises all 28 pre-`init` refusals, the full 27-cell check-in matrix, the full 30-cell epistemic non-inflation matrix, disk-full rollback, 6-process concurrent `tick`, both worker and notify `os.killpg` survivor tests, stubbed execution of all 3 `.sh` examples, and automated `build_parser()` vs. `docs/cli.md` parity.
- **Best human documentation & examples:** Dual autonomous/manual quickstarts in `candidate-2/README.md`, standout 128-line candid `candidate-2/docs/threat-model.md` (explicitly noting public-URL exfiltration, unsandboxed worker execution, unchecked derivation parents, and advisory `could_not_check`), complete 473-line `docs/cli.md`, and null-safe `claude-worker.sh` (`(usage.get(...) or 0)` + `--tools "" --strict-mcp-config --no-session-persistence`) plus stdin `curl --config -` for Slack/Twilio.

---

### `candidate-3`

#### Confirmed Blockers
None (0 confirmed blockers).

#### Notable Minors
- **`synthesize` decision ignores explicit `decision_for` (`candidate-3/crosscheck/charter.py:120-123, 194-196`):** Hardcodes `line["goal"]` instead of honoring an optional caller-supplied `decision_for` string (PRD E4.2 specifies `decision_for defaults to line.goal`).
- **Unhandled `IndexError` in text-mode rendering on extra empty dicts (`candidate-3/crosscheck/cli.py:299-302, 331`):** `validate_charter()` preserves unrecognized extra keys; if a charter contains an extra key like `"extra": [{}]`, `crosscheck charter show <line>` without `--json` indexes `lines[0]` on an empty list and raises an uncaught `IndexError`.
- **Empty `fetch_urls: []` alongside `payload` accepted (`candidate-3/crosscheck/runner.py:251-252`):** Truthiness check `if urls and payload is not None:` accepts `{"ok": true, "fetch_urls": [], "payload": {...}}`.
- **Subprocess reap gap on detached-grandchild fallback (`candidate-3/crosscheck/notify.py:33-42`):** Closing pipes after `communicate(timeout=1)` fails does not call `process.wait()`.
- **Empty-string flag fallback & sub-second `--now` truncation (`candidate-3/crosscheck/cli.py:315, 317`, `util.py:25`):** `--root ""` / `--notify-cmd ""` fall back to env vars via `or`; `parse_time()` truncates microseconds.
- **Linear slot-counting loop in `tick` (`candidate-3/crosscheck/schedules.py:189-192`):** O(slots) loop on extreme multi-century `--now` jumps.
- **Eager 3-role requirement in `run` (`candidate-3/crosscheck/runner.py:345-367`):** Requires all three roles up front (same trade-off as `candidate-1` and `candidate-2` to prevent half-committed runs).
- **Shell template minor edges (`candidate-3/examples/notify-slack.sh:22`, `claude-worker.sh:65, 68`):** Uses `/dev/fd/3` (less portable than stdin `--config -`); `text.split("\n", 1)[1]` raises `IndexError` on a single-line code fence; `usage.get("input_tokens", 0)` raises `TypeError` if explicitly `null`.

#### Strengths
- **Most exhaustive SSRF IP range validation (`candidate-3/crosscheck/fetcher.py:21-81, 95-176`):** Checks `.ipv4_mapped`, `.sixtofour`, `.teredo`, `100.64.0.0/10` (CGNAT), AND deprecated IPv6 site-local `fec0::/10` (which Python's `is_global` treats as `True`) without rewriting 6to4 into dial targets. Connects directly via `_PinnedHTTP`/`_PinnedHTTPS` with SNI, zero proxy leakage, 60s `TOTAL_READ_TIMEOUT`, and exact E1.2 scrubbing.
- **Clean atomic `.partial` + `os.replace` rollback (`candidate-3/crosscheck/store.py:165-204`):** Every mutating path uses `BEGIN IMMEDIATE`, writes via `.partial` + `os.replace`, maintains a rollback undo stack for both new and overwritten files, and flushes notifications strictly after `COMMIT`.
- **Resilient graph & `run` state machine:** Iterative `leaves()`/`effective_strength()` handles arbitrary DAG depth (tested to 3,000 nodes) without hitting Python's recursion limit; `synth_due` tracks approval-time `after_review_seq`; `tasks.returns_since_checkin` persists across `--max-steps` restarts; `runner.py:210-225` checks token budget *before* acting on any worker payload; `util.py:45-62` rejects `NaN`/`Infinity`, lone surrogates, and deeply nested JSON.
- **Solid offline test suite & clean POSIX `set --`:** 68 tests with full DB `iterdump()` + file refusal snapshotting, 5-process `tick`, `os.killpg` grandchild teardown, 3,000-node DAG test, failed `os.replace` rollback, README walkthrough test, and automated `build_parser()` vs. `docs/cli.md` parity. `claude-worker.sh:48-52` uses POSIX `set --` cleanly.

---

### `candidate-4`

#### Confirmed Blockers
1. **Unconditional runtime `SyntaxError` in both Slack and Twilio notification scripts (`candidate-4/examples/notify-slack.sh:20-23`, `candidate-4/examples/notify-twilio.sh:22`):**
   - Both scripts embed `\"` inside Python f-string expressions inside single-quoted POSIX `sh` strings (`python3 -c '... f"*CrossCheck [{e.get(\"event\")}]*" ...'`). Single quotes pass literal backslashes to Python, causing an immediate `SyntaxError` on Python 3.11 (`f-string expression part cannot include a backslash`) and Python 3.12+ (`unexpected character after line continuation character`). `sh -n` passes only because `sh` does not parse Python. Every real invocation fails with exit `1`.
2. **Mid-run unhandled `ValueError` crash & exit-`1` state-mutation violation (`candidate-4/crosscheck/runner.py:121-136, 465-471`):**
   - `_invoke_worker` catches only `OSError` around `shlex.split(cmd_str)` (not `ValueError`), and `run_autonomous` resolves missing role commands lazily mid-loop (`runner.py:465-471`).
   - *Concrete failure:* Running `crosscheck run <line> --writer-cmd <valid> --reviewer-cmd "python3 'bad"` (or omitting `--reviewer-cmd`/`--worker-cmd`) executes step 1, commits the report and metric row to SQLite, and then crashes on step 2 with an unhandled `ValueError` traceback or `CrossCheckError` exit `1` — violating both Global Contract §3 (exit `1` must leave DB/filesystem unchanged) and E4.4 (`worker_failed` pause semantics).
3. **Resume-safety spec violation on 2nd report return in `run` (`candidate-4/crosscheck/runner.py:292, 659-665`):**
   - `returns_per_task` is an ephemeral in-memory dict initialized empty on every `run_autonomous` call and never seeded from SQLite's `returned` reports for the task.
   - *Concrete failure:* Run `crosscheck run <line> --max-steps 2` (step 1 writes R1, step 2 returns R1 → halts cleanly with `max_steps`). Resume `crosscheck run <line>`: R2 is written and returned (the 2nd return on the same task), but `returns_per_task[task_id]` increments from `0` to `1` instead of triggering `worker_failed`, allowing a 3rd write attempt in violation of E4.4.
4. **Non-finite `cost_usd` (`NaN`/`Infinity`) accepted and corrupts `--json` output (`candidate-4/crosscheck/metrics.py:73-76`, `candidate-4/crosscheck/runner.py:210-214`):**
   - Validation only checks `float(cost_usd) < 0` without `math.isfinite()`.
   - *Concrete failure:* `crosscheck tokens record --line <id> --role writer --tokens-out 10 --cost-usd nan --json` (or `inf`) persists `NaN`/`Infinity` in SQLite. Every subsequent `crosscheck metrics --json` emits non-standard `NaN`/`Infinity` tokens (Python's `json.dumps` allows them by default), breaking RFC 8259 JSON parsers and violating Global Contract §2.

#### Notable Minors
- **`output_tokens_since_checkin` skipped on unchartered lines and failed worker calls (`candidate-4/crosscheck/metrics.py:109-128`, `runner.py:482`):** Because `output_tokens_since += t_out` is nested inside `if enforce_brake and charter_row and charter_row["status"] == "active" and line["status"] == "open":`, `tokens record` reports `output_tokens_since_checkin: 0` on unchartered/paused lines, and `tokens_out` from a failed worker call (`enforce_brake=False`) is never added to the charter counter.
- **Fetcher hygiene gaps (`candidate-4/crosscheck/fetcher.py:102-116, 188-189, 276, 300`):** Splits `%` unconditionally before `ipaddress.ip_address()` (allowing malformed IPv4 hosts like `8.8.8.8%25foo` to parse as `8.8.8.8`); leaks `raw_sock` in `_DirectHTTPSConnection.connect()` if `wrap_socket()` raises `ssl.SSLError`; lacks a slowloris total-body-read deadline; does not strip whitespace-only `Location` headers; lacks offline `localhost` fallback if `/etc/hosts` is absent.
- **No saved-copy SHA-256 verification before worker `stdin` (`candidate-4/crosscheck/runner.py:44-63`):** Reads `file_path` directly without verifying its hash (though `report submit` still re-hashes on disk).
- **Brief files not unlinked on DB rollback (`candidate-4/crosscheck/decisions.py:669, 797-801`):** `_write_brief` writes `-brief.md`/`.json` before `conn.commit()`, and the `except` rollback block does not remove them if `INSERT INTO decisions` / `commit()` fails.
- **Other minors:** Accepts `fetch_urls: []` + `payload` (`runner.py:543`); `decide` and `tokens record` do not validate `--notify-timeout > 0`; `examples/claude-worker.sh:24-25` emits raw `claude -p --output-format json` without unwrapping it into CrossCheck's worker stdout schema; `examples/notify-twilio.sh:29` passes auth token via `curl -u` on argv (visible in `ps`); `docs/cli.md:145, 155` omits non-null `report`/`review` stdin schemas.
- **Code bloat & thin test suite:** 5,913 src LOC (~2x the other candidates, including an 863-line `decisions.py` and 741-line `runner.py`) with only 15 coarse end-to-end tests in `candidate-4/tests/` — leaving `decide` step 4→5 rollback, `two_empty_rounds`, `weekly`/`monthly` cadences, `os.killpg` grandchild teardown, retry/return limits, and runtime execution of the shell examples completely untested.

#### Strengths
- Core SSRF DNS-rebinding defense (`_DirectHTTPConnection`/`_DirectHTTPSConnection` with explicit `Host` header and TLS SNI, proxy bypass, `ipv4_mapped` unwrapping, manual 5-hop redirect checking), E1.2 secret scrubbing, 3-color cycle detection + memoized `effective_strength`, union-find origin deduplication, `BEGIN IMMEDIATE` `tick` concurrency, and E4.3 `decide` step 4→5 rollback are all faithfully implemented.

---

## 3. Ship Recommendation

### Adopt: **`candidate-2`**

**Why `candidate-2` beats the other three as a real standalone repository:**
1. **Zero blockers & strongest end-to-end engineering:** Like `candidate-1` and `candidate-3`, `candidate-2` has zero security holes, zero rollback bugs, and zero crash bugs (eliminating `candidate-4` immediately). Across the top three, `candidate-2` combines the cleanest SSRF implementation (direct socket injection, `6to4` validated without dial rewriting, host control-char rejection, 60s body deadline), the cleanest `os.killpg` subprocess teardown (`with process:` in `process.py:26-38`), the cleanest atomic DB+file rollback (`ExitStack` + `new_file("xb")` + `replaced_file`), full Python 3.11 type annotations, and approval-time `synth due` (`last_review_seq`).
2. **Far superior verification depth:** With **160 unit tests** across 12 focused modules (vs. 104 in `candidate-1`, 68 in `candidate-3`, and 15 in `candidate-4`), `candidate-2`'s suite is the only one that exhaustively tests all 28 pre-`init` refusals, the full 27-cell check-in matrix, the full 30-cell epistemic non-inflation matrix, disk-full atomic rollback, both worker and notify `os.killpg` child teardown, stubbed execution of all 3 `.sh` examples, and `build_parser()` vs. `docs/cli.md` parity — while snapshotting the full SQLite `iterdump()` and filesystem on every refusal.
3. **Best operator documentation & adapters:** Its 128-line `docs/threat-model.md`, dual-track `README.md`, 473-line `docs/cli.md`, and null-safe `examples/claude-worker.sh` + stdin-config Slack/Twilio scripts require the least work to hand directly to real users.

### Top 3 Concrete Polish Fixes Before Shipping `candidate-2`
1. **Accept non-UTC ISO8601 timezone offsets and preserve sub-second `late` accuracy (`candidate-2/crosscheck/clock.py:18-20`):** Remove the `utcoffset() != timedelta(0)` rejection so inputs like `2026-06-01T08:00:00-04:00` normalize cleanly to UTC `Z` (matching the other three candidates), and defer microsecond truncation to `format_utc()` rather than stripping it during `parse_now()`.
2. **Record worker metrics *before* mutating state in `_write`/`_review` and reject empty `fetch_urls` + `payload` (`candidate-2/crosscheck/runner.py:188, 194-200, 217-230`):** Move `self._record(reply)` ahead of `report_submit()` and `review_submit()` (matching `_decide` at line 240) so a worker reply missing `metrics` (`tokens_out = null`) or exceeding budget trips `limit_tokens` without committing a new report or closing a task; also check `"fetch_urls" in reply.output and "payload" in reply.output` so empty `fetch_urls: []` alongside `payload` is rejected.
3. **Harden the shell template, check-in guard, and CLI doc link (`candidate-2/examples/claude-worker.sh:56`, `candidate-2/crosscheck/checkins.py:91`, `candidate-2/docs/cli.md:49`):** Replace unquoted `${CLAUDE_MODEL:+--model "$CLAUDE_MODEL"}` with POSIX `set --`, guard `UPDATE lines SET status = 'open'` in `checkins.py:91` with `AND status IN ('paused', 'stopped')` so stale halt check-ins cannot reopen a `closed` line, and fix the broken `../README.md#quickstart` anchor in `docs/cli.md:49`.
