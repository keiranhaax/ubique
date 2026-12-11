"""write_file's content for a DOCX: lines to paragraphs, and the characters a DOCX cannot hold.

Pure Python, no document library: the hub uses bad_character to refuse content before anything moves, and
the converter uses paragraphs to build the document.

- A line starting with #, ## or ### and a space or tab (after at most three spaces) is a heading of that
  level; its optional closing #s are dropped (CommonMark's ATX headings, levels 1 to 3).
- Every other line that is not blank is a normal paragraph, its text kept exactly (spaces included).
- Blank lines only separate paragraphs. CR LF and CR count as line ends. No other markdown is converted.
"""

import re

HEADING = re.compile(r" {0,3}(#{1,3})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*")
NOT_XML = re.compile(
    "[^\t\n\r" + chr(0x20) + "-" + chr(0xD7FF) + chr(0xE000) + "-" + chr(0xFFFD) + chr(0x10000) + "-" + chr(0x10FFFF) + "]"
)
"""Characters XML 1.0 cannot hold: C0 controls other than tab, LF and CR, lone surrogates, U+FFFE and U+FFFF."""


def paragraphs(content: str) -> list[tuple[int, str]]:
    """(heading level, text) for each paragraph of content; level 0 is a normal paragraph."""
    found = []
    for line in content.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not line.strip():
            continue
        match = HEADING.fullmatch(line)
        found.append((len(match[1]), match[2]) if match else (0, line))
    return found


def bad_character(content: str) -> tuple[int, int] | None:
    """(code point, 1-based line) of the first character XML cannot hold, or None."""
    match = NOT_XML.search(content)
    if match is None:
        return None
    return ord(match[0]), content.count("\n", 0, match.start()) + 1
