"""SQL change-data-capture (3.11.17).

`watch` already tails logs. The same idea works for a database when a table has
a monotonic column: remember the last value seen, ask only for rows above it, and
advance the watermark only after the rows are handed back.

    neuralosd cdc --instance-dir DIR --db sqlite:///x.db \
        --table invoices --watermark updated_at --once

The query is built from the table/column names the flow definition names, never
from a user question. Values are always bound as parameters.
"""
import json
import os
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple


def watermark_path(instance_dir: str, name: str) -> str:
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in name)
    return os.path.join(instance_dir, f".cdc_{safe}.json")


def read_watermark(instance_dir: str, name: str) -> Any:
    try:
        with open(watermark_path(instance_dir, name), encoding="utf-8") as fh:
            return json.load(fh).get("watermark")
    except (OSError, ValueError):
        return None


def write_watermark(instance_dir: str, name: str, value: Any) -> None:
    path = watermark_path(instance_dir, name)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"watermark": value, "ts": time.time()}, fh,
                  ensure_ascii=False, default=str)


def poll(conn, query: str, watermark_col: str, since: Any,
         cap: int = 200) -> Tuple[List[Dict[str, Any]], Any]:
    """Rows above `since`, plus the new watermark (the last row's value)."""
    col = str(watermark_col)
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", col):
        raise ValueError(f"invalid watermark column {col!r}")
    sql = (f"SELECT * FROM ({query}) AS cdc "
           f"WHERE cdc.{col} > ? ORDER BY cdc.{col} ASC LIMIT ?")
    cur = conn.cursor()
    try:
        cur.execute(sql, (0 if since is None else since,
                          max(1, int(cap))))
        rows = [dict(r) for r in cur.fetchall()]
    finally:
        cur.close()
    new = rows[-1].get(col) if rows else since
    return rows, new


def run_once(instance_dir: str, dsn: str, query: str, watermark_col: str,
              name: str = "default", cap: int = 200) -> Dict[str, Any]:
    """One polling cycle against a SQLite source. Other DSNs are refused."""
    if not dsn.startswith("sqlite:"):
        raise ValueError("only sqlite: DSNs are supported by the built-in CDC")
    path = dsn.split(":", 1)[1].lstrip("/")
    path = "/" + path if dsn.startswith("sqlite:///") else path
    since = read_watermark(instance_dir, name)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        rows, new = poll(conn, query, watermark_col, since, cap)
    finally:
        conn.close()
    if rows:
        write_watermark(instance_dir, name, new)
    return {"source": name, "rows": rows, "count": len(rows),
            "watermark": new, "since": since}
