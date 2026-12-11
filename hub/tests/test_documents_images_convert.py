"""The image converter (ubique_hub.documents.images_convert.render_image) called directly, without the
sandbox: decoding, the decompression-bomb guard, animation, EXIF orientation and fitting a byte budget.
test_documents_images.py runs the same converter through MCP and the real sandbox."""

import io

import pytest
from PIL import Image

from conftest import fixture_bytes, png_bytes
from ubique_hub.documents.images_convert import MAX_PIXELS, render_image
from ubique_hub.documents.types import ConversionError

PARAMS = {"max_bytes": 56_000, "max_side": 1568}


def encode(image: Image.Image, fmt: str, **options) -> bytes:
    out = io.BytesIO()
    image.save(out, fmt, **options)
    return out.getvalue()


def decoded(data: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(data))
    image.load()
    return image


def test_a_small_standard_image_is_returned_unchanged():
    data = fixture_bytes("images/testcard.png")
    result = render_image({"image": data}, PARAMS)
    assert result.files == {"image": data}
    assert result.data == {
        "format": "PNG",
        "width": 320,
        "height": 240,
        "animated": False,
        "shown_format": "PNG",
        "shown_width": 320,
        "shown_height": 240,
        "reencoded": False,
    }


def test_a_tiny_file_with_a_long_side_is_still_downscaled():
    data = png_bytes(9000, 40)
    assert len(data) < 2000
    result = render_image({"image": data}, PARAMS)
    assert result.data["reencoded"] is True
    assert (result.data["shown_width"], result.data["shown_height"]) == (1568, 7)


def test_a_large_image_is_downscaled_and_re_encoded_within_the_byte_budget():
    data = png_bytes(3000, 400, noise=True)
    result = render_image({"image": data}, PARAMS)
    shown = result.files["image"]
    assert len(shown) <= PARAMS["max_bytes"]
    image = decoded(shown)
    assert image.format == "JPEG"
    assert max(image.size) <= 1568
    assert result.data["reencoded"] is True
    assert (result.data["shown_width"], result.data["shown_height"]) == image.size
    assert (result.data["width"], result.data["height"]) == (3000, 400)


def test_a_tight_budget_shrinks_the_image_until_it_fits():
    data = fixture_bytes("images/testcard.jpg")
    result = render_image({"image": data}, {"max_bytes": 3000, "max_side": 1568})
    assert len(result.files["image"]) <= 3000
    assert result.data["shown_width"] < 320


def test_an_image_that_cannot_fit_is_a_conversion_error():
    with pytest.raises(ConversionError, match="could not be made small enough"):
        render_image({"image": png_bytes(400, 400, noise=True)}, {"max_bytes": 60, "max_side": 1568})


def test_transparency_survives_as_webp():
    data = png_bytes(800, 600, noise=True, alpha=True)
    result = render_image({"image": data}, PARAMS)
    image = decoded(result.files["image"])
    assert (image.format, image.mode) == ("WEBP", "RGBA")


def test_an_animated_gif_becomes_its_first_frame():
    result = render_image({"image": fixture_bytes("images/animated.gif")}, PARAMS)
    image = decoded(result.files["image"])
    assert result.data["animated"] is True
    assert result.data["reencoded"] is True
    assert getattr(image, "n_frames", 1) == 1
    assert image.size == (96, 72)


def test_a_cmyk_jpeg_is_re_encoded_as_rgb():
    data = encode(Image.new("CMYK", (40, 30), (0, 100, 200, 0)), "JPEG")
    result = render_image({"image": data}, PARAMS)
    assert decoded(result.files["image"]).mode == "RGB"
    assert result.data["reencoded"] is True


def test_exif_orientation_is_applied_when_re_encoding():
    exif = Image.Exif()
    exif[0x0112] = 6  # rotate 90 degrees clockwise to display
    data = encode(Image.effect_noise((400, 200), 60).convert("RGB"), "JPEG", exif=exif, quality=95)
    result = render_image({"image": data}, {"max_bytes": len(data) - 1, "max_side": 1568})
    assert decoded(result.files["image"]).size == (200, 400)


def test_a_decompression_bomb_is_refused_before_decoding():
    bomb = png_bytes(4, 4, declared=(60000, 60000))
    with pytest.raises(ConversionError, match=r"60000x60000 pixels.*at most 50 megapixels"):
        render_image({"image": bomb}, PARAMS)
    assert MAX_PIXELS == 50_000_000


def test_a_huge_jpeg_is_decoded_at_a_reduced_scale():
    data = encode(Image.new("L", (9000, 6000), 128), "JPEG", quality=30)
    result = render_image({"image": data}, PARAMS)
    assert (result.data["width"], result.data["height"]) == (9000, 6000)
    assert max(result.data["shown_width"], result.data["shown_height"]) <= 1568


@pytest.mark.parametrize(
    "data",
    [
        b"\x89PNG\r\n\x1a\n" + b"\x00garbage" * 20,
        b"plain text",
        fixture_bytes("images/testcard.jpg")[:3000],
        encode(Image.new("RGB", (8, 8)), "BMP"),
        encode(Image.new("RGB", (8, 8)), "TIFF"),
    ],
    ids=["garbage", "text", "truncated", "bmp", "tiff"],
)
def test_anything_but_a_readable_png_jpeg_gif_or_webp_is_a_conversion_error(data):
    with pytest.raises(ConversionError, match="readable PNG, JPEG, GIF or WebP image"):
        render_image({"image": data}, PARAMS)
