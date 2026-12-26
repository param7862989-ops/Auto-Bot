"""Reproducible installs: the runtime gets exactly the versions and hashes in ``uv.lock``.

``uv.lock`` is the one source of truth. ``requirements/runtime.txt`` and ``requirements/ci.txt``
are exported from it (see their first lines); these tests fail when an export is stale, so a
change to the lock cannot reach ``install`` or CI without being exported again.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path
from typing import Any

import pytest

from universal_ai_tools import clients

ROOT = Path(__file__).resolve().parent.parent
RUNTIME = ROOT / clients.RUNTIME_REQUIREMENTS
CI = ROOT / "requirements" / "ci.txt"


def _normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _lock() -> dict[str, dict[str, Any]]:
    data = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    return {_normalized(p["name"]): p for p in data["package"]}


def _hashes(package: dict[str, Any]) -> set[str]:
    files = [*package.get("wheels", []), package.get("sdist") or {}]
    return {f["hash"] for f in files if "hash" in f}


def _exported(path: Path) -> dict[str, tuple[str, set[str]]]:
    """Each requirement in an exported file: its version and the hashes allowed for it."""
    found: dict[str, tuple[str, set[str]]] = {}
    text = path.read_text(encoding="utf-8").replace("\\\n", " ")
    for line in text.splitlines():
        match = re.match(r"([A-Za-z0-9][A-Za-z0-9._-]*)==(\S+)", line)
        if match:
            hashes = set(re.findall(r"--hash=(sha256:[0-9a-f]{64})", line))
            found[_normalized(match[1])] = (match[2].rstrip(";"), hashes)
    return found


@pytest.mark.parametrize("path", [RUNTIME, CI], ids=["runtime", "ci"])
def test_an_export_pins_exactly_what_the_lock_pins(path: Path) -> None:
    lock = _lock()
    exported = _exported(path)
    assert exported
    for name, (version, hashes) in exported.items():
        assert name in lock, f"{name} is in {path.name} but not in uv.lock"
        assert lock[name]["version"] == version, f"{name}: {path.name} is stale; export again"
        assert hashes, f"{name} has no hash in {path.name}"
        assert hashes == _hashes(lock[name]), f"{name}: hashes differ from uv.lock"


def test_the_runtime_gets_every_dependency_and_the_locked_build_backend() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    runtime = _exported(RUNTIME)
    for requirement in pyproject["project"]["dependencies"]:
        name = _normalized(re.split(r"[<>=!~;\[ ]", requirement, maxsplit=1)[0])
        assert name in runtime, f"{name} is a dependency but not in {RUNTIME.name}"
    assert "hatchling" in runtime
    assert "pytest" not in runtime  # development tools stay out of the runtime
    ci = _exported(CI)
    assert set(runtime) <= set(ci)
    assert {"pytest", "ruff", "mypy"} <= set(ci)


def test_install_never_resolves_or_upgrades(tmp_path: Path) -> None:
    source = tmp_path / "source"
    for existing in (False, True):
        directory = tmp_path / f"runtime-{existing}"
        if existing:
            clients.runtime_python(directory).parent.mkdir(parents=True)
            clients.runtime_python(directory).touch()
        commands = clients.install_commands(source, directory)
        assert ("venv" in commands[0]) is not existing
        dependencies, package = commands[-2:]
        assert dependencies[-2:] == ["-r", str(source / "requirements" / "runtime.txt")]
        assert {"--require-hashes", "--no-deps"} <= set(dependencies)
        assert {"--no-deps", "--no-build-isolation", "--no-index", "--force-reinstall"} <= set(
            package
        )
        assert package[-1] == str(source)
        assert not any("--upgrade" in command or "-U" in command for command in commands)


def _runtime(tmp_path: Path, installed: dict[str, str]) -> Path:
    directory = tmp_path / "runtime"
    site = directory / "lib" / "python3.13" / "site-packages"
    for name, version in installed.items():
        info = site / f"{name.replace('-', '_')}-{version}.dist-info"
        info.mkdir(parents=True)
        (info / "METADATA").write_text(
            f"Metadata-Version: 2.4\nName: {name}\nVersion: {version}\n", encoding="utf-8"
        )
    return directory


def test_installed_dependencies_are_compared_with_the_lock(tmp_path: Path) -> None:
    requirements = tmp_path / "runtime.txt"
    requirements.write_text(
        "# exported\n"
        "mcp==2.3.0 \\\n    --hash=sha256:" + "0" * 64 + "\n"
        "Typing_Extensions==4.16.0 \\\n    --hash=sha256:" + "1" * 64 + "\n"
        "pywin32==312 ; sys_platform == 'win32' \\\n    --hash=sha256:" + "2" * 64 + "\n"
        "httpx2==2.17.0 \\\n    --hash=sha256:" + "3" * 64 + "\n",
        encoding="utf-8",
    )
    exact = _runtime(
        tmp_path / "a",
        {"mcp": "2.3.0", "typing-extensions": "4.16.0", "httpx2": "2.17.0", "pip": "26.3"},
    )
    # pywin32's marker does not hold here, so its absence is right.
    assert clients.dependency_differences(exact, requirements) == ([], [])

    drifted = _runtime(
        tmp_path / "b",
        {"mcp": "2.3.0", "httpx2": "2.16.2", "left-over": "1.0", "universal-ai-tools": "0.1.0"},
    )
    wrong, extra = clients.dependency_differences(drifted, requirements)
    assert wrong == ["httpx2 2.16.2 (locked 2.17.0)", "typing-extensions missing (locked 4.16.0)"]
    assert extra == ["left-over 1.0"]


def test_offline_builds_are_never_editable() -> None:
    # An editable build needs the `editables` package, which the lock does not hold, so an
    # offline (--no-build-isolation --no-index) `pip install -e .` fails: it broke CI once.
    for path in (ROOT / ".github" / "workflows" / "tests.yml", ROOT / "README.md"):
        for line in path.read_text(encoding="utf-8").splitlines():
            if "--no-build-isolation" in line:
                assert not re.search(r"\s-e\s", line), f"{path.name}: {line.strip()}"
