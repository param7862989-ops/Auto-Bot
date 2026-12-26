"""Workspace path confinement: the security boundary for filesystem tools.

Every path a tool receives is untrusted. ``Workspace`` turns such a path into a
verified location inside the authorized workspace root, or refuses it with a
``WorkspaceError``. Error messages are safe to show to the client: they name only
the workspace-relative path and never include file contents or absolute paths.

What may be accessed is decided by ``universal_ai_tools.policy``; this module only
enforces it. Checks, in order:

1. Lexical, before touching the filesystem: the path must be relative and must not
   contain ``..`` or NUL, and the policy must allow it.
2. Pinned traversal: from the root, each component is opened without following links
   (``O_NOFOLLOW``) relative to the previous directory descriptor, and is verified
   through that descriptor. A symlink is refused wherever it is in the path.
3. After opening a file: the descriptor must refer to a regular file, must be the file
   step 2 inspected, must have one name (a hard link can be any file on the volume),
   and its real path (``fcntl(F_GETPATH)``) must lie inside the root and pass the policy
   again. That catches another spelling of the same name on a case-insensitive volume.
   The real path is required: if it cannot be read, the operation is refused.

This module supports macOS only.

The link count is read once, after opening. It is NOT a guarantee against a process that
creates and removes hard links while a file is being read. See docs/architecture.md.

Steps 2 and 3 run for every operation, and directories get the same real-path check,
so a listing is as confined as a read. See docs/architecture.md for the remaining
limitations.

Operations that change the filesystem:

* ``create_file`` creates one new file with an exclusive create (``O_CREAT | O_EXCL``),
  so it never replaces anything, and it removes only a file it created itself, identified
  by its inode.
* ``make_directory`` creates one new directory; it fails if anything exists there.
* ``replace_file`` writes new content to a temporary file created like ``create_file`` and
  renames it over an existing regular file, so the change is all or nothing.
* ``move`` renames a file or directory to a path where nothing exists; it never replaces
  (``renameatx_np`` with ``RENAME_EXCL``, which the kernel checks atomically).

Nothing here deletes an existing file or directory. The only entries ever removed are the
temporary and new files this module created itself.
"""

from __future__ import annotations

import ctypes
import errno
import fcntl
import os
import secrets
import stat
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from universal_ai_tools.claude_execution import (
    MAX_CONFIGURATION_BYTES,
    ExecutionFiles,
    UnclearConfiguration,
    definition_kind,
    definition_refusal,
)
from universal_ai_tools.policy import Operation, refusal
from universal_ai_tools.trusted import TrustedPaths

# The longest path accepted, which also bounds what a refusal can quote.
MAX_PATH_CHARS = 4096

_CHANGING = frozenset({Operation.CREATE, Operation.MODIFY})


class WorkspaceError(Exception):
    """A refused or failed filesystem request. The message is safe to show to clients."""


class FileTooLargeError(WorkspaceError):
    """A file exceeds the size limit for the requested operation."""


class PathNotFoundError(WorkspaceError):
    """A path, or one of its parent directories, does not exist."""


class HardLinkError(WorkspaceError):
    """A file has several names, so the name that was checked says nothing about it."""


class InvalidPathError(WorkspaceError):
    """The path is not a valid workspace-relative path: absolute, '..', NUL, too long."""


class LinkRefusedError(WorkspaceError):
    """The path names, or passes through, a symlink."""


class PolicyRefusedError(WorkspaceError):
    """The filesystem policy does not allow this operation on this path."""


class OutsideWorkspaceError(WorkspaceError):
    """The path, once resolved, is outside the workspace."""


class ProtectedPathError(WorkspaceError):
    """The path is part of the server's own code, Python environment, or configuration.

    See ``universal_ai_tools.trusted``. Nothing there is ever created, changed, or moved.
    """


def is_link(st: os.stat_result) -> bool:
    """Return whether an ``lstat`` result is a symlink."""
    return stat.S_ISLNK(st.st_mode)


@dataclass(frozen=True)
class ResolvedPath:
    """A location inside the workspace that passed the lexical and traversal checks."""

    parts: tuple[str, ...]
    """Components relative to the workspace root; empty for the root itself."""

    absolute: Path
    stat: os.stat_result
    """``lstat`` result captured when the path was checked."""

    @property
    def relative(self) -> str:
        """Workspace-relative path with ``/`` separators; ``.`` for the root."""
        return "/".join(self.parts) or "."

    @property
    def name(self) -> str:
        return self.parts[-1] if self.parts else "."

    @property
    def is_dir(self) -> bool:
        return stat.S_ISDIR(self.stat.st_mode)

    @property
    def is_file(self) -> bool:
        return stat.S_ISREG(self.stat.st_mode)

    @property
    def is_link(self) -> bool:
        return is_link(self.stat)


class FileReader:
    """Reads files one at a time, keeping the current parent directory pinned between them.

    A search reads many files from each directory, and walking down from the root for
    every one of them is most of its cost. Every read still verifies what it opened.
    """

    def __init__(self, workspace: Workspace) -> None:
        self._workspace = workspace
        self._parts: tuple[str, ...] = ()
        self._directory: _Directory | None = None

    def read(self, target: ResolvedPath, max_bytes: int) -> bytes:
        """Read a file as ``Workspace.read_bytes`` does."""
        parts = target.parts[:-1]
        if self._directory is None or self._parts != parts:
            self.close()
            self._directory = self._workspace._pin(parts, target.relative)
            self._parts = parts
        return self._workspace._read_in(self._directory, target, max_bytes)

    def close(self) -> None:
        if self._directory is not None:
            self._directory.close()
            self._directory = None


class Workspace:
    """Confines filesystem access to one authorized root directory.

    The root must already be absolute and fully resolved, as ``AppConfig``
    guarantees. It is never widened.

    ``trusted`` are the locations nothing may create, change, or move (see
    ``universal_ai_tools.trusted``). Without it, the code and Python environment of the
    running process are protected.
    """

    def __init__(self, root: Path, *, trusted: TrustedPaths | None = None) -> None:
        self._root = root
        self._trusted = trusted if trusted is not None else runtime_trusted_paths()

    @property
    def trusted(self) -> TrustedPaths:
        """The protected locations this workspace never changes."""
        return self._trusted

    @property
    def root(self) -> Path:
        """Resolved root directory this workspace is confined to."""
        return self._root

    def resolve(self, raw: str, *, operation: Operation = Operation.LIST) -> ResolvedPath:
        """Validate an untrusted relative path and inspect it without following links.

        Args:
            raw: Path relative to the workspace root. ``/`` and ``\\`` are both
                separators; ``""`` and ``"."`` mean the root.
            operation: What the caller will do with the path. The policy refuses it
                before the filesystem is touched, so a refusal does not reveal whether
                the path exists.

        Raises:
            WorkspaceError: If the path is malformed, escapes the workspace, passes
                through a link, is refused by the policy, or does not exist.
        """
        parts = _split_relative(raw)
        relative = "/".join(parts) or "."
        _enforce(parts, operation, relative)
        if not parts:
            try:
                return ResolvedPath((), self._root, os.lstat(self._root))
            except OSError as exc:
                raise _os_error(exc, relative) from None
        with self._pinned(parts[:-1], relative) as parent:
            try:
                st = parent.lstat(parts[-1])
            except OSError as exc:
                raise _os_error(exc, relative) from None
        if is_link(st):
            raise LinkRefusedError(f"refusing to follow symlink: '{relative}'")
        return ResolvedPath(tuple(parts), self._root.joinpath(*parts), st)

    def check_change(
        self,
        raw: str,
        operation: Operation,
        *,
        exists: bool,
        moving: bool = False,
        new_file: bool = False,
    ) -> str:
        """Refuse, before anyone is asked to approve it, a change that cannot succeed.

        The path rules the change itself applies (syntax, the policy, protected locations,
        files Claude Code runs), then the path as it is now: with ``exists``, it must be
        there and not be a link; otherwise nothing may be there, and its parent must be a
        real directory. This changes nothing and allows nothing: the change checks all of it
        again, through the directories it opens, when it runs, so a path that changes in
        between is still refused then.

        Returns:
            The workspace-relative path.

        Raises:
            WorkspaceError: The refusal the change would end with.
        """
        parts = _split_relative(raw)
        if new_file and (not parts or raw.replace("\\", "/").rsplit("/", 1)[-1] in ("", ".")):
            raise WorkspaceError("path must name a file, not a directory")
        if not parts:
            raise WorkspaceError("path must name a file or directory, not the workspace root")
        relative = "/".join(parts)
        _enforce(parts, operation, relative)
        self._require_unprotected(self._lexical(parts), relative, moving=moving)
        self._require_runs_nothing(parts, relative)
        if exists:
            self.resolve(relative, operation=operation)
            return relative
        parent = "/".join(parts[:-1]) or "."
        try:
            found = self.resolve(parent)
        except PathNotFoundError:
            raise WorkspaceError(f"parent directory does not exist: '{parent}'") from None
        if not found.is_dir:
            raise WorkspaceError(f"parent directory does not exist: '{parent}'")
        try:
            self.resolve(relative, operation=operation)
        except PathNotFoundError:
            return relative
        except LinkRefusedError:
            pass  # a link is something that exists
        raise WorkspaceError(f"already exists: '{relative}'")

    def scan_directory(self, directory: ResolvedPath) -> list[ResolvedPath]:
        """Return the entries of ``directory``, sorted by name, without following links.

        Entries that vanish while being listed are omitted.
        """
        if not directory.is_dir:
            raise WorkspaceError(f"not a directory: '{directory.relative}'")
        children: list[ResolvedPath] = []
        with self._pinned(directory.parts, directory.relative) as pinned:
            try:
                found = sorted(_scan_entries(pinned), key=lambda entry: entry.name)
            except OSError as exc:
                raise _os_error(exc, directory.relative) from None
            for entry in found:
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                children.append(
                    ResolvedPath(
                        (*directory.parts, entry.name), directory.absolute / entry.name, st
                    )
                )
        return children

    def read_bytes(self, target: ResolvedPath, max_bytes: int) -> bytes:
        """Read a regular file of at most ``max_bytes`` bytes after verifying what was opened.

        Raises:
            FileTooLargeError: If the file is larger than ``max_bytes``.
            HardLinkError: If the file has more than one name.
            WorkspaceError: If the target is not a regular file inside the workspace,
                changed while being opened, is refused by the policy, or cannot be read.
        """
        with self._pinned(target.parts[:-1], target.relative) as parent:
            return self._read_in(parent, target, max_bytes)

    @contextmanager
    def file_reader(self) -> Iterator[FileReader]:
        """Return a reader for many files, for operations that walk a directory tree."""
        reader = FileReader(self)
        try:
            yield reader
        finally:
            reader.close()

    def _read_in(
        self,
        parent: _Directory,
        target: ResolvedPath,
        max_bytes: int,
        operation: Operation = Operation.READ,
    ) -> bytes:
        relative = target.relative
        if target.is_link:
            raise LinkRefusedError(f"refusing to follow symlink: '{relative}'")
        if target.is_dir:
            raise WorkspaceError(f"is a directory, not a file: '{relative}'")
        if not target.is_file:
            raise WorkspaceError(f"not a regular file: '{relative}'")

        try:
            fd = _open_file(parent, target.name)
        except OSError as exc:
            raise _os_error(exc, relative) from None
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or not _same_file(target.stat, opened):
                raise WorkspaceError(f"file changed while being opened: '{relative}'")
            real = _real_path_of_fd(fd)
            if real is not None:
                self._require_allowed(real, relative, operation)
            if opened.st_nlink > 1:
                raise HardLinkError(f"refusing to read hard-linked file: '{relative}'")
            if opened.st_size > max_bytes:
                raise FileTooLargeError(
                    f"file is too large: '{relative}' is {opened.st_size} bytes; "
                    f"the limit is {max_bytes} bytes"
                )
            data = _read_up_to(fd, max_bytes + 1)
            if len(data) > max_bytes:
                raise FileTooLargeError(
                    f"file is too large: '{relative}' exceeds the limit of {max_bytes} bytes"
                )
            # Nothing read is returned unless this passes; a refusal for size above is
            # reported first only because it says more.
            _require_sole_name(parent, target.name, fd, opened, relative)
        except OSError as exc:
            raise _os_error(exc, relative) from None
        finally:
            os.close(fd)
        return data

    def create_file(self, raw: str, data: bytes) -> str:
        """Create a new file containing ``data``. Never replaces anything that exists.

        Args:
            raw: Untrusted path of the new file, relative to the workspace root. Its
                parent directory must already exist.
            data: The complete file contents.

        Returns:
            The workspace-relative path of the created file.

        Raises:
            WorkspaceError: If the path is refused, the parent is missing or not a real
                directory, anything already exists at the path, or the write fails. A
                file this call created is removed again before a write failure is
                reported, unless the error message says it could not be.
        """
        parts = _split_relative(raw)
        if not parts or raw.replace("\\", "/").rsplit("/", 1)[-1] in ("", "."):
            raise WorkspaceError("path must name a file, not a directory")
        relative = "/".join(parts)
        _enforce(parts, Operation.CREATE, relative)
        self._require_unprotected(self._lexical(parts), relative)
        self._require_runs_nothing(parts, relative)
        _require_definition_allowed(parts, None, data, relative)

        name = parts[-1]
        parent_relative = "/".join(parts[:-1]) or "."
        try:
            with self._pinned(parts[:-1], relative) as parent:
                self._create_in(parent, name, relative, data)
        except PathNotFoundError:
            raise WorkspaceError(f"parent directory does not exist: '{parent_relative}'") from None
        return relative

    def _create_in(self, parent: _Directory, name: str, relative: str, data: bytes) -> None:
        try:
            real_parent = parent.real_path()
        except OSError as exc:
            raise _os_error(exc, relative) from None
        if real_parent is not None:
            # The real path also catches another spelling of a name, such as .GIT for .git.
            self._require_allowed(os.path.join(real_parent, name), relative, Operation.CREATE)
        if _exists(parent, name, relative):
            raise WorkspaceError(f"already exists: '{relative}'")
        try:
            new = _create_new_file(parent, name)
        except OSError as exc:
            # Something appeared since the check; some errors (access denied for an
            # existing directory) do not say "exists", so look again.
            if isinstance(exc, FileExistsError) or _exists(parent, name, relative):
                raise WorkspaceError(f"already exists: '{relative}'") from None
            raise _os_error(exc, relative) from None

        try:
            self._verify_created(new.fd, real_parent, name, relative)
            _write_all(new.fd, data)
            os.fsync(new.fd)
            new.close_file()
        except BaseException as exc:
            removed = new.discard()
            new.release()
            if not isinstance(exc, OSError | WorkspaceError):
                raise
            reason = (
                str(exc) if isinstance(exc, WorkspaceError) else f"failed to write '{relative}'"
            )
            outcome = (
                "the new file was removed"
                if removed
                else "the incomplete file could not be removed safely"
            )
            raise WorkspaceError(f"{reason}; {outcome}") from None
        new.release()

    def _verify_created(self, fd: int, real_parent: str | None, name: str, relative: str) -> None:
        """Check, before writing, that the new file landed where it was meant to."""
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise WorkspaceError(f"file changed while being created: '{relative}'")
        real = _real_path_of_fd(fd)
        if real is None:
            # Only possible where the pinned descriptor is the only evidence of location.
            return
        self._require_allowed(real, relative, Operation.CREATE)
        # A pinned parent can still be renamed on POSIX. The file would then be somewhere
        # other than the path that was checked, so it must be exactly where it was meant to be.
        if real_parent is not None and Path(real) != Path(real_parent) / name:
            raise WorkspaceError(
                f"directory changed while the file was being created: '{relative}'"
            )

    @contextmanager
    def pinned_directory(self, raw: str) -> Iterator[tuple[str, str]]:
        """Hold a workspace directory pinned and yield ``(relative, absolute path)``.

        For starting a process in it: the path yielded is the real path of the pinned
        descriptor (``F_GETPATH``); a rename between that and the process changing into it is
        not prevented.

        Raises:
            WorkspaceError: If the path is refused, is not a directory, or passes a link.
        """
        target = self.resolve(raw, operation=Operation.LIST)
        if not target.is_dir:
            raise WorkspaceError(f"not a directory: '{target.relative}'")
        with self._pinned(target.parts, target.relative) as directory:
            real = directory.real_path()
            yield target.relative, real if real is not None else str(target.absolute)

    def replace_file(
        self, raw: str, transform: Callable[[bytes], bytes], *, max_read_bytes: int
    ) -> tuple[bytes, bytes]:
        """Replace an existing file's content with ``transform(old content)``, atomically.

        The file is read with every check ``read_bytes`` makes, under ``Operation.MODIFY``.
        The new content goes to a new temporary file in the same directory, created as
        ``create_file`` creates files, flushed to disk, and then renamed over the original.
        Until that rename the original is untouched; if anything fails the temporary file
        is removed. The rename replaces the directory entry, so even a link put in the
        file's place meanwhile is replaced rather than written through. If the file changed
        between being read and being replaced, nothing is replaced.

        Returns:
            The old and the new content.

        Raises:
            WorkspaceError: If the path is refused, the file cannot be read or replaced, or
                ``transform`` refuses the content.
        """
        parts = _split_relative(raw)
        if not parts:
            raise WorkspaceError("path must name a file, not the workspace root")
        relative = "/".join(parts)
        _enforce(parts, Operation.MODIFY, relative)
        self._require_unprotected(self._lexical(parts), relative)
        name = parts[-1]
        with self._pinned(parts[:-1], relative) as parent:
            try:
                st = parent.lstat(name)
            except OSError as exc:
                raise _os_error(exc, relative) from None
            target = ResolvedPath(tuple(parts), self._root.joinpath(*parts), st)
            old = self._read_in(parent, target, max_read_bytes, Operation.MODIFY)
            self._require_runs_nothing(parts, relative)
            new = transform(old)
            _require_definition_allowed(parts, old, new, relative)
            # Not derived from the file's name: ".env.py.uat-....tmp" (for env.py) would be
            # a sensitive name, and the policy would refuse to create it.
            temporary = f".uat-edit-{secrets.token_hex(8)}.tmp"
            self._create_in(parent, temporary, relative, new)
            try:
                # The edited file keeps its permissions (a script stays executable, a private
                # file stays private).
                _copy_mode(parent, temporary, stat.S_IMODE(st.st_mode))
                current = parent.lstat(name)
                changed = (
                    (st.st_ino != 0 and not os.path.samestat(current, st))
                    or current.st_size != st.st_size
                    or current.st_mtime_ns != st.st_mtime_ns
                )
                if changed:
                    raise WorkspaceError(f"file changed while being edited: '{relative}'")
                _rename_entry(parent, temporary, parent, name, replace=True)
            except BaseException as exc:
                with suppress(OSError):
                    _unlink_entry(parent, temporary)
                if isinstance(exc, OSError):
                    raise _os_error(exc, relative) from None
                raise
        return old, new

    def make_directory(self, raw: str) -> str:
        """Create one new directory. Its parent must exist; nothing that exists is touched.

        Raises:
            WorkspaceError: If the path is refused, the parent is missing, or anything
                already exists at the path.
        """
        parts = _split_relative(raw)
        if not parts:
            raise WorkspaceError("path must name a new directory, not the workspace root")
        relative = "/".join(parts)
        _enforce(parts, Operation.CREATE, relative)
        self._require_runs_nothing(parts, relative)
        self._require_unprotected(self._lexical(parts), relative)
        parent_relative = "/".join(parts[:-1]) or "."
        name = parts[-1]
        try:
            with self._pinned(parts[:-1], relative) as parent:
                self._require_new(parent, name, relative)
                try:
                    _make_directory(parent, name)
                except OSError as exc:
                    if isinstance(exc, FileExistsError) or _exists(parent, name, relative):
                        raise WorkspaceError(f"already exists: '{relative}'") from None
                    raise _os_error(exc, relative) from None
                created = parent.lstat(name)
                if is_link(created) or not stat.S_ISDIR(created.st_mode):
                    raise WorkspaceError(f"directory changed while being created: '{relative}'")
        except PathNotFoundError:
            raise WorkspaceError(f"parent directory does not exist: '{parent_relative}'") from None
        return relative

    def move(self, raw_source: str, raw_destination: str) -> tuple[str, str, bool]:
        """Rename a file or directory to a new path in the workspace. Never replaces anything.

        The source is checked under ``Operation.MODIFY`` and the destination under
        ``Operation.CREATE``, both lexically and by their real parent directories. Links are
        refused, and so is a destination inside the source.

        Returns:
            The source and destination as workspace-relative paths, and whether it was a
            directory.

        Raises:
            WorkspaceError: If either path is refused, the source does not exist, or anything
                exists at the destination.
        """
        source_parts = _split_relative(raw_source)
        destination_parts = _split_relative(raw_destination)
        if not source_parts or not destination_parts:
            raise WorkspaceError("the workspace root cannot be moved or replaced")
        source = "/".join(source_parts)
        destination = "/".join(destination_parts)
        _enforce(source_parts, Operation.MODIFY, source)
        _enforce(destination_parts, Operation.CREATE, destination)
        self._require_unprotected(self._lexical(source_parts), source, moving=True)
        self._require_unprotected(self._lexical(destination_parts), destination)
        if _inside(destination_parts, source_parts):
            raise WorkspaceError(f"cannot move '{source}' into itself")
        execution = self._execution_files()
        self._require_runs_nothing(source_parts, source, execution)
        self._require_runs_nothing(destination_parts, destination, execution)
        with self._pinned(source_parts[:-1], source) as source_parent:
            try:
                st = source_parent.lstat(source_parts[-1])
            except OSError as exc:
                raise _os_error(exc, source) from None
            if is_link(st):
                raise LinkRefusedError(f"refusing to move a symlink: '{source}'")
            is_directory = stat.S_ISDIR(st.st_mode)
            if not is_directory and not stat.S_ISREG(st.st_mode):
                raise WorkspaceError(f"not a regular file or directory: '{source}'")
            real = source_parent.real_path()
            if real is not None:
                real_source = os.path.join(real, source_parts[-1])
                self._require_allowed(real_source, source, Operation.MODIFY)
                # Moving a directory moves everything in it, protected or not.
                self._require_unprotected(real_source, source, moving=True)
                if is_directory:
                    _refuse_contents(
                        real_source,
                        source_parts,
                        source,
                        destination_parts,
                        extra=lambda here, there, entry: _moved_entry_refusal(
                            execution, here, there, entry
                        ),
                    )
            if not is_directory and definition_kind(destination_parts) is not None:
                # It becomes a skill, agent, or command: checked as a new one.
                moved = self._read_in(
                    source_parent,
                    ResolvedPath(tuple(source_parts), self._root.joinpath(*source_parts), st),
                    MAX_CONFIGURATION_BYTES,
                    Operation.MODIFY,
                )
                _require_definition_allowed(destination_parts, None, moved, destination)
            destination_parent_relative = "/".join(destination_parts[:-1]) or "."
            try:
                with self._pinned(destination_parts[:-1], destination) as destination_parent:
                    self._require_new(
                        destination_parent,
                        destination_parts[-1],
                        destination,
                        same_as=st if _case_only(source_parts, destination_parts) else None,
                    )
                    try:
                        _rename_entry(
                            source_parent,
                            source_parts[-1],
                            destination_parent,
                            destination_parts[-1],
                            replace=False,
                        )
                    except OSError as exc:
                        if isinstance(exc, FileExistsError) or _exists(
                            destination_parent, destination_parts[-1], destination
                        ):
                            raise WorkspaceError(f"already exists: '{destination}'") from None
                        raise _os_error(exc, source) from None
            except PathNotFoundError:
                raise WorkspaceError(
                    f"destination directory does not exist: '{destination_parent_relative}'"
                ) from None
        # The rename has happened. It is reported as done: a check after it could only
        # report a completed change as a failure (on FAT32 and exFAT the file id changes
        # with the move).
        return source, destination, is_directory

    def _require_new(
        self,
        parent: _Directory,
        name: str,
        relative: str,
        *,
        same_as: os.stat_result | None = None,
    ) -> None:
        """Refuse a new entry whose real location is refused, or that already exists.

        ``same_as``: for a rename that only changes case, where the name "exists" because it
        is the source itself; that entry, and only that one, does not count.
        """
        try:
            real_parent = parent.real_path()
        except OSError as exc:
            raise _os_error(exc, relative) from None
        if real_parent is not None:
            self._require_allowed(os.path.join(real_parent, name), relative, Operation.CREATE)
        if _exists(parent, name, relative):
            if same_as is not None:
                with suppress(OSError):
                    if os.path.samestat(parent.lstat(name), same_as):
                        return
            raise WorkspaceError(f"already exists: '{relative}'")

    @contextmanager
    def _pinned(self, parts: Sequence[str], relative: str) -> Iterator[_Directory]:
        """Hold the directory ``parts`` open for the duration of the ``with`` block."""
        directory = self._pin(parts, relative)
        try:
            yield directory
        finally:
            directory.close()

    def _pin(self, parts: Sequence[str], relative: str) -> _Directory:
        """Open the directory ``parts`` from the root, verifying every step on the way.

        Everything that touches an entry of it goes through this descriptor.
        """
        try:
            directory = _open_root(self._root)
        except OSError as exc:
            raise _os_error(exc, relative) from None
        try:
            for index, part in enumerate(parts):
                directory.descend(part, "/".join(parts[: index + 1]))
            real = directory.real_path()
            if real is not None:
                self._require_allowed(real, relative, Operation.LIST)
        except OSError as exc:
            directory.close()
            raise _os_error(exc, relative) from None
        except BaseException:
            directory.close()
            raise
        return directory

    def _execution_files(self) -> ExecutionFiles:
        """What Claude Code runs because of configuration in the workspace, as it is now."""
        return ExecutionFiles(str(self._root), self._configuration, self._configuration_exists)

    def _require_runs_nothing(
        self, parts: Sequence[str], relative: str, execution: ExecutionFiles | None = None
    ) -> None:
        """Refuse a change to a file that Claude Code runs because configuration names it
        (``claude_execution``)."""
        reason = (execution or self._execution_files()).refusal(parts)
        if reason is not None:
            raise PolicyRefusedError(f"{reason}: '{relative}'")

    def _configuration(self, folder: tuple[str, ...], relative: tuple[str, ...]) -> bytes | None:
        """The configuration file ``relative`` in ``folder``; None if it does not exist.

        A link in ``folder`` itself returns None: every change through it is refused
        anyway. A link inside the folder, on the way to the file, is unclear: Claude Code
        would follow it to read configuration elsewhere.
        """
        shown = "/".join((*folder, *relative))
        try:
            for depth in range(1, len(folder) + len(relative)):
                step = self.resolve("/".join((*folder, *relative)[:depth]))
                if not step.is_dir:
                    return None
            target = self.resolve(shown)
        except PathNotFoundError:
            return None
        except LinkRefusedError:
            if self._link_within(folder):
                return None
            raise UnclearConfiguration(f"'{shown}' is reached through a link") from None
        except WorkspaceError as exc:
            raise UnclearConfiguration(f"'{shown}': {exc}") from None
        if not target.is_file:
            raise UnclearConfiguration(f"'{shown}' is not a regular file")
        try:
            return self.read_bytes(target, MAX_CONFIGURATION_BYTES)
        except WorkspaceError as exc:
            raise UnclearConfiguration(f"'{shown}': {exc}") from None

    def _link_within(self, folder: tuple[str, ...]) -> bool:
        """Whether a component of ``folder`` itself is a link."""
        for depth in range(1, len(folder) + 1):
            try:
                self.resolve("/".join(folder[:depth]))
            except LinkRefusedError:
                return True
            except WorkspaceError:
                return False
        return False

    def _configuration_exists(self, parts: tuple[str, ...]) -> bool:
        try:
            self.resolve("/".join(parts))
        except PathNotFoundError:
            return False
        except WorkspaceError:
            return True  # a link or something odd: counted, so more is protected
        return True

    def _require_allowed(self, real: str, relative: str, operation: Operation) -> None:
        """Refuse a real (fully resolved) path outside the root or refused by the policy.

        Checking the real path also catches what lexical checks cannot, such as a path
        whose real location differs from its name.
        """
        try:
            inside = Path(real).relative_to(self._root).parts
        except ValueError:
            raise OutsideWorkspaceError(
                f"path resolves outside the workspace: '{relative}'"
            ) from None
        _enforce(inside, operation, relative)
        if operation in _CHANGING:
            self._require_unprotected(real, relative)

    def _lexical(self, parts: Sequence[str]) -> str:
        """The path ``parts`` name, before anything is opened.

        Another spelling of the same name (case) is caught later, on the real path.
        """
        return os.path.join(self._root, *parts)

    def _require_unprotected(self, path: str, relative: str, *, moving: bool = False) -> None:
        """Refuse to create or change ``path`` if it is a protected location or inside one.

        With ``moving``, also refuse if a protected location is inside it: moving a
        directory moves what it contains.
        """
        entry = self._trusted.protecting(path, str(self._root))
        if entry is None and moving:
            entry = self._trusted.contained_in(path)
        if entry is not None:
            raise ProtectedPathError(
                f"refusing to change {entry.reason}, which this server never modifies: '{relative}'"
            )


_runtime_trusted: TrustedPaths | None = None


def runtime_trusted_paths() -> TrustedPaths:
    """The code and Python environment of this process, found once and then kept."""
    global _runtime_trusted
    if _runtime_trusted is None:
        _runtime_trusted = TrustedPaths.for_runtime()
    return _runtime_trusted


def _enforce(parts: Sequence[str], operation: Operation, relative: str) -> None:
    reason = refusal(parts, operation)
    if reason is not None:
        raise PolicyRefusedError(f"{reason}: '{relative}'")


MAX_MOVE_CHECKED_ENTRIES = 20_000


def _require_definition_allowed(
    parts: Sequence[str], old: bytes | None, new: bytes, relative: str
) -> None:
    """Refuse a skill, agent, or command whose security-relevant frontmatter, or the shell
    commands it runs when loaded, would change (``claude_execution.definition_refusal``)."""
    kind = definition_kind(parts)
    if kind is None:
        return
    reason = definition_refusal(kind, old, new)
    if reason is not None:
        raise PolicyRefusedError(f"{reason}: '{relative}'")


def _moved_entry_refusal(
    execution: ExecutionFiles, here: Sequence[str], there: Sequence[str], entry: os.DirEntry[str]
) -> str | None:
    """For an entry of a moved folder: refused if Claude Code runs it where it is or would
    run it where it arrives, or if it arrives as a skill, agent, or command that a new one
    could not be (``claude_execution.definition_refusal``)."""
    reason = execution.refusal(here) or execution.refusal(there)
    if reason is not None:
        return reason
    kind = definition_kind(there)
    if kind is None or entry.is_dir(follow_symlinks=False):
        return None
    data = _read_moved_definition(entry.path)
    if data is None:
        return f"it would arrive as a {kind} definition, and it is not a plain file"
    return definition_refusal(kind, None, data)


def _read_moved_definition(path: str) -> bytes | None:
    """A file that is about to move, read without following a link; None if it is a link,
    not a regular file, hard-linked, or too large."""
    try:
        fd = os.open(path, _OPEN_FLAGS)
    except OSError:
        return None
    try:
        opened = os.fstat(fd)
        if (
            not stat.S_ISREG(opened.st_mode)
            or opened.st_nlink != 1
            or opened.st_size > MAX_CONFIGURATION_BYTES
        ):
            return None
        return _read_up_to(fd, MAX_CONFIGURATION_BYTES)
    except OSError:
        return None
    finally:
        os.close(fd)


def _refuse_contents(
    real_source: str,
    source_parts: Sequence[str],
    source: str,
    destination_parts: Sequence[str],
    *,
    extra: Callable[[Sequence[str], Sequence[str], os.DirEntry[str]], str | None] | None = None,
) -> None:
    """Refuse moving a directory that holds anything moving it alone would be refused for:
    credential files, repository metadata, credential or generated directories, Claude Code
    configuration. Each entry is checked where it is (``Operation.MODIFY``) and where it
    would arrive (``Operation.CREATE``): a folder holding a ``settings.json`` may not become
    a project's ``.claude`` folder.

    Links inside are not followed (they move as links). A directory too large to check is
    refused rather than moved unchecked.

    Raises:
        PolicyRefusedError: If an entry would be refused, or there are too many to check.
    """
    checked = 0
    stack: list[tuple[str, list[str]]] = [(real_source, list(source_parts))]
    while stack:
        directory, parts = stack.pop()
        try:
            with os.scandir(directory) as entries:
                found = list(entries)
        except OSError as exc:
            raise PolicyRefusedError(
                f"cannot check what '{source}' contains ({type(exc).__name__}); not moved"
            ) from None
        for entry in found:
            checked += 1
            if checked > MAX_MOVE_CHECKED_ENTRIES:
                raise PolicyRefusedError(
                    f"'{source}' holds more than {MAX_MOVE_CHECKED_ENTRIES} entries, too many to "
                    "check; move smaller parts of it"
                )
            entry_parts = [*parts, entry.name]
            inner_parts = entry_parts[len(source_parts) :]
            arriving = [*destination_parts, *inner_parts]
            reason = (
                refusal(entry_parts, Operation.MODIFY)
                or refusal(arriving, Operation.CREATE)
                or (extra(entry_parts, arriving, entry) if extra is not None else None)
            )
            if reason is not None:
                inner = "/".join(inner_parts)
                raise PolicyRefusedError(
                    f"cannot move '{source}': it contains '{inner}', and {reason}"
                )
            with suppress(OSError):
                if entry.is_dir(follow_symlinks=False):
                    stack.append((entry.path, entry_parts))


def _case_only(source: Sequence[str], destination: Sequence[str]) -> bool:
    """A rename that changes only the case of names, on a case-insensitive file system."""
    if list(source) == list(destination):
        return False
    return [p.casefold() for p in source] == [p.casefold() for p in destination]


def _inside(candidate: Sequence[str], container: Sequence[str]) -> bool:
    """Whether path ``candidate`` is strictly inside ``container`` (component lists).

    Compared case-insensitively, as APFS volumes are by default, so a rename that only
    changes case is not "inside itself" (and on a case-sensitive volume this only refuses
    more).
    """
    if len(candidate) <= len(container):
        return False
    candidate = [part.casefold() for part in candidate]
    container = [part.casefold() for part in container]
    return list(candidate[: len(container)]) == list(container)


def _split_relative(raw: str) -> list[str]:
    if "\x00" in raw:
        raise InvalidPathError("path must not contain NUL characters")
    if len(raw) > MAX_PATH_CHARS:
        raise InvalidPathError(f"path is too long: the limit is {MAX_PATH_CHARS} characters")
    if (
        raw.startswith(("/", "\\"))
        or PurePosixPath(raw).is_absolute()
        or PureWindowsPath(raw).drive
    ):
        raise InvalidPathError(
            "path must be relative to the workspace root; absolute paths, drive letters, "
            "and UNC paths are not allowed"
        )
    try:
        os.fsencode(raw)
    except UnicodeEncodeError:
        raise InvalidPathError("path is not valid text for this filesystem") from None
    parts = [part for part in raw.replace("\\", "/").split("/") if part not in ("", ".")]
    if ".." in parts:
        raise InvalidPathError("path must not contain '..' components")
    return parts


def _os_error(exc: OSError, relative: str) -> WorkspaceError:
    # Never include exc.filename or str(exc): both can contain absolute paths.
    if isinstance(exc, FileNotFoundError):
        return PathNotFoundError(f"not found: '{relative}'")
    if exc.errno == errno.ELOOP:
        return LinkRefusedError(f"refusing to follow symlink: '{relative}'")
    if isinstance(exc, NotADirectoryError):
        return WorkspaceError(f"not a directory: '{relative}'")
    if isinstance(exc, PermissionError):
        return WorkspaceError(f"permission denied: '{relative}'")
    return WorkspaceError(f"cannot access '{relative}'")


def _require_sole_name(
    parent: _Directory, name: str, fd: int, opened: os.stat_result, relative: str
) -> None:
    """Refuse unless the open file had exactly one name, this entry, from before the read
    until now.

    A link count is true only at the moment it is read. A file opened while it was a hard
    link to an outside file shows a count of 1 once the link is removed, and if the link
    comes back before the real path is checked, macOS reports the inside name for the open
    file (F_GETPATH). So after the read, the open file and the entry are checked again:

    * Every link and unlink changes a file's change time (``st_ctime``); reading does not.
      The same change time before the read, after it, and on the entry means the file's
      names did not change in between.
    * ``opened`` showed one name; the entry, looked up in the pinned parent, shows that it
      is this file. With no change in between, that one name is this entry, inside the
      workspace, for the whole read.

    A write or any other change to the file during the read also changes its change time,
    and is refused as a change. Fails closed: an entry that is gone or cannot be read
    refuses the read.
    """
    after = os.fstat(fd)
    try:
        entry = os.stat(name, dir_fd=parent.fd, follow_symlinks=False)
    except FileNotFoundError:
        raise WorkspaceError(f"file changed while being read: '{relative}'") from None
    for current in (after, entry):
        if (
            not stat.S_ISREG(current.st_mode)
            or not os.path.samestat(opened, current)
            or current.st_ctime_ns != opened.st_ctime_ns
        ):
            raise WorkspaceError(f"file changed while being read: '{relative}'")
        if current.st_nlink != 1:
            raise HardLinkError(f"refusing to read hard-linked file: '{relative}'")


def _same_file(expected: os.stat_result, opened: os.stat_result) -> bool:
    # An entry without a file id (st_ino 0, which some file systems report for a scan)
    # has no identity to compare. Everything else is checked on the open file itself.
    return expected.st_ino == 0 or os.path.samestat(expected, opened)


def _exists(directory: _Directory, name: str, relative: str) -> bool:
    """Return whether anything, including a link, exists at ``name``."""
    try:
        directory.lstat(name)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise _os_error(exc, relative) from None
    return True


def _read_up_to(fd: int, limit: int) -> bytes:
    chunks: list[bytes] = []
    remaining = limit
    while remaining > 0:
        chunk = os.read(fd, min(remaining, 1 << 16))
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        if written <= 0:
            raise OSError(errno.EIO, "write made no progress")
        view = view[written:]


if sys.platform != "darwin":  # pragma: no cover - the package supports macOS only
    raise ImportError("universal_ai_tools supports macOS only")


def _real_path_of_fd(fd: int) -> str:
    """Return the real path of an open file or directory, as the kernel reports it.

    This fails closed: without the real path the checks that depend on it cannot run, so
    any failure refuses the operation.
    """
    try:
        result = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(_MAXPATHLEN))
    except OSError:
        raise WorkspaceError(
            "cannot verify the location of an open file or directory; refusing access"
        ) from None
    return os.fsdecode(result.split(b"\x00", 1)[0])


_MAXPATHLEN = 1024


# Pinned traversal. _open_root returns a _Directory for the root, and ``descend`` moves
# it one verified component down. _open_file and _create_new_file work on its entries.
#
# _create_new_file returns a _NewFile whose ``fd`` is open for writing. ``discard`` removes
# the file only if it is still the one this process created; ``release`` closes the file.

_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_OPEN_FLAGS = (
    os.O_RDONLY
    | os.O_NOFOLLOW
    # Never block on a FIFO or claim a terminal, should one slip past the type checks.
    | os.O_NONBLOCK
    | getattr(os, "O_NOCTTY", 0)
)
_CREATE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | getattr(os, "O_NOCTTY", 0)


class _Directory:
    """A descriptor reached from the root by ``openat`` with ``O_NOFOLLOW`` at each step.

    Each component is a single name with no ``/`` or ``..``, so this walk gives what
    ``openat2(RESOLVE_NO_SYMLINKS | RESOLVE_BENEATH)`` would, on every kernel.
    """

    def __init__(self, fd: int) -> None:
        self.fd = fd

    def lstat(self, name: str) -> os.stat_result:
        return os.stat(name, dir_fd=self.fd, follow_symlinks=False)

    def real_path(self) -> str | None:
        return _real_path_of_fd(self.fd)

    def descend(self, name: str, prefix: str) -> None:
        st = self.lstat(name)
        if is_link(st):
            raise LinkRefusedError(f"refusing to follow symlink: '{prefix}'")
        if not stat.S_ISDIR(st.st_mode):
            raise WorkspaceError(f"not a directory: '{prefix}'")
        try:
            fd = _open_child(self, name)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise WorkspaceError(f"directory changed while in use: '{prefix}'") from None
            raise
        try:
            if not os.path.samestat(os.fstat(fd), st):
                raise WorkspaceError(f"directory changed while in use: '{prefix}'")
        except BaseException:
            os.close(fd)
            raise
        os.close(self.fd)
        self.fd = fd

    def close(self) -> None:
        os.close(self.fd)


def _open_root(root: Path) -> _Directory:
    if os.open not in os.supports_dir_fd:
        raise WorkspaceError("this platform cannot confine filesystem access")
    return _Directory(os.open(root, _DIRECTORY_FLAGS))


def _open_child(directory: _Directory, name: str) -> int:
    return os.open(name, _DIRECTORY_FLAGS, dir_fd=directory.fd)


def _scan_entries(directory: _Directory) -> list[os.DirEntry[str]]:
    with os.scandir(directory.fd) as iterator:
        return list(iterator)


def _open_file(directory: _Directory, name: str) -> int:
    """Open a file for reading without following a link, and return a descriptor."""
    return os.open(name, _OPEN_FLAGS, dir_fd=directory.fd)


class _NewFile:
    def __init__(self, fd: int, directory: _Directory, name: str, identity: os.stat_result) -> None:
        self.fd = fd
        self._directory = directory
        self._name = name
        self._identity = identity
        self._open = True

    def close_file(self) -> None:
        self._open = False
        os.close(self.fd)

    def discard(self) -> bool:
        # POSIX cannot unlink by descriptor. Unlink the name only while it still
        # refers to our file; a narrow window remains between the stat and the
        # unlink (see docs/architecture.md).
        try:
            if not os.path.samestat(self._directory.lstat(self._name), self._identity):
                return False
            os.unlink(self._name, dir_fd=self._directory.fd)
        except OSError:
            return False
        return True

    def release(self) -> None:
        if self._open:
            self._open = False
            with suppress(OSError):
                os.close(self.fd)


def _create_new_file(directory: _Directory, name: str) -> _NewFile:
    """Create ``name`` with O_CREAT | O_EXCL relative to the pinned directory."""
    fd = os.open(name, _CREATE_FLAGS, 0o666, dir_fd=directory.fd)
    try:
        identity = os.fstat(fd)
    except OSError:
        # Without the file's identity it cannot be removed safely, so it is left.
        os.close(fd)
        raise WorkspaceError(
            "failed to write the new file; the incomplete file could not be removed safely"
        ) from None
    return _NewFile(fd, directory, name, identity)


def _rename_entry(
    source: _Directory, source_name: str, target: _Directory, target_name: str, *, replace: bool
) -> None:
    """Rename one entry relative to two pinned descriptors.

    Without ``replace``, ``renameatx_np(RENAME_EXCL)``: the kernel refuses atomically if
    anything exists at the target. A rename that only changes the case of a name on a
    case-insensitive volume is the same entry, and is allowed.
    """
    if replace:
        os.replace(source_name, target_name, src_dir_fd=source.fd, dst_dir_fd=target.fd)
        return
    result = _renameatx_np(
        source.fd, os.fsencode(source_name), target.fd, os.fsencode(target_name), _RENAME_EXCL
    )
    if result != 0:
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def _unlink_entry(directory: _Directory, name: str) -> None:
    os.unlink(name, dir_fd=directory.fd)


def _copy_mode(directory: _Directory, name: str, mode: int) -> None:
    os.chmod(name, mode, dir_fd=directory.fd)


def _make_directory(directory: _Directory, name: str) -> None:
    os.mkdir(name, 0o777, dir_fd=directory.fd)


_RENAME_EXCL = 0x00000004


def _load_renameatx_np() -> Callable[..., int]:
    function = ctypes.CDLL(None, use_errno=True).renameatx_np
    function.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    function.restype = ctypes.c_int
    return function


_renameatx_np = _load_renameatx_np()
