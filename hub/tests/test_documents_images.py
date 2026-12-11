"""Images through MCP: read_file and read_multiple_files on PNG, JPEG, GIF and WebP return a text line
and a viewable image, converted in the real sandbox and fitted to the response budget. Fixtures are in
tests/fixtures/images/ (see the README there); larger images are written at test time."""

import base64
import io
import logging
import sqlite3

import pytest

from conftest import fixture_bytes, png_bytes, put_fixture, serve_routes

SIGNATURES = {
    "image/png": b"\x89PNG\r\n\x1a\n",
    "image/jpeg": b"\xff\xd8\xff",
    "image/gif": b"GIF8",
    "image/webp": b"RIFF",
}

IMAGE_LIMIT = 75_000
"""Most base64 characters one image takes (about 75 KB of the 100,000-character budget)."""


def pixels(data: bytes) -> tuple[int, int]:
    from PIL import Image  # the test process may decode; the hub process never does

    with Image.open(io.BytesIO(data)) as image:
        image.load()
        return image.size


def only_image(reply) -> tuple[str, bytes]:
    assert not reply.is_error, reply.text
    assert len(reply.images) == 1
    mime, data = reply.images[0]
    assert data.startswith(SIGNATURES[mime])
    return mime, data


@pytest.mark.parametrize(
    ("fixture", "mime", "line"),
    [
        ("testcard.png", "image/png", "PNG, 2,687 bytes, 320x240 pixels; shown as is"),
        ("testcard.jpg", "image/jpeg", "JPEG, 9,685 bytes, 320x240 pixels; shown as is"),
        ("testcard.webp", "image/webp", "WEBP, 3,388 bytes, 320x240 pixels; shown as is"),
        ("alpha.png", "image/png", "PNG, 1,277 bytes, 160x120 pixels; shown as is"),
    ],
)
def test_read_file_shows_a_small_image_as_it_is(hub, workspace, fixture, mime, line):
    path = put_fixture(workspace, f"images/{fixture}")
    reply = hub.call("read_file", path=str(path))
    assert only_image(reply) == (mime, fixture_bytes(f"images/{fixture}"))
    assert reply.text == f"[Image {path} on device test: {line}]"
    assert reply.content[0].type == "text"


def test_offset_and_length_are_ignored_for_an_image(hub, workspace):
    path = put_fixture(workspace, "images/testcard.png")
    reply = hub.call("read_file", path=str(path), offset=5, length=2)
    assert only_image(reply)[1] == fixture_bytes("images/testcard.png")


def test_an_animated_gif_shows_its_first_frame(hub, workspace):
    path = put_fixture(workspace, "images/animated.gif")
    reply = hub.call("read_file", path=str(path))
    mime, data = only_image(reply)
    assert pixels(data) == (96, 72)
    assert reply.text.startswith(f"[Image {path} on device test: GIF, 5,635 bytes, 96x72 pixels; animated")
    assert "only its first frame is shown" in reply.text
    assert f"re-encoded as {mime.split('/')[1].upper()}" in reply.text


def test_the_format_comes_from_the_bytes_not_the_name(hub, workspace):
    path = put_fixture(workspace, "images/testcard.jpg", "really-a-jpeg.png")
    reply = hub.call("read_file", path=str(path))
    assert only_image(reply)[0] == "image/jpeg"
    assert ": JPEG, 9,685 bytes" in reply.text


def test_a_large_image_is_downscaled_to_fit_about_75_kb(hub, workspace):
    path = workspace / "noise.png"
    path.write_bytes(png_bytes(2400, 300, noise=True))
    reply = hub.call("read_file", path=str(path))
    mime, data = only_image(reply)
    width, height = pixels(data)
    assert max(width, height) <= 1568
    assert len(base64.b64encode(data)) <= IMAGE_LIMIT
    assert f"PNG, {path.stat().st_size:,} bytes, 2400x300 pixels; downscaled to {width}x{height}" in reply.text
    assert f"re-encoded as JPEG ({len(data):,} bytes) to fit the response limit" in reply.text
    assert mime == "image/jpeg"


def test_a_transparent_image_keeps_its_alpha_when_re_encoded(hub, workspace):
    path = workspace / "glass.png"
    path.write_bytes(png_bytes(700, 500, noise=True, alpha=True))
    reply = hub.call("read_file", path=str(path))
    mime, data = only_image(reply)
    assert mime == "image/webp"
    from PIL import Image

    with Image.open(io.BytesIO(data)) as image:
        assert image.mode == "RGBA"


def test_the_image_fits_a_smaller_response_budget_with_its_text(make_hub, real_agent, workspace):
    hub = make_hub(real_agent, response_chars=8000)
    path = put_fixture(workspace, "images/testcard.jpg")
    reply = hub.call("read_file", path=str(path))
    mime, data = only_image(reply)
    assert len(reply.text) + len(base64.b64encode(data)) <= 8000
    assert "re-encoded as JPEG" in reply.text
    assert "Truncated by the Ubique hub" not in reply.text


def test_a_budget_too_small_for_any_image_says_how_to_read_it(make_hub, real_agent, workspace):
    hub = make_hub(real_agent, response_chars=1200)
    path = put_fixture(workspace, "images/testcard.jpg")
    reply = hub.call("read_file", path=str(path))
    assert reply.is_error
    assert reply.images == []
    assert f"no room to show {path}" in reply.text


def large_palette_png() -> bytes:
    from PIL import Image

    image = Image.new("P", (7000, 7000), 1)
    image.info["transparency"] = 0
    out = io.BytesIO()
    image.save(out, "PNG", transparency=0)
    return out.getvalue()


def large_jpeg() -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (8000, 6000), (30, 90, 160)).save(out, "JPEG", quality=40)
    return out.getvalue()


@pytest.mark.parametrize(
    ("make", "size"),
    [
        (lambda: png_bytes(7000, 7000, alpha=True), (7000, 7000)),
        (large_palette_png, (7000, 7000)),
        (large_jpeg, (8000, 6000)),
    ],
    ids=["rgba-49mp", "palette-49mp", "jpeg-48mp"],
)
def test_an_image_near_the_pixel_limit_converts_inside_the_workers_memory_limit(hub, workspace, make, size):
    path = workspace / "large.img.png"
    path.write_bytes(make())
    reply = hub.call("read_file", path=str(path))
    mime, data = only_image(reply)
    assert f"{size[0]}x{size[1]} pixels; downscaled to" in reply.text
    assert max(pixels(data)) <= 1568


def test_a_decompression_bomb_is_refused_without_decoding_it(hub, workspace):
    path = workspace / "bomb.png"
    path.write_bytes(png_bytes(8, 8, declared=(60000, 60000)))
    reply = hub.call("read_file", path=str(path))
    assert reply.is_error
    assert reply.images == []
    assert f"Cannot show {path} on device test" in reply.text
    assert "60000x60000 pixels" in reply.text
    assert "50 megapixels" in reply.text


@pytest.mark.parametrize(
    "data",
    [
        b"\x89PNG\r\n\x1a\n" + b"\x00garbage" * 20,
        b"just some text, not an image\n",
        fixture_bytes("images/testcard.jpg")[:3000],
    ],
    ids=["garbage", "text", "truncated-jpeg"],
)
def test_a_corrupt_image_is_an_error_not_a_crash(hub, workspace, data):
    path = workspace / "broken.jpg"
    path.write_bytes(data)
    reply = hub.call("read_file", path=str(path))
    assert reply.is_error
    assert reply.images == []
    assert f"Cannot show {path} on device test" in reply.text
    assert "readable PNG, JPEG, GIF or WebP image" in reply.text
    assert hub.call("list_devices").is_error is False


# --- isUrl -----------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def image_web():
    routes = {
        "/pic.png": (200, "image/png", fixture_bytes("images/testcard.png")),
        "/avatar": (200, "image/jpeg", fixture_bytes("images/testcard.jpg")),
        "/photo": (200, "image/png", png_bytes(300, 200, noise=True)),
    }
    with serve_routes(routes) as base:
        yield base


def test_an_image_url_is_fetched_on_the_device_and_shown(hub, image_web):
    reply = hub.call("read_file", path=f"{image_web}/pic.png", isUrl=True)
    assert only_image(reply) == ("image/png", fixture_bytes("images/testcard.png"))
    assert reply.text == f"[Image {image_web}/pic.png on device test: PNG, 2,687 bytes, 320x240 pixels; shown as is]"


def test_an_image_url_without_an_extension_is_known_by_its_content_type(hub, image_web):
    reply = hub.call("read_file", path=f"{image_web}/avatar", isUrl=True)
    assert only_image(reply)[0] == "image/jpeg"


def test_an_image_url_larger_than_the_text_fetch_is_fetched_whole(make_hub, real_agent, image_web):
    hub = make_hub(real_agent, response_chars=4000)
    reply = hub.call("read_file", path=f"{image_web}/photo", isUrl=True)
    mime, data = only_image(reply)
    assert "PNG, 180," in reply.text or "300x200 pixels" in reply.text
    assert "300x200 pixels; downscaled to" in reply.text
    assert len(reply.text) + len(base64.b64encode(data)) <= 4000


# --- read_multiple_files ---------------------------------------------------------------------------


def test_read_multiple_files_shows_images_in_order_with_the_text_files(hub, workspace):
    notes, pic, missing = workspace / "notes.txt", put_fixture(workspace, "images/testcard.png"), workspace / "x.png"
    notes.write_text("one\ntwo\n")
    reply = hub.call("read_multiple_files", paths=[str(pic), str(missing), str(notes)])
    assert not reply.is_error
    kinds = [block.type for block in reply.content]
    assert kinds == ["text", "image", "text"]
    first, last = reply.content[0].text, reply.content[2].text
    assert first.startswith("Read 2 of 3 files; 1 failed.\n\n")
    assert first.endswith(f"--- {pic} ---\n[Image {pic} on device test: PNG, 2,687 bytes, 320x240 pixels; shown as is]")
    assert last.startswith(f"--- {missing} ---\nError: ")
    assert f"--- {notes} ---\n[Reading 2 lines from start (total: 2 lines, 0 remaining)]\none\ntwo" in last
    assert reply.images == [("image/png", fixture_bytes("images/testcard.png"))]


def test_read_multiple_files_shares_the_budget_between_images(hub, workspace):
    paths = []
    for i in range(3):
        path = workspace / f"noise{i}.png"
        path.write_bytes(png_bytes(900, 600, noise=True))
        paths.append(str(path))
    reply = hub.call("read_multiple_files", paths=paths)
    assert not reply.is_error
    assert len(reply.images) == 3
    total = sum(len(block.text) if block.type == "text" else len(block.data) for block in reply.content)
    assert total <= 100_000
    assert "Truncated by the Ubique hub" not in reply.text


def test_read_multiple_files_reports_a_corrupt_image_inline(hub, workspace):
    good, bad = put_fixture(workspace, "images/testcard.webp"), workspace / "bad.gif"
    bad.write_bytes(b"GIF89a broken")
    reply = hub.call("read_multiple_files", paths=[str(bad), str(good)])
    assert not reply.is_error
    assert reply.text.startswith("Read 1 of 2 files; 1 failed.")
    assert f"--- {bad} ---\nError: Cannot show {bad} on device test" in reply.text
    assert reply.images == [("image/webp", fixture_bytes("images/testcard.webp"))]


# --- the worker's result is checked before it is shown ----------------------------------------------


GOOD = {
    "format": "PNG",
    "width": 4,
    "height": 4,
    "animated": False,
    "shown_format": "PNG",
    "shown_width": 4,
    "shown_height": 4,
    "reencoded": False,
}


@pytest.mark.parametrize(
    "data",
    [
        None,
        ["PNG"],
        {key: value for key, value in GOOD.items() if key != "animated"},
        GOOD | {"extra": 1},
        GOOD | {"width": "4"},
        GOOD | {"width": True},
        GOOD | {"animated": 1},
        GOOD | {"format": "BMP"},
        GOOD | {"shown_format": "TIFF"},
    ],
    ids=["none", "list", "missing", "extra", "string", "bool-for-int", "int-for-bool", "format", "shown-format"],
)
def test_a_malformed_converter_report_is_refused(data):
    from ubique_hub.documents.images import parse_shown
    from ubique_hub.documents.types import SandboxError

    with pytest.raises(SandboxError, match="invalid result"):
        parse_shown(data)


@pytest.mark.parametrize(
    "files",
    [{}, {"image": "not bytes"}, {"image": b"\x89PNG\r\n\x1a\n" + b"x" * 100}, {"image": b"GIF89a not a png"}],
    ids=["missing", "text", "too-big", "wrong-signature"],
)
def test_converter_bytes_that_do_not_fit_or_lie_about_their_format_are_refused(files):
    from ubique_hub.documents.images import check_result
    from ubique_hub.documents.types import Converted, SandboxError

    with pytest.raises(SandboxError, match="invalid result"):
        check_result(Converted(data=GOOD, files=files), max_bytes=50)


def test_image_content_builds_a_block_from_checked_bytes():
    from ubique_hub.documents.images import image_content

    block = image_content(b"\xff\xd8\xff\xe0 jpeg", "JPEG", max_bytes=50)
    assert (block.type, block.mime_type, base64.b64decode(block.data)) == ("image", "image/jpeg", b"\xff\xd8\xff\xe0 jpeg")


@pytest.mark.parametrize(
    ("image", "fmt", "max_bytes"),
    [
        ("\xff\xd8\xff text", "JPEG", 50),
        (b"\xff\xd8\xff" + b"x" * 60, "JPEG", 50),
        (b"\x89PNG\r\n\x1a\n", "JPEG", 50),
        (b"\x89PNG\r\n\x1a\n", "BMP", 50),
    ],
    ids=["not-bytes", "too-big", "wrong-signature", "unknown-format"],
)
def test_image_content_refuses_bytes_that_do_not_fit_or_lie(image, fmt, max_bytes):
    from ubique_hub.documents.images import image_content
    from ubique_hub.documents.types import SandboxError

    with pytest.raises(SandboxError, match="invalid result"):
        image_content(image, fmt, max_bytes=max_bytes)


def test_a_converter_result_that_checks_out_is_kept():
    from ubique_hub.documents.images import check_result
    from ubique_hub.documents.types import Converted

    shown, block, size = check_result(Converted(data=GOOD, files={"image": b"\x89PNG\r\n\x1a\nok"}), max_bytes=50)
    assert (shown.mime_type, block.mime_type, size) == ("image/png", "image/png", 10)
    assert base64.b64decode(block.data) == b"\x89PNG\r\n\x1a\nok"


# --- the audit log and the logs keep a marker, never the base64 -------------------------------------


def test_the_audit_and_the_log_hold_a_marker_instead_of_the_image(make_hub, real_agent, workspace, caplog):
    caplog.set_level(logging.DEBUG)
    hub = make_hub(real_agent)
    path = put_fixture(workspace, "images/testcard.jpg")
    reply = hub.call("read_file", path=str(path))
    encoded = base64.b64encode(only_image(reply)[1]).decode()
    database = sqlite3.connect(hub.settings.state_dir / "audit.sqlite3")
    try:
        rows = database.execute("SELECT * FROM calls WHERE tool = 'read_file'").fetchall()
    finally:
        database.close()
    stored = " ".join(str(value) for row in rows for value in row)
    assert f"[image/jpeg image, {len(encoded)} base64 characters]" in stored
    assert encoded[:200] not in stored
    assert encoded[:200] not in caplog.text
