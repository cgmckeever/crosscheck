import argparse
import re
import unittest

from crosscheck.cli import build_parser

from helpers import REPO


def leaves(parser, path=""):
    subs = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if not subs:
        yield path.strip(), parser
    for sub in subs:
        for name, child in sub.choices.items():
            yield from leaves(child, f"{path} {name}")


class DocsTest(unittest.TestCase):
    def test_cli_reference_covers_every_command_and_option(self):
        text = (REPO / "docs" / "cli.md").read_text()
        for path, parser in leaves(build_parser()):
            self.assertRegex(text, rf"`{path}[ `]")
            for action in parser._actions:
                for option in action.option_strings:
                    if option not in ("-h", "--help"):
                        self.assertIn(option, text, path)

    def test_relative_links_resolve(self):
        for doc in (REPO / "README.md", *(REPO / "docs").glob("*.md")):
            for target in re.findall(r"\]\(([^)#]+)[^)]*\)", doc.read_text()):
                self.assertTrue((doc.parent / target).exists(), f"{doc.name}: {target}")
