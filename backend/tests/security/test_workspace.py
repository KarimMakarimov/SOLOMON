"""Path-traversal and sandbox-escape suite for ``security.Workspace`` (roadmap 3.2)."""

from __future__ import annotations

import os
import threading

import pytest

from security import Area, Workspace, WorkspaceError, WorkspaceErrorCode, split_relative_path


pytestmark = [pytest.mark.unit, pytest.mark.security]

SECRET = b"outside secret"


@pytest.fixture
def outside(tmp_path):
    """A directory beside the workspace with a file that must stay unreachable."""

    directory = tmp_path / "outside"
    directory.mkdir()
    (directory / "secret.txt").write_bytes(SECRET)
    return directory


@pytest.fixture
def ws(tmp_path):
    return Workspace(tmp_path / "workspace")


def code_of(call) -> WorkspaceErrorCode:
    with pytest.raises(WorkspaceError) as excinfo:
        call()
    return excinfo.value.code


def assert_no_host_path(error: WorkspaceError, *paths) -> None:
    for path in paths:
        assert str(path) not in error.message


# ---------------------------------------------------------------------------
# Layout and normal use
# ---------------------------------------------------------------------------


def test_creates_the_three_areas_privately(tmp_path):
    workspace = Workspace(tmp_path / "ws")

    for area in ("input", "output", "temporary"):
        path = tmp_path / "ws" / area
        assert path.is_dir()
        assert path.stat().st_mode & 0o077 == 0


def test_write_read_list_round_trip(ws):
    assert ws.write_new("output", "report.txt", "héllo") == "output/report.txt"
    assert ws.write_new(Area.TEMPORARY, "a/b/c.bin", b"\x00\x01", make_parents=True) == "temporary/a/b/c.bin"

    assert ws.read_text("output", "report.txt") == "héllo"
    assert ws.read_bytes("temporary", "a/b/c.bin") == b"\x00\x01"
    assert [(e.name, e.kind, e.size) for e in ws.list_dir("output")] == [("report.txt", "file", 6)]
    assert [(e.name, e.kind) for e in ws.list_dir("temporary", "a")] == [("b", "directory")]
    assert (ws.root / "output" / "report.txt").stat().st_mode & 0o777 == 0o600


def test_unicode_names_are_allowed(ws):
    ws.write_new("output", "отчёт 2026/данные.txt", "ok", make_parents=True)
    assert ws.read_text("output", "отчёт 2026/данные.txt") == "ok"


def test_resolve_returns_a_path_inside_the_area(ws, outside):
    path = ws.resolve("output", "new/report.xlsx")
    assert path == ws.root / "output" / "new" / "report.xlsx"
    assert not (ws.root / "output" / "new").exists()

    (ws.root / "output" / "link").symlink_to(outside)
    assert code_of(lambda: ws.resolve("output", "link/new/x.txt")) == WorkspaceErrorCode.SYMLINK


def test_input_reads_user_files(ws):
    (ws.root / "input" / "data.csv").write_text("a,b\n")
    assert ws.read_text("input", "data.csv") == "a,b\n"


# ---------------------------------------------------------------------------
# Lexical rejection: traversal, absolute paths, odd characters
# ---------------------------------------------------------------------------

TRAVERSAL = [
    "..",
    "../secret.txt",
    "../../outside/secret.txt",
    "a/../../secret.txt",
    "a/..",
    "./secret.txt",
    "a/./b",
    "..\\secret.txt",
    "a\\..\\..\\secret.txt",
    "....//....//secret.txt",
]

ABSOLUTE = [
    "/etc/passwd",
    "//etc/passwd",
    "\\etc\\passwd",
    "C:\\Windows\\win.ini",
    "C:/Windows/win.ini",
    "~/.ssh/id_rsa",
    "~root/.bashrc",
]

MALFORMED = [
    "",
    "   ",
    "a//b",
    "a/",
    "a\x00b",
    "line\nbreak",
    "tab\there",
    "del\x7f",
    " leading",
    "trailing ",
    "x" * 256,
    "a/" * 40 + "b",
    "x" * 1100,
]

UNICODE_TRICKS = [
    "\uff0e\uff0e/secret.txt",          # fullwidth full stops -> ".."
    "\u2025/secret.txt",                # two dot leader -> ".."
    "a\uff0fb",                         # fullwidth solidus -> "/"
    "a\uff3cb",                         # fullwidth reverse solidus -> "\"
    "report\u202etxt.exe",              # right-to-left override
    "a\u200bb",                         # zero-width space
    "\ufeffbom",                        # byte order mark
    "a\u2066b\u2069",                   # bidi isolates
    "\ud800",                           # lone surrogate
    "\u00e9" * 128,                     # 256 bytes in UTF-8
]


@pytest.mark.parametrize("relative", TRAVERSAL + ABSOLUTE + MALFORMED + UNICODE_TRICKS)
@pytest.mark.parametrize("operation", ["read", "write", "resolve", "list"])
def test_bad_paths_are_rejected_before_touching_the_disk(ws, outside, relative, operation):
    if operation == "list" and relative == "":
        pytest.skip("an empty path lists the area itself")
    calls = {
        "read": lambda: ws.read_bytes("input", relative),
        "write": lambda: ws.write_new("output", relative, b"x", make_parents=True),
        "resolve": lambda: ws.resolve("output", relative),
        "list": lambda: ws.list_dir("input", relative),
    }

    with pytest.raises(WorkspaceError) as excinfo:
        calls[operation]()

    assert excinfo.value.code == WorkspaceErrorCode.INVALID_PATH
    assert_no_host_path(excinfo.value, ws.root, outside)
    assert (outside / "secret.txt").read_bytes() == SECRET
    assert not any(ws.root.joinpath("output").iterdir())


@pytest.mark.parametrize("relative", [None, 5, b"file.txt", ["a"]])
def test_non_string_paths_are_rejected(ws, relative):
    assert code_of(lambda: ws.read_bytes("input", relative)) == WorkspaceErrorCode.INVALID_PATH


@pytest.mark.parametrize("area", ["../input", "etc", "", "INPUT", None])
def test_unknown_areas_are_rejected(ws, area):
    assert code_of(lambda: ws.read_bytes(area, "x")) == WorkspaceErrorCode.INVALID_AREA


def test_dotted_names_that_are_not_traversal_are_allowed():
    assert split_relative_path("...") == ("...",)
    assert split_relative_path(".hidden/file.v2.txt") == (".hidden", "file.v2.txt")


# ---------------------------------------------------------------------------
# Symbolic links
# ---------------------------------------------------------------------------


def test_symlinked_file_to_outside_is_not_read(ws, outside):
    (ws.root / "input" / "link.txt").symlink_to(outside / "secret.txt")

    with pytest.raises(WorkspaceError) as excinfo:
        ws.read_bytes("input", "link.txt")

    assert excinfo.value.code == WorkspaceErrorCode.SYMLINK
    assert_no_host_path(excinfo.value, outside, ws.root)


def test_symlinked_directory_to_outside_is_not_traversed(ws, outside):
    (ws.root / "input" / "dir").symlink_to(outside)

    assert code_of(lambda: ws.read_bytes("input", "dir/secret.txt")) == WorkspaceErrorCode.SYMLINK
    assert code_of(lambda: ws.list_dir("input", "dir")) == WorkspaceErrorCode.SYMLINK


def test_write_through_symlinked_directory_is_refused(ws, outside):
    (ws.root / "output" / "dir").symlink_to(outside)

    assert code_of(lambda: ws.write_new("output", "dir/new.txt", "x")) == WorkspaceErrorCode.SYMLINK
    assert sorted(p.name for p in outside.iterdir()) == ["secret.txt"]


def test_write_onto_dangling_symlink_is_refused(ws, outside):
    target = outside / "created-by-attack.txt"
    (ws.root / "output" / "new.txt").symlink_to(target)

    assert code_of(lambda: ws.write_new("output", "new.txt", "x")) in (
        WorkspaceErrorCode.ALREADY_EXISTS,
        WorkspaceErrorCode.SYMLINK,
    )
    assert not target.exists()


def test_symlink_inside_the_area_is_also_refused(ws):
    (ws.root / "input" / "real.txt").write_text("data")
    (ws.root / "input" / "alias.txt").symlink_to(ws.root / "input" / "real.txt")

    assert code_of(lambda: ws.read_bytes("input", "alias.txt")) == WorkspaceErrorCode.SYMLINK


def test_symlink_to_another_area_is_refused(ws):
    (ws.root / "temporary" / "t.txt").write_text("tmp")
    (ws.root / "input" / "tmp").symlink_to(ws.root / "temporary")

    assert code_of(lambda: ws.read_bytes("input", "tmp/t.txt")) == WorkspaceErrorCode.SYMLINK


def test_symlinks_are_listed_but_not_followed(ws, outside):
    (ws.root / "input" / "dir").symlink_to(outside)

    assert [(e.name, e.kind, e.size) for e in ws.list_dir("input")] == [("dir", "symlink", None)]


def test_area_replaced_by_symlink_is_refused(tmp_path, outside):
    root = tmp_path / "ws"
    root.mkdir()
    (root / "input").symlink_to(outside)

    with pytest.raises(WorkspaceError) as excinfo:
        Workspace(root)
    assert excinfo.value.code == WorkspaceErrorCode.INVALID_WORKSPACE


def test_directory_swapped_for_symlink_after_resolve_is_refused(ws, outside):
    """The check is done while opening, so a later swap cannot redirect access."""

    (ws.root / "input" / "dir").mkdir()
    (ws.root / "input" / "dir" / "file.txt").write_text("inside")
    ws.resolve("input", "dir/file.txt")

    os.rename(ws.root / "input" / "dir", ws.root / "input" / "old")
    (ws.root / "input" / "dir").symlink_to(outside)

    assert code_of(lambda: ws.read_bytes("input", "dir/secret.txt")) == WorkspaceErrorCode.SYMLINK


# ---------------------------------------------------------------------------
# Other file types, links and limits
# ---------------------------------------------------------------------------


def test_hard_link_to_outside_file_is_not_read(ws, outside):
    os.link(outside / "secret.txt", ws.root / "input" / "hard.txt")

    with pytest.raises(WorkspaceError) as excinfo:
        ws.read_bytes("input", "hard.txt")
    assert excinfo.value.code == WorkspaceErrorCode.UNSAFE_FILE


def test_fifo_is_rejected_without_blocking(ws):
    os.mkfifo(ws.root / "input" / "pipe")
    outcome = {}

    def _read():
        try:
            ws.read_bytes("input", "pipe")
        except WorkspaceError as exc:
            outcome["code"] = exc.code

    thread = threading.Thread(target=_read, daemon=True)
    thread.start()
    thread.join(timeout=5)

    assert not thread.is_alive(), "reading a FIFO blocked"
    assert outcome["code"] == WorkspaceErrorCode.NOT_A_FILE


def test_directory_is_not_read_as_file(ws):
    (ws.root / "input" / "dir").mkdir()
    assert code_of(lambda: ws.read_bytes("input", "dir")) == WorkspaceErrorCode.NOT_A_FILE


def test_file_used_as_directory(ws):
    (ws.root / "input" / "file").write_text("x")
    assert code_of(lambda: ws.read_bytes("input", "file/child")) == WorkspaceErrorCode.NOT_A_DIRECTORY


def test_missing_file(ws):
    with pytest.raises(WorkspaceError) as excinfo:
        ws.read_bytes("input", "missing/file.txt")
    assert excinfo.value.code == WorkspaceErrorCode.NOT_FOUND
    assert excinfo.value.message == "'input/missing' does not exist."


def test_read_size_limit(ws):
    (ws.root / "input" / "big.bin").write_bytes(b"x" * 11)

    assert ws.read_bytes("input", "big.bin", max_bytes=11) == b"x" * 11
    assert code_of(lambda: ws.read_bytes("input", "big.bin", max_bytes=10)) == WorkspaceErrorCode.TOO_LARGE


def test_non_utf8_text(ws):
    (ws.root / "input" / "latin1.txt").write_bytes("é".encode("latin-1"))
    assert code_of(lambda: ws.read_text("input", "latin1.txt")) == WorkspaceErrorCode.NOT_A_FILE


# ---------------------------------------------------------------------------
# Write policy
# ---------------------------------------------------------------------------


def test_input_is_read_only(ws):
    assert code_of(lambda: ws.write_new("input", "x.txt", "x")) == WorkspaceErrorCode.READ_ONLY
    assert code_of(lambda: ws.make_dir("input", "d")) == WorkspaceErrorCode.READ_ONLY


def test_existing_files_are_never_overwritten(ws):
    ws.write_new("output", "report.txt", "first")

    with pytest.raises(WorkspaceError) as excinfo:
        ws.write_new("output", "report.txt", "second")

    assert excinfo.value.code == WorkspaceErrorCode.ALREADY_EXISTS
    assert ws.read_text("output", "report.txt") == "first"


def test_parents_are_not_created_unless_asked(ws):
    assert code_of(lambda: ws.write_new("output", "new/dir/f.txt", "x")) == WorkspaceErrorCode.NOT_FOUND
    assert ws.make_dir("output", "new/dir") == "output/new/dir"
    assert ws.write_new("output", "new/dir/f.txt", "x") == "output/new/dir/f.txt"


def test_from_settings_uses_workspace_root(monkeypatch, tmp_path):
    import settings

    monkeypatch.setattr(
        settings, "get_settings",
        lambda: settings.load_settings({"SOLOMON_WORKSPACE_ROOT": str(tmp_path / "w")}),
    )

    assert Workspace.from_settings().root == tmp_path / "w"
