# Universal AI Tools plugin for Claude Code

Skills and agents that let Claude Code operate this Mac through the Universal AI Tools MCP
server, which keeps every change behind approval, confined to the workspace folder, and
recorded in the audit log. Claude Code plans and decides; the server only executes.

| Component | What it does |
| --- | --- |
| `skills/mac-operator` | Desktop apps: windows, controls by name, clicks, typing, verification |
| `skills/file-organizer` | Inventory, duplicates, a plan you approve, moves and renames, a report |
| `skills/browser-operator` | Browser tasks via Claude in Chrome, or the desktop tools |
| `skills/autonomous-researcher` | Structured research with real citations |
| `skills/document-creator` | Reports, Word, Excel, PowerPoint, PDF, Markdown, saved in the workspace |
| `agents/desktop-operator` | A GUI specialist limited to the Universal AI Tools tools (no Bash) |
| `agents/research-analyst` | A read-only researcher (web search and fetch, file reading) |
| `.mcp.json` | The Universal AI Tools server, from the installed runtime |
| `hooks/hooks.json` | The Claude Code guard (asks before commands, protects settings, audits) |

## Requirements

The Universal AI Tools runtime must be installed first, from the repository root:
`universal-ai-tools install`, then `universal-ai-tools setup --clients code` (config file,
workspace, permissions). The plugin starts the server and the guard from
`~/.universal-ai-tools/runtime`; without it, the guard's `PreToolUse` hook cannot run and
blocks every tool (it fails closed).

## Install

```bash
claude plugin marketplace add /path/to/universal-ai-tools    # this repository
claude plugin install universal-ai-tools@universal-ai-tools
```

Or try it for one session without installing: `claude --plugin-dir /path/to/universal-ai-tools/plugin`.

Skills are invoked as `/universal-ai-tools:mac-operator` (and so on), or chosen by Claude
from their descriptions; agents as `@agent-universal-ai-tools:desktop-operator`.

## With an existing `setup` registration

`setup` already registers the same server and guard in your user settings. The server is
not started twice: Claude Code connects once to a server with the same command, using the
user-scope entry, so tools keep the names `mcp__universal-ai-tools__*`. The guard hooks do
run twice (Claude Code does not merge a plugin's copy of a hook with your settings' copy):
safe, since both only ask or refuse, but each tool call is recorded twice in the audit log.
