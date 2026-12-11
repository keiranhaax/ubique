"""Every third-party module the hub imports is a declared runtime dependency, so a change in what the
MCP SDK happens to pull in cannot break the hub silently. The document libraries are runtime
dependencies, every locked runtime package installs from a wheel on the VPS (the install recipe uses
`pip --require-hashes --only-binary :all:`), and the hub process itself never imports one of them:
documents are parsed only inside the sandbox worker."""

import ast
import json
import re
import subprocess
import sys
import tomllib
from importlib.metadata import packages_distributions
from pathlib import Path

from packaging import tags
from packaging.markers import Marker
from packaging.utils import parse_wheel_filename

HUB = Path(__file__).resolve().parents[1]

PROVIDED_BY_MCP = {"starlette", "uvicorn", "mcp-types"}
"""Used directly but taken from the MCP SDK on purpose (the SDK's own server stack and types)."""

DOCUMENT_LIBRARIES = {"pypdf", "pypdfium2", "lxml", "openpyxl", "pillow", "markdown", "weasyprint"}
"""The document converters: PDF (pypdf, pypdfium2), DOCX (lxml), Excel (openpyxl), images (Pillow) and
write_pdf (markdown, WeasyPrint)."""

AGPL_PDF_LIBRARIES = {"pymupdf", "pymupdfb", "fitz"}

DOCUMENT_MODULES = {
    "pypdf",
    "pypdfium2",
    "pypdfium2_raw",
    "lxml",
    "openpyxl",
    "et_xmlfile",
    "PIL",
    "markdown",
    "weasyprint",
    "pydyf",
    "tinycss2",
    "cssselect2",
    "tinyhtml5",
    "pyphen",
    "fontTools",
    "zopfli",
}
"""Top-level modules of the document libraries and of what they pull in. None may load in the hub
process. brotli (a WeasyPrint dependency) is not listed: httpx imports it whenever it is installed, to
decode `Content-Encoding: br` replies; the hub's only HTTP peers are its agents."""

VPS = {
    "sys_platform": "linux",
    "platform_system": "Linux",
    "platform_machine": "aarch64",
    "os_name": "posix",
    "python_version": "3.12",
    "python_full_version": "3.12.3",
    "implementation_name": "cpython",
    "platform_python_implementation": "CPython",
}
"""The interpreter the hub is installed for: /usr/bin/python3.12 on the arm64 VPS (Ubuntu 24.04, glibc 2.39)."""

VPS_PLATFORMS = ["linux_aarch64", "manylinux2014_aarch64", *(f"manylinux_2_{minor}_aarch64" for minor in range(17, 40))]
VPS_TAGS = {
    *tags.cpython_tags((3, 12), abis=["cp312"], platforms=VPS_PLATFORMS),
    *tags.compatible_tags((3, 12), "cp312", VPS_PLATFORMS),
}


def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def imported_top_level_modules() -> set[str]:
    modules = set()
    for path in (HUB / "src" / "ubique_hub").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Import):
                modules |= {alias.name.split(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                modules.add(node.module.split(".")[0])
    return modules - set(sys.stdlib_module_names) - {"ubique_hub"}


def declared_dependencies() -> set[str]:
    project = tomllib.loads((HUB / "pyproject.toml").read_text())["project"]
    return {canonical(re.split(r"[\s<>=!~;\[]", dep, maxsplit=1)[0]) for dep in project["dependencies"]}


def locked_packages() -> dict[str, dict]:
    lock = tomllib.loads((HUB / "uv.lock").read_text())
    return {canonical(package["name"]): package for package in lock["package"]}


def applies_on_the_vps(dependency: dict) -> bool:
    marker = dependency.get("marker")
    return marker is None or Marker(marker).evaluate(VPS)


def requirements_of(package: dict) -> list[dict]:
    """A locked package's dependencies that install on the VPS (markers evaluated for it)."""
    return [dependency for dependency in package.get("dependencies", []) if applies_on_the_vps(dependency)]


def runtime_closure(packages: dict[str, dict]) -> set[str]:
    """What `uv export --no-dev` installs on the VPS: ubique-hub's runtime dependencies, transitively,
    with the extras they ask for."""
    seen: set[str] = set()
    pending = requirements_of(packages["ubique-hub"])
    while pending:
        dependency = pending.pop()
        name = canonical(dependency["name"])
        package = packages[name]
        for extra in dependency.get("extra", []):
            pending += [d for d in package.get("optional-dependencies", {}).get(extra, []) if applies_on_the_vps(d)]
        if name not in seen:
            seen.add(name)
            pending += requirements_of(package)
    return seen


def has_vps_wheel(package: dict) -> bool:
    for wheel in package.get("wheels", []):
        _, _, _, wheel_tags = parse_wheel_filename(wheel["url"].rsplit("/", 1)[1])
        if wheel_tags & VPS_TAGS:
            return True
    return False


def test_the_hub_imports_third_party_modules():
    assert {"mcp", "httpx", "yaml", "jsonschema", "PIL"} <= imported_top_level_modules()


def test_every_third_party_import_is_a_declared_dependency():
    allowed = declared_dependencies() | PROVIDED_BY_MCP
    distributions = packages_distributions()
    undeclared = sorted(
        module
        for module in imported_top_level_modules()
        if not {canonical(d) for d in distributions.get(module, [module])} & allowed
    )
    assert undeclared == []


def test_the_document_libraries_are_runtime_dependencies():
    assert DOCUMENT_LIBRARIES <= declared_dependencies()
    assert DOCUMENT_LIBRARIES <= runtime_closure(locked_packages())


def test_no_agpl_pdf_library_is_locked():
    assert set(locked_packages()) & AGPL_PDF_LIBRARIES == set()


def test_every_locked_runtime_package_installs_from_a_wheel_on_the_vps():
    packages = locked_packages()
    closure = runtime_closure(packages)
    assert {"weasyprint", "pillow", "lxml", "cffi", "pydantic-core"} <= closure
    assert "pytest" not in closure
    assert sorted(name for name in closure if not has_vps_wheel(packages[name])) == []


def test_the_wheel_check_rejects_a_package_without_an_arm64_wheel():
    x86_only = {"wheels": [{"url": "https://example.invalid/x-1.0-cp312-cp312-manylinux_2_17_x86_64.whl"}]}
    pure = {"wheels": [{"url": "https://example.invalid/y-1.0-py3-none-any.whl"}]}
    assert not has_vps_wheel(x86_only)
    assert not has_vps_wheel({"sdist": {"url": "https://example.invalid/z-1.0.tar.gz"}})
    assert has_vps_wheel(pure)


def hub_process_modules() -> set[str]:
    """Every module loaded when a fresh interpreter imports the server, the CLI and every tool module:
    what the hub process holds once it serves calls."""
    code = (
        "import importlib, json, pkgutil, sys\n"
        "import ubique_hub.cli, ubique_hub.server, ubique_hub.tools\n"
        "for module in pkgutil.iter_modules(ubique_hub.tools.__path__):\n"
        "    importlib.import_module('ubique_hub.tools.' + module.name)\n"
        "print(json.dumps(sorted(sys.modules)))\n"
    )
    done = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=60, check=True)
    return set(json.loads(done.stdout))


def test_the_hub_process_never_imports_a_document_library():
    loaded = hub_process_modules()
    assert {"ubique_hub.tools.files", "ubique_hub.documents.catalog", "ubique_hub.documents.images"} <= loaded
    assert {name.split(".")[0] for name in loaded} & DOCUMENT_MODULES == set()
