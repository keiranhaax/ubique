"""The image converter. It runs only inside the sandbox worker, which is why this module imports Pillow at
the top: the hub process never imports it (images.py calls it by name through sandbox.run_job).

render_image(inputs={"image": bytes}, params={"max_bytes": int, "max_side": int}) decodes a PNG, JPEG,
GIF or WebP image and returns it as at most max_bytes bytes:

- Only those four decoders are allowed; anything else, or damaged data, is a ConversionError.
- Decompression bombs: the pixel count from the header is checked before any pixel is decoded (at most
  MAX_PIXELS). A JPEG is decoded at a reduced scale first (Pillow's draft mode), so a large photo costs
  the memory of its reduced size.
- Animation (GIF, WebP, APNG): only the first frame is shown, re-encoded as a still image.
- An image within max_bytes and max_side, with one frame and a plain colour mode, is returned unchanged
  (after a full decode, so a damaged file is never passed on). Anything else is turned upright by its EXIF orientation,
  converted to RGB (JPEG) or RGBA (WebP, which keeps transparency), scaled to max_side on its longer side
  and shrunk further until the encoding fits.
"""

import io
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageOps

from ubique_hub.documents.types import ConversionError, Converted

FORMATS = ("PNG", "JPEG", "GIF", "WEBP")
MAX_PIXELS = 50_000_000
"""The most pixels an image may have (a 8,660 x 5,773 photo), checked before decoding. Decoded as RGBA
that is 200 MB; with one more full-size copy for a palette image, that stays inside the worker's 768 MiB
address-space limit (sandbox.Limits.memory_bytes)."""
PLAIN_MODES = frozenset({"1", "L", "LA", "P", "RGB", "RGBA"})
"""Colour modes a viewer shows as they are; CMYK, 16-bit and the like are re-encoded."""
ALPHA_MODES = frozenset({"RGBA", "LA", "PA", "RGBa", "La"})
RESIZABLE_MODES = frozenset({"L", "LA", "RGB", "RGBA", "CMYK", "I", "F"})
"""Modes Pillow scales with LANCZOS; palette, 1-bit and 16-bit images are converted to RGB(A) first."""
MIN_SIDE = 16
MAX_ATTEMPTS = 8
JPEG_QUALITY = 80
WEBP_QUALITY = 75

Image.MAX_IMAGE_PIXELS = None
"""Pillow's own bomb check (a warning, then an error at twice its limit) is replaced by check_pixels,
which runs at the same point, before decoding, with a lower limit and the JPEG draft scale applied."""

UNREADABLE = "it is not a readable PNG, JPEG, GIF or WebP image ({reason})."
DECODE_ERRORS = (OSError, SyntaxError, ValueError, EOFError, TypeError, IndexError, KeyError)


@dataclass(frozen=True)
class Facts:
    format: str
    width: int
    height: int
    animated: bool


def render_image(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    data = inputs["image"]
    max_bytes, max_side = int(params["max_bytes"]), int(params["max_side"])
    with open_image(data) as image:
        facts = read_facts(image)
        decode(image, facts, max_side)
        if as_is(facts, image.mode, len(data), max_bytes, max_side):
            return result(facts, data, facts.format, (facts.width, facts.height), reencoded=False)
        shown = prepare(image, max_side)
    encoded, fmt, size = fit(shown, max_bytes)
    return result(facts, encoded, fmt, size, reencoded=True)


def open_image(data: bytes) -> Image.Image:
    try:
        return Image.open(io.BytesIO(data), formats=FORMATS)
    except DECODE_ERRORS:
        raise ConversionError(UNREADABLE.format(reason="its format is not recognised")) from None


def read_facts(image: Image.Image) -> Facts:
    """Format, header dimensions and animation, before any pixel is decoded. The pixel limit is checked
    here for every format but JPEG, whose decode() checks the draft scale instead."""
    width, height = image.size
    fmt = str(image.format)
    if fmt != "JPEG":
        check_pixels(width, height, image.size)
    try:
        animated = bool(getattr(image, "is_animated", False))
    except DECODE_ERRORS:
        raise ConversionError(UNREADABLE.format(reason="its frames are damaged")) from None
    return Facts(fmt, width, height, animated)


def check_pixels(width: int, height: int, decoded: tuple[int, int]) -> None:
    """Refuse an image (width x height in its header) whose decoded size would pass MAX_PIXELS."""
    if decoded[0] * decoded[1] > MAX_PIXELS:
        raise ConversionError(
            f"it is {width}x{height} pixels ({width * height / 1e6:,.0f} megapixels); the hub shows images of at "
            f"most {MAX_PIXELS // 1_000_000} megapixels. Scale it down on the device first."
        )


def decode(image: Image.Image, facts: Facts, max_side: int) -> None:
    """Decode the first frame; a JPEG at the smallest draft scale that still covers max_side."""
    if facts.format == "JPEG":
        image.draft("RGB", (max_side, max_side))
        check_pixels(facts.width, facts.height, image.size)
    try:
        image.load()
    except DECODE_ERRORS:
        raise ConversionError(UNREADABLE.format(reason="its data is damaged or cut short")) from None


def as_is(facts: Facts, mode: str, size: int, max_bytes: int, max_side: int) -> bool:
    """Whether the original bytes can be shown unchanged: small enough in bytes and in pixels (a viewer
    may refuse a long side over 8000 px even when the file is tiny), one frame, a plain colour mode."""
    small = size <= max_bytes and max(facts.width, facts.height) <= max_side
    return small and not facts.animated and mode in PLAIN_MODES


def prepare(image: Image.Image, max_side: int) -> Image.Image:
    """Upright, RGB or RGBA, at most max_side on the longer side. It is scaled down first, in place, so
    only one full-size copy of a large image is ever in memory (and none for one in a resizable mode)."""
    mode = "RGBA" if has_alpha(image) else "RGB"
    if image.mode not in RESIZABLE_MODES:
        image = image.convert(mode)
    image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    return ImageOps.exif_transpose(image).convert(mode)


def has_alpha(image: Image.Image) -> bool:
    return image.mode in ALPHA_MODES or "transparency" in image.info


def fit(image: Image.Image, max_bytes: int) -> tuple[bytes, str, tuple[int, int]]:
    """Encode image (JPEG for RGB, WebP for RGBA), shrinking it until the bytes fit; returns the bytes,
    the format and the size shown."""
    fmt = "WEBP" if image.mode == "RGBA" else "JPEG"
    candidate: Image.Image | None = image
    for _ in range(MAX_ATTEMPTS):
        if candidate is None:
            break
        encoded = encode(candidate, fmt)
        if len(encoded) <= max_bytes:
            return encoded, fmt, candidate.size
        candidate = smaller(image, candidate.size, len(encoded), max_bytes)
    raise ConversionError(f"it could not be made small enough to show (at most {max_bytes:,} bytes).")


def smaller(base: Image.Image, size: tuple[int, int], got: int, want: int) -> Image.Image | None:
    """base resized below size, by the factor the last encoding suggests; None below MIN_SIDE."""
    scale = min(0.9, max(0.5, 0.95 * (want / got) ** 0.5))
    width, height = max(1, round(size[0] * scale)), max(1, round(size[1] * scale))
    if max(width, height) < MIN_SIDE:
        return None
    return base.resize((width, height), Image.Resampling.LANCZOS)


def encode(image: Image.Image, fmt: str) -> bytes:
    out = io.BytesIO()
    if fmt == "JPEG":
        image.save(out, "JPEG", quality=JPEG_QUALITY)
    else:
        image.save(out, "WEBP", quality=WEBP_QUALITY, method=4)
    return out.getvalue()


def result(facts: Facts, image: bytes, fmt: str, size: tuple[int, int], *, reencoded: bool) -> Converted:
    data = {
        "format": facts.format,
        "width": facts.width,
        "height": facts.height,
        "animated": facts.animated,
        "shown_format": fmt,
        "shown_width": size[0],
        "shown_height": size[1],
        "reencoded": reencoded,
    }
    return Converted(data=data, files={"image": image})
