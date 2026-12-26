# Architecture

This document describes Universal AI Tools as of **Milestone 7 (macOS)**:
a local MCP execution service that Claude Desktop and Claude Code use to work on the user's
Mac. Claude does all reasoning and planning. This package exposes individual operations (file
tools, screen capture, mouse and keyboard input, controls by name through Accessibility,
opening listed apps, commands in a Docker sandbox; command execution on the Mac itself is
disabled), enforces permissions, asks the human for approval, records an audit log, and
executes. It never calls a model API and needs no API key.

**macOS only.** On 2026-11-27 the project moved from Windows to macOS (tested on macOS 26.6,
Apple Silicon, APFS) and the Windows code was removed (Win32, UI Automation, the Windows
message box, Job Objects, junction and 8.3-name handling, PowerShell and MSIX paths); version
control keeps it. The package refuses to import its workspace layer on another platform.

[Threat model](#threat-model) lists what the design defends against and what it does not.
[Verification status](#verification-status) says what has been tested and what has not.

## The correction in Milestone 6

Milestone 5G had added an opt-in `run_task` tool: a second agent inside the server that
called the Anthropic or OpenAI API with its own key and ran its own planning loop over the
tools. That duplicated what Claude already does, and it needed API keys the user does not
have. Milestone 6 removed it from the product:

| Component | Decision |
| --- | --- |
| `workspace.py`, `policy.py`, `filesystem.py` | **Kept**, extended with `replace_file`, `make_directory`, `move`, `pinned_directory` and `Operation.MODIFY` |
| `tools.py` (registry) | **Kept**, extended: more risks, async handlers, approval descriptions, image outputs |
| `config.py` | **Kept** for environment mode; the agent's variables became removed settings |
| `server.py` | **Modified**: every call goes through the gate; agent hooks removed |
| `agent/mcp_tool.py` elicitation approval, `agent/permissions.py` decisions | **Reused**, adapted into `approval.py` and `gate.py` |
| `agent/` (orchestrator, planner, budget, task, verify, config), `providers/`, `adapters/` | **Removed from the package**, archived unchanged in `legacy/api-agent/` with their tests and `agent-security.md` |
| `anthropic`, `openai`, `agent` extras | **Removed** from `pyproject.toml` and CI |

Nothing was deleted: the archived files are byte-for-byte what they were. The server refuses
to start if any former agent variable (`UNIVERSAL_AI_TOOLS_ENABLE_AGENT_TOOLS`,
`UNIVERSAL_AI_TOOLS_AGENT_*`, `UNIVERSAL_AI_TOOLS_*_API_KEY`) is set, without echoing the
value, so a stale registration and a key left in a client's settings are both noticed.

## Goals that shape the design

- **Claude is the orchestrator.** The server has no planner, no model loop, and no notion of
  a task. Each tool is one operation with a result Claude can check. Multi-step work is
  Claude calling tools in sequence.
- **Same service for both clients.** Claude Desktop and Claude Code each start a server
  process over stdio (MCP gives local clients no other way), but both registrations carry
  only the path of one config file, so they get the same capabilities, rules, and audit log.
- **Least privilege by default.** One workspace directory, explicitly named. Everything
  beyond reading files is off until enabled in the config file, and every consequential
  call needs a human's approval. No setting skips approval.
- **Evidence, not claims.** Tools report what actually happened (hashes read back, exit
  codes, a new screenshot), and the audit log records decisions and outcomes.
- **Testable without a client.** Tool logic runs as plain functions, in process over MCP with
  the SDK's own client (both protocol generations), and through a real stdio subprocess. The
  desktop layer runs against a fake backend, so no test sends real input.

## Layers

```
┌────────────────────────────────────────────────────────────────────────────┐
│ Claude Desktop / Claude Code: reasoning, planning, tool choice, verifying   │
└───────────────┬────────────────────────────────────────────────────────────┘
                │ MCP over stdio (one server process per client)
┌───────────────▼────────────────────────────────────────────────────────────┐
│ server.py   MCPServer; one entry point per registry tool; stdio main()       │
├────────────────────────────────────────────────────────────────────────────┤
│ gate.py     validate → permission decision → approval → audit → dispatch      │
│   approval.py  client dialog (MCP elicitation, inline or InputRequiredResult) │
│                or a Mac alert (CFUserNotification); only "approve" is yes     │
│   audit.py     JSON lines, shared lock file, durable "started" records        │
├────────────────────────────────────────────────────────────────────────────┤
│ tools.py    ToolRegistry: which tools exist, risk, annotations, descriptions │
├──────────────┬───────────────┬────────────────────┬────────────────────────┤
│ filesystem.py│ file_actions  │ sandbox.py (Docker)│ desktop/tools.py        │
│ read/search/ │ edit, mkdir,  │ (terminal.py:      │ safeguards; macos.py,   │
│ write_file   │ move          │  disabled)         │ ax.py, banner.py        │
├──────────────┴───────────────┴────────────────────┴────────────────────────┤
│ workspace.py  openat/O_NOFOLLOW confinement, F_GETPATH │ policy.py  rules    │
└────────────────────────────────────────────────────────────────────────────┘
  settings.py  the shared config file      config.py  environment mode
  cli.py / clients.py  setup, doctor, config, audit (never imported by the server)
```

### 1. Transport and entry point (`server.main`)

- Loads configuration first. Invalid configuration ends the process with exit code `2`
  and a message on stderr, before any MCP traffic is exchanged.
- Configures logging to **stderr**. stdout belongs to the protocol. The MCP SDK's stdio
  transport also points file descriptor 1 at stderr while it serves, so a stray `print()`
  in a handler cannot corrupt the protocol stream.
- Runs the server with the SDK's stdio transport. This is the only place that knows the
  transport. Adding HTTP later means adding another entry point, not changing tool code.

Importing any module in the package is inert: it does not read configuration, configure
logging, construct the server, or start serving. Tests enforce this.

### 2. Server assembly (`server.create_server`)

- Builds an `mcp.server.mcpserver.MCPServer` (MCP Python SDK 2.x; this class replaced
  `FastMCP` from 1.x) with the server name `universal-ai-tools` and the package version.
- Registers every tool of `tools.build_registry(config, limits)` with `add_tool`, together
  with the name, title, description, and `ToolAnnotations` from its `ToolSpec`, and registers
  nothing else. See [Tool registry](#2a-tool-registry-toolspy). The read tools are marked
  read-only, non-destructive, idempotent, and closed-world. `write_file` is marked *not*
  read-only, non-destructive (it only adds files), not idempotent (a repeated call fails
  because the file exists), and closed-world.
- Takes an `AppConfig` argument, so each server is built from explicit configuration
  rather than global state. This also lets tests build isolated servers. An optional
  `FilesystemLimits` argument overrides the default resource limits (tests use this).
- **Write tools are gated.** The read-only tools are always registered. `write_file` is
  in the registry, and so registered, only when `AppConfig.enable_write_tools` is true.
  When it is false, the tool does not exist on the server at all: it is absent from
  `tools/list`, and calling it fails as an unknown tool. The server instructions are
  chosen to match (`READ_ONLY_INSTRUCTIONS` or `WRITE_ENABLED_INSTRUCTIONS`), so the
  client is never told about a capability it does not have. `main` logs at startup
  whether write tools are enabled.
- Gives the SDK one small entry-point function per tool. The SDK builds a tool's input and
  output schemas, and validates each call, from the signature of that function, so
  `_entry_point` gives it the input model's fields in order, with their annotations
  (descriptions, `ge`/`le`/`max_length` bounds) and defaults, and the output model as its
  return type. The function's name is the tool's name, because the SDK names its argument
  model after it. The entry point calls `ToolRegistry.invoke` and turns `WorkspaceError`
  and `ToolCallError` into the SDK's `ToolError`. The client then gets an `is_error`
  result with that message, and the server logs it at INFO without a traceback. Any other
  exception is reported to the client only as `Error executing tool <name>`. Its details
  and traceback stay in the server's stderr log.
- **MCP calls are validated twice, and the SDK's rules decide what a client sees.** The SDK
  validates the arguments first, exactly as it did before the registry: it coerces some
  values (`"true"` to `true`, `"2"` to `2`, and JSON-encoded strings it parses) and drops
  properties the schema does not declare. `invoke` then validates the already typed values
  strictly, which they always pass. This keeps the server's behaviour unchanged for clients
  that send stringified arguments. `tests/test_mcp_surface.py` records it, including both
  of those leniencies, in environment mode. In file mode an undeclared top-level property is
  not dropped: `_Server.call_tool` sends such a call to the gate, which refuses and records
  it. Stringified values are still coerced in both modes.

### 2a. Tool registry (`tools.py`)

`tools.py` is the single source of truth for which tools exist and what they are.
`build_registry(config, limits)` is the only place that decides it: it binds the filesystem
tools to one `Workspace` for `config.workspace_root` and returns a `ToolRegistry` with exactly
the tools the configuration allows, in the order the server lists them. The MCP server
registers every spec and nothing else, and every call goes through the gate and `invoke`.

- **`ToolSpec`** (a frozen dataclass) holds a tool's name, title, description, input model,
  output model, handler, `ToolRisk`, and MCP `ToolAnnotations`. Construction refuses a spec
  whose name is not lower-case words joined by underscores, whose input model is not strict
  with extra fields forbidden, whose annotation title differs from its title, or whose
  `read_only_hint` or `destructive_hint` contradicts its risk, and a spec with any risk but
  `READ_ONLY` that cannot describe its action for approval.
- **`ToolRisk`** is `READ_ONLY`, `OBSERVE` (screen), `CREATE`, `MODIFY`, `EXECUTE`, or `INPUT`.
  The gate (below) turns it, with the tool's capability, into allow or ask a human.
- **Input models** (`ListFilesInput`, `ReadFileInput`, ...) use `STRICT_INPUT`: pydantic
  strict mode, extra fields forbidden, frozen. Their fields carry the descriptions and bounds
  that MCP clients see as the input schema.
- **Handlers** call the functions in `filesystem.py` with the tool's `Workspace` and
  `FilesystemLimits`. The registry has no other route to the filesystem, and a test parses
  `tools.py` to keep it free of `os`, `pathlib`, `open`, and dynamic code execution.
- **`ToolRegistry.invoke(name, arguments)`** refuses an unknown name (`UnknownToolError`),
  refuses arguments that are not an object with string keys, and validates the arguments
  against the input model in strict mode (`ToolInputError`): no coercion (`"5"` is not an
  integer, `"true"` is not a boolean, `2.0` is not an integer, `true` is not an integer), no
  ignored properties, and the schema's bounds and required fields. Only then does it call
  that tool's handler, and it checks that the handler returned the declared output model.
  `WorkspaceError` from a handler passes through unchanged. Refusal messages name fields
  but never quote argument values, escape the names they quote, and are bounded in length.
- **Immutable.** A registry has no method to add, replace, or remove a tool, and its table is
  a read-only mapping. There is no plugin loading. Nothing holding a registry can make it run
  a function that `build_registry` did not put there.

### 3. Tool logic (`tools.get_platform_info`, `filesystem.py`)

- Plain, typed Python functions with no MCP imports. Return values are pydantic models.
  The SDK turns those into both an `output_schema` and `structured_content`, plus a text
  block for clients that do not read structured output, and the text block is indented
  JSON, so a result crosses the wire about twice.
- `get_platform_info` returns the application name, version, and status. A server
  started from a config file (as Claude Code starts it) also returns the workspace folder,
  so Claude can tell the user where it works; nothing else (no config, state, or audit
  path, no environment). The environment mode returns no paths at all.
- `list_files`, `read_file`, `search_files`, and `write_file` take a `Workspace` and a
  `FilesystemLimits`. They never touch the filesystem except through the `Workspace`.
  They validate their own non-path arguments (pattern length, result counts, content)
  again, so they are safe to call without the MCP schema in front of them.
- `write_file` validates the content first (no NUL characters, valid Unicode, at most
  `max_write_bytes` once encoded as UTF-8), then hands the encoded bytes to
  `Workspace.create_file`.
- `list_files` and `search_files` measure each result as they build it. `_ResponseBudget`
  starts from the JSON size of the result in its largest possible form (truncated, with the
  longest reason and the largest counts) and admits items while they fit, so the finished
  result can only be smaller than the limit. `read_file` has no partial result and refuses.
- Names, snippets, and file content pass through `policy.escape_line` or `policy.escape_text`
  on the way out, and results carry `trust: "untrusted"`. See
  [Untrusted output](#untrusted-output).
- The SDK runs these synchronous functions in a worker thread, so a slow search does not
  block the event loop.

The README documents each tool's arguments, results, and limits. In summary:

| Limit                                   | Default    | Where enforced                    |
| --------------------------------------- | ---------- | --------------------------------- |
| `list_files` entries                    | 200 / 1000 max | schema and `FilesystemLimits` |
| `read_file` file size                   | 1 MiB      | `fstat` before reading, and read length |
| `search_files` pattern length           | 200 chars  | schema and `FilesystemLimits`     |
| `search_files` results                  | 100 / 500 max | schema and `FilesystemLimits`  |
| `search_files` files read               | 5,000      | `FilesystemLimits`                |
| `search_files` per-file size            | 1 MiB      | `FilesystemLimits`                |
| `search_files` wall-clock time          | 5 s        | checked before each file          |
| `search_files` snippet length           | 200 chars  | `FilesystemLimits`                |
| `write_file` content size               | 1 MiB      | encoded UTF-8 length, before creating |
| `list_files`, `read_file`, `search_files` result | 2 MiB of compact JSON | `FilesystemLimits.max_response_bytes` |
| any `path` argument                     | 4,096 chars | `_split_relative`, before anything else |

Search treats the pattern as literal text. It is passed through `re.escape`, so there is
no user-controlled regular expression and no catastrophic backtracking.

### 4. Path confinement (`workspace.py`)

`Workspace` is the security boundary. It holds the resolved workspace root from
`AppConfig` and never widens it. Every path argument is treated as untrusted and checked
in three stages. **What may be accessed is not decided here**: `Workspace` enforces the answers
from `policy.py` (section 5), and contains no names of its own. The module supports macOS
only and raises `ImportError` elsewhere.

1. **Lexical, before any filesystem access.**
   - Refuse NUL characters, paths over 4,096 characters, and text that cannot be encoded.
   - Refuse absolute paths, a leading `/` or `\`, and anything that looks like a drive letter
     or UNC path (kept from the Windows version: it only refuses more).
   - Split on `/` and `\` (so a name containing a backslash cannot be addressed), drop empty
     and `.` components, and refuse any `..` component.
   - Ask the policy about the path. Because this runs before the filesystem is touched, a
     refusal does not reveal whether the path exists.
2. **Pinned traversal (`Workspace._pin`).** Starting at the root, each component is opened
   with `openat(previous_fd, name, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)` after an `fstatat`,
   and the opened directory must be the same inode that `fstatat` saw. A symlink is refused,
   whether it points inside or outside the workspace, and every non-final component must be
   a directory. Each component is a single name with no `/` or `..`, which is why it should give
   what Linux's `openat2(RESOLVE_NO_SYMLINKS | RESOLVE_BENEATH)` would; that comparison is
   reasoning, not a test. A checked directory *can* still be renamed: the descriptor keeps
   referring to it, so the swap does not redirect anything.
   - The real path of the deepest directory (`fcntl(fd, F_GETPATH)`) must lie inside the root
     and pass the policy. **This fails closed:** if the real path cannot be read, the
     operation is refused. `F_GETPATH` reports at most `MAXPATHLEN` (1,024) bytes, so a file
     whose absolute path is longer is refused (tested).
3. **Post-open verification (file contents).** `_read_in` opens the file from the pinned
   directory with `O_NOFOLLOW | O_NONBLOCK | O_NOCTTY`. Then, on the open descriptor:
   - It must be a regular file and the *same file* (device and inode) that was inspected.
   - Its real path (`F_GETPATH`) must be inside the root and pass the policy for reading. APFS
     volumes are case-insensitive by default, and the real path reports the name as stored,
     so another spelling of a protected name is caught here as well as lexically.
   - It must have one name. `st_nlink > 1` is refused, because a hard link can be any file on
     the volume, and only this check can see that. A link count is true only when it is read,
     so the check is repeated **after** the read (`_require_sole_name`): the open file and the
     entry, looked up again in the pinned parent, must still be this file with one name, and
     all three `stat`s (before the read, after it, and of the entry) must show the same change
     time (`st_ctime`). Every link and unlink changes it and reading does not, so the file's
     only name was this entry for the whole read. A file whose names, content, or metadata
     change during the read is refused.
   - Files larger than the limit are refused by their `fstat` size, and then at most limit + 1
     bytes are read, in case the file grows during the read.

`list_files` and `search_files` use the same traversal. `scan_directory` lists a pinned
directory (`os.scandir` on the descriptor) and inspects each entry with
`DirEntry.stat(follow_symlinks=False)`. Links are reported as `symlink` and never descended
into. `search_files` reads through a `FileReader`, which keeps the current parent pinned
between files, because walking down from the root for each file was most of the cost of a
search. Every read still runs all of stage 3.

#### Creating files (`Workspace.create_file`)

`create_file` is the only code that changes the filesystem. It runs these steps in order,
and nothing is created until all checks before step 5 have passed:

1. **Lexical.** The stage-1 checks above, plus: the path must name a file (not `.`, and not
   ending in a separator), and the policy must allow creating it. That refuses a sensitive
   final name, and any component that is repository metadata, a sensitive directory, or an
   excluded directory, including the final name, so a `.git` *file*, which could point Git at
   another repository, is refused.
2. **Pinned parent.** The stage-2 traversal, held for the whole operation. The parent must
   exist and be a directory, and no component may be a link. Missing parents are reported as
   such and are never created.
3. **Parent real path.** The real path of the parent (`F_GETPATH`), joined with the new
   name, must pass the policy for creating.
4. **Free target.** The name must not exist. This gives a clear error for the common case; it
   is *not* what prevents overwriting.
5. **Exclusive create.** This is what prevents overwriting, including when something
   appears between step 4 and step 5: `openat(parent_fd, name, O_WRONLY | O_CREAT | O_EXCL |
   O_NOFOLLOW)`. `O_EXCL` fails on any existing name, including a dangling symlink.
6. **Verify before writing.** The new descriptor must be a regular file, and its real path must
   pass the policy and equal the parent's real path from step 3 joined with the requested name.
   The pinned parent can be renamed, and this is what detects that: the file is then
   somewhere other than the path that was checked, so it is refused.
7. **Write and flush.** All bytes are written in a loop, then `fsync`ed, then the
   descriptor is closed. Success is reported only after all three succeed.

If steps 6 or 7 fail, or the call is interrupted, the new file is removed and the error
says whether removal succeeded. There is no unlink-by-descriptor: the name is unlinked
relative to the pinned parent directory, and only if `fstatat` shows it is still the same
inode that was created. Otherwise the file is left in place and the error says it could not
be removed safely.

Error messages are built only from the normalized, workspace-relative path and fixed text.
`OSError` details (`filename`, `strerror`) are never included, because they can contain
absolute paths. File contents never appear in errors. `server._tool_errors` escapes the message,
because it can quote a path as the client sent it.

### 5. Filesystem policy (`policy.py`)

`policy.py` is the one place that decides what may be accessed. It is a set of pure functions of
path components: no filesystem access, no state, and no MCP. Nothing else names a protected path,
and a test parses `workspace.py` and `filesystem.py` to keep it that way.

`refusal(parts, operation)` returns a reason or `None`. There are four operations:

| Path                                   | `LIST`   | `READ`   | `CREATE`, `MODIFY` |
| -------------------------------------- | -------- | -------- | ------------------ |
| Repository metadata (any component)    | refused  | refused  | refused            |
| Sensitive directory (any component)    | refused  | refused  | refused            |
| Sensitive file name (final component)  | allowed  | refused  | refused            |
| Excluded directory (any component)     | allowed  | allowed  | refused            |
| Claude Code configuration (see below)  | allowed  | allowed  | refused            |
| Anything else                          | allowed  | allowed  | allowed            |

Claude Code configuration (`is_claude_configuration`) is what can make Claude Code start
programs or skip its questions: anything in a `.claude-plugin` folder, `.mcp.json` and
`.lsp.json` anywhere, `hooks/hooks.json`, and everything in a project's `.claude` folder except
its `CLAUDE.md` and its `skills`, `agents`, `commands`, `rules`, and `output-styles` folders.
The Claude Code guard does not check this server's own tools, so this rule is the protection.
A moved directory's entries are checked where they are (`MODIFY`) and where they would arrive
(`CREATE`), so a folder holding a `settings.json` cannot be renamed to `.claude`.

That configuration also points at other files, and some files say what Claude Code may do.
`claude_execution.py` covers both for every changing operation (create, edit, move source and
destination, each entry of a moved folder, create a folder):

- **Files configured commands run.** For the target and every folder above it, the
  configuration Claude Code reads there is parsed: a plugin manifest and the files its `hooks`,
  `mcpServers`, `lspServers`, and `experimental.monitors` fields name; `hooks/hooks.json`
  (with JavaScript hook `modules`), `.mcp.json`, `.lsp.json`, `monitors/monitors.json`; and a
  project's `.claude/settings.json` and `settings.local.json`. Every path named under a
  `command`, `args`, `env`, `cwd`, or `modules` key (with `${CLAUDE_PLUGIN_ROOT}` and
  `${CLAUDE_PROJECT_DIR}` filled in, relative paths against the folder and each folder above
  it) is protected with everything under it, and so is the rest of a named script's folder
  (scripts import and source their neighbours) unless that folder is the configuration's own.
  A plugin's `bin/` (on the Bash shell's PATH) and its `monitors/monitors.json` are protected
  even before they exist. Configuration that cannot be read, is reached through a link, or is
  not valid JSON refuses every change under its folder.
- **Skill, agent, and command permissions.** In `skills/*/SKILL.md`, `agents/*.md`, and
  `commands/*.md` (plugin or `.claude`), a change to the frontmatter keys that set permissions
  or execution is refused, and so is a new file that sets one: for agents `tools`,
  `disallowedTools`, `permissionMode`, `mcpServers`, `hooks` (protected for plugin agents too,
  though Claude Code ignores the last three there); for skills and commands `allowed-tools`,
  `disallowed-tools`, `hooks`, `context`, `agent`, `shell`, `disable-model-invocation`. The shell
  commands a skill or command runs when it loads (`` !`command` `` and ` ```! ` blocks) may not
  be added or changed either. Instructions, descriptions, and `model` stay editable.
  Frontmatter that cannot be read with certainty (an alias used by a sensitive key, a merge
  key, a flow mapping, an indented mapping, no closing `---`) may not change at all. A file or
  folder moved into a definition's place is checked as new; a link or hard link may not arrive
  there.

Not modelled, and why: programs found on PATH or through an interpreter's own search path
(`python -c` imports from the working folder, `node .` runs a package's `main`), a command that
names a whole folder (`.` or the project), and plugin `workflows` or a plugin-root
`settings.json`, whose effect is not documented. Telling these apart would need executing or
emulating the configured programs. A hook that must stay unchangeable from inside the
workspace should run a program installed outside it, as this project's own guard does
(`~/.universal-ai-tools/runtime`, started with `-I`).

Names are compared case-folded (APFS is case-insensitive by default), and trailing dots and
spaces are ignored, a rule kept from Windows that on macOS only refuses more.

`read_file` and `search_files` both use `READ`, and `list_files` uses `LIST`. A name in a
directory listing is not content, so the *parent's* `LIST` still shows `.git` and `.env` as
entries: hiding them makes a refusal look like a missing file. The rule is about entering them.
`is_excluded_directory_name` tells a walk where not to go.

Each answer is applied twice: to the requested path, and to the real path of what was opened.
A later exporter, such as the sandbox snapshot below, must do the same with `Operation.READ` and
must not define its own rules.

The sensitive-name list is broad on purpose and has **documented false refusals**, accepted when
this design was approved: a registry-only `.npmrc`, a harmless `test.env`, and `.envrc`, which
`write_file` also refuses because `direnv` would execute it. The name rules are a safety net.
They do not detect every secret.

#### Untrusted output

File contents and names can carry text aimed at the model reading them. This **cannot be solved in
the server**, because any text may be an instruction to a sufficiently credulous reader. What
the server does:

- It labels the data: `trust: "untrusted"` in results, and the same statement in the tool
  descriptions and server instructions.
- It removes what hides text or drives a terminal, in `escape_text` (keeps tabs and line
  endings) and `escape_line` (one-line values). The set is C0 and C1 controls, DEL, line and
  paragraph separators, bidirectional overrides and isolates, lone surrogates, and tag characters.
  (APFS refuses file names that are not valid UTF-8, which a test checks, so undecodable names
  cannot occur in a workspace on an APFS volume.)
- It keeps `U+FEFF` and zero-width joiners, which ordinary scripts and emoji use.
- It counts replacements in `escaped_characters`, so a reader can tell whether `content` is
  exact. An escape cannot otherwise be told from the same characters in the source.

Escaping a name means the shown form cannot be used as a path. That is deliberate: such names do
not occur by accident, and a usable form would have to carry the control characters.

#### Known limitations

- **Hard-link substitution relies on the change time.** Until December 2026 the link count was
  read once, after opening. A second process could link an outside file in, let the server
  open it, unlink the workspace name before `fstat` (so `st_nlink` read 1), then link it again
  and look the name up, after which macOS reports the inside name for the open file
  (`F_GETPATH`). The macOS CI runner returned an outside file's content this way
  (`test_concurrent_hard_link_substitution_never_escapes`). The check after the read closes
  this; `test_hard_link_substitution_at_each_moment_of_a_*_never_escapes` force every step of
  the attack at each point of a read. It depends on the file system updating `st_ctime` on
  every link and unlink, as APFS and HFS+ do (40,000 of 40,000 link and unlink operations
  changed it on APFS in testing). A network file system that caches attributes inside the
  workspace may not, and is not supported for this guarantee.
- **Mount points.** A mount inside the workspace is not a link and is not detected. Creating
  one needs root, or a disk image the user mounts.
- **The root's own ancestors are not pinned.** The walk starts at the root path. If a directory
  above the root is swapped, the real-path checks refuse what is then opened.
- **Hard links created after the check.** A hard link made to a file while it is being read
  changes its change time, so the read is refused. A link made after the read does not matter:
  the content was read while the file had one name. A file whose other names are all deleted
  becomes readable again.
- **Renaming an existing sensitive file.** Rules apply to names. If something else renames `.env`
  to `notes.txt`, `notes.txt` is an ordinary file.
- **Real paths are required.** If `F_GETPATH` fails, every filesystem tool refuses rather than
  skipping the real-path checks. A file whose absolute path exceeds 1,024 bytes is refused,
  because the kernel will not report it.
- **Case-sensitive volumes.** Names are compared case-folded, which on a case-sensitive APFS
  volume refuses more than strictly needed (for example a move of `src` into `SRC/x` when they
  are different directories is refused as "into itself"). The case-only rename test is skipped
  on a case-insensitive volume, the usual setup; the case-sensitive variant was not run.
- **Directory permissions.** Every parent is opened for listing. A file under a directory you
  may traverse but not list (mode `0o311`) cannot be reached.
- **Prompt injection stays possible.** Labels and escapes do not stop a model from following
  plain text in a file. See [Untrusted output](#untrusted-output).
- **Sensitive names are a safety net, not a secrets scanner.** Secrets stored under other
  file names are readable like any other workspace file, and `list_files` still shows the names
  of sensitive files and their sizes.
- **Cloud and network folders.** iCloud Drive "optimised storage" placeholders, SMB shares, and
  other file providers were not tested; reading a placeholder may make macOS download it.
- **Name-based exclusions.** Excluded directories are recognized by name only. A user's own
  directory called `venv` or `.cache` is also skipped by recursive listing and search, and a
  renamed `.git.bak` is an ordinary directory.
- **Large directories.** A scan reads a whole directory before sorting, so the entry and response
  limits bound the result, not the cost of scanning one huge directory.
- **Search time limit.** The time limit is checked before each file, so one search can
  overrun it by the time it takes to scan a single file (at most 1 MiB).
- **No audit log in environment mode.** File mode records every tool call (see
  [The gate](#the-gate-gatepy)). Environment mode, kept for old registrations, is read-only
  (writes are refused because it has neither approval nor an audit log) and logs refusals to
  stderr only.
- **Cleanup race.** Removing a failed file means a `fstatat` identity check followed by
  `unlinkat`. A process that renames the file away and puts its own file at the name in the
  instant between those two calls could have its file removed. This needs write access to
  the workspace and precise timing, and only matters when a write has already failed.
- **Hard kill mid-write.** If the server process is killed or the machine loses power while
  a file is being written, a partial file can remain. Normal errors and interruptions
  (exceptions, `KeyboardInterrupt`) are cleaned up. Other processes can see the file while
  it is being written.
- **Created files can still matter.** `write_file` cannot overwrite anything, but a new
  file can change how other tools behave, for example a new CI workflow under `.github/`,
  a new `conftest.py`, or a new script. Only protected and excluded locations are refused.
  Review what an AI client creates before running it.
- **MCP validation is lenient.** MCP calls are validated by the SDK, which coerces some values
  in both modes. In environment mode it also drops undeclared properties, as it always did: a
  `write_file` call with an extra property such as `"mode": "overwrite"` succeeds and the
  property has no effect. File mode refuses such a call.
- **Environment mode has no server-side approval.** In environment mode, calls are decided
  by the client, as before Milestone 6, and the startup switch is the only server-side
  control. File mode adds the gate: approval and an audit log for every consequential call.

### The gate (`gate.py`)

Every MCP call reaches its handler only through `Gate.call`:

1. Strict validation against the tool's input model (after the SDK's own validation), and
   reduction to one canonical JSON text (sorted keys, ASCII, no spaces) whose SHA-256 digest,
   over the tool name and that text, identifies the call. After this the caller's argument
   objects are never read again.
2. The permission decision, a function of the configuration and the tool's `risk` and
   `capability` only. Environment mode: no server-side approval, and a client can reach it
   only read-only. File mode: `READ_ONLY` runs; every other risk needs approval under the
   capability's policy, `every_call` or `once_per_session`; `EXECUTE`, the terminal, and
   unknown capabilities are always `every_call`.
2a. The tool's `precheck`, if it has one: the file-changing tools call
   `Workspace.check_change`, which applies the same path rules the change will (syntax,
   policy, protected locations, files Claude Code runs) and then looks at the path as it is
   (it must exist, or must not and have a real parent directory). A refusal here is a
   `refused` record with reason `invalid_operation`, and nobody is asked. It only refuses:
   the handler checks everything again on the directories it opens after approval, so the
   time between the two checks cannot let anything through, and a precheck that fails
   unexpectedly is logged and the question is asked as before.
3. Approval, one question at a time, bounded by `[approval] timeout_seconds`. The complete
   question is rendered for the chosen channel's display limits first; if it does not fit,
   the decision is `too_large` and nothing is shown or run.
4. A durable `started` audit record. If it cannot be written, the call is refused.
5. Dispatch through `ToolRegistry.ainvoke` on a new copy of the canonical form (plain
   handlers in a worker thread, through `invoke`, which validates strictly again; async
   handlers awaited). For a 2026-07-28 retry, the copy is of the canonical form stored with
   the pending question, not of the retry's arguments.
6. A `finished` record with the status (`succeeded`, `failed`, `cancelled`), duration, a safe
   error message (only messages written to be shown; otherwise the exception's type), and an
   `error_class`.

The description shown for approval and the audit target both come from the tool's
`describe(arguments)`, required by `ToolSpec` for every risk but `READ_ONLY` and present on
the read-only file tools too, for their audit target. It is given a model rebuilt from the
canonical form, so the human sees exactly the arguments that will run.

**Audit records.** In file mode every tool call is recorded, read-only ones included: `session`,
`call`, the client's `request` id, `client`, `protocol`, `tool`, `operation` (a fixed word per
tool), `risk`, `target`, `arguments_sha256`, `permission` (`allowed` or `approval_required`)
and `policy`, `approval` (decision and channel), `reason`, `status`, and on failure `error` and
`error_class` (`not_found`, `policy_refused`, `protected_path`, `outside_workspace`,
`link_refused`, `hard_link_refused`, `invalid_path`, `too_large`, `not_approved`,
`invalid_arguments`, `unknown_tool`, `refused_by_tool`, `filesystem_error`, `internal_error`).
Calls refused before they could run, including an unknown tool or invalid arguments, are
`refused` records. Each `refused` record, and each record of a call that needed approval,
has a `reason` from a fixed set: the approval decision (`approved`, `denied`, `timed_out`,
`cancelled`, `invalid_answer`, `unavailable`, `too_large`, the `REASONS` table), or the
refusing error's `audit_reason` (`invalid_operation` by default, `emergency_stop` for
`InputStopped`, `late_response` and `unknown_approval` for answers that match no open
question).

**A deferred question's life.** For a 2026-07-28 client the gate keeps each open question
(`_Pending`) with a random `approval_id` and its `approval_requested` record. The nonce sent
to the client is never logged; `approval_id` links the records instead. The question ends
once: when the matching retry arrives (`started`/`finished` or `refused`, with the id), or,
when it has expired, as `approval_ended` with `status: unanswered` and `reason: timed_out`.
That is written by `Gate.expire_pending`, which every call, every new question, and every
retry runs first, and which `server.main` runs with `stopping=True` when the server exits,
ending what is still open as `cancelled`. Expired nonces are remembered (the latest 256) so
that a late answer is refused as `late_response` and a made-up one as `unknown_approval`;
neither can approve anything, because an expired question is no longer in `_pending`. A
server killed with a signal writes no end for its open questions. The SDK rejects some of these before the gate sees them, so
`_Server.call_tool` sends calls to an unknown tool or with an unknown argument to the gate and
reports the SDK's own rejections (wrong types, missing fields) to `Gate.record_rejected`. That
record names the tool's arguments at fault and the kind of error, never a value or a key inside
one. Not recorded, because they never become a tool call: messages the SDK's protocol layer
answers with a JSON-RPC error, such as one with no tool name, with arguments that are not an
object, or sent before the session is initialised. Nothing runs for those. Targets never hold file contents, search patterns (only their length),
typed text, or command output; command arguments that look like credentials are replaced by
`<redacted>` (`terminal.redacted_arguments`, a name rule).

### Approval (`approval.py`)

- **Client dialog (MCP form elicitation).** Used when the client declared the capability.
  Over MCP 2025-11-25 and earlier the server sends `elicitation/create` while the call waits.
  Over MCP 2026-07-28, where a server may not send requests mid-call, the gate returns an
  `InputRequiredResult` with the question; the client asks the human and retries the same
  call with the answer in `input_responses`. The gate keeps the pending question keyed by a
  random nonce, bound to the tool and a SHA-256 digest of its validated arguments, expiring
  with the approval timeout, and removes it on first use. A retry with other arguments, a
  forged or replayed nonce, or an expired one approves nothing. The SDK also seals
  `request_state` with an ephemeral key.
- **Mac dialog.** A `CFUserNotification` alert (CoreFoundation, through `ctypes`), titled
  `Universal AI Tools - approval required`, with two buttons: "Don't Allow", the default
  button, so Return refuses, and "Allow". `show_mac_dialog` runs in a worker thread and waits
  with `CFUserNotificationReceiveResponse`; `answer_from_response` is the whole mapping: only
  the alternate response ("Allow") is yes, and a missing response, a cancel response, or an
  answer that arrives after the call was abandoned is not. On timeout or cancellation the
  gate withdraws the alert (`CFUserNotificationCancel`); the alert is also created with the
  approval timeout, so the system withdraws it even if the server is gone. `DialogHandle`
  serialises withdrawal and release under one lock (`close` cancels under the lock;
  `finished` clears the cancel function before the notification is released), so a late
  `close` from another thread can never touch a released alert. The channel is available only
  in a logged-in graphical session (`CGSessionCopyCurrentDictionary`), not over SSH. The alert
  is shown by the `UserNotificationCenter` process, which the input tools never touch.
- The form is closed (`extra="forbid"`, strict): only `{"decision": "approve"}` approves.
  Decline, cancel, `deny`, extra fields, empty content, errors, and silence all mean no.
- **The question is complete and unambiguous** (`render_approval`). Nothing is shortened.
  `ActionDescription.details` carry typed values: `ExactPath` and `ExactValue` are quoted, and
  marked `escaped` when they contain a character that cannot be seen or changes how text
  displays (Unicode categories C and Z other than U+0020, line breaks, tabs, and a combining
  mark at the start); then such characters are written as `\n`, `\t`, `\xHH`, `\uHHHH`, or
  `\UHHHHHHHH` and every backslash as `\\`. `ExactText` is shown line by line behind a `│`
  gutter (`┆` for continuations), with a header giving the line and character count and the
  final line break, the same escaping, and trailing spaces escaped. `ExactArguments` are
  numbered, one per line. Long lines are cut at a fixed width in display cells (wide
  characters count two) without changing a character. `tests/test_approval_integrity.py` reads
  rendered values back and requires the original exactly.
- **Display limits.** A request that does not fit the channel's limits is refused
  (`ApprovalTooLargeError`, decision `too_large`). The Mac alert's limits are fixed and
  conservative: 30 lines of 56 cells (`DEFAULT_DESKTOP_DIALOG_LIMITS`), because the alert wraps
  text at a fixed width; how much a very long alert shows has not been measured. The client's
  are fixed at 200 lines of 100 cells and 20,000
  characters: MCP lets a server learn nothing about how much of a message a client displays,
  and whether Claude Code and Claude Desktop show that much in full is unverified.

### The trusted runtime (`trusted.py`)

What the file tools must never change, found from the running process rather than from file
names: see the module docstring and the threat model. `build_registry` gives the workspace
`TrustedPaths.for_service(service)`. Its runtime part (`trusted._Runtime`, one per process,
from `workspace.runtime_trusted_paths`) is refreshed before every check: modules imported
since the last check, a changed `sys.path` and the `.pth` files in its new entries,
setuptools editable-finder mappings. The places from which macOS runs programs by itself
(`trusted.autostart_paths`: `~/Library/LaunchAgents`, `/Library/LaunchAgents`,
`/Library/LaunchDaemons`, the login-items database folder
`~/Library/Application Support/com.apple.backgroundtaskmanagementagent`, and
`~/Library/Scripts/Folder Action Scripts`) are protected too, because a file written there
runs a program later. `Workspace` checks it in `_require_unprotected`, called lexically
before anything is opened and again, in `_require_allowed`, on the real path of every
location a `CREATE` or `MODIFY` touches: so another case, a symlink given as the protected
location, or a renamed parent is caught.

**Comparison on APFS.** `trusted.normalize` reduces every protected location and every
candidate to `unicodedata.normalize("NFD", path).casefold()`. `os.path.normcase` folds case
on Windows but does nothing on macOS, and `os.path.realpath` keeps the spelling it was given,
while APFS ignores case and Unicode normalization by default: before the port, the Claude Code
guard compared `~/.CLAUDE/settings.json` and `~/.claude/settings.json` as different paths
although they are the same file, so a change of case could pass the guard. Folding on a
case-sensitive volume only makes more paths match, so it only protects more. Comparisons use
the folded form; filesystem calls (for example the guard's hard-link `stat`) use the real path
as it is on disk. A `sys.path` entry or Python
prefix that strictly contains the workspace protects nothing in it (Python imports only its
direct entries); any other protected location containing the workspace protects all of it.
`server.check_isolated_start` refuses to run at all when the current directory is on
`sys.path` (started without `-I` or `-P`): a file there may already have replaced a module.

With an editable install, the checkout's `src` is on `sys.path`, so a server run from it can
read but never change its own repository's source. Working on this repository through the
tools needs a separate, non-editable install.

### The config file (`settings.py`)

TOML, validated by strict pydantic models with unknown keys forbidden. `ServiceConfig`
carries the environment-mode `AppConfig` (workspace, log level, write switch) plus the
approval, filesystem, terminal, screen, input, and audit settings. `load_service_config`
picks the mode: `UNIVERSAL_AI_TOOLS_CONFIG` set means file mode, and then setting any
individual variable as well is an error. The config file, its directory, and the audit log
must be outside the workspace, and the workspace must not contain Claude's settings
(`~/.claude`, `~/.claude.json`, `~/Library/Application Support/Claude`).

The default location is `~/.universal-ai-tools/`, the same folder for both clients, so they
share one audit log, one emergency-stop file, and one input lock. Apps are named in the
config by bundle identifier (`[input] allowed_processes`, `[input] launchable`, for example
`com.apple.textedit`), compared case-folded.

### Changing files (`file_actions.py`, `workspace.py`)

- `Workspace.replace_file` reads the existing file through the same pinned, verified path as
  `read_bytes`, with the real-path check under `Operation.MODIFY`, computes the new content,
  writes it to a new temporary file in the same pinned directory (created exactly as
  `create_file` creates files, `O_EXCL`, flushed), checks that the original's identity did
  not change, and renames the temporary file over it (`renameat`). The rename replaces the
  directory entry and never writes through a link. On any failure the temporary file is
  removed and the original is untouched.
- `Workspace.make_directory` creates one directory under a pinned parent, after the
  real-path check under `Operation.CREATE`.
- `Workspace.move` pins both parents, refuses links, a destination inside the source, and an
  existing destination, checks the source's real path under `MODIFY` and the destination's
  under `CREATE`, and renames with `renameatx_np(RENAME_EXCL)`: the kernel refuses
  atomically if anything exists at the destination, so there is no check-then-rename race. A
  rename that only changes the case of a name on a case-insensitive volume is the same entry,
  and the kernel allows it (`_require_new` also accepts it, by inode). Afterwards the item at
  the destination must be the one that was moved.
- `Operation.MODIFY` follows the `CREATE` rules: repository metadata, sensitive directories,
  sensitive file names, and excluded directories are refused.

### Reading documents and finding files (`documents.py`, `filesystem.py`)

`read_document` (file mode only, so the environment mode's surface is unchanged) reads a
`.docx`, `.xlsx`, or `.pptx` file through `Workspace.read_bytes`, so the boundary, link,
hard-link, and credential-name rules are the ones `read_file` uses. The zip package is opened
in memory with the standard library and never unpacked to disk; no macro or program runs.
Untrusted packages are bounded: 25 MiB on disk, 5,000 parts, 32 MiB for any one part and
128 MiB in all once unpacked (read with a bounded `read`, so a zip bomb stops there, whatever
the headers claim). XML must be UTF-8 or ASCII (NUL bytes or another declared encoding are
refused, so UTF-16 or UTF-7 cannot hide a DTD from the byte check), and any `<!DOCTYPE` or
`<!ENTITY` is refused before parsing, so no entity can expand or reach outside. Relationship
targets are names inside the package; one that climbs above its top is ignored. Older binary
formats and PDF are refused with a pointer to what reads them (Claude Code's Read tool for
PDF).

`list_files` takes an optional `name_pattern`: a glob matched case-insensitively against each
entry's own name (never a path: `/`, `\`, and NUL are refused). The walk is the same one, so
links are still not followed and excluded directories are not entered; with a pattern it
looks at no more than `max_list_examined` (50,000) entries and says so
(`max_entries_examined`).

### Creating documents and checking results (`document_writer.py`, `verification.py`)

`create_document` (file mode, under `[filesystem] write`) writes a new `.docx`, `.xlsx`, or
`.pptx` with the standard library (`zipfile` and XML text), so there is one way to make an
Office file inside the boundary and no new dependency. No document library was installed on
the development Mac, and an external converter would be a second, unconfined path. The input
model refuses everything it can before the approval is asked: a content field that does not
match the extension, characters XML cannot hold, a non-finite number, a reserved or repeated
sheet name, too many cells, bullets nested too deep. All text is escaped; a cell is a string,
number, or boolean, and never a formula, so text from an untrusted page cannot become a
calculation in the user's spreadsheet. A whole number of 10^15 or more is stored as text,
digit for digit, because Excel keeps 15 significant digits. One beyond 2^53 - 1 is refused:
Claude Code parses arguments in JavaScript, whose numbers are doubles, so such a number may
arrive with other last digits (12345678901234567890 arrives as 12345678901234567000), and the
JSON the server receives carries no sign of it. Below that limit every whole number arrives
exactly. The server cannot recover digits a client changed; it can only refuse to present a
number past that limit as exact. The approval shows the whole content (`render`), and
the audit log records only the path, format, and size. The file goes through
`Workspace.create_file`, so it never overwrites and the path rules are `write_file`'s. It is
then read back through `Workspace.read_bytes` and parsed with `documents.extract_text`, the
reader `read_document` uses: `verified` is true only if the bytes are those written, the
section count matches, and every heading, sheet name, or slide title is found.

`verify_files` (file mode, read-only) is the check Claude makes before calling a step done and
before redoing one that may have run. For up to 20 files it reports each one separately:
exists (or refused, which is not the same as missing), size, SHA-256, whether an Office file
opens and its sections, and which expected texts are missing. It shares one read budget
(100 MiB) across the call and refuses a response over the response limit.

Workflows have no server-side planner, state, or journal. The `workflow-runner` skill tells
Claude Code to plan, keep one task per step in its own task list (completed, failed, skipped),
check each result, and check an effect with `verify_files` before repeating a consequential
step. The server's part is to make a repeat safe even when that check is skipped: creating a
file or a document never overwrites, and moves never overwrite.

### Command execution: disabled (`terminal.py`)

General command execution on the Mac is disabled. A program started by the server runs
with the user's rights, and this server has no boundary that would stop it from changing the
server's code, Python environment, configuration, or audit log: no sandbox profile or
separate account is used, and none has been built and verified. A
program-name allowlist does not help, because interpreters and test runners (`python`,
`pytest`, `npm`) execute whatever the project or their arguments contain. So the capability is
off, in three independent places:

1. `settings.service_config_from_data` refuses `[terminal] enabled = true`
   (`TERMINAL_DISABLED`), so no config file can turn it on; the CLI cannot either.
2. `tools.build_registry` never registers `run_command` and never imports `terminal`,
   whatever the `ServiceConfig` says (a configuration forced on in code still gets no tool).
3. `Gate.policy_for` gives any `EXECUTE` tool `every_call`, ignoring `once_per_session`, so a
   code-executing tool added later would need a fresh approval for each call.

Indirect routes: the file tools cannot write into the protected runtime (no planted module or
`.pth` file) or into LaunchAgents, LaunchDaemons, login items, or Folder Action scripts. Input
tools refuse terminals, Finder, the Dock, Spotlight, and shortcuts such as Cmd+Space. What is
not covered: a file the user later opens or runs themselves, another program on the Mac, and
Claude Code's own shell tool, which this server does not control. Commands can run in a
Docker container instead (see [Commands in a sandbox](#commands-in-a-sandbox-sandboxpy)).

`terminal.py` is kept, ported to macOS, with its tests (`test_terminal.py`, and the gate's
handling of an `EXECUTE` tool in `test_approval_integrity.py` and `test_audit_completeness.py`,
through `service_support.registry_with_terminal`):

- programs resolved once to absolute paths and offered by the name they were listed under
  (Homebrew and uv install `python` as a symlink to `python3.13`; the listed name is kept);
- `BLOCKED_PROGRAMS`, checked on the listed name and the symlink target before the file is
  read: shells, launchers that run another program (`env`, `xargs`, `nohup`, `arch`,
  `open`, `osascript`, `launchctl`, `shortcuts`, ...), and privilege, keychain, privacy,
  and system tools (`sudo`, `security`, `tccutil`, `csrutil`, `defaults`, `diskutil`, ...);
- a file must be a Mach-O program or a `#!` script, and a script whose interpreter (or
  `/usr/bin/env` target) is blocked is refused;
- no shell, a pinned working directory, an allowlisted environment (`PATH`, `HOME`, `TMPDIR`,
  `LANG`, ...; never `SSH_AUTH_SOCK` or client tokens), capped and escaped output, one command
  at a time;
- no job object exists on macOS: the program gets its own session and process group, and
  while it runs its descendants are recorded through `libproc` (`proc_listchildpids`, with
  each process's start time from `proc_pidinfo`); when it ends, times out, or is cancelled,
  the group and every recorded descendant still running are killed, and a recorded id is
  killed only if its start time still matches, so a reused id is never a victim. A
  descendant that starts and leaves its group between two checks (about 20 ms apart) can
  escape.

None of that confines the program, which is why it stays unreachable.

### Commands in a sandbox (`sandbox.py`)

`run_in_sandbox` runs one command in a new Docker container that is deleted afterwards: the
workspace mounted at `/work` (read-only unless `[sandbox] writable = true`), no network unless
`[sandbox] network = true`, `--cap-drop ALL`, `no-new-privileges`, user `1000:1000`, a
read-only root file system, CPU, memory, process, and time limits, and only the configured
image, which must already be present (`--pull never`). Every run needs approval. The `docker`
program is found on PATH or where Docker Desktop for Mac puts it (`~/.docker/bin`,
`/usr/local/bin`, `/opt/homebrew/bin`, `/Applications/Docker.app`, `~/Applications/Docker.app`),
resolved through its symlinks, and trusted only by the SHA-256 of that real file recorded by
`sandbox trust`: Docker Desktop can live in a folder the user's own programs can change (on the
development Mac it is on the Desktop). The container boundary is Docker's.

### Screen and input (`desktop/`)

`desktop/tools.py` makes every decision; `desktop/macos.py` (`MacBackend`) only reports facts
and performs the action, through PyObjC: Quartz for windows, screenshots, and events, AppKit
for apps, and the Accessibility API (HIServices) for focusing windows, hit-testing, and
reading what typing produced. Nothing in `desktop/` is imported unless `[screen]` or `[input]`
is enabled.

- **Evidence, not intent.** Every input result has `done` (the input was sent) and
  `verified`: `true` only when the tool read the result back from the app and it matched
  (`type_text` reads the focused field; `set_element_value` reads the element's value,
  line endings normalized), `null` when nothing could be read back (clicks, keys, scrolling,
  unreadable fields). A read-back that differs is an error, never `false`, so no caller can
  mistake it for success.
- **Coordinates.** Window bounds (`CGWindowListCopyWindowInfo`), mouse events, and capture
  regions are all in global display points (origin at the top-left of the main display), so
  a point read from a screenshot maps back exactly whatever the Retina scale is.
- **Windows.** `list_windows` lists layer-0 windows with a size, front to back, each with its
  app's bundle identifier (`NSRunningApplication`) and whether its process runs as root or as
  another user (`proc_pidinfo` owner; unreadable counts as root). Only layer-0 windows are
  "normal"; menus, the menu bar, the Dock, alerts, and overlays are refused as targets.
- **Screenshots.** `CGWindowListCreateImage` (deprecated since macOS 15, still working on
  macOS 26.6), redrawn into a known 32-bit BGRA bitmap of the requested size so row padding
  does not matter, encoded as PNG in pure Python (`desktop/png.py`), and returned as MCP image
  content; kept only in the MCP response.
- **Hit-testing (`window_at`).** Window geometry cannot answer "which window is under this
  point" on macOS: the Dock keeps an invisible window over the whole screen at layer 20,
  above every app, and the live test found every click refused. The backend asks
  Accessibility (`AXUIElementCopyElementAtPosition`), which hit-tests as the window server
  routes a click, traces the element to its window, and matches that window to a window id by
  owner and frame. Anything else (the Dock, a menu, an alert, no match) gives 0, and the
  click is refused.
- **Focus.** Since macOS 14 an app is activated only cooperatively, and a request from a
  background process is ignored (the live test found focusing failed). The backend raises the
  window (`AXRaise`, `AXMain`) and sets the app's `AXFrontmost` through Accessibility, then
  checks that the window is in front.
- **Input.** `CGEventPost` at `kCGHIDEventTap`: mouse events with a click count, scroll-wheel
  events in lines, key events with explicit modifier flags, and typing as Unicode key events
  (`CGEventKeyboardSetUnicodeString`), one character about every 20 ms, with Return and Tab
  sent as keys. Keys are macOS virtual key codes; letters and punctuation are ANSI (US)
  positions. `focused_text` reads the focused control's `AXValue` (never of an
  `AXSecureTextField`) to check what typing produced.
- **Permissions.** macOS grants Screen Recording (without it a screenshot shows only the
  desktop and the menu bar) and Accessibility (without it posted events are silently dropped)
  to the app that runs the server: Terminal, iTerm, or VS Code for Claude Code, Claude for
  Claude Desktop. The backend checks both (`CGPreflightScreenCaptureAccess`,
  `AXIsProcessTrusted`) and refuses with a message naming the setting instead of returning a
  misleading picture or sending input that would vanish.

Input safeguards, checked under a lock shared by every server process of the user
(`flock` on `~/.universal-ai-tools/input.lock`), so the two clients' servers never interleave
input: the named window must exist, must not belong to a protected app (by bundle
identifier: Claude, Codex `com.openai.codex`, terminals and editors including every
`com.jetbrains.*` app, Finder, the Dock, Spotlight, the menu bar and Control Centre,
`UserNotificationCenter` and `SecurityAgent`, System Settings, Keychain Access, Activity
Monitor, Script Editor, Automator, Shortcuts, password managers), must be a normal (layer-0)
window, must not belong to this process or to a process running as root or another user, must
be in `[input] allowed_processes` if that is set, and no system alert may be on screen
(`approval_dialog_open` treats any `UserNotificationCenter` window as an open approval). Then
the window is brought to the front and, for clicks and scrolls, must be the window under the
point by the Accessibility hit test, inside a screenshot no older than five minutes. Typing
re-checks the pointer, the focus, and the absence of alerts every four characters. Refused
keys: Fn and Globe; refused shortcuts: Cmd+Space (Spotlight), Control+Space, Cmd+Option+Space,
Cmd+Option+Esc (Force Quit), Cmd+Option+Shift+Esc, Control+Cmd+Q (lock screen), Cmd+Shift+Q and
Cmd+Option+Shift+Q (log out), and Control+Option+Esc (the user's stop hotkey).

### The Claude Code guard (`guard.py`)

Claude Code's built-in tools (Bash, Write, Edit, MultiEdit, NotebookEdit, Read, Glob, Grep;
and PowerShell, which can be installed on macOS, is treated as a command tool too) do not call
the MCP server. The guard is a Claude Code hook, registered by `setup` in
`~/.claude/settings.json` for `PreToolUse`, `PostToolUse`, and `PostToolUseFailure` with the
matcher `*`, in exec form (`command` is the runtime's `bin/python`, `args` are
`-I -m universal_ai_tools.guard --config <file>`), with `"onFailure": "block"` on
`PreToolUse`.

Per call it reads only the `version`, `[audit]`, and `[guard]` keys of the config file, with
`tomllib` and no pydantic (timing was measured on Windows, about 0.3 s per call, and has not
been measured on the Mac), builds the same protected set as the file-mode server
(`TrustedPaths.for_state`) plus the home directory's shell and Git startup files (`.zshrc`,
`.zprofile`, `.zshenv`, `.zlogin`, `.zlogout`, bash, csh, and fish startup files,
`.gitconfig`, `.config/git`), and classifies the tool:

- **change**: the target's real path (symlinks resolved, then compared case-folded and
  NFD-normalized, see [The trusted runtime](#the-trusted-runtime-trustedpy)) is refused if it
  is protected, except Claude Code's memory (`~/.claude/projects/*/memory`) and plans
  (`~/.claude/plans`); if any component is repository metadata or a credential directory; if
  it is a project's `.claude/settings.json`, `.claude/settings.local.json`, or
  `.claude/hooks`; or if the file has more than one hard link (checked with `stat` on the real
  path as it is on disk). Other `.claude` contents, `.mcp.json`, `.vscode/tasks.json`,
  credential-looking names, and existing executable files (Write keeps a replaced file's
  mode, so a changed program would run the next time a command starts it) are asked.
- **read**: Claude Code's login token is refused; credential-looking files and directories
  are asked.
- **command**: asked by default; with `commands = "routine"`, asked unless
  `routine_commands.why_not_routine` accepts it as a read-only check (after the GUI scan
  below, which still asks), checking every program Claude Code's shell may run for it as
  read from Claude Code's shell snapshots (its PATHs, aliases, and functions; `grep` and
  `find` there run ugrep and bfs); with `commands = "claude"`, asked when its text names a
  protected location or a marker such as `.claude` or `hookspath`, or when
  `gui_commands.scan` finds that it can drive the screen, keyboard, or mouse directly or
  cannot analyse it. The scan parses the command with `shlex` into simple commands, unwraps
  wrappers (`env`, `sudo`, `xargs`, `timeout`, ...), re-parses `sh -c` and `eval` (to depth
  4), compares program names (case-folded) with `GUI_PROGRAMS`, searches the text with
  quotes and backslashes removed for GUI programs and APIs (`GUI_APIS`), and reads scripts
  the command runs (up to 1 MiB). Substitution, a program chosen at run time, code from a
  pipe, an unreadable script, PowerShell, or a failing scan count as uncertain, which asks.
  A compiled program or imported code can still drive the GUI unseen; `"ask"` covers that.
  In `"ask"` mode the question names what the scan found.
- **other** (MCP tools, web, agents): no answer.

A refusal is exit code 2 with the reason on stderr, which Claude Code documents as blocking
regardless of any other decision; a question is the documented
`hookSpecificOutput.permissionDecision = "ask"` JSON, which Claude Code shows as its prompt
even in auto mode. The guard never returns `allow`. A change or command is recorded durably
before it runs (`guard_check`); if that record cannot be written, it is refused. Every call
is recorded after it ran (`guard_finished`). Commands are recorded with credential-looking
values redacted (`guard.redact`); contents and edit strings are never recorded.

The guard runs from the **protected runtime**: `install` creates
`~/.universal-ai-tools/runtime` (a virtual environment made by the base Python) and installs
the package into it, non-editable; `setup` points the hook and the MCP registrations at its
`bin/python`. That directory is inside the protected state directory, so the guard protects
the code it runs, while the checkout stays editable. Updates replace only the package's own
pure-Python files (`--force-reinstall --no-deps`), which works while hooks and servers run.

Limits: the guard cannot confine an approved command, which can change everything it
protects. A project's settings can set `disableAllHooks` (Claude Code reads the value left
after settings precedence); the guard refuses Claude's file tools that change project
settings, but not a command or a manual edit. A managed settings file with
`allowManagedHooksOnly` would close that, and needs an administrator. The guard was installed
and used in live Claude Code sessions on the Mac from 2026-11-29. MultiEdit's and
NotebookEdit's input fields are not in Claude Code's hook documentation; the guard checks
`file_path`, `notebook_path`, and `path` for every change tool, and treats an unknown
built-in tool whose name contains `Edit` or `Write` as a change.

#### The routine check's race

`commands = "routine"` decides by looking at program files, then Claude Code's shell runs the
command by path after the hook returns. Nothing ties the file the guard checked to the file
the shell starts, so a program replaced in between runs unchecked. Checking twice, or
comparing hashes, only moves the window: the hook cannot hand the shell an open file.

Where it matters. `/bin` and `/usr/bin` are root-owned and protected by System Integrity
Protection, so their programs cannot be swapped. Every other routine program is in a folder
you can write: the Claude Code program behind `grep`, `find`, and `rg`
(`~/.local/share/claude/versions`), `.venv/bin/ruff`, `~/.local/bin/uv`, and Homebrew.

What Claude itself can do. Write, Edit, and NotebookEdit are asked before they change an
existing executable file (they keep its mode); a file they create is not executable; a Bash
command that creates, copies, links, or renames a program is not routine, so it is asked;
and the MCP server's file tools work only in the workspace, with approval. So within this
design Claude cannot swap a program without a question you see.

What is left. A process the guard does not mediate, running at the same moment: a command
you approved earlier that is still running in the background, another app, or an updater.
Such a process already has your rights and can do whatever the swapped program would do
directly; the race gives it nothing it does not have. Closing the window would need a
different execution design (the shell starting a pinned, read-only copy, which needs an
administrator to create, or executing an open file, which macOS has no call for), so it is
documented rather than mitigated.

### Controls by name and the emergency stop (`desktop/ax.py`, `desktop/stop.py`)

`ax.py` is the Accessibility client. `AXTree.inspect` walks a window's `AXChildren` depth
first, bounded by the requested limit, depth 30, 6,000 nodes visited, and 4 s, with the app's
messaging timeout set to 1 s (`AXUIElementSetMessagingTimeout`) so a hung app cannot hold the
server. Unnamed layout elements (groups, scroll areas, split groups) are walked through but
not listed. Roles map to the tools' vocabulary (`AXButton` button, `AXTextField` edit,
`AXTextArea` document, `AXCheckBox` check box, `AXRow` list item, `AXTable` table, ...).
Actions come from what each element supports: `AXPress` gives invoke (toggle for check boxes
and radio buttons), a settable `AXSelected` gives select, settable `AXDisclosing` or
`AXExpanded` give expand and collapse, a settable `AXValue` on a text role gives set_value,
and a settable `AXFocused` gives focus. An `AXSecureTextField` is reported as a password
field and is never read or set. Elements are remembered under integer handles; `Desktop` maps
them to `e<n>` ids per inspection (at most 5 inspections kept; older ones release their
elements). `act_on_element` re-reads the element (`element_state`) under the input lock and
checks its process, enabled state, password flag, and supported actions before acting; an
app that does not answer in time (`kAXErrorCannotComplete`) is reported as sent but
unfinished. `read_table` reads `AXRows` and their cells, with headers from `AXColumns`.

`stop.py`: the stop is a file in the state directory, so every server process sees it and it
outlives a restart; the in-memory fallback covers an unwritable directory. Control+Option+Esc
(the banner helper) and `universal-ai-tools input stop` latch it. `Desktop.target`, which every
input action goes through, checks it first, and refuses unless the backend confirms the stop
hotkey is held (`stop_hotkey_ready`); `type_text` checks it every few characters. The mouse is
not watched (the corner and mouse-movement stops were removed on 2026-11-29 at the user's
request), so the hotkey must work before any input runs.

### Grants, the banner, and the stop hotkey (`desktop/grants.py`, `desktop/banner.py`)

A `ToolSpec` may carry `grant`, a function from its validated arguments to the id of an
active grant covering the call (input tools: `Desktop.grant_for`, which resolves the target
window's program, refuses protected or disallowed windows, and returns nothing while input is
stopped), and `always_ask`. The gate consults `grant` only when approval is needed and never
for an `always_ask` or code-executing tool; a covered call is recorded as approved through
channel `grant` with the grant's id, then runs through the same handler checks as any other.
`request_input_grant` is `always_ask`. Its `describe`, which runs before the user is asked, calls `Desktop.check_grant` (every limit below, and the stop; an exception there refuses), so no approval is asked for a grant that would be refused. Its handler, which runs only after approval, checks again:
the programs against `allowed_processes` and the protected list, and the minutes against
`max_grant_minutes`, and against `SENSITIVE_GRANT_MINUTES` (5) when a program is sensitive.

Sensitive apps (`desktop/sensitive.py`: browsers by bundle id and family prefix, mail,
messaging, the App Store and finance apps, plus `[input] sensitive_processes`): `grant_for`
receives the call's arguments and never covers a `consequential` action there (a click,
`invoke_element` other than focus, `press_keys` with any key outside Tab, arrows, Home/End,
Page Up/Down, Backspace, Delete, Escape, and `type_text` with a line break), nor any call
whose arguments it was not given. `ToolSpec.ask_each_time` (`Desktop.needs_own_approval`)
makes the gate treat `once_per_session` as `every_call` for such a call; if it raises, the
call is asked.

`GrantStore` keeps a process's grants in memory with a monotonic expiry and a wall-clock issue
time. Revocation writes the wall-clock time to `grants-revoked` in the state directory; a grant
issued earlier is void in every process. An unreadable file voids every grant.

`banner.py`: AppKit windows and Carbon hot keys need an event loop on a process's main
thread, and the server's main thread serves MCP, so the banner runs in a helper process.
`BannerHost` (in the server, started by `MacBackend.start_overlay` when input is enabled)
starts `python -I -m universal_ai_tools.desktop.banner`, sends it the text of
`Desktop.banner_text` as JSON lines on stdin about once a second, and reads lines from its
stdout: exactly `hotkey` calls `Desktop.hotkey_pressed`, which stops input and revokes every
grant; `held` and `unheld` say whether the helper holds the hotkey, and the helper's exit
counts as unheld (`BannerHost.wait_held`, which `MacBackend.stop_hotkey_ready` waits on for
up to 5 s). When the helper exits, the host closes both pipes and reaps it. The helper is an
accessory app (no Dock icon, never active) that shows a borderless, non-activating `NSPanel`
at the status window level, ignoring mouse events, on every Space, at the top centre of the
main screen, and registers Control+Option+Esc with Carbon's `RegisterEventHotKey`: macOS
reports only that combination, so no other keystroke is seen and no permission is needed.
The registration is not exclusive: with several server processes, each one's helper gets the
press. A helper that cannot register (another app holds the combination) retries every 5 s.
The helper quits when its stdin closes, that is, when the server exits. If it cannot start or
cannot hold the hotkey, input is refused, because there would be no stop.

### Opening apps (`desktop/launch.py`)

`launch_app` opens an app listed in `[input] launchable`, by bundle identifier, and nothing
else. Terminals, script editors, Automator, Shortcuts, System Settings, Activity Monitor,
Keychain Access, Disk Utility, Finder, password managers, Claude, and editors are refused
(`REFUSED_BUNDLES`) whatever the list says. Every copy Launch Services knows for the
identifier is considered, each by its real location (symlinks resolved): it must be an `.app`
folder in `/Applications` or `/System/Applications`, its `Info.plist` must carry the requested
identifier, and its code signature must be valid and issued by Apple (`SecStaticCodeCreate
WithPath`, requirement `anchor apple generic`, checking all architectures and nested code):
an admin user's programs can write to `/Applications` without a password, so the location
alone proves nothing. The app is opened with no documents and no arguments through
`NSWorkspace.openApplicationAtURL_configuration_completionHandler_`, as if from the Dock, and
never waited for. Every launch needs approval (`always_ask`).

### Claude Code plugin (`plugin/`)

The plugin is Markdown and JSON only (a test refuses anything else): six skills
(`plugin/skills/<name>/SKILL.md`, including `workflow-runner` for multi-step requests), two
agents (`plugin/agents/*.md`), `.mcp.json`, and
`hooks/hooks.json`. Every skill has the same sections (when to use, scope, tools, steps,
security, failures, verification, done when, report); none sets `allowed-tools`, so nothing
is pre-approved, and every tool a skill names must exist in the registry (`test_plugin.py`).

`.mcp.json` registers `universal-ai-tools` with `${HOME}/.universal-ai-tools/runtime/bin/python
-I -m universal_ai_tools.server` and `UNIVERSAL_AI_TOOLS_CONFIG=${HOME}/.universal-ai-tools/
config.toml`: the entry `setup` writes, with `${HOME}` for the home directory. Claude Code
connects once to servers with the same command, preferring the user-scope entry, so with
`setup` the tools keep their names (`mcp__universal-ai-tools__*`); alone, the plugin's copy
runs (`mcp__plugin_universal-ai-tools_universal-ai-tools__*`). Verified live: the entry
starts the server when nothing else does, and is joined with the user-scope one otherwise.
The desktop-operator agent allows both name forms and nothing else.

The guard refuses changes through Claude Code's file tools to a plugin's manifest or a marketplace's (`.claude-plugin/plugin.json`, `marketplace.json`), and, in a folder that is a plugin (a `.claude-plugin` folder, or `skills`, `agents`, or `hooks/hooks.json` beside the file), to `hooks/hooks.json` and `.mcp.json` (`guard.plugin_configuration`), on the real path, case- and Unicode-folded; a `hooks/hooks.json` elsewhere is asked. The rule is in the guard, which the plugin cannot change, so editing the plugin cannot remove it.

`hooks/hooks.json` holds the guard's three hooks as `setup` writes them (shell form with
`$HOME`), with `onFailure: "block"` on `PreToolUse`. Claude Code runs a plugin's hooks in
addition to the user's (it does not merge the copies), so with `setup` the guard runs twice
per call: verified live, two `guard_finished` records per tool call. A deduplicating switch
was rejected because it would fail open when user settings are not loaded
(`--setting-sources`).

### Client registration (`clients.py`, `cli.py`)

Never imported by the server. `setup` writes the config file (diff shown, backup kept), plans
the Claude Desktop change (`~/Library/Application Support/Claude/claude_desktop_config.json`)
as a full before/after text, refuses JSON that is invalid or not an
object, backs up, re-reads before writing (refusing if the file changed meanwhile), and
writes atomically. Claude Code is changed only through `claude mcp add-json --scope user`;
`~/.claude.json` is only read, to detect existing and shadowing `local` registrations.
`doctor` starts the server from the registration entry and performs a real MCP handshake,
compares the runtime's package with the checkout's and its dependency versions with the lock,
and checks the guard: each event's hook must run exactly what `setup` writes (command,
config, timeout, `onFailure: block` before a call). It then reads the `PreToolUse`
matchers as Claude Code does (`clients.matcher_covers`: `*` or empty is every tool, names
joined by `|` are exact names, anything else a regular expression) and works out which of the
guard's tools are not checked before they run. Leaving out a file-changing tool is a
failure; leaving out others, such as Bash, is a warning that names them and says only Claude
Code's own permissions apply to them, and whether `PostToolUse` still records them. The
installed hook is then run on sample calls (a refused change to Claude's settings, an
ordinary change, and a command only if commands reach it). `install` and `doctor` never
suggest running `setup` to widen a narrowed guard.

### Removed: the API agent

See [The correction in Milestone 6](#the-correction-in-milestone-6) and
`legacy/api-agent/README.md`.

### Planned: stronger containment

The checks in `workspace.py` run inside the server process, with the rights of the user who
started it. They cannot stop a concurrent process from presenting a file the server's user
can read under a name inside the workspace, if the file system's change times cannot be
trusted (see the hard-link limitation above). Stronger
protection has to come from outside the process. These are **future requirements**, and
neither is implemented or enforced today:

- **Dedicated OS user (privilege separation).** Run the server as its own account. This is
  effective **only if that account cannot read any sensitive file outside its authorized
  workspace**. A hard link does not change a file's owner or permissions, so a linked file
  stays unreadable to the server only when its permissions already deny that account. Any
  file the account can read (world- or group-readable, or granted by an ACL) remains
  exposed.
- **Filesystem isolation.** This is effective **only if no hard link can cross the security
  boundary**: the workspace must sit on a volume (for example a separate APFS volume or a disk
  image) that holds no file the server must not read. A hard link cannot cross filesystems (`EXDEV`), so a link inside
  the workspace can then only point at another workspace file. A container or a bind mount
  does **not** solve this on its own. A bind mount shows part of the same filesystem, so a
  link can be created through any other path to it, and a linked file is the same file in
  every view.

### Planned: execution tiers

Milestone 4 removed its `run_command`. Its model, where a process receives workspace paths and
an argument policy tries to contain what it does, cannot be made sound: every serious finding
in its security review came from what a tool did on its own after passing validation. The
Milestone 6 terminal did not try: it confined nothing and asked the human to approve each
command instead. It is now disabled (see
[Command execution: disabled](#command-execution-disabled-terminalpy)), because approval
cannot stop an unconfined program from changing the server itself. The tiers below remain
the design for running commands at all; **none of them exists yet**.

The rule for all later work: **the server does all workspace I/O, and a tool never receives a
workspace path.** That removes links, imports, configuration discovery, and repository
metadata as routes, instead of validating each one.

| Tier | Runs what | Boundary | State |
| ---- | --------- | -------- | ----- |
| 0. Filesystem tools | Server code only | The policy and handle-based reads | **Implemented** |
| 1. Bytes-only adapters | A trusted tool that does not execute its input | The server reads verified bytes; the tool gets stdin, an empty directory, and fixed arguments | Planned, for Ruff only |
| 2. Sandboxed execution | Anything, including project code | OS or VM isolation over a disposable snapshot | Planned |

Tier 2 goes through a generic `SandboxBackend` interface. A backend receives a request and a
**copy** of the workspace, never a mount. The copy is built through the verified read path under
`Operation.READ`, so it leaves out `.git`, links, hard links, and sensitive files. A backend
gets no host paths and no network by default, has CPU, memory, process, disk, and time limits, and
returns bounded output and any changes as a reviewable patch. A hostile test program must fail
to reach anything outside the sandbox on that machine, or the execution tool is not registered.

`pytest`, `mypy`, and `git` can return only in Tier 2. Argument validation and `shell=False`
would remain as input hygiene and do not count as isolation. An OS sandbox shares the host
kernel, so deliberately hostile code needs a VM.

Per-capability gating and an audit log of authorized and denied calls now exist (`gate.py`, `audit.py`).

### Configuration (`config.py`)

- `load_config()` reads only the workspace, log-level, and write-tools variables, and checks
  whether the removed command variables are set. It never iterates over, stores, or returns the
  rest of the environment. Optional values are trimmed; empty or whitespace-only optional
  values are treated as unset.
- `enable_write_tools` defaults to `false`. A string value must be `true` or `false`
  (case-insensitive, after trimming); anything else is a validation error. Pydantic's usual lax
  booleans (`1`, `yes`, `on`, ...) are deliberately rejected, and the field is `StrictBool`, so
  non-boolean values passed in code are rejected too. The error message names the variable but
  does not echo the rejected value.
- `REMOVED_SETTINGS` lists `UNIVERSAL_AI_TOOLS_ENABLE_COMMAND_TOOLS` and
  `UNIVERSAL_AI_TOOLS_COMMAND_ALLOWLIST`. Any non-blank value, including `false`, is a
  `ConfigError` that does not echo the value. Nothing reads them for any other purpose, so a
  stale registration fails visibly instead of being ignored by a server expected to behave
  differently. `pytest`, `mypy`, and `git` cannot be enabled by any configuration.
- `AppConfig` is a frozen pydantic model with `extra="forbid"`, so unknown settings are
  errors rather than silently ignored.
- Workspace validation: the path must be absolute, exist, and be a directory. It is
  resolved (symlinks followed) first, and then refused if it is the filesystem root, the
  home directory, or any parent of the home directory. There is **no default**;
  the user must name the workspace. The resolved path becomes the `Workspace` root.
- Validation failures raise `ConfigError`, whose message names the offending environment
  variable and does not echo unrelated input.
- Filesystem limits are not configurable through the environment. `FilesystemLimits` is a
  frozen dataclass with documented defaults.

## Threat model

**Assets.** The user's files, accounts, and machine; whatever is on the screen.

**Trusted.** The human at the Mac; the Claude client's process and its approval UI; this
package's code; the user's macOS account. **Untrusted.** Everything Claude reads through
these tools (file names and contents, command output, window titles, screen content) and,
through it, the model's requests: a web page or file can try to steer Claude (prompt
injection). The model is treated as able to request anything its tools allow.

| Threat | Defence | Residual risk |
| --- | --- | --- |
| Injected text makes Claude change, run, or type something harmful | Every consequential call needs a human's approval showing exactly what will happen; outputs are labelled untrusted and control characters escaped | A human who approves without reading. Approval is only as good as the attention behind it |
| Claude approves its own action | Approval goes to a human-facing dialog, never back to the model; input is refused while any approval dialog is open, and to Claude's, terminals', and editors' windows | A client that auto-answers elicitation. Claude Code headless cancels (verified); other clients unverified |
| Escaping the workspace with file tools | Pinned `openat`/`O_NOFOLLOW` traversal, link refusal, `F_GETPATH` real-path checks (fail closed), hard-link refusal, policy on both ends of a move, `RENAME_EXCL` moves | The hard-link race against a concurrent attacker ([Known limitations](#known-limitations)) |
| Rewriting its own permissions or log | Config file, its directory, and the audit log must be outside the workspace and are protected locations, compared case-folded and NFD-normalized; workspace may not contain Claude's settings; no tool runs commands on the Mac | A GUI action in an allowed application can edit them, as the user could |
| Rewriting its own code (the workspace contains the checkout, the virtual environment, or a directory on the import path) | `trusted.TrustedPaths`, refreshed before every check: the package directory, every loaded module's location (including later imports), every `sys.path` entry (including later ones), every directory a `.pth` file names, editable-finder mappings, the user site directories, the Python prefixes and interpreter directory, the config, audit log, and Claude's settings, all as real paths; `Workspace` refuses to create, change, or move anything at or below them (lexically and on the real path of what it opened) and to move a directory containing one; the server refuses to start where it would import from the current directory | A location only future code would import from; a confusable but different path that the user approves; another program, or Claude Code's own tools |
| Approving something other than what runs | The prompt shows every value in full and exactly, or the call is refused as too large; the call runs from the canonical arguments that were shown, and a deferred answer is bound to their digest by a single-use nonce | A client that cuts a long prompt it was sent (unverified for Claude Code and Claude Desktop); Unicode confusables and canonically equivalent spellings (`é` and `e` + U+0301) look alike |
| Running arbitrary code | General command execution on the Mac is disabled and cannot be turned on; commands run only in a Docker container, each approved; any `EXECUTE` tool needs a fresh approval per call; file tools cannot write to LaunchAgents, LaunchDaemons, login items, or Folder Action scripts | A file the user later runs; GUI input to an allowed application that can itself run commands; a Docker or kernel escape |
| GUI input launching programs (Spotlight, Finder, the Dock, Terminal) | Those apps refused by bundle identifier; Cmd+Space and other system shortcuts refused; `launch_app` opens only listed, Apple-signed apps in `/Applications` or `/System/Applications` | Any allowed application that can itself run commands |
| Privilege escalation | Server refuses terminal and input when running as root; no `sudo`-like program can be listed; no input to windows of root or other users' processes | None known within this design |
| Background or leftover processes | The server starts only its banner helper (which exits with it), approved `launch_app` apps, and Docker; the kept terminal module kills its process group and recorded descendants | None within this design |
| Secrets leaking into logs | The audit log never stores file contents, search patterns, typed text, output, or screenshots; credential-looking command arguments are redacted; the child gets an allowlisted environment | A secret in a command argument that the name rule does not recognise is recorded |
| The two clients acting at once | Input lock shared by all server processes (`flock`); one command at a time per process; append lock on the audit log | Two sandbox commands from the two clients can run at the same time |

## Dependencies

| Dependency          | Why                                                          |
| ------------------- | ------------------------------------------------------------ |
| `mcp` (>=2.3, <3; locked 2.3.0) | Official MCP Python SDK: server, stdio transport, test client |
| `pydantic` (>=2.12) | Config validation and tool output models (also used by `mcp`) |
| `pyobjc-framework-Quartz`, `-ApplicationServices`, `-Cocoa`, `-Security` (>=12, <14) | Windows, screenshots, and events; Accessibility; AppKit (apps, the banner); code signatures. Imported only when the screen or input tools are enabled |
| `pytest` (dev)      | Test runner; async tests use anyio's bundled pytest plugin   |
| `ruff` (dev)        | Lint and formatting                                          |
| `mypy` (dev)        | Strict static type checking                                  |

There is no model-provider SDK and no network client: the package never calls a model API.
The filesystem tools use only the standard library (`os`, `stat`, `re`, `fcntl`, and `ctypes`
for `renameatx_np`), as do the document reader and writer (`zipfile`, `xml.etree`). The approval alert uses `ctypes` into CoreFoundation, and the terminal
uses `ctypes` into `libproc`, so neither needs PyObjC. Python 3.13 is required (installed on
the development Mac with `uv`). The build backend is `hatchling`. The version is defined
once, in `universal_ai_tools.__version__`: hatchling reads it for the package metadata, and the
CLI, the server's `serverInfo`, `get_platform_info`, and the plugin manifest (checked by
`test_plugin.py`) use it.

**Locked versions.** The ranges above are what the package accepts; what is installed is
`uv.lock`, which pins every package, hatchling included (dependency group `build`), with
file hashes. `requirements/runtime.txt` and `requirements/ci.txt` are `uv export`s of it, and
`test_install_lock.py` fails if either no longer matches the lock (it parses `uv.lock` with
`tomllib`, so CI needs no uv). `install` runs `pip install --require-hashes --no-deps -r
requirements/runtime.txt` and then `pip install --force-reinstall --no-deps
--no-build-isolation --no-index <checkout>`, so pip resolves and downloads nothing beyond
the lock, then compares each installed distribution's metadata with the lock
(`clients.dependency_differences`): a locked package must be at its version, or be absent
only if its line has an environment marker; anything unlisted is reported. A dependency
already at its version is not reinstalled, so an update replaces a running server's compiled
files only when the lock changes them.

## Testing strategy

- **Unit.** Tool functions and `load_config` are called directly.
  `tests/test_filesystem.py` builds synthetic workspaces under pytest's `tmp_path` and
  covers:
  - normal, empty, and missing cases
  - absolute and `..` paths
  - symlinks (macOS needs no privilege for them, so every symlink test runs)
  - binary, invalid UTF-8, and oversized files
  - every truncation reason
  - permission errors, simulated by wrapping `_open_file` and `_scan_entries`, plus real
    permission bits on POSIX
  - for `write_file`: exact bytes on disk (Unicode, `\n`/`\r\n`/`\r`, no added BOM), UTF-8
    byte counts, the 1 MiB boundary in ASCII and multibyte text, refusal of every kind of
    existing target, cleanup after write, flush, and interrupt failures, cleanup that refuses
    to remove a replacement file, and excluded locations
  - an unreadable real path (`F_GETPATH` made to fail) and a real path longer than 1,024 bytes
    both refused
- **Policy.** `tests/test_policy.py` runs each rule on a real filesystem through every tool:
  - every sensitive name and every allowed exception, through `read_file`, `search_files`,
    `write_file`, and `list_files`
  - `.git`, `.hg`, and `.svn` as directories and as files, nested, in other letter cases, and with
    trailing characters
  - sensitive directories, excluded directories, and hard links
  - symlinks to files, directories, and metadata
  - **real races:** wrappers around `_open_child`, `_open_file`, `_scan_entries`, and
    `_create_new_file` change the disk at the moment between a check and its use, swapping a
    file or a parent directory for a symlink, hard link, or other file
  - the response limit at and just beyond the exact boundary, and in bytes rather than characters
  - no leaked descriptors (counted through `/dev/fd`), on success or refusal
  - escaping and labels, and that APFS refuses undecodable file names
- **No child processes.** `tests/test_no_subprocess.py` records process creation with Python audit
  hooks while every tool is called, in-process and in a real server process whose hook is
  installed before anything else is imported. Each recorder has a control showing it does fire.
  Audit hooks see Python's own process APIs, and a test also parses this package's source and
  refuses any such API, except in the modules allowed to start processes (`terminal.py`,
  `clients.py`, `desktop/launch.py`, `desktop/banner.py`, `sandbox.py`), each imported only when
  its capability is on. Native code inside a dependency, or a direct OS call through `ctypes`,
  would be seen by neither, so this is evidence for the calls that ran and not a guarantee.
- **Races against a second process.** `tests/test_races.py` starts a real process. Deterministic
  tests have it act while a call holds a directory or file. Concurrent tests run
  `tests/race_attacker.py` in a loop while the tools run, replacing a parent directory with a
  link, or a file with a symlink, a hard link, or another file. It also swaps names
  atomically with macOS's `renameatx_np(RENAME_SWAP)`. Each run that can has a control: a naive
  check-then-open reader, with its gap deliberately widened, in the same loop. If the control
  never reads the outside file, the run does not pass. A control shows that the attacker changes
  the disk between a check and a use, not that it reached every window in the hardened code.
- **MCP surface snapshot.** `tests/test_mcp_surface.py` compares everything a client can
  observe with `tests/snapshots/mcp_surface.json`, recorded from the server before the tool
  registry existed: server identity, instructions, every field of `tools/list`, and the
  results of a fixed sequence of calls (successes, refusals, schema violations, SDK
  coercions, ignored properties), for the default configuration, with write tools, and with
  lowered limits. A deliberate change to the surface needs a new recording
  (`python tests/test_mcp_surface.py --update`), reviewed with the change.
- **Tool registry.** `tests/test_registry.py` covers the exact tool set for each
  configuration, risks and annotations, `ToolSpec` invariants, unknown names, unexpected
  properties, invalid types and values the SDK would coerce (without reaching the
  filesystem), bounds, error messages that never echo values, dispatch to only the named
  handler, the filesystem refusals and link refusals through the registry, that the server
  registers exactly the registry and routes every call through `invoke`, and that `tools.py`
  uses no filesystem or dynamic-code APIs.
- **In-process protocol.** `mcp.Client(create_server(config))` runs the real MCP handshake,
  `tools/list`, and `tools/call` without a subprocess, including refusals and schema
  violations. The tool list and server instructions are checked for unset, empty,
  `false`, and `true` values of the write-tools setting, and calling `write_file` on a
  default server is shown to fail without creating anything. `run_command` is shown to be absent
  with write tools on and off.
- **End-to-end stdio.** `mcp.Client(StdioServerParameters(...))` spawns
  `python -m universal_ai_tools.server` over real pipes with the default configuration (four
  tools, `write_file` refused) and with write tools enabled (five tools, a file created and an
  overwrite refused). A real process started with a removed setting exits with status `2`.
- **Configuration.** `tests/test_config.py` covers the write-tools switch (the default, accepted
  spellings of `true` and `false`, empty values, a range of rejected values, and that the rejected
  value is not echoed) and the removed settings: every value refused, blank ignored, and the value
  never echoed.
- **Config file.** `tests/test_settings.py`: defaults enable nothing but reading, every
  section is read, unknown keys and wrong types are errors, no "never ask" policy exists, the
  config file, its directory, and the audit log may not be inside the workspace, the workspace
  may not be a Claude settings folder, mixing the file with variables is refused, rendering
  round-trips, and the former API-agent variables are refused without echoing their values.
- **Gate and approval.** `tests/test_gate.py`, over both MCP protocol generations with the SDK
  client: an approved write runs, and deny, decline, cancel, a wrong value, an extra field, and
  empty content all refuse; read-only tools never ask; the Mac dialog when the client cannot
  ask (yes, no, dismissed); `desktop_dialog` and `client` channels never substitute for each
  other; no channel fails closed; silence is no; `once_per_session` asks once, expires, and a
  denial grants nothing; a deferred answer for different arguments, a replay, and a forged
  nonce approve nothing; the audit log never holds content, and a call that cannot be audited
  does not run; environment mode is unchanged.
- **File changes.** `tests/test_file_actions.py`: exact-count edits, CRLF handling, atomic
  replacement with no leftovers, every refusal (sensitive, metadata, excluded, `..`, binary,
  oversized), hard links, and symlinks; directory creation; moves that never overwrite, never
  move into themselves or out through a directory symlink, and leave the tree unchanged when
  refused; a rename that only changes case.
- **Terminal.** `tests/test_terminal.py`: resolution to absolute paths, a symlinked program
  keeping its listed name, shells, launchers, and admin tools refused by name, by path, and
  through a symlink, `#!` scripts whose interpreter is a shell or launcher refused (and one run
  by an interpreter accepted), files that are neither program nor script refused, programs and
  PATH entries inside the workspace refused, the schema offering only configured programs, exit
  codes and output, no shell interpretation, the working directory confined, the environment
  filtered, output caps, escaping, NUL arguments refused, a child process killed on timeout, on
  normal exit, and on cancellation, a descendant that calls `setsid` still stopped, one command
  at a time, and the approval text.
- **macOS specifics.** `tests/test_macos.py`: only the alert's "Allow" response approves;
  `DialogHandle` closing before opening, closing once, and never after release, including from
  two threads; protected paths equal under case and Unicode normalization; a reused process id
  (same id, other start time) is never killed; `libproc` children and start times are read.
  `tests/test_banner_ax.py`: the banner host's pipe protocol with a stand-in helper, a helper
  that cannot start, only the exact `hotkey` line counts, the hotkey named the same everywhere,
  and the Accessibility role vocabulary.
- **Screen and input.** `tests/test_desktop.py`, against a fake desktop: PNG encoding, capture
  scaling and coordinate mapping, escaped titles, every protected window refused for every
  input tool, `allowed_processes`, no input while an approval dialog is open or another
  process holds the input lock, clicks only on the named window under the point, stale and
  unknown screenshots refused, typing stopped when the focus moves, refused keys and
  shortcuts, typed text shown for approval but never audited, protected apps by bundle
  identifier (Claude, Codex, terminals, VS Code, JetBrains, Finder, UserNotificationCenter) and
  non-normal windows refused. One test reads real facts from the Mac backend (screen bounds,
  cursor, the input lock, and, when Screen Recording is allowed, a 16x10 capture); nothing is
  clicked or typed by the suite.
- **File-mode server.** `tests/test_file_mode_server.py`: each capability adds exactly its tools,
  annotations match risks, instructions put Claude in charge, screenshots arrive as MCP image
  content, input runs only after approval, and a search-then-write task over real stdio
  subprocesses on both protocol generations, approved and denied.
- **Processes.** `tests/test_no_subprocess.py` keeps the audit-hook and source-scan evidence:
  every module except the allowed five is scanned for process APIs; in file mode no process
  starts, even with the terminal forced on in code (no `run_command` exists then either); and
  `terminal.py`, `clients.py`, `cli.py`, `desktop/launch.py`, and `desktop/banner.py` are not
  imported by a server that does not need them.
- **Client registration.** `tests/test_clients.py`: the Claude Desktop merge keeps every other
  setting, backs up, is idempotent, replaces a stale entry, never overwrites invalid JSON or a
  file changed since planning, and finds it in `~/Library/Application Support/Claude`; Claude
  Code's settings are read and never written; `setup --dry-run` changes nothing; `setup --yes` and `config
  enable` write a valid config with a backup.
- **Mutation check.** `tests/mutation_check.py` (optionally limited to named source files)
  removes one safeguard at a time from a scratch copy and reports how each mutant ended: killed by an assertion, by an expected exception that
  did not occur, or by an unexpected exception; timed out; survived; or could not be tested. A
  timeout is not a kill and fails the run, as do survivors and untested mutants. It is run by
  hand and covers only the safeguards it lists, so a clean run says nothing about code with no
  entry.
- **Skips.** A security test that cannot run on the platform it covers calls
  `support.security_skip`: a skip with `SECURITY COVERAGE MISSING` in the reason, or a failure when
  `UNIVERSAL_AI_TOOLS_STRICT_SECURITY_TESTS=1`, which CI sets.
- **Import hygiene.** A fresh import must not construct or run the server, change logging
  handlers, or write to stdout.
- **Type checks.** `mypy --strict` on macOS, over `src` and `tests`. PyObjC has no type
  information, so its modules are typed as `Any`.

## Verification status

Passing tests show what happened on the system below, for the cases written. They are not
a proof, and this section keeps the different kinds of evidence apart.

**Where it has run**

| Environment | Filesystem | State |
| ----------- | ---------- | ----- |
| macOS 26.6, Apple Silicon, Python 3.13.18 | APFS (case-insensitive) | Run 2026-12-26: 3,007 tests pass, 2 skipped (Docker is not running; the case-sensitive-volume rename), both in the development environment and against a non-editable install from `requirements/ci.txt` |
| macOS on Intel, older macOS versions | | Not run |
| Case-sensitive APFS, HFS+, external or network volumes, iCloud placeholders | | Not tested |
| GitHub Actions (`macos-latest`) | | Passed on every push from 2026-12-04 to 2026-12-17 (lint, types, tests; not the mutation check). Not yet run with the locked install (0.2.0.dev0) |
| Linux, Windows | | Not supported (Windows support was removed on 2026-11-27) |

**Mutation check** (`tests/mutation_check.py`, each mutant removes one safeguard and must make a
test fail). Latest full run (2026-12-26): 556 of 556 killed. Two earlier runs that day each
left one survivor, "a reused process id is killed": under the load of a full run the test
looked before SIGKILL had been delivered. The test now waits for the kill, and the mutant is
killed even with the CPU busy. Run 2026-12-17: 538 of 538 killed. Stage 1 (the core): 253 of 256 killed at first; the two real gaps it found were
fixed (a test that passed by coincidence while a symlink was moved, and a test that killed the
test runner instead of failing), and a redundant check in `launch.py` was removed. One mutant
depends on timing and may survive a run, though the latest killed it: "concurrent attacker
reaches a walk that follows links". It removes
`O_NOFOLLOW`, the identity check, and the real-path checks together, and on macOS the race test
it relies on does not always observe an escape in its time budget: the test stops about two seconds
after its deliberately widened control leaks, and the window between the remaining `lstat`
check and the open is microseconds. The same weaknesses are caught deterministically by the
killed mutants "directory walk follows symlinks and skips the identity check" and "directory
link is not inspected". Desktop files (`desktop/tools.py`, `grants.py`, `launch.py`, `stop.py`,
`banner.py`): 61 of 61 killed. The Accessibility client (`ax.py`) and the backend (`macos.py`)
have no mutants: they need a real desktop and were checked live. Documents and checks
(`documents.py`, `document_writer.py`, `verification.py`, and the server's instruction to
check): 37 of 37 killed (2026-12-10).

**How each kind of claim is supported**

| Claim | Evidence |
| ----- | -------- |
| Name, metadata, hard-link, and link rules across all tools, with no concurrent change | Tested on real files on APFS, including real symlinks |
| A swap of a pinned directory does not redirect a read, listing, or write | Tested from a second process on APFS |
| No outside content under concurrent parent-directory and file-symlink swaps | Not seen under load, with a control, on APFS (symlink and atomic `RENAME_SWAP`). Not a proof |
| No outside content under concurrent hard-link swaps | Not seen on APFS under load. Not a proof; reproduced on Linux earlier |
| Refusal when the real path cannot be read | Tested: `F_GETPATH` made to fail, and a real path over 1,024 bytes |
| Moves never overwrite; case-only renames | Tested on APFS through `renameatx_np(RENAME_EXCL)` |
| Protected locations under another case or Unicode spelling | Tested through `Workspace` and the guard (`~/.CLAUDE`, `.ZSHRC`, `GATE.PY`, composed and decomposed accents) |
| No child process outside the allowed modules | Audit hooks and a source scan. Does not cover native code in dependencies |
| Command execution on the Mac cannot be turned on | `test_fail_closed.py`, `test_file_mode_server.py`, `test_no_subprocess.py` |
| The kept terminal module | Tested on macOS outside the server, including a `setsid` descendant stopped and a reused process id spared |
| Approval over both MCP protocol generations | Tested in process with the MCP SDK's client, and over real stdio subprocesses |
| Approval with Claude Code | Earlier (Windows): Claude Code 2.1.319 headless cancels the question and the write is refused. **Live on the Mac, 2026-12-17** (Claude Code 2.1.351): approved calls ran, and an answer after the time limit was refused. Pressing Deny has not been observed |
| Approval with Claude Desktop | **Not tested** |
| Mac approval alert | **Live:** shown and withdrawn after 3 s, counting as dismissed. The button mapping is tested as a pure function. On 2026-11-29 both buttons were pressed through Accessibility, and a person clicked Allow |
| Claude Code end to end | **Live on the Mac:** a read-only task typed into headless Claude Code 2.1.332 was planned by Claude and carried out through `list_files` and `search_files`, with no API key; the audit log recorded each call (MCP 2026-07-28, elicitation declared) |
| Claude Desktop end to end | **Not tested.** `setup --dry-run` found its config in `~/Library/Application Support/Claude` |
| Setup and doctor | `doctor` run on the Mac with a scratch config: 0 failures, live MCP handshake. Installed and registered with Claude Code on the Mac since 2026-11-29. On 2026-12-17 the README's install steps, run in an empty home folder, gave the same package files but newer dependency versions, because `uv.lock` was not used then; since 0.2.0.dev0 `install` uses it (see [Dependencies](#dependencies)) |
| Screen capture and window list | **Live:** real windows listed with titles; a screenshot of the whole display in true colour, scaled from 1,470 points |
| Mouse and keyboard input | **Live, in TextEdit, through the safety layer:** `launch_app` (Apple signature verified), Cmd+N, 86 characters typed and read back exactly, a click aimed from a screenshot and typing after it, and input to the Codex window refused. The automated suite sends no real input |
| Controls by name | **Live, in TextEdit:** 39 controls listed with names and actions, the text area read, `set_element_value` replacing the text and read back; toggles recognised |
| Banner and stop hotkey | **Live:** the banner shown at the top centre above other windows; a physical Control+Option+Esc stopped input and ended a grant (2026-11-29) |
| `launch_app` trust rules | Tested with fake bundles (outside the trusted folders, unsigned, another identifier, a symlink) and live with TextEdit, Calculator, Terminal (refused), and Docker on the Desktop (refused) |
| Sandbox | Tested with the suite; the live Docker test skipped because the Docker engine was not running |
| Office files from `create_document` | Tested: valid packages that `read_document` reads back; macOS `textutil` reads the `.docx`; Quick Look thumbnails (`qlmanage`, no app opened) rendered all three formats. **Live 2026-12-17:** the `.docx` opened in TextEdit. **Not opened in Office or iWork apps** |
| Multi-step workflows | **Simulated** in the suite (`test_workflows.py`): a fixed script stands in for Claude Code, page text for WebFetch and Claude in Chrome, and a test-run subprocess for Claude Code's Bash. The tools run for real, through the MCP server, with a stand-in approval dialog. **Live 2026-12-17:** research to document, web page to spreadsheet (WebFetch, not a browser), file changes, and a TextEdit task, by following the skills without the plugin installed |

**Races not tested:** mount or unmount during a call, a filesystem that changes underneath the
server without normal rename semantics (network shares), and several attackers at once. A
process with the same user's rights can always change files by other means, such as editing a
file before the server reads it.

The documented limits on secrets, prompt injection, mounts, and cloud placeholders are in
[Known limitations](#known-limitations).
