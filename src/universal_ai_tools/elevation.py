"""Whether this process runs as root.

The server refuses to offer the terminal or input tools from a root process (see
``server.check_privileges``): a command or a keystroke would then carry administrator rights
that the user never granted to the AI. It never asks for elevation itself (no ``sudo``).
"""

from __future__ import annotations

import os


def is_elevated() -> bool:
    """True when the effective or real user is root."""
    return os.geteuid() == 0 or os.getuid() == 0
