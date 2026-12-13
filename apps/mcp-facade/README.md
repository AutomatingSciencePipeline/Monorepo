# GLADOS MCP Facade

A local [MCP](https://modelcontextprotocol.io) server that lets an AI agent (for example Claude Code) read your GLADOS experiments on your behalf. It implements the facade described in the [Agentic Implementation Plan](../../docs/docs/infrastructure/agentic_plan.md).

The facade runs on your machine, holds your GitHub token, and is the only thing that talks to GLADOS. The agent can only call the tools listed below and only sees the fields they return.

```
Agent ──MCP over stdio──> facade ──HTTPS + token──> GLADOS /api/cli/*
      <── allowlisted fields or a fixed error code ──
```

## Tools

| Tool | Argument | Returns |
|---|---|---|
| `list_experiments` | `title`: exact experiment name, or `"*"` for all | `id, name, status, started_on, current_permutation, total_permutations` per experiment |
| `get_experiment_status` | `exp_id`: 24-character hex id | `status, current_permutation, total_permutations` |
| `fetch_results` | `exp_id` | Saves the results CSV as `results.csv`; returns `exp_id, artifact, bytes` |
| `fetch_logs` | `exp_id` | Saves the experiment log as `logs.txt`; returns `exp_id, artifact, bytes` |
| `fetch_zip` | `exp_id` | Saves the ZIP of trial outputs as `project.zip`; returns `exp_id, artifact, bytes` |

Downloads are available to the owner and users explicitly listed on the experiment. Each fetch saves the original bytes under `~/.glados/handoff/<exp_id>/`. The agent receives only the experiment ID, artifact kind (`results`, `logs`, or `zip`), byte count and `ok`. A completed download replaces the previous copy; a failed download preserves it.

Files up to and including **50 MB** download immediately by default. For larger files the MCP client displays the file size and asks for approval. For example, “This is a large file (73.5 MB). Would you like to proceed with the download?” The prompt also identifies the experiment, artifact, and exact byte count. Choosing yes downloads the whole file. Declining or dismissing the prompt preserves any previous copy. Each large download needs its own approval.

Every completed tool call returns `"ok": true|false`. Download failures use the fixed codes `NOT_LOGGED_IN`, `AUTH_FAILED`, `NOT_FOUND`, `INVALID_ARGUMENT`, `DOWNLOAD_CANCELLED`, `CONFIRMATION_REQUIRED`, `UPSTREAM_ERROR`, or `UNAVAILABLE`. If the host cannot show the confirmation form, the tool returns `CONFIRMATION_REQUIRED` with instructions to retry in a client that supports an interactive prompt. Upstream error text is never passed through.

The three download tools also set the MCP `isError` flag to `true` on failure and `false` on success. Clients can read the same JSON payload from `structuredContent` or the text content block.

## Setup

Requires Python 3.12 (the `mcp` SDK needs 3.10+).

```bash
cd apps/mcp-facade
pipenv install            # or: python -m venv .venv && pip install "mcp>=2.3,<3"
pipenv run python -m glados_mcp login
```

`login` runs the GitHub device flow (the same OAuth app as the GLADOS CLI). Open the printed URL, enter the code, and the token is saved to `~/.glados/mcp_token`, readable only by you. `python -m glados_mcp logout` deletes it.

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
| `GLADOS_MCP_TOKEN_FILE` | `~/.glados/mcp_token` | Mainly for tests. |
| `GLADOS_MCP_HOME` | `~/.glados` | Absolute directory containing local facade data, including `handoff/`. |
| `GLADOS_MCP_DOWNLOAD_WARNING_MB` | `50` | Ask before downloading a file larger than this many decimal MB (1 MB = 1,000,000 bytes). Set it in the MCP host environment and restart the facade. The previous `GLADOS_MCP_MAX_DOWNLOAD_MB` setting is used as the warning threshold if the new setting is absent. |

## Security properties

These map to the invariants in the agentic plan, and each has tests in `tests/`.

- **Token confinement (S-3).** The token is attached only in `rest.py`. The facade checks metadata responses and streamed artifacts for an echoed token and rejects them with `UPSTREAM_ERROR`. For a failed download request it returns a code based on HTTP status and discards the upstream error body.
- **Bounded tool surface (S-4).** Only the tools above are registered. Each takes one validated string. File names and download routes are fixed by the facade.
- **Response allowlist (I-3, S-1).** Only listed scalar fields are returned. Unknown fields (including `tags`) are dropped, never invented.
- **Egress (S-6).** Requests go only to `GLADOS_BASE_URL` over verified TLS, with redirects and proxies disabled. `login` is a separate command that talks to GitHub, not part of the MCP server.
- **Errors (5.4, 5.5).** Every failure becomes a fixed code. Metadata reads retry transport failures at most twice. Each fetch round makes at most one download request. Clients using multi-round confirmation repeat the call after the prompt, and the facade checks access and file size again before saving an approved download.
- **No network listener.** stdio only, so nothing else on the network can pose as the agent (plan §7).

### Known limitation

The agent's shell runs as the same OS user as the facade. The MCP tools keep artifact contents out of their responses, but a shell with that user's filesystem permissions can read both the handoff files and the token directly. Until the facade runs under a separate OS user, add a deny rule to your Claude Code settings (use the configured directory if you changed `GLADOS_MCP_HOME`):

```json
{
  "permissions": {
    "deny": ["Read(~/.glados/**)"]
  }
}
```

This blocks Claude Code's file-read tool, but a shell command could still read the file, so it reduces the risk rather than removing it. Also note that experiment names are user-entered text and reach the agent as data.

The `mcp` SDK depends on `opentelemetry-api`. Without an OpenTelemetry SDK installed and configured, it does nothing (plan 5.8).

## Development

```bash
pipenv install --dev
bash coverage.sh                                              # tests + coverage
pylint --fail-on=E --fail-under=9.0 --recursive=y glados_mcp tests
```

`tests/test_stdio_e2e.py` launches the real server over stdio with an MCP client, against `tests/fake_glados.py`, a small local stand-in for the GLADOS routes. No dev container is needed.
