"""The PDF converter (pdf_read_convert.read_pages) called in-process, as the sandbox worker calls it, so its
branches are covered; the same code runs in the real sandbox in test_documents_pdf_read.py. The test process
may import pypdfium2 and Pillow; the hub process never does.

The last tests check the two halves together: whatever the converter plans for a room, the hub's checks
accept and its reply fits in that room."""

import io

import pytest
from PIL import Image

from conftest import fixture_bytes
from test_documents_pdf_read import draw, flat_image, image_object, noise_image, pdf_file, text_page
from ubique_hub.documents import pdf_read_convert as convert
from ubique_hub.documents import pdf_read_layout as layout
from ubique_hub.documents.pdf_read_convert import Reply, Section, Undrawable
from ubique_hub.documents.types import ConversionError, Converted

FIXTURE = "pdf/handwritten.pdf"


def read(data: bytes, offset: int = 0, length: int | None = None, room: int = 90_000, time_s: float = 30.0) -> Converted:
    return convert.read_pages({"pdf": data}, {"offset": offset, "length": length, "room": room, "time_s": time_s})


def sections(converted: Converted) -> list[dict]:
    return converted.data["sections"]


def long_document(pages: int = 12) -> bytes:
    return pdf_file([text_page(*(f"Page {n} line {i} " + "word " * 10 for i in range(20))) for n in range(1, pages + 1)])


# --- text ------------------------------------------------------------------------------------------


def test_the_text_of_a_handwritten_pdf_comes_out_in_reading_order():
    converted = read(fixture_bytes(FIXTURE))
    assert converted.files == {}
    assert {key: converted.data[key] for key in ("total", "start", "stopped")} == {"total": 2, "start": 0, "stopped": "end"}
    first, second = sections(converted)
    assert first == {
        "index": 0,
        "text": (
            "Handwritten PDF fixture\nWords spaced by kerning, not by spaces.\n"
            "The final floor plan uses the fi and fl ligature glyphs.\n"
            "This line ends with a hyphen-\nated word that continues on the next line.\n"
            "Name Age City\nAlice 31 Paris\nBob 42 Oslo"
        ),
        "kind": "text",
        "cut": None,
        "render": None,
        "images": [],
        "skipped": {},
    }
    assert second["text"] == "Second page: the end of the handwritten fixture."


@pytest.mark.parametrize(
    ("offset", "length", "start", "count", "stopped"),
    [(0, None, 0, 3, "end"), (1, 1, 1, 1, "length"), (1, 9, 1, 2, "end"), (-1, None, 2, 1, "end"), (-9, None, 0, 3, "end"), (3, None, 3, 0, "end")],
)
def test_offset_and_length_choose_the_pages(offset, length, start, count, stopped):
    converted = read(fixture_bytes("pdf/ghostscript.pdf"), offset, length)
    assert (converted.data["start"], len(sections(converted)), converted.data["stopped"]) == (start, count, stopped)
    assert [s["index"] for s in sections(converted)] == list(range(start, start + count))


def test_the_text_pass_stops_before_a_page_that_does_not_fit():
    converted = read(long_document(), room=5_000)
    pages = sections(converted)
    assert 1 <= len(pages) < 12
    assert converted.data["stopped"] == "room"
    assert all(page["cut"] is None for page in pages)
    assert sum(convert.section_cost(Section(p["index"], p["text"], p["kind"], [])) for p in pages) <= 5_000


@pytest.mark.parametrize(("length", "pages", "stopped"), [(None, 12, "room"), (1, 12, "length"), (None, 1, "end")])
def test_a_first_page_longer_than_the_room_is_cut_to_fit(length, pages, stopped):
    converted = read(long_document(pages), length=length, room=1_200)
    (page,) = sections(converted)
    shown, total = page["cut"]
    whole = sections(read(long_document(1)))[0]["text"]
    assert shown == len(page["text"]) < total == len(whole)
    assert whole.startswith(page["text"]) and whole[shown] == "\n"  # cut at a line break
    assert converted.data["stopped"] == stopped


def test_after_half_the_time_no_further_page_is_started_and_no_image_drawn():
    data = pdf_file([text_page("One.") + draw(b"Im"), text_page("Two."), text_page("Three.")], {b"Im": noise_image(300, 200)})
    converted = read(data, time_s=0.0)
    (page,) = sections(converted)
    assert converted.data["stopped"] == "time"
    assert page["skipped"] == {"time": 1}
    assert converted.files == {}


def test_a_page_with_only_punctuation_counts_as_a_picture():
    converted = read(pdf_file([text_page("- * - . -")]))
    assert sections(converted)[0]["kind"] == "picture"
    assert sections(converted)[0]["text"] == ""


def test_an_empty_page_is_empty():
    converted = read(pdf_file([b"", text_page("Two.")]))
    assert [s["kind"] for s in sections(converted)] == ["empty", "text"]


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (fixture_bytes("pdf/encrypted.pdf"), "it is protected by a password"),
        (fixture_bytes("pdf/broken.pdf"), "it is not a readable PDF"),
        (b"", "it is not a readable PDF"),
        (pdf_file([]), "it has no pages."),
    ],
    ids=["password", "truncated", "empty", "no-pages"],
)
def test_documents_pdfium_cannot_open_are_conversion_errors(data, message):
    with pytest.raises(ConversionError, match=message):
        read(data)


# --- renderings of pages without text --------------------------------------------------------------


def test_a_scanned_page_is_rendered_at_most_max_side_and_fits_its_room():
    converted = read(fixture_bytes("pdf/scan.pdf"))
    (page,) = sections(converted)
    render = page["render"]
    assert render["status"] == "shown"
    image = converted.files[render["file"]]
    with Image.open(io.BytesIO(image)) as shown:
        assert shown.size == (render["width"], render["height"])
        assert max(shown.size) == layout.MAX_SIDE
    assert layout.base64_size(len(image)) <= layout.IMAGE_MAX_BASE64


def test_a_rendering_that_does_not_fit_the_room_is_left_out():
    (page,) = sections(read(fixture_bytes("pdf/scan.pdf"), room=8_000))
    assert page["render"] == {"status": "room", "file": "", "width": 0, "height": 0}


def test_a_page_holding_an_image_over_the_limit_is_not_rendered():
    data = pdf_file([draw(b"Huge")], {b"Huge": image_object(60000, 60000, b"x")})
    (page,) = sections(read(data))
    assert page["render"] == {"status": "large", "file": "", "width": 60000, "height": 60000}


def test_a_rendering_out_of_time_is_left_out():
    (page,) = sections(read(fixture_bytes("pdf/scan.pdf"), time_s=0.0))
    assert page["render"]["status"] == "time"


def test_a_page_pdfium_cannot_render_says_so(monkeypatch):
    monkeypatch.setattr(convert, "render_page", lambda page: (_ for _ in ()).throw(Undrawable()))
    (page,) = sections(read(fixture_bytes("pdf/scan.pdf")))
    assert page["render"]["status"] == "failed"


def test_a_rendering_that_cannot_be_made_small_enough_is_left_out_for_room(monkeypatch):
    monkeypatch.setattr(convert, "encode", lambda image, room: (_ for _ in ()).throw(ConversionError("too big")))
    (page,) = sections(read(fixture_bytes("pdf/scan.pdf")))
    assert page["render"]["status"] == "room"


class FakePage:
    def __init__(self, size):
        self.size = size

    def get_size(self):
        return self.size


def test_a_page_without_a_size_cannot_be_rendered():
    with pytest.raises(Undrawable):
        convert.render_page(FakePage((0.0, 792.0)))


# --- embedded images -------------------------------------------------------------------------------


def test_an_embedded_image_is_drawn_at_its_own_size_when_that_is_small():
    data = pdf_file([text_page("Caption.") + draw(b"Im", width=150, height=100)], {b"Im": noise_image(300, 200)})
    converted = read(data)
    (page,) = sections(converted)
    assert page["images"] == [{"number": 1, "file": "p0-1", "width": 300, "height": 200, "shown_width": 300, "shown_height": 200}]
    with Image.open(io.BytesIO(converted.files["p0-1"])) as shown:
        assert (shown.format, shown.size) == ("JPEG", (300, 200))


def test_a_large_embedded_image_is_drawn_at_max_side():
    data = pdf_file([text_page("Poster.") + draw(b"Big", width=400, height=300)], {b"Big": flat_image(8000, 6000)})
    (page,) = sections(read(data))
    assert page["images"][0]["shown_width"] == layout.MAX_SIDE


def test_images_skipped_for_every_reason_are_counted():
    xobjects = {b"Dot": noise_image(8, 8), b"Huge": image_object(60000, 60000, b"x"), b"Im": noise_image(200, 100)}
    page = text_page("Mixed.") + draw(b"Dot", width=5, height=5) + draw(b"Huge") + draw(b"Im") + draw(b"Im", y=100)
    (section,) = sections(read(pdf_file([page], xobjects)))
    assert [image["number"] for image in section["images"]] == [3]
    assert section["skipped"] == {"tiny": 1, "large": 1, "repeat": 1}


def test_an_image_pdfium_cannot_draw_is_counted_as_failed():
    data = pdf_file([text_page("Flat.") + b"q 0 0 0 0 72 300 cm /Im Do Q"], {b"Im": noise_image(100, 100)})
    assert sections(read(data))[0]["skipped"] == {"failed": 1}


def test_an_image_that_cannot_be_made_small_enough_is_left_out_for_room(monkeypatch):
    monkeypatch.setattr(convert, "encode", lambda image, room: (_ for _ in ()).throw(ConversionError("too big")))
    data = pdf_file([text_page("Caption.") + draw(b"Im")], {b"Im": noise_image(300, 200)})
    assert sections(read(data))[0]["skipped"] == {"room": 1}


def test_images_beyond_the_room_are_left_out_for_room():
    xobjects = {b"Im%d" % i: noise_image(500, 400) for i in range(6)}
    page = text_page("Gallery.") + b" ".join(draw(b"Im%d" % i, y=60 * i, height=50) for i in range(6))
    converted = read(pdf_file([page], xobjects), room=30_000)
    (section,) = sections(converted)
    assert len(section["images"]) + section["skipped"]["room"] == 6
    assert len(section["images"]) >= 1


# --- helpers ---------------------------------------------------------------------------------------


class Broken:
    """A pdfium image object whose calls fail."""

    def get_px_size(self):
        raise convert.pdfium.PdfiumError("no size")

    def get_data(self, decode_simple=False):
        raise convert.pdfium.PdfiumError("no data")


def test_an_image_without_a_size_or_data_has_none():
    assert convert.pixel_size(Broken()) == (0, 0)
    assert convert.image_key(Broken(), (1, 1)) is None


@pytest.mark.parametrize(
    ("size", "reason"),
    [((31, 32), "tiny"), ((1000, 1), "tiny"), ((32, 32), None), ((0, 0), "failed"), ((25000, 20000), None), ((25000, 20001), "large")],
)
def test_size_reason(size, reason):
    assert convert.size_reason(size) == reason


@pytest.mark.parametrize(
    ("kind", "sizes", "reserve", "candidates"),
    [("text", [], 0, 0), ("text", [(8, 8), (100, 100)], layout.NOTE_RESERVE, 1), ("picture", [], layout.NOTE_RESERVE, 1), ("empty", [], layout.NOTE_RESERVE, 0)],
)
def test_reserve_and_candidates(kind, sizes, reserve, candidates):
    section = Section(0, "", kind, sizes)
    assert (section.reserve, convert.candidate_count(section)) == (reserve, candidates)


def test_the_share_of_an_image_is_even_at_least_good_and_at_most_the_image_limit():
    section = Section(0, "x", "text", [(100, 100)])
    for room, candidates, expected in [(400_000, 1, layout.IMAGE_MAX_BASE64), (60_000, 3, None), (20_000, 9, layout.GOOD_IMAGE_BASE64)]:
        reply = Reply(room, 0.0, lambda: 0.0, candidates=candidates - 1)
        line = layout.cost(layout.image_line(0, 1, 100, 100, layout.MAX_SIDE + 1, layout.MAX_SIDE + 1))
        left = room - line - layout.NOTE_RESERVE
        assert convert.image_share(section, 1, (100, 100), reply) == (expected or left // candidates)


def test_skip_reason_order():
    reply = Reply(0, 10.0, lambda: 0.0, seen={("k", 1, 1)})
    assert convert.skip_reason(("k", 1, 1), 99_999, reply) == "repeat"
    assert convert.skip_reason(None, 99_999, reply) is None
    assert convert.skip_reason(None, layout.MIN_IMAGE_BASE64 - 1, reply) == "room"
    assert convert.skip_reason(None, 99_999, Reply(0, -1.0, lambda: 0.0)) == "time"


@pytest.mark.parametrize(
    ("mode", "alpha", "fmt"),
    [("RGBA", 255, "JPEG"), ("RGBA", 100, "WEBP"), ("L", None, "JPEG"), ("RGB", None, "JPEG")],
)
def test_encode_picks_jpeg_unless_the_image_is_transparent(mode, alpha, fmt):
    colour = (10, 20, 30, alpha) if mode == "RGBA" else (40 if mode == "L" else (10, 20, 30))
    encoded, size = convert.encode(Image.new(mode, (40, 30), colour), 50_000)
    with Image.open(io.BytesIO(encoded)) as shown:
        assert (shown.format, shown.size, size) == (fmt, (40, 30), (40, 30))


def test_encode_scales_an_image_over_max_side_and_refuses_an_impossible_room():
    encoded, size = convert.encode(Image.new("RGB", (3000, 1000), (1, 2, 3)), 75_000)
    assert size == (layout.MAX_SIDE, 523)
    with pytest.raises(ConversionError):
        convert.encode(Image.effect_noise((800, 800), 90).convert("RGB"), 40)


# --- both halves together --------------------------------------------------------------------------


@pytest.mark.parametrize("fixture", ["report.pdf", "scan.pdf", "handwritten.pdf", "ghostscript.pdf", "restricted.pdf"])
@pytest.mark.parametrize("limit", [2_000, 5_000, 12_000, 30_000, 100_000])
def test_whatever_the_converter_plans_the_hub_accepts_and_it_fits(fixture, limit):
    from ubique_hub.budget import block_size
    from ubique_hub.documents import pdf_read, pdf_read_reply, pdf_read_result

    name, device = f"/a/{fixture}", "vps"
    room = pdf_read.page_room(limit, name, device)
    converted = read(fixture_bytes(f"pdf/{fixture}"), room=room)
    blocks = pdf_read_reply.blocks(pdf_read_result.parse(converted), name, device, limit)
    assert sum(block_size(block) for block in blocks) <= limit


@pytest.mark.parametrize("limit", [3_000, 20_000, 60_000, 100_000])
def test_a_crowded_document_fits_every_budget(limit):
    from ubique_hub.budget import block_size
    from ubique_hub.documents import pdf_read, pdf_read_reply, pdf_read_result

    xobjects = {b"Im%d" % i: noise_image(400, 300) for i in range(5)} | {b"Dot": noise_image(8, 8)}
    pages = [text_page(f"Page {n}.", "text " * 40) + draw(b"Im%d" % (n % 5)) + draw(b"Dot", width=4, height=4) for n in range(8)]
    pages[3] = draw(b"Im1", width=500, height=700)
    name, device = "/a/crowded.pdf", "vps"
    converted = read(pdf_file(pages, xobjects), room=pdf_read.page_room(limit, name, device))
    blocks = pdf_read_reply.blocks(pdf_read_result.parse(converted), name, device, limit)
    assert sum(block_size(block) for block in blocks) <= limit
