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
| `skills/document-creator` | Reports, Word, Excel, PowerPoint (`create_document`), Markdown, checked with `verify_files` |
| `skills/workflow-runner` | Multi-step tasks across the operators: a plan, tracked steps, checks, recovery, an evidence summary |
| `agents/desktop-operator` | A GUI specialist limited to the Universal AI Tools tools (no Bash) |
| `agents/research-analyst` | A read-only researcher (web search and fetch, file reading) |
| `.mcp.json` | The Universal AI Tools server, from the installed runtime |
| `hooks/hooks.json` | The Claude Code guard (asks before commands, protects settings, audits) |

**Before installing: its hook covers every tool, Bash included** (`hooks/hooks.json`, matcher
`*`). If you have narrowed your own guard to leave Bash out, installing the plugin checks Bash
again through this hook. That is not reconciled yet; do not install the plugin if you keep
Bash out on purpose.

**Tested so far (2026-12-17).** The plugin validates, and Claude Code has started its server and
guard. The research, document, file, and desktop steps were run live by following the skills
without the plugin installed. `browser-operator` has not been run against a real browser, and
there is no record of the two agents being run live.

## Combining the operators

Claude Code plans; each step goes to the skill whose tools fit it. Nothing runs a second
execution path: files only through this server's file tools, apps only through its desktop
tools, websites only through Claude in Chrome (or the desktop app's browser).

| Request | How it runs |
| --- | --- |
| "Find the PDFs, group them into folders, summarize" | file-organizer: `list_files` with `name_pattern: "*.pdf"`, Read for each PDF's content, a plan you approve, `create_directory` and `move_path`, a report with `write_file`. The folder must be the workspace (or inside it). |
| "Research three companies, compare their products, write a report" | autonomous-researcher (WebSearch, WebFetch, research-analyst agents), browser-operator for pages that need a real browser, document-creator to save the report in the workspace. |
| "Open the app, check its state, do the operation" | mac-operator (or the desktop-operator agent): `launch_app`, `list_windows`, `inspect_window`, then actions checked one by one (`verified`, `read_text`, `wait_for`, screenshots). |
| "Read these documents and compare them in a spreadsheet" | workflow-runner: `list_files` with `name_pattern`, `read_document` per file (one that will not open is a failed step, not the end), `create_document` for the .xlsx (with a sheet of the files left out), `verify_files`. |
| "Collect this from these websites into a document" | workflow-runner: one task per site through browser-operator (or WebFetch), each value with its URL, document-creator, `verify_files`. |
| "Find and fix the failing test in this project" | workflow-runner: inspect, edit (Claude Code's Edit in its project, `edit_file` in the workspace), run the tests (Claude Code's Bash under its permissions, or `run_in_sandbox`), report the test output. |

For any multi-step request, the workflow-runner skill keeps the steps in Claude Code's own
task list (completed, failed, skipped, with evidence), checks each output before marking it
done, checks whether a consequential step already took effect before running it again, and
ends with `verify_files` on every deliverable. It is instructions only: Claude Code remains
the only planner.

Every changing step is approved through the server and recorded in the audit log; the
emergency stop and input grants apply to every desktop step.

## Requirements

The Universal AI Tools runtime must be installed first, from the repository root:
`universal-ai-tools install`, then, on a first install only, `universal-ai-tools setup
--clients code` (config file, workspace, permissions; it also installs the guard for every
tool, so answer no to that step if you keep a narrowed guard). The plugin starts the server and the guard from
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
