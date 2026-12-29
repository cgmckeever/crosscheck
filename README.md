# CrossCheck

CrossCheck is a research runner that does not take an agent's word for anything.
You ask a question, `crosscheck` fetches the sources itself and hash-locks them,
and a report is accepted only if every quote in it appears verbatim in a saved
copy. Each claim is marked as `sourced`, `derived` or `guess`.

You can work each step by hand, or give a line of questions a charter and let your
own agents run it. Either way the same checks apply, and the result is a short
brief with the quotes, sources and hashes behind it.

It is Python standard library plus SQLite, with no runtime dependencies.

## How it works

```text
ask -> fetch -> report -> review -> decide -+-> next question
                  ^          |              +-> fork, escalate or stop: a person decides
                  +-returned-+              +-> brief
```

Agents propose; `crosscheck` checks and records. An agent never writes a saved
source, approves its own report or raises its own limits.

## Concepts

- **Line:** one research thread with a goal. It holds tasks until it is closed.
- **Task:** one question, plus the decision its answer serves.
- **Source:** a saved copy of a URL, size-capped, scrubbed of secrets and locked
  by SHA-256. Only `crosscheck fetch` writes these.
- **Report:** an answer made of findings, checked mechanically on submission.
- **Review:** a second person or agent checks the findings and approves or returns
  the report.
- **Check-in:** an item waiting for a person, such as an approved report's
  proposed next task.
- **Synthesis:** a rollup of approved reports that cannot make a claim stronger
  than the findings behind it.
- **Schedule:** a question asked again daily, weekly or monthly. A person approves
  it before it runs.
- **Charter:** the contract for running a line without a person at each step: its
  scope, follow-up rules and hard limits. A person approves it first.
- **Round:** one approved report that a decision has acted on. Reports submitted as
  unchanged do not count.
- **Brief:** the closing document of a line, as Markdown and JSON.

## Install

Python 3.11 or newer is required. No install step is needed; from the repo root:

```sh
python3 -m crosscheck --help
```

`pip install .` also provides a `crosscheck` command.

## Quickstart: an autonomous run

This runs offline. The mock worker calls no model, and a local server stands in for
the web.

```sh
python3 -m http.server 8765 --bind 127.0.0.1 --directory examples &
export MOCK_SOURCE_URL=http://127.0.0.1:8765/sample-source.txt

python3 -m crosscheck init
python3 -m crosscheck line create --title "Solar Q3" --goal "Verify Q3 solar growth"
python3 -m crosscheck charter set LINE_ID examples/charter.json
python3 -m crosscheck charter approve LINE_ID
python3 -m crosscheck run LINE_ID --allow-loopback \
    --worker-cmd "python3 examples/mock_worker.py" \
    --notify-cmd "python3 examples/mock_notify.py"
kill %1
```

`run` prints `stop_reason: finished` and a `report_path`. Open that file to read the
brief. `--allow-loopback` is only for local trials like this one.

`run` stops whenever a person is needed. See what is waiting, answer it, and run
again to pick up where it stopped:

```sh
python3 -m crosscheck checkin list --status open
python3 -m crosscheck checkin approve CHECKIN_ID --action continue
python3 -m crosscheck metrics --line LINE_ID
```

### Connect your own agents

A worker is any program that reads one JSON request on stdin and prints one JSON
reply. Use different ones per role with `--writer-cmd`, `--reviewer-cmd` and
`--planner-cmd`. An alert command gets one JSON event on stdin. Both formats are in
[docs/cli.md](docs/cli.md#worker-protocol).

| Example | Purpose |
|---|---|
| [mock_worker.py](examples/mock_worker.py) | Offline worker for all three roles |
| [mock_notify.py](examples/mock_notify.py) | Offline alert receiver that writes to a file |
| [charter.json](examples/charter.json) | Sample charter |
| [sample-source.txt](examples/sample-source.txt) | Fictional page for the quickstart |
| [claude-worker.sh](examples/claude-worker.sh) | Claude CLI worker template |
| [notify-slack.sh](examples/notify-slack.sh) | Slack webhook template |
| [notify-twilio.sh](examples/notify-twilio.sh) | Twilio SMS template |

The last three use the network and your accounts. The tests run them only against
stand-ins for `claude` and `curl`, so try them yourself before relying on them. Real
models usually need more than the default 30 seconds: raise `--worker-timeout`.

## Quickstart: by hand

```sh
python3 -m crosscheck init
python3 -m crosscheck line create --title "Solar Q3" --goal "Verify Q3 solar growth"
python3 -m crosscheck task create --line LINE_ID \
    --question "Did solar output rise in Q3?" --decision-for "Capex plan" --author alice
python3 -m crosscheck fetch TASK_ID https://example.com/q3-report
```

`fetch` prints a `source_id` and a `file_path`. Read that file, then write
`report.json`, quoting from the saved text:

```json
{
  "question": "Did solar output rise in Q3?",
  "answer": "Yes, by 18 percent.",
  "findings": [
    {"id": "F1", "claim": "Output rose 18%", "mark": "sourced", "load_bearing": true,
     "source_id": "SOURCE_ID", "read_date": "2026-12-29",
     "quote": "Solar output rose by 18 percent in Q3 2026"},
    {"id": "F2", "claim": "Growth was positive", "mark": "derived", "load_bearing": false,
     "derived_from": ["F1"], "derivation": "18 is greater than 0"},
    {"id": "F3", "claim": "Q4 may also rise", "mark": "guess", "load_bearing": false}
  ],
  "confidence": "medium",
  "confidence_why": "One verified source",
  "not_found": ["A Q4 forecast"],
  "next_task": "none needed"
}
```

```sh
python3 -m crosscheck report submit TASK_ID report.json
python3 -m crosscheck task show TASK_ID
```

Quotes need at least 12 characters. Whitespace differences are ignored; any other
difference is refused. Saved copies are raw, so a quote from an HTML page must
include any markup that falls inside it. Fields the schema does not define are
dropped, not stored. A task takes a new report only after its last one is
returned.

Someone other than the author then reviews it. Every load-bearing finding needs a
check:

```json
{
  "checks": [{"finding_id": "F1", "verdict": "holds", "note": "Matches in context"}],
  "counter_search_note": "Looked for reports of a decline and found none",
  "overall_note": ""
}
```

```sh
python3 -m crosscheck review submit TASK_ID review.json --reviewer bob
python3 -m crosscheck checkin list --status open
python3 -m crosscheck checkin approve CHECKIN_ID --action approve --note "Proceed"
python3 -m crosscheck synth due LINE_ID
```

[docs/cli.md](docs/cli.md) describes every command, including the synthesis format.

## Recurring questions

```sh
python3 -m crosscheck schedule create --line LINE_ID \
    --question "Did the price change?" --decision-for "Reprice" --cadence daily --at 09:00
python3 -m crosscheck schedule approve SCHEDULE_ID
```

Times are UTC. A schedule does nothing until it is approved, and changing it
requires approval again.

CrossCheck has no daemon. `crosscheck tick` creates the tasks that are due and
exits, so run it from cron:

```cron
*/5 * * * * cd /path/to/crosscheck && python3 -m crosscheck --root /path/to/data tick
```

Overlapping ticks are safe: only one creates the task. If ticks were missed, the
next one creates a single task covering all the missed slots. Tick at least every
minute if `late` matters to you, because a task created more than 60 seconds after
its slot is marked late.

A schedule pauses itself after three reports in a row whose proposed next task
nobody has answered. Change the number with `--pause-after`. This does not apply to a
line with an active charter, where the planner decides what comes next. There, follow
`tick` with `crosscheck run LINE_ID` in cron. Do not let two runs of one line overlap.

To see what a schedule will do without waiting, set the clock with `--now`. Use a
throwaway data directory, since the tasks it creates are real:

```sh
python3 -m crosscheck --root /tmp/cc-trial tick --now 2026-12-01T09:00:00Z
```

## Behavior shared by all commands

| Flag | Environment | Meaning |
|---|---|---|
| `--root DIR` | `CROSSCHECK_ROOT` | Data directory, default `./.crosscheck` |
| `--now ISO8601` | `CROSSCHECK_NOW` | Clock override in UTC (`Z` or `+00:00`) |
| `--json` | | Print one JSON object on stdout |

These flags work before or after the subcommand. Exit code `0` is success, `1` is
a refusal and `2` is a usage error. Refusals print to stderr only and change
nothing. A run or decision that halts at a limit is a success: it exits `0` and says
why in `stop_reason`.

## Tests

```sh
python3 -m unittest discover -s tests
```

The tests are offline and use an HTTP server on `127.0.0.1`.

See [docs/threat-model.md](docs/threat-model.md) for what these checks do and do
not protect against.
