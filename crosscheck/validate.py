"""Input validation shared by every command. All failures raise Refusal (exit 1)."""

import json
import math
import re
from datetime import date

MAX_INT = 2**63 - 1


class Refusal(Exception):
    """A validation or domain refusal: exit 1, nothing on stdout, no state change."""


def _no_constant(token):
    raise ValueError(f"{token} is not valid JSON")


def parse_json(text, what):
    """Parse strict JSON (no NaN/Infinity, no unencodable lone surrogates)."""
    try:
        value = json.loads(text, parse_constant=_no_constant)
        json.dumps(value, ensure_ascii=False).encode("utf-8")
    except (ValueError, RecursionError) as e:
        raise Refusal(f"{what} is not valid JSON: {e}") from None
    return value


def load_json_file(path):
    try:
        with open(path, encoding="utf-8-sig") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError) as e:
        raise Refusal(f"cannot read {path}: {e}") from None
    return parse_json(text, str(path))


def as_object(value, what):
    if not isinstance(value, dict):
        raise Refusal(f"{what} must be a JSON object")
    return value


def text(value, what):
    if not isinstance(value, str) or not value.strip():
        raise Refusal(f"{what} must be a non-empty string")
    return value


def optional_text(value, what):
    return None if value is None else text(value, what)


def any_text(value, what):
    if not isinstance(value, str):
        raise Refusal(f"{what} must be a string")
    return value


def boolean(value, what):
    if not isinstance(value, bool):
        raise Refusal(f"{what} must be true or false")
    return value


def integer(value, what, minimum=0):
    if isinstance(value, bool) or not isinstance(value, int):
        raise Refusal(f"{what} must be an integer")
    if not minimum <= value <= MAX_INT:
        raise Refusal(f"{what} must be >= {minimum} (and fit in 64 bits)")
    return value


def cost(value, what):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise Refusal(f"{what} must be a number or null")
    value = float(value)
    if not math.isfinite(value) or value < 0:
        raise Refusal(f"{what} must be a finite number >= 0")
    return value


def seconds(value, what):
    if not math.isfinite(value) or value <= 0:
        raise Refusal(f"{what} must be a positive number of seconds")
    return value


def choice(value, allowed, what):
    if not isinstance(value, str) or value not in allowed:
        raise Refusal(f"{what} must be one of: {', '.join(allowed)}")
    return value


def items(value, what, non_empty=False):
    if not isinstance(value, list):
        raise Refusal(f"{what} must be a list")
    if non_empty and not value:
        raise Refusal(f"{what} must not be empty")
    return value


def text_list(value, what):
    return [any_text(v, f"{what}[{i}]") for i, v in enumerate(items(value, what))]


def unique(values, what):
    seen = set()
    for v in values:
        if v in seen:
            raise Refusal(f"duplicate {what}: {v}")
        seen.add(v)


def calendar_date(value, what):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        try:
            date.fromisoformat(value)
            return value
        except ValueError:
            pass
    raise Refusal(f"{what} must be a real YYYY-MM-DD date")


def identity(value):
    """Normalized form used to compare authors and reviewers."""
    return value.strip().lower()


def none_needed(next_task):
    return next_task.strip().lower() == "none needed"
