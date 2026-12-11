"""The DOCX package for the converters (worker side): the ZIP opened with limits, its parts, their
relationships (OPC), and repacking with only the changed parts rewritten.

Limits: a document is at most 16 MiB on the wire (transfer.MAX_DOCUMENT_BYTES), but a ZIP can claim to
unpack to anything. The central directory's sizes are checked before anything is unpacked (MAX_PARTS,
MAX_TOTAL_BYTES), every read is capped (MAX_PART_BYTES for an XML part), and zipfile itself stops at the
declared size and checks the CRC, so a part that lies about its size is caught as damaged. An encrypted
document (an OLE container, which is also what a legacy .doc is) and encrypted ZIP entries are refused
with a message saying so.

Repacking copies every other part's bytes unchanged (decompressed and compressed again with its own
method, so the parts are byte for byte the same; the ZIP's compressed bytes may differ), in the same
order, with the same names, times and attributes, and keeps the archive comment.
"""

import io
import lzma
import posixpath
import shutil
import zipfile
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import unquote

from lxml import etree

from ubique_hub.documents.docx_xml import parse
from ubique_hub.documents.types import ConversionError

KiB, MiB = 1 << 10, 1 << 20
MAX_PARTS = 5000
"""Parts (ZIP entries) a package may have; Word writes a few dozen, a document with many images hundreds."""
MAX_TOTAL_BYTES = 256 * MiB
"""All parts together, unpacked. Repacking streams them one at a time, so this bounds time, not memory."""
MAX_PART_BYTES = 48 * MiB
"""One XML part, unpacked: about a 2,000-page document. lxml's tree for it stays well inside the worker's
768 MiB of address space."""
OLE_MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")
PACKAGE_RELATIONSHIPS = "http://schemas.openxmlformats.org/package/2006/relationships"
RELATIONSHIP = f"{{{PACKAGE_RELATIONSHIPS}}}Relationship"
KEPT_METHODS = (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)

OPEN_ERRORS = (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError, OSError, EOFError, NotImplementedError, OverflowError)
READ_ERRORS = (zipfile.BadZipFile, zlib.error, lzma.LZMAError, EOFError, NotImplementedError, RuntimeError, ValueError, OSError, OverflowError)

NOT_ZIP = "it is not a readable DOCX file: it is not a ZIP package, or it is damaged or cut short"
ENCRYPTED = (
    "it is encrypted with a password, or it is an old Word .doc file renamed to .docx. Ubique reads only "
    "unencrypted .docx files: remove the password in Word, or save the file as .docx, and try again"
)
ZIP_ENCRYPTED = "it is an encrypted ZIP archive, which Ubique cannot open"
TOO_MANY = "it has {count:,} parts, more than the {limit:,} Ubique opens"
TOO_BIG = "it would unpack to {total:,} bytes, more than the {limit} Ubique unpacks, so it was not opened (it may be a zip bomb)"
PART_TOO_BIG = "its part {name} unpacks to {size:,} bytes, more than the {limit} Ubique reads from one part (it may be a zip bomb)"
DUPLICATE = "it has two parts named {name}, which a valid package never has"
DAMAGED = "its part {name} is damaged ({reason})"
NO_MAIN = "it has no main document part (no officeDocument relationship and no word/document.xml)"
MAIN_MISSING = "its main document part {name} is missing"
MISSING = "its part {name} is missing"
TOO_LARGE_RESULT = "the changed document would be {size:,} bytes, more than the {limit:,} the hub writes back"


@dataclass(frozen=True)
class Relationship:
    id: str
    kind: str
    """The last segment of the relationship type: "officeDocument", "header", "image", ..."""
    target: str
    """The part name it points to, resolved from the source part, or the URL when external."""
    external: bool


def size_text(size: int) -> str:
    if size % MiB == 0:
        return f"{size // MiB} MiB"
    if size % KiB == 0:
        return f"{size // KiB} KiB"
    return f"{size:,} bytes"


def open_package(data: bytes) -> "Package":
    """The package in data, after its central directory passed the checks; ConversionError otherwise."""
    if data.startswith(OLE_MAGIC):
        raise ConversionError(ENCRYPTED)
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except OPEN_ERRORS:
        raise ConversionError(NOT_ZIP) from None
    check_entries(archive.infolist())
    return Package(archive)


def check_entries(infos: list[zipfile.ZipInfo]) -> None:
    if len(infos) > MAX_PARTS:
        raise ConversionError(TOO_MANY.format(count=len(infos), limit=MAX_PARTS))
    seen: set[str] = set()
    for info in infos:
        if info.flag_bits & 0x1:
            raise ConversionError(ZIP_ENCRYPTED)
        if info.filename.lower() in seen:
            raise ConversionError(DUPLICATE.format(name=info.filename))
        seen.add(info.filename.lower())
    total = sum(info.file_size for info in infos)
    if total > MAX_TOTAL_BYTES:
        raise ConversionError(TOO_BIG.format(total=total, limit=size_text(MAX_TOTAL_BYTES)))


class Package:
    def __init__(self, archive: zipfile.ZipFile):
        self.archive = archive
        self.infos = {info.filename.lower(): info for info in archive.infolist()}
        self.main = self.find_main()

    def has(self, name: str) -> bool:
        return name.lower() in self.infos

    def info(self, name: str) -> zipfile.ZipInfo:
        found = self.infos.get(name.lower())
        if found is None:
            raise ConversionError(MISSING.format(name=name))
        return found

    def read(self, name: str, limit: int = MAX_PART_BYTES) -> bytes:
        """A part's bytes, at most limit of them."""
        info = self.info(name)
        if info.file_size > limit:
            raise ConversionError(PART_TOO_BIG.format(name=info.filename, size=info.file_size, limit=size_text(limit)))
        try:
            with self.archive.open(info) as part:
                return part.read(limit + 1)
        except READ_ERRORS as e:
            raise ConversionError(DAMAGED.format(name=info.filename, reason=str(e)[:200])) from None

    def find_main(self) -> str:
        for rel in self.relationships(""):
            if rel.kind == "officeDocument" and not rel.external:
                if not self.has(rel.target):
                    raise ConversionError(MAIN_MISSING.format(name=rel.target))
                return self.info(rel.target).filename
        if self.has("word/document.xml"):
            return self.info("word/document.xml").filename
        raise ConversionError(NO_MAIN)

    def relationships(self, part: str) -> list[Relationship]:
        """The relationships of part ("" for the package itself), in their file's order."""
        name = rels_name(part)
        if not self.has(name):
            return []
        root = parse(self.info(name).filename, self.read(name))
        return [relationship(part, item) for item in root if item.tag == RELATIONSHIP]

    def repack(self, replaced: Mapping[str, bytes], *, added: Mapping[str, bytes] | None = None, max_bytes: int) -> bytes:
        """The package with the parts in replaced (by name) changed and the parts in added appended; every
        other part's bytes as they were."""
        out = io.BytesIO()
        changed = {name.lower(): data for name, data in replaced.items()}
        with zipfile.ZipFile(out, "w", allowZip64=True) as target:
            target.comment = self.archive.comment
            for info in self.archive.infolist():
                self.copy_part(target, info, changed.get(info.filename.lower()))
            stamp = self.info(self.main).date_time
            for name, data in (added or {}).items():
                target.writestr(zipfile.ZipInfo(name, stamp), data, compress_type=zipfile.ZIP_DEFLATED)
        size = out.tell()
        if size > max_bytes:
            raise ConversionError(TOO_LARGE_RESULT.format(size=size, limit=max_bytes))
        return out.getvalue()

    def copy_part(self, target: zipfile.ZipFile, info: zipfile.ZipInfo, data: bytes | None) -> None:
        clone = clone_info(info)
        if data is not None or info.is_dir():
            target.writestr(clone, b"" if data is None else data)
            return
        try:
            with self.archive.open(info) as source, target.open(clone, "w") as sink:
                shutil.copyfileobj(source, sink, MiB)
        except READ_ERRORS as e:
            raise ConversionError(DAMAGED.format(name=info.filename, reason=str(e)[:200])) from None


def clone_info(info: zipfile.ZipInfo) -> zipfile.ZipInfo:
    """A new entry with info's name, time, attributes and compression method (deflate for any method
    other than store and deflate)."""
    clone = zipfile.ZipInfo(info.filename, info.date_time)
    clone.compress_type = info.compress_type if info.compress_type in KEPT_METHODS else zipfile.ZIP_DEFLATED
    clone.external_attr = info.external_attr
    clone.create_system = info.create_system
    clone.comment = info.comment
    return clone


def rels_name(part: str) -> str:
    """The relationships part of part: word/document.xml -> word/_rels/document.xml.rels."""
    folder, base = posixpath.split(part)
    return posixpath.join(folder, "_rels", base + ".rels")


def relationship(part: str, item: etree._Element) -> Relationship:
    target = item.get("Target", "")
    external = item.get("TargetMode", "") == "External"
    kind = item.get("Type", "").rsplit("/", 1)[-1]
    return Relationship(item.get("Id", ""), kind, target if external else resolve(part, target), external)


def resolve(part: str, target: str) -> str:
    """A relationship target as a part name: relative to part's folder, or from the root after "/"."""
    path = target[1:] if target.startswith("/") else posixpath.join(posixpath.dirname(part), target)
    return posixpath.normpath(unquote(path))
