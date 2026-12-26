"""One version, from ``universal_ai_tools.__version__``, everywhere it is shown."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

import pytest

from universal_ai_tools import __version__, cli

ROOT = Path(__file__).resolve().parent.parent


def test_the_package_metadata_reads_the_version_from_the_code() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert "version" in pyproject["project"]["dynamic"]
    assert "version" not in pyproject["project"]
    assert pyproject["tool"]["hatch"]["version"]["path"] == "src/universal_ai_tools/__init__.py"


def test_the_cli_reports_the_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        cli.main(["--version"])
    assert capsys.readouterr().out.strip() == f"universal-ai-tools {__version__}"


def test_the_documents_name_the_current_version() -> None:
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    first = re.search(r"^## (\S+)", changelog, re.MULTILINE)
    assert first is not None
    assert first[1] == __version__
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"pre-release ({__version__}" in readme
    assert f"`main` ({__version__})" in (ROOT / "SECURITY.md").read_text(encoding="utf-8")
