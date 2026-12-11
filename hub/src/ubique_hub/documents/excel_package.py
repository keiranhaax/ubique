"""Excel packages (.xlsx, .xlsm) inside the sandbox worker: open the ZIP with limits, find the workbook and
its sheets through the package relationships, read parts, and write a new package in which only some parts
change. Every part not changed is copied as it is, so charts, images, pivot tables, macros and anything
else this module does not understand survive.

Limits (checked on the sizes the ZIP declares, which zipfile enforces while it unpacks): at most
MAX_ENTRIES parts, MAX_PART_BYTES per part, MAX_TOTAL_BYTES in all, and MAX_TREE_BYTES for a part parsed
as a whole tree (workbook, relationships, content types, styles, tables, pivot tables). Sheets and shared
strings are streamed.
"""

import io
import posixpath
import shutil
import zipfile
import zlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import IO, Any

from ubique_hub.documents import excel_xml as xml
from ubique_hub.documents.excel_refs import SHEET_KINDS
from ubique_hub.documents.types import ConversionError

MiB = 1 << 20
MAX_ENTRIES = 10_000
MAX_PART_BYTES = 256 * MiB
MAX_TOTAL_BYTES = 1024 * MiB
MAX_TREE_BYTES = 32 * MiB

CFB_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
ENCRYPTION_STREAM = "EncryptionInfo".encode("utf-16-le")

ENCRYPTED = (
    "it is encrypted with a password, and Ubique cannot open encrypted workbooks. Save a copy without a "
    "password (in Excel: File > Info > Protect Workbook > Encrypt with Password, then clear it) and use that."
)
OLD_BINARY = (
    "it is an older binary Office file (such as an .xls workbook saved with an .xlsx name), not an .xlsx or "
    "a .xlsm workbook. Convert it to .xlsx first, for example with start_process: soffice --headless "
    "--convert-to xlsx FILE."
)
NOT_ZIP = "it is not a ZIP package: the file is damaged, cut short, or another format with an Excel name"
ODS = (
    "it is an OpenDocument spreadsheet (.ods), not an .xlsx or .xlsm workbook. Convert it first, for example "
    "with start_process: soffice --headless --convert-to xlsx FILE."
)
XLSB = "it is a binary workbook (.xlsb), which Ubique does not read. Save it as .xlsx in Excel first."


@dataclass(frozen=True)
class Rel:
    id: str
    type: str
    """The last segment of the relationship type, e.g. "worksheet", "styles", "vbaProject"."""
    target: str
    """The part it points to, as a ZIP name ("xl/worksheets/sheet1.xml"); "" when external or outside."""


@dataclass(frozen=True)
class Sheet:
    name: str
    kind: str
    """The relationship type: "worksheet", "chartsheet", ... ("" when the relationship is missing)."""
    part: str
    hidden: bool
    index: int

    @property
    def label(self) -> str:
        return SHEET_KINDS.get(self.kind, "sheet of an unknown kind")


class Package:
    """An opened workbook package. Construct it with open_package."""

    def __init__(self, archive: zipfile.ZipFile, infos: dict[str, zipfile.ZipInfo]):
        self.archive = archive
        self.infos = infos
        self._rels: dict[str, list[Rel]] = {}
        self.workbook = ""
        self.date1904 = False
        self.sheets: list[Sheet] = []

    def has(self, part: str) -> bool:
        return part in self.infos

    def read(self, part: str, limit: int | None = None) -> bytes:
        info = self.infos.get(part)
        if info is None:
            raise xml.damaged(f"the part {part} is missing")
        cap = MAX_TREE_BYTES if limit is None else limit
        if info.file_size > cap:
            raise ConversionError(
                f"it is too large to change here: its part {part} unpacks to {info.file_size:,} bytes, and the "
                f"limit for that part is {cap:,}"
            )
        with self.open(part) as source:
            return source.read()

    def open(self, part: str) -> IO[bytes]:
        try:
            return self.archive.open(self.infos[part])
        except KeyError:
            raise xml.damaged(f"the part {part} is missing") from None

    def tree(self, part: str) -> Any:
        return xml.parse(self.read(part), part)

    def rels(self, part: str) -> list[Rel]:
        """The relationships of part ("" for the package's own)."""
        if part not in self._rels:
            self._rels[part] = load_rels(self, part)
        return self._rels[part]

    def rel(self, part: str, kind: str) -> Rel | None:
        return next((rel for rel in self.rels(part) if rel.type == kind and rel.target), None)

    def worksheets(self) -> list[Sheet]:
        return [sheet for sheet in self.sheets if sheet.kind == "worksheet"]

    def has_macros(self) -> bool:
        return self.rel(self.workbook, "vbaProject") is not None or any(n.endswith("vbaProject.bin") for n in self.infos)


def open_package(data: bytes) -> Package:
    """The package in data, with its workbook and sheet list loaded; ConversionError for anything that is
    not a readable .xlsx/.xlsm workbook."""
    refuse_binary_office(data)
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError, EOFError, OSError):
        raise xml.damaged(NOT_ZIP) from None
    package = Package(archive, checked_entries(archive.infolist()))
    refuse_opendocument(package)
    load_workbook(package)
    return package


def refuse_binary_office(data: bytes) -> None:
    if data.startswith(CFB_MAGIC):
        raise ConversionError(ENCRYPTED if ENCRYPTION_STREAM in data else OLD_BINARY)


def checked_entries(infos: list[zipfile.ZipInfo]) -> dict[str, zipfile.ZipInfo]:
    if len(infos) > MAX_ENTRIES:
        raise xml.damaged(f"it has {len(infos):,} parts; the limit is {MAX_ENTRIES:,}")
    entries: dict[str, zipfile.ZipInfo] = {}
    for info in infos:
        check_entry(info, entries)
        entries[info.filename] = info
    total = sum(info.file_size for info in infos)
    if total > MAX_TOTAL_BYTES:
        raise xml.damaged(f"its parts would unpack to {total:,} bytes in all; the limit is {MAX_TOTAL_BYTES:,}")
    return entries


def check_entry(info: zipfile.ZipInfo, seen: Mapping[str, zipfile.ZipInfo]) -> None:
    name = info.filename
    if name in seen:
        raise xml.damaged(f"the part {name} appears twice")
    if info.flag_bits & 0x1:
        raise xml.damaged(f"the part {name} is encrypted")
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise xml.damaged(f"the part {name} uses compression method {info.compress_type}, which Office never writes")
    if info.file_size > MAX_PART_BYTES:
        raise xml.damaged(f"its part {name} would unpack to {info.file_size:,} bytes; the limit is {MAX_PART_BYTES:,}")


def refuse_opendocument(package: Package) -> None:
    if package.has("mimetype") and package.read("mimetype", 1024).startswith(b"application/vnd.oasis.opendocument"):
        raise ConversionError(ODS)


def rels_part(part: str) -> str:
    folder, name = posixpath.split(part)
    return posixpath.join(folder, "_rels", f"{name}.rels")


def load_rels(package: Package, part: str) -> list[Rel]:
    name = rels_part(part)
    if not package.has(name):
        return []
    root = package.tree(name)
    return [parse_rel(item, part) for item in xml.children(root, "Relationship")]


def parse_rel(item: Any, source: str) -> Rel:
    target = "" if item.get("TargetMode") == "External" else resolve(source, item.get("Target") or "")
    return Rel(item.get("Id") or "", (item.get("Type") or "").rsplit("/", 1)[-1], target)


def resolve(source: str, target: str) -> str:
    """A relationship target as a ZIP name, relative to the source part's folder; "" if it leaves the
    package."""
    if target.startswith("/"):
        joined = target.lstrip("/")
    else:
        joined = posixpath.join(posixpath.dirname(source), target)
    normal = posixpath.normpath(joined)
    return "" if normal.startswith("..") or normal == "." else normal


def load_workbook(package: Package) -> None:
    office = package.rel("", "officeDocument")
    if office is None:
        raise xml.damaged("it has no workbook part, so it is not an .xlsx or .xlsm file")
    if office.target.endswith(".bin"):
        raise ConversionError(XLSB)
    root = package.tree(office.target)
    if xml.local(root) != "workbook":
        raise xml.damaged(f"{office.target} is not a workbook")
    package.workbook = office.target
    flag = (xml.child(root, "workbookPr").get("date1904") if xml.child(root, "workbookPr") is not None else None) or ""
    package.date1904 = flag.lower() in ("1", "true")
    package.sheets = list(parse_sheets(package, root))


def parse_sheets(package: Package, root: Any) -> Iterable[Sheet]:
    by_id = {rel.id: rel for rel in package.rels(package.workbook)}
    for index, item in enumerate(xml.children(xml.child(root, "sheets"), "sheet")):
        rel = by_id.get(xml.rel_id(item))
        name = item.get("name")
        if not name:
            raise xml.damaged("a sheet in the workbook has no name")
        kind, part = (rel.type, rel.target) if rel else ("", "")
        yield Sheet(name, kind, part, item.get("state") in ("hidden", "veryHidden"), index)


# --- writing ---------------------------------------------------------------------------------------------


def save(
    package: Package,
    replaced: Mapping[str, bytes],
    removed: Iterable[str] = (),
    added: Iterable[tuple[str, bytes]] = (),
) -> bytes:
    """A new package: every part of the old one in its order, with replaced parts' new bytes, removed
    parts left out and added parts at the end."""
    gone = set(removed)
    out = io.BytesIO()
    try:
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as new:
            for name, info in package.infos.items():
                if name not in gone:
                    copy_part(package, new, info, replaced.get(name))
            for name, data in added:
                new.writestr(new_info(name), data)
    except (zipfile.BadZipFile, zlib.error, EOFError):
        raise xml.damaged("one of its parts is corrupt (its checksum does not match)") from None
    return out.getvalue()


def new_info(name: str, like: zipfile.ZipInfo | None = None) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=like.date_time if like else (1980, 1, 1, 0, 0, 0))
    info.compress_type = like.compress_type if like else zipfile.ZIP_DEFLATED
    info.external_attr = like.external_attr if like else 0o600 << 16
    return info


def copy_part(package: Package, new: zipfile.ZipFile, info: zipfile.ZipInfo, data: bytes | None) -> None:
    if data is not None:
        new.writestr(new_info(info.filename, info), data)
        return
    with package.open(info.filename) as source, new.open(new_info(info.filename, info), "w", force_zip64=True) as target:
        shutil.copyfileobj(source, target, MiB)
