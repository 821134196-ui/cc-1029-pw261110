"""Value typing, coercion and equality helpers shared by the validator."""

from __future__ import annotations

import json
import math
from typing import Any

TYPE_NAMES = ("integer", "number", "string", "boolean")


def coerce(value: Any, type_name: str) -> tuple[bool, Any, str | None]:
    """Coerce a raw value to a declared field type.

    ``None`` is always accepted and means "unset".  Booleans are not accepted
    as integers/numbers on purpose: in Python ``True == 1`` is true, which
    would quietly turn a misconfigured flag into a numeric setting.

    Returns ``(ok, coerced_value, error_message)``.  On failure the original
    value is returned unchanged so callers can still show what was supplied.
    """
    if value is None:
        return True, None, None

    if type_name == "integer":
        if isinstance(value, bool) or not isinstance(value, int):
            return False, value, f"expected integer, got {json_type(value)}"
        return True, int(value), None

    if type_name == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False, value, f"expected number, got {json_type(value)}"
        if isinstance(value, float) and not math.isfinite(value):
            return False, value, f"expected finite number, got {value!r}"
        return True, float(value), None

    if type_name == "boolean":
        if not isinstance(value, bool):
            return False, value, f"expected boolean, got {json_type(value)}"
        return True, value, None

    if type_name == "string":
        if not isinstance(value, str):
            return False, value, f"expected string, got {json_type(value)}"
        return True, value, None

    return False, value, f"unknown field type {type_name!r}"


def values_equal(left: Any, right: Any) -> bool:
    """Semantic equality that does not conflate booleans with numbers."""
    if left is None or right is None:
        return left is None and right is None
    left_is_bool = isinstance(left, bool)
    right_is_bool = isinstance(right, bool)
    if left_is_bool or right_is_bool:
        return left_is_bool and right_is_bool and left is right
    left_is_num = isinstance(left, (int, float))
    right_is_num = isinstance(right, (int, float))
    if left_is_num and right_is_num:
        return left == right
    return type(left) is type(right) and left == right


def json_type(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def show(value: Any) -> str:
    """Compact, JSON-ish rendering used in markdown and messages."""
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    return repr(value)


def is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)
