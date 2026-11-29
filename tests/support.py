"""Helpers shared by the filesystem security tests."""

from __future__ import annotations

import os
from pathlib import Path
from typing import NoReturn

import pytest

# Set in CI. A security test that cannot run on the platform it covers is then a failure.
STRICT_ENV = "UNIVERSAL_AI_TOOLS_STRICT_SECURITY_TESTS"


def security_skip(reason: str) -> NoReturn:
    """Stop a security test that cannot run here: a failure in strict mode, else a loud skip."""
    if os.environ.get(STRICT_ENV) == "1":
        pytest.fail(f"security test could not run: {reason}")
    pytest.skip(f"SECURITY COVERAGE MISSING: {reason}")


def write(path: Path, content: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_bytes(content.encode("utf-8"))
    return path


def link_directory(link: Path, target: Path) -> None:
    """Create a directory symlink (macOS needs no privilege for it)."""
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        security_skip("cannot create symlinks on this system")


def link_file(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target)
    except OSError:
        security_skip("cannot create file symlinks here")
