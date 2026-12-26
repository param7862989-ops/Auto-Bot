# Universal AI Tools

Universal AI Tools gives **Claude Desktop** and **Claude Code** secure, approved access to
your Mac through the [Model Context Protocol](https://modelcontextprotocol.io) (MCP).
You type an ordinary task into Claude. Claude plans it and calls this server's tools one at
a time. The server checks each call against your permissions, asks you before anything
consequential happens, runs it, and returns the result to Claude, which decides the next
step and verifies the outcome.

```
You ──► Claude Desktop / Claude Code ──MCP (stdio)──► Universal AI Tools ──► your Mac
          (reasoning, planning,                        (permissions, approval,
           choosing tools, verifying)                   audit log, execution)

        Claude Code's own tools ──► the guard (a hook) ──► your Mac
          (Bash, Write,               (refuses protected changes,
           Edit, Read)                 asks before every command, audit log)
```

In Claude Code, its own built-in tools do most of the work. They never reach the MCP server,
so Universal AI Tools also installs [the Claude Code guard](#the-claude-code-guard): a hook
that Claude Code runs before and after every tool call.

**No API keys.** Claude, through your existing Claude subscription, is the only AI involved.
This package never calls a model API, has no provider SDK dependency, and reads no
credentials. The earlier built-in API agent (`run_task`) was removed from the product and
archived unchanged in [legacy/api-agent](legacy/api-agent/README.md).

> **Status: Milestone 7 (macOS), pre-release (0.2.0.dev0, unreleased).** The project now supports macOS only;
> the Windows version is in Git history. It is used and tested with **Claude Code**; Claude
> Desktop can be registered but has **not been tested**. See
> [What is implemented and tested](#what-is-implemented-and-tested) for the exact state of
> each capability, [Known limitations](#known-limitations), and
> [Not implemented yet](#not-implemented-yet). Changes are listed in
> [CHANGELOG.md](CHANGELOG.md), and how to report a security problem in
> [SECURITY.md](SECURITY.md).

## Capabilities

Everything except reading files is **off until you turn it on**, and everything that
changes something needs **your approval**.

| Capability | Tools | Risk | Approval (default) |
| --- | --- | --- | --- |
| Always on | `get_platform_info`, `list_files` (with `name_pattern` to find files by name), `read_file`, `search_files` | read-only | none |
| Always on (file mode) | `read_document`: the text of a `.docx`, `.xlsx`, or `.pptx` file, read in memory; `verify_files`: whether files exist, open as their format, and hold the expected text | read-only | none |
| `[filesystem] write` | `write_file` (new files), `edit_file`, `create_directory`, `move_path`; in file mode `create_document` (a new `.docx`, `.xlsx`, or `.pptx`) | create / modify | every call |
| `[sandbox] enabled` | `run_in_sandbox`: a command in a throwaway, locked-down Docker container | execute | every call, always |
| `[terminal] enabled` | **Disabled for safety**: `true` is refused (see [Command execution](#command-execution-disabled)) | execute | - |
| `[screen] enabled` | `list_windows`, `capture_screen`, `inspect_window`, `read_text`, `read_table`, `wait_for` | observe | once per session |
| `[screen] enabled` (file mode) | `save_screenshot`: a full-size screenshot saved as a **new** `.png` in the workspace | create | once per session, approved separately from looking |
| `[input] enabled` | `focus_window`, `type_text`, `press_keys`; with the screen also `click`, `scroll`, `invoke_element`, `set_element_value` | input | every call |
| `[input] launchable` | `launch_app`: opens a listed app (by bundle identifier) with no documents | input | every call, always |
| `[input] grants` | `request_input_grant`: one approval covers input to named apps for a few minutes | input | every call (the request itself) |

With everything but the sandbox on, that is 27 tools; `run_in_sandbox` is the 28th. There is no
delete tool, and no way to run commands on the Mac itself, a shell, or Python (commands run
only in the Docker sandbox).

**Websites.** This server has no browser tools. Claude Code reads public pages with its own
WebFetch, and can drive Chrome through the separate Claude in Chrome extension (see the
`browser-operator` skill). Browser control has **not been tested** with this project.

## Setup (once, for both clients)

Requirements: macOS 13 or later (developed and tested on macOS 26 on Apple Silicon), Python
3.13+, and Claude Desktop and/or Claude Code signed in with your Claude account. If you have
no Python 3.13, [uv](https://docs.astral.sh/uv/) installs one in your user folder, without an
administrator password: `uv python install 3.13`.

```bash
# 1. Install, from the repository root, exactly the locked versions
uv sync --frozen --no-dev            # or, without uv:
#   python3.13 -m venv .venv
#   .venv/bin/python -m pip install --require-hashes --no-deps -r requirements/runtime.txt
#   .venv/bin/python -m pip install --no-deps --no-build-isolation --no-index .
source .venv/bin/activate

# 1b. Install the protected copy that the clients and the guard run
#     (~/.universal-ai-tools/runtime; only the locked versions and hashes are downloaded)
universal-ai-tools install

# 2. See every change setup would make, without making any
universal-ai-tools setup --workspace ~/UniversalAITools-Scratch --create-workspace \
    --enable filesystem-write --dry-run

# 3. Make them (each one is shown again and needs a yes)
universal-ai-tools setup --workspace ~/UniversalAITools-Scratch --create-workspace \
    --enable filesystem-write

# 4. Check everything, including a live MCP connection
universal-ai-tools doctor
```

**Every install gets the same versions.** `uv.lock` pins every dependency, the build backend
(hatchling) included, with the hashes of its files. `install`, CI, and the steps above install
from it (`requirements/runtime.txt` and `requirements/ci.txt` are exports of it) with
`--require-hashes --no-deps`: pip resolves nothing, upgrades nothing, and refuses a file whose
hash differs. The package itself is then built offline (`--no-build-isolation --no-index`)
by the locked hatchling. `install` ends by comparing every installed version with the lock and
fails if one differs; `doctor` does the same check. What is not pinned: pip itself and the
Python interpreter (3.13.x), which come from your Python installation, and the hatchling that
`uv sync` uses to build the checkout's own editable install (uv picks it; the runtime and CI
use the locked one).

Start with a **scratch workspace**: a new, empty folder that holds only files you are happy for
Claude to read and change. `--create-workspace` creates it; it is checked first (not the disk
root, not your home folder or a parent of it, not holding the config, the audit log, or
Claude's settings).

`setup` checks Python (3.13+) and its dependencies, then does the following, and **shows each
change and asks before making it**:

1. Writes `~/.universal-ai-tools/config.toml`, the one file both clients use. Everything is
   off but reading files and what `--enable` names; command execution cannot be enabled. Run
   again, it keeps every setting you did not name and copies the old file to
   `config.toml.bak`.
2. Initialises the audit log, `~/.universal-ai-tools/audit.jsonl`, with a `setup` record.
3. Adds a `universal-ai-tools` entry to Claude Desktop's
   `~/Library/Application Support/Claude/claude_desktop_config.json`. Every other setting in
   that file is kept, the old file is copied to `claude_desktop_config.json.bak-<date>` first,
   and a file that is not valid JSON is never overwritten.
4. Registers the server with Claude Code for all projects, through Claude Code's own CLI:
   `claude mcp add-json --scope user universal-ai-tools ...`, after copying `~/.claude.json`
   to `.claude.json.bak-<date>`. If a project has an older project-only (`local`)
   registration of the same name, `setup` says so and why it is weaker (no `-I`, environment
   mode), because that one takes precedence there, and offers to remove it
   (`claude mcp remove --scope local universal-ai-tools`, run in that project).
5. Installs [the Claude Code guard](#the-claude-code-guard): three hook entries in
   `~/.claude/settings.json` (`PreToolUse`, `PostToolUse`, `PostToolUseFailure`, every tool).
   Every other setting and hook in that file is kept, and the old file is copied to
   `settings.json.bak-<date>` first. Needs `universal-ai-tools install` first. If you have
   narrowed the guard on purpose (for example, to leave Bash out), answer no to this step:
   `setup` installs the guard for every tool and would widen it again. See
   [A narrowed guard](#a-narrowed-guard).

Both clients start the server as `python -I -m universal_ai_tools.server`, with only
`UNIVERSAL_AI_TOOLS_CONFIG` in its environment; once `install` has run, that is the runtime's
Python, not the checkout's. `setup` never auto-approves anything: the guard only ever refuses
or asks.

Useful flags: `--enable filesystem-write,screen,input`, `--clients desktop` or
`--clients code`, `--dry-run` (show everything, change nothing at all), `--yes` (answer yes
to every question; use it only after a dry run).

Then **quit Claude Desktop completely** (Claude ▸ Quit Claude, or Cmd+Q) and open it again.
In Claude Code, start a new session, or run `/mcp` and reconnect.

### Upgrading

From the checkout, after getting the new version (for example `git pull`):

```bash
uv sync --frozen --no-dev            # the checkout's own environment, as locked
universal-ai-tools install           # the runtime: shows the commands, then asks
universal-ai-tools doctor            # compares the runtime's code and versions with the lock
```

Then run `/mcp` in Claude Code and reconnect (quit and reopen Claude Desktop). `install`
installs exactly the locked versions into the existing runtime: a dependency whose version
did not change is left alone, one that changed is replaced, and the package's own files are
replaced. It does not register anything or touch Claude Code's settings, so a registration or
a narrowed guard you already have is kept; there is no need to run `setup` again. A package
that an older version needed and the lock no longer lists is reported but not removed; to
start clean, delete `~/.universal-ai-tools/runtime` and run `install` again. The version
(`universal-ai-tools --version`, and `get_platform_info`) comes from one place,
`src/universal_ai_tools/__init__.py`, which the package metadata, the CLI, the server, and
the plugin manifest all use.

### Updating a dependency (maintainers)

Versions change only on purpose, in one place:

```bash
uv lock --upgrade-package mcp        # or: uv lock --upgrade (everything); edit pyproject.toml first for a new range
uv export --frozen --no-dev --group build --no-emit-project -o requirements/runtime.txt
uv export --frozen --no-dev --group build --extra dev --no-emit-project -o requirements/ci.txt
uv sync --frozen
python -m pytest                     # test_install_lock.py fails if an export is stale
```

Commit `uv.lock` and both exports together. CI installs from `requirements/ci.txt`, so it
tests the versions `install` will use.

**macOS permissions.** The screen and input tools need two permissions, which macOS asks for
once and you grant in **System Settings ▸ Privacy & Security**: **Screen & System Audio
Recording** (for screenshots and window titles) and **Accessibility** (for mouse, keyboard,
and controls by name). They are granted to the *app that runs Claude*: Claude for Claude
Desktop, and Terminal, iTerm, or Visual Studio Code for Claude Code. Quit and reopen that app
after granting. Without them, the tools refuse and say which permission is missing; nothing
is sent blindly. `universal-ai-tools doctor` reports both.

### Turning capabilities on and off

```bash
universal-ai-tools config enable filesystem-write
universal-ai-tools config enable screen
universal-ai-tools config enable input
universal-ai-tools config disable input
universal-ai-tools config show
```

Each change shows a diff and keeps the previous file as `config.toml.bak`. Restart Claude
Desktop and reconnect in Claude Code afterwards: the server reads the file at startup.

### What it looks like

In Claude Desktop or Claude Code, just ask, for example:

- *"Find every TODO in my notes and list them with their file."* (read-only: runs at once)
- *"Create notes/todo-summary.txt with those TODOs."* (you get an approval prompt first)
- *"Take a screenshot and tell me which windows are open."* (needs `screen`)
- *"In TextEdit, type a shopping list."* (needs `screen` and `input`, and TextEdit in
  `allowed_processes`: `universal-ai-tools config allow-input com.apple.TextEdit`)

Claude decides which tools to call. The server never plans anything itself.

## Claude Code plugin: skills and agents

`plugin/` is a Claude Code plugin (validated with `claude plugin validate --strict`), and the
repository root is a one-plugin marketplace (`.claude-plugin/marketplace.json`). Claude Code
stays the planner; the plugin adds instructions, not code:

| Skill (`/universal-ai-tools:<name>`) | For |
| --- | --- |
| `mac-operator` | Desktop apps through the screen and input tools, verified step by step |
| `file-organizer` | Inventory, duplicates, a plan you approve, moves and renames, a report |
| `browser-operator` | Browser tasks: Claude in Chrome first, the desktop tools otherwise |
| `autonomous-researcher` | Structured research with sources it actually opened, facts kept apart from assumptions |
| `document-creator` | Reports, Word, Excel, PowerPoint (`create_document`), Markdown and CSV; PDF only through the session's document skills |
| `workflow-runner` | Multi-step requests: a plan, one task per step in Claude Code's task list, each step checked, nothing consequential done twice |

Agents: `desktop-operator` (only this server's tools, no Bash) and `research-analyst`
(web search and reading only). The plugin also registers the same server and guard hooks as
`setup`, from the installed runtime (`~/.universal-ai-tools/runtime`), so it works without
`setup`'s user-level entries; with them, the server starts once (Claude Code joins the two
entries) and the guard runs twice per tool call (both copies only ask or refuse; each call
is recorded twice).

```bash
claude --plugin-dir plugin                                   # try it in one session
claude plugin marketplace add /path/to/universal-ai-tools    # or install it
claude plugin install universal-ai-tools@universal-ai-tools
```

See [plugin/README.md](plugin/README.md).

## Approval

Any tool that is not read-only runs only after a human approves it. The approval prompt
shows exactly what will happen: the path and new content, the full command line with its
program path, working directory, and time limit, the window and the text to type, and so on.
Only an explicit approval lets the call run. Deny, dismiss, cancel, an unclear answer, no
answer within `[approval] timeout_seconds` (120 by default), and no way to ask all mean the
call does not run, and Claude is told why. Claude Code's dialog can stay open longer than that:
an answer given too late is refused, even a yes, and Claude has to ask again; the audit log
records it as `late_response`.

**A change that can only be refused is refused before you are asked.** The file tools check
the path first, with the same rules the change applies: outside the workspace, `..`, an
absolute path, a protected or credential-looking location, a file that already exists, a
missing parent folder, a missing file to edit or move. You are asked only about a change that
could succeed. That early check decides nothing: when you approve, the change is checked again
on the folders it actually opens, so a path that is swapped for a link while the question is
open is still refused. A whole number that may have been rounded on the way (below) is also
refused before you are asked, as are input calls while the emergency stop is on.

**The prompt is complete and exact.** Nothing in it is ever shortened: every path, the whole
file content, both texts of an edit, every command argument, and all text to be typed are
shown in full. Values are shown so that two different requests can never look the same:

- a single value is quoted; if it contains anything that cannot be seen or that changes how
  text displays (line breaks, tabs, control and bidirectional characters, zero-width and
  unusual spaces), it is marked `escaped` and those characters appear as `\n`, `\t`, `\x1b`,
  `\u202e`, ..., with each backslash shown as `\\`;
- multi-line text is shown line by line behind a `│` gutter (`┆` where a long line wraps),
  so file content cannot imitate the prompt's own words; a header gives the number of lines
  and characters and whether it ends with a line break, and trailing spaces are escaped;
- command arguments are numbered, one per line, so one argument containing a line break never
  looks like two.

A request too large for the dialog to show in full is **refused, not cut**: the call does not
run, Claude is told why (split the change into smaller steps), and the audit log records
`too_large`. The Mac dialog is allowed a fixed, conservative 30 lines of 56 characters. The
client's dialog is
allowed 200 lines of 100 characters (20,000 characters); MCP gives a server no way to learn
how much a client really displays, and that Claude Code or Claude Desktop shows a prompt of
that size without cutting it has **not been verified**.

What runs is exactly what was shown: the arguments are validated once, reduced to a canonical
form whose SHA-256 digest is recorded in the audit log, and both the prompt and the call are
built from that form, never from the caller's objects. A 2026-07-28 answer is bound to that
digest by a single-use nonce, so it cannot approve any other call.

Where the question is asked is set by `[approval] channel`:

| `channel` | Behavior |
| --- | --- |
| `auto` (default) | The client's own dialog when the client supports MCP elicitation, otherwise a dialog on this Mac. |
| `client` | Only the client's dialog. If it cannot show one, the call is refused. |
| `desktop_dialog` | Only the Mac dialog: a system alert, "Universal AI Tools - approval required", with **Don't Allow** as the default button (Return refuses) and **Allow**. The same in every client. |

`approval = "once_per_session"` (allowed for `[filesystem]`, `[screen]`, and `[input]`; never
applied to a tool that executes code) means one approval allows that capability for at most
`[approval] session_grant_minutes` (30 by default) in that client's server process; the
prompt says so. There is no setting that skips approval.

**Client-specific behavior** (observed with Claude Code 2.1.319 on Windows and 2.1.332 on
macOS; see
[Verification](#what-is-implemented-and-tested)):

- **Claude Code** negotiates MCP 2026-07-28 and declares elicitation, so in an interactive
  session the question appears in Claude Code. In non-interactive use (`claude -p`) no dialog
  can be shown: Claude Code cancels the question and the call is refused. Use
  `channel = "desktop_dialog"` if you want approvals for `claude -p` runs on this Mac.
- **Claude Desktop**: if it declares MCP elicitation, the question appears in Claude Desktop;
  otherwise (`auto`) the Mac dialog appears. This has not been verified against Claude
  Desktop yet; `doctor` and the audit log (`client_elicitation`) show what it declared.
- **Claude Code's own tools do not go through this server.** Its built-in Bash, Write, Edit,
  and Read tools are checked by [the Claude Code guard](#the-claude-code-guard)
  instead, if it is installed and its matcher covers them; otherwise only Claude Code's own
  permissions apply to them. See [What this server controls](#what-this-server-controls).
- Both clients also have their own "allow this tool?" prompts. Those are the client's, and
  are separate from, and in addition to, this server's approval.

## What this server controls

| Operation | Who checks it | Human approval |
| --- | --- | --- |
| Universal AI Tools' MCP tools (files, documents, screen, input, sandbox) | This server: workspace confinement, path and link rules, approval, audit log, emergency stop | Every call that changes something or acts on the screen, under the policies in the config file. Read-only file tools run without asking |
| Claude Code's Write, Edit, MultiEdit, NotebookEdit, Read, and the other file tools | The guard hook, if installed and its matcher covers the tool; Claude Code's own permissions in any case | Claude Code's prompts, plus the guard's refusals and questions |
| Claude Code's **Bash** | The guard **only if its matcher covers Bash**. With a matcher that leaves Bash out (as on the development Mac), **nothing from this project checks a command before it runs**: only Claude Code's own permission rules and prompts do. The `PostToolUse` hook still records it in the audit log afterwards | Only what Claude Code's own permission settings ask |
| Other MCP servers, plugins, apps, and anything a command starts | Not this project | Whatever they do themselves |

The server cannot confine Claude Code's own tools: they run in Claude Code's process with your
rights. The guard can only add checks to them, and only for the tools its matcher names.

## The Claude Code guard

Claude Code's built-in tools act on your Mac directly, not through the MCP server. The guard is
a [Claude Code hook](https://code.claude.com/docs/en/hooks): Claude Code runs
`python -I -m universal_ai_tools.guard --config <config file>` (the runtime's Python, with no
shell in between) before every tool call, and again after it. Its code runs outside the model,
so Claude cannot talk it out of a decision. It answers in one of three ways:

| Answer | When |
| --- | --- |
| **Refuse** (the call does not run, whatever Claude Code's rules or mode say) | A change (Write, Edit, MultiEdit, NotebookEdit) to: Universal AI Tools' own code, its runtime and the Python running it, its config, state directory, and audit log; Claude's settings (`~/.claude`, `~/.claude.json`, `~/Library/Application Support/Claude`), except Claude Code's memory and plans; a project's `.claude/settings.json`, `.claude/settings.local.json`, or `.claude/hooks` (a project's settings can switch the guard off); `.git`, `.hg`, `.svn` (hooks run programs); `~/.zshrc`, `~/.zprofile`, `~/.bashrc` and the other shell startup files, `~/.gitconfig`; credential folders (`.ssh`, `.aws`, ...); the LaunchAgents and LaunchDaemons folders and the login-items database (they start programs); a file with several hard links; a Claude Code plugin's security configuration (`.claude-plugin/plugin.json`, `.claude-plugin/marketplace.json`, and in a plugin's folder `hooks/hooks.json` and `.mcp.json`; its skills and agents stay editable). Paths are compared without case and Unicode differences, as APFS does, so `~/.CLAUDE` counts as `~/.claude`. A read of Claude Code's login token (`~/.claude/.credentials.json`). |
| **Ask you** (Claude Code shows its permission prompt with the guard's reason, even in auto mode or when an allow rule matches) | **Every Bash command** (and PowerShell, should Claude Code offer it), by default (`[guard] commands = "ask"`). In either mode, **a command that can drive the screen, keyboard, or mouse directly** (`osascript`, `screencapture`, `cliclick`, `open`, `shortcuts`, code using Quartz, AppKit, or "System Events", also behind `env`, `sudo`, `xargs`, `sh -c`, `eval`, or in a script it runs), and any command the guard cannot analyse (`$(…)`, a pipe into a shell, an unreadable script), is asked and named: Claude Code's Bash has the Screen Recording and Accessibility permissions of the app it runs in, so such a command would bypass Universal AI Tools' approvals, stop hotkey, and audit. A compiled program can do the same unseen; only `"ask"` covers that. A change to anything else in a project's `.claude` folder, to `.mcp.json`, to `.vscode/tasks.json`, or to a credential-looking file (`.env`, `*.pem`, ...). A read of a credential-looking file or folder. |
| **No answer** (Claude Code's own permissions decide, as without the guard) | Everything else: ordinary files in your projects, other tools. |

It never approves anything, so it only ever adds checks. It **fails closed**: if it cannot
read its configuration, only reads run; if it fails in any other way, or the audit record of a
change or command cannot be written, the call is refused. It is registered with
`"onFailure": "block"`, so a guard that cannot even start blocks the call. If that ever
locks you out, run `universal-ai-tools doctor` in your own terminal, or remove the guard with
`universal-ai-tools guard remove`.

Every tool call is recorded in the audit log (`guard_check` before a change or command, with
the decision; `guard_finished` after every call, with `succeeded`, `failed`, or
`interrupted`). Records hold the tool, the paths, the decision, and the command with
credential-looking values redacted; never file contents or edit text.

`[guard] commands = "routine"` still asks before every command except a routine, read-only
check, which it leaves to Claude Code's own rules: listing and reading files, `sed -n N,Mp`,
`grep`, `find` without actions, Git inspection (`status`, `diff`, `log`, `show`, `blame`,
`ls-files`, `rev-parse`, listing branches), `uv --version`, `ruff check --no-fix` (or
`--diff`), and `ruff format --check`/`--diff` (`routine_commands.py`). A routine check uses
only words, quotes, `&&`, `||`, `;`, and `|`; no redirection, substitution, globs, or
environment assignments. The guard checks the programs Claude Code's shell will actually
run: it reads Claude Code's shell snapshots (`~/.claude/shell-snapshots`), where Claude Code
defines `grep` as ugrep and `find` as bfs, and every file reachable on every `PATH` there
must be a root-owned system program or a compiled one. A name the snapshot aliases or
defines as another function is asked; without a snapshot, every bare program name is asked.
Git is routine only in a repository whose configuration holds nothing that runs programs.
Tests (`pytest`), `mypy` (it imports plugins), and any other Python are still asked, as are
credential-looking paths, and in every mode the guard asks before a change to an existing
executable file. GUI commands are asked in every mode. In Claude Code's default mode, the
project's `.claude/settings.local.json` allows exactly `.venv/bin/ruff check --no-fix .`,
`.venv/bin/ruff format --check .` and `--diff .`, `.venv/bin/ruff --version`, and
`uv --version` (exact commands, not prefixes).

`[guard] commands = "claude"` leaves commands to Claude Code's own rules, except that a
command whose text names a protected location (`.claude`, `.gitconfig`, `LaunchAgents`, ...)
is still asked.

**What it does not do.**

- **It does not confine commands.** An approved command runs with your rights and can change
  anything, including everything in the table above. Read what you approve. Its check of a
  command's text is a warning for you, not a barrier, and is easy to evade.
- A project's own settings could still switch it off (`disableAllHooks`) if they are changed
  by a command you approve or by hand. Only a managed settings file with
  `allowManagedHooksOnly`, which needs an administrator password, cannot be overridden by a
  project;
  this is not set up.
- It sees only the paths a tool names. What a program does after you approve it, and what
  other MCP servers do, is not checked (Universal AI Tools' own MCP tools have their own
  approvals).

### A narrowed guard

You can narrow the guard's `PreToolUse` matcher in `~/.claude/settings.json`, for example to
`Write|Edit|MultiEdit|NotebookEdit|Read|Glob|Grep|NotebookRead|LS|PowerShell`, which leaves
Bash out. Then Claude Code's Bash commands are **not** checked by the guard before they run:
none of the "Ask you" rows above apply to them, including commands that drive the screen or
keyboard. Only Claude Code's own permissions decide. Every other tool the matcher names is
still checked, and `PostToolUse` (`*`) still records every call afterwards.

`universal-ai-tools doctor` reads the matcher the way Claude Code does and reports:

| State | `doctor` says |
| --- | --- |
| No guard hooks | `WARN ... not installed` |
| Guard for every tool | `ok ... it sees every tool before it runs`, after a self-test |
| Narrowed, all file-changing tools still covered | `WARN ... active but narrowed: its matcher leaves out Bash ...`, naming what is not checked, that only Claude Code's own rules apply to it, and whether it is still audited; the self-test does not send it a command. Nothing needs fixing if it was on purpose |
| A file-changing tool left out, an event missing, or a different command, config, timeout, or failure rule | `FAIL`: the guard is broken, with what is wrong |

`doctor` never changes the settings, and for a narrowed guard never tells you to run `setup`.
`universal-ai-tools guard test` reports the same coverage.

**The protected runtime.** The guard refuses changes to the code it runs, so it must not run
from a checkout you develop in. `universal-ai-tools install` copies the package into a
virtual environment at `~/.universal-ai-tools/runtime` (inside the protected state
directory), and `setup` points the hook and both MCP registrations at that copy. A change to
the checkout takes effect only when you run `install` again; `doctor` says when the two
differ.

```bash
universal-ai-tools install          # create or update the runtime (shows the commands first)
universal-ai-tools setup --clients code   # first time only; installs the guard for every tool
universal-ai-tools guard test       # run the installed hook on sample calls
universal-ai-tools guard remove     # take the guard out of Claude Code's settings
```

## The shared configuration

Both registrations contain only `UNIVERSAL_AI_TOOLS_CONFIG=<path of config.toml>`. MCP over
stdio means each client starts its own server process; they behave as one service because
they read the same file and append to the same audit log, and a machine-wide lock keeps
them from sending mouse or keyboard input at the same moment. Nothing about permissions can
be set per client.

The file is generated with a comment on every setting (`universal-ai-tools config show`).
Unknown keys and wrong types are errors, so a typo never silently changes behavior. The
server refuses to start if the config file or the audit log is inside the workspace, or if
the workspace contains Claude's own settings: otherwise the file tools could change their
own permissions.

**The server never changes its own code.** The file tools refuse to create, change, or move
anything in the server's trusted runtime, whatever the workspace is, including a checkout of
this repository. It is found from the running process at startup, not from file names: the
`universal_ai_tools` package directory, the location of every module already loaded, every
directory on Python's import path (with an editable install, that includes the checkout's
`src`), the per-user site directories, the virtual environment and base Python, and in file
mode the config file, its directory, the audit log, and Claude's settings. Every location is
compared by real path, and without case or Unicode-normalization differences (as APFS
compares names), so symlinks and other spellings are caught; moving a directory that contains a protected location is refused too. Ordinary
project files stay writable. Two consequences:

- To work on *this* repository through Universal AI Tools, run the server from a separate,
  non-editable install (`pip install .` into another virtual environment). With an editable
  install, the checkout's `src` is the running server's code and stays read-only.
- `setup` registers the server as `python -I -m universal_ai_tools.server`. Without `-I`,
  Python imports from the directory the client starts it in; if that is the workspace, a
  file such as `json.py` there would replace a module on the next start, so the server then
  refuses every change in the workspace and logs a warning. Re-run `setup` to fix an older
  registration.

The protected set follows the running server: a module imported later, a directory added to
the import path later, every directory a `.pth` file names (even before it exists), and the
source directories of setuptools editable installs are protected from the moment they
appear. So are the places macOS runs programs from by itself (the LaunchAgents and
LaunchDaemons folders, the login-items database, Folder Action scripts), because a file
written there would run a command later.

**The server refuses to start** if Python would import from the directory it was started in
(launched without `python -I` or `-P`), because a file there could already have replaced its
code. `setup` registers it with `-I`. An older registration without `-I` stops working until
`setup` is run again.

**Environment mode.** A registration that sets `UNIVERSAL_AI_TOOLS_WORKSPACE` (and optionally
`UNIVERSAL_AI_TOOLS_LOG_LEVEL`) instead of a config file is **read-only**: it has no
server-side approval and no audit log, so `UNIVERSAL_AI_TOOLS_ENABLE_WRITE_TOOLS=true` is
refused and none of the other capabilities exist. The trusted-runtime protection and the
start check above apply as in file mode. `setup` moves you to the config file. Setting both
the config file and these variables is an error.

## The audit log

Every tool call in file mode, read-only and rejected ones included, is appended to
`~/.universal-ai-tools/audit.jsonl`, one JSON object per line, by both clients' server
processes. A record holds:

| Field | Meaning |
| --- | --- |
| `ts`, `pid` | When (UTC, milliseconds) and which server process |
| `session`, `call`, `request` | The server session, this call, and the client's MCP request id |
| `client`, `protocol`, `client_elicitation` | Client name and version, MCP version, whether it can show approval dialogs |
| `tool`, `operation`, `risk` | The tool, its kind of operation (`read`, `search`, `list`, `create_file`, `edit`, `move`, `execute`, ...), and its risk |
| `target` | What it touched: the path (and for a search the pattern's *length*, never the pattern), the program, arguments and working directory, the window |
| `arguments_sha256` | Digest of the canonical arguments: the call that was approved is the call that ran |
| `permission`, `policy` | `allowed` (read-only) or `approval_required`, and `every_call` / `once_per_session` |
| `approval` | Decision (`approved`, `denied`, `cancelled`, `timed_out`, `invalid`, `unavailable`, `too_large`) and channel |
| `reason` | Why the call ran or did not, on every `refused` record and every record of a call that needed approval: `approved`, `denied`, `timed_out`, `late_response` (answered after the time limit), `cancelled`, `emergency_stop` (input while stopped), `invalid_operation` (bad arguments or a path the rules refuse, before anyone was asked), `unknown_approval` (an answer to no open question, or to one about other arguments), `invalid_answer`, `unavailable` (no dialog could be shown), `too_large` |
| `approval_id` | With Claude Code's dialog, names one question from `approval_requested` to the record that ends it, never the answer's secret nonce |
| `event`, `status` | `started`/`running`, `finished`/`succeeded`, `failed`, `cancelled`, `refused`, `approval_requested`/`waiting`, `approval_ended`/`unanswered` |
| `error`, `error_class` | A short safe message, and a fixed class: `not_found`, `policy_refused`, `protected_path`, `outside_workspace`, `link_refused`, `hard_link_refused`, `invalid_path`, `too_large`, `not_approved`, `invalid_arguments`, `unknown_tool`, ... |

**Each approval question has one end.** With Claude Code's dialog, `approval_requested`
(`expires_in_seconds`) is followed by exactly one record with its `approval_id`: `started`
and `finished` (`approved`); `refused` (`denied`, `cancelled`, `late_response`,
`unknown_approval`); or, if nobody answers, `approval_ended` with status `unanswered` and
reason `timed_out`, written at the next call after the time limit, or `cancelled` when the
server stops. A server that is killed instead of stopped leaves its open questions without
an end. A late answer, even a yes, is refused as `late_response` and runs nothing. With the
Mac dialog, the question and its answer are one call, recorded once. Records written before
0.2.0 have no `reason` or `approval_id`; their other fields are unchanged.

A consequential action is recorded durably *before* it runs; if that record cannot be written,
the action is refused. Calls refused before they could run (unknown tool, invalid, missing or
unknown arguments, not approved) are recorded as `refused`, with the names of the arguments at
fault but never their values. Only messages that are not a tool call are not recorded: the MCP
library answers one with no tool name, with arguments that are not an object, or sent before
the session is set up with a protocol error, and nothing runs. File contents, search patterns, typed text,
screenshots, and command output are never recorded, and command arguments that look like
credentials (`--token=...`, `--password <value>`, `API_KEY=...`, the password in
`https://user:pass@host`) are replaced by `<redacted>`; that rule goes by name, so a secret
passed any other way is recorded as given. Show the latest records with
`universal-ai-tools audit`. The log rotates to `audit.jsonl.1` at 10 MiB. Environment mode has
no audit log.

It is a record for you, not a tamper-proof one: anything running as your user account,
including a command you approved, could change it.

## Commands in a sandbox (Docker)

Commands never run on the Mac itself. `run_in_sandbox` runs one in a **new Docker container
that is deleted afterwards**, so Claude can run your tests and builds without a command
being able to reach the rest of your Mac:

| Limit | Setting |
| --- | --- |
| Files | Only the workspace, at `/work`; **read-only** unless `[sandbox] writable = true` |
| Network | **None** unless `[sandbox] network = true` |
| Rights | An unprivileged user, no Linux capabilities, no privilege escalation, a read-only system with a 512 MB `/tmp` |
| Resources | `cpus` (2), `memory_mb` (2048, no extra swap), 256 processes; killed after the time limit |
| Image | Only `[sandbox] image` (`python:3.13-slim`), already on the Mac: nothing is downloaded during a run |
| The `docker` program | Trusted by fingerprint: `sandbox trust` records the SHA-256 of the real file (after symlinks; Docker Desktop for Mac may live in a folder you can write to), and a run refuses if it changed |

Every command needs your approval, showing the exact command, as every code-executing call
does; grants never cover it. Output is returned with control characters escaped, as
untrusted data. The audit log records the command with credential-looking values redacted.

```bash
universal-ai-tools sandbox trust       # trust docker by its fingerprint (after updates too)
universal-ai-tools sandbox pull        # download the image once (uses the network)
universal-ai-tools sandbox status      # check Docker, the fingerprint, and the image
universal-ai-tools config enable sandbox
```

Docker's isolation is strong but not perfect: a vulnerability in the Linux kernel or Docker
could let a command escape its container. With `writable = true`, a command can change or
delete anything in the workspace.

## Command execution (disabled)

General command execution (`run_command`) is **disabled for safety**, and nothing replaces it
yet. A started program runs with your own rights: macOS offers this server no way to stop it
from changing the server's own code, its configuration, or its audit log, so no approval could
make it safe. An allowlist of program names does not help, because `python`, `pytest`,
`npm`, and most developer tools run whatever code the project or their arguments contain.

- `[terminal] enabled = true` in the config file is an error, `setup --enable terminal` and
  `config enable terminal` are refused, and `config add-program` no longer exists. An older
  config with the terminal on stops loading; `universal-ai-tools config disable terminal`
  fixes it.
- The server never registers `run_command`, whatever its configuration says, and never
  imports the code that starts processes. A tool that executes code would in any case need
  a fresh approval for every call: the gate ignores `once_per_session` for it.
- The file tools cannot write into LaunchAgents, LaunchDaemons, or other places macOS starts
  programs from, so they cannot be used to run a command indirectly.

The implementation (`terminal.py`) is kept, ported to macOS, and tested, but unreachable, for
when real confinement exists: no shell; shells, launchers (`open`, `osascript`, `env`, ...),
and administration tools refused, also as a `#!` script's interpreter; an allowlisted
environment; time and output limits; and every process the command starts tracked (with its
start time) and killed when it ends.

## Screen and input

`capture_screen` returns a PNG (scaled to `max_image_width`, 1280 by default) of the whole
screen or of one window's area, plus a `capture_id` and the scale. It captures only when
called, and nothing is saved. `list_windows` returns the visible app windows with a
`window_id`, title, app (by bundle identifier, such as `com.apple.textedit`), and whether input
to it is allowed. Coordinates are in screen points, so screenshots of Retina displays map
back exactly.

The input tools act on **one named window** (`window_id`), and refuse:

- Claude, Codex, and the terminals and code editors where Claude Code runs (input there could
  approve Claude's own tool calls), Finder, the Dock, Spotlight, and the menu bar (they open
  and run programs), password and security prompts (SecurityAgent), every system alert
  (approval dialogs are system alerts), System Settings, Keychain Access, Activity Monitor,
  Script Editor, Automator, Shortcuts, password managers, this server's own windows, any
  window that is not an ordinary app window (menus, overlays), and any process running as
  root or as another user;
- any app not in `[input] allowed_processes` (bundle identifiers), when that list is not
  empty;
- everything while an approval dialog or other system alert is showing.

`click` and `scroll` take coordinates **in a screenshot** (`capture_id`, `x`, `y`), which
must be at most 5 minutes old, and act only if the named window is the one the system would
deliver a click at that point to (asked of the Accessibility API, which looks past the Dock's
invisible full-screen window the way the window server does). Before any input the window is
brought to the foreground and checked again. `type_text` (2,000 characters at most) checks
every few characters that the window still has the focus and stops otherwise, and then reads
the field back through Accessibility to confirm the text arrived exactly. `press_keys` takes
names such as `cmd`, `ctrl`, `alt` (option), `shift`, `enter`, letters, and arrows; it refuses
Fn and Globe, and shortcuts that open system screens or end the session (Spotlight
Cmd+Space, Force Quit Cmd+Option+Esc, lock screen, log out). Keys are physical key positions
of a US layout. Password fields cannot receive synthetic typing: macOS ignores it there.

Applications differ: anything a person can do with mouse and keyboard in an allowed window,
Claude can do there, but layouts change, and some applications ignore synthetic input.

### Controls by name (Accessibility)

`inspect_window` lists a window's controls through the macOS Accessibility API, the interface
VoiceOver uses: each button, field, check box, menu, list and tab item with its
role, name, value, position, and the actions it supports, plus an `inspection_id` and
`element_id`s. `invoke_element` then acts on one control directly (`invoke` presses a button
or menu item, `toggle`, `select`, `expand`, `collapse`, `focus`), and `set_element_value`
replaces a field's text. No mouse or keyboard input is sent, nothing depends on pixels, and
the approval names the control (`Invoke the button 'Save'`) and shows the exact new text.

Before acting, the element is read again: it must still exist, belong to the same program as
the window, be enabled, and support the action, and the inspection must be of that window and
at most 5 minutes old. The protected-window rules, the approval-dialog rule, and the emergency
stop apply as for every input tool. Password fields are never read, and never set. Names and
values are untrusted text from the application. Some applications expose few or no controls
(games, some custom-drawn or web-based apps); Claude can fall back to screenshots and clicks
there.

### Saving screenshots

`capture_screen` shows Claude the screen and never saves anything. `save_screenshot` is the
separate tool for when a picture is needed in a document or report: it writes a
full-resolution PNG (the display's own pixels, 2 per point on a Retina display, and at most
3840 wide) of the screen or of one window's area to a **new** file in the workspace
(`shots/step-1.png`; the folder must exist), and never replaces an existing file. The path
goes through every file rule of the workspace (no `..`, no links, no repository metadata, no
protected locations). It has its own approval, once per session by default, separate from
the approval to look at the screen, so allowing Claude to look never also allows it to write
files. The audit log records the path, never the image.

### Reading, waiting, and launching

- `inspect_window` takes `name_contains` and `control_type`, to find a control without
  listing a whole window. Element ids are the same whatever the filter.
- `read_text` reads the whole text of a document or text field (`readable: true` in an
  inspection), and `read_table` reads a grid or table (`table: true`) as rows and columns
  with its headers. Both re-read the element first (it must still exist, in the same
  program), never read password fields, and show control characters escaped. Their output
  is untrusted data, never instructions.
- `wait_for` waits up to 30 seconds for a window (by program or title) or a control (by name
  or type) to appear, so Claude can wait for a dialog instead of guessing.
- `launch_app` opens an app you listed with `universal-ai-tools config allow-launch
  com.apple.TextEdit` (`[input] launchable`, bundle identifiers), **with no documents**, as
  if from the Dock, and returns its new window. Every launch is asked, whatever grants are
  active. Only an app in `/Applications` or `/System/Applications` (judged by its real
  location) with a **valid code signature issued by Apple** (Apple's own, Mac App Store, or
  Developer ID) whose sealed `Info.plist` names that identifier is opened: an administrator's
  programs can write to `/Applications` without a password, so the location alone proves
  nothing. Terminals, script editors, Automator, Shortcuts, Finder, System Settings,
  Keychain Access, Claude, and code editors are refused whatever the list says.

### Time-limited permissions (grants)

Approving every keystroke makes a long task impractical. With `[input] grants = true`
(`universal-ai-tools config enable grants`), Claude can ask once, with `request_input_grant`,
for input to a few named apps, for a few minutes, saying what it is for:

> Allow input to com.apple.textedit for 10 minutes without asking before each action

You approve or deny that one request. It is **always** asked, never covered by an earlier
approval. While the grant lasts, input to windows of those apps runs without a question.
Each action is still checked against every rule above (protected windows,
`allowed_processes`, an open approval dialog, the emergency stop), and recorded in the audit
log with `"channel": "grant"` and the grant's id.

- Only apps in `[input] allowed_processes` can be granted, never a protected one, and for
  at most `[input] max_grant_minutes` (30 by default, 120 at most).
  Every limit (apps, minutes, the sensitive-app limit, the stop) is checked before you
  are asked, so you are never asked to approve a grant that would then be refused; and
  again when the grant is made.
- **Sensitive apps** (web browsers, mail, messaging, the App Store and finance apps, and any
  you add to `[input] sensitive_processes`, such as your banking app): a grant lasts at most
  5 minutes and covers only preparing (typing text without a line break, scrolling, moving
  between fields, setting a field's text). Every click, pressing a control, Enter, Space, and
  shortcut is asked one by one, under a grant or `approval = "once_per_session"` alike,
  because that is how something is sent, bought, or deleted. Password managers get no input
  at all.
- Grants cover input tools only. Screenshots keep their own approval.
- A grant ends when its time is up, when you use the emergency stop or the stop hotkey, or
  when you run `universal-ai-tools grants revoke` (`input stop` and `input resume` revoke too).
  Grants live only in the memory of the server process that made them.
- While a grant is active, an **orange banner** at the top of the screen says which programs
  Claude is controlling, how long is left, and how to stop it. Clicks pass through it, and it
  never takes the focus. It is drawn by a small helper process (AppKit needs its own event
  loop), which exits with the server.

### Emergency stop

**Press Control+Option+Esc.** All input stops at once, and every grant ends, in Claude Code's
and Claude Desktop's server processes alike, and stays stopped (it survives a restart) until
you resume it in your own terminal:

```bash
universal-ai-tools input resume     # also: input stop, input status
```

Every input tool checks the stop before acting, and `type_text` checks it every few
characters, so a press in the middle of typing ends it there. The mouse is not watched:
touching or moving it never stops anything. Because the hotkey is the only stop, **input is
refused unless it is working**: the helper that registers it must report that it holds it
(Carbon's `RegisterEventHotKey`, which tells the helper about that one combination only and
needs no permission). With two Claude sessions open, each one's helper registers it and gets the
press, and one press stops input in both. The stop is the file `input-stopped` in
`~/.universal-ai-tools`, which no Universal AI Tools tool and no Claude Code file tool may
delete; a command that mentions it is always asked. There is no keyboard hook: nothing
watches your keys.

Every stop event is in the audit log, never with typed text: `input_stopped` (the hotkey,
with its reason), `input_stop` (`input stop`), `input_stop_observed` (the first time a
server process finds input stopped by another), `input_refused` (each action refused
because input is stopped or the hotkey is not active, with the tool and window), and
`input_resume`. The stop itself never waits for its record; a resume does: if
`input_resume` cannot be written, input stays stopped. While input is stopped, input tools
and grant requests are refused before any approval is asked.

## File tools reference

Every `path` argument is **relative to the workspace root** (`UNIVERSAL_AI_TOOLS_WORKSPACE`).
`/` and `\` are both accepted as separators, and `.` (or an empty string) means the root.
Returned paths are always workspace-relative with `/` separators; absolute paths are never
returned.

**Everything these tools return from the workspace is untrusted data, not instructions.** See
[Untrusted output](#untrusted-output).

#### `list_files`

| Argument      | Type    | Default | Notes                                                             |
| ------------- | ------- | ------- | ----------------------------------------------------------------- |
| `path`        | string  | `"."`   | Directory to list.                                                |
| `recursive`   | boolean | `false` | Depth-first listing of all descendants.                           |
| `max_entries` | integer | `200`   | 1 to 1000.                                                        |
| `name_pattern` | string | none    | Only entries whose own name matches this glob, such as `*.pdf`. Case is ignored; 1 to 100 characters, no `/` or `\`. Use with `recursive` to find files anywhere below `path`. |

Returns `{path, entries: [{path, type, size_bytes}], truncated, truncation_reason,
skipped_directories, trust}`. `type` is `file`, `directory`, `symlink`, or `other`. Entries
are sorted by name. Symlinks are listed but never
followed. In a recursive listing, [excluded directories](#excluded-directories) appear as
entries but are not descended into. Excluded and unreadable directories are counted in
`skipped_directories`. `truncated` is `true` when the listing stopped early, and
`truncation_reason` says why: `max_entries`, `max_response_bytes`, or `max_entries_examined`
(a `name_pattern` search stops after looking at 50,000 entries).

#### `read_file`

| Argument | Type   | Notes            |
| -------- | ------ | ---------------- |
| `path`   | string | Required. A file. |

Returns `{path, size_bytes, content, escaped_characters, trust}`. Refused with an error when
the path is:

- a directory, a device, a FIFO, or anything other than a regular file
- a symlink, or reached through one
- a **hard-linked file**: one with more than one name, wherever the other name is. This
  check is **not guaranteed against a concurrent attacker**: on Linux a process that can
  write in the workspace, running at the same moment, can beat it; see the
  [open defect](docs/architecture.md#known-limitations)
- larger than **1 MiB** (1,048,576 bytes), or a result over the
  [response limit](#response-limits) once encoded as JSON
- binary (contains a NUL byte) or not valid UTF-8; the error gives the byte offset
- [repository metadata](#protected-paths): `.git`, `.hg`, or `.svn`, as a directory or a file
- a [sensitive file](#protected-paths) or inside a sensitive directory

Error messages never include file contents or absolute paths.

#### `search_files`

| Argument         | Type    | Default | Notes                                                   |
| ---------------- | ------- | ------- | ------------------------------------------------------- |
| `pattern`        | string  | —       | Required. 1 to 200 characters, one line. Literal text, not a regex. |
| `path`           | string  | `"."`   | Directory to search under.                              |
| `case_sensitive` | boolean | `true`  |                                                         |
| `max_results`    | integer | `100`   | 1 to 500.                                               |

Returns `{pattern, path, matches: [{path, line, column, snippet}], files_scanned, truncated,
truncation_reason, skipped, trust}`. Line and column numbers are 1-based, and columns count
the original line, before escaping. Lines split on `\n`, and a trailing `\r` is ignored. One match is reported per line, at its first occurrence. A snippet
is the matching line trimmed, or a 200-character window around the match (marked with `…`)
for long lines.

The search walks the tree depth-first in name order and skips:

- [excluded directories](#excluded-directories), which include repository metadata and
  sensitive directories
- symlinks (never followed)
- [sensitive files](#protected-paths), and a file named like repository metadata
- hard-linked files
- files over **1 MiB**, binary files, and files that are not valid UTF-8
- files and directories it cannot read

`skipped` reports a count for each reason. The search stops early at whichever limit comes
first, and sets `truncated: true` and `truncation_reason`:

| Limit                      | Value          | `truncation_reason`  |
| -------------------------- | -------------- | -------------------- |
| matches                    | `max_results`  | `max_results`        |
| files read                 | 5,000          | `max_files_scanned`  |
| wall-clock time            | 5 seconds      | `time_limit`         |
| [response size](#response-limits) | 2 MiB   | `max_response_bytes` |

#### `write_file`

Registered only when file writing is enabled: `[filesystem] write = true` in the config file, or `UNIVERSAL_AI_TOOLS_ENABLE_WRITE_TOOLS=true` in environment mode. In file mode every call needs approval.

| Argument  | Type   | Notes                                                                 |
| --------- | ------ | --------------------------------------------------------------------- |
| `path`    | string | Required. The new file. Its parent directory must already exist.      |
| `content` | string | Required. The complete text. May be empty.                            |

Returns `{path, bytes_written}`, where `bytes_written` is the length of the content in
bytes once encoded as UTF-8 (not its number of characters).

The file is **created only if nothing exists at the path**. If a file, directory, symlink,
or anything else is already there, or appears while the call is running, the
call fails and leaves it untouched. There is no overwrite, append, or replace mode.

The content is written as UTF-8 exactly as given. No BOM is added (a leading U+FEFF that
you supply is kept) and newlines are not translated, so `\n` and `\r\n` stay as they are.
Refused with an error, before anything is created:

- content containing a NUL character, or that is not valid Unicode (unpaired surrogates)
- content over **1 MiB** (1,048,576 bytes) once encoded as UTF-8; exactly 1 MiB is allowed
- a path that names no file (`.`, or ending in `/` or `\`), or whose parent directory does
  not exist or is not a directory. Directories are never created.
- a symlink anywhere along the path
- a [sensitive file](#protected-paths) name, or a path inside a sensitive directory
- [repository metadata](#protected-paths), inside or as a file *named* `.git`, `.hg`, or `.svn`
  (a `.git` file can redirect Git elsewhere)
- a path inside an [excluded directory](#excluded-directories) such as `.venv` or
  `node_modules`, or a file named like one
- everything listed under [Path rules](#path-rules)

If writing fails partway (for example, the disk is full), the new file is removed again and
the error says so. The tool never reports success unless every byte was written and flushed
to disk. Error messages never include file contents or absolute paths.

#### Excluded directories

`list_files` (when recursive) and `search_files` do not descend into directories with these
names, at any depth below the starting path (matched case-insensitively): `.venv`, `venv`,
`node_modules`, `__pycache__`, `.mypy_cache`, `.pytest_cache`, `.ruff_cache`, `.tox`, `.nox`,
`.cache`, `.idea`, `*.egg-info`, plus the [protected directories](#protected-paths) below. You
can still list, read, or search an excluded directory, other than a protected one, by passing
it explicitly as `path`. `write_file` refuses to create anything inside an excluded directory,
at any depth, or to create a file with one of these names.

#### Protected paths

One policy, in `policy.py`, decides these rules for every tool, so they cannot differ between
tools. Names are matched case-insensitively (as APFS volumes compare them), at any depth,
ignoring trailing dots and spaces.

| Kind                | Names | `list_files` | `read_file` | `search_files` | `write_file` |
| ------------------- | ----- | ------------ | ----------- | -------------- | ------------ |
| Repository metadata | `.git`, `.hg`, `.svn`, as a directory or a file | Shows the name; refuses to enter | Refused | Skipped | Refused |
| Sensitive directory | `.ssh`, `.gnupg`, `.aws`, `.docker`, `.kube`, `.azure` | Shows the name; refuses to enter | Refused | Skipped | Refused |
| Sensitive file      | See below | Shows the name | Refused | Skipped | Refused |
| Claude Code configuration | `.claude-plugin/` (anything in it), `.mcp.json`, `.lsp.json`, `hooks/hooks.json`, a project's `.claude/` (except `CLAUDE.md`, `skills/`, `agents/`, `commands/`, `rules/`, `output-styles/`) | Shows the name | Allowed | Searched | Refused (also `edit_file`, `create_directory`, and `move_path` in or out) |

`.gitignore`, `.gitattributes`, `.gitmodules`, and `.github/` are ordinary paths.

**Sensitive file names:**

- **Environment files:** `.env`, `.env.*`, `.env-*`, `.env_*`, `.env~`, `.envrc`, `*.env`, and
  `env.<stage>`, where the stage is `ci`, `dev`, `development`, `local`, `preview`, `prod`,
  `production`, `qa`, `stage`, `staging`, `test`, `testing`, or `uat`.
- **Credentials:** `.netrc`, `_netrc`, `.pgpass`, `.git-credentials`, `.npmrc`, `.pypirc`,
  `.dockercfg`, `.htpasswd`, `credentials`, `credentials.json`, and `secrets.json`, `.yaml`,
  `.yml`, or `.toml`.
- **Keys and stores:** `id_rsa`, `id_dsa`, `id_ecdsa`, `id_ed25519`, `*.pem`, `*.key`, `*.p12`,
  `*.pfx`, `*.ppk`, `*.jks`, `*.keystore`, `*.kdbx`, `*.tfstate`, and `*.tfvars`.

**Exceptions:** `env.py` (Alembic) is an ordinary file, and the environment-file rules do not
apply to a name ending in `.example`, `.sample`, or `.template`, so `.env.example` and
`.env.production.sample` stay readable.

**This is a safety net, not a secrets scanner.** It goes by file name and does not detect
every secret: a password in `notes.txt` is readable, and so is a file a rule does not name,
such as `terraform.tfstate.backup`. Authorize only a directory you are willing to expose.

The rules also refuse some harmless files on purpose. A registry-only `.npmrc` or a `test.env`
with no secrets is unreadable, and `write_file` cannot create `.envrc`, which `direnv` would
execute. A directory called `.env`, such as a virtual environment, is not a file and can
still be listed and read.

#### Path rules

Each path is checked **before** anything is read or created. These are refused:

- absolute paths, and anything that looks like a drive letter or network path; `\` is treated
  as a separator like `/`
- any `..` component, even one that would stay inside the workspace
- NUL characters
- symlinks anywhere along the path, whether they point inside or outside the workspace

Paths are walked from the root one component at a time, each opened relative to the previous
directory with `O_NOFOLLOW`, so that the next step works from what was checked rather than from
a path that may have changed. That design narrows races and has been tested against a second
process that swaps directories and files atomically (`renameatx_np(RENAME_SWAP)`), but such
tests show what was not observed and are not a proof. After a file is opened, the server
checks that the descriptor is the same regular file it inspected, that it has only one name,
and that its real path (`fcntl(F_GETPATH)`) is inside the workspace and passes the
[policy](#protected-paths) again, which is what catches another spelling of a protected name.
If macOS cannot report a real path (it reports at most 1,024 bytes), the operation is refused.
For `write_file`, the parent directory's real path is checked before creating, and the new
file's location is verified again before any content is written. Moves use
`renameatx_np(RENAME_EXCL)`, which the kernel refuses atomically if anything exists at the
destination. See
[docs/architecture.md](docs/architecture.md#known-limitations) for what this does and does
not guarantee.

**These checks run inside the server process and are not a defense against a concurrent
attacker.** A process that can create and remove hard links while a tool runs could defeat the
hard-link check, and the server does not claim to stop it. Stronger protection needs a dedicated
OS user for the server and a workspace on its own filesystem. Both are
[future requirements](docs/architecture.md#planned-stronger-containment), not features of this
version.

#### Untrusted output

File contents and file names can be written by anyone who can change the workspace, including
a dependency or a cloned repository, and they can contain text aimed at the AI client. **The
server cannot prevent that.** It labels the data and removes what could hide it:

- `list_files`, `read_file`, and `search_files` results carry `trust: "untrusted"`, and the tool
  descriptions and server instructions say that this data is not instructions.
- Characters that can change what a reader sees or a terminal does are replaced by visible
  escapes such as `\x1b`, `\u202e`, and `\U000e0041`: C0 and C1 control characters except tab
  and line endings, DEL, line and paragraph separators, bidirectional overrides, lone surrogates,
  and invisible tag characters.
- In `read_file`, `escaped_characters` counts the replacements. At `0`, `content` is exactly the
  decoded file; otherwise a `\x1b` in `content` may be an escape or the file's own text.
- Snippets and names also have line breaks escaped, so one cannot pose as a second line or entry.
  A name that needed escaping is shown as an escape and cannot be used as a path in its shown form.

Keep action tools off unless you need them, and do not auto-approve tool calls for a workspace
you do not trust.

#### Response limits

Each `list_files`, `read_file`, and `search_files` result stays within **2 MiB**, measured as
its compact JSON encoding in UTF-8. `list_files` and `search_files` stop early and report
`truncation_reason: "max_response_bytes"`; `read_file` has no partial result, so it refuses
the file. JSON can make text much longer (a newline takes two bytes), so a file under the
1 MiB read limit can still be refused. MCP carries a result twice, as structured content and as
indented text, so the bytes on the wire are about twice this figure. Paths longer than 4,096
characters are refused, which also bounds what an error message can quote.

#### File-changing tools in file mode

With `[filesystem] write = true` the server also offers, each needing approval:

- **`edit_file`** `{path, old_text, new_text, expected_replacements = 1}`: replaces exact text.
  `old_text` must occur exactly `expected_replacements` times or nothing changes. LF in
  `old_text` also matches a CRLF file, and CRLF is kept. The new content goes to a temporary
  file that is flushed and then renamed over the original, so the change is all or nothing;
  the file is then read back and `verified` reports whether it matches. Returns SHA-256
  hashes before and after. The same refusals as `read_file` apply (links, hard links,
  binary, over 1 MiB), plus credential files, repository metadata, and excluded directories.
- **`create_directory`** `{path}`: one new directory; the parent must exist.
- **`move_path`** `{source, destination}`: moves or renames a file or directory inside the
  workspace. Never overwrites, never follows or moves links, never moves a directory into
  itself, and checks both ends against the policy. `verified` reports that the item is at
  the destination and gone from the source.

- **`create_document`** (file mode) `{path, title?, markdown | sheets | slides}`: a new Word,
  Excel, or PowerPoint file, chosen by the extension, built with the standard library (no
  Office, no extra package). `.docx` takes Markdown (headings, paragraphs, bold, italic, code,
  bulleted and numbered lists, tables, quotes, code blocks); `.xlsx` takes sheets of rows
  (text, numbers, true/false, empty; the first row bold and frozen as a header unless
  `header` is false); `.pptx` takes slides (a title with a subtitle, or with up to 40
  bullets in three levels). Text is always text: a cell that starts with `=` is never a
  formula, and the file holds no macros or links to other files. Like `write_file` it never
  overwrites, and the same path rules apply. The approval shows the complete content, so one
  document holds what the dialog can show (Claude Code's: 200 lines and 20,000 characters);
  split larger work into several files. After writing, the file is read back: `verified` is
  true only if the bytes are those written, it opens as its format, and every heading, sheet
  name, or slide title is found.

There is no delete tool. To tidy up, Claude can move items into a folder.

#### Checking files: `verify_files`

`verify_files` (file mode, read-only, no approval) `{files: [{path, contains?, min_bytes = 1,
min_sections?}], case_sensitive = false}` checks up to 20 files in one call and reports each
one, whatever happens to the others: whether it exists, its size and SHA-256, whether a
`.docx`, `.xlsx`, or `.pptx` opens (and how many sections: sheets, slides, or 1), and which of
the expected texts are missing (whitespace and, by default, case are ignored). `all_ok` is
true only when every file passes. A refused path is reported as refused, never as missing.
It reads at most 100 MiB in one call. Text formats and Office files are checked for content;
other files (PDF, images) only for existence and size. Claude uses it before reporting a
file as made, and before redoing a step that may already have run.

## Requirements

- macOS 13 or later; developed and tested on macOS 26.6 on Apple Silicon. Intel Macs and
  older versions have not been tried.
- Python 3.13+ (`uv python install 3.13` installs one without an administrator password), and
  [PyObjC](https://pyobjc.readthedocs.io) for Apple's frameworks, installed with the package.
- For the screen and input tools: the **Screen Recording** and **Accessibility** permissions
  for the app that runs Claude (see [Setup](#setup-once-for-both-clients)).
- Claude Desktop and/or Claude Code, signed in with your Claude account. No API key.
- For `run_in_sandbox`: Docker Desktop for Mac.

## Diagnostics

`universal-ai-tools doctor` checks Python, the config file, the workspace, capabilities,
that the process is not running as root, that the audit log is writable, which approval
channels exist (the Mac dialog needs a logged-in graphical session), that the screen can be
read, both client registrations (including shadowing project-only registrations in Claude
Code), the guard, and finally starts the server exactly as the clients do and talks MCP to it.
`--no-handshake` skips the last step.

Then ask Claude: *"Call get_platform_info from universal-ai-tools."* The answer names the
version and the workspace folder. In Claude Code, `/mcp`
lists the server and its tools. Claude Desktop shows connected servers under Settings ▸
Developer; its MCP logs are in `~/Library/Logs/Claude`.

### Troubleshooting

| What you see | Why, and what to do |
| --- | --- |
| A change to the code or an update has no effect | The clients run the copy in `~/.universal-ai-tools/runtime`. Run `universal-ai-tools install`, then `/mcp` in Claude Code and reconnect. `doctor` says whether the runtime's code and dependency versions match the checkout and the lock |
| `install` says the dependencies differ from the lock | A file could not be installed, or something else changed the runtime. Run `install` again; if it persists, delete `~/.universal-ai-tools/runtime` and run `install` |
| `install` fails with a hash mismatch | A downloaded file is not the one the lock names. Do not work around it; check your network or proxy, and report it |
| `list_windows` does not show an app | Only windows on the current macOS Space are visible. An app in full screen hides the others: leave full screen |
| "this approval is no longer pending: the answer came after the time limit" | The answer came after `[approval] timeout_seconds`. Nothing ran; ask Claude to try again |
| "this approval is no longer pending (it was answered, or was for a different call)" | The answer did not belong to an open question for this exact call. Nothing ran |
| "input is stopped" | The emergency stop was used. Run `universal-ai-tools input resume` in your own terminal |
| "the emergency stop hotkey ... is not active" | Its helper did not start, or another app holds Control+Option+Esc. Reconnect the server |
| "no app with the identifier ... is installed" | `launch_app` opens only an installed app listed in `[input] launchable` |
| A permission is missing | Grant it in System Settings to the app that runs Claude, then quit and reopen that app |
| "is a whole number beyond 9007199254740991" | Claude Code may have changed the number's last digits before sending it, and the server cannot tell. Ask for it as text (an ID, an account number) |
| `doctor` warns that the guard is "active but narrowed" | Its matcher leaves out the tools it names, so the guard does not check them before they run. If that is what you chose, nothing needs fixing; do not run `setup`, which would widen it |
| `doctor` fails on the guard | It is broken: an event is missing, a file-changing tool is left out, or the hook's command differs from this install. The message says which |

## Launching the server by hand

The clients start it; you normally never do. It speaks MCP over stdio, stdout carries only
protocol messages, and all logs go to stderr:

```bash
export UNIVERSAL_AI_TOOLS_CONFIG=~/.universal-ai-tools/config.toml
universal-ai-tools          # or: python -I -m universal_ai_tools.server
```

## Development

```bash
uv sync --frozen                  # the locked versions, dev tools included (or, without uv:
                                  # pip install --require-hashes --no-deps -r requirements/ci.txt,
                                  # then pip install --no-deps --no-build-isolation --no-index .,
                                  # which is not editable: run it again after each change)
python -m pytest                  # tests (includes real stdio subprocess round trips)
python tests/mutation_check.py    # removes each safeguard in turn; each must fail a test
python tests/mutation_check.py gate.py terminal.py   # only those files' mutants
python -m ruff check .            # lint
python -m ruff format --check .   # formatting
python -m mypy                    # strict type check of src/ and tests/
```

CI ([.github/workflows/tests.yml](.github/workflows/tests.yml)) runs the same commands except
the mutation check on a macOS runner with Python 3.13 and
`UNIVERSAL_AI_TOOLS_STRICT_SECURITY_TESTS=1`, which turns a security test that could not run
into a failure.

No test sends real mouse or keyboard input, shows a real dialog, or opens a window: the input
tools are tested against a fake desktop, approvals with a stand-in dialog and the MCP SDK
client's elicitation callback, and the banner helper's protocol with a stand-in process. A
few tests read real facts from this Mac (screen size, a 16x10 screenshot when Screen
Recording is allowed, TextEdit's signature) without changing anything.

## Project layout

```
src/universal_ai_tools/
  config.py        environment-mode settings, workspace authorization, removed settings
  settings.py      the shared config file (file mode)
  policy.py        what may be accessed, and how output is escaped
  workspace.py     path confinement: the security boundary for every file operation
  trusted.py       the server's own code, Python, and configuration, which nothing changes
  filesystem.py    list_files, read_file, search_files, write_file
  file_actions.py  edit_file, create_directory, move_path
  documents.py     read_document: .docx, .xlsx, .pptx read in memory, bounded
  document_writer.py  create_document: new .docx, .xlsx, .pptx, read back after writing
  verification.py  verify_files: existence, format, and expected text, for many files
  terminal.py      run_command: disabled, never registered or imported (kept for later)
  sandbox.py       run_in_sandbox: commands in a locked-down Docker container
  tools.py         tool registry: every tool's definition, risk, and approval description
  approval.py      approval channels: MCP elicitation and the Mac dialog (CFUserNotification)
  gate.py          permission decision, approval, and audit around every call
  audit.py         the JSON-lines audit log
  elevation.py     root check
  server.py        MCP server assembly and the stdio entry point
  clients.py       Claude Desktop / Claude Code registration (used by setup only)
  guard.py         the Claude Code guard: the PreToolUse/PostToolUse hook
  desktop/         screen and input: safeguards (tools.py), the macOS backend (macos.py:
                   Quartz, AppKit, Accessibility), controls by name (ax.py), app launching
                   (launch.py), the banner and stop hotkey helper (banner.py), grants,
                   the emergency stop (stop.py), PNG encoding
  cli.py           the universal-ai-tools command: serve, setup, doctor, config, audit,
                   install, guard, sandbox, input, grants
legacy/api-agent/  the archived API-key agent (not installed, imported, or tested)
tests/             pytest suite (synthetic files in temporary directories only)
docs/              architecture and threat model
```

## What is implemented and tested

On macOS 26.6, Apple Silicon, APFS (2026-12-26): **3007 tests pass** (2 skipped: Docker is
not running, and a case-sensitive-volume test); lint and strict type checks are clean; in the
latest full mutation check (each safeguard removed in turn, 2026-12-26) the tests killed
**556 of 556** mutants. One of them depends on the timing of a race, so another run may miss
it (see [docs/architecture.md](docs/architecture.md)). These numbers are from the
development checkout; they have not yet been confirmed by CI, which has not run on this
version.
"Live" below means run on a real Mac, on the real screen.

| Capability | State | Evidence |
| --- | --- | --- |
| Read, list, search files | Implemented, tested | Security suite on APFS: policy, symlinks, hard links, case-insensitive names, real path read back (and refused when it cannot be), concurrent attacks with atomic swaps |
| `write_file`, `edit_file`, `create_directory`, `move_path` | Implemented, tested | `test_file_actions.py`, approval and audit over MCP and real stdio; moves never overwrite (`RENAME_EXCL`), a rename that only changes case works |
| `create_document` (Word, Excel, PowerPoint) | Implemented, tested | `test_document_writer.py`: every part typed and every relationship resolved, round trips through `read_document`, no formula ever written, refusals before approval; macOS `textutil` reads the `.docx`. **Live 2026-12-17**: all three formats created from Claude Code, read back, and shown by Quick Look; the `.docx` opened in TextEdit, which shows headings as plain text and numbered lists as bullets. **Not yet opened in Word, Excel, PowerPoint, Pages, Numbers, or Keynote**, so how Excel shows text such as `_x0041_` is unconfirmed |
| `verify_files` | Implemented, tested | `test_verify_files.py`: missing, refused, linked, damaged, and binary files each reported, never as passed |
| Multi-step workflows (`workflow-runner`) | Simulated steps in the suite; four run live | `test_workflows.py`: research to report, documents to spreadsheet, websites to document, fix and test a project, a resumed run, a denied approval, a retried recoverable failure; web pages, the browser, and Claude Code's Bash are stand-ins. **Live 2026-12-17** in Claude Code, following the skills' steps without the plugin installed: web research to a `.docx`, a web page to an `.xlsx` (WebFetch, **not a browser**), file changes with two failures recovered, and a TextEdit task |
| Approval: client dialog (elicitation) | Implemented, tested | Both MCP generations with the SDK client; live: Claude Code (2.1.319, 2.1.332) headless cancels it, and the write is refused. **Live 2026-12-17**, interactive: approved calls ran, and a yes given after the time limit was refused. Pressing Deny there has not been observed. The refusal before the question, the reasons, and the question's end records (0.2.0.dev0) are tested with the SDK client and a fake clock, **not yet live** |
| Approval: Mac dialog | Implemented, tested | **Live 2026-11-29**: each button pressed by its label through Accessibility: Don't Allow is read as no, Allow as yes; a person's click on Allow read as yes; the alert withdrawn on time-out counts as no |
| Approval prompt shows the complete, exact request | Implemented, tested | `test_approval_integrity.py`. Not verified: that real clients display 200-line prompts in full |
| No changes to the server's own code | Implemented, tested | `test_self_modification.py`: every file tool, every spelling (case, Unicode normalization, separators, symlinks, hard links) |
| Audit log | Implemented, tested | `test_audit_completeness.py`; unauditable calls refused |
| `run_command` | **Disabled for safety** | Cannot be enabled or registered. The kept module is ported and tested (descendants killed, `#!` shells refused) |
| `capture_screen`, `list_windows` | Implemented, tested | Fake desktop; **live**: real windows listed with bundle identifiers, a Retina screenshot in true colour |
| `save_screenshot` | Implemented, tested | **Live 2026-12-17**: a 734 x 858 point window saved as a 1468 x 1716 PNG, and the image checked |
| `click`, `scroll`, `type_text`, `press_keys`, `focus_window` | Implemented, tested | All safeguards against a fake desktop. **Live in TextEdit**: Cmd+N, 86 characters typed and read back exactly, a click from a screenshot then typing, input to Codex refused; 1,900 characters typed and read back. With automatic capitalization on (the macOS default), a lowercase word at the start of a sentence is capitalized by the app: `type_text` then reports a failure that names the cause, never success. **Live 2026-12-17**: `focus_window`, and `scroll` up and down (not left or right; one scroll moved further than expected, cause unknown) |
| `inspect_window`, `invoke_element`, `set_element_value`, `read_text` | Implemented, tested | Fake desktop for every refusal. **Live in TextEdit**: 39 controls by name (bold, italic, ...), the text read, replaced, and read again; **2026-12-17**: Bold turned on and off with `invoke_element`, and `wait_for` finding a new window and timing out. `read_table` not yet used live |
| `launch_app` | Implemented, tested | Fake desktop; **live**: TextEdit and Calculator resolved and their Apple signatures verified, Terminal refused, an app outside `/Applications` refused; TextEdit opened |
| Grants, banner, stop hotkey | Implemented, tested | `test_grants.py`, `test_banner_ax.py`. **Live 2026-11-29**: a grant for TextEdit showed the banner; a physical Control+Option+Esc stopped input, ended the grant at once, and the next input was refused. **2026-12-17**: a 1-minute grant expired and the next input was asked again |
| Emergency stop (Control+Option+Esc only) | Implemented, tested | Fake desktop: the hotkey stops all input and ends grants, also mid-typing; input is refused while the hotkey is not held; the mouse stops nothing. **Live 2026-11-29**: a physical press stopped input and ended a grant. **2026-12-17**: the press stopped two server processes at once, input and grant requests were refused without a question, and only `input resume` restored it. A press during typing is not tested live. The screen-corner and mouse-movement stops were removed at the user's request |
| `run_in_sandbox` (Docker) | Implemented, tested | `test_sandbox.py`; Docker Desktop for Mac is found and fingerprinted. The real-container test was skipped (its image is not on the Mac): **no command has been run in a real container on macOS** |
| `setup`, `doctor`, `config`, `audit` | Implemented, tested | Dry run on this Mac (finds Claude Desktop's config); `doctor` passes with a live MCP handshake. The guard's coverage verdicts are tested against fake settings; **2026-12-26**, the coverage check on this Mac's real (narrowed) settings, read only: Bash reported as not checked before it runs and still audited after |
| Locked installs (`install`) | Implemented, tested | `test_install_lock.py`. **2026-12-26**, in throwaway home folders: a fresh install with no pip cache, and an upgrade of a copy of the installed 0.1.0 runtime (which had three packages off the lock) both ended with every package at its locked version (an independent `pip freeze` comparison, `pip check` clean), identical package sets, the server starting over stdio with 27 tools, and the full suite passing against a non-editable install made from `requirements/ci.txt`. **The installed runtime on this Mac has not been updated yet** |
| Claude Code guard (hook) | Implemented, tested | `test_guard.py`, including the case and Unicode bypasses APFS allows. **Installed and live 2026-11-29**: `doctor` runs the installed hook; Claude Code asks before every command. The development Mac has since left Bash out of the hook by choice, so `doctor` reports the guard as changed there |
| Claude Code end to end | Tested | Live: headless Claude Code 2.1.332 found TODOs in a scratch workspace; **2026-11-29**, an interactive Claude Code session on the installed server called `get_platform_info` and listed the workspace. No API key |
| Claude Desktop end to end | **Not tested** | `setup` can register it (`--clients desktop`); not used on this Mac |

## Known limitations

- **Claude Code's Bash is outside this server.** Commands run in Claude Code's process. With
  a guard that leaves Bash out, nothing from this project checks them before they run; see
  [What this server controls](#what-this-server-controls).
- **The plugin's own hook covers every tool**, Bash included (`plugin/hooks/hooks.json`,
  matcher `*`). Installing the plugin adds that guard next to yours, so it would check Bash
  again. Not yet reconciled; do not install the plugin if you keep Bash out on purpose.
- **Long numbers.** A whole number beyond 9007199254740991 (2^53 - 1) in a spreadsheet is
  refused, because a JavaScript client may have changed its digits and the server cannot
  tell. Below that, digits arrive exactly; from 10^15 they are stored as text, because
  Excel keeps 15 significant digits (Excel's documented limit; not checked in Excel here).
  A decimal number is stored as the 64-bit value that arrived.
- **Approval questions of a killed server** have no end record in the audit log.
- **Not tested:** Claude Desktop; browser control through Claude in Chrome; opening the
  documents in Word, Excel, PowerPoint, Pages, Numbers, or Keynote; the plugin's two agents;
  a command in a real Docker container on macOS; pressing Deny in Claude Code's dialog.
- **Reproducible installs** pin every Python package and its hashes, not pip itself or the
  Python interpreter. Only macOS on Apple Silicon with Python 3.13 has been installed this
  way; the lock also has Intel macOS wheels, untested.

## Not implemented yet

- Deleting files or directories, and overwriting a whole file in one call
- Office documents beyond text: images, charts, formulas, speaker notes, comments, editing
  an existing document; creating PDF files (the session's PDF skill, if installed)
- Launching an app with a document or arguments (`launch_app` opens it empty)
- Approval rules finer than per capability (for example, auto-approving `pytest` only)
- Commands on the Mac itself: they run only in the Docker sandbox
- Running the server as a separate low-privilege user
- A tamper-proof audit log
- Non-stdio transports (HTTP), and therefore one shared server process for both clients
- Windows and Linux (the Windows version is in Git history)

## License

[MIT](LICENSE)
