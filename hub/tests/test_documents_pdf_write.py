"""write_pdf through MCP, against the real agent and the real sandbox: creating a PDF from markdown.

Modifying an existing PDF is in test_documents_pdf_write_modify.py; the argument rules, the reply and the
converters run in-process are in test_documents_pdf_write_units.py. Every PDF is read back in the sandbox
with pdf_write_convert_pages.inspect_pdf (pages, sizes, text, images).
"""

import asyncio
import base64
import contextlib
import socket
import threading
import time
from collections.abc import Iterator, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from conftest import png_bytes, put_fixture
from ubique_hub.agent_client import AgentClient
from ubique_hub.budget import Budget
from ubique_hub.documents import pdf_write, pdf_write_reply
from ubique_hub.documents.sandbox import run_job
from ubique_hub.documents.transfer import MAX_DOCUMENT_BYTES
from ubique_hub.documents.types import Converted

A4 = (595.28, 841.89)
A5 = (419.53, 595.28)
LETTER_LANDSCAPE = (792.0, 612.0)

REPORT = """# Quarterly report

Some **bold** text and a list:

- first item
- second item

| City | Visitors |
|------|----------|
| Lisbon | 1200 |
| Porto | 800 |

```python
print("hello")
```

![testcard](testcard.png)

<svg width="120" height="40"><rect width="120" height="40" fill="#c33"/></svg>

<div style="page-break-before: always;"></div>

# Second page

The end.
"""


def budget(seconds: float = 30.0) -> Budget:
    return Budget(seconds, 100_000, time.monotonic, time.monotonic())


def inspect(data: bytes) -> list[dict[str, Any]]:
    """Each page of a PDF as {"text", "size", "images"}, read in the sandbox."""
    return asyncio.run(run_job("pdf_write_convert_pages.inspect_pdf", {"doc.pdf": data}, {}, budget())).data["pages"]


def near(size: list[float], expected: tuple[float, float]) -> bool:
    return all(abs(a - b) < 1 for a, b in zip(size, expected, strict=True))


# --- the tool ----------------------------------------------------------------------------------------


def test_the_hub_advertises_26_tools_including_write_pdf(hub):
    names = [tool.name for tool in hub.list_tools()]
    assert len(names) == 26
    assert "write_pdf" in names


def test_markdown_becomes_a_pdf_with_text_a_table_an_image_and_a_page_break(hub, workspace):
    put_fixture(workspace, "images/testcard.png")
    target = workspace / "report.pdf"
    reply = hub.call("write_pdf", path=str(target), content=REPORT)
    assert not reply.is_error, reply.text
    assert reply.text.startswith(f"Created {target} on device test: 2 pages, ")
    assert "first page A4 portrait" in reply.text
    assert "not loaded" not in reply.text
    first, second = inspect(target.read_bytes())
    assert near(first["size"], A4)
    for words in ("Quarterly report", "bold", "second item", "City", "Lisbon", "1200", 'print("hello")'):
        assert words in first["text"]
    assert first["images"] == [[320, 240]]
    assert "Second page" in second["text"] and "Lisbon" not in second["text"]
    assert second["images"] == []


# --- where the PDF goes ------------------------------------------------------------------------------


def test_the_pdf_goes_to_output_path_and_an_unused_path_is_said(hub, workspace):
    target = workspace / "out.pdf"
    reply = hub.call("write_pdf", path=str(workspace / "draft.pdf"), outputPath=str(target), content="# Hi")
    assert not reply.is_error, reply.text
    assert reply.text.startswith(f"Created {target} on device test: 1 page, ")
    assert f"path ({workspace / 'draft.pdf'}) was not used: with markdown content, the PDF goes to outputPath." in reply.text
    assert inspect(target.read_bytes())[0]["text"].strip() == "Hi"
    assert not (workspace / "draft.pdf").exists()


@pytest.mark.parametrize("use_output_path", [False, True])
def test_an_existing_file_is_never_replaced_unless_named_as_both_path_and_output_path(hub, workspace, use_output_path):
    existing = workspace / "keep.pdf"
    existing.write_bytes(b"%PDF-1.4 the user's own file")
    arguments = {"path": str(workspace / "other.pdf"), "outputPath": str(existing)} if use_output_path else {"path": str(existing)}
    reply = hub.call("write_pdf", content="# New", **arguments)
    assert reply.is_error
    assert f"{existing} already exists on device test, so write_pdf did not replace it." in reply.text
    assert "To replace it, pass it as both path and outputPath." in reply.text
    assert existing.read_bytes() == b"%PDF-1.4 the user's own file"
    assert sorted(p.name for p in workspace.iterdir()) == ["keep.pdf"]


def test_naming_the_file_as_both_path_and_output_path_replaces_it(hub, workspace):
    existing = workspace / "again.pdf"
    existing.write_bytes(b"%PDF-1.4 an older version")
    reply = hub.call("write_pdf", path=str(existing), outputPath=str(existing), content="# Version two")
    assert not reply.is_error, reply.text
    assert reply.text.startswith(f"Created {existing} on device test: 1 page, ")
    assert "Replaced the file that was there." in reply.text
    assert "Version two" in inspect(existing.read_bytes())[0]["text"]


@pytest.mark.parametrize("name", ["notes.md", "report", "report.pdf.txt"])
def test_the_output_must_be_a_pdf_file_name(hub, workspace, name):
    other = workspace / name
    other.write_text("# my notes\n")
    reply = hub.call("write_pdf", path=str(other), content="# Title")
    assert reply.is_error
    assert f"write_pdf writes PDF files, so path must end in .pdf ({str(other)!r} does not)." in reply.text
    assert other.read_text() == "# my notes\n"


def test_a_missing_folder_is_reported_before_anything_renders(hub, workspace):
    target = workspace / "no-such-folder" / "out.pdf"
    reply = hub.call("write_pdf", path=str(target), content="# Title")
    assert reply.is_error
    assert f"The folder of {target} does not exist on device test; create it with create_directory first." in reply.text


def test_a_path_outside_the_allowed_directories_is_refused(hub, tmp_path):
    reply = hub.call("write_pdf", path=str(tmp_path / "out.pdf"), content="# Title")
    assert reply.is_error
    assert not (tmp_path / "out.pdf").exists()


# --- options -------------------------------------------------------------------------------------------


def test_options_set_the_format_the_orientation_and_the_margins(hub, workspace):
    target = workspace / "wide.pdf"
    options = {"format": "letter", "landscape": True, "margin": {"top": "1in", "left": "36pt"}}
    reply = hub.call("write_pdf", path=str(target), content="# Wide", options=options)
    assert not reply.is_error, reply.text
    assert "first page Letter landscape" in reply.text
    assert near(inspect(target.read_bytes())[0]["size"], LETTER_LANDSCAPE)


def test_unknown_options_are_refused_before_anything_is_written(hub, workspace):
    target = workspace / "x.pdf"
    reply = hub.call("write_pdf", path=str(target), content="# x", options={"format": "A4", "printBackground": True})
    assert reply.is_error
    assert "options has a key write_pdf does not use: printBackground." in reply.text
    assert "format (A3, A4, A5, A6, Letter, Legal, Tabloid or Ledger)" in reply.text
    assert not target.exists()


def test_page_css_in_the_markdown_wins_over_the_default(hub, workspace):
    target = workspace / "small.pdf"
    reply = hub.call("write_pdf", path=str(target), content="<style>@page { size: A5 }</style>\n\n# Small")
    assert not reply.is_error, reply.text
    assert "first page A5 portrait" in reply.text
    assert near(inspect(target.read_bytes())[0]["size"], A5)


# --- images ------------------------------------------------------------------------------------------


def test_images_that_cannot_be_loaded_are_reported_and_the_pdf_is_still_made(hub, workspace, tmp_path):
    put_fixture(workspace, "images/testcard.png", "ok.png")
    (workspace / "fake.png").write_text("not an image at all")
    (workspace / "bomb.png").write_bytes(png_bytes(64, 64, declared=(60000, 60000)))
    (workspace / "folder.png").mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(png_bytes(4, 4))
    content = "\n\n".join([
        "# Pictures",
        "![ok](ok.png)",
        "![gone](missing.png)",
        "![fake](fake.png)",
        "![bomb](bomb.png)",
        "![folder](folder.png)",
        f'<img src="{outside}">',
        '<img src="ftp://example.com/x.png" alt="ftp">',
    ])
    target = workspace / "pictures.pdf"
    reply = hub.call("write_pdf", path=str(target), content=content)
    assert not reply.is_error, reply.text
    assert "Images not loaded (they are left out of the PDF):" in reply.text
    for line in (
        "missing.png: not found on the device",
        "fake.png: it is not a PNG, JPEG, GIF, WebP or SVG image",
        "bomb.png: it has more than 50 megapixels",
        "folder.png: it is a directory",
        f"{outside}: the device's policy does not allow reading it",
        "ftp://example.com/x.png: its ftp: address is not one write_pdf loads",
    ):
        assert line in reply.text
    [page] = inspect(target.read_bytes())
    assert page["images"] == [[320, 240]]
    assert "ftp" in page["text"]  # the alt text stands in for an image that was not loaded


def test_an_absolute_path_and_a_file_url_with_escapes_load_the_same_image(hub, workspace):
    picture = put_fixture(workspace, "images/testcard.png", "my picture.png")
    content = f"![a]({picture})\n\n<img src=\"file://{str(picture).replace(' ', '%20')}\">"
    target = workspace / "two.pdf"
    reply = hub.call("write_pdf", path=str(target), content=content)
    assert not reply.is_error, reply.text
    assert "not loaded" not in reply.text
    assert inspect(target.read_bytes())[0]["images"] == [[320, 240], [320, 240]]


def test_a_document_with_very_many_images_still_renders_and_the_reply_stays_short(hub, workspace):
    content = "\n\n".join(f"![n{i}](gone{i}.png)" for i in range(130))
    target = workspace / "crowded.pdf"
    reply = hub.call("write_pdf", path=str(target), content=content)
    assert not reply.is_error, reply.text
    assert "- gone0.png: not found on the device" in reply.text
    assert "- gone39.png: write_pdf loads at most 20 images per call" in reply.text
    assert "gone40.png" not in reply.text
    assert reply.text.endswith("- and 90 more not listed here.")
    assert target.read_bytes().startswith(b"%PDF-")


def test_small_data_urls_render_and_large_ones_are_left_out(hub, workspace):
    small = "data:image/png;base64," + base64.b64encode(png_bytes(8, 6)).decode()
    large = "data:image/png;base64," + "A" * (1 << 20)
    target = workspace / "data.pdf"
    reply = hub.call("write_pdf", path=str(target), content=f'<img src="{small}">\n\n<img src="{large}">')
    assert not reply.is_error, reply.text
    assert f"- {large[:57]}...: it is a data: URL of" in reply.text
    assert "it is a data: URL of 1,048,598 characters; the renderer reads at most 1,048,576" in reply.text
    assert inspect(target.read_bytes())[0]["images"] == [[8, 6]]


def test_images_load_from_every_form_markdown_can_name_them_in(hub, workspace):
    """The hub loads only sources the caller wrote; each way markdown and HTML can name an image still loads."""
    names = ["plain.png", "a&b.png", "x&y.png", "my pic.png", "under_score.png", "img/sub.png", "ref.png",
             "single.png", "unquoted.png", "pic(1).png", "break.png", "absolute.png"]
    (workspace / "img").mkdir()
    for name in names:
        put_fixture(workspace, "images/testcard.png", name)
    absolute = str(workspace / "absolute.png").replace("/", "&#47;")
    content = "\n\n".join([
        '![title](plain.png "A title")',
        "![entity](a&amp;b.png)",
        '<img src="x&amp;y.png">',
        "![percent](my%20pic.png)",
        "![angle](<my pic.png>)",
        "![escape](under\\_score.png)",
        "![relative](img/sub.png)",
        "![reference][card]",
        "<img alt=s src='single.png'>",
        "<img src=unquoted.png>",
        "![parens](pic(1).png)",
        '<img src="br\neak.png">',
        f'<img src="{absolute}">',
        '[card]: ref.png "Reference title"',
    ])
    target = workspace / "forms.pdf"
    reply = hub.call("write_pdf", path=str(target), content=content)
    assert not reply.is_error, reply.text
    assert "not loaded" not in reply.text
    assert [image for page in inspect(target.read_bytes()) for image in page["images"]] == [[320, 240]] * 13


@pytest.fixture
def agent_requests(monkeypatch) -> list[tuple[str, str]]:
    """Every stat, read_bytes and fetch the hub sends an agent while the test runs: (request, path or URL)."""
    seen: list[tuple[str, str]] = []
    for method, key in (("fs_stat", "path"), ("fs_read_bytes", "path"), ("fetch", "url")):
        original = getattr(AgentClient, method)

        def recording(self, budget, *, _original=original, _method=method, _key=key, **body):
            seen.append((_method, body.get(_key)))
            return _original(self, budget, **body)

        monkeypatch.setattr(AgentClient, method, recording)
    return seen


@pytest.fixture
def first_job_asks_for(monkeypatch):
    """first_job_asks_for(sources): write_pdf's first job answers as a worker taken over by what it parsed
    could, asking the hub for sources; any other job is real."""

    def install(sources: list[str]) -> None:
        real = pdf_write.run_job

        async def run_job(converter, inputs, params, budget):
            if params.get("assets", "") is None:
                return Converted({"needs": sources})
            return await real(converter, inputs, params, budget)

        monkeypatch.setattr(pdf_write, "run_job", run_job)

    return install


@pytest.mark.parametrize("hostile", [
    "secret.png",
    "{workspace}/secret.png",
    "{base}/leak.png",
    "{base}/pic",
    "pic.png",
], ids=["unnamed-file", "unnamed-absolute-path", "unnamed-url", "cut-url", "path-inside-a-url"])
def test_a_first_job_asking_for_a_source_the_caller_did_not_write_loads_nothing(
    hub, workspace, agent_requests, first_job_asks_for, hostile
):
    for name in ("card.png", "secret.png", "pic.png"):
        put_fixture(workspace, "images/testcard.png", name)
    target = workspace / "doc.pdf"
    with recording_server({"/leak.png": png_bytes(4, 4), "/pic.png": png_bytes(4, 4)}) as (base, seen):
        first_job_asks_for(["card.png", hostile.format(workspace=workspace, base=base)])
        content = f"# Doc\n\n![card](card.png)\n\n![remote]({base}/pic.png)\n\nThe file secret.png is named but not shown."
        reply = hub.call("write_pdf", path=str(target), content=content)
    assert reply.is_error
    assert reply.text == pdf_write_reply.BAD_RESULT
    assert seen == []
    assert agent_requests == [("fs_stat", str(workspace)), ("fs_stat", str(target))]
    assert not target.exists()


def test_data_url_images_that_are_not_shown_are_listed(hub, workspace):
    good = "data:image/png;base64," + base64.b64encode(png_bytes(8, 6)).decode()
    bomb = "data:image/png;base64," + base64.b64encode(png_bytes(8, 8, declared=(10000, 10000))).decode()
    text = "data:image/png;base64," + base64.b64encode(b"hello, this is not an image").decode()
    broken = "data:image/png;base64,not*base64"
    target = workspace / "data-urls.pdf"
    content = "\n\n".join(f'<img src="{src}">' for src in (good, bomb, text, broken))
    reply = hub.call("write_pdf", path=str(target), content=content)
    assert not reply.is_error, reply.text
    assert "Images not loaded (they are left out of the PDF):" in reply.text
    shown = pdf_write_reply.shown
    assert f"- {shown(bomb)}: it has more than 50 megapixels" in reply.text
    assert f"- {shown(text)}: it is not a PNG, JPEG, GIF, WebP or SVG image" in reply.text
    assert f"- {shown(broken)}: it is not a data: URL the renderer can read" in reply.text
    assert shown(bomb).endswith("...") and good not in reply.text
    assert inspect(target.read_bytes())[0]["images"] == [[8, 6]]


def test_a_pdf_too_large_to_read_back_is_not_written(hub, workspace):
    for i in range(3):
        (workspace / f"noise{i}.png").write_bytes(png_bytes(1600, 1600, noise=True))
    target = workspace / "huge.pdf"
    content = "\n\n".join(f"![n{i}](noise{i}.png)" for i in range(3))
    reply = hub.call("write_pdf", path=str(target), content=content)
    assert reply.is_error
    assert f"The PDF for {target} on device test would be " in reply.text
    assert f"bytes, more than the {MAX_DOCUMENT_BYTES:,} bytes Ubique reads back as a document, so nothing was written." in reply.text
    assert "Use fewer pages or smaller images, or split it into several PDFs." in reply.text
    assert not target.exists()


def test_a_local_image_takes_the_hubs_document_room_before_it_is_read(hub, workspace, agent_requests, monkeypatch):
    from ubique_hub.documents import room

    monkeypatch.setattr(room, "ROOM", room.Room(20_000))
    big = workspace / "big.png"
    big.write_bytes(png_bytes(120, 120, noise=True))
    target = workspace / "room.pdf"
    reply = hub.call("write_pdf", path=str(target), content="# Busy\n\n![big](big.png)")
    assert not reply.is_error, reply.text
    assert (
        f"- big.png: The hub is busy with other documents and has no room right now for {big} on device test "
        f"({big.stat().st_size:,} bytes), so it read nothing."
    ) in reply.text
    assert ("fs_stat", str(big)) in agent_requests
    assert ("fs_read_bytes", str(big)) not in agent_requests
    assert inspect(target.read_bytes())[0]["images"] == []
    assert room.ROOM.in_use == 0


def test_the_number_of_images_is_bounded(hub, workspace):
    for i in range(22):
        put_fixture(workspace, "images/testcard.png", f"pic{i}.png")
    content = "\n\n".join(f"![n{i}](pic{i}.png)" for i in range(22))
    target = workspace / "many.pdf"
    reply = hub.call("write_pdf", path=str(target), content=content)
    assert not reply.is_error, reply.text
    assert "pic20.png: write_pdf loads at most 20 images per call" in reply.text
    assert "pic21.png: write_pdf loads at most 20 images per call" in reply.text
    assert "pic19.png:" not in reply.text
    assert sum(len(page["images"]) for page in inspect(target.read_bytes())) == 20


# --- the network ---------------------------------------------------------------------------------------


@contextlib.contextmanager
def recording_server(routes: Mapping[str, bytes]) -> Iterator[tuple[str, list[tuple[str, str]]]]:
    """An HTTP server on 127.0.0.1 that records (path, User-Agent) for every request."""
    seen: list[tuple[str, str]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802 (http.server's name)
            seen.append((self.path, self.headers.get("User-Agent", "")))
            body = routes.get(self.path)
            self.send_response(200 if body is not None else 404)
            self.send_header("Content-Type", "image/png" if body is not None else "text/plain")
            self.send_header("Content-Length", str(len(body or b"")))
            self.end_headers()
            self.wfile.write(body or b"")

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", seen
    finally:
        server.shutdown()
        server.server_close()


def test_an_http_image_is_fetched_by_the_device_and_nothing_else_is_fetched(hub, workspace):
    with recording_server({"/pic.png": png_bytes(10, 7)}) as (base, seen):
        content = "\n\n".join([
            f'<img src="{base}/pic.png">',
            f'<img src="{base}/gone.png" alt="gone">',
            f'<link rel="stylesheet" href="{base}/style.css">',
            f"<style>@import url({base}/import.css); body {{ background: url({base}/bg.png) }}</style>",
            f'<object data="{base}/object.png"></object>',
        ])
        target = workspace / "remote.pdf"
        reply = hub.call("write_pdf", path=str(target), content=content)
    assert not reply.is_error, reply.text
    assert sorted(path for path, _ in seen) == ["/gone.png", "/pic.png"]
    assert all(agent.startswith("ubique-agent/") for _, agent in seen)
    assert f"{base}/gone.png: the device got HTTP 404 for it" in reply.text
    assert inspect(target.read_bytes())[0]["images"] == [[10, 7]]


@pytest.fixture
def listener() -> Iterator[socket.socket]:
    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    server.settimeout(0.3)
    yield server
    server.close()


def test_a_render_cannot_reach_a_listener_on_127_0_0_1(listener):
    """The sandbox check: inside a render, nothing reaches a local listener, whatever the HTML asks for."""
    base = f"http://127.0.0.1:{listener.getsockname()[1]}"
    markdown = "\n\n".join([
        "# Offline",
        f'<img src="{base}/a.png" alt="a">',
        f'<link rel="stylesheet" href="{base}/b.css">',
        f"<style>@import url({base}/c.css); p {{ background: url({base}/d.png) }}</style>",
        f'<object data="{base}/e.png"></object><embed src="{base}/f.png">',
        f'<svg width="20" height="20"><image href="{base}/g.png" width="20" height="20"/></svg>',
    ])
    params = {"page": {"size": None, "landscape": None, "margin": [56.69] * 4}, "assets": {}}
    converted = asyncio.run(run_job("pdf_write_convert.create_pdf", {"content.md": markdown.encode()}, params, budget()))
    assert converted.files["out.pdf"].startswith(b"%PDF-")
    with pytest.raises(TimeoutError):
        listener.accept()


# --- fonts, errors and the other file tools -------------------------------------------------------


def test_a_font_family_the_hub_lacks_is_named_in_the_result(hub, workspace):
    content = (
        "<p style=\"font-family: 'Comic Sans MS', cursive\">Hello</p>\n\n"
        "<p style=\"font-family: 'DejaVu Serif', serif\">Serif</p>"
    )
    reply = hub.call("write_pdf", path=str(workspace / "fonts.pdf"), content=content)
    assert not reply.is_error, reply.text
    assert "Fonts not installed on the hub: Comic Sans MS. The PDF uses the hub's own fonts" in reply.text
    assert "DejaVu Serif" not in reply.text


def test_markdown_over_the_size_limit_is_refused_before_rendering(hub, workspace):
    reply = hub.call("write_pdf", path=str(workspace / "big.pdf"), content="x" * 2_000_001)
    assert reply.is_error
    assert "content has 2,000,001 characters; write_pdf renders at most 2,000,000 per call." in reply.text
    assert list(workspace.iterdir()) == []


def pdf_write_convert_too_deep() -> str:
    """The converter's refusal past the depth limit (the test process may import the converter)."""
    from ubique_hub.documents import pdf_write_convert

    return pdf_write_convert.TOO_DEEP


@pytest.mark.parametrize("html", [
    "<svg>" + "<a>" * 600 + "text" + "</a>" * 600 + "</svg>",
    "<ul><li>" * 300,
    "<div><table><tr><td></div>" * 120,
    "<svg><div></svg>" * 600,
    "<!-->" + "<div>" * 600 + "<!-- -->",
    "<div><b><div></b>" * 300,
    "<form><div></form>" * 300,
    "<big id=0><code id=1><span><div><a id=2><small></big>" * 140,
], ids=[
    "svg-links", "list-items", "unclosed-cells", "html-in-svg", "empty-comment", "misnested-bold",
    "form-closed-under-open-elements", "adoption-agency",
])
def test_html_nested_past_the_limit_however_it_nests_is_refused(hub, workspace, html):
    """Nestings an HTML parser builds deeper than they look: elements that close their own kind nest inside
    SVG, list items and table cells add levels, end tags out of scope or misnested close less than they
    name, the parser's own comment rules (Devin's probe 1 is the first), and trees deeper than the parser's
    stack ever was: a form closed under open elements leaves them a level deeper, and the adoption agency
    moves elements down (both build more than 500 levels from a stack of 300 or 420)."""
    target = workspace / "deep.pdf"
    started = time.monotonic()
    reply = hub.call("write_pdf", path=str(target), content=html)
    assert reply.is_error
    assert f"Cannot create {target} on device test: {pdf_write_convert_too_deep()}" in reply.text
    assert time.monotonic() - started < 15
    assert not target.exists()


@pytest.mark.parametrize("depth", [400, 20_000], ids=["deeper-than-the-renderer-manages", "past-the-depth-limit"])
def test_html_nested_too_deeply_is_a_clear_error_and_the_hub_stays_healthy(hub, workspace, depth):
    started = time.monotonic()
    reply = hub.call("write_pdf", path=str(workspace / "deep.pdf"), content="<div>" * depth + "x")
    elapsed = time.monotonic() - started
    assert reply.is_error
    assert f"Cannot create {workspace / 'deep.pdf'} on device test: the document is nested too deeply to lay out" in reply.text
    assert "flatten its lists, quotes or HTML elements." in reply.text
    assert elapsed < 15, f"the error took {elapsed:.1f} s; it must come well inside the call's 60 s"
    assert list(workspace.iterdir()) == []
    again = hub.call("write_pdf", path=str(workspace / "fine.pdf"), content="# Fine")
    assert not again.is_error, again.text


def test_write_file_and_edit_block_on_a_pdf_point_to_write_pdf(hub, workspace):
    path = workspace / "doc.pdf"
    written = hub.call("write_file", path=str(path), content="# Title")
    assert written.is_error
    assert f"write_file does not create PDF files ({path}): use write_pdf to create a PDF from markdown." in written.text
    assert not path.exists()
    path.write_bytes(b"%PDF-1.7\n")
    edited = hub.call("edit_block", file_path=str(path), old_string="a", new_string="b")
    assert edited.is_error
    assert f"edit_block does not edit PDF files ({path}): use write_pdf to insert or delete pages." in edited.text
    assert path.read_bytes() == b"%PDF-1.7\n"
