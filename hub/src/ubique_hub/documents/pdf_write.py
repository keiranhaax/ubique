"""write_pdf: create a PDF from markdown, or write a new PDF made from an existing one with pages deleted and
inserted. A tool of its own, not a document format: write_file and edit_block send PDFs here
(pdf_read.write_pdf_note).

Hub side only. The hub checks the arguments (pdf_write_args), checks the target on the device before any
work, moves bytes (the original and source PDFs, images) from the agent into the sandbox, and writes the
result back through the agent. Markdown, HTML, CSS, images and PDFs are parsed only by the converters in
the sandbox: pdf_write_convert.create_pdf (WeasyPrint) and pdf_write_convert_pages.modify_pdf (pypdf).

A document whose markdown names images takes two jobs: the first finds the sources and asks for them, the
hub checks that the caller's markdown names each one (pdf_write_reply.needs: a worker asking for anything
else gets the call refused before anything loads), loads them from the device (pdf_write_assets), and the
second renders with their bytes. Images that cannot be loaded are listed in the reply; they never fail the
call.

A PDF over MAX_DOCUMENT_BYTES, which no Ubique tool could read back, is refused before anything is written.

Writing: a new file is created with ifMatch "absent", so a file that appeared in the meantime is not
replaced. The one replacement a caller can ask for (create, with the target named as both path and
outputPath) writes without a precondition.
"""

import posixpath
from collections.abc import Mapping
from typing import Any

from ubique_hub.documents import pdf_write_reply as reply
from ubique_hub.documents.pdf_write_args import Create, Delete, Insert, Modify, numbered, parse
from ubique_hub.documents.pdf_write_assets import Assets, load_assets, reason
from ubique_hub.documents.sandbox import run_job
from ubique_hub.documents.transfer import IF_ABSENT, MAX_DOCUMENT_BYTES, read_document, write_document
from ubique_hub.documents.types import ConversionError, Converted
from ubique_hub.errors import NotFound, PermissionDenied, PolicyDenied
from ubique_hub.files_common import FileToolError
from ubique_hub.tools import ToolCall, tool

CREATE = "pdf_write_convert.create_pdf"
MODIFY = "pdf_write_convert_pages.modify_pdf"
MAX_PDF_BYTES = 2 * MAX_DOCUMENT_BYTES
"""The original and every sourcePdfPath of one modify call together (32 MiB): with the images' 24 MiB this
stays inside the sandbox's 64 MiB of inputs."""

EXISTS = "{path} already exists on device {device}, so write_pdf did not replace it. Choose a new outputPath, for example {example!r}"
EXISTS_CREATE = EXISTS + ". To replace it, pass it as both path and outputPath."
EXISTS_MODIFY = EXISTS + ": the result of a modification always goes to a new file."
NO_FOLDER = "The folder of {path} does not exist on device {device}; create it with create_directory first."
TOO_LARGE = (
    "The PDF for {path} on device {device} would be {size:,} bytes, more than the {limit:,} bytes Ubique reads "
    "back as a document, so nothing was written. Use fewer pages or smaller images, or split it into several PDFs."
)
SOURCE_ERRORS = (NotFound, PolicyDenied, PermissionDenied, FileToolError)


@tool("write_pdf")
async def write_pdf(call: ToolCall) -> str:
    request = parse(call.arguments)
    if isinstance(request, Create):
        return await create(call, request)
    return await modify(call, request)


async def create(call: ToolCall, request: Create) -> str:
    device = call.client.device.id
    await check_target(call, request.target, None if request.replace else EXISTS_CREATE)
    inputs = {"content.md": request.markdown.encode("utf-8", "replace")}
    failure = f"Cannot create {request.target} on device {device}"
    converted, assets = await convert(call, CREATE, inputs, {"page": request.page.params()}, request.target, failure)
    result = reply.created(converted)
    written = await save(call, request.target, result.pdf, replace=request.replace)
    return reply.created_message(
        request.target, device, len(result.pdf), result, assets.missing + result.missing,
        replaced=not written.get("created", True), unused_path=request.unused_path,
    )


async def modify(call: ToolCall, request: Modify) -> str:
    device = call.client.device.id
    await check_target(call, request.target, EXISTS_MODIFY)
    inputs, operations = await gather_inputs(call, request)
    failure = f"Cannot modify {request.source} on device {device}"
    converted, assets = await convert(call, MODIFY, inputs, {"operations": operations}, request.target, failure)
    result = reply.modified(converted, len(request.operations))
    await save(call, request.target, result.pdf, replace=False)
    missing = assets.missing + result.missing
    return reply.modified_message(request.target, request.source, device, len(result.pdf), result, missing)


async def check_target(call: ToolCall, path: str, exists: str | None) -> None:
    """Before any work: the target's folder exists, and (exists given) the target does not."""
    device = call.client.device.id
    folder = posixpath.dirname(path)
    if folder:
        try:
            await call.client.fs_stat(call.budget, path=folder)
        except NotFound:
            raise FileToolError(NO_FOLDER.format(path=path, device=device)) from None
    if exists is None:
        return
    try:
        await call.client.fs_stat(call.budget, path=path)
    except NotFound:
        return
    raise FileToolError(exists.format(path=path, device=device, example=numbered(path)))


async def convert(
    call: ToolCall, converter: str, inputs: dict[str, bytes], params: dict[str, Any], target: str, failure: str
) -> tuple[Converted, Assets]:
    """Run converter; when it asks for images the caller's markdown names, load them from the device and run
    it again with them. A second answer that asks again fails the result's checks (reply.created, modified)."""
    first = await run(call, converter, inputs, {**params, "assets": None}, failure)
    sources = reply.needs(first, markdown_texts(inputs))
    if sources is None:
        return first, Assets()
    assets = await load_assets(call, sources, posixpath.dirname(target))
    second = await run(call, converter, {**inputs, **assets.inputs}, {**params, "assets": assets.mapping}, failure)
    return second, assets


def markdown_texts(inputs: Mapping[str, bytes]) -> list[str]:
    """The markdown the caller wrote for this call (content.md, or each insert's), as the converter reads it."""
    return [data.decode("utf-8") for name, data in inputs.items() if name.endswith(".md")]


async def run(call: ToolCall, converter: str, inputs: Mapping[str, bytes], params: Mapping[str, Any], failure: str) -> Converted:
    try:
        return await run_job(converter, inputs, params, call.budget)
    except ConversionError as e:
        raise FileToolError(f"{failure}: {e}") from None


async def save(call: ToolCall, path: str, pdf: bytes, *, replace: bool) -> Mapping[str, Any]:
    device = call.client.device.id
    if len(pdf) > MAX_DOCUMENT_BYTES:
        raise FileToolError(TOO_LARGE.format(path=path, device=device, size=len(pdf), limit=MAX_DOCUMENT_BYTES))
    try:
        return await write_document(call, path, pdf, if_match=None if replace else IF_ABSENT)
    except NotFound:
        raise FileToolError(NO_FOLDER.format(path=path, device=device)) from None


# --- modify's inputs ---------------------------------------------------------------------------------


async def gather_inputs(call: ToolCall, request: Modify) -> tuple[dict[str, bytes], list[dict[str, Any]]]:
    """The original, each sourcePdfPath once and each insert's markdown as inputs, and the operations as
    the converter takes them."""
    inputs = {"original.pdf": (await read_document(call, request.source)).data}
    sources: dict[str, str] = {}
    operations = [await operation_params(call, i, op, inputs, sources) for i, op in enumerate(request.operations)]
    return inputs, operations


async def operation_params(
    call: ToolCall, index: int, operation: Delete | Insert, inputs: dict[str, bytes], sources: dict[str, str]
) -> dict[str, Any]:
    if isinstance(operation, Delete):
        return {"type": "delete", "pages": list(operation.pages)}
    if operation.markdown is not None:
        name = f"markdown-{index}.md"
        inputs[name] = operation.markdown.encode("utf-8", "replace")
        return {"type": "insert", "at": operation.at, "markdown": name, "page": operation.page.params()}
    source = str(operation.source)
    if source not in sources:
        sources[source] = await read_source(call, index, source, inputs)
    return {"type": "insert", "at": operation.at, "pdf": sources[source]}


async def read_source(call: ToolCall, index: int, path: str, inputs: dict[str, bytes]) -> str:
    room = MAX_PDF_BYTES - sum(len(data) for name, data in inputs.items() if name.endswith(".pdf"))
    try:
        document = await read_document(call, path, max_bytes=min(MAX_DOCUMENT_BYTES, room))
    except SOURCE_ERRORS as e:
        device = call.client.device.id
        raise FileToolError(f"content[{index}] (insert): cannot read sourcePdfPath {path} on device {device}: {reason(e)}") from None
    name = f"source-{index}.pdf"
    inputs[name] = document.data
    return name
