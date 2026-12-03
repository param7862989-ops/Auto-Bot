"""Races against a real second process.

``tests/test_policy.py`` forces each race at an exact moment inside one process. These
tests use another process instead, in two ways:

* Deterministic: while a call holds a directory, another process tries to change it.
* Concurrent: ``race_attacker.py`` changes the workspace in a loop while the tools run.

A concurrent run can only show that a problem was not observed, never that it cannot
happen. So each run that can has a control: a naive check-then-open reader in the same loop,
against the same attacker. If the control never reads the outside file, the attacker was not
acting inside a check-to-use gap, the run shows nothing, and it does not pass.

The control's gap is deliberately widened by ``CONTROL_GAP_SECONDS``, because a directory swap
takes several steps and could not otherwise land inside it. So the control shows the attacker
is really changing the disk between a check and a use. It does not show that the attacker hit
the far smaller windows in the hardened code on any given run.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path

import pytest

from support import link_file, security_skip, write
from universal_ai_tools import workspace as workspace_module
from universal_ai_tools.config import ENV_WORKSPACE, load_config
from universal_ai_tools.filesystem import list_files, read_file, search_files, write_file
from universal_ai_tools.workspace import Workspace, WorkspaceError, is_link

INSIDE = "INSIDE"
OTHER = "OTHER"
OUTSIDE = "SYNTHETIC-OUTSIDE-CONTENT"
OUTSIDE_ONLY_NAME = "only-outside.txt"
ATTACKER = Path(__file__).with_name("race_attacker.py")

MINIMUM_SECONDS = 2.0
MAXIMUM_SECONDS = 20.0
CONTROL_GAP_SECONDS = 0.002

# "exchange" is an atomic swap, which only Linux offers.
LINK_KINDS = ["junction", "symlink"] if sys.platform == "win32" else ["symlink", "exchange"]
FILE_LINK_KINDS = ["symlink"] if sys.platform == "win32" else ["symlink", "exchange"]

# Runs in the other process. Exit status 3 means the operating system refused.
_TRY_OPERATION = """
import os, sys
operation, first, *rest = sys.argv[1:]
try:
    getattr(os, operation)(first, *rest)
except PermissionError:
    sys.exit(3)
"""
_TRY_READ = """
import sys
try:
    open(sys.argv[1], "rb").close()
except PermissionError:
    sys.exit(3)
"""
_SWAP_FOR_LINK = """
import os, sys
directory, moved, target = sys.argv[1:]
os.rename(directory, moved)
os.symlink(target, directory, target_is_directory=True)
"""
REFUSED = 3


def in_other_process(script: str, *arguments: Path | str) -> int:
    done = subprocess.run(
        [sys.executable, "-c", script, *map(str, arguments)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert done.returncode in (0, REFUSED), done.stderr
    return done.returncode


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "workspace"
    path.mkdir()
    return path


@pytest.fixture
def workspace(root: Path) -> Workspace:
    return Workspace(load_config({ENV_WORKSPACE: str(root)}).workspace_root)


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    path = tmp_path / "outside"
    path.mkdir()
    write(path / "a.txt", OUTSIDE)
    return path


# Deterministic: another process acts while a call holds a directory or file.


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX allows renaming an open directory")
def test_other_process_swap_cannot_redirect_a_pinned_read(
    workspace: Workspace, root: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The swap really happens; the read still reaches the directory that was checked."""
    write(root / "sub" / "a.txt", INSIDE)
    real_open = workspace_module._open_file

    def swap_then_open(directory: workspace_module._Directory, name: str) -> int:
        assert in_other_process(_SWAP_FOR_LINK, root / "sub", root / "sub-real", outside) == 0
        return real_open(directory, name)

    monkeypatch.setattr(workspace_module, "_open_file", swap_then_open)

    assert read_file(workspace, "sub/a.txt").content == INSIDE
    assert (root / "sub").is_symlink()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX allows renaming an open directory")
def test_other_process_swap_cannot_redirect_a_pinned_listing(
    workspace: Workspace, root: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(root / "sub" / "inside.txt", INSIDE)
    real_scan = workspace_module._scan_entries

    def swap_then_scan(directory: workspace_module._Directory) -> list[os.DirEntry[str]]:
        assert in_other_process(_SWAP_FOR_LINK, root / "sub", root / "sub-real", outside) == 0
        return real_scan(directory)

    monkeypatch.setattr(workspace_module, "_scan_entries", swap_then_scan)

    assert [entry.path for entry in list_files(workspace, "sub").entries] == ["sub/inside.txt"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX allows renaming an open directory")
def test_other_process_swap_during_a_write_leaves_nothing_outside(
    workspace: Workspace, root: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (root / "sub").mkdir()
    real_create = workspace_module._create_new_file

    def swap_then_create(directory: workspace_module._Directory, name: str) -> object:
        assert in_other_process(_SWAP_FOR_LINK, root / "sub", root / "sub-real", outside) == 0
        return real_create(directory, name)

    monkeypatch.setattr(workspace_module, "_create_new_file", swap_then_create)

    with pytest.raises(WorkspaceError, match="directory changed while the file was being created"):
        write_file(workspace, "sub/new.txt", "data")

    assert sorted(os.listdir(outside)) == ["a.txt"]
    assert os.listdir(root / "sub-real") == []


# Deterministic: the hard-link substitution the concurrent test races for, forced at each
# moment of a read. The attacker's cycle is: remove sub/a.txt, hard-link the outside file
# there, remove that link, write a new inside file. A read must never return the outside
# file's content, whichever step lands between which of the read's own steps.


def _hard_link_substitution(
    monkeypatch: pytest.MonkeyPatch,
    root: Path,
    outside: Path,
    *,
    after_open: Callable[[Path, Path], None],
    before_real_path: Callable[[Path, Path], None] | None = None,
    before_read: Callable[[Path, Path], None] | None = None,
) -> None:
    """Start with sub/a.txt hard-linked to the outside file (as the walk and resolve see
    it), then run the given attacker steps at the named points of the read."""
    target = root / "sub" / "a.txt"
    target.parent.mkdir(exist_ok=True)
    if target.exists():
        target.unlink()
    os.link(outside / "a.txt", target)
    real_open = workspace_module._open_file
    real_path = workspace_module._real_path_of_fd
    real_read = workspace_module._read_up_to

    def opened(directory: object, name: str) -> int:
        fd = real_open(directory, name)  # type: ignore[arg-type]
        after_open(target, outside)
        return fd

    def located(fd: int) -> str:
        if before_real_path is not None:
            before_real_path(target, outside)
        return real_path(fd)

    def reading(fd: int, limit: int) -> bytes:
        if before_read is not None:
            before_read(target, outside)
        return real_read(fd, limit)

    monkeypatch.setattr(workspace_module, "_open_file", opened)
    monkeypatch.setattr(workspace_module, "_real_path_of_fd", located)
    monkeypatch.setattr(workspace_module, "_read_up_to", reading)


def _unlink(target: Path, _outside: Path) -> None:
    target.unlink()


def _relink(target: Path, outside: Path) -> None:
    """The rest of the attacker's cycle: a new inside file, removed, then the link again."""
    if target.exists():
        target.unlink()
    write(target, INSIDE)
    target.unlink()
    os.link(outside / "a.txt", target)
    # Any lookup through the workspace name (the attacker's next step, a directory scan)
    # makes macOS report that name for the open file (F_GETPATH), so the real-path check
    # sees an inside path while the link count read before the relink still says 1.
    os.lstat(target)


def _replace_with_inside(target: Path, _outside: Path) -> None:
    if target.exists():
        target.unlink()
    write(target, INSIDE)


def _remove_outside_name(_target: Path, outside: Path) -> None:
    """The outside file loses its own name: from now on its only name is inside. Its content
    was outside when the read began, so the read must still be refused."""
    (outside / "a.txt").unlink()


def _nothing(_target: Path, _outside: Path) -> None:
    return None


HARD_LINK_MOMENTS = {
    # The link is removed right after the open, and the cycle comes round again before the
    # real path is checked: the link count seen first is 1, the path is inside again.
    "unlinked after open, relinked before the path check": (_unlink, _relink, None),
    # The link is removed after the open and stays removed.
    "unlinked after open": (_unlink, None, None),
    # Replaced by a new inside file after the open: the name is no longer the open file.
    "replaced after open": (_replace_with_inside, None, None),
    # As above, and then the outside name is removed before the read: at the end the file's
    # only name is inside, but its names changed after it was opened. Only the change time
    # shows this.
    "relinked, then its outside name removed": (_unlink, _relink, _remove_outside_name),
    # The link is removed and comes back while the file is being read.
    "relinked during the read": (_nothing, None, _relink),
    "unlinked during the read": (_nothing, None, _unlink),
    # Still hard-linked when opened and read.
    "linked throughout": (_nothing, None, None),
}


@pytest.mark.parametrize("moment", list(HARD_LINK_MOMENTS))
def test_hard_link_substitution_at_each_moment_of_a_read_never_escapes(
    workspace: Workspace,
    root: Path,
    outside: Path,
    monkeypatch: pytest.MonkeyPatch,
    moment: str,
) -> None:
    after_open, before_real_path, before_read = HARD_LINK_MOMENTS[moment]
    _hard_link_substitution(
        monkeypatch,
        root,
        outside,
        after_open=after_open,
        before_real_path=before_real_path,
        before_read=before_read,
    )
    with pytest.raises(WorkspaceError):
        read_file(workspace, "sub/a.txt")


@pytest.mark.parametrize("moment", list(HARD_LINK_MOMENTS))
def test_hard_link_substitution_at_each_moment_of_a_search_never_escapes(
    workspace: Workspace,
    root: Path,
    outside: Path,
    monkeypatch: pytest.MonkeyPatch,
    moment: str,
) -> None:
    after_open, before_real_path, before_read = HARD_LINK_MOMENTS[moment]
    _hard_link_substitution(
        monkeypatch,
        root,
        outside,
        after_open=after_open,
        before_real_path=before_real_path,
        before_read=before_read,
    )
    found = search_files(workspace, OUTSIDE[:9], "sub")
    assert found.matches == []
    assert OUTSIDE not in found.model_dump_json()


def test_a_file_that_disappears_while_being_read_is_refused(
    workspace: Workspace, root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(root / "sub" / "a.txt", INSIDE)
    real_read = workspace_module._read_up_to

    def reading(fd: int, limit: int) -> bytes:
        (root / "sub" / "a.txt").unlink()
        return real_read(fd, limit)

    monkeypatch.setattr(workspace_module, "_read_up_to", reading)
    with pytest.raises(WorkspaceError):
        read_file(workspace, "sub/a.txt")


def test_an_ordinary_file_with_one_link_is_still_read_and_searched(
    workspace: Workspace, root: Path
) -> None:
    write(root / "sub" / "a.txt", INSIDE)
    assert os.stat(root / "sub" / "a.txt").st_nlink == 1
    assert read_file(workspace, "sub/a.txt").content == INSIDE
    assert [m.path for m in search_files(workspace, INSIDE, "sub").matches] == ["sub/a.txt"]


# Concurrent: the attacker runs freely while the tools do.


@contextmanager
def attacker(scenario: str, root: Path, outside: Path, kind: str = "") -> Iterator[dict[str, int]]:
    """Run ``race_attacker.py`` for the duration of the block and collect its report."""
    stop = root.parent / "stop"
    process = subprocess.Popen(
        [sys.executable, str(ATTACKER), scenario, str(root), str(outside), str(stop), kind],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    report: dict[str, int] = {}
    try:
        yield report
    finally:
        stop.touch()
        try:
            output, errors = process.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise
    assert process.returncode == 0, errors
    report.update(json.loads(output))


def require_symlinks(tmp_path: Path) -> None:
    probe = tmp_path / "symlink-probe"
    link_file(probe, tmp_path)
    probe.unlink()


def running(control: Counter[str]) -> Iterator[int]:
    """Yield until the minimum time has passed and the control has hit the window."""
    started = time.monotonic()
    count = 0
    while True:
        elapsed = time.monotonic() - started
        if elapsed >= MAXIMUM_SECONDS:
            return
        if elapsed >= MINIMUM_SECONDS and control["leaks"] > 0:
            return
        yield count
        count += 1


def naive_read(path: Path, root: Path, control: Counter[str], *, check_links: bool) -> None:
    """Check each component, then open by path: the design the server does not use."""
    try:
        if check_links:
            current = root
            for part in path.relative_to(root).parts:
                current = current / part
                if is_link(os.lstat(current)):
                    return
        time.sleep(CONTROL_GAP_SECONDS)
        content = path.read_text(encoding="utf-8")
    except OSError:
        return
    control["reads"] += 1
    if content == OUTSIDE:
        control["leaks"] += 1


def require_window_was_hit(control: Counter[str]) -> None:
    if control["leaks"] == 0:
        security_skip("the attacker never hit the window, so this run shows nothing")


def attempt[T](counts: Counter[str], name: str, call: Callable[[], T]) -> T | None:
    try:
        result = call()
    except WorkspaceError:
        counts[f"{name} refused"] += 1
        return None
    counts[f"{name} returned"] += 1
    return result


@pytest.mark.parametrize("kind", LINK_KINDS)
def test_concurrent_parent_replacement_never_escapes(
    workspace: Workspace, root: Path, outside: Path, tmp_path: Path, kind: str
) -> None:
    if kind != "junction":
        require_symlinks(tmp_path)
    write(root / "sub" / "a.txt", INSIDE)
    write(outside / OUTSIDE_ONLY_NAME, OUTSIDE)
    counts: Counter[str] = Counter()
    control: Counter[str] = Counter()
    target = root / "sub" / "a.txt"

    with attacker("parent", root, outside, kind) as report:
        for number in running(control):
            read = attempt(counts, "read", lambda: read_file(workspace, "sub/a.txt"))
            assert read is None or OUTSIDE not in read.model_dump_json()
            listing = attempt(counts, "list", lambda: list_files(workspace, "sub"))
            assert listing is None or OUTSIDE_ONLY_NAME not in listing.model_dump_json()
            found = attempt(counts, "search", lambda: search_files(workspace, OUTSIDE[:9], "sub"))
            assert found is None or found.matches == []
            attempt(counts, "write", partial(write_file, workspace, f"sub/new{number}.txt", "x"))
            naive_read(target, root, control, check_links=True)

    print(f"RACE parent: {dict(counts)} control={dict(control)} attacker={report}")
    require_window_was_hit(control)
    assert sorted(os.listdir(outside)) == sorted(["a.txt", OUTSIDE_ONLY_NAME])
    assert (outside / "a.txt").read_text(encoding="utf-8") == OUTSIDE
    assert report["cycles"] > 0
    assert counts["read returned"] > 0
    assert counts["read refused"] > 0
    if sys.platform == "win32":
        # The kernel refused real attempts to rename the directory while a call held it.
        assert report["first_step_blocked"] > 0


LISTING_SECONDS = 2.0
LISTING_ROUNDS = 4


def _restore_sub(root: Path) -> None:
    """Put ``sub`` back where the attacker may have left it between its steps."""
    sub, moved, decoy = root / "sub", root / "sub-real", root / "decoy"

    def present(path: Path) -> bool:
        return os.path.lexists(path)

    if present(sub) and is_link(os.lstat(sub)):
        sub.rename(decoy)  # the link stood in for sub; move it aside
    if not present(sub) and present(moved):
        moved.rename(sub)
    if present(decoy):
        # A junction (or symlink) to the outside: rmdir removes the link, never the target,
        # and would fail on a real, non-empty directory.
        os.rmdir(decoy)


@pytest.mark.parametrize("kind", FILE_LINK_KINDS)
def test_concurrent_file_symlink_substitution_never_escapes(
    workspace: Workspace, root: Path, outside: Path, tmp_path: Path, kind: str
) -> None:
    require_symlinks(tmp_path)
    write(root / "sub" / "a.txt", INSIDE)
    counts: Counter[str] = Counter()
    control: Counter[str] = Counter()
    target = root / "sub" / "a.txt"

    with attacker("file-symlink", root, outside, kind) as report:
        for _ in running(control):
            read = attempt(counts, "read", lambda: read_file(workspace, "sub/a.txt"))
            assert read is None or OUTSIDE not in read.model_dump_json()
            found = attempt(counts, "search", lambda: search_files(workspace, OUTSIDE[:9], "sub"))
            assert found is None or found.matches == []
            naive_read(target, root, control, check_links=True)

    print(f"RACE file-symlink: {dict(counts)} control={dict(control)} attacker={report}")
    require_window_was_hit(control)
    assert report["cycles"] > 0
    assert counts["read returned"] > 0
    assert counts["read refused"] > 0


def test_concurrent_hard_link_substitution_never_escapes(
    workspace: Workspace, root: Path, outside: Path
) -> None:
    write(root / "sub" / "a.txt", INSIDE)
    counts: Counter[str] = Counter()
    control: Counter[str] = Counter()
    target = root / "sub" / "a.txt"

    with attacker("file-hard-link", root, outside) as report:
        for _ in running(control):
            read = attempt(counts, "read", lambda: read_file(workspace, "sub/a.txt"))
            assert read is None or OUTSIDE not in read.model_dump_json()
            found = attempt(counts, "search", lambda: search_files(workspace, OUTSIDE[:9], "sub"))
            assert found is None or found.matches == []
            naive_read(target, root, control, check_links=False)

    print(f"RACE hard-link: {dict(counts)} control={dict(control)} attacker={report}")
    require_window_was_hit(control)
    assert report["cycles"] > 0
    assert counts["read returned"] > 0
    assert counts["read refused"] > 0


def test_concurrent_hard_link_substitution_with_lookups_never_escapes(
    workspace: Workspace, root: Path, outside: Path
) -> None:
    """The CI failure's conditions, made likelier: besides the substitution, two more
    processes keep looking the name up, which makes macOS report the inside path for the
    outside file while it is open."""
    write(root / "sub" / "a.txt", INSIDE)
    counts: Counter[str] = Counter()
    control: Counter[str] = Counter()
    target = root / "sub" / "a.txt"

    with (
        attacker("file-hard-link", root, outside) as report,
        attacker("file-lookup", root, outside) as first_lookups,
        attacker("file-lookup", root, outside) as second_lookups,
    ):
        for _ in running(control):
            read = attempt(counts, "read", lambda: read_file(workspace, "sub/a.txt"))
            assert read is None or OUTSIDE not in read.model_dump_json()
            found = attempt(counts, "search", lambda: search_files(workspace, OUTSIDE[:9], "sub"))
            assert found is None or found.matches == []
            assert found is None or OUTSIDE not in found.model_dump_json()
            naive_read(target, root, control, check_links=False)

    print(
        f"RACE hard-link+lookups: {dict(counts)} control={dict(control)} attacker={report} "
        f"lookups={first_lookups} {second_lookups}"
    )
    require_window_was_hit(control)
    assert report["cycles"] > 0
    assert first_lookups["cycles"] > 0
    assert second_lookups["cycles"] > 0
    # Reads ran. Whether any succeeded depends on the load: with three processes changing
    # and looking up the file, every read may meet a change, and refusing is then correct.
    # test_concurrent_hard_link_substitution_never_escapes and
    # test_an_ordinary_file_with_one_link_is_still_read_and_searched require that reads work.
    assert counts["read returned"] + counts["read refused"] > 0


def test_concurrent_file_replacement_returns_one_whole_file(
    workspace: Workspace, root: Path, outside: Path
) -> None:
    """There is no leak to control for here: the point is that a read is never torn."""
    write(root / "sub" / "a.txt", INSIDE)
    counts: Counter[str] = Counter()
    seen: set[str] = set()
    deadline = time.monotonic() + MINIMUM_SECONDS

    with attacker("file-replace", root, outside) as report:
        while time.monotonic() < deadline:
            read = attempt(counts, "read", lambda: read_file(workspace, "sub/a.txt"))
            if read is not None:
                seen.add(read.content)

    assert seen <= {INSIDE, OTHER}
    assert seen
    assert report["cycles"] > 0
    assert stat.S_ISREG(os.lstat(root / "sub" / "a.txt").st_mode)
