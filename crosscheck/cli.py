"""Argument parsing, output and exit codes. Commands live in their own modules."""

import argparse
import json
import os
import sqlite3
import sys

from . import (
    charters, checkins, decisions, fetcher, lines, metrics, reports, reviews, runner, schedules,
    synthesis,
)
from .store import Store, parse_time
from .validate import Refusal

MODULES = [lines, fetcher, reports, reviews, checkins, synthesis, schedules, charters, decisions,
           runner, metrics]


class CLI:
    """Builds nested subcommands; --root/--json/--now work at every level."""

    def __init__(self):
        self.shared = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
        self.shared.add_argument("--root", help="data directory (or CROSSCHECK_ROOT;"
                                                " default ./.crosscheck)")
        self.shared.add_argument("--json", action="store_true",
                                 help="print one JSON object on success")
        self.shared.add_argument("--now", metavar="ISO8601",
                                 help="clock override with timezone (or CROSSCHECK_NOW)")
        self.parser = argparse.ArgumentParser(
            prog="crosscheck", parents=[self.shared], allow_abbrev=False,
            description="Self-driving, source-verified research runner.")
        self.top = self.parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
        self.groups = {}

    def command(self, path, handler, help, needs_db=True):
        *group, name = path.split()
        parent = self.top
        if group:
            if group[0] not in self.groups:
                p = self.top.add_parser(group[0], parents=[self.shared], allow_abbrev=False,
                                        help=f"{group[0]} commands")
                self.groups[group[0]] = p.add_subparsers(
                    dest="subcommand", required=True, metavar="SUBCOMMAND")
            parent = self.groups[group[0]]
        parser = parent.add_parser(name, parents=[self.shared], allow_abbrev=False,
                                   help=help, description=help)
        parser.set_defaults(handler=handler, needs_db=needs_db)
        return parser


def build_parser():
    cli = CLI()
    for module in MODULES:
        module.register(cli)
    return cli.parser


def human(value, indent=""):
    """Plain-text rendering used when --json is absent."""
    out = []
    for key, item in value.items():
        if isinstance(item, dict) and item:
            out += [f"{indent}{key}:", *human(item, indent + "  ")]
        elif isinstance(item, list) and any(isinstance(i, dict) for i in item):
            out.append(f"{indent}{key}:")
            for entry in item:
                first, *rest = human(entry, indent + "    ")
                out += [f"{indent}  - {first.lstrip()}", *rest]
        elif isinstance(item, (dict, list)):
            out.append(f"{indent}{key}: {json.dumps(item) if item else '(none)'}")
        else:
            shown = {None: "-", True: "yes", False: "no"}.get(item, item) \
                if item is None or isinstance(item, bool) else item
            out.append(f"{indent}{key}: {shown}")
    return out


def main(argv=None):
    args = build_parser().parse_args(argv)
    store = None
    try:
        now = getattr(args, "now", None)
        source = "--now"
        if now is None and os.environ.get("CROSSCHECK_NOW"):
            now, source = os.environ["CROSSCHECK_NOW"], "CROSSCHECK_NOW"
        root = getattr(args, "root", None) or os.environ.get("CROSSCHECK_ROOT") or ".crosscheck"
        store = Store(root, None if now is None else parse_time(now, source))
        if args.needs_db:
            store.open()
        result = args.handler(store, args)
    except Refusal as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    except (sqlite3.Error, OSError, ValueError, OverflowError) as e:
        print(f"error: {type(e).__name__}: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("error: interrupted", file=sys.stderr)
        return 130
    finally:
        if store is not None:
            store.close()
    if getattr(args, "json", False):
        print(json.dumps(result, allow_nan=False))
    else:
        sys.stdout.reconfigure(errors="backslashreplace")
        print("\n".join(human(result)))
    return 0
