"""Converters that test the sandbox itself (tests/test_documents_sandbox*.py). They run in the worker like
any converter; several also run in the test process as the "outside the sandbox" baseline.

Probes report an outcome per attempt: "ok", or the errno name (EACCES, EPERM, ...) or exception type
of the failure. They never read a file they manage to open, and never print what they find.
"""

import ctypes
import errno
import fcntl
import hashlib
import io
import os
import resource
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from ubique_hub.documents import lockdown_seccomp, sandbox_protocol
from ubique_hub.documents.types import ConversionError, Converted


def attempt(action: Callable[[], object]) -> str:
    """ "ok" when action succeeds (its result is closed), else the error's errno name or type."""
    try:
        result = action()
    except OSError as e:
        return errno.errorcode.get(e.errno or 0, type(e).__name__)
    except Exception as e:
        return type(e).__name__
    close(result)
    return "ok"


def close(thing: object) -> None:
    closer = getattr(thing, "close", None)
    if callable(closer):
        closer()


def noop(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    return Converted()


def echo(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """Inputs back as files, with their SHA-256, the params and the working directory."""
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in inputs.items()}
    return Converted({"sha256": hashes, "params": dict(params), "cwd": os.getcwd()}, dict(inputs))


def refuse(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    raise ConversionError(params["message"])


def break_down(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    raise ValueError(params["message"])


def wrong_result(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    return params["value"]  # type: ignore[no-any-return]


def identity(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """The worker's starting state: process IDs, environment, open descriptors and limits."""
    ids = {"pid": os.getpid(), "ppid": os.getppid(), "pgid": os.getpgid(0), "sid": os.getsid(0)}
    return Converted({**ids, "cwd": os.getcwd(), "env": dict(os.environ), "fds": open_fds(256), "limits": limits()})


def open_fds(below: int) -> list[int]:
    return [fd for fd in range(below) if is_open(fd)]


def is_open(fd: int) -> bool:
    try:
        os.fstat(fd)
    except OSError:
        return False
    return True


def limits() -> dict[str, list[int]]:
    names = ("RLIMIT_CPU", "RLIMIT_AS", "RLIMIT_FSIZE", "RLIMIT_NOFILE", "RLIMIT_CORE")
    return {name: list(resource.getrlimit(getattr(resource, name))) for name in names}


def tcp_connect(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    address = (params["host"], params["port"])
    return Converted({"tcp": attempt(lambda: socket.create_connection(address, timeout=3))})


def sockets(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """Every other way out: UDP, a unix socket by path and by abstract name, netlink, a socketpair."""
    return Converted(
        {
            "udp": attempt(lambda: udp_send(params["udp_port"])),
            "unix_path": attempt(lambda: unix_connect(params["unix_path"])),
            "unix_abstract": attempt(lambda: unix_connect("\0" + params["abstract_name"])),
            "netlink": attempt(lambda: socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 0)),
            "socketpair": attempt(socket.socketpair),
        }
    )


def udp_send(port: int) -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.sendto(b"x", ("127.0.0.1", port))
    return s


def unix_connect(address: str) -> socket.socket:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.connect(address)
    return s


def open_paths(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """Open each path (a directory is listed) and close it again without reading."""
    return Converted({path: attempt(lambda p=path: open_or_list(p)) for path in params["paths"]})


def open_or_list(path: str) -> object:
    if os.path.isdir(path):
        return os.listdir(path)
    return os.fdopen(os.open(path, os.O_RDONLY | os.O_CLOEXEC), "rb")


def write_paths(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """Write a small file at each path; read back what could be written."""
    return Converted({path: attempt(lambda p=path: write_and_check(p)) for path in params["paths"]})


def write_and_check(path: str) -> None:
    with open(path, "wb") as f:
        f.write(b"written in the sandbox")
    with open(path, "rb") as f:
        assert f.read() == b"written in the sandbox"


def run_programs(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    return Converted(
        {
            "exec": attempt(lambda: os.execv("/bin/sh", ["/bin/sh", "-c", "true"])),
            "fork": attempt(fork),
            "subprocess": attempt(lambda: subprocess.run(["/bin/true"], check=False)),
        }
    )


def fork() -> int:
    pid = os.fork()
    if pid == 0:
        os._exit(0)
    return pid


def signal_processes(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """Send params["signal"] to each of params["pids"]."""
    sig = params["signal"]
    return Converted({str(pid): attempt(lambda p=pid: os.kill(p, sig)) for pid in params["pids"]})


def hold(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """Write secret.txt, then wait (at most params["wait_s"]) for a file named release to appear."""
    with open("secret.txt", "w") as f:
        f.write(params["secret"])
    released = wait_for("release", params["wait_s"])
    return Converted({"cwd": os.getcwd(), "released": released})


def wait_for(path: str, seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while not os.path.exists(path):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.02)
    return True


def sleep_forever(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    start_children(lambda: time.sleep(3600))
    time.sleep(3600)
    return Converted()


def spin_forever(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    start_children(spin)
    spin()
    return Converted()


def spin() -> None:
    while True:
        pass


def start_children(work: Callable[[], None]) -> str:
    """Try to start a child process (the sandbox refuses), then start a child thread doing work."""
    outcome = attempt(fork)
    threading.Thread(target=work, daemon=True).start()
    return outcome


def allocate(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    block = bytearray(params["bytes"])
    return Converted({"allocated": len(block)})


def big_output(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """A result of params["bytes"] bytes. With "pipe_bytes", the result pipe is made that large first, so
    far more of the result is still in flight when the hub stops reading (as a hostile converter could)."""
    widen_pipes(open_fds(256), params.get("pipe_bytes", 0))
    return Converted(None, {"big.bin": bytes(params["bytes"])})


def widen_pipes(fds: list[int], size: int) -> None:
    """Make each pipe among fds above stderr size bytes large (F_SETPIPE_SZ); size 0 leaves them."""
    for fd in fds:
        if size and fd > 2 and stat.S_ISFIFO(os.fstat(fd).st_mode):
            fcntl.fcntl(fd, fcntl.F_SETPIPE_SZ, size)


def noisy(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """Write params["bytes"] bytes to stderr, ending with "<end>", then succeed (or fail, with "fail")."""
    sys.stderr.buffer.write(b"e" * params["bytes"] + b"<end>")
    sys.stderr.flush()
    if params.get("fail"):
        raise RuntimeError("asked to fail")
    return Converted({"wrote": params["bytes"]})


def noisy_forever(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """Write to stderr until the deadline."""
    while True:
        os.write(2, b"e" * 65536)


def big_file(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    with open("big.bin", "wb") as f:
        f.write(bytes(params["bytes"]))
    return Converted()


def segfault(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    ctypes.string_at(0)
    return Converted()


def forbidden_call(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """A call on seccomp's kill list (params["call"], ptrace(PTRACE_TRACEME) by default): the worker dies.
    Outside the sandbox it returns what the call returned."""
    return Converted(FORBIDDEN[params.get("call", "ptrace")]())


FORBIDDEN: dict[str, Callable[[], object]] = {
    "ptrace": lambda: ctypes.CDLL(None).ptrace(0, 0, 0, 0),
    "open_tree_attr": lambda: close_fd(syscall("open_tree_attr", AT_FDCWD, b"/", os.O_CLOEXEC, None, 0)),
}


def lock_up(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """Leave a tree the hub must still remove: directories made without read permission (mode 0300, which
    even their owner cannot list) holding a file with no permissions at all. No chmod: seccomp denies it, so
    the modes are given when each is made. Returns what listing the tree gives the worker itself."""
    os.mkdir("locked", 0o300)
    os.mkdir("locked/inner", 0o300)
    os.close(os.open("locked/inner/file", os.O_CREAT | os.O_WRONLY, 0))
    return Converted({"locked": attempt(lambda: os.listdir("locked")), "inner": attempt(lambda: os.listdir("locked/inner"))})


def locked(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """Proof that the converter runs in a locked-down worker: its process and parent, and the root listing
    and a socket that Landlock and seccomp refuse."""
    root, sock = attempt(lambda: os.listdir("/")), attempt(socket.socket)
    return Converted({"pid": os.getpid(), "ppid": os.getppid(), "root": root, "socket": sock})


def forge(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """A hostile worker: write params["header"] (text, as is, then params.get("pad", 0) spaces) as the
    header of a result frame on the result pipe, then end with exit status params["exit"], or by SIGKILL
    when it is "kill". The worker's own frame is never written."""
    with open(result_pipe(), "wb", closefd=False) as pipe:
        pipe.write(forged_frame(params["header"], params.get("pad", 0)))
    end(params["exit"])
    return Converted()


def forged_frame(header: str, pad: int) -> bytes:
    head = header.encode() + b" " * pad
    return sandbox_protocol.MAGIC + len(head).to_bytes(4, "big") + head


def result_pipe() -> int:
    """The worker's result pipe: its only descriptor above stderr."""
    return [fd for fd in open_fds(16) if fd > 2][0]


def end(how: int | str) -> None:
    if how == "kill":
        os.kill(os.getpid(), 9)
    os._exit(int(how))


def touch(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """Write params["path"]: proves whether the converter ran at all."""
    with open(params["path"], "w") as f:
        f.write("the converter ran")
    return Converted({"ran": True})


def library_pdf(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """WeasyPrint: params["html"] to a PDF; relative URLs resolve in the job's input directory."""
    from weasyprint import HTML

    pdf = HTML(string=params["html"], base_url=os.path.join(os.getcwd(), "in") + "/").write_pdf()
    return Converted({"bytes": len(pdf)}, {"out.pdf": pdf})


def library_pdfium(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """pypdfium2: render page 1 of doc.pdf to a PNG; count its red pixels."""
    import pypdfium2

    document = pypdfium2.PdfDocument(inputs["doc.pdf"])
    image = document[0].render(scale=1).to_pil().convert("RGB")
    data = {"pages": len(document), "size": list(image.size), "red": red_pixels(image.getcolors(1 << 24))}
    return Converted(data, {"page.png": encode_image(image, "PNG")})


def red_pixels(colors: list[tuple[int, tuple[int, int, int]]]) -> int:
    """How many pixels of a getcolors() list are clearly red."""
    return sum(count for count, (r, g, b) in colors if r > 150 and g < 80 and b < 80)


def library_pypdf(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """pypdf: the text and font names of page 1 of doc.pdf."""
    from pypdf import PdfReader

    page = PdfReader(io.BytesIO(inputs["doc.pdf"])).pages[0]
    fonts = [str(font.get_object()["/BaseFont"]) for font in page["/Resources"]["/Font"].values()]
    return Converted({"text": page.extract_text(), "fonts": fonts})


def library_pillow(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """Pillow: open pic.png, resize it, save it as PNG, JPEG, GIF and WebP, and reopen each."""
    from PIL import Image

    small = Image.open(io.BytesIO(inputs["pic.png"])).convert("RGB").resize((16, 12))
    files = save_all(small, ("PNG", "JPEG", "GIF", "WEBP"))
    return Converted(describe_images(files), files)


def save_all(image: Any, formats: tuple[str, ...]) -> dict[str, bytes]:
    return {f"small.{fmt.lower()}": encode_image(image, fmt) for fmt in formats}


def describe_images(files: Mapping[str, bytes]) -> dict[str, list[Any]]:
    return {name: reopen(data) for name, data in files.items()}


def reopen(data: bytes) -> list[Any]:
    from PIL import Image

    image = Image.open(io.BytesIO(data))
    return [image.format, *image.size]


def encode_image(image: Any, fmt: str) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, fmt)
    return buffer.getvalue()


def library_lxml(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    from lxml import etree

    root = etree.fromstring(inputs["doc.xml"])
    return Converted({"tag": root.tag, "xml": etree.tostring(root, pretty_print=True).decode()})


def library_openpyxl(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """openpyxl: write a workbook to the job directory and read it back."""
    from openpyxl import Workbook, load_workbook

    book = Workbook()
    book.active["A1"] = params["text"]
    book.active["B2"] = 42
    book.save("book.xlsx")
    sheet = load_workbook("book.xlsx").active
    with open("book.xlsx", "rb") as f:
        return Converted({"A1": sheet["A1"].value, "B2": sheet["B2"].value}, {"book.xlsx": f.read()})


def library_markdown(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    import markdown

    return Converted({"html": markdown.markdown(params["text"], extensions=["tables", "fenced_code"])})


# --- metadata: what Landlock does not cover, and seccomp denies (lockdown_seccomp) --------------------

AT_FDCWD = -100
FAN_REPORT_FID = 0x200
FAN_MARK_ADD, FAN_OPEN = 0x1, 0x20
IN_ALL_EVENTS = 0xFFF
LSMT_ROOT = 0xFFFFFFFFFFFFFFFF
STATMOUNT_SB_BASIC = 0x1
FS_IOC_GETFLAGS = 0x80086601
FS_IOC_FSGETXATTR = 0x801C581F
FSXATTR_SIZE = 28
FILE_ATTR_SIZE = 24
MAX_HANDLE_SZ = 128
SET_MODES = (0o640, 0o604)
"""What chmod, then fchmodat2, set: outside the sandbox the file ends with the second."""
SET_TIME_NS = 10**9


def syscall(name: str, *args: object) -> int:
    """A system call by its policy name, numbered as the seccomp filter numbers it; OSError on failure."""
    number = lockdown_seccomp.syscall_number(lockdown_seccomp.Libseccomp(), name, os.uname().machine)
    function = ctypes.CDLL(None, use_errno=True).syscall
    function.restype = ctypes.c_long
    result = function(ctypes.c_long(number or -1), *(ctypes.c_long(a) if isinstance(a, int) else a for a in args))
    if result < 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))
    return int(result)


def close_fd(fd: int) -> int:
    os.close(fd)
    return fd


def metadata(inputs: Mapping[str, bytes], params: Mapping[str, Any]) -> Converted:
    """Every metadata call the sandbox denies, in order, on params["path"] (a file the worker cannot open)
    and on a file of its own, params["own"] (relative names are in the job directory). Outside the sandbox
    each succeeds, except the three given a bad descriptor (EBADF: the filter answers before the kernel
    looks at it), and the file ends with mode SET_MODES[-1], mtime SET_TIME_NS and of its extended
    attributes only user.c (user.keep, which the test sets, is removed). "readable" are the calls that stay
    open: they tell what a worker can still learn about the file."""
    path, own = params["path"], params["own"]
    fd = os.open(own, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    dir_fd = os.open(os.path.dirname(os.path.abspath(own)), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        calls = {**path_calls(path), **descriptor_calls(fd, dir_fd), **other_calls(params["mount_id"])}
        denied = {name: attempt(call) for name, call in calls.items()}
    finally:
        os.close(fd)
        os.close(dir_fd)
    return Converted({"denied": denied, "readable": {name: attempt(call) for name, call in readable_calls(path).items()}})


def path_calls(path: str) -> dict[str, Callable[[], object]]:
    raw, me = path.encode(), (os.getuid(), os.getgid())
    return {
        "chmod": lambda: os.chmod(path, SET_MODES[0]),
        "fchmodat2": lambda: syscall("fchmodat2", AT_FDCWD, raw, SET_MODES[1], 0),
        "chown": lambda: os.chown(path, *me),
        "lchown": lambda: os.lchown(path, *me),
        "utime": lambda: os.utime(path, ns=(SET_TIME_NS, SET_TIME_NS)),
        "setxattr": lambda: os.setxattr(path, "user.a", b"1"),
        "lsetxattr": lambda: os.setxattr(path, "user.b", b"1", follow_symlinks=False),
        "setxattrat": lambda: xattr_at("setxattrat", raw, b"user.c", b"1"),
        "getxattr": lambda: os.getxattr(path, "user.keep"),
        "lgetxattr": lambda: os.getxattr(path, "user.keep", follow_symlinks=False),
        "getxattrat": lambda: xattr_at("getxattrat", raw, b"user.keep", bytes(64)),
        "listxattr": lambda: os.listxattr(path),
        "llistxattr": lambda: os.listxattr(path, follow_symlinks=False),
        "listxattrat": lambda: syscall("listxattrat", AT_FDCWD, raw, 0, ctypes.create_string_buffer(256), 256),
        "removexattr": lambda: os.removexattr(path, "user.a"),
        "lremovexattr": lambda: os.removexattr(path, "user.b", follow_symlinks=False),
        "removexattrat": lambda: syscall("removexattrat", AT_FDCWD, raw, 0, b"user.keep"),
        "file_getattr": lambda: file_attr("file_getattr", raw),
        "file_setattr": lambda: file_attr("file_setattr", raw),
        "name_to_handle_at": lambda: file_handle(raw),
        "inotify_add_watch": lambda: syscall("inotify_add_watch", -1, raw, IN_ALL_EVENTS),
        "fanotify_mark": lambda: syscall("fanotify_mark", -1, FAN_MARK_ADD, FAN_OPEN, AT_FDCWD, raw),
    }


def xattr_at(call: str, path: bytes, name: bytes, value: bytes) -> int:
    """setxattrat or getxattrat: the value travels in a struct xattr_args {u64 value; u32 size, flags}."""
    buffer = ctypes.create_string_buffer(value, len(value))
    args = ctypes.create_string_buffer(struct.pack("QII", ctypes.addressof(buffer), len(value), 0), 16)
    return syscall(call, AT_FDCWD, path, 0, name, args, 16)


def file_attr(call: str, path: bytes) -> int:
    """file_getattr, or file_setattr with every attribute zero (what a new file has)."""
    return syscall(call, AT_FDCWD, path, ctypes.create_string_buffer(FILE_ATTR_SIZE), FILE_ATTR_SIZE, 0)


def empty_handle() -> ctypes.Array[ctypes.c_char]:
    """struct file_handle {u32 handle_bytes; int handle_type; u8 f_handle[]} with room for any handle."""
    return ctypes.create_string_buffer(struct.pack("Ii", MAX_HANDLE_SZ, 0) + bytes(MAX_HANDLE_SZ))


def file_handle(path: bytes) -> int:
    return syscall("name_to_handle_at", AT_FDCWD, path, empty_handle(), ctypes.byref(ctypes.c_int()), 0)


def descriptor_calls(fd: int, dir_fd: int) -> dict[str, Callable[[], object]]:
    me = (os.getuid(), os.getgid())
    return {
        "fchmod": lambda: os.fchmod(fd, SET_MODES[0]),
        "fchown": lambda: os.fchown(fd, *me),
        "futimens": lambda: os.utime(fd, ns=(SET_TIME_NS, SET_TIME_NS)),
        "fsetxattr": lambda: os.setxattr(fd, "user.f", b"1"),
        "fgetxattr": lambda: os.getxattr(fd, "user.f"),
        "flistxattr": lambda: os.listxattr(fd),
        "fremovexattr": lambda: os.removexattr(fd, "user.f"),
        "FS_IOC_SETFLAGS": lambda: same_again(fd, FS_IOC_GETFLAGS, lockdown_seccomp.FS_IOC_SETFLAGS, 8),
        "FS_IOC_FSSETXATTR": lambda: same_again(fd, FS_IOC_FSGETXATTR, lockdown_seccomp.FS_IOC_FSSETXATTR, FSXATTR_SIZE),
        "flock": lambda: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB),
        "F_SETLEASE": lambda: lease(fd),
        "F_NOTIFY": lambda: watch_directory(dir_fd),
    }


def same_again(fd: int, get: int, put: int, size: int) -> None:
    """Read the descriptor's inode flags or attributes (allowed) and set them to what they are (denied)."""
    current = fcntl.ioctl(fd, get, bytes(size))
    fcntl.ioctl(fd, put, current)


def lease(fd: int) -> None:
    """Take a write lease and give it back at once (nothing else has the file open)."""
    fcntl.fcntl(fd, lockdown_seccomp.F_SETLEASE, fcntl.F_WRLCK)
    fcntl.fcntl(fd, lockdown_seccomp.F_SETLEASE, fcntl.F_UNLCK)


def watch_directory(dir_fd: int) -> None:
    """Ask for a signal when a file is made in the directory, and cancel it at once (the signal, SIGIO,
    would end the process)."""
    fcntl.fcntl(dir_fd, lockdown_seccomp.F_NOTIFY, fcntl.DN_CREATE)
    fcntl.fcntl(dir_fd, lockdown_seccomp.F_NOTIFY, 0)


def other_calls(mount_id: int) -> dict[str, Callable[[], object]]:
    return {
        "inotify_init1": lambda: close_fd(syscall("inotify_init1", os.O_CLOEXEC)),
        "fanotify_init": lambda: close_fd(syscall("fanotify_init", FAN_REPORT_FID, os.O_RDONLY)),
        "open_by_handle_at": lambda: syscall("open_by_handle_at", -1, empty_handle(), 0),
        "listmount": lambda: mount_ids(),
        "statmount": lambda: syscall("statmount", mount_request(mount_id, STATMOUNT_SB_BASIC), ctypes.create_string_buffer(4096), 4096, 0),
    }


def mount_request(mount_id: int, param: int) -> ctypes.Array[ctypes.c_char]:
    """struct mnt_id_req {u32 size, spare; u64 mnt_id, param}."""
    return ctypes.create_string_buffer(struct.pack("IIQQ", 24, 0, mount_id, param), 24)


def mount_ids() -> list[int]:
    """The first mounts listmount gives (outside the sandbox; a statmount needs one)."""
    ids = (ctypes.c_uint64 * 8)()
    count = syscall("listmount", mount_request(LSMT_ROOT, 0), ids, 8, 0)
    return list(ids[:count])


def readable_calls(path: str) -> dict[str, Callable[[], object]]:
    return {
        "stat": lambda: os.stat(path),
        "access": lambda: os.access(path, os.R_OK),
        "statvfs": lambda: os.statvfs(path),
    }
