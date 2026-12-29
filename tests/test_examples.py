"""The examples and docs: they run, parse and cover every command."""

import argparse
import json
import os
import shlex
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

from _support import CliTestCase, FixtureServer
from crosscheck.cli import build_parser

REPO = Path(__file__).resolve().parent.parent
EXAMPLES = REPO / "examples"


def commands(parser, prefix=""):
    """Yield (name, parser) for every runnable command."""
    groups = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if not groups:
        yield prefix.strip(), parser
    for group in groups:
        for name, child in group.choices.items():
            yield from commands(child, f"{prefix} {name}")


class ExampleTests(CliTestCase):
    def test_mock_worker_and_notifier_finish_the_example_charter(self):
        server = FixtureServer(
            {"/sample-source.txt": (200, {}, (EXAMPLES / "sample-source.txt").read_bytes())})
        self.addCleanup(server.close)
        log = self.temp / "events.jsonl"
        self.ok("init")
        for url, mark in ((f"{server.base}/sample-source.txt", "sourced"), ("", "guess")):
            with self.subTest(mark=mark), mock.patch.dict(
                    os.environ, MOCK_SOURCE_URL=url, MOCK_NOTIFY_LOG=str(log)):
                line_id = self.ok("line", "create", "--title", "Solar", "--goal", "G")["line_id"]
                self.ok("charter", "set", line_id, EXAMPLES / "charter.json")
                self.ok("charter", "approve", line_id)
                result = self.ok(
                    "run", line_id, "--allow-loopback",
                    "--worker-cmd", shlex.join([sys.executable, str(EXAMPLES / "mock_worker.py")]),
                    "--notify-cmd", shlex.join([sys.executable, str(EXAMPLES / "mock_notify.py")]))
                self.assertEqual((result["stop_reason"], result["notifications_sent"]),
                                 ("finished", 2))
                brief = json.loads(Path(result["report_path"]).with_suffix(".json").read_text())
                self.assertEqual([f["mark"] for f in brief["findings"]], [mark])
        self.assertEqual(len(log.read_text().splitlines()), 4)

    def test_shell_templates_parse(self):
        for name in ("claude-worker.sh", "notify-slack.sh", "notify-twilio.sh"):
            with self.subTest(name=name):
                subprocess.run(["sh", "-n", EXAMPLES / name], check=True)

    def stub(self, name, body):
        """Put a fake program first on PATH, so that no template reaches the network."""
        directory = self.temp / "bin"
        directory.mkdir(exist_ok=True)
        path = directory / name
        path.write_text(f"#!/bin/sh\n{body}\n")
        path.chmod(0o755)
        return {**os.environ, "PATH": f"{directory}{os.pathsep}{os.environ['PATH']}"}

    def test_claude_template_translates_the_cli_result(self):
        answer = {"changed": True, "payload": {"question": "Q"}}
        result = self.write_json({
            "is_error": False, "result": f"```json\n{json.dumps(answer)}\n```",
            "total_cost_usd": 0.01, "usage": {"input_tokens": 5, "output_tokens": 7,
                                              "cache_read_input_tokens": 2}})
        env = self.stub("claude", f"cat > /dev/null; cat '{result}'")
        done = subprocess.run([EXAMPLES / "claude-worker.sh"], input="{}", env=env, text=True,
                              capture_output=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), {
            **answer, "ok": True, "metrics": {
                "tokens_in": 5, "tokens_out": 7, "tokens_cached": 2, "cost_usd": 0.01,
                "adapter": "claude-cli", "model": "default"}})

    def test_alert_templates_keep_secrets_out_of_the_arguments(self):
        event = {"event": "checkin_needed", "title": "<T> & 'q'", "summary": "S",
                 "recommended_action": "R", "reply_cmd": "crosscheck x"}
        args, config = self.temp / "args", self.temp / "config"
        env = self.stub("curl", f"printf '%s\\n' \"$@\" > '{args}'; cat > '{config}'") | {
            "SLACK_WEBHOOK_URL": "https://slack.invalid/SECRET", "TWILIO_ACCOUNT_SID": "AC1",
            "TWILIO_AUTH_TOKEN": "SECRET", "TWILIO_FROM": "+1", "TWILIO_TO": "+2"}
        for name, text in (("notify-slack.sh", "&lt;T&gt; &amp; 'q'"),
                           ("notify-twilio.sh", "Body=CrossCheck checkin_needed: <T> & 'q'. S")):
            with self.subTest(name=name):
                subprocess.run([EXAMPLES / name], input=json.dumps(event), text=True, env=env,
                               check=True, timeout=30)
                self.assertIn(text, args.read_text())
                self.assertNotIn("SECRET", args.read_text())
                self.assertIn("SECRET", config.read_text())


class DocsTests(unittest.TestCase):
    def test_reference_covers_every_command_and_option(self):
        reference = (REPO / "docs" / "cli.md").read_text(encoding="utf-8")
        for name, parser in commands(build_parser()):
            with self.subTest(command=name):
                self.assertTrue(f"`{name} " in reference or f"`{name}`" in reference)
                for action in parser._actions:
                    if action.option_strings and action.option_strings[0] != "-h":
                        option = action.option_strings[0]
                        self.assertTrue(option in reference, option)

    def test_readme_links_exist(self):
        readme = (REPO / "README.md").read_text(encoding="utf-8")
        for path in EXAMPLES.iterdir():
            if path.is_file():
                self.assertTrue(f"](examples/{path.name})" in readme, path.name)
        for path in ("docs/cli.md", "docs/threat-model.md"):
            self.assertTrue(f"]({path})" in readme, path)


if __name__ == "__main__":
    unittest.main()
