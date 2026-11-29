"""Sensitive apps: where one approval must never cover a consequential action.

An input grant (``grants.py``) lets Claude act in an app for some minutes without asking
before each action, and ``[input] approval = "once_per_session"`` lets one approval cover a
session. In most apps that is a reasonable trade. In a few it is not: a web browser holds
every account you are signed in to (mail, banking, code hosting, the Claude website), a mail
or messaging app sends in your name, and a finance app moves money. Text on a web page or in
a message can also try to steer Claude (prompt injection) while it acts.

The policy, for a window of a sensitive app (``SENSITIVE_PROCESSES``, ``SENSITIVE_PREFIXES``,
and the user's ``[input] sensitive_processes``):

* **Consequential actions are always asked, one by one** (``consequential``): a click,
  pressing a control by name (``invoke_element``, except moving the focus), Enter or Space,
  any shortcut with Command, Control, or Option, and typing text that contains a line break
  (which presses Enter). Those are how something is sent, submitted, bought, or deleted. No
  grant covers them, and ``once_per_session`` asks for them every time.
* **Preparing is covered as usual**: focusing the window, scrolling, typing text without a
  line break, setting a field's text by name, and moving between fields (Tab, arrows,
  Home/End, Page Up/Down, Backspace, Delete, Escape).
* **Grants are short**: at most ``SENSITIVE_GRANT_MINUTES``, whatever
  ``[input] max_grant_minutes`` says.

Password managers, the Keychain, and system prompts are not sensitive apps but protected
ones: they get no input at all (``tools.PROTECTED_PROCESSES``). Banking apps have no common
bundle identifier, so add yours to ``[input] sensitive_processes``; in a browser, banking is
already covered by the browser rule. The list can only be added to, never shortened.

What it cannot do: it cannot tell a harmless click from a harmful one, so it asks for every
click; and Space typed into a focused button presses it (typing is covered). Prefer typing
into fields and clicking only to commit.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

SENSITIVE_GRANT_MINUTES = 5

SENSITIVE_PROCESSES = frozenset(
    {
        # Web browsers (families below): every signed-in account, and untrusted pages.
        "com.apple.safari", "com.apple.safaritechnologypreview", "org.chromium.chromium",
        "com.vivaldi.vivaldi", "com.duckduckgo.macos.browser", "app.zen-browser.zen",
        "org.torproject.torbrowser",
        # Mail.
        "com.apple.mail", "com.microsoft.outlook", "com.readdle.smartemail-mac",
        "com.superhuman.electron", "com.mimestream.mimestream", "it.bloop.airmail2",
        "com.freron.mailmate", "com.postbox-inc.postbox",
        # Messaging and calls.
        "com.apple.mobilesms", "com.apple.facetime", "com.tinyspeck.slackmacgap",
        "com.hnc.discord", "ru.keepcoder.telegram", "net.whatsapp.whatsapp",
        "org.whispersystems.signal-desktop", "com.microsoft.teams", "com.microsoft.teams2",
        "us.zoom.xos", "com.skype.skype",
        # Purchases and money.
        "com.apple.appstore", "com.moneymoney-app.retail",
    }
)  # fmt: skip
SENSITIVE_PREFIXES = (
    "com.google.chrome",  # Chrome, its channels, and its web-app shims (Gmail, ...)
    "com.microsoft.edgemac",
    "com.brave.browser",
    "org.mozilla.",  # Firefox and its channels, Thunderbird
    "com.operasoftware.",
    "company.thebrowser.",  # Arc, Dia
)

_COVERED_KEYS = frozenset(
    {
        "tab", "shift", "up", "down", "left", "right", "home", "end", "pageup", "pagedown",
        "backspace", "delete", "esc",
    }
)  # fmt: skip
"""Keys that move between fields or edit text: never send, submit, or press a button."""
_PREPARING_TOOLS = frozenset({"focus_window", "scroll", "set_element_value"})


def is_sensitive(program: str, extra: Iterable[str] = ()) -> bool:
    """Whether ``program`` (a bundle identifier) is a sensitive app."""
    name = program.strip().casefold()
    if not name:
        return False
    if name in SENSITIVE_PROCESSES or name.startswith(SENSITIVE_PREFIXES):
        return True
    return name in {item.strip().casefold() for item in extra}


def consequential(tool: str, facts: Mapping[str, object]) -> bool:
    """Whether this input could send, submit, buy, or delete something in a sensitive app.

    ``facts``: ``text`` for ``type_text``, ``keys`` (normalized names) for ``press_keys``,
    ``action`` for ``invoke_element``. Anything unknown counts as consequential.
    """
    if tool in _PREPARING_TOOLS:
        return False
    if tool == "type_text":
        text = facts.get("text")
        return not isinstance(text, str) or "\n" in text or "\r" in text
    if tool == "press_keys":
        keys = facts.get("keys")
        if not isinstance(keys, list | tuple) or not keys:
            return True
        return not all(isinstance(key, str) and key in _COVERED_KEYS for key in keys)
    if tool == "invoke_element":
        return facts.get("action") != "focus"
    return True  # click, and any tool this version does not know


__all__ = [
    "SENSITIVE_GRANT_MINUTES",
    "SENSITIVE_PREFIXES",
    "SENSITIVE_PROCESSES",
    "consequential",
    "is_sensitive",
]
