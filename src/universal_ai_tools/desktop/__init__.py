"""Screen observation and mouse and keyboard input on macOS.

``backend.py`` defines what the tools need from the operating system, ``macos.py``
implements it with Apple's frameworks through PyObjC (Quartz, Accessibility, AppKit),
``png.py`` encodes screenshots, and ``tools.py`` defines the MCP tools and their safeguards.
Nothing here is imported unless ``[screen]`` or ``[input]`` is enabled in the config file.
"""
