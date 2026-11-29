"""Opening an app the user listed (``launch_app``), and nothing else.

Everywhere else the desktop tools start no process. This module is the one exception, and it
is narrow:

* only an app named in ``[input] launchable``, by bundle identifier (``com.apple.TextEdit``),
  and never a terminal, script editor, automation tool, system tool, or an app Claude runs in
  (``REFUSED_BUNDLES``), whatever the list says;
* found only in ``/Applications`` or ``/System/Applications``, judged by its real location
  (a symlink there counts as wherever it points);
* only if its code signature is valid and was issued by Apple (an Apple app, a Mac App Store
  app, or a Developer ID app): an admin user's programs can write to ``/Applications``
  without a password, so the location alone proves nothing, but they cannot forge a valid
  Apple-issued signature. The sealed ``Info.plist`` must carry the requested identifier;
* with no documents and no arguments, through ``NSWorkspace``, as if opened from the Dock,
  and never waited for: the server keeps no handle to it.

Every launch needs the user's approval (``always_ask``), whatever grants are active.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

REFUSED_BUNDLES = frozenset(
    {
        # Terminals and shells.
        "com.apple.terminal", "com.googlecode.iterm2", "dev.warp.warp-stable",
        "net.kovidgoyal.kitty", "io.alacritty", "org.alacritty", "co.zeit.hyper",
        "com.github.wez.wezterm", "com.mitchellh.ghostty",
        # Things that run scripts, automations, or workflows they are given.
        "com.apple.scripteditor2", "com.apple.automator", "com.apple.shortcuts",
        "com.apple.automator.automator-application-stub",
        # System administration, security, and privacy.
        "com.apple.systempreferences", "com.apple.settings", "com.apple.activitymonitor",
        "com.apple.keychainaccess", "com.apple.diskutility", "com.apple.migrateassistant",
        "com.apple.bootcampassistant", "com.apple.installer", "com.apple.console",
        "com.apple.screensharing", "com.apple.remotedesktop", "com.apple.directoryutility",
        "com.apple.passwords", "com.1password.1password", "com.bitwarden.desktop",
        # Finder can open, run, and delete anything.
        "com.apple.finder",
        # Claude, and editors where Claude Code runs.
        "com.anthropic.claudefordesktop", "com.microsoft.vscode", "com.microsoft.vscodeinsiders",
        "com.todesktop.230313mzl4w4u92", "com.exafunction.windsurf", "com.apple.dt.xcode",
        "com.jetbrains.pycharm", "com.jetbrains.pycharm-ce", "com.jetbrains.intellij",
    }
)  # fmt: skip
_BUNDLE = re.compile(r"^[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)+$")
_TRUSTED_ROOTS = (Path("/Applications"), Path("/System/Applications"))
_SIGNATURE_REQUIREMENT = "anchor apple generic"


class LaunchRefused(Exception):
    """The app may not be launched; the reason is the message."""


def refusal(bundle_id: str) -> str | None:
    """Why ``bundle_id`` may never be launched, whatever the configuration, or None."""
    if len(bundle_id) > 255 or not _BUNDLE.fullmatch(bundle_id):
        return f"'{bundle_id[:64]}' is not an app bundle identifier such as com.apple.TextEdit"
    if bundle_id in REFUSED_BUNDLES:
        return f"{bundle_id} can run commands or change the system, so it is never launched"
    return None


def trusted_roots() -> list[Path]:
    """Folders apps are launched from: /Applications and /System/Applications."""
    return list(_TRUSTED_ROOTS)


def _real(path: Path) -> Path | None:
    """The app's real location (symlinks resolved), or None if it does not exist."""
    try:
        return path.resolve(strict=True)
    except OSError:
        return None


def _within(path: Path, roots: list[Path]) -> bool:
    return any(path.is_relative_to(root) for root in roots)


def _candidates(bundle_id: str) -> list[Path]:
    """Every copy of the app that Launch Services knows, under any spelling of the id."""
    from AppKit import NSWorkspace

    workspace = NSWorkspace.sharedWorkspace()
    urls: list[Any] = []
    lister = getattr(workspace, "URLsForApplicationsWithBundleIdentifier_", None)
    if lister is not None:
        urls += list(lister(bundle_id) or [])
    default = workspace.URLForApplicationWithBundleIdentifier_(bundle_id)
    if default is not None:
        urls.append(default)
    paths: list[Path] = []
    for url in urls:
        path = url.path() if url is not None else None
        if path:
            candidate = Path(str(path))
            if candidate not in paths:
                paths.append(candidate)
    return paths


def bundle_identifier(app: Path) -> str | None:
    """The identifier in an app's ``Info.plist``, lower case, or None."""
    from Foundation import NSBundle

    bundle = NSBundle.bundleWithPath_(str(app))
    identifier = bundle.bundleIdentifier() if bundle is not None else None
    return str(identifier).casefold() if identifier else None


def signature_trusted(app: Path) -> bool:
    """Whether the app's code signature is valid, complete, and issued by Apple.

    ``anchor apple generic`` accepts Apple's own apps, Mac App Store apps, and Developer ID
    apps, and nothing ad hoc or self-signed. The check covers every nested executable and
    resource the signature seals, so a changed file anywhere in the bundle fails it.
    """
    import Security

    status, code = Security.SecStaticCodeCreateWithPath(
        _file_url(app), Security.kSecCSDefaultFlags, None
    )
    if status != 0 or code is None:
        return False
    status, requirement = Security.SecRequirementCreateWithString(
        _SIGNATURE_REQUIREMENT, Security.kSecCSDefaultFlags, None
    )
    if status != 0 or requirement is None:
        return False
    flags = (
        Security.kSecCSCheckAllArchitectures
        | Security.kSecCSCheckNestedCode
        | getattr(Security, "kSecCSStrictValidate", 0)
    )
    status, _errors = Security.SecStaticCodeCheckValidityWithErrors(code, flags, requirement, None)
    return bool(status == 0)


def _file_url(path: Path) -> Any:
    from Foundation import NSURL

    return NSURL.fileURLWithPath_(str(path))


def resolve(bundle_id: str, *, roots: list[Path] | None = None) -> Path:
    """The app to open for ``bundle_id``.

    Raises:
        LaunchRefused: If the identifier is refused, or no trusted, validly signed copy of it
            is installed.
    """
    bundle_id = bundle_id.strip().casefold()
    reason = refusal(bundle_id)
    if reason is not None:
        raise LaunchRefused(reason)
    roots = trusted_roots() if roots is None else roots
    found_elsewhere = False
    for listed in _candidates(bundle_id):
        # Everything below is checked on, and done to, the real location: a symlink in a
        # trusted folder that points elsewhere is judged by where it points.
        candidate = _real(listed)
        if candidate is None or candidate.suffix != ".app" or not candidate.is_dir():
            continue
        if not _within(candidate, roots):
            found_elsewhere = True
            continue
        if bundle_identifier(candidate) != bundle_id:
            continue
        if not signature_trusted(candidate):
            raise LaunchRefused(
                f"{candidate.name} does not have a valid code signature issued by Apple "
                "(Apple, the Mac App Store, or a Developer ID), so it is not launched"
            )
        return candidate
    if found_elsewhere:
        raise LaunchRefused(
            f"{bundle_id} is installed only outside /Applications and /System/Applications "
            "(for example in ~/Applications or Downloads), so it is not launched"
        )
    raise LaunchRefused(f"no app with the identifier {bundle_id} is installed")


def start(app: Path) -> None:
    """Open ``app`` with no documents and no arguments, without waiting for it.

    Raises:
        OSError: If macOS could not open it.
    """
    from AppKit import NSWorkspace, NSWorkspaceOpenConfiguration

    configuration = NSWorkspaceOpenConfiguration.configuration()
    configuration.setActivates_(True)
    configuration.setPromptsUserIfNeeded_(False)
    workspace = NSWorkspace.sharedWorkspace()
    if not app.is_dir():
        raise OSError(f"{app} is not an app")
    workspace.openApplicationAtURL_configuration_completionHandler_(
        _file_url(app), configuration, None
    )


__all__ = [
    "REFUSED_BUNDLES",
    "LaunchRefused",
    "bundle_identifier",
    "refusal",
    "resolve",
    "signature_trusted",
    "start",
    "trusted_roots",
]
