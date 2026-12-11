"""write_file and edit_block through MCP, against the real temporary agent."""

import errno
import os
import stat

import pytest

from conftest import fixture_bytes, put_fixture, set_access_list

IMAGE = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR image bytes"

XLS_FOR_GOOD = "will not support the legacy .xls format"


def numbered(count: int) -> str:
    return "".join(f"line {i}\n" for i in range(count))


# --- write_file ------------------------------------------------------------------------------------


def test_write_file_rewrites_then_appends(hub, workspace):
    path = workspace / "out.txt"
    first = hub.call("write_file", path=str(path), content="one\ntwo\n")
    assert not first.is_error
    assert first.text == f"Successfully wrote to {path} (2 lines)"
    second = hub.call("write_file", path=str(path), content="three\n", mode="append")
    assert not second.is_error
    assert second.text == f"Successfully appended to {path} (1 lines; the file now has 3 lines)"
    assert path.read_text() == "one\ntwo\nthree\n"


def test_write_file_rewrites_by_default(hub, workspace):
    path = workspace / "out.txt"
    path.write_text("old content\n")
    reply = hub.call("write_file", path=str(path), content="new")
    assert reply.text == f"Successfully wrote to {path} (1 lines)"
    assert path.read_text() == "new"


def test_an_empty_write_counts_zero_lines(hub, workspace):
    path = workspace / "empty.txt"
    reply = hub.call("write_file", path=str(path), content="")
    assert reply.text == f"Successfully wrote to {path} (0 lines)"
    assert path.read_text() == ""


def test_a_write_over_the_line_limit_is_written_with_a_performance_note(hub, workspace):
    path = workspace / "long.txt"
    reply = hub.call("write_file", path=str(path), content=numbered(60))
    assert not reply.is_error
    assert reply.text.startswith(f"Successfully wrote to {path} (60 lines)")
    assert "more than fileWriteLineLimit (50)" in reply.text
    assert "mode='append'" in reply.text
    assert path.read_text() == numbered(60)


def test_a_write_at_the_line_limit_has_no_note(hub, workspace):
    path = workspace / "fifty.txt"
    reply = hub.call("write_file", path=str(path), content=numbered(50))
    assert reply.text == f"Successfully wrote to {path} (50 lines)"


def test_the_write_line_limit_follows_the_setting(make_hub, real_agent, workspace):
    hub = make_hub(real_agent)
    hub.context.runtime.set("fileWriteLineLimit", 3)
    path = workspace / "five.txt"
    reply = hub.call("write_file", path=str(path), content=numbered(5), mode="append")
    assert "more than fileWriteLineLimit (3)" in reply.text
    assert path.read_text() == numbered(5)


def test_write_file_refuses_xls_for_good_and_says_to_convert(hub, workspace):
    path = workspace / "old.XLS"
    reply = hub.call("write_file", path=str(path), content='[["a"]]')
    assert reply.is_error
    assert f"write_file does not support .xls files ({path})" in reply.text
    assert XLS_FOR_GOOD in reply.text
    assert "Convert the file to .xlsx" in reply.text
    assert not path.exists()


@pytest.mark.parametrize("mode", ["rewrite", "append"])
@pytest.mark.parametrize("name", ["pic.png", "pic.jpg", "pic.JPEG", "anim.gif", "pic.webp"])
def test_write_file_never_replaces_an_image_with_text(hub, workspace, name, mode):
    path = workspace / name
    path.write_bytes(IMAGE)
    reply = hub.call("write_file", path=str(path), content="not an image\n", mode=mode)
    assert reply.is_error
    assert f"write_file cannot change image files ({path})" in reply.text
    assert "would replace the image" in reply.text
    assert path.read_bytes() == IMAGE


def test_write_file_does_not_create_an_image_from_text(hub, workspace):
    path = workspace / "new.png"
    reply = hub.call("write_file", path=str(path), content="text")
    assert reply.is_error
    assert "write_file cannot change image files" in reply.text
    assert not path.exists()


def test_write_file_points_pdf_to_write_pdf(hub, workspace):
    path = workspace / "doc.pdf"
    reply = hub.call("write_file", path=str(path), content="# Title")
    assert reply.is_error
    assert f"write_file does not create PDF files ({path}): use write_pdf to create a PDF from markdown." in reply.text
    assert not path.exists()


def test_write_file_outside_the_allowed_directories_is_refused(hub, tmp_path):
    path = tmp_path / "nope.txt"
    reply = hub.call("write_file", path=str(path), content="x")
    assert reply.is_error
    assert "outside the allowed directories" in reply.text
    assert not path.exists()


def test_write_file_into_a_missing_directory_is_an_error(hub, workspace):
    reply = hub.call("write_file", path=str(workspace / "no" / "such" / "dir.txt"), content="x")
    assert reply.is_error
    assert "no such file or directory" in reply.text


# --- edit_block ------------------------------------------------------------------------------------


def test_edit_block_replaces_one_exact_match(hub, workspace):
    path = workspace / "code.py"
    path.write_text("def f():\n    return 1\n")
    reply = hub.call("edit_block", file_path=str(path), old_string="return 1", new_string="return 2")
    assert not reply.is_error
    assert reply.text == f"Successfully applied 1 edit to {path}"
    assert path.read_text() == "def f():\n    return 2\n"


def test_edit_block_replaces_the_expected_number_of_matches(hub, workspace):
    path = workspace / "code.py"
    path.write_text("x = 1\ny = 1\n")
    reply = hub.call("edit_block", file_path=str(path), old_string="1", new_string="2", expected_replacements=2)
    assert reply.text == f"Successfully applied 2 edits to {path}"
    assert path.read_text() == "x = 2\ny = 2\n"


def test_a_count_mismatch_changes_nothing_and_says_how_many(hub, workspace):
    path = workspace / "code.py"
    path.write_text("x = 1\ny = 1\nz = 1\n")
    reply = hub.call("edit_block", file_path=str(path), old_string="= 1", new_string="= 2")
    assert reply.is_error
    assert "Expected 1 occurrence of old_string but found 3" in reply.text
    assert "set expected_replacements to 3" in reply.text
    assert path.read_text() == "x = 1\ny = 1\nz = 1\n"


def test_a_near_miss_shows_the_character_diff(hub, workspace):
    path = workspace / "code.py"
    path.write_text("import os\n\ndef greet(name):\n    print('hello', name)\n\ngreet('world')\n")
    reply = hub.call(
        "edit_block",
        file_path=str(path),
        old_string="def greet(name):\n    print('helo', name)",
        new_string="def greet(name):\n    print('hi', name)",
    )
    assert reply.is_error
    assert f"Exact match not found in {path}, but found similar text" in reply.text
    assert "starting at line 3 (read_file offset=2)" in reply.text
    assert "print('hel{+l+}o', name)" in reply.text
    assert "% similarity" in reply.text
    assert "def greet(name):\n    print('hello', name)" in reply.text
    assert path.read_text().count("hello") == 1


def test_a_distant_miss_says_not_found_and_shows_the_closest_text(hub, workspace):
    path = workspace / "notes.txt"
    path.write_text("alpha beta gamma\ndelta epsilon\n")
    reply = hub.call("edit_block", file_path=str(path), old_string="completely different words", new_string="x")
    assert reply.is_error
    assert f"Search content not found in {path}" in reply.text
    assert "below the 70% threshold" in reply.text
    assert "{-" in reply.text


def test_a_miss_in_an_empty_file_says_not_found(hub, workspace):
    path = workspace / "empty.txt"
    path.write_text("")
    reply = hub.call("edit_block", file_path=str(path), old_string="anything", new_string="x")
    assert reply.is_error
    assert f"Search content not found in {path}." in reply.text
    assert "similar" not in reply.text


def test_a_large_edit_is_applied_with_a_warning(hub, workspace):
    path = workspace / "big.txt"
    path.write_text("start\nend\n")
    reply = hub.call("edit_block", file_path=str(path), old_string="start\n", new_string=numbered(60))
    assert not reply.is_error
    assert reply.text.startswith(f"Successfully applied 1 edit to {path}")
    assert "replacement text has 60 lines, more than fileWriteLineLimit (50)" in reply.text
    assert path.read_text() == numbered(60) + "end\n"


def test_a_large_search_text_warns_about_the_search_text(make_hub, real_agent, workspace):
    hub = make_hub(real_agent)
    hub.context.runtime.set("fileWriteLineLimit", 2)
    path = workspace / "abc.txt"
    path.write_text("a\nb\nc\n")
    reply = hub.call("edit_block", file_path=str(path), old_string="a\nb\nc\n", new_string="z\n")
    assert not reply.is_error
    assert "search text has 3 lines, more than fileWriteLineLimit (2)" in reply.text


@pytest.mark.parametrize(
    "extra",
    [{"range": "Sheet1!A1:B2"}, {"content": [["a"]]}, {"options": {"mode": "x"}}],
    ids=["range", "content", "options"],
)
def test_excel_edit_parameters_are_refused_for_text_files(hub, workspace, extra):
    path = workspace / "a.txt"
    path.write_text("x\n")
    reply = hub.call("edit_block", file_path=str(path), old_string="x", new_string="y", **extra)
    assert reply.is_error
    assert reply.text.endswith(
        "edit_block's range and content parameters are for Excel files, and no file type takes its options "
        "parameter. For a text file, use old_string and new_string."
    )
    assert path.read_text() == "x\n"


@pytest.mark.parametrize("name", ["pic.png", "pic.jpg", "pic.jpeg", "anim.gif", "pic.webp"])
def test_edit_block_never_edits_an_image(hub, workspace, name):
    path = workspace / name
    path.write_bytes(IMAGE)
    reply = hub.call("edit_block", file_path=str(path), old_string="image", new_string="text")
    assert reply.is_error
    assert f"edit_block cannot change image files ({path})" in reply.text
    assert path.read_bytes() == IMAGE


def test_edit_block_refuses_xls_for_good(hub, workspace):
    path = workspace / "old.xls"
    path.write_bytes(b"Old")
    reply = hub.call("edit_block", file_path=str(path), old_string="Old", new_string="New")
    assert reply.is_error
    assert f"edit_block does not support .xls files ({path})" in reply.text
    assert XLS_FOR_GOOD in reply.text
    assert path.read_bytes() == b"Old"


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"new_string": "x"}, "edit_block on a text file needs old_string and new_string"),
        ({"old_string": "x"}, "edit_block on a text file needs old_string and new_string"),
        ({"old_string": "", "new_string": "x"}, "old_string must not be empty"),
        ({"old_string": "a", "new_string": "b", "expected_replacements": 0}, "must be at least 1"),
        ({"old_string": "a", "new_string": "b", "expected_replacements": 1.5}, "must be a whole number"),
    ],
)
def test_bad_edit_arguments_are_refused(hub, workspace, arguments, message):
    path = workspace / "a.txt"
    path.write_text("a\n")
    reply = hub.call("edit_block", file_path=str(path), **arguments)
    assert reply.is_error
    assert message in reply.text
    assert path.read_text() == "a\n"


def test_edit_block_refuses_a_binary_file(hub, workspace):
    path = workspace / "blob.bin"
    path.write_bytes(b"abc\x00def")
    reply = hub.call("edit_block", file_path=str(path), old_string="abc", new_string="xyz")
    assert reply.is_error
    assert "binary" in reply.text
    assert path.read_bytes() == b"abc\x00def"


def test_edit_block_outside_the_allowed_directories_is_refused(hub, tmp_path):
    path = tmp_path / "a.txt"
    path.write_text("a\n")
    reply = hub.call("edit_block", file_path=str(path), old_string="a", new_string="b")
    assert reply.is_error
    assert "outside the allowed directories" in reply.text
    assert path.read_text() == "a\n"



# --- what a rewrite keeps ----------------------------------------------------------------------------
# A rewrite or an edit changes the file's content and nothing else: every hard link, a symbolic link
# on the way, the owner, the group, the mode and the extended attributes stay.

REWRITES = {
    "write_file": lambda hub, path: hub.call("write_file", path=str(path), content="new\n"),
    "edit_block": lambda hub, path: hub.call("edit_block", file_path=str(path), old_string="old", new_string="new"),
}


@pytest.mark.parametrize("tool", REWRITES)
def test_a_rewrite_keeps_every_hard_link(hub, workspace, tool):
    path, other = workspace / "a.txt", workspace / "b.txt"
    path.write_text("old\n")
    os.link(path, other)
    inode = path.stat().st_ino
    reply = REWRITES[tool](hub, path)
    assert not reply.is_error, reply.text
    assert other.read_text() == "new\n"
    assert path.stat().st_ino == other.stat().st_ino == inode
    assert path.stat().st_nlink == 2
    assert sorted(entry.name for entry in workspace.iterdir()) == ["a.txt", "b.txt"]


def test_an_excel_edit_keeps_every_hard_link(hub, workspace):
    path = put_fixture(workspace, "excel/handmade.xlsx")
    other = workspace / "linked.xlsx"
    os.link(path, other)
    inode = path.stat().st_ino
    reply = hub.call("edit_block", file_path=str(path), range="Sales!B3:C3", content=[[111, 222]])
    assert not reply.is_error, reply.text
    assert other.read_bytes() != fixture_bytes("excel/handmade.xlsx")
    assert other.read_bytes() == path.read_bytes()
    assert path.stat().st_ino == other.stat().st_ino == inode


def test_an_append_keeps_every_hard_link(hub, workspace):
    path, other = workspace / "a.log", workspace / "b.log"
    path.write_text("one\n")
    os.link(path, other)
    reply = hub.call("write_file", path=str(path), content="two\n", mode="append")
    assert not reply.is_error, reply.text
    assert other.read_text() == "one\ntwo\n"
    assert path.stat().st_ino == other.stat().st_ino


@pytest.mark.parametrize("tool", REWRITES)
def test_a_rewrite_through_a_symlink_keeps_the_link(hub, workspace, tool):
    target, link = workspace / "target.txt", workspace / "link.txt"
    target.write_text("old\n")
    link.symlink_to("target.txt")
    reply = REWRITES[tool](hub, link)
    assert not reply.is_error, reply.text
    assert link.is_symlink() and os.readlink(link) == "target.txt"
    assert target.read_text() == "new\n"


@pytest.mark.parametrize("mode", ["rewrite", "append"])
def test_a_write_through_a_dangling_symlink_is_refused(hub, workspace, mode):
    link = workspace / "link.txt"
    link.symlink_to("missing.txt")
    reply = hub.call("write_file", path=str(link), content="x", mode=mode)
    assert reply.is_error
    assert "dangling symlink" in reply.text
    assert link.is_symlink() and os.readlink(link) == "missing.txt"
    assert [entry.name for entry in workspace.iterdir()] == ["link.txt"]


def test_a_write_through_a_symlink_to_a_directory_is_refused(hub, workspace):
    (workspace / "sub").mkdir()
    link = workspace / "link"
    link.symlink_to("sub")
    reply = hub.call("write_file", path=str(link), content="x")
    assert reply.is_error
    assert "is a directory" in reply.text
    assert link.is_symlink() and list((workspace / "sub").iterdir()) == []


def other_group(path) -> int:
    """A group this user is in that path does not have yet, or a skip."""
    for gid in os.getgroups():
        if gid != path.stat().st_gid:
            return gid
    pytest.skip("this user belongs to no second group to give a file")


@pytest.mark.parametrize("tool", REWRITES)
def test_a_rewrite_keeps_the_group_and_mode(hub, workspace, tool):
    path = workspace / "group.txt"
    path.write_text("old\n")
    gid = other_group(path)
    os.chown(path, -1, gid)
    path.chmod(0o640)
    reply = REWRITES[tool](hub, path)
    assert not reply.is_error, reply.text
    info = path.stat()
    assert (info.st_uid, info.st_gid, info.st_mode & 0o7777) == (os.geteuid(), gid, 0o640)
    assert path.read_text() == "new\n"


@pytest.mark.parametrize("tool", REWRITES)
def test_a_rewrite_keeps_extended_attributes(hub, workspace, tool):
    path = workspace / "attrs.txt"
    path.write_text("old\n")
    try:
        os.setxattr(path, "user.ubique-test", b"kept")
    except OSError as error:
        if error.errno in (errno.ENOTSUP, errno.EPERM):
            pytest.skip(f"the workspace filesystem keeps no user extended attributes: {error}")
        raise
    set_access_list(path, users=[(65534, 4)])
    access_list = os.getxattr(path, "system.posix_acl_access")
    reply = REWRITES[tool](hub, path)
    assert not reply.is_error, reply.text
    assert os.getxattr(path, "user.ubique-test") == b"kept"
    assert os.getxattr(path, "system.posix_acl_access") == access_list
    assert path.read_text() == "new\n"


@pytest.mark.parametrize("mode", ["rewrite", "append"])
def test_a_write_to_a_fifo_is_refused_at_once(hub, workspace, mode):
    pipe = workspace / "pipe"
    os.mkfifo(pipe)
    reply = hub.call("write_file", path=str(pipe), content="x", mode=mode)
    assert reply.is_error
    assert f"{pipe} is not a regular file" in reply.text
    assert stat.S_ISFIFO(os.lstat(pipe).st_mode)


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes to any directory")
@pytest.mark.parametrize("tool", REWRITES)
def test_a_rewrite_in_a_directory_this_user_cannot_write_to_writes_into_the_file(hub, workspace, tool):
    path = workspace / "locked.txt"
    path.write_text("old\n")
    inode = path.stat().st_ino
    workspace.chmod(0o555)
    try:
        reply = REWRITES[tool](hub, path)
    finally:
        workspace.chmod(0o755)
    assert not reply.is_error, reply.text
    assert path.read_text() == "new\n"
    assert path.stat().st_ino == inode
