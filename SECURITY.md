# Security policy

Universal AI Tools lets Claude act on your Mac. Read [What this server controls](README.md#what-this-server-controls)
before relying on it: it controls its own MCP tools, not Claude Code's own Bash or other tools.

## Supported versions

Only the latest commit on `main` is supported. There is no published release yet; `0.2.0.dev0`
is in development.

| Version | Supported |
| --- | --- |
| `main` (0.2.0.dev0) | Yes |
| 0.1.0 and earlier commits | No: upgrade with `universal-ai-tools install` |

Supported platform: macOS 13 or later, with Python 3.13. Tested on macOS 26.6 on Apple
Silicon only.

## Reporting a vulnerability

Please report it privately, not in a public issue with details. GitHub's private
vulnerability reporting is **not yet enabled** for this repository (checked 2026-12-26); it is
to be turned on before the first release, and then reports go through Security ▸ Report a
vulnerability. Until then, open an issue that says only that you have a security report and
asks for a private channel, with no details. Include in the report itself what you did,
what happened, what you expected, and the version (`universal-ai-tools --version`). Do not
include real credentials, private files, or audit logs from a machine you care about.

There is no bug bounty, and no response time is promised; reports are read and answered as
soon as possible.

## What counts as a vulnerability

Anything that lets a tool call do more than its approval showed, or happen without one:

- a file tool reading or changing anything outside the authorized workspace, or a protected
  location (the server's own code, Claude's settings, credential folders, repository
  metadata), by any path spelling, link, or race;
- a call running without the approval its policy requires, or with arguments other than the
  ones shown, or an answer approving a call it was not for (late, replayed, or forged);
- input reaching a window other than the one approved, or continuing after the emergency
  stop;
- the audit log missing a call, or holding file contents, typed text, or secrets it should
  not;
- `install` installing a package version or file other than the ones `uv.lock` names.

## Known limits, not vulnerabilities

These are documented and by design; see [Known limitations](README.md#known-limitations) and
[docs/architecture.md](docs/architecture.md):

- Claude Code's own Bash, and its other tools, do not go through this server. The guard hook
  adds checks only for the tools its matcher covers, and it does not confine a command you
  approve.
- The audit log is a record for you, not a tamper-proof one.
- A process that changes the workspace while a file is being read might get around the
  hard-link checks.
- A project's own Claude Code settings can switch hooks off unless an administrator sets
  `allowManagedHooksOnly`.
