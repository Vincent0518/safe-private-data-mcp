# safe-private-data-mcp

A local MCP server demo for bounded SQL reads, approval-gated database writes, and inspection of multi-sheet Excel workbooks. All included records are fictional and represent Northstar Wholesale Demo.

## Architecture

```mermaid
flowchart LR
  Client[MCP client] -->|stdio or authenticated HTTP| Server[FastMCP server]
  Server --> Read[SQL parser + read-only SQLite]
  Server --> Write[Two-step write gate + separate SQLite connection]
  Server --> Excel[Workbook allowlist]
  Server --> Audit[JSONL audit log]
  Read --> DB[(Northstar demo DB)]
  Write --> DB
  Excel --> XLSX[(DATA_ROOT .xlsx files)]
```

## Quickstart (3 minutes)

Docker (the sample database directory is mounted writable so approved writes can persist):

```sh
cp .env.example .env
# Set MCP_API_TOKEN to a long random value in .env
docker compose up --build
```

Local Python 3.13:

```sh
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python -e '.[test]'
python scripts/generate_sample_data.py
source .venv/bin/activate
safe-private-data-mcp                         # stdio
MCP_API_TOKEN=local-demo-token safe-private-data-mcp --transport http
```

HTTP listens on `127.0.0.1:8000` by default. Controlled writes are enabled by default for this demo; set `ALLOW_CONTROLLED_WRITES=false` to refuse proposals and commits. Set `DATA_ROOT`, `DATABASE_PATH`, and `AUDIT_LOG` to change local paths.

## MCP client examples

Claude Desktop, stdio:

```json
{
  "mcpServers": {
    "northstar-demo": {
      "command": "/absolute/path/to/.venv/bin/safe-private-data-mcp",
      "args": []
    }
  }
}
```

Cursor, stdio:

```json
{
  "mcpServers": {
    "northstar-demo": {
      "command": "/absolute/path/to/.venv/bin/safe-private-data-mcp",
      "args": []
    }
  }
}
```

For an HTTP client that supports custom headers, use the Streamable HTTP endpoint `http://127.0.0.1:8000/mcp` and header `Authorization: Bearer <MCP_API_TOKEN>`. Both client configuration formats vary by client version; stdio is the portable example.

## Security model

| Area | Protection |
| --- | --- |
| SQL reads | sqlglot AST allowlist, one SELECT only, row cap, read-only SQLite URI, `query_only` |
| SQL writes | Allowlisted table and DML type, rollback preview, hashed one-time token with 120 second expiry |
| Excel | `.xlsx` only; resolved path must remain under `DATA_ROOT`, including symlink resolution |
| HTTP | Bearer token required; constant-time token comparison; server refuses startup without token |
| Audit | JSON Lines with timestamp, actor fingerprint, tool, outcome, latency, and short detail; no raw token |

`propose_write` returns before/after row previews and always rolls back. Only `execute_approved_write` commits the exact proposed SQL when its token remains valid and unused. Docker mounts `sample_data` writable because approved writes must update the database file; proposals still roll back. SQLite is used when `DATABASE_URL` is unset. PostgreSQL can be selected with `DATABASE_URL=postgresql://...` or `postgres://...` after installing `pip install '.[postgres]'`; reads begin a read-only transaction and controlled writes use a separate connection. PostgreSQL metadata and read-only setup are covered by mock tests; the PostgreSQL path has not been exercised against a live server.

## Tools

| Tool | Purpose |
| --- | --- |
| `list_tables` | List database tables |
| `describe_table` | Show columns and types |
| `query_readonly` | Run a bounded SELECT (default 100, max 500) |
| `propose_write` | Validate and roll back an allowlisted INSERT, UPDATE, or DELETE; return approval token |
| `execute_approved_write` | Commit a valid proposal once |
| `excel_list_workbooks` | List workbooks under `DATA_ROOT` |
| `excel_inspect_schema` | Inspect sheet names, headers, row counts, and inferred types |
| `excel_query` | Filter and select workbook rows |
| `excel_cross_sheet_summary` | Reconcile Orders totals against Settlements |

## Tests

```sh
env -u PYTHONPATH .venv/bin/python -m pytest -q
```

Available for custom legacy API / ERP / private DB MCP builds.
