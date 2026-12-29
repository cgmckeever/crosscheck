# CrossCheck

CrossCheck runs research for you and refuses to take any agent's word for it.

Most AI research tools hand you a confident summary. CrossCheck hands you a short brief in which
every sourced claim carries a word-for-word quote from a page that CrossCheck itself fetched and
hash-locked, every guess is still labelled a guess, and a second agent has checked what matters.

It is a single Python package with no dependencies, stores everything in one folder, and works
with any agent that can read JSON on stdin and write JSON on stdout.

## How to think about it

1. You open a **line of questions** with a goal.
2. A **task** asks one question and names the decision it serves.
3. CrossCheck **fetches** pages into saved copies. Agents never write those files.
4. A writer submits a **report**. Each finding is `sourced`, `derived` or `guess`. A quote that is
   not word for word in the saved copy is refused.
5. A different agent **reviews** it. Unsupported reports go back to the writer.
6. Approved reports can be rolled into a **synthesis**, where a guess stays a guess and copies of
   the same page count once.
7. When something needs you, a **check-in** opens.

A **charter** lets steps 2 to 6 run on their own. It is a one-page contract with follow-up rules
and hard limits on rounds, open questions and output tokens. Nothing runs until you approve it.

## Install

You need Python 3.11 or newer. There is nothing to install: run it from this folder.

```sh
python3 -m crosscheck --help
```

If you prefer a `crosscheck` command, `pip install .` adds one.

## Try a full run offline

This uses a [mock worker](examples/mock_worker.py) instead of a real model, a
[sample page](examples/sample-source.txt) and an [example charter](examples/charter.json).
Serve the page in a second terminal:

```sh
python3 -m http.server 8765 --bind 127.0.0.1 --directory examples
```

Then, in this folder:

```sh
python3 -m crosscheck init
python3 -m crosscheck line create --title "Battery" --goal "Did pack capacity rise in 2026?"
```

Copy the `line_id` it prints:

```sh
LINE=line_...
python3 -m crosscheck charter set "$LINE" examples/charter.json
python3 -m crosscheck charter approve "$LINE"
python3 -m crosscheck run "$LINE" --allow-loopback \
  --worker-cmd "python3 examples/mock_worker.py http://127.0.0.1:8765/sample-source.txt" \
  --notify-cmd "python3 examples/mock_notify.py"
```

The run ends with `stop_reason: finished` and a `report_path`. Open that file to read the brief.

`--allow-loopback` exists for local tests like this one. Leave it off for real research.

## Do it by hand

You can drive every step yourself, which is a good way to learn the pieces:

```sh
python3 -m crosscheck line create --title "Battery by hand" --goal "Did pack capacity rise in 2026?"
python3 -m crosscheck task create --line "$LINE" --question "Did capacity rise?" \
  --decision-for "Hardware roadmap" --author alice
python3 -m crosscheck fetch "$TASK" http://127.0.0.1:8765/sample-source.txt --allow-loopback
python3 -m crosscheck report submit "$TASK" report.json
python3 -m crosscheck review submit "$TASK" review.json --reviewer bob
python3 -m crosscheck checkin list --status open
```

Set `LINE` and `TASK` to the IDs that the first two commands print. The formats of `report.json`
and `review.json` are in the [CLI reference](docs/cli.md#report-json).

## Ask on a schedule

```sh
python3 -m crosscheck schedule create --line "$LINE" --question "Did the price change?" \
  --decision-for "Repricing" --cadence daily --at 09:00
python3 -m crosscheck schedule approve "$SCHEDULE"
```

There is no background service. Let cron call `tick` as often as you like:

```cron
*/5 * * * * cd /path/to/crosscheck && python3 -m crosscheck --root /path/to/data tick
```

Overlapping ticks are safe, and missed slots collapse into one late task. All times are UTC.
To see what a schedule will do, give `tick` a pretend clock in a scratch data folder:

```sh
python3 -m crosscheck tick --now 2026-12-05T09:00:00Z
```

If three scheduled reports in a row wait for your decision, the schedule pauses itself.

## Connect real agents and alerts

These are templates that go online, so read them first:

- [examples/claude-worker.sh](examples/claude-worker.sh): Claude CLI as writer, reviewer or planner
- [examples/notify-slack.sh](examples/notify-slack.sh): alerts to a Slack webhook
- [examples/notify-twilio.sh](examples/notify-twilio.sh): alerts by text message

For any other agent, follow the [worker protocol](docs/cli.md#worker-protocol). Use a different
model for `--reviewer-cmd` than for `--writer-cmd` if you can: two copies of one model tend to
share blind spots.

## Read next

- [CLI reference](docs/cli.md): every command, JSON format and exit code
- [Threat model](docs/threat-model.md): what is enforced, and what still rests on judgment

## Tests

```sh
python3 -m unittest discover -s tests
```

They run offline against a local server on `127.0.0.1`.
