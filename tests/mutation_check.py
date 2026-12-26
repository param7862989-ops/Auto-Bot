"""Mutation check for the filesystem and process safeguards.

Run it directly: ``python tests/mutation_check.py`` (or name source files, such as
``python tests/mutation_check.py gate.py terminal.py``, to run only their mutants). It
removes one safeguard at a time from a scratch copy of the source and requires the tests to fail, which shows a test
really depends on that safeguard. It covers the safeguards listed here, chosen by hand,
so a clean run says nothing about code with no entry. Pytest does not collect this file.

Each mutant is classified by how the first failing test failed: an assertion, an expected
exception that did not occur (``pytest.raises``), or an exception nothing expected. A timeout is
not a kill: it is reported on its own and fails the run, as do survivors and mutants that could
not be tested. A test that needs to detect a hang must end by itself and fail.

A mutant whose ``old`` text no longer matches is an error, so the list cannot go stale.
Each mutant names the platforms where its safeguard is reachable.

Before any mutant, the test files of the selected mutants are run on an unmutated scratch
copy. If any test fails there, the run stops with exit code 2 and reports no mutant result:
a test that fails anyway would make every mutant look killed.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

REPOSITORY = Path(__file__).resolve().parent.parent
POLICY = "policy.py"
WORKSPACE = "workspace.py"
FILESYSTEM = "filesystem.py"
CONFIG = "config.py"
SERVER = "server.py"
TOOLS = "tools.py"
GATE = "gate.py"
APPROVAL = "approval.py"
SETTINGS = "settings.py"
TERMINAL = "terminal.py"
FILE_ACTIONS = "file_actions.py"
DESKTOP = "desktop/tools.py"
AUDIT = "audit.py"
CLIENTS = "clients.py"
CLI = "cli.py"
TRUSTED = "trusted.py"
GUARD = "guard.py"
STOP = "desktop/stop.py"
GRANTS = "desktop/grants.py"
LAUNCH = "desktop/launch.py"
SANDBOX = "sandbox.py"
ALL_PLATFORMS = ("darwin",)
TIMEOUT_SECONDS = 120

KILLED_BY_ASSERTION = "killed by assertion"
KILLED_BY_EXPECTED_EXCEPTION = "killed by expected exception"
KILLED_BY_UNEXPECTED_EXCEPTION = "killed by unexpected exception"
TIMED_OUT = "timed out"
SURVIVED = "survived"
COULD_NOT_TEST = "could not be tested"
OUTCOMES = (
    KILLED_BY_ASSERTION,
    KILLED_BY_EXPECTED_EXCEPTION,
    KILLED_BY_UNEXPECTED_EXCEPTION,
    TIMED_OUT,
    SURVIVED,
    COULD_NOT_TEST,
)

POLICY_TESTS = ("tests/test_policy.py",)
FILESYSTEM_TESTS = ("tests/test_policy.py", "tests/test_filesystem.py")
RACE_TESTS = (
    "tests/test_races.py::test_concurrent_parent_replacement_never_escapes",
    "tests/test_races.py::test_concurrent_file_symlink_substitution_never_escapes",
)
REGISTRY_TESTS = ("tests/test_registry.py",)
SURFACE_TESTS = ("tests/test_mcp_surface.py", "tests/test_server.py")
GATE_TESTS = ("tests/test_gate.py", "tests/test_file_mode_server.py")
SETTINGS_TESTS = ("tests/test_settings.py",)
TERMINAL_TESTS = ("tests/test_terminal.py", "tests/test_no_subprocess.py")
FILE_ACTION_TESTS = ("tests/test_file_actions.py",)
DESKTOP_TESTS = ("tests/test_desktop.py", "tests/test_file_mode_server.py")
CLIENT_TESTS = ("tests/test_clients.py",)
APPROVAL_TESTS = ("tests/test_approval_integrity.py",)
SELF_MODIFICATION_TESTS = ("tests/test_self_modification.py",)
AUDIT_TESTS = ("tests/test_audit_completeness.py", "tests/test_gate.py")
FAIL_CLOSED_TESTS = ("tests/test_fail_closed.py",)
GUARD_TESTS = ("tests/test_guard.py",)
CONTROL_TESTS = ("tests/test_desktop_control.py", "tests/test_desktop.py")
GRANT_TESTS = ("tests/test_grants.py",)
READING_TESTS = ("tests/test_desktop_reading.py",)
SANDBOX_TESTS = ("tests/test_sandbox.py",)
REVIEW_TESTS = ("tests/test_review_fixes.py",)
GUARD_SETUP_TESTS = ("tests/test_setup.py",)

DESKTOP_READING_TESTS = ("tests/test_desktop_reading.py",)


@dataclass(frozen=True)
class Mutant:
    name: str
    file: str
    old: str
    new: str
    tests: tuple[str, ...] = FILESYSTEM_TESTS
    platforms: tuple[str, ...] = ALL_PLATFORMS
    needs_symlinks: bool = False
    """Only a real file symlink can reach this safeguard on Windows."""
    also: tuple[tuple[str, str], ...] = ()
    """Further replacements, for two layers that each catch what the other misses."""


def _without_literal(values: list[str], file: str = POLICY) -> list[Mutant]:
    """One mutant per quoted name, each dropping that name from its table."""
    return [
        Mutant(f"drop {value}", file, f'        "{value}",\n', "", POLICY_TESTS) for value in values
    ]


MUTANTS: list[Mutant] = [
    # Names and tables.
    *_without_literal(
        [
            ".env~",
            ".envrc",
            ".netrc",
            "_netrc",
            ".pgpass",
            ".git-credentials",
            ".npmrc",
            ".pypirc",
            ".dockercfg",
            ".htpasswd",
            "credentials",
            "credentials.json",
            "secrets.json",
            "secrets.yaml",
            "secrets.yml",
            "secrets.toml",
            "id_rsa",
            "id_dsa",
            "id_ecdsa",
            "id_ed25519",
            "ci",
            "dev",
            "development",
            "local",
            "preview",
            "prod",
            "production",
            "qa",
            "stage",
            "staging",
            "test",
            "testing",
            "uat",
        ]
    ),
    *[
        Mutant(f"drop {suffix}", POLICY, f'    "{suffix}",\n', "", POLICY_TESTS)
        for suffix in (
            ".pem",
            ".key",
            ".p12",
            ".pfx",
            ".ppk",
            ".jks",
            ".keystore",
            ".kdbx",
            ".tfstate",
            ".tfvars",
        )
    ],
    *[
        Mutant(
            f"drop {name}",
            POLICY,
            'SENSITIVE_DIRECTORY_NAMES = frozenset({".ssh", ".gnupg", ".aws", ".docker", '
            '".kube", ".azure"})',
            "SENSITIVE_DIRECTORY_NAMES = frozenset({"
            + ", ".join(
                f'"{item}"'
                for item in (".ssh", ".gnupg", ".aws", ".docker", ".kube", ".azure")
                if item != name
            )
            + "})",
            POLICY_TESTS,
        )
        for name in (".ssh", ".gnupg", ".aws", ".docker", ".kube", ".azure")
    ],
    *[
        Mutant(
            f"drop {name}",
            POLICY,
            'METADATA_NAMES = frozenset({".git", ".hg", ".svn"})',
            "METADATA_NAMES = frozenset({"
            + ", ".join(f'"{item}"' for item in (".git", ".hg", ".svn") if item != name)
            + "})",
            POLICY_TESTS,
        )
        for name in (".git", ".hg", ".svn")
    ],
    Mutant(
        "no .env prefixes",
        POLICY,
        '_ENV_PREFIXES = (".env.", ".env-", ".env_")',
        '_ENV_PREFIXES = (".env.", ".env-")',
        POLICY_TESTS,
    ),
    Mutant(
        "no .env- prefix",
        POLICY,
        '_ENV_PREFIXES = (".env.", ".env-", ".env_")',
        '_ENV_PREFIXES = (".env.", ".env_")',
        POLICY_TESTS,
    ),
    Mutant(
        "no *.env rule",
        POLICY,
        'folded.endswith(".env")\n        or folded.startswith',
        'folded == ".env"\n        or folded.startswith',
        POLICY_TESTS,
    ),
    Mutant(
        "no env.<stage> rule",
        POLICY,
        '        or folded.removeprefix("env.") in _ENV_STAGES\n',
        "",
        POLICY_TESTS,
    ),
    Mutant(
        "no template exception",
        POLICY,
        '_ENV_TEMPLATE_SUFFIXES = (".example", ".sample", ".template")',
        '_ENV_TEMPLATE_SUFFIXES = ("\\0",)',
        POLICY_TESTS,
    ),
    Mutant(
        "template exception covers credential names",
        POLICY,
        "    if folded in _SENSITIVE_FILE_NAMES or folded.endswith(_SENSITIVE_FILE_SUFFIXES):\n"
        "        return True\n"
        "    if folded.endswith(_ENV_TEMPLATE_SUFFIXES):\n"
        "        return False\n",
        '    if folded.endswith(_ENV_TEMPLATE_SUFFIXES + ("s.yaml",)):\n'
        "        return False\n"
        "    if folded in _SENSITIVE_FILE_NAMES or folded.endswith(_SENSITIVE_FILE_SUFFIXES):\n"
        "        return True\n",
        POLICY_TESTS,
    ),
    Mutant(
        "names are case-sensitive",
        POLICY,
        'return name.rstrip(". ").casefold()',
        'return name.rstrip(". ")',
        POLICY_TESTS,
    ),
    Mutant(
        "trailing characters hide a name",
        POLICY,
        'return name.rstrip(". ").casefold()',
        "return name.casefold()",
        POLICY_TESTS,
    ),
    # One rule, every operation.
    Mutant(
        "metadata is not denied",
        POLICY,
        '            return "access to repository metadata is not allowed"\n',
        "            continue\n",
    ),
    Mutant(
        "sensitive directories are not denied",
        POLICY,
        '            return "access to sensitive directories is not allowed"\n',
        "            continue\n",
    ),
    Mutant(
        "sensitive names are not refused",
        POLICY,
        "    if is_sensitive_file_name(parts[-1]):\n",
        "    if False:\n",
    ),
    Mutant(
        "generated directories are writable",
        POLICY,
        "if operation in _CHANGING and any(",
        "if False and any(",
    ),
    Mutant(
        "walk enters metadata",
        POLICY,
        "        or folded in METADATA_NAMES\n",
        "",
    ),
    Mutant(
        "walk enters sensitive directories",
        POLICY,
        "        folded in SENSITIVE_DIRECTORY_NAMES\n        or folded",
        "        folded",
    ),
    Mutant(
        "search ignores the policy",
        FILESYSTEM,
        "if refusal(item.parts, Operation.READ) is not None:",
        "if False:",
    ),
    Mutant(
        "read_file skips the lexical check",
        WORKSPACE,
        "        _enforce(parts, operation, relative)\n        if not parts:",
        "        if not parts:",
    ),
    Mutant(
        "write skips the lexical check",
        WORKSPACE,
        "        _enforce(parts, Operation.CREATE, relative)\n"
        "        self._require_unprotected(self._lexical(parts), relative)\n"
        "        self._require_runs_nothing(parts, relative)\n"
        "        _require_definition_allowed(",
        "        self._require_unprotected(self._lexical(parts), relative)\n"
        "        self._require_runs_nothing(parts, relative)\n"
        "        _require_definition_allowed(",
    ),
    # Links and identity.
    Mutant(
        "hard links are read",
        WORKSPACE,
        "if opened.st_nlink > 1:",
        "if False:",
    ),
    Mutant(
        "no identity check",
        WORKSPACE,
        "    return expected.st_ino == 0 or os.path.samestat(expected, opened)",
        "    return True",
    ),
    Mutant(
        "real path is not checked after opening",
        WORKSPACE,
        "            if real is not None:\n"
        "                self._require_allowed(real, relative, operation)\n",
        "",
    ),
    Mutant(
        "real path may leave the root",
        WORKSPACE,
        "            inside = Path(real).relative_to(self._root).parts\n"
        "        except ValueError:\n"
        "            raise OutsideWorkspaceError(\n"
        "                f\"path resolves outside the workspace: '{relative}'\"\n"
        "            ) from None\n",
        "            inside = Path(real).relative_to(self._root).parts\n"
        "        except ValueError:\n"
        "            return\n",
    ),
    Mutant(
        "created file location is not checked",
        WORKSPACE,
        "if real_parent is not None and Path(real) != Path(real_parent) / name:",
        "if False:",
    ),
    Mutant(
        "file open follows symlinks",
        WORKSPACE,
        "    | os.O_NOFOLLOW\n    # Never block",
        "    # Never block",
    ),
    Mutant(
        "file open can block on a FIFO",
        WORKSPACE,
        "    | os.O_NONBLOCK\n",
        "",
    ),
    Mutant(
        "directory walk follows symlinks and skips the identity check",
        WORKSPACE,
        "_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW\n",
        "_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY\n",
        also=(("if not os.path.samestat(os.fstat(fd), st):", "if False:"),),
    ),
    Mutant(
        "directory link is not inspected",
        WORKSPACE,
        "        st = self.lstat(name)\n"
        "        if is_link(st):\n"
        '            raise LinkRefusedError(f"refusing to follow symlink: '
        "'{prefix}'\")\n",
        "        st = self.lstat(name)\n",
    ),
    # Probabilistic: it removes four directory protections at once (O_NOFOLLOW on directories,
    # the directory identity check, and the real-path checks for reads and listings) and is
    # killed only if a concurrent race test happens to land a directory swap in the window.
    # Each of those protections also has its own deterministic mutant above. Since the
    # post-read check (_require_sole_name) added two system calls per read, it is killed
    # when run alone (4 of 4; 5 of 6 under full CPU load) but seldom in a parallel run
    # (0 of 10, against 3 of 10 without that check): reads land in the swap window less
    # often. Instrumented, the post-read check refused none of 10,068 reads under this
    # mutant, so it does not hide the leak; the mutant just goes undetected more often.
    Mutant(
        "concurrent attacker reaches a walk that follows links",
        WORKSPACE,
        "_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW\n",
        "_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY\n",
        RACE_TESTS,
        also=(
            ("if not os.path.samestat(os.fstat(fd), st):", "if False:"),
            (
                "            if real is not None:\n"
                "                self._require_allowed(real, relative, operation)\n",
                "",
            ),
            (
                "            if real is not None:\n"
                "                self._require_allowed(real, relative, Operation.LIST)\n",
                "",
            ),
        ),
    ),
    Mutant(
        "descriptor is not released",
        WORKSPACE,
        "    def close(self) -> None:\n        os.close(self.fd)\n\n\ndef _open_root(root: Path)",
        "    def close(self) -> None:\n        pass\n\n\ndef _open_root(root: Path)",
    ),
    Mutant(
        "symlink loop error is not reported as a link",
        WORKSPACE,
        "    if exc.errno == errno.ELOOP:\n"
        '        return LinkRefusedError(f"refusing to follow symlink: '
        "'{relative}'\")\n",
        "",
    ),
    # Limits.
    Mutant(
        "path length is unlimited",
        WORKSPACE,
        "    if len(raw) > MAX_PATH_CHARS:\n",
        "    if False:\n",
    ),
    Mutant(
        "unencodable paths reach the OS",
        WORKSPACE,
        "    try:\n"
        "        os.fsencode(raw)\n"
        "    except UnicodeEncodeError:\n"
        '        raise InvalidPathError("path is not valid text for this filesystem") from None\n',
        "",
    ),
    Mutant(
        "read ignores the size limit while reading",
        WORKSPACE,
        "        if len(data) > max_bytes:\n",
        "        if False:\n",
    ),
    Mutant(
        "read ignores the response limit",
        FILESYSTEM,
        "    if size > limits.max_response_bytes:\n",
        "    if False:\n",
    ),
    Mutant(
        "listing ignores the response limit",
        FILESYSTEM,
        "        if not budget.admit(entry):\n",
        "        if False:\n",
    ),
    Mutant(
        "search ignores the response limit",
        FILESYSTEM,
        "                if not budget.admit(match):\n",
        "                if False:\n",
    ),
    Mutant(
        "budget ignores the fixed part of a result",
        FILESYSTEM,
        "        self._remaining = limit - _json_size(envelope)\n",
        "        self._remaining = limit\n",
    ),
    Mutant(
        "budget ignores separators",
        FILESYSTEM,
        "        self._separator = 1\n",
        "        self._separator = 0\n",
    ),
    Mutant(
        "budget measures characters",
        FILESYSTEM,
        '    return len(model.model_dump_json().encode("utf-8"))\n',
        "    return len(model.model_dump_json())\n",
    ),
    Mutant(
        "listing envelope assumes no truncation",
        FILESYSTEM,
        '            truncation_reason="max_response_bytes",\n'
        "            skipped_directories=_LARGEST_COUNT,\n",
        "            truncation_reason=None,\n            skipped_directories=_LARGEST_COUNT,\n",
    ),
    Mutant(
        "search envelope assumes no truncation",
        FILESYSTEM,
        '            truncation_reason="max_response_bytes",\n            skipped=SearchSkips(\n',
        "            truncation_reason=None,\n            skipped=SearchSkips(\n",
    ),
    # Untrusted output.
    Mutant(
        "content is not escaped",
        FILESYSTEM,
        "    content, escaped = escape_text(_decode(data, target))\n",
        "    content, escaped = _decode(data, target), 0\n",
    ),
    Mutant(
        "snippets are not escaped",
        FILESYSTEM,
        "snippet=escape_line(\n"
        '                        _snippet(line.rstrip("\\r"), found, limits.max_snippet_chars)\n'
        "                    ),\n",
        'snippet=_snippet(line.rstrip("\\r"), found, limits.max_snippet_chars),\n',
    ),
    Mutant(
        "listed names are not escaped",
        FILESYSTEM,
        "            path=escape_line(item.relative),\n            type=kind,\n",
        "            path=item.relative,\n            type=kind,\n",
    ),
    Mutant(
        "matched names are not escaped",
        FILESYSTEM,
        "                    path=escape_line(item.relative),\n                    line=number,\n",
        "                    path=item.relative,\n                    line=number,\n",
    ),
    Mutant(
        "pattern is echoed raw",
        FILESYSTEM,
        "    shown_pattern = escape_line(pattern)\n",
        "    shown_pattern = pattern\n",
    ),
    Mutant(
        "bidi controls are not escaped",
        POLICY,
        r'r"\u2028\u2029\u202a-\u202e\u2066-\u2069"',
        r'r"\u2028\u2029"',
        POLICY_TESTS,
    ),
    Mutant(
        "tag characters are not escaped",
        POLICY,
        r'r"\ud800-\udfff\U000e0000-\U000e007f"',
        r'r"\ud800-\udfff"',
        POLICY_TESTS,
    ),
    Mutant(
        "surrogates are not escaped",
        POLICY,
        r'r"\ud800-\udfff\U000e0000-\U000e007f"',
        r'r"\U000e0000-\U000e007f"',
        POLICY_TESTS,
    ),
    Mutant(
        "C1 controls are not escaped",
        POLICY,
        r'r"\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f"',
        r'r"\x00-\x08\x0b\x0c\x0e-\x1f\x7f"',
        POLICY_TESTS,
    ),
    Mutant(
        "refusals quote raw paths",
        SERVER,
        "raise ToolError(escape_line(str(exc))) from None",
        "raise ToolError(str(exc)) from None",
        ("tests/test_server.py",),
    ),
    Mutant(
        "an unknown argument is dropped silently in file mode",
        SERVER,
        "if spec is None or not spec.input_model.model_fields.keys() >= arguments.keys():",
        "if spec is None:",
        ("tests/test_file_mode_server.py",),
    ),
    Mutant(
        "a call the SDK rejects is not recorded",
        SERVER,
        "                self._gate.record_rejected(spec, exc.__cause__, context)\n",
        "                pass\n",
        ("tests/test_audit_completeness.py",),
    ),
    Mutant(
        "a call that ran is recorded as rejected",
        SERVER,
        "        except UnexpectedToolError:\n            raise  #",
        "        except ZeroDivisionError:\n            raise  #",
        ("tests/test_audit_completeness.py",),
    ),
    Mutant(
        "a rejected call's record holds what the caller sent",
        GATE,
        "{error['loc'][0] if error['loc'] else '(arguments)'}",
        "{error['loc']}",
        ("tests/test_audit_completeness.py",),
    ),
    Mutant(
        "results are not labelled untrusted",
        FILESYSTEM,
        '    return Field(\n        default="untrusted",\n',
        '    return Field(\n        default="trusted",\n',
    ),
    # Configuration and processes.
    Mutant(
        "removed settings are ignored",
        CONFIG,
        "    if problems:\n",
        "    if False:\n",
        ("tests/test_config.py", "tests/test_server.py"),
    ),
    Mutant(
        "a value of false is accepted",
        CONFIG,
        '        for name in REMOVED_SETTINGS\n        if source.get(name, "").strip()\n',
        '        for name in REMOVED_SETTINGS\n        if source.get(name, "").strip() not in ("", "false")\n',
        ("tests/test_config.py",),
    ),
    Mutant(
        "a tool call starts a process",
        TOOLS,
        "    return PlatformInfo(name=APP_NAME,",
        '    __import__("subprocess").run([__import__("sys").executable, "-c", "pass"], '
        "check=True)\n"
        "    return PlatformInfo(name=APP_NAME,",
        ("tests/test_no_subprocess.py",),
    ),
    # The tool registry.
    Mutant(
        "write_file is registered when disabled",
        TOOLS,
        "    if app.enable_write_tools:\n        specs.append(",
        "    if True:\n        specs.append(",
        (*REGISTRY_TESTS, *SURFACE_TESTS),
    ),
    Mutant(
        "the server ignores the write setting",
        SERVER,
        "    registry = build_registry(service, limits, trusted=trusted)\n",
        '    registry = build_registry(__import__("dataclasses").replace(service, '
        'app=service.app.model_copy(update={"enable_write_tools": True})), limits, '
        "trusted=trusted)\n",
        SURFACE_TESTS,
    ),
    Mutant(
        "the registry coerces arguments",
        TOOLS,
        "return self.input_model.model_validate(dict(arguments), strict=True)",
        "return self.input_model.model_validate(dict(arguments), strict=False)",
        REGISTRY_TESTS,
        also=(
            (
                "STRICT_INPUT = ConfigDict(strict=True,",
                "STRICT_INPUT = ConfigDict(strict=False,",
            ),
            ('if config.get("strict") is not True or', "if False and config.get('strict') or"),
        ),
    ),
    Mutant(
        "the registry ignores unexpected properties",
        TOOLS,
        'STRICT_INPUT = ConfigDict(strict=True, extra="forbid",',
        'STRICT_INPUT = ConfigDict(strict=True, extra="ignore",',
        REGISTRY_TESTS,
        also=(
            ('config.get("extra") != "forbid"', 'config.get("extra") not in ("forbid", "ignore")'),
        ),
    ),
    Mutant(
        "lax input models are accepted",
        TOOLS,
        '        if config.get("strict") is not True or config.get("extra") != "forbid":\n',
        "        if False:\n",
        REGISTRY_TESTS,
    ),
    Mutant(
        "risk and annotations may disagree",
        TOOLS,
        "        if self.annotations.read_only_hint is not read_only:\n",
        "        if False:\n",
        REGISTRY_TESTS,
    ),
    Mutant(
        "the registry runs another tool's handler",
        TOOLS,
        "        result: BaseModel = self.get(name).call(arguments)\n",
        "        self.get(name)\n"
        "        result: BaseModel = next(iter(self._tools.values())).call(arguments)\n",
        REGISTRY_TESTS,
    ),
    Mutant(
        "registry refusals are not escaped",
        TOOLS,
        "    return escape_line(text)\n",
        "    return text\n",
        REGISTRY_TESTS,
    ),
    Mutant(
        "MCP calls bypass the registry",
        TOOLS,
        "            return await anyio.to_thread.run_sync(self.invoke, name, arguments)\n",
        "            return await anyio.to_thread.run_sync(spec.call, arguments)\n",
        REGISTRY_TESTS,
    ),
    Mutant(
        "a tool description changes",
        TOOLS,
        "to confirm the server is connected and to check which version is running.",
        "to confirm the server is connected.",
        ("tests/test_mcp_surface.py",),
    ),
    # The gate: permission decisions and approval.
    Mutant(
        "consequential tools run without approval",
        GATE,
        "        if not self._service.file_mode or spec.risk is ToolRisk.READ_ONLY:\n",
        "        if True:\n",
        GATE_TESTS,
    ),
    Mutant(
        "observation counts as read-only",
        GATE,
        "        if not self._service.file_mode or spec.risk is ToolRisk.READ_ONLY:\n",
        "        if not self._service.file_mode or spec.risk in (ToolRisk.READ_ONLY, ToolRisk.OBSERVE):\n",
        GATE_TESTS,
    ),
    Mutant(
        "a refusal still runs the call",
        GATE,
        "            if outcome.decision is not ApprovalDecision.APPROVED:\n",
        "            if False:\n",
        GATE_TESTS,
    ),
    Mutant(
        "a session grant never expires",
        GATE,
        '        if policy == "once_per_session" and self._grants.get(spec.capability, 0) > now:\n',
        "        if self._grants.get(spec.capability, 0):\n",
        GATE_TESTS,
    ),
    Mutant(
        "a denial grants the session",
        GATE,
        '        if outcome.decision is ApprovalDecision.APPROVED and policy == "once_per_session":\n',
        '        if policy == "once_per_session":\n',
        GATE_TESTS,
    ),
    Mutant(
        "a deferred answer is not bound to its call",
        GATE,
        "        if pending is None or pending.tool != tool or pending.digest != digest:\n",
        "        if pending is None or pending.tool != tool:\n",
        GATE_TESTS,
    ),
    Mutant(
        "a deferred answer can be replayed",
        GATE,
        "        pending = self._pending.pop(nonce, None)\n",
        "        pending = self._pending.get(nonce)\n",
        GATE_TESTS,
    ),
    Mutant(
        "silence counts as approval",
        GATE,
        "                decision = ApprovalDecision.TIMED_OUT\n",
        "                decision = ApprovalDecision.APPROVED\n",
        GATE_TESTS,
    ),
    Mutant(
        "an unauditable call runs",
        GATE,
        "                raise ToolCallError(\n"
        "                    f\"'{spec.name}' did not run because the audit log cannot be written ({exc})\"\n"
        "                ) from None\n",
        "                pass\n",
        GATE_TESTS,
    ),
    Mutant(
        "the client channel falls back to the desktop",
        GATE,
        '        if mode in ("auto", "desktop_dialog") and self._dialog_available():\n',
        "        if self._dialog_available():\n",
        GATE_TESTS,
    ),
    Mutant(
        "an approval form with the wrong value approves",
        APPROVAL,
        '    return ApprovalDecision.APPROVED if form.decision == "approve" else ApprovalDecision.DENIED\n',
        "    return ApprovalDecision.APPROVED\n",
        GATE_TESTS,
    ),
    Mutant(
        "an open approval form accepts extra fields",
        APPROVAL,
        '    model_config = ConfigDict(extra="forbid", strict=True)\n\n    decision',
        '    model_config = ConfigDict(extra="ignore", strict=True)\n\n    decision',
        GATE_TESTS,
    ),
    Mutant(
        "a dismissed dialog approves",
        APPROVAL,
        '        if answer == "yes" and not handle.closed:\n',
        '        if answer in ("yes", "dismissed"):\n',
        GATE_TESTS,
    ),
    # The config file.
    Mutant(
        "the config file may live in the workspace",
        SETTINGS,
        "    if inside(config_path):\n",
        "    if False:\n",
        SETTINGS_TESTS,
        also=(("    if inside(config_path.parent):\n", "    if False:\n"),),
    ),
    Mutant(
        "the audit log may live in the workspace",
        SETTINGS,
        "    if inside(audit_path):\n",
        "    if False:\n",
        SETTINGS_TESTS,
    ),
    Mutant(
        "the workspace may hold Claude's settings",
        SETTINGS,
        "        if inside(path):\n",
        "        if False:\n",
        SETTINGS_TESTS,
    ),
    Mutant(
        "the config file and variables may be mixed",
        SETTINGS,
        "    if mixed:\n",
        "    if False:\n",
        SETTINGS_TESTS,
    ),
    Mutant(
        "unknown config keys are ignored",
        SETTINGS,
        '_SECTION = ConfigDict(extra="forbid", strict=True, frozen=True)',
        '_SECTION = ConfigDict(extra="ignore", strict=True, frozen=True)',
        SETTINGS_TESTS,
    ),
    Mutant(
        "API agent settings are ignored",
        CONFIG,
        "        for name in REMOVED_AGENT_SETTINGS\n",
        "        for name in ()\n",
        SETTINGS_TESTS,
    ),
    # The terminal.
    Mutant(
        "blocked programs are allowed",
        TERMINAL,
        "        if candidate_name in BLOCKED_PROGRAMS:\n",
        "        if False:\n",
        TERMINAL_TESTS,
    ),
    Mutant(
        "programs in the workspace are allowed",
        TERMINAL,
        "    if real.is_relative_to(workspace_root) or found.is_relative_to(workspace_root):\n",
        "    if False:\n",
        TERMINAL_TESTS,
    ),
    Mutant(
        "PATH entries in the workspace are searched",
        TERMINAL,
        "            if base.resolve().is_relative_to(workspace_root):\n",
        "            if False:\n",
        TERMINAL_TESTS,
    ),
    Mutant(
        "the whole environment is inherited",
        TERMINAL,
        '    kept["NO_COLOR"] = "1"\n    return kept\n',
        "    return dict(environ)\n",
        TERMINAL_TESTS,
    ),
    Mutant(
        "output is not capped",
        TERMINAL,
        "                if room > 0:\n                    self.data += chunk[:room]\n",
        "                self.data += chunk\n",
        TERMINAL_TESTS,
    ),
    Mutant(
        "the time limit is not enforced",
        TERMINAL,
        "                if time.monotonic() - started > timeout:\n",
        "                if False:\n",
        TERMINAL_TESTS,
    ),
    Mutant(
        "commands run concurrently",
        TERMINAL,
        "        if self._busy:\n",
        "        if False:\n",
        TERMINAL_TESTS,
    ),
    # File changes.
    Mutant(
        "edits change an ambiguous match",
        FILE_ACTIONS,
        "        if count != arguments.expected_replacements:\n",
        "        if count == 0:\n",
        FILE_ACTION_TESTS,
    ),
    Mutant(
        "a directory can be moved into itself",
        WORKSPACE,
        "        if _inside(destination_parts, source_parts):\n",
        "        if False:\n",
        (*FILE_ACTION_TESTS, *REVIEW_TESTS),
    ),
    Mutant(
        "a link can be moved",
        WORKSPACE,
        "            if is_link(st):\n                raise LinkRefusedError(f\"refusing to move a symlink: '{source}'\")\n",
        "",
        FILE_ACTION_TESTS,
    ),
    Mutant(
        "MODIFY skips excluded directories",
        POLICY,
        "_CHANGING = frozenset({Operation.CREATE, Operation.MODIFY})",
        "_CHANGING = frozenset({Operation.CREATE})",
        FILE_ACTION_TESTS,
    ),
    # Screen and input.
    Mutant(
        "protected programs receive input",
        DESKTOP,
        "        if process in PROTECTED_PROCESSES or process.startswith(PROTECTED_PREFIXES):\n",
        "        if False:\n",
        DESKTOP_TESTS,
    ),
    Mutant(
        "elevated programs receive input",
        DESKTOP,
        "        if window.elevated:\n",
        "        if False:\n",
        DESKTOP_TESTS,
    ),
    Mutant(
        "input goes on while an approval dialog is open",
        DESKTOP,
        "        if self._backend.approval_dialog_open():\n",
        "        if False:\n",
        DESKTOP_TESTS,
    ),
    Mutant(
        "clicks land on whatever is under the pointer",
        DESKTOP,
        "        if under != window.window_id:\n",
        "        if False:\n",
        DESKTOP_TESTS,
    ),
    Mutant(
        "typing ignores a focus change",
        DESKTOP,
        "                elif self._backend.foreground_window() != window.window_id:\n",
        "                elif False:\n",
        DESKTOP_TESTS,
    ),
    Mutant(
        "typing that arrived wrong is reported as success",
        DESKTOP,
        "    return len(new) - len(old) == len(typed) and typed in new\n",
        "    return True\n",
        CONTROL_TESTS,
    ),
    Mutant(
        "typing ignores an approval dialog that opens",
        DESKTOP,
        "                elif self._backend.approval_dialog_open():\n",
        "                elif False:\n",
        CONTROL_TESTS,
    ),
    Mutant(
        "old screenshots stay valid",
        DESKTOP,
        "        if self._clock() - capture.taken > CAPTURE_TTL_SECONDS:\n",
        "        if False:\n",
        DESKTOP_TESTS,
    ),
    Mutant(
        "the Windows key is allowed",
        DESKTOP,
        "        if name in _REFUSED_KEYS:\n",
        "        if False:\n",
        DESKTOP_TESTS,
    ),
    Mutant(
        "typed text reaches the audit log",
        DESKTOP,
        '            lambda a: {"characters": len(a.text)},\n',
        '            lambda a: {"characters": len(a.text), "text": a.text},\n',
        DESKTOP_TESTS,
    ),
    # Client configuration.
    Mutant(
        "invalid Claude Desktop JSON is overwritten",
        CLIENTS,
        "        except ValueError as exc:\n            raise ClientConfigError(\n",
        "        except ValueError as exc:\n            data = {}\n            raise ClientConfigError(\n",
        CLIENT_TESTS,
        also=(
            (
                "    if before.strip():\n        try:\n",
                '    if before.strip() and before.lstrip().startswith("{"):\n        try:\n',
            ),
        ),
    ),
    Mutant(
        "a Desktop config changed meanwhile is overwritten",
        CLIENTS,
        '    if current != plan.before:\n        raise ClientConfigError(f"{plan.path} changed since the plan was made; run setup again")',
        '    if False:\n        raise ClientConfigError(f"{plan.path} changed since the plan was made; run setup again")',
        CLIENT_TESTS,
    ),
    # The approval shows the complete request, exactly.
    Mutant(
        "a long value is cut",
        APPROVAL,
        "    tokens = ['\"', *_tokens(shown, escaped=escaped), '\"']\n",
        "    tokens = ['\"', *_tokens(shown[:1200], escaped=escaped), '\"']\n",
        APPROVAL_TESTS,
    ),
    Mutant(
        "a long text is cut",
        APPROVAL,
        '    rows = text.split("\\n")\n',
        '    rows = text[:1200].split("\\n")\n',
        APPROVAL_TESTS,
    ),
    Mutant(
        "a request too large for the dialog is shown anyway",
        APPROVAL,
        "    if len(lines) > limits.max_lines or len(message) > limits.max_chars:\n",
        "    if False:\n",
        APPROVAL_TESTS,
    ),
    Mutant(
        "invisible characters in a value are shown raw",
        APPROVAL,
        "    escaped = _needs_escapes(shown, lines=False)\n",
        "    escaped = False\n",
        APPROVAL_TESTS,
    ),
    Mutant(
        "invisible characters in a text are shown raw",
        APPROVAL,
        "    escaped = _needs_escapes(text, lines=True)\n",
        "    escaped = False\n",
        APPROVAL_TESTS,
    ),
    Mutant(
        "trailing spaces are invisible",
        APPROVAL,
        '        if line != line.rstrip(" "):\n            return True\n',
        "",
        APPROVAL_TESTS,
    ),
    Mutant(
        "a leading combining mark is shown raw",
        APPROVAL,
        '    return first and category[0] == "M"\n',
        "    return False\n",
        APPROVAL_TESTS,
    ),
    Mutant(
        "arguments are shown as one value",
        APPROVAL,
        '        lines += _value_lines(f"  [{number}]", argument, width)\n',
        '        lines += _value_lines(f"  [{number}]", "\\n".join(arguments[number - 1 :]), width)\n',
        APPROVAL_TESTS,
    ),
    Mutant(
        "text lines have no gutter",
        APPROVAL,
        "        lines.append(_GUTTER + chunks[0])\n",
        "        lines.append(chunks[0])\n",
        APPROVAL_TESTS,
    ),
    Mutant(
        "wide characters count as one cell",
        APPROVAL,
        '    return 2 if unicodedata.east_asian_width(token) in ("W", "F") else 1\n',
        "    return 1\n",
        APPROVAL_TESTS,
    ),
    Mutant(
        "the desktop dialog uses the client's limits",
        APPROVAL,
        "        return self._limits if self._limits is not None else desktop_dialog_limits()\n",
        "        return CLIENT_DIALOG_LIMITS\n",
        APPROVAL_TESTS,
    ),
    Mutant(
        "an oversized request goes to the dialog",
        GATE,
        "                return _Outcome(ApprovalDecision.TOO_LARGE, channel.name, canonical, str(exc))\n",
        "                message = str(exc)\n",
        APPROVAL_TESTS,
    ),
    Mutant(
        "the caller's arguments run instead of the approved ones",
        GATE,
        "        arguments_to_run = json.loads(canonical)\n",
        "        arguments_to_run = dict(arguments)\n",
        APPROVAL_TESTS,
    ),
    # The server never changes its own code.
    Mutant(
        "protected locations are never checked",
        WORKSPACE,
        "        if entry is not None:\n            raise ProtectedPathError(\n",
        "        if False:\n            raise ProtectedPathError(\n",
        SELF_MODIFICATION_TESTS,
    ),
    Mutant(
        "a new file in protected code is checked by neither layer",
        WORKSPACE,
        "        self._require_unprotected(self._lexical(parts), relative)\n"
        "        self._require_runs_nothing(parts, relative)\n"
        "        _require_definition_allowed(",
        "        self._require_runs_nothing(parts, relative)\n        _require_definition_allowed(",
        SELF_MODIFICATION_TESTS,
        also=(
            (
                "        if operation in _CHANGING:\n            self._require_unprotected(real, relative)\n",
                "",
            ),
        ),
    ),
    Mutant(
        "a directory holding protected code can be moved",
        WORKSPACE,
        "            entry = self._trusted.contained_in(path)\n",
        "            pass\n",
        SELF_MODIFICATION_TESTS,
    ),
    Mutant(
        "a workspace without explicit protection protects nothing",
        WORKSPACE,
        "        self._trusted = trusted if trusted is not None else runtime_trusted_paths()\n",
        "        self._trusted = trusted if trusted is not None else TrustedPaths()\n",
        SELF_MODIFICATION_TESTS,
    ),
    Mutant(
        "the import path is not protected",
        TRUSTED,
        "            path = tuple(entry for entry in list(sys.path) if isinstance(entry, str))\n",
        "            path = ()\n",
        SELF_MODIFICATION_TESTS,
    ),
    Mutant(
        "loaded modules are not protected",
        TRUSTED,
        "            for location in _module_locations(module):\n",
        "            for location in []:\n",
        SELF_MODIFICATION_TESTS,
    ),
    Mutant(
        "every protected location exempts the workspace below it",
        TRUSTED,
        "            if entry.above_exempt and entry.path != root and _is_within(root, entry.path):\n",
        "            if entry.path != root and _is_within(root, entry.path):\n",
        SELF_MODIFICATION_TESTS,
    ),
    Mutant(
        "the workspace on the import path is writable",
        TRUSTED,
        "            if entry.above_exempt and entry.path != root and _is_within(root, entry.path):\n",
        "            if entry.above_exempt and _is_within(root, entry.path):\n",
        SELF_MODIFICATION_TESTS,
    ),
    Mutant(
        "an import path above the workspace protects all of it",
        TRUSTED,
        "            if entry.above_exempt and entry.path != root and _is_within(root, entry.path):\n",
        "            if False:\n",
        SELF_MODIFICATION_TESTS,
    ),
    Mutant(
        "clients start the server without -I",
        CLIENTS,
        '        "args": ["-I", "-m", "universal_ai_tools.server"],\n',
        '        "args": ["-m", "universal_ai_tools.server"],\n',
        (*CLIENT_TESTS, *SELF_MODIFICATION_TESTS),
    ),
    # The audit log records every call, and no secrets.
    Mutant(
        "read-only calls are not audited",
        GATE,
        '        return self._audit.try_record("finished", finished)\n',
        '        if record.get("risk") == "read_only":\n            return True\n'
        '        return self._audit.try_record("finished", finished)\n',
        AUDIT_TESTS,
    ),
    Mutant(
        "calls refused before they start are not audited",
        GATE,
        '            record["target"] = dict(description.audit) if description is not None else {}\n'
        "        except ToolCallError as exc:\n"
        "            self._refused(record, exc)\n",
        '            record["target"] = dict(description.audit) if description is not None else {}\n'
        "        except ToolCallError as exc:\n",
        AUDIT_TESTS,
    ),
    Mutant(
        "failures are not classified",
        GATE,
        '            finished["error_class"] = error_class(exc)\n',
        "",
        AUDIT_TESTS,
    ),
    Mutant(
        "reads record no target",
        TOOLS,
        "            describe=lambda a: target(a.path),\n",
        "",
        AUDIT_TESTS,
    ),
    Mutant(
        "search patterns reach the audit log",
        TOOLS,
        "                a.path, pattern_chars=len(a.pattern), case_sensitive=a.case_sensitive\n",
        "                a.path, pattern=a.pattern, case_sensitive=a.case_sensitive\n",
        AUDIT_TESTS,
    ),
    Mutant(
        "credentials in command arguments reach the audit log",
        TERMINAL,
        '                "args": redacted_arguments(list(arguments.args)),\n',
        '                "args": list(arguments.args),\n',
        AUDIT_TESTS,
    ),
    # Stage 1: no general command execution, and refusal whenever a safeguard fails.
    Mutant(
        "the config file accepts the terminal",
        SETTINGS,
        "    if terminal.enabled:\n",
        "    if False:\n",
        (*FAIL_CLOSED_TESTS, *SETTINGS_TESTS),
    ),
    Mutant(
        "the registry registers run_command again",
        TOOLS,
        "        # run_command is never registered, whatever the configuration says: a started program\n"
        "        # cannot be confined (settings.TERMINAL_DISABLED). The terminal module is not imported.\n",
        "        if service.terminal.enabled:\n"
        "            from universal_ai_tools import terminal\n\n"
        "            specs += terminal.specs(workspace, service.terminal)\n",
        ("tests/test_file_mode_server.py", "tests/test_no_subprocess.py"),
    ),
    Mutant(
        "setup can enable the terminal",
        CLI,
        "    if enable & set(DISABLE_ONLY):\n",
        "    if False:\n",
        FAIL_CLOSED_TESTS,
    ),
    Mutant(
        "a code-executing tool gets a session grant",
        GATE,
        "        if spec.risk is ToolRisk.EXECUTE or spec.always_ask:\n",
        "        if spec.always_ask:\n",
        FAIL_CLOSED_TESTS,
    ),
    Mutant(
        "a result is returned though its record failed",
        GATE,
        '        if self._finished(record, started, "succeeded"):\n',
        '        if self._finished(record, started, "succeeded") or True:\n',
        (*FAIL_CLOSED_TESTS, "tests/test_gate.py"),
    ),
    Mutant(
        "an approval question is asked though its record failed",
        GATE,
        '                if not self._audit.try_record("approval_requested", requested):\n',
        '                if False and not self._audit.try_record("approval_requested", requested):\n',
        FAIL_CLOSED_TESTS,
    ),
    Mutant(
        "the server starts without an audit log",
        SERVER,
        "        except AuditError as exc:\n"
        "            # Fail closed: a server whose actions cannot be recorded does not start.\n",
        "        except AuditError as exc:\n            pass\n        if False:\n",
        FAIL_CLOSED_TESTS,
    ),
    Mutant(
        "the server starts where it imports from the current directory",
        SERVER,
        "    if current_directory_on_import_path():\n",
        "    if False:\n",
        (*FAIL_CLOSED_TESTS, "tests/test_server.py"),
    ),
    Mutant(
        "environment mode can write",
        SETTINGS,
        "        if app.enable_write_tools:\n            raise ConfigError(ENVIRONMENT_WRITES_REFUSED)\n",
        "",
        (*SETTINGS_TESTS, "tests/test_server.py"),
    ),
    # Stage 1: the protected runtime follows the process.
    Mutant(
        "late imports and import paths are not followed",
        TRUSTED,
        "        return self._entries + self._runtime.refresh()\n",
        "        return self._entries + self._runtime._entries\n",
        SELF_MODIFICATION_TESTS,
    ),
    Mutant(
        ".pth files are not read",
        TRUSTED,
        "        if not directory or directory in self._scanned:\n            return\n",
        "        return\n",
        SELF_MODIFICATION_TESTS,
    ),
    Mutant(
        "editable finders are not followed",
        TRUSTED,
        "                for location in _editable_locations(name, module):\n",
        "                for location in []:\n",
        SELF_MODIFICATION_TESTS,
    ),
    # Stage 3: the Claude Code guard.
    Mutant(
        "guard: the protected set is not checked",
        GUARD,
        "        if entry is not None:\n            return _deny(f\"'{raw}' is protected",
        "        if False:\n            return _deny(f\"'{raw}' is protected",
        GUARD_TESTS,
    ),
    Mutant(
        "guard: repository metadata is writable",
        GUARD,
        "            if part in METADATA_NAMES:\n",
        "            if False:\n",
        GUARD_TESTS,
    ),
    Mutant(
        "guard: credential directories are writable",
        GUARD,
        "            if part in SENSITIVE_DIRECTORY_NAMES:\n                return _deny(",
        "            if False:\n                return _deny(",
        GUARD_TESTS,
    ),
    Mutant(
        "guard: a project's Claude settings are writable",
        GUARD,
        "                and parts[index + 1] in CLAUDE_PROJECT_DENIED\n",
        "                and False\n",
        GUARD_TESTS,
    ),
    Mutant(
        "guard: hard links are not detected",
        GUARD,
        "    return stat.S_ISREG(st.st_mode) and st.st_nlink > 1\n",
        "    return False\n",
        GUARD_TESTS,
    ),
    Mutant(
        "guard: all of ~/.claude counts as memory",
        GUARD,
        '    return len(lowered) >= 1 and lowered[0] == "plans"\n',
        "    return True\n",
        GUARD_TESTS,
    ),
    Mutant(
        "guard: memory needs no memory folder",
        GUARD,
        '    if len(lowered) >= 3 and lowered[0] == "projects" and lowered[2] == "memory":\n',
        '    if len(lowered) >= 1 and lowered[0] == "projects":\n',
        GUARD_TESTS,
    ),
    Mutant(
        "guard: home shell startup files are writable",
        GUARD,
        "for name in HOME_SHELL_FILES))",
        "for name in ()))",
        GUARD_TESTS,
    ),
    Mutant(
        "guard: commands are not asked",
        GUARD,
        '        if self.settings.commands == "ask":\n',
        "        if False:\n",
        GUARD_TESTS,
    ),
    Mutant(
        "guard: command markers are ignored",
        GUARD,
        "        named = [marker for marker in COMMAND_MARKERS if marker in folded]\n",
        "        named = []\n",
        GUARD_TESTS,
    ),
    Mutant(
        "guard: Claude Code's login token is readable",
        GUARD,
        "    if path == credentials:\n",
        "    if False:\n",
        GUARD_TESTS,
    ),
    Mutant(
        "guard: secrets are read without asking",
        GUARD,
        "    if parts and is_sensitive_file_name(parts[-1]):\n",
        "    if False:\n",
        GUARD_TESTS,
    ),
    Mutant(
        "guard: an unrecordable change runs",
        GUARD,
        '            if kind in ("change", "command") and verdict.decision != "deny":\n',
        "            if False:\n",
        GUARD_TESTS,
    ),
    Mutant(
        "guard: without a configuration everything runs",
        GUARD,
        '        if kind == "read":\n            home = Path.home()\n',
        "        if True:\n            home = Path.home()\n",
        GUARD_TESTS,
    ),
    Mutant(
        "guard: an unexpected error lets the call through",
        GUARD,
        '        code, out, err = 2, "", PREFIX + f"failed unexpectedly',
        '        code, out, err = 0, "", PREFIX + f"failed unexpectedly',
        GUARD_TESTS,
    ),
    Mutant(
        "guard: a malformed event lets the call through",
        GUARD,
        '        return 2, "", PREFIX + "the hook event is not valid JSON; refusing."',
        '        return 0, "", PREFIX + "the hook event is not valid JSON; refusing."',
        GUARD_TESTS,
    ),
    Mutant(
        "guard: a refusal exits 0",
        GUARD,
        '        return 2, "", verdict.reason\n',
        '        return 0, "", verdict.reason\n',
        GUARD_TESTS,
    ),
    Mutant(
        "guard: ask becomes allow",
        GUARD,
        '                "permissionDecision": "ask",\n',
        '                "permissionDecision": "allow",\n',
        GUARD_TESTS,
    ),
    Mutant(
        "guard: an unknown file tool is not checked",
        GUARD,
        '    if not tool.startswith("mcp__") and ("Edit" in tool or "Write" in tool):\n',
        "    if False:\n",
        GUARD_TESTS,
    ),
    Mutant(
        "guard: the weakest answer wins",
        GUARD,
        "        if order[verdict.decision] > order[best.decision]:\n",
        "        if order[verdict.decision] < order[best.decision]:\n",
        GUARD_TESTS,
    ),
    Mutant(
        "guard: --token values are logged",
        GUARD,
        "    text = _SECRET_FLAG.sub(lambda m: m.group(1) + REDACTED, text)\n",
        "",
        GUARD_TESTS,
    ),
    Mutant(
        "guard hook: started without -I",
        CLIENTS,
        '        "args": ["-I", "-m", GUARD_MODULE, "--config", str(config_path)],\n',
        '        "args": ["-m", GUARD_MODULE, "--config", str(config_path)],\n',
        GUARD_SETUP_TESTS,
    ),
    Mutant(
        "guard hook: fails open",
        CLIENTS,
        '[{**handler, "onFailure": "block"}]',
        "[handler]",
        GUARD_SETUP_TESTS,
    ),
    Mutant(
        "guard hook: a settings file changed meanwhile is overwritten",
        CLIENTS,
        '    if current != plan.before:\n        raise ClientConfigError(f"{plan.path} changed since the plan was made; run it again")',
        '    if False:\n        raise ClientConfigError(f"{plan.path} changed since the plan was made; run it again")',
        GUARD_SETUP_TESTS,
    ),
    Mutant(
        "guard hook: other hooks are dropped",
        CLIENTS,
        '            if others:\n                kept.append({**group, "hooks": others})\n            elif',
        '            if False:\n                kept.append({**group, "hooks": others})\n            elif',
        GUARD_SETUP_TESTS,
    ),
    # The cloud review of 2026-11-10.
    Mutant(
        "review: the temporary name comes from the file's name",
        WORKSPACE,
        '            temporary = f".uat-edit-{secrets.token_hex(8)}.tmp"\n',
        '            temporary = f".{name}.uat-{secrets.token_hex(8)}.tmp"\n',
        REVIEW_TESTS,
    ),
    Mutant(
        "review: an edit drops the file's permissions",
        WORKSPACE,
        "                _copy_mode(parent, temporary, stat.S_IMODE(st.st_mode))\n",
        "",
        REVIEW_TESTS,
    ),
    Mutant(
        "review: an in-place change during an edit is overwritten",
        WORKSPACE,
        "                    or current.st_size != st.st_size\n                    or current.st_mtime_ns != st.st_mtime_ns\n",
        "",
        REVIEW_TESTS,
    ),
    Mutant(
        "review: a directory's contents are not checked before a move",
        WORKSPACE,
        "                if is_directory:\n                    _refuse_contents(\n",
        "                if False:\n                    _refuse_contents(\n",
        REVIEW_TESTS,
    ),
    Mutant(
        "review: a huge directory is moved unchecked",
        WORKSPACE,
        "            if checked > MAX_MOVE_CHECKED_ENTRIES:\n",
        "            if False:\n",
        REVIEW_TESTS,
    ),
    Mutant(
        "review: a case-only rename is refused",
        WORKSPACE,
        "                        same_as=st if _case_only(source_parts, destination_parts) else None,\n",
        "                        same_as=None,\n",
        REVIEW_TESTS,
    ),
    Mutant(
        "review: the same path counts as inside itself",
        WORKSPACE,
        "    if len(candidate) <= len(container):\n        return False\n",
        "    if len(candidate) < len(container):\n        return False\n",
        REVIEW_TESTS,
    ),
    # Step 4: the Docker sandbox.
    Mutant(
        "sandbox: the network is on",
        SANDBOX,
        '        "--network", "bridge" if limits.network else "none",\n',
        '        "--network", "bridge",\n',
        SANDBOX_TESTS,
    ),
    Mutant(
        "sandbox: capabilities are kept",
        SANDBOX,
        '        "--cap-drop", "ALL",\n',
        "",
        SANDBOX_TESTS,
    ),
    Mutant(
        "sandbox: privilege escalation is allowed",
        SANDBOX,
        '        "--security-opt", "no-new-privileges",\n',
        "",
        SANDBOX_TESTS,
    ),
    Mutant(
        "sandbox: the workspace is writable",
        SANDBOX,
        '    if not limits.writable:\n        mount += ",readonly"\n',
        "",
        SANDBOX_TESTS,
    ),
    Mutant(
        "sandbox: images are pulled during a run",
        SANDBOX,
        '        "--pull", "never",\n',
        "",
        SANDBOX_TESTS,
    ),
    Mutant(
        "sandbox: the container runs as root",
        SANDBOX,
        '        "--user", CONTAINER_USER,\n',
        "",
        SANDBOX_TESTS,
    ),
    Mutant(
        "sandbox: no process limit",
        SANDBOX,
        '        "--pids-limit", str(PIDS_LIMIT),\n',
        "",
        SANDBOX_TESTS,
    ),
    Mutant(
        "sandbox: a changed docker program runs",
        SANDBOX,
        "    if fingerprint(docker) != expected_sha256.lower():\n",
        "    if False:\n",
        SANDBOX_TESTS,
    ),
    Mutant(
        "sandbox: a slow command is not killed",
        SANDBOX,
        "        kill(docker, container)\n",
        "",
        SANDBOX_TESTS,
    ),
    Mutant(
        "sandbox: server settings reach docker",
        SANDBOX,
        "    environment = {k: v for k, v in os.environ.items() if not k.startswith(ENV_PREFIX)}\n",
        "    environment = dict(os.environ)\n",
        SANDBOX_TESTS,
    ),
    Mutant(
        "sandbox: secrets in commands are audited",
        SANDBOX,
        '                "command": redact(a.command),\n',
        '                "command": a.command,\n',
        SANDBOX_TESTS,
    ),
    Mutant(
        "sandbox: output control characters are passed on",
        SANDBOX,
        "            stdout=escape_text(done.stdout)[0],\n",
        "            stdout=done.stdout,\n",
        SANDBOX_TESTS,
    ),
    Mutant(
        "sandbox: output is not capped",
        SANDBOX,
        '    return data[:limit].decode("utf-8", "replace"), len(data) > limit\n',
        '    return data.decode("utf-8", "replace"), False\n',
        SANDBOX_TESTS,
    ),
    # Saving screenshots.
    Mutant(
        "screenshots: a screen approval also allows saving files",
        DESKTOP,
        '        capability="screenshot-files",\n',
        '        capability="screen",\n',
        ("tests/test_save_screenshot.py",),
    ),
    Mutant(
        "screenshots: the gate gives saving no policy of its own",
        GATE,
        '            "screenshot-files": self._service.screen.approval,\n',
        "",
        ("tests/test_save_screenshot.py",),
    ),
    Mutant(
        "screenshots: saved at one pixel per point on a Retina display",
        DESKTOP,
        "self._backend.capture_native(region, MAX_SAVED_WIDTH)",
        "self._backend.capture(region, region.width, region.height)",
        ("tests/test_save_screenshot.py",),
    ),
    # Step 3: launching, reading, waiting.
    Mutant(
        "launch: unlisted programs are launched",
        DESKTOP,
        "        if program not in listed:\n",
        "        if False:\n",
        READING_TESTS,
    ),
    Mutant(
        "launch: a stop does not stop a launch",
        DESKTOP,
        '        self.refuse_if_stopped(tool="launch_app")\n        try:\n            path = launch.resolve',
        "        try:\n            path = launch.resolve",
        READING_TESTS,
    ),
    Mutant(
        "launch: a launch can be covered by a session approval",
        DESKTOP,
        '        operation="launch",\n        always_ask=True,\n',
        '        operation="launch",\n        always_ask=False,\n',
        READING_TESTS,
    ),
    Mutant(
        "reading: a password field reported late is read",
        DESKTOP,
        '        if live.password:\n            raise ToolCallError("password fields are never read")\n',
        "",
        READING_TESTS,
    ),
    Mutant(
        "reading: an element of another program is read",
        DESKTOP,
        "        if live is None or live.process_id != window.pid:\n",
        "        if live is None:\n",
        READING_TESTS,
    ),
    Mutant(
        "reading: a replaced window is read",
        DESKTOP,
        "        if window is None or window.pid != inspection.pid:\n",
        "        if window is None:\n",
        READING_TESTS,
    ),
    Mutant(
        "reading: control characters in text are passed on",
        DESKTOP,
        "        safe, _escaped = escape_text(text)\n",
        "        safe = text\n",
        READING_TESTS,
    ),
    Mutant(
        "reading: control characters in tables are passed on",
        DESKTOP,
        "            rows=[[escape_line(cell)[:500] for cell in row] for row in data.rows],\n",
        "            rows=[list(row) for row in data.rows],\n",
        READING_TESTS,
    ),
    Mutant(
        "inspect: the control type filter is ignored",
        DESKTOP,
        "            and (not kind or kind == element.control_type.casefold())\n",
        "            and True\n",
        READING_TESTS,
    ),
    # Step 2: input grants, the banner, and the stop hotkey.
    Mutant(
        "grants: the grant request can be covered by a session approval",
        GATE,
        "        if spec.risk is ToolRisk.EXECUTE or spec.always_ask:\n",
        "        if spec.risk is ToolRisk.EXECUTE:\n",
        GRANT_TESTS,
    ),
    Mutant(
        "grants: grants never expire",
        GRANTS,
        "                if grant.expires > now and grant.issued > revoked_at\n",
        "                if grant.issued > revoked_at\n",
        GRANT_TESTS,
    ),
    Mutant(
        "grants: revocation is ignored",
        GRANTS,
        "                if grant.expires > now and grant.issued > revoked_at\n",
        "                if grant.expires > now\n",
        GRANT_TESTS,
    ),
    Mutant(
        "grants: an unreadable revocation counts as none",
        GRANTS,
        '        except ValueError:\n            return float("inf")\n',
        '        except ValueError:\n            return float("-inf")\n',
        GRANT_TESTS,
    ),
    Mutant(
        "grants: any tool is covered",
        GRANTS,
        "        if tool not in GRANT_TOOLS or not program:\n",
        "        if not program:\n",
        GRANT_TESTS,
    ),
    Mutant(
        "grants: any program is covered",
        GRANTS,
        "            if program in grant.programs:\n",
        "            if True:\n",
        GRANT_TESTS,
    ),
    Mutant(
        "grants: protected windows are covered",
        DESKTOP,
        "        if window is None or self.refusal(window) is not None:\n            return None\n        if self.stop",
        "        if window is None:\n            return None\n        if self.stop",
        GRANT_TESTS,
    ),
    Mutant(
        "grants: a stop does not suspend grants",
        DESKTOP,
        "        if self.stop.reason() is not None:\n            return None\n        grant = self.grants.covering",
        "        grant = self.grants.covering",
        GRANT_TESTS,
    ),
    Mutant(
        "grants: programs outside the allowed list are granted",
        DESKTOP,
        "        outside = [p for p in programs if p not in allowed or p in PROTECTED_PROCESSES]\n",
        "        outside = [p for p in programs if p in PROTECTED_PROCESSES]\n",
        GRANT_TESTS,
    ),
    Mutant(
        "grants: protected programs are granted",
        DESKTOP,
        "        outside = [p for p in programs if p not in allowed or p in PROTECTED_PROCESSES]\n",
        "        outside = [p for p in programs if p not in allowed]\n",
        GRANT_TESTS,
    ),
    Mutant(
        "grants: the time limit is ignored",
        DESKTOP,
        "        if arguments.minutes > settings.max_grant_minutes:\n",
        "        if False:\n",
        GRANT_TESTS,
    ),
    Mutant(
        "grants: a halt leaves grants running",
        DESKTOP,
        "        self.stop.trigger(reason)\n        self.grants.revoke_all()\n",
        "        self.stop.trigger(reason)\n",
        GRANT_TESTS,
    ),
    Mutant(
        "grants: the banner shows without a grant",
        DESKTOP,
        "        if not grants or self.stop.reason() is not None:\n",
        "        if self.stop.reason() is not None:\n",
        GRANT_TESTS,
    ),
    Mutant(
        "grants: input stop from the CLI leaves grants running",
        CLI,
        "        # Stopping ends every grant; resuming does not bring one back.\n        revoke_all(revoked_file(path.parent))\n",
        "        # Stopping ends every grant; resuming does not bring one back.\n        pass\n",
        GRANT_TESTS,
    ),
    # Phase 1 (H2): GUI automation through Claude Code's own Bash.
    Mutant(
        "gui guard: GUI automation passes when commands are left to Claude",
        "guard.py",
        '        if gui.gui:\n            return _ask("this command controls the Mac directly."',
        '        if False:\n            return _ask("this command controls the Mac directly."',
        ("tests/test_gui_commands.py", "tests/test_guard.py"),
    ),
    Mutant(
        "gui guard: a command it cannot analyse passes",
        "guard.py",
        "        if gui.uncertain:\n",
        "        if False:\n",
        ("tests/test_gui_commands.py", "tests/test_guard.py"),
    ),
    Mutant(
        "gui guard: a failing analysis counts as clean",
        "guard.py",
        '            gui = gui_commands.Scan(uncertain=[f"analysing it failed ({type(exc).__name__})"])\n',
        "            gui = gui_commands.Scan()\n",
        ("tests/test_gui_commands.py", "tests/test_guard.py"),
    ),
    Mutant(
        "gui scan: the text is not searched",
        "gui_commands.py",
        "    _scan_text(command, found)\n    if powershell:\n",
        "    if powershell:\n",
        ("tests/test_gui_commands.py", "tests/test_guard.py"),
    ),
    Mutant(
        "gui scan: quotes and backslashes hide a program",
        "gui_commands.py",
        '    for char in "\'\\"\\\\":\n',
        '    for char in "":\n',
        ("tests/test_gui_commands.py", "tests/test_guard.py"),
    ),
    Mutant(
        "gui scan: case hides a program",
        "gui_commands.py",
        "    return text.casefold()\n",
        "    return text\n",
        ("tests/test_gui_commands.py", "tests/test_guard.py"),
    ),
    Mutant(
        "gui scan: wrappers are not unwrapped",
        "gui_commands.py",
        "            words = _unwrap(name, words[1:])\n            continue\n",
        "            return\n",
        ("tests/test_gui_commands.py", "tests/test_guard.py"),
    ),
    Mutant(
        "gui scan: sh -c is not read",
        "gui_commands.py",
        "                _scan_shell(args[index + 1], cwd, found, depth=depth + 1)\n",
        "                pass\n",
        ("tests/test_gui_commands.py", "tests/test_guard.py"),
    ),
    Mutant(
        "gui scan: eval is not read",
        "gui_commands.py",
        '            _scan_shell(" ".join(words[1:]), cwd, found, depth=depth + 1)\n',
        "            pass\n",
        ("tests/test_gui_commands.py", "tests/test_guard.py"),
    ),
    Mutant(
        "gui scan: substitutions are ignored",
        "gui_commands.py",
        '            if char == "`" or (pair == "$(" and text[index : index + 3] != "$(("):\n',
        "            if False:\n",
        ("tests/test_gui_commands.py", "tests/test_guard.py"),
    ),
    Mutant(
        "gui scan: substitutions in here-documents are ignored",
        "gui_commands.py",
        "            if not quote:\n",
        "            if False:\n",
        ("tests/test_gui_commands.py", "tests/test_guard.py"),
    ),
    Mutant(
        "gui scan: code from a pipe counts as clean",
        "gui_commands.py",
        '    found.add_uncertain("a shell or interpreter reads code from a pipe or the terminal")\n',
        "    return\n",
        ("tests/test_gui_commands.py", "tests/test_guard.py"),
    ),
    Mutant(
        "gui scan: a program chosen at run time counts as clean",
        "gui_commands.py",
        '        if any(char in word for char in "$`*?["):\n',
        "        if False:\n",
        ("tests/test_gui_commands.py", "tests/test_guard.py"),
    ),
    Mutant(
        "gui scan: scripts are not read",
        "gui_commands.py",
        '    _scan_text(head.decode("utf-8", "replace"), found)\n',
        "    pass\n",
        ("tests/test_gui_commands.py", "tests/test_guard.py"),
    ),
    Mutant(
        "gui scan: an unreadable script counts as clean",
        "gui_commands.py",
        '        found.add_uncertain(f"the script {raw!r} cannot be read")\n',
        "        pass\n",
        ("tests/test_gui_commands.py", "tests/test_guard.py"),
    ),
    Mutant(
        "gui scan: an unparsable command counts as clean",
        "gui_commands.py",
        '        found.add_uncertain("the command cannot be parsed (unbalanced quotes)")\n',
        "        pass\n",
        ("tests/test_gui_commands.py", "tests/test_guard.py"),
    ),
    Mutant(
        "gui scan: PowerShell counts as parsed",
        "gui_commands.py",
        '        found.add_uncertain("PowerShell commands are not parsed")\n',
        "        pass\n",
        ("tests/test_gui_commands.py", "tests/test_guard.py"),
    ),
    Mutant(
        "gui scan: screencapture is not a GUI program",
        "gui_commands.py",
        '    "screencapture": "screencapture takes screenshots",\n',
        "",
        ("tests/test_gui_commands.py", "tests/test_guard.py"),
    ),
    Mutant(
        "gui scan: open is not a GUI program",
        "gui_commands.py",
        '    "open": "open opens apps, documents, and web pages",\n',
        "",
        ("tests/test_gui_commands.py", "tests/test_guard.py"),
    ),
    Mutant(
        "gui scan: GUI APIs are not searched",
        "gui_commands.py",
        "    for api in GUI_APIS:\n        if api in flat:\n",
        "    for api in GUI_APIS:\n        if False:\n",
        ("tests/test_gui_commands.py", "tests/test_guard.py"),
    ),
    # Phase 1 (H1): sensitive apps.
    Mutant(
        "sensitive: a grant covers commits in a sensitive app",
        "desktop/tools.py",
        "        if self.is_sensitive(window.process_name) and (\n            arguments is None or",
        "        if False and (\n            arguments is None or",
        ("tests/test_sensitive_apps.py",),
    ),
    Mutant(
        "sensitive: a grant covers a sensitive app when the call is unknown",
        "desktop/tools.py",
        "            arguments is None or consequential(tool, _input_facts(tool, arguments))\n",
        "            arguments is not None and consequential(tool, _input_facts(tool, arguments))\n",
        ("tests/test_sensitive_apps.py",),
    ),
    Mutant(
        "sensitive: long grants for sensitive apps are allowed",
        "desktop/tools.py",
        "        if sensitive and arguments.minutes > SENSITIVE_GRANT_MINUTES:\n",
        "        if False:\n",
        ("tests/test_sensitive_apps.py",),
    ),
    Mutant(
        "sensitive: an unknown window counts as not sensitive",
        "desktop/tools.py",
        "        if window is None:\n            return True\n        return self.is_sensitive(",
        "        if window is None:\n            return False\n        return self.is_sensitive(",
        ("tests/test_sensitive_apps.py",),
    ),
    Mutant(
        "sensitive: the session check is not wired to input tools",
        "desktop/tools.py",
        "            ask_each_time=lambda a: desktop.needs_own_approval(name, a),\n",
        "            ask_each_time=None,\n",
        ("tests/test_sensitive_apps.py",),
    ),
    Mutant(
        "sensitive: a session approval covers commits",
        "gate.py",
        '        if policy == "once_per_session" and self._ask_each_time(spec, validated):\n',
        "        if False:\n",
        ("tests/test_sensitive_apps.py",),
    ),
    Mutant(
        "sensitive: a failing session check counts as covered",
        "gate.py",
        "            logger.exception(\"checking whether '%s' must be asked failed; asking\", spec.name)\n            return True\n",
        "            logger.exception(\"checking whether '%s' must be asked failed; asking\", spec.name)\n            return False\n",
        ("tests/test_sensitive_apps.py",),
    ),
    Mutant(
        "sensitive: Enter in typed text is covered",
        "desktop/sensitive.py",
        '        return not isinstance(text, str) or "\\n" in text or "\\r" in text\n',
        "        return not isinstance(text, str)\n",
        ("tests/test_sensitive_apps.py",),
    ),
    Mutant(
        "sensitive: Enter and Space are covered keys",
        "desktop/sensitive.py",
        '        "tab", "shift", "up",',
        '        "enter", "space", "cmd", "tab", "shift", "up",',
        ("tests/test_sensitive_apps.py",),
    ),
    Mutant(
        "sensitive: pressing any control by name is covered",
        "desktop/sensitive.py",
        '        return facts.get("action") != "focus"\n',
        "        return False\n",
        ("tests/test_sensitive_apps.py",),
    ),
    Mutant(
        "sensitive: clicks and unknown tools are covered",
        "desktop/sensitive.py",
        "    return True  # click, and any tool this version does not know\n",
        "    return False\n",
        ("tests/test_sensitive_apps.py",),
    ),
    Mutant(
        "sensitive: Chrome is not sensitive",
        "desktop/sensitive.py",
        '    "com.google.chrome",  # Chrome, its channels, and its web-app shims (Gmail, ...)\n',
        "",
        ("tests/test_sensitive_apps.py",),
    ),
    Mutant(
        "sensitive: mail is not sensitive",
        "desktop/sensitive.py",
        '        "com.apple.mail", ',
        "        ",
        ("tests/test_sensitive_apps.py",),
    ),
    Mutant(
        "sensitive: the user's sensitive apps are ignored",
        "desktop/sensitive.py",
        "    return name in {item.strip().casefold() for item in extra}\n",
        "    return False\n",
        ("tests/test_sensitive_apps.py",),
    ),
    Mutant(
        "sensitive: KeePassXC is not protected",
        "desktop/tools.py",
        '"org.keepassxc.keepassxc", ',
        "",
        ("tests/test_sensitive_apps.py",),
    ),
    # Phase 2.1: stop audit, grants checked first, plugin configuration.
    Mutant(
        "stop audit: the hotkey stop is not recorded",
        "desktop/tools.py",
        '        self._audit.try_record("input_stopped", {"by": by, "reason": reason})\n',
        "",
        ("tests/test_stop_audit.py",),
    ),
    Mutant(
        "stop audit: an observed stop is not recorded",
        "desktop/tools.py",
        '        if first:\n            self._audit.try_record("input_stop_observed"',
        '        if False:\n            self._audit.try_record("input_stop_observed"',
        ("tests/test_stop_audit.py",),
    ),
    Mutant(
        "stop audit: a refusal while stopped is not recorded",
        "desktop/tools.py",
        '            "input_refused", {"reason": reason, "tool": tool, "window_id": window_id}\n',
        '            "input_refused_not", {"reason": reason, "tool": tool, "window_id": window_id}\n',
        ("tests/test_stop_audit.py",),
    ),
    Mutant(
        "stop audit: every refusal counts as a new stop",
        "desktop/tools.py",
        "            first = identity not in self._observed_stops\n",
        "            first = True\n",
        ("tests/test_stop_audit.py",),
    ),
    Mutant(
        "stop audit: the hotkey's own stop is reported as observed",
        "desktop/tools.py",
        '            with self._lock:\n                self._observed_stops.add(identity)\n        self._audit.try_record("input_stopped"',
        '            pass\n        self._audit.try_record("input_stopped"',
        ("tests/test_stop_audit.py",),
    ),
    Mutant(
        "stop audit: a missing hotkey refusal is not recorded",
        "desktop/tools.py",
        '                {"reason": "the stop hotkey is not active", "tool": tool, "window_id": window_id},\n',
        '                {"reason": "not recorded", "tool": tool, "window_id": window_id},\n',
        ("tests/test_stop_audit.py",),
    ),
    Mutant(
        "stop audit: input actions are asked for while stopped",
        "desktop/tools.py",
        "            desktop.refuse_if_stopped(arguments.window_id, tool=name)\n",
        "",
        ("tests/test_stop_audit.py",),
    ),
    Mutant(
        "stop audit: resume proceeds without its record",
        "cli.py",
        "        return 1\n    stop.path.unlink(missing_ok=True)\n",
        "        pass\n    stop.path.unlink(missing_ok=True)\n",
        ("tests/test_stop_audit.py",),
    ),
    Mutant(
        "stop audit: threads share one temporary stop file",
        "desktop/stop.py",
        '                f".{self._path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"\n',
        '                f".{self._path.name}.{os.getpid()}.tmp"\n',
        ("tests/test_stop_audit.py",),
    ),
    Mutant(
        "grant check: limits are checked only after approval",
        "desktop/tools.py",
        "        programs, sensitive = desktop.check_grant(arguments)\n",
        "        programs = sorted({p.strip().casefold() for p in arguments.programs})\n        sensitive = [p for p in programs if desktop.is_sensitive(p)]\n",
        ("tests/test_stop_audit.py",),
    ),
    Mutant(
        "grant check: a policy that cannot be evaluated allows the grant",
        "desktop/tools.py",
        '            raise ToolCallError(\n                f"not granted: the grant policy could not be checked',
        '            return [], []\n            raise ToolCallError(\n                f"not granted: the grant policy could not be checked',
        ("tests/test_stop_audit.py",),
    ),
    Mutant(
        "grant check: a stop is not checked for a grant",
        "desktop/tools.py",
        '        self.refuse_if_stopped(tool="request_input_grant")\n',
        "",
        ("tests/test_stop_audit.py",),
    ),
    Mutant(
        "plugin guard: plugin configuration is not checked",
        "guard.py",
        "        plugin = plugin_configuration(parts, on_disk)\n        if plugin is not None:\n",
        "        plugin = plugin_configuration(parts, on_disk)\n        if False:\n",
        ("tests/test_guard.py",),
    ),
    Mutant(
        "plugin guard: a refusal becomes a question",
        "guard.py",
        '            if decision == "deny":\n                return _deny(',
        "            if False:\n                return _deny(",
        ("tests/test_guard.py",),
    ),
    Mutant(
        "plugin guard: manifests are not protected",
        "guard.py",
        "    if folder == PLUGIN_MANIFEST_FOLDER and name in PLUGIN_MANIFESTS:\n",
        "    if False:\n",
        ("tests/test_guard.py",),
    ),
    Mutant(
        "plugin guard: plugin hooks are only asked",
        "guard.py",
        '        if _is_plugin_folder(root):\n            return "deny"',
        '        if False:\n            return "deny"',
        ("tests/test_guard.py",),
    ),
    Mutant(
        "plugin guard: plugin MCP servers are not protected",
        "guard.py",
        '    if name == ".mcp.json" and _is_plugin_folder(',
        "    if False and _is_plugin_folder(",
        ("tests/test_guard.py",),
    ),
    Mutant(
        "plugin guard: a plugin needs a manifest to be recognized",
        "guard.py",
        '        or os.path.isdir(os.path.join(root, "skills"))\n',
        "",
        ("tests/test_guard.py",),
    ),
    Mutant(
        "plugin guard: commands naming hooks.json pass",
        "guard.py",
        '    ".claude-plugin",\n    "hooks.json",\n',
        '    ".claude-plugin",\n',
        ("tests/test_guard.py",),
    ),
    # Stage 4: the emergency stop and controls by name.
    Mutant(
        "stop: a latched stop is ignored",
        DESKTOP,
        "        reason = self.stop.reason()\n        if reason is None:\n            return\n",
        "        reason = None\n        if reason is None:\n            return\n",
        CONTROL_TESTS,
    ),
    Mutant(
        "stop: input runs without a working hotkey",
        DESKTOP,
        "        if not self._backend.stop_hotkey_ready():\n",
        "        if False:\n",
        CONTROL_TESTS,
    ),
    Mutant(
        "stop: typing ignores a stop pressed while it types",
        DESKTOP,
        "                if self.stop.reason() is not None:\n                    why.append(",
        "                if False:\n                    why.append(",
        CONTROL_TESTS,
    ),
    Mutant(
        "banner: the hotkey counts as held before the helper says so",
        "desktop/banner.py",
        "        return self._held.wait(timeout)\n",
        "        return True\n",
        ("tests/test_banner_ax.py",),
    ),
    Mutant(
        "banner: a helper that has gone still counts as holding the hotkey",
        "desktop/banner.py",
        "            # The helper has gone, and the hotkey with it: input is refused from now on.\n            self._held.clear()\n",
        "            # The helper has gone, and the hotkey with it: input is refused from now on.\n",
        ("tests/test_banner_ax.py",),
    ),
    Mutant(
        "stop: targets skip the stop check",
        DESKTOP,
        "        self.check_stop(window_id, tool=tool)\n",
        "",
        CONTROL_TESTS,
    ),
    Mutant(
        "stop: the stop is not shared between processes",
        STOP,
        "                os.replace(temporary, self._path)\n                return\n",
        "",
        CONTROL_TESTS,
    ),
    Mutant(
        "controls: a password field's text is shown",
        DESKTOP,
        "                    if element.password or element.value is None\n",
        "                    if element.value is None\n",
        CONTROL_TESTS,
    ),
    Mutant(
        "controls: a password field can be set",
        DESKTOP,
        '            if action == "set_value" and live.password:\n',
        "            if False:\n",
        CONTROL_TESTS,
    ),
    Mutant(
        "controls: an element of another program is used",
        DESKTOP,
        "            if live.process_id != window.pid:\n",
        "            if False:\n",
        CONTROL_TESTS,
    ),
    Mutant(
        "controls: a disabled element is used",
        DESKTOP,
        "            if not live.enabled:\n",
        "            if False:\n",
        CONTROL_TESTS,
    ),
    Mutant(
        "controls: unsupported actions are attempted",
        DESKTOP,
        "            if action not in live.actions:\n",
        "            if False:\n",
        CONTROL_TESTS,
    ),
    Mutant(
        "controls: a vanished element is used",
        DESKTOP,
        "            if live is None:\n                raise InputRefused(",
        "            if False:\n                raise InputRefused(",
        CONTROL_TESTS,
    ),
    Mutant(
        "controls: an inspection is used for another window",
        DESKTOP,
        "        if inspection.window_id != window_id:\n",
        "        if False:\n",
        CONTROL_TESTS,
    ),
    Mutant(
        "controls: inspections never expire",
        DESKTOP,
        "        if self._clock() - inspection.taken > INSPECTION_TTL_SECONDS:\n",
        "        if False:\n",
        CONTROL_TESTS,
    ),
    Mutant(
        "controls: a replaced window is used",
        DESKTOP,
        "            if window.pid != pid:\n",
        "            if False:\n",
        CONTROL_TESTS,
    ),
    Mutant(
        "controls: the new text is audited",
        DESKTOP,
        '                    "characters": len(a.value),\n',
        '                    "value": a.value,\n',
        CONTROL_TESTS,
    ),
    # macOS.
    Mutant(
        "the real path fails open",
        WORKSPACE,
        "        raise WorkspaceError(\n"
        '            "cannot verify the location of an open file or directory; refusing access"\n'
        "        ) from None\n",
        '        return ""\n',
    ),
    Mutant(
        "moves overwrite",
        WORKSPACE,
        "_RENAME_EXCL = 0x00000004\n",
        "_RENAME_EXCL = 0\n",
        FILE_ACTION_TESTS,
        also=(
            (
                "                    self._require_new(\n"
                "                        destination_parent,\n"
                "                        destination_parts[-1],\n"
                "                        destination,\n"
                "                        same_as=st if _case_only(source_parts, destination_parts) else None,\n"
                "                    )\n",
                "",
            ),
        ),
    ),
    Mutant(
        "protected paths compare by case",
        "trusted.py",
        '    return unicodedata.normalize("NFD", text).casefold()\n',
        "    return text\n",
        ("tests/test_guard.py", "tests/test_self_modification.py", "tests/test_macos.py"),
    ),
    Mutant(
        "protected paths ignore Unicode normalization differences only by case",
        "trusted.py",
        '    return unicodedata.normalize("NFD", text).casefold()\n',
        "    return text.casefold()\n",
        ("tests/test_guard.py", "tests/test_macos.py"),
    ),
    Mutant(
        "children outlive the command",
        TERMINAL,
        "        os.killpg(process.pid, signal.SIGKILL)\n    descendants.kill()\n",
        "        pass\n",
        TERMINAL_TESTS,
    ),
    Mutant(
        "a descendant that leaves the group survives",
        TERMINAL,
        "        os.killpg(process.pid, signal.SIGKILL)\n    descendants.kill()\n",
        "        os.killpg(process.pid, signal.SIGKILL)\n",
        TERMINAL_TESTS,
    ),
    Mutant(
        "a reused process id is killed",
        TERMINAL,
        "            if _start_time(pid) == started:\n",
        "            if True:\n",
        ("tests/test_macos.py",),
    ),
    Mutant(
        "a script's shell interpreter is allowed",
        TERMINAL,
        "        _refuse_blocked({_program_name(Path(interpreter))})\n",
        "        pass\n",
        TERMINAL_TESTS,
    ),
    Mutant(
        "any file is accepted as a program",
        TERMINAL,
        '    if not head.startswith(b"#!"):\n',
        "    if False:\n",
        TERMINAL_TESTS,
    ),
    Mutant(
        "a symlinked program is named after its target",
        TERMINAL,
        "    name = _program_name(found)\n",
        "    name = _program_name(real)\n",
        TERMINAL_TESTS,
    ),
    Mutant(
        "the default button approves",
        APPROVAL,
        "    if response == _ALTERNATE_RESPONSE:\n",
        "    if response in (_ALTERNATE_RESPONSE, _DEFAULT_RESPONSE):\n",
        ("tests/test_macos.py",),
    ),
    Mutant(
        "a late answer after withdrawal approves",
        APPROVAL,
        "    if received != 0 or closed:\n",
        "    if received != 0:\n",
        ("tests/test_macos.py",),
    ),
    Mutant(
        "a released dialog can still be cancelled",
        APPROVAL,
        "        with self._lock:\n            self._cancel = None\n",
        "        pass\n",
        ("tests/test_macos.py",),
    ),
    Mutant(
        "launch: dangerous apps are launched",
        LAUNCH,
        "    if bundle_id in REFUSED_BUNDLES:\n",
        "    if False:\n",
        DESKTOP_READING_TESTS,
    ),
    Mutant(
        "launch: any name is accepted",
        LAUNCH,
        "    if len(bundle_id) > 255 or not _BUNDLE.fullmatch(bundle_id):\n",
        "    if False:\n",
        DESKTOP_READING_TESTS,
    ),
    Mutant(
        "launch: apps outside the trusted folders are launched",
        LAUNCH,
        "        if not _within(candidate, roots):\n",
        "        if False:\n",
        DESKTOP_READING_TESTS,
    ),
    Mutant(
        "launch: an unsigned app is launched",
        LAUNCH,
        "        if not signature_trusted(candidate):\n",
        "        if False:\n",
        DESKTOP_READING_TESTS,
    ),
    Mutant(
        "launch: an app with another identifier is launched",
        LAUNCH,
        "        if bundle_identifier(candidate) != bundle_id:\n",
        "        if False:\n",
        DESKTOP_READING_TESTS,
    ),
    Mutant(
        "protected app families receive input",
        DESKTOP,
        "        if process in PROTECTED_PROCESSES or process.startswith(PROTECTED_PREFIXES):\n",
        "        if process in PROTECTED_PROCESSES:\n",
        DESKTOP_TESTS,
    ),
    Mutant(
        "menus, the Dock, and overlays receive input",
        DESKTOP,
        '        if window.class_name != "normal":\n',
        "        if False:\n",
        DESKTOP_TESTS,
    ),
    Mutant(
        "Spotlight can be opened",
        DESKTOP,
        '    frozenset({"cmd", "space"}),  # Spotlight: opens any app\n',
        "",
        DESKTOP_TESTS,
    ),
    Mutant(
        "Fn and Globe are allowed",
        DESKTOP,
        '_REFUSED_KEYS = frozenset({"fn", "globe"})\n',
        "_REFUSED_KEYS: frozenset[str] = frozenset()\n",
        DESKTOP_TESTS,
    ),
    Mutant(
        "banner: the stop hotkey is ignored",
        "desktop/banner.py",
        "                        self._on_hotkey()\n",
        "                        pass\n",
        ("tests/test_banner_ax.py",),
    ),
    Mutant(
        "banner: any line mentioning the hotkey counts",
        "desktop/banner.py",
        "                if message == HOTKEY_MESSAGE:\n",
        "                if HOTKEY_MESSAGE in line:\n",
        ("tests/test_banner_ax.py",),
    ),
    Mutant(
        "foreground: AppKit's cached front app is trusted",
        "desktop/macos.py",
        "        pid = frontmost_pid()\n",
        "        pid = int(AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()"
        ".processIdentifier())\n",
        ("tests/test_macos.py",),
    ),
    Mutant(
        "foreground: the topmost window counts, not the focused one",
        "desktop/macos.py",
        "        focused = _focused_window_frame(pid)\n",
        "        focused = None\n",
        ("tests/test_macos.py",),
    ),
    Mutant(
        "permissions: the helper inside an app is named instead of the app",
        "desktop/macos.py",
        '    marker = executable.find(".app/")\n',
        '    marker = executable.rfind(".app/")\n',
        ("tests/test_macos.py",),
    ),
    Mutant(
        "permissions: macOS is asked again on every call",
        "desktop/macos.py",
        "        _asked.add(permission)\n",
        "        pass\n",
        ("tests/test_macos.py",),
    ),
    Mutant(
        "permissions: a missing permission is not refused",
        "desktop/macos.py",
        "    raise OSError(permission_missing(permission, host_app()))\n",
        "    return\n",
        ("tests/test_macos.py",),
    ),
    Mutant(
        "claude config: a .claude-plugin folder is not protected",
        "policy.py",
        "if CLAUDE_PLUGIN_DIRECTORY in folded or folded[-1] in _CLAUDE_SERVER_FILES:",
        "if folded[-1] in _CLAUDE_SERVER_FILES:",
        ("tests/test_claude_configuration.py",),
    ),
    Mutant(
        "claude config: MCP and LSP server lists are not protected",
        "policy.py",
        "if CLAUDE_PLUGIN_DIRECTORY in folded or folded[-1] in _CLAUDE_SERVER_FILES:",
        "if CLAUDE_PLUGIN_DIRECTORY in folded:",
        ("tests/test_claude_configuration.py",),
    ),
    Mutant(
        "claude config: hooks/hooks.json is not protected",
        "policy.py",
        'if folded[-1] == "hooks.json" and len(folded) > 1 and folded[-2] == "hooks":',
        "if False:",
        ("tests/test_claude_configuration.py",),
    ),
    Mutant(
        "claude config: every hooks.json is refused, not only hooks/hooks.json",
        "policy.py",
        'if folded[-1] == "hooks.json" and len(folded) > 1 and folded[-2] == "hooks":',
        'if folded[-1] == "hooks.json":',
        ("tests/test_claude_configuration.py",),
    ),
    Mutant(
        "claude config: everything in .claude is writable",
        "policy.py",
        "        if not rest or rest[0] in _CLAUDE_INSTRUCTION_DIRECTORIES:\n            continue\n",
        "        continue\n",
        ("tests/test_claude_configuration.py",),
    ),
    Mutant(
        "claude config: skills and agents in .claude are refused",
        "policy.py",
        "        if not rest or rest[0] in _CLAUDE_INSTRUCTION_DIRECTORIES:\n            continue\n",
        "        if not rest:\n            continue\n",
        ("tests/test_claude_configuration.py",),
    ),
    Mutant(
        "claude config: only the first .claude folder in a path is checked",
        "policy.py",
        "        if not rest or rest[0] in _CLAUDE_INSTRUCTION_DIRECTORIES:\n            continue\n",
        "        if not rest or rest[0] in _CLAUDE_INSTRUCTION_DIRECTORIES:\n            return False\n",
        ("tests/test_claude_configuration.py",),
    ),
    Mutant(
        "claude config: names are compared without case folding",
        "policy.py",
        "    folded = [_fold(part) for part in parts]\n    if not folded:",
        "    folded = list(parts)\n    if not folded:",
        ("tests/test_claude_configuration.py",),
    ),
    Mutant(
        "claude config: trailing dots and spaces are not ignored",
        "policy.py",
        "    folded = [_fold(part) for part in parts]\n    if not folded:",
        "    folded = [part.casefold() for part in parts]\n    if not folded:",
        ("tests/test_claude_configuration.py",),
    ),
    Mutant(
        "claude config: the policy never refuses configuration",
        "policy.py",
        "    if operation in _CHANGING and is_claude_configuration(parts):",
        "    if False:",
        ("tests/test_claude_configuration.py",),
    ),
    Mutant(
        "claude config: configuration cannot be read either",
        "policy.py",
        "    if operation in _CHANGING and is_claude_configuration(parts):",
        "    if is_claude_configuration(parts):",
        ("tests/test_claude_configuration.py",),
    ),
    Mutant(
        "claude config: a moved folder's contents are not checked where they arrive",
        "workspace.py",
        "                or refusal(arriving, Operation.CREATE)\n",
        "",
        ("tests/test_claude_configuration.py",),
    ),
    Mutant(
        "claude config: arrival is checked under the source name",
        "workspace.py",
        "            arriving = [*destination_parts, *inner_parts]\n",
        "            arriving = [*source_parts, *inner_parts]\n",
        ("tests/test_claude_configuration.py",),
    ),
    Mutant(
        "stop audit: input refusals lose the tool name (target)",
        "desktop/tools.py",
        "        self.check_stop(window_id, tool=tool)\n",
        "        self.check_stop(window_id)\n",
        ("tests/test_stop_audit.py",),
    ),
    Mutant(
        "stop audit: input refusals lose the tool name (actions)",
        "desktop/tools.py",
        "            window = self.target(window_id, tool=tool)\n",
        "            window = self.target(window_id)\n",
        ("tests/test_stop_audit.py",),
    ),
    Mutant(
        "stop audit: set_element_value is recorded as invoke_element",
        "desktop/tools.py",
        'tool = "set_element_value" if action == "set_value" else "invoke_element"',
        'tool = "invoke_element"',
        ("tests/test_stop_audit.py",),
    ),
    Mutant(
        "stop audit: launch_app refusals lose the tool name",
        "desktop/tools.py",
        '        self.refuse_if_stopped(tool="launch_app")\n',
        "        self.refuse_if_stopped()\n",
        ("tests/test_stop_audit.py",),
    ),
    Mutant(
        "stop audit: interrupted typing is not recorded",
        "desktop/tools.py",
        '                    "input_interrupted",\n',
        '                    "input_not_recorded",\n',
        ("tests/test_stop_audit.py",),
    ),
    Mutant(
        "stop audit: interrupted typing records what was typed",
        "desktop/tools.py",
        '                        "tool": "type_text",\n',
        '                        "tool": "type_text",\n                        "typed": arguments.text[:typed],\n',
        ("tests/test_stop_audit.py",),
    ),
    # Phase 2.4: what Claude Code runs or permits because of workspace files.
    *[
        Mutant(f"claude execution: {name}", file, old, new, ("tests/test_claude_execution.py",))
        for name, file, old, new in (
            (
                "a new definition may grant tools",
                "claude_execution.py",
                "        if after.blocks:\n",
                "        if False:\n",
            ),
            (
                "a new skill may run commands when loaded",
                "claude_execution.py",
                '        if kind != "agent" and _commands_run_when_loaded(new):\n',
                "        if False:\n",
            ),
            (
                "unclear frontmatter may change",
                "claude_execution.py",
                "        if before.text != after.text:\n",
                "        if False:\n",
            ),
            (
                "sensitive frontmatter may change",
                "claude_execution.py",
                "    elif before.blocks != after.blocks:\n",
                "    elif False:\n",
            ),
            (
                "commands run when loaded may change",
                "claude_execution.py",
                '    if kind != "agent" and _commands_run_when_loaded(old) != _commands_run_when_loaded(new):\n',
                "    if False:\n",
            ),
            (
                "flow mappings and merge keys count as clear",
                "claude_execution.py",
                "        clear = False  # a flow mapping, a merge key, or anything else\n",
                "        pass\n",
            ),
            (
                "aliases count as clear",
                "claude_execution.py",
                "        clear = False  # its value is defined elsewhere in the frontmatter\n",
                "        pass\n",
            ),
            (
                "an indented first line hides keys",
                "claude_execution.py",
                '        if (line[0] in " \\t" or line.startswith("- ")) and current_key:\n',
                '        if line[0] in " \\t" or line.startswith("- "):\n',
            ),
            (
                "only the target's own folder is scanned",
                "claude_execution.py",
                "        for depth in range(len(parts) - 1, -1, -1):\n",
                "        for depth in range(len(parts) - 1, len(parts) - 2, -1):\n",
            ),
            (
                "files a manifest names are not read",
                "claude_execution.py",
                "            for path in self._manifest_paths(parsed):\n",
                "            for path in []:\n",
            ),
            (
                "a plugin's bin and monitors are not protected",
                "claude_execution.py",
                "        if is_plugin:\n",
                "        if False:\n",
            ),
            (
                "commands are not read",
                "claude_execution.py",
                "            for text in _strings(document):\n",
                "            for text in []:\n",
            ),
            (
                "files beside a script are not protected",
                "claude_execution.py",
                "            self._protect(protected, directory, f\"a program in this folder is run by '{where}'\")\n",
                "            pass\n",
            ),
            (
                "creating a file runs no check",
                "workspace.py",
                "        self._require_runs_nothing(parts, relative)\n        _require_definition_allowed(parts, None, data, relative)\n",
                "        _require_definition_allowed(parts, None, data, relative)\n",
            ),
            (
                "a new definition is not checked",
                "workspace.py",
                "        _require_definition_allowed(parts, None, data, relative)\n",
                "",
            ),
            (
                "editing a file runs no check",
                "workspace.py",
                "            self._require_runs_nothing(parts, relative)\n            new = transform(old)\n",
                "            new = transform(old)\n",
            ),
            (
                "an edited definition is not checked",
                "workspace.py",
                "            _require_definition_allowed(parts, old, new, relative)\n",
                "",
            ),
            (
                "a move's source is not checked",
                "workspace.py",
                "        self._require_runs_nothing(source_parts, source, execution)\n",
                "",
            ),
            (
                "a move's destination is not checked",
                "workspace.py",
                "        self._require_runs_nothing(destination_parts, destination, execution)\n",
                "",
            ),
            (
                "a file moved into place is not checked",
                "workspace.py",
                "                _require_definition_allowed(destination_parts, None, moved, destination)\n",
                "",
            ),
            (
                "a moved folder's entries are not checked",
                "workspace.py",
                "    reason = execution.refusal(here) or execution.refusal(there)\n",
                "    reason = None\n",
            ),
            (
                "a moved folder's definitions are not checked",
                "workspace.py",
                "    return definition_refusal(kind, None, data)\n",
                "    return None\n",
            ),
        )
    ],
    # Phase 3A: documents, finding files by name, and desktop read-back.
    *[
        Mutant(f"documents: {name}", "documents.py", old, new, ("tests/test_documents.py",))
        for name, old, new in (
            ("a DTD is parsed", "        if _DTD.search(data):\n", "        if False:\n"),
            (
                "a DTD hidden in another encoding is parsed",
                '        if b"\\x00" in data or (declared and declared.group(1).lower() not in '
                "_PLAIN_ENCODINGS):\n",
                "        if False:\n",
            ),
            (
                "a part may unpack without limit",
                "        if len(data) > MAX_PART_BYTES:\n",
                "        if False:\n",
            ),
            (
                "the package may unpack without limit",
                "        if self._unpacked > MAX_UNPACKED_BYTES:\n",
                "        if False:\n",
            ),
            (
                "parts are not counted",
                "        if len(members) > MAX_MEMBERS:\n",
                "        if False:\n",
            ),
            (
                "a relationship may climb out of the package",
                '            if not normal.startswith(".."):\n',
                "            if True:\n",
            ),
            (
                "a plain id is taken for the relationship id",
                '        if key.startswith("{") and _local(key) == "id":\n',
                '        if _local(key) == "id":\n',
            ),
            (
                "text is not cut at max_chars",
                "    content, escaped = escape_text(text[:max_chars])\n",
                "    content, escaped = escape_text(text)\n",
            ),
            (
                "the response size is not checked",
                "    if size > limits.max_response_bytes:\n",
                "    if False:\n",
            ),
        )
    ],
    *[
        Mutant(f"name pattern: {name}", FILESYSTEM, old, new, ("tests/test_documents.py",))
        for name, old, new in (
            (
                "a search looks at every entry",
                "            if examined == limits.max_list_examined:\n",
                "            if False:\n",
            ),
            (
                "the pattern is ignored",
                "            if not matches(item.parts[-1]):\n",
                "            if False:\n",
            ),
            (
                "a pattern may name a path",
                '    if "/" in pattern or "\\\\" in pattern or "\\x00" in pattern:\n',
                "    if False:\n",
            ),
            (
                "case matters",
                "    compiled = re.compile(fnmatch.translate(pattern.casefold()))\n",
                "    compiled = re.compile(fnmatch.translate(pattern))\n",
            ),
        )
    ],
    *[
        Mutant(f"desktop: {name}", DESKTOP, old, new, ("tests/test_desktop_control.py",))
        for name, old, new in (
            (
                "a set value is not read back",
                '                return self._read_back_value(remembered.handle, value or "", what)\n',
                '                return f"{action} done on {what}", True\n',
            ),
            (
                "a changed value counts as verified",
                "            if lines(shown) == lines(value):\n",
                "            if True:\n",
            ),
            (
                "every input counts as verified",
                "            detail, verified = outcome if isinstance(outcome, tuple) else (outcome, None)\n",
                "            detail, verified = outcome if isinstance(outcome, tuple) else (outcome, True)\n",
            ),
            (
                "typing is never reported as verified",
                '                f"typed {typed} characters; the field\'s text was read back and matches",\n'
                "                True,\n",
                '                f"typed {typed} characters; the field\'s text was read back and matches",\n'
                "                None,\n",
            ),
        )
    ],
    # Phase 3B: creating Office documents, and checking files before reporting them done.
    *[
        Mutant(
            f"create_document: {name}",
            "document_writer.py",
            old,
            new,
            ("tests/test_document_writer.py",),
        )
        for name, old, new in (
            (
                "a content field may not match the format",
                "        if given != {wanted}:\n",
                "        if False:\n",
            ),
            (
                "a character XML cannot hold is stored",
                "    found = _NOT_XML.search(text)\n",
                "    found = None\n",
            ),
            (
                "text is not escaped for XML",
                """        text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace(\'"\', "&quot;")\n""",
                "        text\n",
            ),
            (
                "text that starts with = becomes a formula",
                """                body, kind = f"<v>{strings.add(text)}</v>", \' t="s"\'\n""",
                """                body, kind = (f"<f>{_x(text[1:])}</f>", "") if text.startswith("=") else (f"<v>{strings.add(text)}</v>", \' t="s"\')\n""",
            ),
            (
                "a large integer is stored as an inexact number",
                "            elif isinstance(value, int) and abs(value) < MAX_EXACT_INTEGER:\n",
                "            elif isinstance(value, int):\n",
            ),
            (
                "a number that is not finite is stored",
                "            elif isinstance(value, float) and not math.isfinite(value):\n",
                "            elif False:\n",
            ),
            (
                "cells are not counted",
                "            if cells > MAX_CELLS:\n",
                "            if False:\n",
            ),
            (
                "two sheets may share a name",
                "    if any(other.name.casefold() == sheet.name.casefold() for other in sheets[:index]):\n",
                "    if False:\n",
            ),
            (
                "a document may be any size",
                "    if len(data) > MAX_DOCUMENT_BYTES:\n",
                "    if False:\n",
            ),
            (
                "a read-back that differs counts as verified",
                "    if found != data:\n",
                "    if False:\n",
            ),
            (
                "a wrong section count counts as verified",
                "    if counted != sections:\n",
                "    if False:\n",
            ),
            (
                "a missing heading counts as verified",
                "    if missing:\n",
                "    if False:\n",
            ),
            (
                "the approval leaves the content out",
                """    details.append(("Content", ExactText(content)))\n""",
                "",
            ),
            (
                "the audit log records the content",
                """        audit={"path": arguments.path, "format": document_format, "content_chars": len(content)},\n""",
                """        audit={"path": arguments.path, "format": document_format, "content": content},\n""",
            ),
        )
    ],
    *[
        Mutant(
            f"verify_files: {name}", "verification.py", old, new, ("tests/test_verify_files.py",)
        )
        for name, old, new in (
            (
                "missing text is not a failure",
                "        if missing:\n",
                "        if False:\n",
            ),
            (
                "a file too small passes",
                "    if len(data) < expectation.min_bytes:\n",
                "    if False:\n",
            ),
            (
                "a document that does not open passes",
                """            problems.append(f"does not open as .{document_format}: {escape_line(str(exc))}")\n""",
                "            pass\n",
            ),
            (
                "too few sections pass",
                "        elif sections < expectation.min_sections:\n",
                "        elif False:\n",
            ),
            (
                "sections are taken as present in any file",
                "        if sections is None:\n",
                "        if False:\n",
            ),
            (
                "text that cannot be checked passes",
                "        if expectation.contains:\n",
                "        if False:\n",
            ),
            (
                "case always counts or never does",
                "    return joined if case_sensitive else joined.casefold()\n",
                "    return joined.casefold()\n",
            ),
            (
                "all_ok ignores failed files",
                "        all_ok=passed == len(checks),\n",
                "        all_ok=passed > 0,\n",
            ),
            (
                "one call may read without limit",
                "    limit = min(MAX_DOCUMENT_BYTES, budget.left)\n",
                "    limit = MAX_DOCUMENT_BYTES\n",
            ),
            ("the read budget is not spent", "    budget.left -= len(data)\n", ""),
            (
                "a refused path is reported as existing",
                """        return failed(f"refused: {escape_line(str(exc))}", exists=None)\n""",
                """        return failed(f"refused: {escape_line(str(exc))}", exists=True)\n""",
            ),
            (
                "a missing text is reported unescaped",
                "            escape_line(item)\n",
                "            item\n",
            ),
            (
                "the response size is not checked",
                "    if size > limits.max_response_bytes:\n",
                "    if False:\n",
            ),
        )
    ],
    Mutant(
        "server: the instructions do not ask for a check before reporting",
        SERVER,
        """    if "verify_files" in registry.names:\n""",
        "    if False:\n",
        ("tests/test_file_mode_server.py",),
    ),
    # A link count is true only when read (macOS CI, concurrent hard-link substitution).
    Mutant(
        "workspace: a read is not verified after reading",
        WORKSPACE,
        "            _require_sole_name(parent, target.name, fd, opened, relative)\n",
        "",
        (
            "tests/test_races.py::test_hard_link_substitution_at_each_moment_of_a_read_never_escapes",
            "tests/test_races.py::test_hard_link_substitution_at_each_moment_of_a_search_never_escapes",
        ),
    ),
    Mutant(
        "workspace: names changing during a read go unnoticed",
        WORKSPACE,
        "            or current.st_ctime_ns != opened.st_ctime_ns\n",
        "",
        (
            "tests/test_races.py::test_hard_link_substitution_at_each_moment_of_a_read_never_escapes",
            "tests/test_races.py::test_hard_link_substitution_at_each_moment_of_a_search_never_escapes",
            "tests/test_races.py::test_a_file_that_disappears_while_being_read_is_refused",
        ),
    ),
    # Fewer prompts: the guard's commands = "routine" (routine_commands.py).
    *[
        Mutant(
            f"routine: {name}",
            "routine_commands.py" if file is None else file,
            old,
            new,
            ("tests/test_routine_commands.py", "tests/test_guard.py"),
        )
        for name, file, old, new in (
            (
                "routine mode passes every command",
                "guard.py",
                "            if why_not is None:\n",
                "            if True:\n",
            ),
            (
                "a failing routine analysis passes",
                "guard.py",
                '                why_not = f"analysing it failed ({type(exc).__name__})"\n',
                "                why_not = None\n",
            ),
            (
                "the GUI check is skipped in routine mode",
                "guard.py",
                "        if gui.gui:\n            return _ask(",
                '        if gui.gui and self.settings.commands != "routine":\n            return _ask(',
            ),
            (
                "the guard ignores the shell snapshot",
                "guard.py",
                "                why_not = routine_commands.why_not_routine(command, cwd, shell)\n",
                "                why_not = routine_commands.why_not_routine(\n                    command, cwd, routine_commands.Shell(paths=(os.environ.get('PATH', ''),))\n                )\n",
            ),
            (
                "a change to an executable file passes",
                "guard.py",
                "        if _is_executable(on_disk):\n",
                "        if False:\n",
            ),
            (
                "executable files are not recognized",
                "guard.py",
                "    return stat.S_ISREG(st.st_mode) and bool(st.st_mode & 0o111)\n",
                "    return False\n",
            ),
            (
                "unquoted shell syntax is accepted",
                None,
                "        elif char in _UNQUOTED_FORBIDDEN:\n",
                "        elif False:\n",
            ),
            (
                "expansion inside double quotes is accepted",
                None,
                "            elif char in _DOUBLE_QUOTED_FORBIDDEN:\n",
                "            elif False:\n",
            ),
            (
                "backgrounding is accepted",
                None,
                '            if command[index : index + 1] != "&":\n',
                "            if False:\n",
            ),
            (
                "multi-line commands are accepted",
                None,
                '    if any(char in command for char in "\\n\\r\\x00"):\n',
                "    if False:\n",
            ),
            (
                "any shell operator is accepted",
                None,
                "            if word not in OPERATORS or not segments[-1]:\n",
                "            if not segments[-1]:\n",
            ),
            (
                "cd in a pipeline is accepted",
                None,
                '            if "|" in around:\n',
                "            if False:\n",
            ),
            (
                "a relative cd is trusted",
                None,
                "        return None, None\n",
                "        return None, os.path.join(directory or '', target)\n",
            ),
            (
                "environment assignments are accepted",
                None,
                '    if first.startswith("=") or ("=" in first and not first.startswith("-")):\n',
                "    if False:\n",
            ),
            (
                "credential paths are accepted",
                None,
                "        if _names_credentials(word):\n",
                "        if False:\n",
            ),
            (
                "unknown programs are accepted",
                None,
                '    if rule is None:\n        return f"{name!r} is not a routine check", directory\n',
                "    if rule is None:\n        return None, directory\n",
            ),
            (
                "an unknown shell is trusted",
                None,
                "    if shell.problem:\n        # A function or alias the guard cannot see",
                "    if False:\n        # A function or alias the guard cannot see",
            ),
            (
                "a missing snapshot folder is not a problem",
                None,
                '        files = [entry for entry in snapshots.iterdir() if entry.suffix == ".sh"]\n    except OSError:\n        return unknown(',
                '        files = [entry for entry in snapshots.iterdir() if entry.suffix == ".sh"]\n    except OSError:\n        return Shell(paths=tuple(paths))\n        return unknown(',
            ),
            (
                "too many snapshots are not a problem",
                None,
                "    if len(files) > MAX_SNAPSHOTS:\n        return unknown(",
                "    if False:\n        return unknown(",
            ),
            (
                "the snapshots' PATH is ignored",
                None,
                "            paths.append(value[0])\n",
                "            pass\n",
            ),
            (
                "other PATH settings are ignored",
                None,
                "        if _OTHER_PATH.search(text) or",
                "        if False and",
            ),
            (
                "aliases are ignored",
                None,
                "    if first in shell.aliases or any(",
                "    if False and any(",
            ),
            (
                "hash entries are ignored",
                None,
                "        aliases.update(match.group(1) for match in _HASHED.finditer(text))\n",
                "        pass\n",
            ),
            (
                "global aliases are ignored",
                None,
                "        if word in shell.global_aliases:\n",
                "        if False:\n",
            ),
            (
                "functions are ignored",
                None,
                "    if first in shell.functions and first not in CLAUDE_WRAPPERS:\n",
                "    if False:\n",
            ),
            (
                "indented functions are missed",
                None,
                '    re.compile(r"^[ \\t]*function[ \\t]+([^\\s(){};]+)", re.MULTILINE),\n',
                '    re.compile(r"^function[ \\t]+([^\\s(){};]+)", re.MULTILINE),\n',
            ),
            (
                "any function is taken for Claude Code's wrapper",
                None,
                "            return f\"the shell's {word!r} function is not Claude Code's own\"\n",
                "            wrapped = []\n",
            ),
            (
                "the wrapper's programs are not checked",
                None,
                "        candidates += wrapped\n",
                "        pass\n",
            ),
            (
                "only the first PATH is checked",
                None,
                "    for search in shell.paths:\n",
                "    for search in shell.paths[:1]:\n",
            ),
            (
                "relative PATH folders are accepted",
                None,
                "        if not all(os.path.isabs(entry) for entry in search.split(os.pathsep) if entry):\n",
                "        if False:\n",
            ),
            (
                "an empty PATH entry is accepted",
                None,
                '        if "" in search.split(os.pathsep):\n',
                "        if False:\n",
            ),
            (
                "only the first program found is checked",
                None,
                "    for candidate in dict.fromkeys(candidates):\n",
                "    for candidate in list(dict.fromkeys(candidates))[:1]:\n",
            ),
            (
                "the session environment is not read",
                None,
                "    return _session_environment(shell, snapshots.parent, environ, session)\n",
                "    return shell\n",
            ),
            (
                "CLAUDE_ENV_FILE is ignored",
                None,
                "    if configured:\n        files.append(Path(configured))\n",
                "    if False:\n        files.append(Path(configured))\n",
            ),
            (
                "any session id names a folder",
                None,
                "    if session is not None and _SESSION_ID.fullmatch(session):\n",
                "    if session is not None:\n",
            ),
            (
                "an unknown session reads no files",
                None,
                "            folders = [entry for entry in folder.iterdir() if entry.is_dir()]\n",
                "            folders = []\n",
            ),
            (
                "lines other than exports are skipped",
                None,
                "            if not match or match.group(1) in SHELL_CONTROL_VARIABLES:\n                return Shell(",
                "            if not match or match.group(1) in SHELL_CONTROL_VARIABLES:\n                continue\n                return Shell(",
            ),
            (
                "shell control variables are accepted",
                None,
                "            if not match or match.group(1) in SHELL_CONTROL_VARIABLES:\n",
                "            if not match:\n",
            ),
            (
                "unclear exported values are skipped",
                None,
                "            if values is None:\n",
                "            if values is None:\n                continue\n",
            ),
            (
                "a session PATH is not checked",
                None,
                "                paths += values  #",
                "                pass  #",
            ),
            (
                "command substitution in an export is accepted",
                None,
                '    if "`" in value or "$(" in value:\n        return None\n',
                "    if False:\n        return None\n",
            ),
            (
                "single-quoted expansions are accepted",
                None,
                '    if "$" in value and "\'" in value:\n',
                "    if False:\n",
            ),
            (
                "other expansions are accepted",
                None,
                '        if "$" in text or "\\\\" in text:\n',
                "        if False:\n",
            ),
            (
                "an unreadable environment file is skipped",
                None,
                '        except (OSError, UnicodeDecodeError):\n            return Shell(\n                paths=shell.paths, problem=f"the environment file {file.name} cannot be read"',
                '        except (OSError, UnicodeDecodeError):\n            continue\n            return Shell(\n                paths=shell.paths, problem=f"the environment file {file.name} cannot be read"',
            ),
            (
                "bash exported functions are ignored",
                None,
                '        if name.startswith("BASH_FUNC_")\n',
                "        if False\n",
            ),
            (
                "the guard ignores the event's session",
                "guard.py",
                "                shell = routine_commands.load_shell(self._snapshots, session=session)\n",
                "                shell = routine_commands.load_shell(self._snapshots)\n",
            ),
            (
                "the hook entry point drops the session",
                "guard.py",
                "        tool, tool_input, cwd, session=session if isinstance(session, str) else None\n",
                "        tool, tool_input, cwd, session=None\n",
            ),
            (
                "the program file is not checked",
                None,
                "    problem = _check_program(first, directory, shell)\n",
                "    problem = None\n",
            ),
            (
                "any program file is accepted",
                None,
                '    return f"{word!r} is not a system or compiled program"\n',
                "    return None\n",
            ),
            (
                "program configuration is not checked",
                None,
                "    problem = rule(words[1:]) or _check_configuration(name, directory, shell)\n",
                "    problem = rule(words[1:])\n",
            ),
            (
                "rg's configuration file is ignored",
                None,
                '    if name == "rg" and (',
                "    if False and (",
            ),
            (
                "git's environment is ignored",
                None,
                "        if variable in os.environ or variable in shell.exported:\n",
                "        if False:\n",
            ),
            (
                "an include in your Git configuration is ignored",
                None,
                '        if section and section.group(1).casefold() in ("include", "includeif"):\n',
                "        if False:\n",
            ),
            (
                "git in an unknown folder is accepted",
                None,
                '    if directory is None:\n        return "git runs in a folder cd may have changed"\n',
                "    if directory is None:\n        return None\n",
            ),
            (
                "per-worktree configuration is accepted",
                None,
                '            if (marker / "config.worktree").exists():\n',
                "            if False:\n",
            ),
            (
                "a .git file is accepted",
                None,
                "        if marker.exists():\n            return \"the repository's .git is not a folder",
                "        if False:\n            return \"the repository's .git is not a folder",
            ),
            (
                "any git section is accepted",
                None,
                "            if section not in GIT_CONFIG_KEYS:\n",
                "            if False:\n",
            ),
            (
                "any git key is accepted",
                None,
                "        if name not in GIT_CONFIG_KEYS[section] and not _GIT_EDITOR_KEYS.fullmatch(name):\n",
                "        if False:\n",
            ),
            (
                "unclear git lines are accepted",
                None,
                '        if section is None or not key or line.endswith("\\\\"):\n',
                "        if False:\n",
            ),
            (
                "find actions are accepted",
                None,
                '        if arg in ("-delete", "-rm", "-fls") or arg.startswith(("-exec", "-ok", "-fprint")):\n',
                "        if False:\n",
            ),
            (
                "bfs -rm is accepted",
                None,
                '        if arg in ("-delete", "-rm", "-fls")',
                '        if arg in ("-delete", "-fls")',
            ),
            (
                "risky grep options are accepted",
                None,
                '        if arg.startswith("--") and any(word in arg for word in _GREP_RISKY):\n',
                "        if False:\n",
            ),
            (
                "ugrep's query interface is accepted",
                None,
                '        if arg.startswith("-") and not arg.startswith("--") and "Q" in arg[1:]:\n',
                "        if False:\n",
            ),
            (
                "any sed script is accepted",
                None,
                "            if not _SED_PRINT.fullmatch(arg):\n",
                "            if False:\n",
            ),
            (
                "sed -i is accepted",
                None,
                '        elif arg.startswith("-"):\n            return f"sed {arg!r} is not routine"\n',
                '        elif arg.startswith("-"):\n            pass\n',
            ),
            (
                "forbidden options are accepted",
                None,
                '                return f"it uses the option {arg!r}"\n            cluster',
                "                pass\n            cluster",
            ),
            (
                "option clusters are not checked",
                None,
                "            if short and cluster and any(",
                "            if False and cluster and any(",
            ),
            (
                "tree -R is accepted",
                None,
                '    "tree": _forbid("-o", "--output", "-R", short="oR"),\n',
                '    "tree": _forbid("-o", "--output", short="o"),\n',
            ),
            (
                "uniq's output operand is accepted",
                None,
                "    if len(operands) > 1:\n",
                "    if False:\n",
            ),
            (
                "any git subcommand is accepted",
                None,
                "    return f\"'git {subcommand}' is not a routine check\"\n",
                "    return None\n",
            ),
            (
                "git global options are accepted",
                None,
                '    if not args or args[0].startswith("-"):\n',
                "    if not args:\n",
            ),
            (
                "git output files are accepted",
                None,
                '        if arg.startswith(("--output", "--ext-diff", "--exec")):\n',
                "        if False:\n",
            ),
            (
                "python accepts any arguments",
                None,
                "    return \"only '--version' is routine for this program\"\n",
                "    return None\n",
            ),
            (
                "ruff check without --no-fix is accepted",
                None,
                '        if "--no-fix" not in rest and "--diff" not in rest:\n',
                "        if False:\n",
            ),
            (
                "ruff format without --check is accepted",
                None,
                '        if "--check" not in rest and "--diff" not in rest:\n',
                "        if False:\n",
            ),
            (
                "ruff --fix is accepted",
                None,
                '        return _RUFF_FORBIDDEN(rest)\n    if subcommand == "format"',
                '        return None\n    if subcommand == "format"',
            ),
        )
    ],
    # Milestone 1: refusals before approval, approval reasons, long numbers, locked installs,
    # and the guard's coverage in doctor.
    *[
        Mutant(f"milestone 1: {name}", file, old, new, tests)
        for name, file, old, new, tests in (
            (
                "an impossible change is asked about before it is refused",
                GATE,
                "            self._precheck(spec, validated)\n",
                "            pass\n",
                ("tests/test_approval_order.py",),
            ),
            (
                "the early check skips the policy",
                WORKSPACE,
                '        relative = "/".join(parts)\n        _enforce(parts, operation, relative)\n'
                "        self._require_unprotected(self._lexical(parts), relative, moving=moving)",
                '        relative = "/".join(parts)\n'
                "        self._require_unprotected(self._lexical(parts), relative, moving=moving)",
                ("tests/test_approval_order.py",),
            ),
            (
                "the early check skips protected locations",
                WORKSPACE,
                "        _enforce(parts, operation, relative)\n"
                "        self._require_unprotected(self._lexical(parts), relative, moving=moving)\n",
                "        _enforce(parts, operation, relative)\n",
                SELF_MODIFICATION_TESTS,
            ),
            (
                "the early check lets an existing entry be created",
                WORKSPACE,
                "            pass  # a link is something that exists\n"
                "        raise WorkspaceError(f\"already exists: '{relative}'\")\n",
                "            pass  # a link is something that exists\n        return relative\n",
                ("tests/test_approval_order.py",),
            ),
            (
                "an early check that breaks lets the call run unasked",
                GATE,
                "            logger.exception(\"the early check of '%s' failed; asking as usual\", "
                "spec.name)\n",
                "            raise ToolCallError('x') from None\n",
                ("tests/test_approval_order.py",),
            ),
            (
                "an expired question is never ended",
                GATE,
                "        self.expire_pending()\n        record = self._new_record(name, ctx)\n",
                "        record = self._new_record(name, ctx)\n",
                ("tests/test_approval_lifecycle.py",),
            ),
            (
                "a late answer is not told apart from a made-up one",
                GATE,
                "        if pending is None and nonce in self._expired:\n",
                "        if False:\n",
                ("tests/test_approval_lifecycle.py",),
            ),
            (
                "an unanswered question is ended with the wrong reason",
                GATE,
                '"reason": "timed_out" if timed_out else "cancelled",',
                '"reason": "cancelled",',
                ("tests/test_approval_lifecycle.py",),
            ),
            (
                "a denial is recorded with another reason",
                GATE,
                '    ApprovalDecision.DENIED: "denied",\n',
                '    ApprovalDecision.DENIED: "cancelled",\n',
                ("tests/test_approval_lifecycle.py",),
            ),
            (
                "an emergency-stop refusal is not recorded as one",
                DESKTOP,
                '    audit_reason = "emergency_stop"\n',
                '    audit_reason = "invalid_operation"\n',
                ("tests/test_stop_audit.py",),
            ),
            (
                "a whole number a client may have rounded is written as exact",
                "document_writer.py",
                "                and abs(value) > MAX_TRANSMITTED_INTEGER\n",
                "                and abs(value) > MAX_TRANSMITTED_INTEGER + 1\n",
                ("tests/test_document_writer.py",),
            ),
            (
                "install resolves dependencies itself",
                CLIENTS,
                '[*pip, "--require-hashes", "--no-deps", "-r", str(source / RUNTIME_REQUIREMENTS)]',
                '[*pip, "--upgrade", "-r", str(source / RUNTIME_REQUIREMENTS)]',
                ("tests/test_install_lock.py",),
            ),
            (
                "install may download a build backend",
                CLIENTS,
                '"--no-build-isolation", "--no-index", str(source)]',
                "str(source)]",
                ("tests/test_install_lock.py",),
            ),
            (
                "a dependency at another version passes",
                CLIENTS,
                "        elif got is not None and got != version:\n",
                "        elif False:\n",
                ("tests/test_install_lock.py",),
            ),
            (
                "a hook matcher of names is read as a substring",
                CLIENTS,
                '        return tool in matcher.split("|")\n',
                "        return tool in matcher\n",
                GUARD_SETUP_TESTS,
            ),
            (
                "doctor accepts a guard that leaves out a file tool",
                CLI,
                "    if holes:\n",
                "    if False:\n",
                GUARD_SETUP_TESTS,
            ),
            (
                "doctor reports a narrowed guard as complete",
                CLI,
                "        if coverage.unchecked:\n            # A narrowed hook",
                "        if False:\n            # A narrowed hook",
                GUARD_SETUP_TESTS,
            ),
            (
                "doctor sends Bash to a guard that never sees it",
                CLI,
                "    if not sees_commands:\n",
                "    if False:\n",
                GUARD_SETUP_TESTS,
            ),
        )
    ],
]


def classify_failure(report: Path) -> tuple[str, str]:
    """Return how the first failing test failed, and its name, from a JUnit report."""
    for case in ElementTree.parse(report).getroot().iter("testcase"):  # noqa: S314
        for problem in (*case.findall("failure"), *case.findall("error")):
            name = f"{case.get('classname')}::{case.get('name')}"
            message = problem.get("message") or ""
            if "DID NOT RAISE" in message or "Regex pattern did not match" in message:
                return KILLED_BY_EXPECTED_EXCEPTION, name
            if message.startswith(("assert ", "AssertionError", "Failed:")):
                return KILLED_BY_ASSERTION, name
            return KILLED_BY_UNEXPECTED_EXCEPTION, name
    return COULD_NOT_TEST, "pytest failed without a failing test"


# What the tests read from the repository: the code, the tests, and the plugin they check.
COPIED_FOLDERS = ("src", "tests", "plugin", ".claude-plugin", "requirements")
COPIED_FILES = ("pyproject.toml", "uv.lock", ".env.example", ".gitignore")


def make_copy(scratch: Path, prefix: str) -> Path:
    """A scratch copy of the repository with what the tests need, and nothing generated."""
    copy = Path(tempfile.mkdtemp(prefix=prefix, dir=scratch))
    for name in COPIED_FOLDERS:
        shutil.copytree(
            REPOSITORY / name, copy / name, ignore=shutil.ignore_patterns("__pycache__")
        )
    for name in COPIED_FILES:
        shutil.copy(REPOSITORY / name, copy)
    return copy


def copy_environment(copy: Path) -> dict[str, str]:
    return os.environ | {"PYTHONPATH": str(copy / "src"), "PYTHONDONTWRITEBYTECODE": "1"}


def run_baseline(selected: list[Mutant], scratch: Path) -> list[str]:
    """Run every test file the selected mutants use on an unmutated copy; return the tests
    that fail there. A mutant counts as killed only if its tests pass without it, so a
    failing baseline makes every result meaningless and the run stops."""
    tests = sorted({test for mutant in selected for test in mutant.tests})
    copy = make_copy(scratch, "baseline")
    report = copy / "report.xml"
    try:
        done = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "--no-header",
                "--tb=no",
                "-p",
                "no:cacheprovider",
                f"--junit-xml={report}",
                *tests,
            ],
            cwd=copy,
            env=copy_environment(copy),
            capture_output=True,
            text=True,
            timeout=TIMEOUT_SECONDS * 5,
            check=False,
        )
        if done.returncode == 0:
            return []
        if not report.exists():
            return [f"pytest exit {done.returncode}: {done.stdout[-500:]}{done.stderr[-500:]}"]
        failing = [
            f"{case.get('classname')}::{case.get('name')}"
            for case in ElementTree.parse(report).getroot().iter("testcase")  # noqa: S314
            if case.findall("failure") or case.findall("error")
        ]
        return failing or [f"pytest exit {done.returncode} without a failing test"]
    except subprocess.TimeoutExpired:
        return [f"the baseline gave no result in {TIMEOUT_SECONDS * 5} s"]
    finally:
        shutil.rmtree(copy, ignore_errors=True)


def run_mutant(mutant: Mutant, scratch: Path, can_symlink: bool) -> tuple[Mutant, str, str]:
    """Apply one mutant to its own copy and return its outcome and the evidence for it."""
    if mutant.needs_symlinks and not can_symlink:
        return mutant, COULD_NOT_TEST, "needs symlink privilege"
    copy = make_copy(scratch, "mutant")
    target = copy / "src" / "universal_ai_tools" / mutant.file
    source = target.read_text(encoding="utf-8")
    for old, new in ((mutant.old, mutant.new), *mutant.also):
        if source.count(old) != 1:
            return mutant, COULD_NOT_TEST, f"stale: {source.count(old)} matches"
        source = source.replace(old, new)
    target.write_text(source, encoding="utf-8", newline="\n")
    env = copy_environment(copy)
    report = copy / "report.xml"
    try:
        done = run_tests(mutant, copy, env, report)
        if done.returncode == 0:
            return mutant, SURVIVED, ""
        if done.returncode == 1:
            return (mutant, *classify_failure(report))
        return mutant, COULD_NOT_TEST, f"pytest exit {done.returncode}"
    except subprocess.TimeoutExpired:
        return mutant, TIMED_OUT, f"no result in {TIMEOUT_SECONDS} s"
    finally:
        shutil.rmtree(copy, ignore_errors=True)


def run_tests(
    mutant: Mutant, copy: Path, env: dict[str, str], report: Path
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-x",
            "-q",
            "--no-header",
            "--tb=no",
            "-p",
            "no:cacheprovider",
            f"--junit-xml={report}",
            *mutant.tests,
        ],
        cwd=copy,
        env=env,
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )


def can_create_symlinks(scratch: Path) -> bool:
    try:
        (scratch / "symlink-probe").symlink_to(scratch)
    except OSError:
        return False
    (scratch / "symlink-probe").unlink()
    return True


def main() -> int:
    """Run every mutant, or with arguments only those of the named source files."""
    files = set(sys.argv[1:])
    unknown = files - {mutant.file for mutant in MUTANTS}
    if unknown:
        print(f"no mutants for: {', '.join(sorted(unknown))}", file=sys.stderr)
        return 2
    selected = [
        mutant
        for mutant in MUTANTS
        if sys.platform in mutant.platforms and (not files or mutant.file in files)
    ]
    workers = max(2, (os.cpu_count() or 2) // 2)
    with (
        tempfile.TemporaryDirectory(prefix="mutation") as scratch,
        ThreadPoolExecutor(max_workers=workers) as pool,
    ):
        can_symlink = can_create_symlinks(Path(scratch))
        failing = run_baseline(selected, Path(scratch))
        if failing:
            print("The unmutated baseline fails, so no mutant can be judged:", file=sys.stderr)
            for name in failing:
                print(f"  {name}", file=sys.stderr)
            return 2
        print(f"baseline: the tests of {len(selected)} mutants pass without any mutant")
        outcomes = list(
            pool.map(lambda mutant: run_mutant(mutant, Path(scratch), can_symlink), selected)
        )
    for mutant, outcome, evidence in outcomes:
        print(f"{outcome} | {mutant.name} [{mutant.file}] | {evidence}")
    print()
    print(f"platform: {sys.platform}, symlink privilege: {can_symlink}")
    totals = Counter(outcome for _, outcome, _ in outcomes)
    for outcome in OUTCOMES:
        print(f"{totals[outcome]:4} {outcome}")
    print(f"{len(MUTANTS) - len(selected):4} not applicable on this platform")
    unresolved = totals[SURVIVED] + totals[TIMED_OUT] + totals[COULD_NOT_TEST]
    print(f"{len(outcomes)} run, {unresolved} unresolved")
    return 1 if unresolved else 0


if __name__ == "__main__":
    raise SystemExit(main())
