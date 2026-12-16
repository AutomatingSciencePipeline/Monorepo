# GLADOS MCP Facade

A local [MCP](https://modelcontextprotocol.io) server that lets an AI agent (for example Claude Code) work with your GLADOS experiments on your behalf: list them, read their status, cancel a running one, and submit and start a new one from files you prepared. It implements the facade described in the [Agentic Implementation Plan](../../docs/docs/infrastructure/agentic_plan.md).

The facade runs on your machine, holds your GitHub token, and is the only thing that talks to GLADOS. The agent can only call the tools listed below and only sees the fields they return.

```
Agent ──MCP over stdio──> facade ──HTTPS + token──> GLADOS
      <── allowlisted fields or a fixed error code ──
```

## Tools

| Tool | Argument | Returns |
|---|---|---|
| `list_experiments` | `title`: exact experiment name, or `"*"` for all | `id, name, status, started_on, current_permutation, total_permutations` per experiment |
| `get_experiment_status` | `exp_id`: 24-character hex id | `status, current_permutation, total_permutations` |
| `upload_bundle_file` | `bundle`: name of a folder in your outbox | `file_id, reused` |
| `submit_experiment` | `bundle`, and the `file_id` from `upload_bundle_file` | `exp_id` |
| `start_experiment` | `exp_id` | nothing besides `ok` |
| `cancel_experiment` | `exp_id` | `outcome` (`cancel_requested` or `already_cancelled`), `status` |

The first two are read-only. The other four change state on GLADOS. Each tool makes exactly one request to its GLADOS route. A state-changing tool first asks GLADOS whether it can record agent actions (`/api/cli/auditHealth`); if not, the tool is refused with `DEGRADED` and its route is never called.

Every result has `"ok": true|false`. On failure, `error` is one of the codes below. Upstream error text is never passed through.

| Code | Meaning |
|---|---|
| `NOT_LOGGED_IN` | No stored token. Run `python -m glados_mcp login` yourself. |
| `AUTH_FAILED` | GLADOS did not accept the token. |
| `INVALID_ARGUMENT` | An argument does not have the expected form. Nothing was sent. |
| `NOT_FOUND` | The experiment or file does not exist, or belongs to someone else. |
| `NOT_ALLOWED` | You can see the experiment (it is shared with you) but may not change it. |
| `NOT_CANCELLABLE` | Only a `RUNNING` experiment can be cancelled. |
| `BUNDLE_NOT_FOUND` | There is no folder with that name in the outbox. |
| `BUNDLE_INVALID` | The folder does not hold `experiment.yaml` plus exactly one other file, a file is empty, or GLADOS rejected the YAML. |
| `TOO_LARGE` | The executable is above 50 MB or `experiment.yaml` is above 1 MB. |
| `DEGRADED` | GLADOS cannot write its agent audit log, so changes are refused before anything is sent. Reading still works. Try again later. |
| `UNAVAILABLE` | GLADOS could not be reached, or the local audit log could not be written. |
| `UPSTREAM_ERROR` | Anything else. |

### Submitting an experiment

The agent cannot pick files on your disk. You put an experiment into the **outbox**, and the agent refers to it by folder name:

```
~/.glados/outbox/
└── addnums-sweep/          <- the bundle name: letters, digits, _ and -, at most 64 characters
    ├── experiment.yaml     <- the experiment settings, sent to GLADOS unchanged
    └── addNums.py          <- exactly one other file: what GLADOS should run
```

Then ask the agent to run the bundle. It calls three tools in order:

1. `upload_bundle_file("addnums-sweep")` uploads the executable.
2. `submit_experiment("addnums-sweep", file_id)` creates the experiment. It does not run yet.
3. `start_experiment(exp_id)` starts it. The agent asks you first and starts the experiment only if you say yes. Until then it stays in status `CREATED`.

Symbolic links inside the outbox are refused, and hidden files such as `.DS_Store` are ignored. `submit_experiment` and `start_experiment` are never retried automatically, because a repeated request would create or run the experiment a second time. If one of them answers `UNAVAILABLE`, the agent should check `list_experiments` or `get_experiment_status` before trying again.

### Local audit log

Every tool call appends one line to `~/.glados/audit.log`, readable only by you:

```json
{"datetime": "2026-12-03T15:04:05.123+00:00", "tool": "cancel_experiment", "mode": "manual", "approved_by": "user", "result": "ok", "error_code": null}
```

A tool that changes state writes a `started` line before it contacts GLADOS and an `ok` or `error` line after. If the `started` line cannot be written, the tool is refused with `UNAVAILABLE` and nothing is sent. A refusal because GLADOS's own audit log is down shows as an `error` line with `DEGRADED`. The log never contains arguments, file names, experiment ids, responses or the token.

## Setup

Requires Python 3.12 (the `mcp` SDK needs 3.10+).

```bash
cd apps/mcp-facade
pipenv install            # or: python -m venv .venv && pip install "mcp>=2.3,<3"
pipenv run python -m glados_mcp login
```

`login` runs the GitHub device flow (the same OAuth app as the GLADOS CLI). Open the printed URL, enter the code, and the token is saved to `~/.glados/mcp_token`, readable only by you. `python -m glados_mcp logout` deletes it.

`login` also creates `~/.glados/outbox/` and `~/.glados/handoff/` (with `released/` inside) and prints where they are. You do not have to set up any folder yourself.

Register it with Claude Code, then start a **new** session so the tools load:

```bash
# from apps/mcp-facade
claude mcp add glados -e PYTHONPATH="$(pwd)" -- "$(pipenv --py)" -m glados_mcp serve
```

`PYTHONPATH` lets the server start no matter which directory Claude Code launches it from. With a plain venv, use the venv's Python path instead of `$(pipenv --py)`.

### Configuration

| Variable | Default | Notes |
|---|---|---|
| `GLADOS_BASE_URL` | `https://glados.csse.rose-hulman.edu` | Must be `https`. Plain `http` is only allowed for `localhost`/`127.0.0.1`, for example a Tilt port-forward or `ssh -L 3000:localhost:3000 <dev-server>`. Production is only reachable on the Rose-Hulman network. |
| `GLADOS_MCP_HOME` | `~/.glados` | Where the token, the audit log, the outbox and the handoff folders live. Must be an absolute path. |
| `GLADOS_MCP_TOKEN_FILE` | `<home>/mcp_token` | Mainly for tests. |

## Security properties

These map to the invariants in the agentic plan, and each has tests in `tests/`.

- **Token confinement (S-3).** The token is attached only in `rest.py` and never appears in tool results or errors. If a GLADOS response ever contains the token, the call fails with `UPSTREAM_ERROR`.
- **Bounded tool surface (S-4).** Only the tools above are registered. Every argument is a string matched against a fixed pattern. There are no paths, URLs or endpoints in arguments: a bundle is a name resolved inside the outbox, and the one route with an id in its path accepts only a 24-character hex id there.
- **One call, unchanged payload (I-1, I-2).** Each tool makes one request to its route; a state-changing tool also makes the audit health check before it. Files are sent byte for byte as they are on disk.
- **Response allowlist (I-3, S-1).** Only listed scalar fields are returned. Unknown fields (including `tags`) are dropped, never invented.
- **Egress (S-6).** Requests go only to `GLADOS_BASE_URL` over verified TLS, with redirects and proxies disabled. `login` is a separate command that talks to GitHub, not part of the MCP server.
- **Errors (5.4, 5.5).** Every failure becomes a fixed code. A read is retried at most twice after a transport failure (I-1). A write is sent once, except that a cancel and an upload are retried once, because repeating them changes nothing. Submit and start are never retried. HTTP errors are not retried.
- **Logging (S-5).** Neither stderr nor the audit log receives arguments, request or response bodies, or the token.
- **Agent marker and remote audit (S-8).** Every state-changing request carries the fixed field `agent: "glados-mcp"`, so GLADOS writes it to its audit log before acting. Before that request, the facade asks `/api/cli/auditHealth`; anything other than an explicit healthy answer refuses the tool with `DEGRADED` (fail closed).
- **No network listener.** stdio only, so nothing else on the network can pose as the agent (plan §7).

### Known limitation

The agent's shell runs as the same OS user as the facade, so it could read `~/.glados/mcp_token` directly. Until the facade runs under a separate OS user, add a deny rule to your Claude Code settings:

```json
{
  "permissions": {
    "deny": ["Read(~/.glados/**)"]
  }
}
```

This blocks Claude Code's file-read tool, but a shell command could still read the file, so it reduces the risk rather than removing it. Also note that experiment names are user-entered text and reach the agent as data.

For the same reason the outbox is a guard against accidental uploads, not a hard boundary: a shell command running as you could create a bundle there. Review what is in the outbox before you ask the agent to submit it, and keep the approval prompt of your MCP host turned on for the state-changing tools.

The `mcp` SDK depends on `opentelemetry-api`. Without an OpenTelemetry SDK installed and configured, it does nothing (plan 5.8).

## Development

```bash
pipenv install --dev
bash coverage.sh                                              # tests + coverage
pylint --fail-on=E --fail-under=9.0 --recursive=y glados_mcp tests
```

`tests/test_stdio_e2e.py` launches the real server over stdio with an MCP client, against `tests/fake_glados.py`, a small local stand-in for the GLADOS routes. No dev container is needed.
