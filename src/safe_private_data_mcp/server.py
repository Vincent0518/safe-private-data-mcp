from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import sqlglot
from mcp.server.fastmcp import FastMCP
from openpyxl import load_workbook
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

ROOT = Path(__file__).resolve().parents[2]
DATA_ROOT = Path(os.environ.get("DATA_ROOT", str(ROOT / "sample_data"))).resolve()
DB_PATH = Path(os.environ.get("DATABASE_PATH", str(DATA_ROOT / "northstar_ops.db")))
AUDIT_PATH = Path(os.environ.get("AUDIT_LOG", str(ROOT / "logs" / "audit.jsonl")))
WRITE_ENABLED = os.environ.get("ALLOW_CONTROLLED_WRITES", "true").lower() not in {"0", "false", "no"}
MAX_LIMIT = 500
DEFAULT_LIMIT = 100
APPROVAL_TTL = 120
WRITE_TABLES = {"orders", "inventory", "customers"}
DATABASE_URL = os.environ.get("DATABASE_URL", "")
_approvals: dict[str, dict[str, Any]] = {}
_approval_lock = threading.Lock()
_actor: ContextVar[str] = ContextVar("audit_actor", default="stdio")

mcp = FastMCP("safe-private-data-mcp")


def _database_kind(database_url: str | None = None) -> str:
    url = DATABASE_URL if database_url is None else database_url
    return "postgres" if url.lower().startswith(("postgresql://", "postgres://")) else "sqlite"


def _db_connection(*, readonly: bool = False):
    if _database_kind() == "postgres":
        try:
            import psycopg
        except ImportError as exc:
            raise RuntimeError("PostgreSQL support requires the postgres extra: pip install '.[postgres]'") from exc
        conn = psycopg.connect(DATABASE_URL)
        if readonly:
            conn.execute("BEGIN READ ONLY")
        return conn
    if readonly:
        uri = DB_PATH.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        return conn
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def _audit(tool: str, status: str, started: float, detail: str = "", actor: str | None = None) -> None:
    AUDIT_PATH.parent.mkdir(parents=True, exist_ok=True)
    record = {"timestamp": datetime.now(timezone.utc).isoformat(), "actor": actor or _actor.get(),
              "tool": tool, "status": status, "latency_ms": round((time.monotonic() - started) * 1000, 2),
              "detail": detail[:160]}
    with AUDIT_PATH.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, separators=(",", ":")) + "\n")


def _call(tool: str, fn, *args, **kwargs):
    started = time.monotonic()
    try:
        result = fn(*args, **kwargs)
        _audit(tool, "ok", started)
        return result
    except PermissionError as exc:
        _audit(tool, "denied", started, str(exc))
        raise
    except Exception as exc:
        _audit(tool, "error", started, type(exc).__name__)
        raise


def _readonly_db() -> sqlite3.Connection:
    return _db_connection(readonly=True)


class _PostgresReadContext:
    """Close psycopg connections after read-only helper blocks."""
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self.conn

    def __exit__(self, exc_type, exc, traceback):
        try:
            if exc_type is None:
                self.conn.commit()
            else:
                self.conn.rollback()
        finally:
            self.conn.close()
        return False


def _sql_statement(sql: str, allowed: set[str]):
    try:
        parsed = sqlglot.parse(sql, read="sqlite")
    except Exception as exc:
        raise PermissionError("SQL could not be parsed") from exc
    if len(parsed) != 1 or parsed[0] is None:
        raise PermissionError("Exactly one SQL statement is allowed")
    tree = parsed[0]
    if tree.key not in allowed and not ("select" in allowed and isinstance(tree, sqlglot.exp.SetOperation)):
        raise PermissionError("Statement type is not allowed")
    for node in tree.walk():
        if node.key in {"command", "pragma", "attach", "transaction", "commit", "rollback", "load_extension"}:
            raise PermissionError("Dangerous SQL construct is not allowed")
        if node.key == "anonymous" and str(node.name).lower() == "load_extension":
            raise PermissionError("Dangerous SQL function is not allowed")
    return tree


def _bounded_select(sql: str, limit: int) -> tuple[str, int]:
    tree = _sql_statement(sql, {"select"})
    for table in tree.find_all(sqlglot.exp.Table):
        if str(table.name).lower() in {"sqlite_master", "sqlite_schema", "sqlite_temp_master"}:
            raise PermissionError("SQLite internal tables cannot be queried")
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
    specified = tree.args.get("limit")
    if specified is not None:
        try:
            expression = specified.expression
            if not isinstance(expression, sqlglot.exp.Literal) or not expression.is_int:
                raise ValueError
            requested = int(expression.this)
        except (AttributeError, TypeError, ValueError):
            requested = limit + 1
        if requested < 0:
            raise ValueError("SQL LIMIT must be nonnegative")
        cap = min(requested, limit, MAX_LIMIT)
        server_truncated = requested > cap
        sql_cap = cap + 1 if server_truncated else cap
        tree.set("limit", sqlglot.exp.Limit(expression=sqlglot.exp.Literal.number(sql_cap)))
    else:
        cap = limit
        tree = sqlglot.parse_one(f"SELECT * FROM ({tree.sql(dialect='sqlite')}) AS _limited LIMIT {cap + 1}", read="sqlite")
    return tree.sql(dialect="sqlite"), cap


def _tables() -> list[str]:
    with _readonly_context() as conn:
        if _database_kind() == "postgres":
            query = "SELECT table_name FROM information_schema.tables WHERE table_schema NOT IN ('pg_catalog', 'information_schema') AND table_type = 'BASE TABLE' ORDER BY table_name"
        else:
            query = "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        return [r[0] for r in conn.execute(query)]


def _list_tables():
    return {"tables": _tables()}


def _describe_table(table: str):
    if table not in _tables():
        raise ValueError("Unknown table")
    with _readonly_context() as conn:
        if _database_kind() == "postgres":
            rows = conn.execute(
                "SELECT column_name, data_type, is_nullable, column_default "
                "FROM information_schema.columns WHERE table_schema = current_schema() "
                "AND table_name = %s ORDER BY ordinal_position",
                (table,),
            ).fetchall()
            columns = [{"name": r[0], "type": r[1], "nullable": r[2] == "YES",
                        "primary_key": bool(r[3] and "nextval(" in r[3])} for r in rows]
        else:
            rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
            columns = [{"name": r[1], "type": r[2], "nullable": not bool(r[3]), "primary_key": bool(r[5])} for r in rows]
        return {"table": table, "columns": columns}


def _readonly_context():
    conn = _readonly_db()
    return _PostgresReadContext(conn) if _database_kind() == "postgres" else conn


def _query_readonly(sql: str, limit: int = DEFAULT_LIMIT):
    safe_sql, cap = _bounded_select(sql, limit)
    with _readonly_db() as conn:
        cursor = conn.execute(safe_sql)
        rows = cursor.fetchmany(cap + 1)
        return {"columns": [d[0] for d in cursor.description or []], "rows": [dict(r) for r in rows[:cap]], "truncated": len(rows) > cap, "limit": cap}


def _table_names(tree) -> set[str]:
    return {str(t.name).lower() for t in tree.find_all(sqlglot.exp.Table)}


def _dict_rows(cursor):
    names = [d.name if hasattr(d, "name") else d[0] for d in cursor.description or []]
    result = []
    for row in cursor.fetchall():
        if isinstance(row, dict): result.append(dict(row))
        elif isinstance(row, sqlite3.Row): result.append(dict(row))
        else: result.append(dict(zip(names, row)))
    return result


def _write(sql: str, dry_run: bool = True):
    if not WRITE_ENABLED:
        raise PermissionError("Controlled writes are disabled")
    tree = _sql_statement(sql, {"insert", "update", "delete"})
    names = _table_names(tree)
    if len(names) != 1 or not names <= WRITE_TABLES:
        raise PermissionError("Write target is not allowlisted")
    conn = _db_connection()
    try:
        if _database_kind() == "sqlite":
            conn.execute("BEGIN IMMEDIATE")
        else:
            conn.execute("BEGIN")
        target = next(iter(names))
        if tree.key in {"update", "delete"}:
            where = tree.args.get("where")
            predicate = where.this.sql(dialect="postgres" if _database_kind() == "postgres" else "sqlite") if where else "TRUE"
            before_rows = _dict_rows(conn.execute(f'SELECT * FROM "{target}" WHERE {predicate}'))
        else:
            before_rows = []
        statement = tree
        if tree.key == "insert" and _database_kind() == "postgres":
            statement = tree.copy()
            statement.set("returning", sqlglot.exp.Returning(expressions=[sqlglot.exp.Star()]))
        cur = conn.execute(statement.sql(dialect="postgres" if _database_kind() == "postgres" else "sqlite"))
        if tree.key == "insert":
            if _database_kind() == "postgres":
                after_rows = _dict_rows(cur)
            else:
                rowid = cur.lastrowid
                after_rows = _dict_rows(conn.execute(f'SELECT * FROM "{target}" WHERE rowid = ?', (rowid,))) if rowid else []
        elif tree.key == "update":
            where = tree.args.get("where")
            predicate = where.this.sql(dialect="postgres" if _database_kind() == "postgres" else "sqlite") if where else "TRUE"
            after_rows = _dict_rows(conn.execute(f'SELECT * FROM "{target}" WHERE {predicate}'))
        else:
            after_rows = _dict_rows(conn.execute(f'SELECT * FROM "{target}" WHERE FALSE'))
        preview = {"before": before_rows, "after": after_rows, "affected_rows": cur.rowcount}
        if dry_run:
            conn.rollback()
        else:
            conn.commit()
        return preview
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _propose_write(sql: str):
    preview = _write(sql, dry_run=True)
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode()).hexdigest()
    expires = time.time() + APPROVAL_TTL
    with _approval_lock:
        _approvals[digest] = {"sql": sql, "expires": expires, "preview": preview}
    return {"approval_token": token, "expires_at": datetime.fromtimestamp(expires, timezone.utc).isoformat(), "dry_run": preview}


def _execute_approved_write(approval_token: str):
    digest = hashlib.sha256(approval_token.encode()).hexdigest()
    with _approval_lock:
        approval = _approvals.pop(digest, None)
    if approval is None:
        raise PermissionError("Unknown or already used approval token")
    if approval["expires"] < time.time():
        raise PermissionError("Approval token expired")
    return _write(approval["sql"], dry_run=False)


def _safe_workbook(workbook: str) -> Path:
    candidate = Path(workbook)
    if candidate.is_absolute():
        resolved = candidate.resolve()
    else:
        resolved = (DATA_ROOT / candidate).resolve()
    if not resolved.is_relative_to(DATA_ROOT) or resolved.suffix.lower() != ".xlsx" or not resolved.is_file():
        raise PermissionError("Workbook must be an existing .xlsx under DATA_ROOT")
    return resolved


def _relative(path: Path) -> str:
    return path.relative_to(DATA_ROOT).as_posix()


def _workbooks():
    return {"workbooks": sorted(_relative(p) for p in DATA_ROOT.rglob("*.xlsx") if p.resolve().is_relative_to(DATA_ROOT))}


def _infer(values):
    vals = [v for v in values if v is not None]
    if not vals: return "empty"
    kinds = {"boolean" if isinstance(v, bool) else "number" if isinstance(v, (int, float)) else "date" if hasattr(v, "isoformat") else "text" for v in vals}
    return next(iter(kinds)) if len(kinds) == 1 else "mixed"


def _excel_schema(workbook: str):
    path = _safe_workbook(workbook)
    book = load_workbook(path, read_only=True, data_only=True)
    result = []
    for sheet in book.worksheets:
        rows = sheet.iter_rows(values_only=True)
        headers = list(next(rows, ()))
        body = list(rows)
        result.append({"sheet": sheet.title, "headers": headers, "row_count": len(body), "types": {str(h): _infer([r[i] for r in body if i < len(r)]) for i, h in enumerate(headers) if h is not None}})
    book.close()
    return {"workbook": _relative(path), "sheets": result}


def _excel_query(workbook: str, sheet: str, filters: dict[str, Any] | None = None, columns: list[str] | None = None, limit: int = DEFAULT_LIMIT):
    if not 1 <= limit <= MAX_LIMIT: raise ValueError("limit must be between 1 and 500")
    path = _safe_workbook(workbook)
    book = load_workbook(path, read_only=True, data_only=True)
    if sheet not in book.sheetnames: raise ValueError("Unknown sheet")
    ws = book[sheet]
    iterator = ws.iter_rows(values_only=True)
    headers = [str(x) if x is not None else "" for x in next(iterator, ())]
    if columns is not None and any(c not in headers for c in columns): raise ValueError("Unknown column")
    if filters and any(c not in headers for c in filters): raise ValueError("Unknown filter column")
    selected = columns or [h for h in headers if h]
    result = []
    for row in iterator:
        item = {headers[i]: row[i] if i < len(row) else None for i in range(len(headers)) if headers[i]}
        if filters and not all(item.get(k) == v for k, v in filters.items()): continue
        result.append({k: item.get(k) for k in selected})
        if len(result) > limit: break
    book.close()
    return {"workbook": _relative(path), "sheet": sheet, "columns": selected, "rows": result[:limit], "truncated": len(result) > limit}


def _cross_sheet(workbook: str):
    path = _safe_workbook(workbook)
    book = load_workbook(path, read_only=True, data_only=True)
    if not {"Orders", "Settlements"} <= set(book.sheetnames): raise ValueError("Orders and Settlements sheets are required")
    def rows(name):
        it = book[name].iter_rows(values_only=True); head = next(it); return [dict(zip(head, r)) for r in it]
    orders, settlements = rows("Orders"), rows("Settlements")
    expected = {}
    for row in orders: expected[row["order_id"]] = expected.get(row["order_id"], 0) + float(row["total"] or 0)
    paid = {}
    for row in settlements: paid[row["order_id"]] = paid.get(row["order_id"], 0) + float(row["amount"] or 0)
    differences = [{"order_id": key, "orders_total": round(expected.get(key, 0), 2), "settlements_total": round(paid.get(key, 0), 2), "difference": round(expected.get(key, 0) - paid.get(key, 0), 2)} for key in sorted(expected.keys() | paid.keys()) if round(expected.get(key, 0) - paid.get(key, 0), 2) != 0]
    book.close()
    return {"workbook": _relative(path), "orders_total": round(sum(expected.values()), 2), "settlements_total": round(sum(paid.values()), 2), "difference": round(sum(expected.values()) - sum(paid.values()), 2), "differences": differences}


@mcp.tool()
def list_tables() -> dict: """List tables in the local SQLite database."""; return _call("list_tables", _list_tables)
@mcp.tool()
def describe_table(table: str) -> dict: """Describe columns for a known table."""; return _call("describe_table", _describe_table, table)
@mcp.tool()
def query_readonly(sql: str, limit: int = DEFAULT_LIMIT) -> dict: """Run one bounded SELECT query."""; return _call("query_readonly", _query_readonly, sql, limit)
@mcp.tool()
def propose_write(sql: str) -> dict: """Dry run an allowlisted write and issue a short lived approval token."""; return _call("propose_write", _propose_write, sql)
@mcp.tool()
def execute_approved_write(approval_token: str) -> dict: """Commit the exact write associated with a valid approval token."""; return _call("execute_approved_write", _execute_approved_write, approval_token)
@mcp.tool()
def excel_list_workbooks() -> dict: """List .xlsx workbooks beneath DATA_ROOT."""; return _call("excel_list_workbooks", _workbooks)
@mcp.tool()
def excel_inspect_schema(workbook: str) -> dict: """Inspect worksheet headers, row counts, and inferred value types."""; return _call("excel_inspect_schema", _excel_schema, workbook)
@mcp.tool()
def excel_query(workbook: str, sheet: str, filters: dict[str, Any] | None = None, columns: list[str] | None = None, limit: int = DEFAULT_LIMIT) -> dict: """Query filtered worksheet rows."""; return _call("excel_query", _excel_query, workbook, sheet, filters, columns, limit)
@mcp.tool()
def excel_cross_sheet_summary(workbook: str) -> dict: """Reconcile Orders totals against Settlements."""; return _call("excel_cross_sheet_summary", _cross_sheet, workbook)


class BearerAuthMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, token: str): super().__init__(app); self.token = token
    async def dispatch(self, request, call_next):
        started = time.monotonic()
        header = request.headers.get("authorization", "")
        supplied = header[7:] if header.lower().startswith("bearer ") else ""
        ok = hmac.compare_digest(supplied.encode(), self.token.encode())
        if not ok:
            actor = "token:" + hashlib.sha256(supplied.encode()).hexdigest()[:12] if supplied else "anonymous"
            _audit("http_auth", "denied", started, "unauthorized", actor)
            return JSONResponse({"error": "Unauthorized"}, status_code=401)
        actor = "token:" + hashlib.sha256(supplied.encode()).hexdigest()[:12]
        request.state.audit_actor = actor
        marker = _actor.set(actor)
        try:
            return await call_next(request)
        finally:
            _actor.reset(marker)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    if args.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        token = os.environ.get("MCP_API_TOKEN")
        if not token: raise SystemExit("MCP_API_TOKEN must be set for HTTP transport")
        app = create_http_app(token)
        import uvicorn
        uvicorn.run(app, host=args.host, port=args.port)


def create_http_app(token: str | None = None):
    token = os.environ.get("MCP_API_TOKEN") if token is None else token
    if not token:
        raise ValueError("MCP_API_TOKEN must be set for HTTP transport")
    app = mcp.streamable_http_app()
    app.add_middleware(BearerAuthMiddleware, token=token)
    return app


if __name__ == "__main__": main()
