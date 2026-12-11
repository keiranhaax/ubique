"""The DOCX package layer, in-process (it runs inside the sandbox worker): opening the ZIP with limits,
relationships, and repacking with every part but the changed ones kept byte for byte.
"""

import io
import zipfile

import pytest

from ubique_hub.documents import docx_package
from ubique_hub.documents.docx_package import Relationship, open_package
from ubique_hub.documents.types import ConversionError

REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
PKG = "http://schemas.openxmlformats.org/package/2006/relationships"
W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def rels(*entries: tuple[str, str, str], external: str = "") -> bytes:
    items = "".join(f'<Relationship Id="{i}" Type="{REL}/{kind}" Target="{target}"/>' for i, kind, target in entries)
    if external:
        items += f'<Relationship Id="rIdX" Type="{REL}/hyperlink" Target="{external}" TargetMode="External"/>'
    return f'<?xml version="1.0"?><Relationships xmlns="{PKG}">{items}</Relationships>'.encode()


def make_zip(parts: dict[str, bytes], *, compression: int = zipfile.ZIP_DEFLATED, comment: bytes = b"") -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression) as z:
        z.comment = comment
        for name, data in parts.items():
            z.writestr(name, data)
    return out.getvalue()


DOCUMENT = f'<w:document xmlns:w="{W}"><w:body><w:p/></w:body></w:document>'.encode()


def minimal(**extra: bytes) -> dict[str, bytes]:
    return {
        "[Content_Types].xml": b"<Types/>",
        "_rels/.rels": rels(("rId1", "officeDocument", "word/document.xml")),
        "word/document.xml": DOCUMENT,
        **extra,
    }


# --- opening -----------------------------------------------------------------------------------------------


def test_the_main_part_comes_from_the_package_relationships():
    parts = minimal()
    parts["_rels/.rels"] = rels(("rId1", "officeDocument", "/word/main.xml"))
    parts["word/main.xml"] = parts.pop("word/document.xml")
    package = open_package(make_zip(parts))
    assert package.main == "word/main.xml"
    assert package.read("word/main.xml") == DOCUMENT


def test_without_package_relationships_word_document_xml_is_the_main_part():
    parts = minimal()
    del parts["_rels/.rels"]
    assert open_package(make_zip(parts)).main == "word/document.xml"


def test_a_package_without_a_document_is_refused():
    with pytest.raises(ConversionError, match="no main document part"):
        open_package(make_zip({"[Content_Types].xml": b"<Types/>"}))


def test_a_main_part_named_but_missing_is_refused():
    parts = minimal()
    del parts["word/document.xml"]
    with pytest.raises(ConversionError, match="main document part word/document.xml is missing"):
        open_package(make_zip(parts))


@pytest.mark.parametrize("data", [b"", b"plain text, not a zip", b"PK\x03\x04 truncated"])
def test_bytes_that_are_not_a_zip_are_refused(data):
    with pytest.raises(ConversionError, match="not a ZIP package, or it is damaged or cut short"):
        open_package(data)


def test_a_truncated_docx_is_refused():
    data = make_zip(minimal())
    with pytest.raises(ConversionError, match="damaged or cut short"):
        open_package(data[: len(data) // 2])


def test_an_encrypted_or_legacy_document_is_explained():
    with pytest.raises(ConversionError, match="encrypted with a password, or it is an old Word .doc file"):
        open_package(bytes.fromhex("d0cf11e0a1b11ae1") + b"\x00" * 512)


def test_a_zip_with_encrypted_entries_is_refused():
    data = bytearray(make_zip(minimal()))
    for signature in (b"PK\x03\x04", b"PK\x01\x02"):
        at = data.find(signature)
        while at != -1:
            flag_at = at + (6 if signature == b"PK\x03\x04" else 8)
            data[flag_at] |= 1
            at = data.find(signature, at + 4)
    with pytest.raises(ConversionError, match="encrypted ZIP"):
        open_package(bytes(data))


def test_two_parts_with_one_name_are_refused():
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, data in minimal().items():
            z.writestr(name, data)
        with pytest.warns(UserWarning):
            z.writestr("word/document.xml", b"<other/>")
    with pytest.raises(ConversionError, match="two parts named word/document.xml"):
        open_package(out.getvalue())


def test_too_many_parts_are_refused(monkeypatch):
    monkeypatch.setattr(docx_package, "MAX_PARTS", 3)
    with pytest.raises(ConversionError, match="4 parts, more than the 3"):
        open_package(make_zip(minimal(extra=b"x")))


def test_a_zip_bomb_is_refused_before_it_is_unpacked(monkeypatch):
    monkeypatch.setattr(docx_package, "MAX_TOTAL_BYTES", 1 << 20)
    data = make_zip(minimal(**{"word/media/fill.bin": b"\x00" * (2 << 20)}))
    assert len(data) < 20_000
    with pytest.raises(ConversionError, match=r"would unpack to 2,097,\d+ bytes, more than .*zip bomb"):
        open_package(data)


def test_a_part_too_large_to_read_is_refused():
    package = open_package(make_zip(minimal(**{"word/big.xml": b" " * 5000})))
    with pytest.raises(ConversionError, match="its part word/big.xml unpacks to 5,000 bytes, more than the 4 KiB"):
        package.read("word/big.xml", limit=4096)


def test_a_damaged_part_is_named():
    data = bytearray(make_zip(minimal(), compression=zipfile.ZIP_STORED))
    at = data.find(DOCUMENT)
    data[at + 10] ^= 0xFF
    package = open_package(bytes(data))
    with pytest.raises(ConversionError, match="its part word/document.xml is damaged"):
        package.read("word/document.xml")


def test_part_names_are_found_whatever_their_case():
    package = open_package(make_zip(minimal(**{"Word/Media/Image1.PNG": b"png"})))
    assert package.has("word/media/image1.png")
    assert package.read("word/media/image1.png") == b"png"


# --- relationships -----------------------------------------------------------------------------------------


def test_relationships_resolve_relative_absolute_encoded_and_external_targets():
    parts = minimal(
        **{
            "word/_rels/document.xml.rels": rels(
                ("rId1", "header", "header1.xml"),
                ("rId2", "image", "media/my%20pic.png"),
                ("rId3", "styles", "/word/styles.xml"),
                ("rId4", "customXml", "../customXml/item1.xml"),
                external="https://example.com/a b",
            )
        }
    )
    found = open_package(make_zip(parts)).relationships("word/document.xml")
    assert found == [
        Relationship("rId1", "header", "word/header1.xml", False),
        Relationship("rId2", "image", "word/media/my pic.png", False),
        Relationship("rId3", "styles", "word/styles.xml", False),
        Relationship("rId4", "customXml", "customXml/item1.xml", False),
        Relationship("rIdX", "hyperlink", "https://example.com/a b", True),
    ]


def test_a_part_without_relationships_has_none():
    assert open_package(make_zip(minimal())).relationships("word/document.xml") == []


def test_damaged_relationships_are_a_clear_error():
    parts = minimal(**{"word/_rels/document.xml.rels": b"<Relationships><oops></Relationships>"})
    with pytest.raises(ConversionError, match="word/_rels/document.xml.rels is not well-formed XML"):
        open_package(make_zip(parts)).relationships("word/document.xml")


# --- repacking -------------------------------------------------------------------------------------------------


def test_repacking_changes_only_the_given_parts_and_keeps_order_and_comment():
    parts = minimal(**{"word/media/image1.png": bytes(range(256)) * 40, "word/styles.xml": b"<styles/>"})
    data = make_zip(parts, comment=b"made by hand")
    package = open_package(data)
    new = package.repack({"word/document.xml": b"<changed/>"}, max_bytes=1 << 20)
    with zipfile.ZipFile(io.BytesIO(new)) as z:
        assert z.namelist() == list(parts)
        assert z.comment == b"made by hand"
        assert z.read("word/document.xml") == b"<changed/>"
        for name, content in parts.items():
            if name != "word/document.xml":
                assert z.read(name) == content
        assert z.testzip() is None


def test_repacking_can_add_parts_at_the_end():
    package = open_package(make_zip(minimal()))
    new = package.repack({}, added={"word/styles.xml": b"<styles/>"}, max_bytes=1 << 20)
    with zipfile.ZipFile(io.BytesIO(new)) as z:
        assert z.namelist()[-1] == "word/styles.xml"
        assert z.read("word/styles.xml") == b"<styles/>"


def test_repacking_keeps_stored_parts_stored():
    package = open_package(make_zip(minimal(), compression=zipfile.ZIP_STORED))
    new = package.repack({"word/document.xml": DOCUMENT + b" "}, max_bytes=1 << 20)
    with zipfile.ZipFile(io.BytesIO(new)) as z:
        assert {info.compress_type for info in z.infolist()} == {zipfile.ZIP_STORED}


def test_a_repacked_document_over_the_size_limit_is_refused():
    package = open_package(make_zip(minimal()))
    with pytest.raises(ConversionError, match="the changed document would be .* bytes, more than the 100"):
        package.repack({"word/document.xml": DOCUMENT}, max_bytes=100)
