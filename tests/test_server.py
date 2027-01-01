import json
import os
import sqlite3
import sys
import time
import shutil
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import safe_private_data_mcp.server as server


@pytest.fixture(autouse=True)
def local_paths(tmp_path, monkeypatch):
    db = tmp_path / "northstar_ops.db"
    shutil.copy2(ROOT / "sample_data" / "northstar_ops.db", db)
    monkeypatch.setattr(server, "DB_PATH", db)
    monkeypatch.setattr(server, "DATA_ROOT", ROOT / "sample_data")
    monkeypatch.setattr(server, "AUDIT_PATH", tmp_path / "audit.jsonl")
    monkeypatch.setattr(server, "WRITE_ENABLED", True)
    with server._approval_lock: server._approvals.clear()


def count_orders():
    with sqlite3.connect(server.DB_PATH) as conn: return conn.execute("select count(*) from orders").fetchone()[0]


def test_read_and_limit():
    assert "orders" in server._list_tables()["tables"]
    assert server._describe_table("orders")["columns"][0]["name"] == "order_id"
    result = server._query_readonly("select * from orders", 2)
    assert len(result["rows"]) == 2 and result["truncated"]


@pytest.mark.parametrize("sql", [
    "select 1; delete from orders", "delete from orders", "update orders set total=0",
    "create table bad(x)", "pragma query_only", "attach database 'x' as y",
    "select 1 -- comment\n; delete from orders", "select load_extension('x')",
])
def test_read_rejects_dangerous_sql(sql):
    with pytest.raises(PermissionError): server._query_readonly(sql)


def test_proposal_rollback_and_one_time_commit():
    before = count_orders()
    result = server._propose_write("insert into orders values (2001,1,'2026-12-01',50,'new')")
    assert result["dry_run"]["before"] == []
    assert result["dry_run"]["after"][0]["order_id"] == 2001
    assert result["dry_run"]["affected_rows"] == 1
    assert count_orders() == before
    server._execute_approved_write(result["approval_token"])
    assert count_orders() == before + 1
    with pytest.raises(PermissionError): server._execute_approved_write(result["approval_token"])


def test_expired_and_invalid_token():
    result = server._propose_write("update inventory set quantity=quantity where sku='NS-101'")
    digest = __import__("hashlib").sha256(result["approval_token"].encode()).hexdigest()
    server._approvals[digest]["expires"] = time.time() - 1
    with pytest.raises(PermissionError): server._execute_approved_write(result["approval_token"])
    with pytest.raises(PermissionError): server._execute_approved_write("bad")


def test_propose_rejects_ddl():
    with pytest.raises(PermissionError): server._propose_write("drop table orders")


def test_update_and_delete_diff_rollback():
    update = server._propose_write("update inventory set quantity=quantity+1 where sku='NS-101'")["dry_run"]
    assert len(update["before"]) == len(update["after"]) == 1
    assert update["after"][0]["quantity"] == update["before"][0]["quantity"] + 1
    delete = server._propose_write("delete from inventory where sku='NS-101'")["dry_run"]
    assert len(delete["before"]) == 1 and delete["after"] == []


@pytest.mark.parametrize("sql", ["select * from sqlite_master", "select * from sqlite_schema", "select * from sqlite_temp_master"])
def test_read_rejects_sqlite_internal_tables(sql):
    with pytest.raises(PermissionError): server._query_readonly(sql)


def test_union_select_allowed():
    result = server._query_readonly("select 1 as n union all select 2 as n")
    assert [r["n"] for r in result["rows"]] == [1, 2]


def test_postgres_url_selection_and_readonly(monkeypatch):
    assert server._database_kind("") == "sqlite"
    assert server._database_kind("postgres://demo") == "postgres"
    assert server._database_kind("postgresql://demo") == "postgres"

    class MockConn:
        def __init__(self): self.sql = []
        def execute(self, statement): self.sql.append(statement)
    conn = MockConn()
    class MockPsycopg:
        @staticmethod
        def connect(url): return conn
    monkeypatch.setattr(server, "DATABASE_URL", "postgresql://demo")
    monkeypatch.setitem(sys.modules, "psycopg", MockPsycopg)
    assert server._readonly_db() is conn
    assert conn.sql == ["BEGIN READ ONLY"]


def test_postgres_list_tables_uses_information_schema(monkeypatch):
    class MockConn:
        def __init__(self): self.sql = []
        def commit(self): pass
        def rollback(self): pass
        def close(self): pass
        def execute(self, statement, params=()):
            self.sql.append((statement, params))
            class Result:
                def __iter__(self): return iter([("customers",), ("orders",)])
            return Result()
    conn = MockConn()
    monkeypatch.setattr(server, "DATABASE_URL", "postgresql://demo")
    monkeypatch.setattr(server, "_readonly_db", lambda: conn)
    assert server._tables() == ["customers", "orders"]
    assert "FROM information_schema.tables" in conn.sql[0][0]
    assert "table_schema NOT IN ('pg_catalog', 'information_schema')" in conn.sql[0][0]


def test_postgres_describe_uses_information_schema_columns(monkeypatch):
    class MockConn:
        def __init__(self): self.sql = []
        def commit(self): pass
        def rollback(self): pass
        def close(self): pass
        def execute(self, statement, params=()):
            self.sql.append((statement, params))
            class Result:
                def fetchall(self): return [("order_id", "integer", "NO", "nextval('orders_order_id_seq'::regclass)"), ("status", "text", "YES", None)]
                def __iter__(self): return iter([("orders",)])
            return Result()
    conn = MockConn()
    monkeypatch.setattr(server, "DATABASE_URL", "postgresql://demo")
    monkeypatch.setattr(server, "_readonly_db", lambda: conn)
    assert server._describe_table("orders") == {
        "table": "orders",
        "columns": [
            {"name": "order_id", "type": "integer", "nullable": False, "primary_key": True},
            {"name": "status", "type": "text", "nullable": True, "primary_key": False},
        ],
    }
    describe_sql, params = conn.sql[-1]
    assert "FROM information_schema.columns" in describe_sql
    assert "table_schema = current_schema()" in describe_sql
    assert "ORDER BY ordinal_position" in describe_sql
    assert params == ("orders",)


def test_excel():
    schema = server._excel_schema("q4_orders_demo.xlsx")
    assert {x["sheet"] for x in schema["sheets"]} == {"Orders", "Settlements", "Inventory"}
    result = server._excel_query("q4_orders_demo.xlsx", "Orders", {"status": "shipped"}, ["order_id"], 10)
    assert [r["order_id"] for r in result["rows"]] == [1001, 1002]
    summary = server._cross_sheet("q4_orders_demo.xlsx")
    assert summary["difference"] == 65


def test_path_traversal_and_symlink(tmp_path):
    with pytest.raises(PermissionError): server._safe_workbook("../BUILD_SPEC.md")
    with pytest.raises(PermissionError): server._safe_workbook(str(ROOT / "BUILD_SPEC.md"))
    outside = tmp_path / "outside.xlsx"; outside.write_bytes(b"fake")
    link = server.DATA_ROOT / "escape.xlsx"
    try:
        link.symlink_to(outside)
        with pytest.raises(PermissionError): server._safe_workbook("escape.xlsx")
    finally:
        if link.exists() or link.is_symlink(): link.unlink()


def test_http_bearer_auth_and_audit():
    from starlette.testclient import TestClient
    headers = {"Authorization":"Bearer secret-demo-token", "Accept":"application/json, text/event-stream"}
    with TestClient(server.create_http_app("secret-demo-token")) as client:
        assert client.get("/mcp", headers={"Accept":"application/json, text/event-stream"}).status_code == 401
        assert client.get("/mcp", headers={"Authorization":"Bearer wrong", "Accept":"application/json, text/event-stream"}).status_code == 401
        assert client.get("/mcp", headers=headers).status_code != 401
    lines = [json.loads(x) for x in server.AUDIT_PATH.read_text().splitlines()]
    assert len(lines) == 2 and all(x["status"] == "denied" for x in lines)
    assert "secret-demo-token" not in server.AUDIT_PATH.read_text()


def test_tool_calls_audit_json_lines():
    server._call("list_tables", server._list_tables)
    line = json.loads(server.AUDIT_PATH.read_text().strip())
    assert line["tool"] == "list_tables" and line["status"] == "ok" and line["actor"] == "stdio"
