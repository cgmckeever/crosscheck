# CrossCheck

CrossCheck is a research runner that does not take an agent's word for anything. The tool itself
fetches and hash-locks every source, rejects any quote that is not verbatim, and keeps guesses
labelled as guesses.

## Install

Python 3.11 or newer. There are no dependencies and nothing to install:

```sh
python3 -m crosscheck --help
```

## Quickstart

```sh
python3 -m crosscheck init
python3 -m crosscheck line create --title "Solar" --goal "Verify Q3 solar growth"
python3 -m crosscheck task create --line LINE_ID --question "Did output rise?" \
  --decision-for "Capex plan" --author alice
python3 -m crosscheck fetch TASK_ID https://example.com/report.txt
python3 -m crosscheck report submit TASK_ID report.json
```

See [docs/threat-model.md](docs/threat-model.md) for what is enforced and what is not.
