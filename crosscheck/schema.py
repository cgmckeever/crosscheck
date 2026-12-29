"""Reading and checking agent-supplied JSON files."""

import json
from pathlib import Path

from .errors import CrossCheckError


def load_json_object(path: str) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        raise CrossCheckError(f"cannot read {path}: {exc.strerror or exc}") from None
    except (ValueError, RecursionError) as exc:
        raise CrossCheckError(f"{path} is not valid UTF-8 JSON: {exc}") from None
    if not isinstance(data, dict):
        raise CrossCheckError(f"{path} must contain a JSON object")
    return data


def text(obj: dict, key: str, where: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip():
        raise CrossCheckError(f"{where}: `{key}` must be a non-empty string")
    return value


def string(obj: dict, key: str, where: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str):
        raise CrossCheckError(f"{where}: `{key}` must be a string")
    return value


def integer(obj: dict, key: str, where: str, *, minimum: int) -> int:
    value = obj.get(key)
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise CrossCheckError(f"{where}: `{key}` must be an integer of at least {minimum}")
    return value


def choice(obj: dict, key: str, allowed: tuple[str, ...], where: str) -> str:
    value = obj.get(key)
    if value not in allowed:
        raise CrossCheckError(f"{where}: `{key}` must be one of {', '.join(allowed)}")
    return value


def strings(obj: dict, key: str, where: str) -> list[str]:
    value = obj.get(key)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise CrossCheckError(f"{where}: `{key}` must be a list of strings")
    return value


def objects(obj: dict, key: str, where: str) -> list[dict]:
    value = obj.get(key)
    if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
        raise CrossCheckError(f"{where}: `{key}` must be a list of objects")
    return value
