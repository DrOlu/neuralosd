"""SQL connector (3.11.17) — parameterised reads and writes.

The built-in driver is SQLite (`sqlite:` DSN), because it ships with Python and
keeps the single binary dependency-free. Other databases inject a DB-API 2.0
`connect` callable; the SQL still comes from the named action map, never from a
question, and every value is bound as a parameter.
"""
import sqlite3
from typing import Any, Callable, Dict, Optional

from .base import Connector, ConnectorError


class SQLConnector(Connector):
    kind = "sql"

    def __init__(self, name: str = "sql", dsn: str = ":memory:",
                 reads: Optional[Dict[str, str]] = None,
                 writes: Optional[Dict[str, str]] = None,
                 undos: Optional[Dict[str, str]] = None,
                 connect: Optional[Callable] = None,
                 rate: Optional[float] = None,
                 burst: Optional[int] = None):
        super().__init__(rate=rate, burst=burst)
        self.name = name
        self.dsn = dsn
        self.reads = dict(reads or {})
        self.writes = dict(writes or {})
        self.undos = dict(undos or {})
        self._connect = connect

    def _conn(self):
        if self._connect is not None:
            return self._connect()
        if not self.dsn.startswith("sqlite:"):
            raise ConnectorError(
                "the built-in SQL connector is SQLite-only; inject connect=")
        path = self.dsn.split(":", 1)[1].lstrip("/")
        path = "/" + path if self.dsn.startswith("sqlite:///") else path
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        return conn

    def _run(self, sql: str, args: Dict[str, Any]) -> Any:
        conn = self._conn()
        cur = conn.cursor()
        try:
            cur.execute(sql, args)
            rows = [dict(r) for r in cur.fetchall()] \
                if cur.description else []
            conn.commit()
            return rows
        except Exception as exc:  # noqa: BLE001 — named, never silent
            raise ConnectorError(f"{type(exc).__name__}: {str(exc)[:160]}")
        finally:
            cur.close()
            conn.close()

    def read(self, action: str, args: Dict[str, Any],
             identity: Optional[Dict[str, Any]] = None) -> Any:
        sql = self.reads.get(action)
        if not sql:
            raise ConnectorError(f"no read action {action!r}")
        return self._run(sql, dict(args))

    def write(self, action: str, args: Dict[str, Any],
              identity: Optional[Dict[str, Any]] = None,
              idempotency_key: Optional[str] = None) -> Any:
        sql = self.writes.get(action)
        if not sql:
            raise ConnectorError(f"no write action {action!r}")
        rows = self._run(sql, dict(args))
        return {"ok": True, "action": action, "rows": rows,
                "idempotency_key": idempotency_key}

    def undo(self, action: str, args: Dict[str, Any],
             identity: Optional[Dict[str, Any]] = None) -> Any:
        sql = self.undos.get(action)
        if not sql:
            raise ConnectorError(f"no undo action {action!r}")
        return self._run(sql, dict(args))

    def preflight(self, action: str, args: Dict[str, Any],
                  identity: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        sql = self.reads.get(action) or self.writes.get(action)
        if not sql:
            return {"ok": True, "checks": []}
        rows = self._run(sql, dict(args))
        return {"ok": True, "checks": [{"action": action,
                                        "rows": len(rows)}]}
