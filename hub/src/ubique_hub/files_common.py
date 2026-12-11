"""Shared pieces of the file tools: their errors, the messages for text files sent a document format's
parameters, and argument helpers. The pipeline does not fill schema defaults, so handlers apply them
through these. Document formats themselves are in ubique_hub.documents (catalog.py has the table).
"""

import math
from collections.abc import Mapping
from typing import Any

from ubique_hub.documents.formats import UnsupportedFormat
from ubique_hub.errors import HubError, ToolInputError

__all__ = ["UnsupportedFormat"]


class FileToolError(HubError):
    """A file tool failure explained for Claude (a refused move, an edit that did not apply)."""


DOCUMENT_ARGUMENTS = (
    "read_file's sheet and range parameters are for Excel files and its options parameter for Excel and "
    "DOCX files, not for text files. For text files use offset and length."
)

EDIT_MODES = (
    "edit_block's range and content parameters are for Excel files, and no file type takes its options "
    "parameter. For a text file, use old_string and new_string."
)


def refuse_arguments(arguments: Mapping[str, Any], names: tuple[str, ...], error: HubError) -> None:
    """Raise error when any of names was sent."""
    if any(name in arguments for name in names):
        raise error


def whole_number(name: str, value: Any, *, minimum: int | None = None) -> int:
    """value as an int: JSON numbers may arrive as floats, but must be whole (and at least minimum)."""
    if isinstance(value, float) and not (math.isfinite(value) and value.is_integer()):
        raise ToolInputError(f"{name} must be a whole number, not {value}")
    number = int(value)
    if minimum is not None and number < minimum:
        raise ToolInputError(f"{name} must be at least {minimum}, not {number}")
    return number


def count_lines(text: str) -> int:
    """Lines as an editor counts them: a last line without a newline still counts."""
    return text.count("\n") + (1 if text and not text.endswith("\n") else 0)
