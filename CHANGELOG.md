# Changelog

All notable changes to Universal AI Tools. Versions follow [PEP 440](https://peps.python.org/pep-0440/);
the version comes from `src/universal_ai_tools/__init__.py` alone. Nothing here has been
published as a release yet.

## 0.2.0.dev0 (unreleased, in development)

Release stabilization (Milestone 1). Upgrading from 0.1.0: run `universal-ai-tools install`,
then reconnect the server (`/mcp` in Claude Code). Nothing needs registering again, and the
config file is unchanged.

### Reproducible installs

- `uv.lock` is now the only source of dependency versions, and it pins the build backend
  (hatchling, in the `build` dependency group). `install` and CI install from exports of it
  (`requirements/runtime.txt`, `requirements/ci.txt`) with `--require-hashes --no-deps`, and
  build the package offline with the locked hatchling. Before, each install took the newest
  versions `pyproject.toml` allowed.
- `install` compares every installed version with the lock and fails on a difference;
  `doctor` warns about one. A runtime installed by 0.1.0 had three packages newer or older
  than the lock (httpcore2, httpx2, opentelemetry-api); `install` sets them to the lock.
- `install` no longer tells you to run `setup --clients code` afterwards.

### Approvals and the audit log

- A file change that can only be refused (outside the workspace, `..`, a protected or
  credential-looking path, an existing file, a missing parent or file) is refused before
  the approval question, not after it. The change is still checked again when it runs.
- Every `refused` record, and every record of a call that needed approval, has a `reason`:
  `approved`, `denied`, `timed_out`, `late_response`, `cancelled`, `emergency_stop`,
  `invalid_operation`, `unknown_approval`, `invalid_answer`, `unavailable`, `too_large`.
- Questions asked through Claude Code's dialog have an `approval_id` from
  `approval_requested` to the record that ends them. An unanswered question now ends with an
  `approval_ended` record (`timed_out`, or `cancelled` when the server stops). A late answer
  is refused as `late_response`, distinct from an answer to no open question
  (`unknown_approval`).
- Existing fields and events are unchanged; consumers that ignore unknown fields keep working.

### Documents

- `create_document` refuses a whole number beyond 9007199254740991 (2^53 - 1) in a sheet: a
  JavaScript client such as Claude Code may already have changed its last digits, and the
  server cannot tell. Send such numbers as text. Before, it was written as if exact.

### Diagnostics

- `doctor` reads the guard's hook matchers as Claude Code does. A guard narrowed to leave
  out Bash is a warning that says Bash is not checked before it runs, not a failure, and it
  is never told to run `setup`. A guard that leaves out a file-changing tool, misses an
  event, or runs another command is a failure. `guard test` reports the same.

### Documentation

- README: locked installs, upgrading, updating a dependency, what this server controls
  (and what it does not, such as Claude Code's Bash), a narrowed guard, the audit reasons,
  troubleshooting, known limitations. New: this changelog and SECURITY.md.
- The emergency-stop wording now says that one press stops input in every session.

## 0.1.0

The first version, developed through Milestone 7 (macOS). Never published as a release.
