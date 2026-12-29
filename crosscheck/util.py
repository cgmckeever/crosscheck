"""Errors, clock handling and validators shared by every module."""

import datetime as dt
import json
import re
import secrets

MAX_INT = 10**15  # keeps every counter and sum safely inside SQLite's 64-bit integers


class Refusal(Exception):
    """A validation or domain refusal: exit 1, message on stderr, nothing changed."""


def new_id(prefix):
    return f"{prefix}_{secrets.token_hex(8)}"


def parse_time(text):
    try:
        value = dt.datetime.fromisoformat(text.strip())
    except ValueError:
        raise Refusal(f"invalid timestamp {text!r}: expected ISO 8601 such as 2026-12-01T09:00:00Z")
    if value.tzinfo is None:
        raise Refusal(f"timestamp {text!r} has no timezone: add Z or +00:00")
    return value.astimezone(dt.timezone.utc).replace(microsecond=0)


def iso(value):
    return value.strftime("%Y-%m-%dT%H:%M:%SZ") if value.year >= 1000 else value.isoformat()[:19] + "Z"


def squash(text):
    """Collapse whitespace runs: the only normalization quotes ever get."""
    return re.sub(r"\s+", " ", text).strip()


def norm_name(name):
    return name.strip().lower()


def wants_nothing_next(next_task):
    return next_task.strip().lower() == "none needed"


def _no_constant(name):
    raise ValueError(f"{name} is not valid JSON")


def parse_json_object(text, what):
    try:
        value = json.loads(text, parse_constant=_no_constant)
    except (ValueError, RecursionError) as exc:
        raise Refusal(f"{what} is not valid JSON: {exc}")
    return check_object(value, what)


def check_object(value, what):
    if not isinstance(value, dict):
        raise Refusal(f"{what} must be a JSON object")
    try:
        json.dumps(value, ensure_ascii=False).encode("utf-8")
    except (ValueError, RecursionError) as exc:
        raise Refusal(f"{what} contains text that cannot be stored: {exc}")
    return value


def load_json_file(path, what):
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except (OSError, ValueError) as exc:
        raise Refusal(f"cannot read {what} {path!r}: {exc}")
    return parse_json_object(text, what)


def need_str(obj, key, what, empty_ok=False):
    value = obj.get(key)
    if not isinstance(value, str):
        raise Refusal(f"{what}: {key!r} must be a string")
    if not empty_ok and not value.strip():
        raise Refusal(f"{what}: {key!r} must not be empty")
    return value


def need_bool(obj, key, what, default=None):
    value = obj.get(key, default)
    if not isinstance(value, bool):
        raise Refusal(f"{what}: {key!r} must be true or false")
    return value


def need_choice(obj, key, what, choices):
    value = obj.get(key)
    if not isinstance(value, str) or value not in choices:
        raise Refusal(f"{what}: {key!r} must be one of {', '.join(choices)}")
    return value


def need_list(obj, key, what, item_type, empty_ok=True):
    value = obj.get(key)
    if not isinstance(value, list) or not all(isinstance(item, item_type) for item in value):
        kind = "strings" if item_type is str else "objects"
        raise Refusal(f"{what}: {key!r} must be a list of {kind}")
    if not empty_ok and not value:
        raise Refusal(f"{what}: {key!r} must not be empty")
    return value


def is_count(value, minimum=0):
    return isinstance(value, int) and not isinstance(value, bool) and minimum <= value <= MAX_INT


def nonblank(value, flag):
    if value is None or not value.strip():
        raise Refusal(f"{flag} must not be empty")
    return value.strip()
