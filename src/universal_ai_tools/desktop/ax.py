"""Controls by name through the macOS Accessibility API (AX).

``AXTree`` lists a window's controls (buttons, fields, menus, rows, cells, ...) with their
names, roles, values, frames, and the actions each supports, and acts on one directly:
press, toggle, select, expand, collapse, set its text, focus. It needs the Accessibility
permission, the same one the mouse and keyboard need.

Elements are kept by a number (``handle``) until forgotten, so that ``tools.py`` can read one
again right before acting on it. Every read is bounded: depth, number of elements, nodes
visited, and time, and each app's messaging timeout is set short, so an app that hangs cannot
hold the server. Password fields (``AXSecureTextField``) are reported as such and are never
read or set.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import HIServices

from universal_ai_tools.desktop.backend import ElementAction, ElementInfo, Rect, TableData

MAX_DEPTH = 30
MAX_VISITED = 6000
INSPECT_SECONDS = 4.0
MESSAGING_TIMEOUT_SECONDS = 1.0
_SUCCESS = 0
_INVALID_ELEMENT = -25202  # kAXErrorInvalidUIElement
_CANNOT_COMPLETE = -25204  # kAXErrorCannotComplete: the app did not answer in time

ROLES = {
    "AXButton": "button", "AXMenuButton": "button", "AXToolbarButton": "button",
    "AXColorWell": "button", "AXDisclosureTriangle": "button",
    "AXTextField": "edit", "AXSearchField": "edit", "AXTextArea": "document",
    "AXWebArea": "document", "AXCheckBox": "check box", "AXRadioButton": "radio button",
    "AXPopUpButton": "combo box", "AXComboBox": "combo box", "AXMenuItem": "menu item",
    "AXMenuBarItem": "menu item", "AXMenu": "menu", "AXMenuBar": "menu bar",
    "AXRow": "list item", "AXCell": "cell", "AXTable": "table", "AXOutline": "tree",
    "AXList": "list", "AXBrowser": "list", "AXTabGroup": "tab", "AXStaticText": "text",
    "AXHeading": "text", "AXLink": "hyperlink", "AXSlider": "slider", "AXImage": "image",
    "AXGroup": "group", "AXScrollArea": "pane", "AXSplitGroup": "pane", "AXToolbar": "tool bar",
    "AXIncrementor": "spinner", "AXProgressIndicator": "progress bar", "AXSheet": "dialog",
    "AXDrawer": "pane", "AXValueIndicator": "slider", "AXDateField": "edit",
    "AXSegmentedControl": "tab", "AXLevelIndicator": "progress bar",
}  # fmt: skip
_LAYOUT = frozenset({"AXGroup", "AXScrollArea", "AXSplitGroup", "AXSplitter", "AXLayoutArea",
                     "AXLayoutItem", "AXUnknown", "AXScrollBar", "AXValueIndicator"})  # fmt: skip
_TEXT_ROLES = frozenset({"AXTextField", "AXTextArea", "AXSearchField", "AXComboBox"})
_TABLE_ROLES = frozenset({"AXTable", "AXOutline", "AXBrowser", "AXGrid"})
_SELECTABLE = frozenset({"AXRow", "AXCell", "AXRadioButton", "AXTab"})


def _get(element: Any, attribute: str) -> Any:
    error, value = HIServices.AXUIElementCopyAttributeValue(element, attribute, None)
    return value if error == _SUCCESS else None


def _settable(element: Any, attribute: str) -> bool:
    error, settable = HIServices.AXUIElementIsAttributeSettable(element, attribute, None)
    return bool(error == _SUCCESS and settable)


def _frame(element: Any) -> Rect:
    position, size = _get(element, "AXPosition"), _get(element, "AXSize")
    if position is None or size is None:
        return Rect(0, 0, 0, 0)
    ok, point = HIServices.AXValueGetValue(position, HIServices.kAXValueCGPointType, None)
    ok2, extent = HIServices.AXValueGetValue(size, HIServices.kAXValueCGSizeType, None)
    if not ok or not ok2:
        return Rect(0, 0, 0, 0)
    left, top = round(point.x), round(point.y)
    return Rect(left, top, left + round(extent.width), top + round(extent.height))


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, str | int | float):
        return str(value)
    return ""


def _pid(element: Any) -> int:
    error, pid = HIServices.AXUIElementGetPid(element, None)
    return int(pid) if error == _SUCCESS and pid else 0


def describe(element: Any, handle: int, depth: int) -> ElementInfo | None:
    """What ``tools.py`` needs to know about one element, read now. None if it is gone."""
    role = _get(element, "AXRole")
    if role is None:
        return None
    role = str(role)
    subrole = str(_get(element, "AXSubrole") or "")
    password = subrole == "AXSecureTextField"
    name = _text(_get(element, "AXTitle")) or _text(_get(element, "AXDescription"))
    if not name:
        label = _get(element, "AXTitleUIElement")
        name = _text(_get(label, "AXValue")) if label is not None else ""
    raw_value = None if password else _get(element, "AXValue")
    value = _text(raw_value) if raw_value is not None else None
    enabled = _get(element, "AXEnabled")
    names = HIServices.AXUIElementCopyActionNames(element, None)
    action_names = set(names[1] or []) if names and names[0] == _SUCCESS else set()
    actions: list[ElementAction] = []
    if "AXPress" in action_names:
        actions.append("toggle" if role in ("AXCheckBox", "AXRadioButton") else "invoke")
    if role in _SELECTABLE and (_settable(element, "AXSelected") or "AXPress" in action_names):
        actions.append("select")
    if _settable(element, "AXDisclosing") or _settable(element, "AXExpanded"):
        actions += ["expand", "collapse"]
    if not password and role in _TEXT_ROLES and _settable(element, "AXValue"):
        actions.append("set_value")
    if _settable(element, "AXFocused"):
        actions.append("focus")
    rect = _frame(element)
    control_type = ROLES.get(role, role.removeprefix("AX").casefold())
    if password:
        control_type = "edit"
    return ElementInfo(
        handle=handle,
        depth=depth,
        control_type=control_type,
        name=name,
        automation_id=_text(_get(element, "AXIdentifier")),
        class_name=subrole or role,
        enabled=True if enabled is None else bool(enabled),
        offscreen=rect.width <= 0 or rect.height <= 0,
        password=password,
        value=value,
        actions=tuple(dict.fromkeys(actions)),
        rect=rect,
        process_id=_pid(element),
        readable=not password and role in (*_TEXT_ROLES, "AXStaticText"),
        table=role in _TABLE_ROLES,
    )


class AXTree:
    """The elements this process has handed out, by handle."""

    def __init__(self) -> None:
        self._elements: dict[int, Any] = {}
        self._next = 1
        self._lock = threading.Lock()

    def _keep(self, element: Any) -> int:
        with self._lock:
            handle = self._next
            self._next += 1
            self._elements[handle] = element
            return handle

    def _element(self, handle: int) -> Any:
        with self._lock:
            element = self._elements.get(handle)
        if element is None:
            raise OSError("the element is no longer known; inspect the window again")
        return element

    def inspect(self, ax_window: Any, pid: int, limit: int) -> tuple[list[ElementInfo], bool]:
        """The window's controls, depth first, at most ``limit``; and whether there were more."""
        app = HIServices.AXUIElementCreateApplication(pid)
        HIServices.AXUIElementSetMessagingTimeout(app, MESSAGING_TIMEOUT_SECONDS)
        deadline = time.monotonic() + INSPECT_SECONDS
        found: list[ElementInfo] = []
        visited = 0
        stack: list[tuple[Any, int]] = [
            (child, 1) for child in reversed(list(_get(ax_window, "AXChildren") or []))
        ]
        truncated = False
        while stack:
            if len(found) >= limit or visited >= MAX_VISITED or time.monotonic() > deadline:
                truncated = True
                break
            element, depth = stack.pop()
            visited += 1
            role = str(_get(element, "AXRole") or "")
            if not role:
                continue
            if role not in _LAYOUT or _text(_get(element, "AXTitle")):
                info = describe(element, self._keep(element), depth)
                if info is not None:
                    found.append(info)
            if depth < MAX_DEPTH and role not in ("AXStaticText", "AXImage"):
                children = _get(element, "AXChildren") or []
                stack += [(child, depth + 1) for child in reversed(list(children))]
        return found, truncated

    def state(self, handle: int) -> ElementInfo | None:
        element = self._element(handle)
        return describe(element, handle, 0)

    def act(self, handle: int, action: ElementAction, value: str | None) -> bool:
        """Do it. True when done; False if the app did not finish answering in time."""
        element = self._element(handle)
        if action in ("invoke", "toggle"):
            error = HIServices.AXUIElementPerformAction(element, "AXPress")
        elif action == "select":
            if _settable(element, "AXSelected"):
                error = HIServices.AXUIElementSetAttributeValue(element, "AXSelected", True)
            else:
                error = HIServices.AXUIElementPerformAction(element, "AXPress")
        elif action in ("expand", "collapse"):
            attribute = "AXDisclosing" if _settable(element, "AXDisclosing") else "AXExpanded"
            error = HIServices.AXUIElementSetAttributeValue(element, attribute, action == "expand")
        elif action == "set_value":
            error = HIServices.AXUIElementSetAttributeValue(element, "AXValue", value or "")
        elif action == "focus":
            error = HIServices.AXUIElementSetAttributeValue(element, "AXFocused", True)
        else:
            raise OSError(f"unknown action {action}")
        if error == _CANNOT_COMPLETE:
            return False
        if error == _INVALID_ELEMENT:
            raise OSError("the element no longer exists")
        if error != _SUCCESS:
            raise OSError(f"the application refused it (Accessibility error {error})")
        return True

    def forget(self, handles: list[int]) -> None:
        with self._lock:
            for handle in handles:
                self._elements.pop(handle, None)

    def text(self, handle: int, limit: int) -> str:
        element = self._element(handle)
        if str(_get(element, "AXSubrole") or "") == "AXSecureTextField":
            raise OSError("password fields are never read")
        value = _get(element, "AXValue")
        if not isinstance(value, str):
            raise OSError("it has no text")
        return value[:limit]

    def table(self, handle: int, max_rows: int, max_columns: int) -> TableData:
        element = self._element(handle)
        rows = list(_get(element, "AXRows") or [])
        if not rows and str(_get(element, "AXRole") or "") not in _TABLE_ROLES:
            raise OSError("it is not a table")
        columns = list(_get(element, "AXColumns") or [])
        headers = []
        for column in columns[:max_columns]:
            header = _get(column, "AXHeader")
            headers.append(
                _cell_text(header) if header is not None else _text(_get(column, "AXTitle"))
            )
        read: list[tuple[str, ...]] = []
        width = len(columns)
        for row in rows[:max_rows]:
            cells = list(_get(row, "AXChildren") or [])
            width = max(width, len(cells))
            read.append(tuple(_cell_text(cell) for cell in cells[:max_columns]))
        return TableData(
            headers=tuple(headers),
            rows=tuple(read),
            total_rows=len(rows),
            total_columns=width,
        )


def _cell_text(cell: Any) -> str:
    """A cell's text: its value or title, or the first text inside it."""
    if str(_get(cell, "AXSubrole") or "") == "AXSecureTextField":
        return ""
    for attribute in ("AXValue", "AXTitle", "AXDescription"):
        text = _text(_get(cell, attribute))
        if text:
            return text
    for child in list(_get(cell, "AXChildren") or [])[:8]:
        text = _text(_get(child, "AXValue")) or _text(_get(child, "AXTitle"))
        if text:
            return text
    return ""


__all__ = ["ROLES", "AXTree", "describe"]
