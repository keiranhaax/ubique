"""create_directory, list_directory, move_file and get_file_info through MCP, against the real agent."""

import os

import pytest


# --- create_directory ------------------------------------------------------------------------------


def test_create_directory_makes_nested_directories(hub, workspace):
    target = workspace / "a" / "b" / "c"
    reply = hub.call("create_directory", path=str(target))
    assert not reply.is_error
    assert reply.text == f"Successfully created directory {target}"
    assert target.is_dir()


def test_create_directory_on_an_existing_directory_says_so(hub, workspace):
    reply = hub.call("create_directory", path=str(workspace))
    assert not reply.is_error
    assert reply.text == f"Directory {workspace} already exists"


def test_create_directory_over_a_file_is_an_error(hub, workspace):
    path = workspace / "f"
    path.write_text("x")
    reply = hub.call("create_directory", path=str(path))
    assert reply.is_error
    assert "exists and is not a directory" in reply.text


def test_create_directory_outside_the_allowed_directories_is_refused(hub, tmp_path):
    target = tmp_path / "made"
    reply = hub.call("create_directory", path=str(target))
    assert reply.is_error
    assert "outside the allowed directories" in reply.text
    assert not target.exists()


# --- list_directory --------------------------------------------------------------------------------


@pytest.fixture
def tree(workspace):
    (workspace / "src" / "tools" / "deep").mkdir(parents=True)
    (workspace / "src" / "index.ts").write_text("x")
    (workspace / "src" / "tools" / "fs.ts").write_text("x")
    (workspace / "src" / "tools" / "deep" / "bottom.txt").write_text("x")
    (workspace / "README.md").write_text("x")
    return workspace


def test_list_directory_defaults_to_depth_2(hub, tree):
    reply = hub.call("list_directory", path=str(tree))
    assert not reply.is_error
    assert reply.text.split("\n") == [
        "[FILE] README.md",
        "[DIR] src",
        "[FILE] src/index.ts",
        "[DIR] src/tools",
    ]


def test_list_directory_depth_1_shows_direct_contents(hub, tree):
    reply = hub.call("list_directory", path=str(tree), depth=1)
    assert reply.text.split("\n") == ["[FILE] README.md", "[DIR] src"]


def test_list_directory_depth_4_reaches_the_bottom(hub, tree):
    reply = hub.call("list_directory", path=str(tree), depth=4)
    assert "[FILE] src/tools/deep/bottom.txt" in reply.text.split("\n")


def test_list_directory_caps_the_depth_with_a_note(hub, tree):
    reply = hub.call("list_directory", path=str(tree), depth=50)
    assert "[FILE] src/tools/deep/bottom.txt" in reply.text
    assert reply.text.endswith("\n[NOTE] depth is capped at 10; list a subdirectory to go deeper")


def test_large_nested_directories_show_a_warning(hub, workspace):
    many = workspace / "node_modules"
    many.mkdir()
    for i in range(130):
        (many / f"pkg{i:03d}").write_text("x")
    reply = hub.call("list_directory", path=str(workspace))
    lines = reply.text.split("\n")
    assert "[WARNING] node_modules: 30 items hidden (showing first 100 of 130 total)" in lines
    assert sum(line.startswith("[FILE] node_modules/") for line in lines) == 100
    top = hub.call("list_directory", path=str(many), depth=1)
    assert len(top.text.split("\n")) == 130


def test_an_empty_directory_says_so(hub, workspace):
    reply = hub.call("list_directory", path=str(workspace))
    assert not reply.is_error
    assert reply.text == "(empty directory)"


def test_a_missing_directory_shows_not_found(hub, workspace):
    missing = workspace / "nope"
    reply = hub.call("list_directory", path=str(missing))
    assert reply.is_error
    assert reply.text.startswith(f"[NOT_FOUND] {missing}")


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads unreadable directories")
def test_unreadable_directories_show_denied(hub, workspace):
    locked = workspace / "locked"
    locked.mkdir()
    (locked / "inside.txt").write_text("x")
    locked.chmod(0)
    try:
        nested = hub.call("list_directory", path=str(workspace))
        assert "[DIR] locked" in nested.text.split("\n")
        assert "[DENIED] locked" in nested.text.split("\n")
        root = hub.call("list_directory", path=str(locked))
        assert root.text == f"[DENIED] {locked}"
    finally:
        locked.chmod(0o755)


def test_list_directory_on_a_file_is_an_error(hub, workspace):
    path = workspace / "f.txt"
    path.write_text("x")
    reply = hub.call("list_directory", path=str(path))
    assert reply.is_error
    assert "is not a directory" in reply.text


@pytest.mark.parametrize(("depth", "message"), [(0, "depth must be at least 1"), (1.5, "depth must be a whole number")])
def test_bad_depths_are_refused(hub, workspace, depth, message):
    reply = hub.call("list_directory", path=str(workspace), depth=depth)
    assert reply.is_error
    assert message in reply.text


def test_a_long_listing_is_cut_at_the_budget(make_hub, real_agent, workspace):
    hub = make_hub(real_agent, response_chars=1500)
    for i in range(300):
        (workspace / f"file-number-{i:04d}.txt").write_text("x")
    reply = hub.call("list_directory", path=str(workspace))
    assert not reply.is_error
    assert len(reply.text) <= 1500
    assert reply.text.startswith("[FILE] file-number-0000.txt\n")
    assert "list a subdirectory or use a smaller depth" in reply.text


def test_list_directory_outside_the_allowed_directories_is_refused(hub, tmp_path):
    reply = hub.call("list_directory", path=str(tmp_path))
    assert reply.is_error
    assert "outside the allowed directories" in reply.text


# --- move_file -------------------------------------------------------------------------------------


def test_move_file_renames_a_file(hub, workspace):
    source, destination = workspace / "a.txt", workspace / "b.txt"
    source.write_text("content")
    reply = hub.call("move_file", source=str(source), destination=str(destination))
    assert not reply.is_error
    assert reply.text == f"Successfully moved {source} to {destination}"
    assert not source.exists()
    assert destination.read_text() == "content"


def test_move_file_moves_a_directory_into_another(hub, workspace):
    (workspace / "dir" / "sub").mkdir(parents=True)
    (workspace / "target").mkdir()
    reply = hub.call("move_file", source=str(workspace / "dir"), destination=str(workspace / "target" / "dir"))
    assert not reply.is_error
    assert (workspace / "target" / "dir" / "sub").is_dir()


def test_move_file_does_not_replace_an_existing_destination(hub, workspace):
    source, destination = workspace / "a.txt", workspace / "b.txt"
    source.write_text("new")
    destination.write_text("old")
    reply = hub.call("move_file", source=str(source), destination=str(destination))
    assert reply.is_error
    assert f"Cannot move {source} to {destination}: the destination already exists" in reply.text
    assert "does not replace existing files" in reply.text
    assert source.read_text() == "new"
    assert destination.read_text() == "old"


def test_move_file_with_a_missing_source_is_an_error(hub, workspace):
    reply = hub.call("move_file", source=str(workspace / "nope"), destination=str(workspace / "b"))
    assert reply.is_error
    assert "no such file or directory" in reply.text


def test_move_file_out_of_the_allowed_directories_is_refused(hub, workspace, tmp_path):
    source = workspace / "a.txt"
    source.write_text("stay")
    reply = hub.call("move_file", source=str(source), destination=str(tmp_path / "a.txt"))
    assert reply.is_error
    assert "outside the allowed directories" in reply.text
    assert source.read_text() == "stay"
    assert not (tmp_path / "a.txt").exists()


# --- get_file_info ---------------------------------------------------------------------------------


def info_lines(reply) -> dict[str, str]:
    return dict(line.split(": ", 1) for line in reply.text.split("\n"))


def test_get_file_info_on_a_text_file_has_line_facts(hub, workspace):
    path = workspace / "a.txt"
    path.write_text("one\ntwo\nthree\n")
    path.chmod(0o640)
    reply = hub.call("get_file_info", path=str(path))
    assert not reply.is_error
    info = info_lines(reply)
    assert info["path"] == str(path)
    assert info["type"] == "file"
    assert info["size"] == "14"
    assert info["permissions"] == "0640 (-rw-r-----)"
    assert info["text"] == "true"
    assert info["lineCount"] == "3"
    assert info["lastLine"] == "2"
    assert info["appendPosition"] == "3"
    assert info["modified"].startswith("20")
    assert list(info)[:3] == ["path", "type", "size"]


def test_get_file_info_on_a_directory_has_no_line_facts(hub, workspace):
    reply = hub.call("get_file_info", path=str(workspace))
    info = info_lines(reply)
    assert info["type"] == "directory"
    assert "lineCount" not in info
    assert "text" not in info


def test_get_file_info_on_a_binary_file(hub, workspace):
    path = workspace / "b.bin"
    path.write_bytes(b"\x00\x01")
    info = info_lines(hub.call("get_file_info", path=str(path)))
    assert info["text"] == "false"
    assert "lineCount" not in info


def test_get_file_info_on_a_missing_path_is_an_error(hub, workspace):
    reply = hub.call("get_file_info", path=str(workspace / "nope"))
    assert reply.is_error
    assert "no such file or directory" in reply.text


def test_get_file_info_outside_the_allowed_directories_is_refused(hub, tmp_path):
    reply = hub.call("get_file_info", path=str(tmp_path))
    assert reply.is_error
    assert "outside the allowed directories" in reply.text
