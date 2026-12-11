"""Unit tests for the format registry (documents.formats, documents.catalog) and the read_multiple_files
layout with documents (files_multi). The tools themselves are tested through MCP in
test_documents_dispatch.py and test_documents_images.py."""

import mcp_types as t
import pytest

from ubique_hub.documents import catalog
from ubique_hub.documents.formats import Format, check_options, index_formats, refusal
from ubique_hub.errors import ToolInputError
from ubique_hub.files_multi import DocumentRead, document_rooms, render_multiple
from ubique_hub.files_pages import FileRead, Page


def text(value: str) -> t.TextContent:
    return t.TextContent(type="text", text=value)


def image(size: int) -> t.ImageContent:
    return t.ImageContent(type="image", data="A" * size, mime_type="image/png")


def test_formats_are_found_by_extension_ignoring_case():
    assert catalog.for_path("/a/B.PNG").kind == "image"
    assert catalog.for_path("/a/report.Pdf").kind == "PDF"
    assert catalog.for_path("/a/book.xlsm").kind == "Excel"
    assert catalog.for_path("/a/old.XLS").kind == ".xls"
    assert catalog.for_path("/a/notes.txt") is None
    assert catalog.for_path("/a/png") is None


def test_formats_are_found_by_media_type_without_its_parameters():
    assert catalog.for_media_type("image/jpeg; charset=binary").kind == "image"
    assert catalog.for_media_type("APPLICATION/PDF").kind == "PDF"
    assert catalog.for_media_type("application/vnd.ms-excel").kind == ".xls"
    assert catalog.for_media_type("image/svg+xml") is None
    assert catalog.for_media_type("") is None


def test_formats_are_found_by_the_path_of_a_url():
    assert catalog.for_url("https://x.example/files/report.PDF?download=1#p2").kind == "PDF"
    assert catalog.for_url("https://x.example/report.pdf/view") is None
    assert catalog.for_url("https://x.example/") is None


def test_two_formats_cannot_claim_the_same_extension():
    first = Format(kind="A", extensions=frozenset({".a"}))
    second = Format(kind="B", extensions=frozenset({".a"}))
    with pytest.raises(ValueError, match=r"\.a is claimed by A and B"):
        index_formats([first, second], lambda f: f.extensions)


def test_a_refusal_uses_the_formats_own_message_or_a_plain_one():
    image_format = catalog.for_path("x.png")
    assert "write_file cannot change image files (/p/x.png)" in str(refusal(image_format, "write", "write_file", "/p/x.png"))
    plain = Format(kind="Thing", extensions=frozenset({".thing"}))
    assert str(refusal(plain, "edit", "edit_block", "/p/a.thing")) == "edit_block does not support Thing files (/p/a.thing)."


def test_the_pdf_refusals_point_at_write_pdf_once_it_is_served(monkeypatch):
    from ubique_hub.documents import pdf_read

    pdf = catalog.for_path("x.pdf")
    monkeypatch.setattr(pdf_read, "registered_tools", lambda: {})
    before = str(refusal(pdf, "write", "write_file", "/p/x.pdf"))
    assert before.endswith("write_pdf is the tool to create a PDF from markdown, and this hub does not offer it yet.")
    monkeypatch.setattr(pdf_read, "registered_tools", lambda: {"write_pdf": object()})
    assert str(refusal(pdf, "edit", "edit_block", "/p/x.pdf")) == (
        "edit_block does not edit PDF files (/p/x.pdf): use write_pdf to insert or delete pages."
    )


def test_check_options_names_only_the_parameters_the_format_does_not_use():
    fmt = Format(kind="Excel", extensions=frozenset({".xlsx"}), read_options=frozenset({"sheet", "range"}))
    check_options(fmt, "read", "read_file", {"sheet": "S", "range": "A1", "offset": 3}, "/b.xlsx")
    with pytest.raises(ToolInputError, match=r"read_file's options parameter does not apply to Excel files \(/b.xlsx\)"):
        check_options(fmt, "read", "read_file", {"sheet": "S", "options": {}}, "/b.xlsx")
    with pytest.raises(ToolInputError, match=r"edit_block's range and content parameters do not apply to Excel"):
        check_options(fmt, "edit", "edit_block", {"range": "A1", "content": [["x"]]}, "/b.xlsx")


def test_document_rooms_give_small_text_files_what_they_need_and_documents_the_rest():
    small = FileRead("/a.txt", page=Page("hi", 0, 1, 1))
    rooms = document_rooms([small, "/b.png", "/c.png"], {1: 50_000, 2: 50_000}, limit=100_000)
    assert set(rooms) == {1, 2}
    assert 45_000 < rooms[1] < 50_000
    assert rooms[1] == rooms[2]


def test_render_multiple_keeps_the_order_and_merges_neighbouring_text():
    items = [
        DocumentRead("/b.png", blocks=(text("[Image /b.png]"), image(400))),
        FileRead("/missing.txt", error="no such file"),
        FileRead("/a.txt", page=Page("hi", 0, 1, 1)),
    ]
    blocks = render_multiple(items, limit=10_000)
    assert [block.type for block in blocks] == ["text", "image", "text"]
    assert blocks[0].text == "Read 2 of 3 files; 1 failed.\n\n--- /b.png ---\n[Image /b.png]"
    assert blocks[2].text.startswith("--- /missing.txt ---\nError: no such file\n\n--- /a.txt ---\n[Reading 1 lines")


def test_render_multiple_with_text_only_is_one_text_block():
    blocks = render_multiple([FileRead("/a.txt", page=Page("hi", 0, 1, 1))], limit=1000)
    assert len(blocks) == 1
    assert blocks[0].text == "Read 1 of 1 files.\n\n--- /a.txt ---\n[Reading 1 lines from start (total: 1 lines, 0 remaining)]\nhi"


def test_render_multiple_gives_text_only_the_room_documents_left():
    page = Page("\n".join(f"line {i}" for i in range(2000)), 0, 2000, 2000)
    items = [DocumentRead("/b.png", blocks=(text("[Image]"), image(6000))), FileRead("/a.txt", page=page)]
    blocks = render_multiple(items, limit=10_000)
    total = sum(len(b.text) if b.type == "text" else len(b.data) for b in blocks)
    assert total <= 10_000
    assert "Call read_file on /a.txt with offset=" in blocks[-1].text


def test_a_failed_document_counts_as_a_failure():
    blocks = render_multiple([DocumentRead("/b.png", error="Cannot show /b.png")], limit=1000)
    assert blocks[0].text == "Read 0 of 1 files; 1 failed.\n\n--- /b.png ---\nError: Cannot show /b.png"
