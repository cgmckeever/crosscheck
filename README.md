# CrossCheck

Most AI research tools give you a confident summary and ask you to trust it. CrossCheck is a
research runner that does not take any agent's word for anything.

You give it a goal, a one-page charter and hard limits. Agents write, review and plan. CrossCheck
fetches the sources itself, checks every quote against the saved copy, keeps guesses labelled as
guesses, and stops when a limit is reached or a person is needed. At the end you get a short brief
in which every sourced claim points to a saved, hash-locked file.

It is plain Python with SQLite: no dependencies, no background process, and no network access
except the pages you ask it to fetch.

## How to think about it

```text
line (one goal)
  └─ task (one question, and the decision it serves)
       ├─ sources   pages fetched by CrossCheck, scrubbed and hash-locked
       ├─ report    findings marked sourced, derived or guess
       └─ review    by somebody other than the author: approved or returned
```

- **Line:** one research thread. It stays open between questions.
- **Charter:** the rules you approve for a line: scope, follow-up rules and limits. Loosening it
  needs your approval again. Lowering a limit does not.
- **Check-in:** a question for you. Lines pause and wait at check-ins.
- **Synthesis:** a rollup of approved reports. It cannot turn a guess into a fact, and it counts
  copies of the same page as one source.
- **Schedule:** a recurring question, started by `crosscheck tick`.

An autonomous run repeats three steps, *write*, *review* and *decide*, and each is a command you
supply. Claude, Gemini, Codex or a shell script all work, because the contract is JSON in and JSON
out.

## Install

You need Python 3.11 or newer. Run it from the repository root, with nothing to install:

```sh
python3 -m crosscheck --help
```

If you prefer a `crosscheck` command on your PATH, `pip install .` provides one
(pip may need to download its build tool, setuptools).

## Quickstart: an autonomous run, fully offline

This uses a stub instead of a model, and a small web server on your own machine as "the internet".

```sh
# Terminal 1: serve the example source
python3 -m http.server 8765 --bind 127.0.0.1 --directory examples
```

```sh
# Terminal 2
python3 -m crosscheck init
python3 -m crosscheck line create --title "Batteries" --goal "Did 2026 packs gain capacity?"
LINE=line_...   # the line_id that was just printed

python3 -m crosscheck charter set "$LINE" examples/charter.json
python3 -m crosscheck charter approve "$LINE"

python3 -m crosscheck run "$LINE" --allow-loopback \
  --worker-cmd "python3 examples/mock_worker.py http://127.0.0.1:8765/sample-source.txt" \
  --notify-cmd "python3 examples/mock_notify.py /tmp/crosscheck-events.jsonl"
```

The run ends with `stop_reason: finished` and a `report_path`. Open that file to see the brief.
The events it sent are in `/tmp/crosscheck-events.jsonl`.
`--allow-loopback` is only for local tests like this one. Leave it off for real research.

## Quickstart: by hand

People can do every step too, and can mix with agents on the same line. The run above closed its
line, so create a new one first and set `LINE` to its ID.

```sh
python3 -m crosscheck task create --line "$LINE" --question "Did capacity rise?" \
  --decision-for "Which pack to buy" --author alice
python3 -m crosscheck fetch TASK_ID https://example.com/trials.txt
python3 -m crosscheck report submit TASK_ID report.json
python3 -m crosscheck review submit TASK_ID --reviewer bob review.json
python3 -m crosscheck checkin list --status open
```

The JSON formats are in [docs/cli.md](docs/cli.md#json-inputs).

## Recurring questions

There is no daemon. Create a schedule, approve it, and let cron call `tick`:

```sh
python3 -m crosscheck schedule create --line "$LINE" --question "Did the price move?" \
  --decision-for "Reprice" --cadence daily --at 09:00
python3 -m crosscheck schedule approve SCHEDULE_ID
```

```cron
*/5 * * * * cd /path/to/crosscheck && python3 -m crosscheck --root /path/to/data tick
```

All times are UTC. Calling `tick` too often, or twice at once, is harmless. If the machine was off,
missed slots become one late task. `tick` only creates tasks. Call `run` to have agents work on them.

To see what a schedule would do, use a scratch data directory and set the clock yourself:

```sh
python3 -m crosscheck --root /tmp/scratch tick --now 2026-12-01T09:00:00Z
```

## Real agents and alerts

| Example | What it does |
|---|---|
| [examples/mock_worker.py](examples/mock_worker.py) | Offline stub for all three roles |
| [examples/mock_notify.py](examples/mock_notify.py) | Offline receiver that logs events |
| [examples/claude-worker.sh](examples/claude-worker.sh) | Worker template for the Claude CLI |
| [examples/notify-slack.sh](examples/notify-slack.sh) | Slack webhook template |
| [examples/notify-twilio.sh](examples/notify-twilio.sh) | SMS template for Twilio |
| [examples/charter.json](examples/charter.json) | A small charter to copy |

The three `.sh` templates go online and use your accounts. Read them before you run them. A model
usually needs more than the default 30 seconds, so pass something like `--worker-timeout 300`.

## Documentation

- [docs/cli.md](docs/cli.md): every command, exit code, JSON format and adapter protocol
- [docs/threat-model.md](docs/threat-model.md): what is enforced, and what still needs judgment

## Tests

```sh
python3 -m unittest discover -s tests
```

The tests run offline and only talk to a server on `127.0.0.1`.
