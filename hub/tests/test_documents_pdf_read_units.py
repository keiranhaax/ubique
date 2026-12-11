"""PDF reading, the pure parts in-process: pdf_read_layout (page ranges, text cleaning, the note lines and
their reserve), pdf_read_result (the converter's result is checked field by field), pdf_read_reply (the
header and the blocks) and pdf_read's argument and room checks."""

import pytest

from ubique_hub.budget import Budget
from ubique_hub.documents import pdf_read, pdf_read_reply, pdf_read_result
from ubique_hub.documents import pdf_read_layout as layout
from ubique_hub.documents.pdf_read_result import PageRead, PdfRead, Picture, Render, ShownImage
from ubique_hub.documents.types import Converted, SandboxError
from ubique_hub.errors import ToolInputError
from ubique_hub.files_common import FileToolError

JPEG = b"\xff\xd8\xff\xe0" + b"j" * 20
WEBP = b"RIFF\x10\x00\x00\x00WEBPVP8 " + b"w" * 20
BIG = 9_999_999


# --- layout ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("total", "offset", "length", "expected"),
    [
        (10, 0, None, (0, 10)),
        (10, 2, 3, (2, 5)),
        (10, 8, 5, (8, 10)),
        (10, 10, None, (10, 10)),
        (10, 12, 1, (12, 12)),
        (10, -3, 1, (7, 10)),
        (10, -30, None, (0, 10)),
    ],
)
def test_page_range(total, offset, length, expected):
    assert layout.page_range(total, offset, length) == expected


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("a\r\nb\rc", "a\nb\nc"),
        ("hyphen￾ated", "hyphen-\nated"),
        ("ﬁnal ﬂoor oﬃce ﬀ ﬄ ﬅ ﬆ", "final floor office ff ffl st st"),
        ("tab\tkept\x00\x02\x0c\x1f\x7f﻿￿", "tab\tkept"),
        ("trailing   \nspaces\t \n", "trailing\nspaces"),
        ("\n\n\nfirst\n\n\n\nsecond\n\n", "first\n\nsecond"),
        ("", ""),
    ],
)
def test_clean_text(raw, clean):
    assert layout.clean_text(raw) == clean


@pytest.mark.parametrize(("text", "expected"), [("", False), ("- * . —", False), ("7", True), ("é", True)])
def test_has_text(text, expected):
    assert layout.has_text(text) is expected


def test_cut_text_prefers_a_line_break_in_the_second_half():
    assert layout.cut_text("short", 10) == "short"
    assert layout.cut_text("aaaa\nbbbb\ncccc", 12) == "aaaa\nbbbb"
    assert layout.cut_text("a\nbbbbbbbbbbbb", 10) == "a\nbbbbbbbb"


def test_base64_size():
    assert [layout.base64_size(n) for n in (0, 1, 2, 3, 4)] == [0, 4, 4, 4, 8]


def every_note_at_its_longest() -> list[str]:
    notes = [
        layout.cut_line(BIG, BIG * 10, BIG * 10),
        layout.render_line(BIG, layout.MAX_SIDE, layout.MAX_SIDE),
        layout.empty_line(BIG),
        layout.skipped_line(BIG, dict.fromkeys(layout.SKIP_REASONS, BIG), alone=False),
    ]
    for reason in layout.SKIP_REASONS[:4]:
        notes.append(layout.render_missing_line(BIG, reason, alone=False, width=BIG * 100, height=BIG * 100))
    return notes


def test_every_note_fits_the_note_reserve():
    assert max(layout.cost(note) for note in every_note_at_its_longest()) <= layout.NOTE_RESERVE


def test_the_notes_say_what_happened():
    assert layout.render_missing_line(2, "room", alone=False) == (
        "[Page 3 has no text layer (a scan or a drawing), and its image is not shown: the response limit was reached "
        "(read_file with offset=2, length=1 shows this page alone)]"
    )
    assert layout.render_missing_line(2, "time", alone=True).endswith("its image is not shown: the time limit was reached]")
    assert layout.render_missing_line(0, "failed", alone=True).endswith(": pdfium could not render it]")
    assert layout.image_line(0, 2, 640, 480, 640, 480) == "[Page 1, image 2: 640x480 pixels]"
    assert layout.image_line(0, 2, 6400, 4800, 1568, 1176) == "[Page 1, image 2: 6,400x4,800 pixels, shown at 1568x1176]"
    assert layout.heading(0) == "## Page 1"


def test_the_skipped_line_counts_reasons_in_a_fixed_order():
    assert layout.skipped_line(0, {}, alone=False) == ""
    assert layout.skipped_line(0, {"tiny": 1}, alone=False) == "[Page 1 has 1 more image not shown: 1 too small to matter (fewer pixels than 32x32)]"
    assert layout.skipped_line(4, {"repeat": 2, "room": 1, "time": 1}, alone=False) == (
        "[Page 5 has 4 more images not shown: 1 left out at the response limit, 1 left out at the time limit, "
        "2 the same as an image shown above (read_file with offset=4, length=1 shows this page alone)]"
    )
    assert layout.skipped_line(4, {"room": 3}, alone=True) == "[Page 5 has 3 more images not shown: 3 left out at the response limit]"


# --- the converter's result is checked ---------------------------------------------------------------


def section(**fields):
    base = {"index": 0, "text": "hello", "kind": "text", "cut": None, "render": None, "images": [], "skipped": {}}
    return base | fields


def result(*sections, **fields):
    return {"total": 3, "start": 0, "stopped": "end", "sections": list(sections)} | fields


IMAGE = {"number": 1, "file": "p0-1", "width": 800, "height": 600, "shown_width": 800, "shown_height": 600}
RENDER = {"status": "shown", "file": "p0-render", "width": 1212, "height": 1568}


def test_a_result_that_checks_out_is_kept():
    data = result(section(images=[IMAGE], skipped={"tiny": 2}), section(index=1, text="", kind="picture", render=RENDER))
    read = pdf_read_result.parse(Converted(data, {"p0-1": JPEG, "p0-render": WEBP}))
    assert read.sections[0].images[0] == ShownImage(1, 800, 600, 800, 600, Picture(JPEG, "image/jpeg"))
    assert read.sections[1].render == Render("shown", 1212, 1568, Picture(WEBP, "image/webp"))
    assert read.sections[0].skipped == {"tiny": 2}


def test_a_past_the_end_result_is_kept():
    assert pdf_read_result.parse(Converted(result(start=3), {})).sections == ()


@pytest.mark.parametrize(
    ("data", "files"),
    [
        (None, {}),
        (result() | {"extra": 1}, {}),
        (result(total=True), {}),
        (result(total=0, start=0), {}),
        (result(start=-1), {}),
        (result(stopped="tired"), {}),
        (result(), {}),  # no sections, yet start is before the end
        (result(section(index=1)), {}),
        (result(section(), section(index=2)), {}),
        (result(section(), total=1, start=1), {}),
        (result(section(kind="drawing")), {}),
        (result(section(kind="empty")), {}),
        (result(section(kind="picture", text="")), {}),
        (result(section(render=RENDER)), {"p0-render": JPEG}),
        (result(section(kind="picture", text="", render=RENDER, images=[IMAGE])), {"p0-render": JPEG, "p0-1": JPEG}),
        (result(section(cut=[5])), {}),
        (result(section(cut=[4, 10])), {}),
        (result(section(cut=[5, 4])), {}),
        (result(section(cut=[5, "10"])), {}),
        (result(section(skipped={"bored": 1})), {}),
        (result(section(skipped={"tiny": 0})), {}),
        (result(section(images=[IMAGE])), {}),
        (result(section(images=[IMAGE])), {"p0-1": JPEG, "extra": JPEG}),
        (result(section(images=[IMAGE])), {"p0-1": b"GIF89a"}),
        (result(section(images=[IMAGE])), {"p0-1": "text"}),
        (result(section(images=[IMAGE])), {"p0-1": JPEG + b"x" * 60_000}),
        (result(section(images=[IMAGE, IMAGE])), {"p0-1": JPEG}),
        (result(section(images=[IMAGE | {"number": 0}])), {"p0-1": JPEG}),
        (result(section(images=[IMAGE | {"shown_width": 1569}])), {"p0-1": JPEG}),
        (result(section(images=[IMAGE | {"width": 0}])), {"p0-1": JPEG}),
        (result(section(images=[IMAGE, IMAGE | {"number": 1, "file": "b"}])), {"p0-1": JPEG, "b": JPEG}),
        (result(section(kind="picture", text="", render=RENDER | {"status": "lost"})), {"p0-render": JPEG}),
        (result(section(kind="picture", text="", render=RENDER | {"width": 0})), {"p0-render": JPEG}),
        (result(section(kind="picture", text="", render=RENDER | {"status": "room"})), {"p0-render": JPEG}),
        (result(section(kind="picture", text="", render={"status": "room", "file": "", "width": -1, "height": 0})), {}),
    ],
)
def test_a_malformed_result_is_refused(data, files):
    with pytest.raises(SandboxError, match="invalid result"):
        pdf_read_result.parse(Converted(data, files))


# --- the reply -----------------------------------------------------------------------------------------


def page(index=0, text="hello", kind="text", **fields):
    return PageRead(index, text, kind, fields.get("cut"), fields.get("render"), fields.get("images", ()), fields.get("skipped", {}))


def test_the_header_names_the_pages_and_the_call_that_continues():
    two = (page(0), page(1))
    assert pdf_read_reply.header(PdfRead(5, 0, "length", two), "/a.pdf", "vps") == (
        "[PDF /a.pdf on device vps: 5 pages. Pages 1-2 are below (offset=0, 2 pages). 3 more pages follow: read_file "
        "with offset=2 continues.]"
    )
    assert pdf_read_reply.header(PdfRead(3, 1, "length", (page(1),)), "/a.pdf", "vps").endswith(
        "Page 2 is below (offset=1). 1 more page follows: read_file with offset=2 continues.]"
    )
    assert "The time limit was reached; read_file with offset=2 continues." in pdf_read_reply.header(PdfRead(5, 0, "time", two), "/a.pdf", "vps")
    assert "That is the end of the document." in pdf_read_reply.header(PdfRead(2, 0, "room", two), "/a.pdf", "vps")
    assert pdf_read_reply.header(PdfRead(1, 0, "end", (page(),)), "/a.pdf", "vps") == (
        "[PDF /a.pdf on device vps: 1 page. Page 1 is below (offset=0). That is the end of the document.]"
    )


def test_the_header_counts_images_shown_and_left_out():
    shown = ShownImage(1, 10, 10, 10, 10, Picture(JPEG, "image/jpeg"))
    sections = (
        page(0, images=(shown,), skipped={"room": 2, "repeat": 1}),
        page(1, "", "picture", render=Render("time", 0, 0, None)),
        page(2, "", "picture", render=Render("shown", 5, 5, Picture(JPEG, "image/jpeg"))),
    )
    assert pdf_read_reply.header(PdfRead(3, 0, "end", sections), "/a.pdf", "vps").endswith(
        "That is the end of the document. 2 images shown, 3 left out at the response or time limit (each page's notes say how to see them).]"
    )


def test_the_header_at_its_longest_fits_its_reserve():
    name, device = "/a.pdf", "vps"
    shown = ShownImage(1, 10, 10, 10, 10, Picture(JPEG, "image/jpeg"))
    sections = tuple(page(i, images=(shown,), skipped={"room": BIG, "time": BIG}) for i in range(BIG, BIG + 2))
    longest = [
        PdfRead(BIG * 10, BIG, stopped, sections) for stopped in ("end", "length", "room", "time")
    ] + [PdfRead(BIG * 10, BIG * 20, "end", ())]
    for read in longest:
        assert len(pdf_read_reply.header(read, name, device)) + len(layout.SEPARATOR) <= pdf_read_reply.header_room(name, device)


def test_blocks_put_each_image_between_its_text():
    shown = ShownImage(1, 10, 10, 10, 10, Picture(JPEG, "image/jpeg"))
    read = PdfRead(2, 0, "end", (page(0, images=(shown,)), page(1, "", "empty")))
    blocks = pdf_read_reply.blocks(read, "/a.pdf", "vps", 10_000)
    assert [block.type for block in blocks] == ["text", "image", "text"]
    assert blocks[0].text.endswith("## Page 1\n\nhello\n\n[Page 1, image 1: 10x10 pixels]")
    assert blocks[1].mime_type == "image/jpeg"
    assert blocks[2].text == "## Page 2\n\n[Page 2 is empty]"


def test_blocks_that_pass_the_limit_are_refused():
    read = PdfRead(1, 0, "end", (page(0, "x" * 5000),))
    with pytest.raises(SandboxError, match="invalid result"):
        pdf_read_reply.blocks(read, "/a.pdf", "vps", 4000)


def test_a_missing_rendering_and_a_cut_page_have_their_notes():
    read = PdfRead(
        3,
        0,
        "room",
        (page(0, "abc", cut=(3, 900)), page(1, "", "picture", render=Render("large", 60000, 60000, None))),
    )
    text = pdf_read_reply.blocks(read, "/a.pdf", "vps", 10_000)[0].text
    assert "## Page 1\n\nabc\n\n[The text of page 1 is cut here: it has 900 characters and 3 fit in this reply." in text
    assert "it holds an image of 60,000x60,000 pixels, over the 500-megapixel limit]" in text


# --- arguments, room and time ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [({}, (0, None)), ({"offset": 3.0}, (3, None)), ({"offset": 2, "length": 4}, (2, 4)), ({"offset": -2, "length": 0}, (-2, None))],
)
def test_page_arguments(arguments, expected):
    assert pdf_read.page_arguments(arguments) == expected


@pytest.mark.parametrize("arguments", [{"offset": 0.5}, {"length": 0}, {"length": 1.5}])
def test_bad_page_arguments_are_refused(arguments):
    with pytest.raises(ToolInputError):
        pdf_read.page_arguments(arguments)


def test_page_room_keeps_the_header_and_refuses_too_little():
    need = pdf_read.MIN_PAGE_ROOM + pdf_read_reply.header_room("/a.pdf", "vps")
    assert pdf_read.page_room(need, "/a.pdf", "vps") == pdf_read.MIN_PAGE_ROOM
    with pytest.raises(FileToolError, match=f"needs at least {need:,} characters"):
        pdf_read.page_room(need - 1, "/a.pdf", "vps")


def test_conversion_time_keeps_the_sandbox_reserve_and_a_margin():
    now = [100.0]
    budget = Budget(60.0, 100_000, clock=lambda: now[0], started=90.0)
    assert pdf_read.conversion_time(budget) == pytest.approx(50.0 - 1.0 - pdf_read.TIME_MARGIN_S)
    now[0] = 200.0
    assert pdf_read.conversion_time(budget) == 0.0
