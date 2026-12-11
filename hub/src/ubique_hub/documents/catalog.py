"""The table of document formats the file tools dispatch to, and the lookups by path, media type and URL.

A file whose extension is not here is text and stays with the agent's text endpoints. Each format module
exports FORMAT (see formats.py); add a new one to FORMATS. Two formats claiming the same extension or
media type is an error at import.
"""

from urllib.parse import urlsplit

from ubique_hub.documents import docx, excel, images, pdf_read
from ubique_hub.documents.formats import Format, index_formats, media_type, suffix

XLS_NEVER = (
    "{tool} does not support .xls files ({path}). Ubique handles Excel workbooks as .xlsx and .xlsm and will not "
    "support the legacy .xls format. Convert the file to .xlsx first, for example by saving it as .xlsx in Excel "
    "or LibreOffice, or on the device with start_process: soffice --headless --convert-to xlsx FILE."
)

XLS = Format(
    kind=".xls",
    extensions=frozenset({".xls"}),
    media_types=frozenset({"application/vnd.ms-excel"}),
    refusals={"read": XLS_NEVER, "write": XLS_NEVER, "edit": XLS_NEVER},
)
"""Legacy Excel: refused for good by every tool that reads or changes it; get_file_info shows the file."""

FORMATS: tuple[Format, ...] = (images.FORMAT, pdf_read.FORMAT, excel.FORMAT, docx.FORMAT, XLS)

BY_EXTENSION = index_formats(FORMATS, lambda fmt: fmt.extensions)
BY_MEDIA_TYPE = index_formats(FORMATS, lambda fmt: fmt.media_types)


def for_path(path: str) -> Format | None:
    """The format a file name implies, or None for text."""
    return BY_EXTENSION.get(suffix(path))


def for_media_type(content_type: str) -> Format | None:
    """The format an HTTP Content-Type names, or None."""
    return BY_MEDIA_TYPE.get(media_type(content_type))


def for_url(url: str) -> Format | None:
    """The format the last segment of a URL's path implies (query and fragment ignored), or None."""
    return for_path(urlsplit(url).path)
