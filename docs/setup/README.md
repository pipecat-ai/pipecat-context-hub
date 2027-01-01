# Client Setup Guides

Pipecat Context Hub is a local-first MCP server that provides fresh Pipecat documentation and code examples to your AI-powered IDE. By default it communicates over **stdio** — your client spawns the server process and talks to it via stdin/stdout. To share one server between clients, see [Serving over HTTP](../cli.md#serving-over-http).

## Supported Clients

| Client | Config File | Guide |
|--------|-------------|-------|
| [Claude Code](claude-code.md) | `~/.claude.json` (default user scope); `.mcp.json` (project scope) | [Setup guide](claude-code.md) |
| Codex | Managed by `codex mcp` | [Install command](#install-command-and-scopes) |
| [Cursor](cursor.md) | `.cursor/mcp.json` | [Setup guide](cursor.md) |
| [VS Code](vscode.md) | `.vscode/mcp.json` | [Setup guide](vscode.md) |
| [Zed](zed.md) | `~/.config/zed/settings.json` | [Setup guide](zed.md) |

## Installation

Install [uv](https://docs.astral.sh/uv/getting-started/installation/), then choose
one installation route.

### With the Pipecat CLI

```bash
uv tool install "pipecat-ai[cli]" --with pipecat-ai-context-hub
pipecat context-hub install
```

This registers detected CLI clients and builds the index. Restart your agent
afterwards. See [the CLI bridge](../cli.md#inside-the-pipecat-cli) for command
aliases and MCP launch details.

### Standalone

For a persistent installation:

```bash
uv tool install pipecat-ai-context-hub
pipecat-context-hub install
```

Or use `uvx pipecat-ai-context-hub` to fetch and run the package on demand,
as in the manual quick start below. The first index build downloads sources and
local models; allow a few minutes. The index lives at `~/.pipecat-context-hub/`
unless [configured otherwise](../configuration.md).

## Quick Start

The populated local index uses descriptor-relative, no-reparse filesystem
operations and is supported on POSIX systems. Windows installations can run
help and package checks, but refresh, serve, reset, and semantic queries fail
closed rather than opening an unsafe index.

Install [`uv`](https://docs.astral.sh/uv/), then follow three steps (the same for every client):

1. **Build** the local index
2. **Add** the MCP server config to your client (see the client-specific guide)
3. **Verify** the server responds

```bash
# 1. Build the local index — first run downloads the package, models, and
#    sources (a few minutes)
uvx pipecat-ai-context-hub refresh

# 2. Add config — see the client-specific guide

# 3. Verify the stdio MCP handshake (the server must return an initialize response)
printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"setup-check","version":"0.1.0"}}}' \
  | uvx pipecat-ai-context-hub serve
```

> **Naming:** the PyPI package is `pipecat-ai-context-hub` (official pipecat packages are `pipecat-ai*`); the command and MCP server name are `pipecat-context-hub`. Both spellings of the command resolve once installed.

The optional [skills-only Pipecat plugin](../../plugins/pipecat-context-hub/README.md)
provides Setup, Explore, Build and Deploy workflows through native CLI execution.
It has no bundled MCP connection. See its README for prerequisites, setup and
qualification limits, and the [evaluation report](../evaluations/pipecat-context-hub-plugin.md)
for dated evidence.

## How It Works

The MCP server runs as a subprocess of your IDE. When your AI assistant needs Pipecat context, it calls MCP tools exposed by the server. The server queries its local index (populated by `uvx pipecat-ai-context-hub refresh`) and returns relevant documentation and code snippets.

```
IDE/Agent  ←stdio→  pipecat-context-hub serve  ←→  Local index (~/.pipecat-context-hub/)
```

By default, all data is served from the local index, and tool calls make no network requests. If you [keep the index in Postgres](../configuration.md#keeping-the-index-in-postgres), they connect to that database, which can be on another machine.

## Install Command and Scopes

`install` does this for you where the client ships a CLI:

```bash
pipecat-context-hub install                     # every detected client, then refresh
pipecat-context-hub install --client codex      # just one
pipecat-context-hub install --print-config      # show the config, change nothing
```

Claude Code and Codex are registered through their own CLI, so they own the edit
to their config file. Cursor, VS Code, and Zed are configured by hand, so
`install` prints the exact JSON and where it goes rather than writing to a file
it does not own. MCP servers are read at session start — restart your agent
afterwards.

A fresh Claude Code registration is made at Claude's `user` scope, so it applies
in every directory rather than only the one `install` ran in. Nothing about the
hub is per-project: one index serves the machine, and the registered command is
an absolute path to a global install. An entry that already exists is repaired
at whatever scope it currently holds, so a deliberate `local` or `project`
registration stays where it is. Codex has no scope concept — its single config
is already machine-wide.

## Manual Configuration Example

**Example** (an equivalent manual config — `~/.claude.json` for
the `user`-scope default above, or `.mcp.json` for the deliberate project-scope
choice):

```json
{
  "mcpServers": {
    "pipecat-context-hub": {
      "command": "uvx",
      "args": ["pipecat-ai-context-hub", "serve"],
      "env": {}
    }
  }
}
```

Config templates for all clients are in [`config/clients/`](../../config/clients/).

## Tell Your Agent to Use the Tools (Recommended)

Add this to your project's `CLAUDE.md` (or `~/.claude/CLAUDE.md` globally) so
your coding agent prefers the MCP tools for Pipecat questions:

```markdown
## MCP Tools

When pipecat-context-hub MCP is available, always prefer its tools
(`search_docs`, `search_api`, `search_examples`, `get_example`, `get_doc`,
`get_code_snippet`, `check_deprecation`) for Pipecat framework questions.
Do not read `.venv` or source files directly.

If the MCP server isn't wired up but the package is installed, the same
tools are CLI subcommands — shell out instead of reading source, e.g.
`uv run pipecat-context-hub check-deprecation PipelineTask` or
`uv run pipecat-context-hub search-docs "TTS + STT"`.

- "How do I ...?" → `search_docs`
- "Show me an example of ..." → `search_examples`, then `get_example`
- Class constructors, method signatures, frame types → `search_api`
- Specific code span or symbol → `get_code_snippet`
- Retrieve a specific doc page → `get_doc`
- Check if an import is deprecated or removed → `check_deprecation`

**Multi-concept queries:** Use ` + ` or ` & ` as delimiters
(e.g., `search_docs("TTS + STT")`). Each concept is searched independently
and results are interleaved.

When suggesting commands for Pipecat projects, always use `uv` as the
package manager:
- Install dependencies: `uv sync` (not `pip install`)
- Run scripts: `uv run python bot.py` (not `python bot.py`)
- Add packages: `uv add <package>` (not `pip install <package>`)
```

## Server Lifecycle

How `serve` exits when the client goes away, `uv tool install` vs `uvx`, and the idle
timeout: [MCP Client Configuration and Server Lifecycle](server-lifecycle.md).

## Refresh and Start the Server

Build the index before starting the server:

```bash
uvx pipecat-ai-context-hub refresh
uvx pipecat-ai-context-hub serve
```

MCP clients normally start `serve` themselves. It exits with code `2` if the
index is empty or cannot be opened. For full re-ingest or recovery with
`--force --reset-index`, see [troubleshooting](../troubleshooting.md).
