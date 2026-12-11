"""What the worker may read and write: the Landlock rules, derived from the running interpreter.

Read-only:
- Python: every directory (or zip) on sys.path. The worker runs with -I, so that is the standard
  library, lib-dynload, the venv's site-packages and, in a development checkout, the editable source
  directory. The document libraries and their bundled shared objects live there.
- System libraries: the directory of every shared object mapped when the lockdown starts (libc, libm,
  libffi, ...), so that later dlopen() calls (Pango, Cairo, HarfBuzz, fontconfig for WeasyPrint) find
  their siblings there.
- Fonts: fontconfig's configuration, the font directories and its cache.
- MIME types: the files Python's mimetypes module reads (mimetypes.knownfiles, /etc/mime.types here);
  WeasyPrint and openpyxl call mimetypes.init() when they are imported.
Read-write: the job directory.

Nothing else: no /etc beyond fonts, no /proc, /sys, /dev, /run, /tmp, /var/lib or home directories.
"""

import mimetypes
import os
from collections.abc import Iterable

from ubique_hub.documents.lockdown_landlock import READ, READ_WRITE, PathRule

FONT_PATHS = ("/etc/fonts", "/usr/share/fonts", "/usr/local/share/fonts", "/usr/share/fontconfig", "/var/cache/fontconfig")
"""fontconfig's configuration (conf.d links into /usr/share/fontconfig), fonts and cache."""


def python_paths(sys_path: Iterable[str]) -> list[str]:
    """The sys.path entries that exist; an empty entry (the working directory) is never one."""
    return [p for p in sys_path if p and os.path.exists(p)]


def library_dirs(maps: str) -> list[str]:
    """The directories of the shared objects in a /proc/self/maps text, sorted, without repeats."""
    return sorted({os.path.dirname(path) for path in mapped_files(maps) if ".so" in os.path.basename(path)})


def mapped_files(maps: str) -> list[str]:
    """The absolute file paths in a /proc/self/maps text (the sixth field, when it is a path)."""
    fields = (line.split(maxsplit=5) for line in maps.splitlines())
    return [f[5] for f in fields if len(f) == 6 and f[5].startswith("/")]


def rules(job_dir: str, sys_path: Iterable[str], maps: str) -> list[PathRule]:
    reads = [*python_paths(sys_path), *library_dirs(maps), *FONT_PATHS, *mimetypes.knownfiles]
    return [PathRule(job_dir, READ_WRITE, required=True), *(PathRule(p, READ) for p in unique(reads))]


def unique(paths: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(paths))


def current_maps() -> str:
    with open("/proc/self/maps") as f:
        return f.read()
