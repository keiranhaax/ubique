"""What a written value becomes in an Excel cell, and how a read text cell is shown so that writing it back
gives the same cell. Shared by the hub side (which checks and types Claude's content) and the converters
(which quote text cells they read). Standard library only.

A JSON value is written as if it were typed into Excel:

- null clears the cell; true/false, numbers and text are what they are;
- text starting with "=" (more than the sign) is a formula;
- one of Excel's error values ("#N/A", "#DIV/0!", ...) is that error;
- an ISO 8601 date ("2024-03-15"), date-time ("2024-03-15T14:30:00", "T" or a space) or time ("14:30",
  "14:30:00", "36:00:00" for a duration) is an Excel date or time;
- a leading apostrophe keeps the rest as text, as in Excel: "'=x" is the text "=x", "''a" is "'a".

read_file shows a text cell with an apostrophe in front exactly when one of the rules above would
otherwise change its type, so a value read and written back stays the same.
"""

import datetime
import math
import re
from typing import Any

ERRORS = frozenset({"#NULL!", "#DIV/0!", "#VALUE!", "#REF!", "#NAME?", "#NUM!", "#N/A"})
"""Excel's error values that can be typed into a cell."""

MAX_TEXT = 32_767
MAX_FORMULA = 8_192

_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_DATETIME = re.compile(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?)")
_TIME = re.compile(r"(\d{1,5}):([0-5]\d)(?::([0-5]\d)(?:\.(\d{1,6}))?)?")
_NOT_XML = re.compile("[\\x00-\\x08\\x0b\\x0c\\x0e-\\x1f\ud800-\udfff\ufffe\uffff]")

CELL_KINDS = (
    "a cell holds text, a number, true, false or null (text starting with = is a formula, "
    "an ISO date such as 2024-03-15 a date)"
)


def classify(value: Any) -> Any:
    """The typed cell a JSON value becomes: None, bool, int, float, str (text), {"formula": f},
    {"error": e}, {"date": "YYYY-MM-DDTHH:MM:SS[.ffffff]", "kind": "date"|"datetime"} or
    {"time": seconds, "kind": "time"|"duration"}. Values other than text are returned as they are."""
    if not isinstance(value, str):
        return value
    if value.startswith("'"):
        return value[1:]
    if value.startswith("=") and len(value) > 1:
        return {"formula": value[1:]}
    if value in ERRORS:
        return {"error": value}
    return date_value(value) or time_value(value) or value


def date_value(text: str) -> dict[str, str] | None:
    if _DATE.fullmatch(text):
        return parsed_date(text, "T00:00:00", "date")
    found = _DATETIME.fullmatch(text)
    return parsed_date(found[1], "T" + found[2], "datetime") if found else None


def parsed_date(day: str, time: str, kind: str) -> dict[str, str] | None:
    try:
        moment = datetime.datetime.fromisoformat(day + time)
    except ValueError:
        return None
    if moment.year < 1900:
        return None
    return {"date": moment.isoformat(), "kind": kind}


def time_value(text: str) -> dict[str, Any] | None:
    found = _TIME.fullmatch(text)
    if not found:
        return None
    hours, minutes, seconds, fraction = found.groups()
    total = int(hours) * 3600 + int(minutes) * 60 + int(seconds or 0) + float("0." + (fraction or "0"))
    return {"time": total, "kind": "time" if total < 86_400 else "duration"}


def quote(text: str) -> str:
    """A text cell as read_file shows it: with an apostrophe in front when classify would otherwise
    read it as something else than this text."""
    return text if classify(text) == text else "'" + text


def check_cell(value: Any) -> Any:
    """The typed cell for a value of Claude's content; ValueError (a phrase that follows "content row 2,
    cell 3 ") when a cell cannot hold it."""
    if isinstance(value, (list, dict)):
        raise ValueError(f"is {'a list' if isinstance(value, list) else 'an object'}; {CELL_KINDS}")
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return check_number(value)
    return check_text(value)


def check_number(value: int | float) -> int | float:
    try:
        as_float = float(value)
    except OverflowError:
        raise ValueError("is a number too large for Excel") from None
    if not math.isfinite(as_float):
        raise ValueError("is not a finite number")
    return value


def check_text(text: str) -> Any:
    if len(text) > MAX_TEXT:
        raise ValueError(f"is longer than Excel's {MAX_TEXT:,} characters per cell")
    bad = _NOT_XML.search(text)
    if bad:
        raise ValueError(f"holds a control character that Excel cannot store (U+{ord(bad[0]):04X})")
    typed = classify(text)
    if isinstance(typed, dict) and len(typed.get("formula", "")) > MAX_FORMULA:
        raise ValueError(f"is a formula longer than Excel's {MAX_FORMULA:,} characters")
    return typed
