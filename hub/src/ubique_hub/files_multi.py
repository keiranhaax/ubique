"""read_multiple_files with documents: the files' sections in the order asked, text and documents sharing
one response budget, base64 counted.

    Read 2 of 3 files; 1 failed.

    --- /a/pic.png ---
    [Image /a/pic.png on device vps: PNG, 2,687 bytes, 320x240 pixels; shown as is]
    <image block>
    --- /a/missing.txt ---
    Error: ...

    --- /a/notes.txt ---
    [Reading 2 lines from start (total: 2 lines, 0 remaining)]
    ...

Neighbouring text is one text block; a document's other blocks (its image) stand between. With text
files only, the reply is the single text block it has always been.

The budget is shared twice. Before converting, document_rooms gives each document a room from an even
share in which small text files keep what they need (a document asks for its format's multi_room, or the
whole budget). After converting, render_multiple gives the text files whatever the documents left.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import mcp_types as t

from ubique_hub.budget import ContentBlock, block_size
from ubique_hub.files_pages import SECTION_GAP, FileRead, section_whole, share, summary_line, text_sections


@dataclass(frozen=True)
class DocumentRead:
    """One document of read_multiple_files: its format's blocks, or the error that stopped it."""

    path: str
    blocks: tuple[ContentBlock, ...] = ()
    error: str = ""

    @property
    def title(self) -> str:
        return f"--- {self.path} ---"


Item = FileRead | DocumentRead


def overhead(path: str) -> int:
    """Characters a document section takes besides its blocks: the title, its newline, the gap after."""
    return len(f"--- {path} ---") + 1 + SECTION_GAP


def document_rooms(items: Sequence[FileRead | str], demands: Mapping[int, int], limit: int) -> dict[int, int]:
    """The room (characters for its blocks) of each document still to convert. items holds the text files
    read so far and, for each document, its path; demands holds each document's wish by index."""
    sizes = [
        section_whole(item, limit) if isinstance(item, FileRead) else demands[index] + overhead(item)
        for index, item in enumerate(items)
    ]
    longest_summary = summary_line(len(items), len(items))
    allowances = share(sizes, limit - len(longest_summary))
    return {index: allowances[index] - overhead(str(items[index])) for index in demands}


def failed(item: Item) -> bool:
    return bool(item.error) if isinstance(item, DocumentRead) else item.page is None


def document_cost(item: DocumentRead) -> int:
    if item.error:
        return len(f"{item.title}\nError: {item.error}") + SECTION_GAP
    return overhead(item.path) + sum(block_size(block) for block in item.blocks)


def document_pieces(item: DocumentRead) -> list[str | ContentBlock]:
    """A document's section: the title joined to its first text block, then its other blocks."""
    if item.error:
        return [f"{item.title}\nError: {item.error}"]
    first, *rest = item.blocks or (None,)
    if isinstance(first, t.TextContent):
        return [f"{item.title}\n{first.text}", *rest]
    return [item.title, *item.blocks]


def merge(pieces: Sequence[str | ContentBlock]) -> list[ContentBlock]:
    """Blocks from pieces: neighbouring strings become one text block, joined by a blank line."""
    blocks: list[ContentBlock] = []
    run: list[str] = []
    for piece in pieces:
        if isinstance(piece, str):
            run.append(piece)
            continue
        if run:
            blocks.append(t.TextContent(type="text", text="\n\n".join(run)))
            run = []
        blocks.append(piece)
    if run:
        blocks.append(t.TextContent(type="text", text="\n\n".join(run)))
    return blocks


def render_multiple(items: Sequence[Item], limit: int) -> list[ContentBlock]:
    """read_multiple_files' reply within limit characters: a summary line, then each file's section in
    order. Documents keep the blocks they were converted to; text files share what is left."""
    summary = summary_line(len(items), sum(map(failed, items)))
    documents = [item for item in items if isinstance(item, DocumentRead)]
    texts = [item for item in items if isinstance(item, FileRead)]
    space = limit - len(summary) - sum(map(document_cost, documents))
    sections = iter(text_sections(texts, space, limit))
    pieces: list[str | ContentBlock] = [summary]
    for item in items:
        pieces.extend(document_pieces(item) if isinstance(item, DocumentRead) else [next(sections)])
    return merge(pieces)
