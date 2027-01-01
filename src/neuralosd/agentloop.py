"""Agent-loop runtime: durable runs, plans, budgets, approvals and shaping.

This module is the loop-oriented layer on top of the deterministic probe
runtime. It does not add a new execution path for data: every step still goes
through the same router (``ask``), typed probe validation, write plan/apply/undo
journal, policy hooks and audit ledger.

What it adds for agents:

* **Actionable contracts** — validation / dry-run requests and compact tool
  profiles (the refusal contract itself lives in ``agentic.py``).
* **Durable state** — plans, runs, steps, checkpoints, idempotency keys,
  approvals and per-run capability tokens in ``.agentic/agentloops.sqlite``.
* **Goal → plan → act** — declarative plans with dependencies, parallel read
  fan-out, refusal risks, estimates, edit/validate/approve, and deterministic
  execution with per-step failure handling.
* **Loop guardrails** — per-run step/call/time/cost budgets, duplicate-call
  detection, stagnation detection, circuit breaker, cancellation and
  structured stop reasons; writes require an approval queue.
* **Observability** — per-step timeline, events and a stable explain payload.

Nothing here is model-specific: an MCP client, an HTTP agent, a CLI script or a
test can drive the same loop.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
import time
import urllib.request
import uuid
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

LOOP_VERSION = 1
RUN_STATES = ("queued", "running", "waiting_approval", "done", "failed",
              "cancelled")
TERMINAL_RUN_STATES = frozenset({"done", "failed", "cancelled"})
PLAN_STATES = ("proposed", "approved", "rejected", "edited")

DEFAULT_BUDGET = {
    "max_steps": 12,
    "max_tool_calls": 20,
    "max_wall_ms": 60000,
    "max_cost": 100.0,
    "max_duplicates": 2,
    "max_failures": 3,
    "stagnation_repeats": 3,
}

TEMPLATE_RE = re.compile(
    r"\{\{\s*([A-Za-z0-9_]+)\.([A-Za-z0-9_.]+)\s*\}\}")


class LoopError(Exception):
    """A structured loop-layer refusal/error."""

    def __init__(self, code: str, message: str, *, status: int = 400,
                 extra: Optional[Dict[str, Any]] = None):
        self.code = code
        self.status = status
        self.extra = dict(extra or {})
        super().__init__(message)


def _j(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _load(value: Optional[str], default=None):
    if value is None or value == "":
        return default
    try:
        return json.loads(value)
    except (ValueError, TypeError):
        return default


def _digest(value: Any) -> str:
    return hashlib.sha256(_j(value).encode("utf-8")).hexdigest()[:16]


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _mask(value: Any) -> Any:
    try:
        from .router import mask_pii
        return mask_pii(value)
    except Exception:                                      # noqa: BLE001
        return value


def _cap(value: Any, rows: int = 200, bytes_cap: int = 1 << 20) -> Any:
    try:
        from .router import (_cap_result_bytes, _cap_result_rows, jsonable)
        out, trunc = _cap_result_rows(value, rows)
        out = jsonable(out)
        out, trunc2 = _cap_result_bytes(out, bytes_cap, trunc)
        return out
    except Exception:                                      # noqa: BLE001
        return value


# ── durable store ─────────────────────────────────────────────────────────

class AgentLoopStore:
    """SQLite-backed durable loop state (stdlib only, file mode 0600)."""

    def __init__(self, instance_dir: str, *, ttl: float = 7 * 86400,
                 cleanup: bool = True):
        self.instance_dir = os.path.abspath(instance_dir)
        state_dir = os.path.join(self.instance_dir, ".agentic")
        os.makedirs(state_dir, exist_ok=True)
        try:
            os.chmod(state_dir, 0o700)
        except OSError:
            pass
        self.path = os.path.join(state_dir, "agentloops.sqlite")
        self.ttl = max(60.0, float(ttl))
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, timeout=30,
                                     check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        for _suffix in ("", "-wal", "-shm"):
            try:
                os.chmod(self.path + _suffix, 0o600)
            except OSError:
                pass
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS idem (
                    key TEXT PRIMARY KEY, value TEXT NOT NULL,
                    created REAL NOT NULL, expires REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS plans (
                    plan_id TEXT PRIMARY KEY, spec TEXT NOT NULL,
                    status TEXT NOT NULL, created REAL NOT NULL,
                    updated REAL NOT NULL, approved_by TEXT,
                    approved_at REAL, meta TEXT);
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY, plan_id TEXT, goal TEXT,
                    spec TEXT NOT NULL, status TEXT NOT NULL,
                    created REAL NOT NULL, updated REAL NOT NULL,
                    started REAL, finished REAL, cancel INTEGER DEFAULT 0,
                    result TEXT, error TEXT, stop_reason TEXT,
                    usage TEXT, meta TEXT, capabilities TEXT,
                    token_hash TEXT);
                CREATE TABLE IF NOT EXISTS steps (
                    run_id TEXT NOT NULL, idx INTEGER NOT NULL,
                    kind TEXT, name TEXT, status TEXT,
                    input TEXT, output TEXT, error TEXT,
                    started REAL, finished REAL, attempt INTEGER DEFAULT 1,
                    digest TEXT, approval_token TEXT,
                    PRIMARY KEY (run_id, idx));
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL, ts REAL NOT NULL,
                    type TEXT NOT NULL, data TEXT);
                CREATE TABLE IF NOT EXISTS checkpoints (
                    run_id TEXT PRIMARY KEY, state TEXT NOT NULL,
                    updated REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS approvals (
                    token TEXT PRIMARY KEY, run_id TEXT NOT NULL,
                    step_index INTEGER, kind TEXT, payload TEXT,
                    status TEXT NOT NULL, created REAL NOT NULL,
                    expires REAL NOT NULL, decided_by TEXT,
                    decided_at REAL, note TEXT, callback_url TEXT,
                    result TEXT);
                CREATE TABLE IF NOT EXISTS run_tokens (
                    token_hash TEXT PRIMARY KEY, run_id TEXT NOT NULL,
                    scope TEXT NOT NULL, created REAL NOT NULL,
                    expires REAL NOT NULL, revoked INTEGER DEFAULT 0);
                CREATE INDEX IF NOT EXISTS idx_steps_run ON steps(run_id);
                CREATE INDEX IF NOT EXISTS idx_events_run ON events(run_id);
                CREATE INDEX IF NOT EXISTS idx_approvals_run
                    ON approvals(run_id);
                CREATE INDEX IF NOT EXISTS idx_runs_created ON runs(created);
            """)
            self._conn.commit()
        for _suffix in ("", "-wal", "-shm"):
            try:
                os.chmod(self.path + _suffix, 0o600)
            except OSError:
                pass
        if cleanup:
            self.cleanup()

    def close(self):
        with self._lock:
            try:
                self._conn.close()
            except Exception:                              # noqa: BLE001
                pass

    def cleanup(self, now: Optional[float] = None) -> Dict[str, int]:
        now = now if now is not None else time.time()
        removed = {"idem": 0, "approvals": 0, "runs": 0, "tokens": 0}
        with self._lock, self._conn:
            cur = self._conn.execute(
                "DELETE FROM idem WHERE expires < ?", (now,))
            removed["idem"] = cur.rowcount
            cur = self._conn.execute(
                "UPDATE approvals SET status='expired' "
                "WHERE status='pending' AND expires < ?", (now,))
            removed["approvals"] = cur.rowcount
            old = now - self.ttl
            expired = self._conn.execute(
                "SELECT run_id FROM runs WHERE created < ? AND status IN "
                "('done','failed','cancelled')", (old,)).fetchall()
            expired_ids = [r["run_id"] for r in expired]
            for table in ("steps", "events", "checkpoints", "approvals",
                          "run_tokens"):
                for rid in expired_ids:
                    self._conn.execute(
                        f"DELETE FROM {table} WHERE run_id=?", (rid,))
            cur = self._conn.execute(
                "DELETE FROM runs WHERE created < ? AND status IN "
                "('done','failed','cancelled')", (old,))
            removed["runs"] = cur.rowcount
            cur = self._conn.execute(
                "DELETE FROM run_tokens WHERE expires < ? OR revoked=1",
                (now,))
            removed["tokens"] = cur.rowcount
        return removed

    # -- idempotency ----------------------------------------------------
    def idem_get(self, key: str):
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT value, expires FROM idem WHERE key=?",
                (key,)).fetchone()
            if row is None:
                return None
            if float(row["expires"]) < now:
                with self._conn:
                    self._conn.execute("DELETE FROM idem WHERE key=?",
                                       (key,))
                return None
            return _load(row["value"])

    def idem_put(self, key: str, value: Any, ttl: float = 86400):
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO idem(key,value,created,expires) "
                "VALUES (?,?,?,?)",
                (key, _j(value), now, now + max(1.0, float(ttl))))

    # -- plans ------------------------------------------------------------
    def save_plan(self, plan_id: str, spec: Dict[str, Any],
                  status: str = "proposed", meta: Optional[Dict] = None):
        now = time.time()
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT plan_id, status FROM plans WHERE plan_id=?",
                (plan_id,)).fetchone()
            if existing is not None:
                return
            self._conn.execute(
                "INSERT INTO plans(plan_id,spec,status,created,updated,meta) "
                "VALUES (?,?,?,?,?,?)",
                (plan_id, _j(spec), status, now, now, _j(meta or {})))

    def get_plan(self, plan_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM plans WHERE plan_id=?", (plan_id,)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["spec"] = _load(row["spec"], {})
        out["meta"] = _load(row["meta"], {})
        return out

    def list_plans(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM plans ORDER BY created DESC LIMIT ?",
                (max(1, int(limit)),)).fetchall()
        out = []
        for row in rows:
            d = dict(row)
            d["spec"] = _load(row["spec"], {})
            d["meta"] = _load(row["meta"], {})
            out.append(d)
        return out

    def update_plan(self, plan_id: str, **fields):
        if not fields:
            return
        allowed = {"spec", "status", "approved_by", "approved_at", "meta",
                   "updated"}
        sets, vals = [], []
        for key, value in fields.items():
            if key not in allowed:
                continue
            if key in ("spec", "meta"):
                value = _j(value)
            sets.append(f"{key}=?")
            vals.append(value)
        if not sets:
            return
        vals.append(plan_id)
        with self._lock, self._conn:
            self._conn.execute(
                f"UPDATE plans SET {', '.join(sets)} WHERE plan_id=?", vals)

    # -- runs / steps / events -------------------------------------------
    def create_run(self, run_id: str, plan_id: Optional[str],
                   goal: Optional[str], spec: Dict[str, Any],
                   meta: Optional[Dict], capabilities: Iterable[str],
                   token_hash: Optional[str], status: str = "queued"):
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO runs(run_id,plan_id,goal,spec,status,created,"
                "updated,usage,meta,capabilities,token_hash) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, plan_id, goal, _j(spec), status, now, now,
                 _j({"steps": 0, "calls": 0, "cost": 0.0}),
                 _j(meta or {}), _j(list(capabilities)), token_hash))

    def get_run(self, run_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["spec"] = _load(row["spec"], {})
        out["result"] = _load(row["result"], None)
        out["usage"] = _load(row["usage"], {})
        out["meta"] = _load(row["meta"], {})
        out["capabilities"] = _load(row["capabilities"], [])
        out["cancel"] = bool(row["cancel"])
        return out

    def list_runs(self, limit: int = 100) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT run_id FROM runs ORDER BY created DESC LIMIT ?",
                (max(1, int(limit)),)).fetchall()
        return [r for r in (self.get_run(row["run_id"]) for row in rows) if r]

    def update_run(self, run_id: str, **fields):
        allowed = {"status", "started", "finished", "cancel", "result",
                   "error", "stop_reason", "usage", "updated", "updated_at"}
        sets, vals = [], []
        for key, value in fields.items():
            if key == "updated_at":
                key = "updated"
            if key not in allowed:
                continue
            if key in ("result", "usage"):
                value = _j(value)
            elif key == "cancel":
                value = 1 if value else 0
            sets.append(f"{key}=?")
            vals.append(value)
        if not sets:
            return
        if "updated" not in fields and "updated_at" not in fields:
            sets.append("updated=?")
            vals.append(time.time())
        vals.append(run_id)
        with self._lock, self._conn:
            self._conn.execute(
                f"UPDATE runs SET {', '.join(sets)} WHERE run_id=?", vals)

    def request_cancel(self, run_id: str) -> bool:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE runs SET cancel=1, updated=? WHERE run_id=?",
                (time.time(), run_id))
            return cur.rowcount > 0

    def upsert_step(self, run_id: str, idx: int, **fields):
        allowed = {"kind", "name", "status", "input", "output", "error",
                   "started", "finished", "attempt", "digest",
                   "approval_token"}
        unknown = [key for key in fields if key not in allowed]
        if unknown:
            raise LoopError("invalid_request",
                            f"unknown step field: {unknown[0]!r}")
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM steps WHERE run_id=? AND idx=?",
                (run_id, idx)).fetchone()
            now = time.time()
            if row is None:
                kind = fields.get("kind", "step")
                name = fields.get("name", "")
                status = fields.get("status", "pending")
                inp = _j(fields.get("input")) if "input" in fields else None
                self._conn.execute(
                    "INSERT INTO steps(run_id,idx,kind,name,status,input,"
                    "output,error,started,finished,attempt,digest,"
                    "approval_token) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (run_id, idx, kind, name, status, inp,
                     _j(fields.get("output")) if "output" in fields else None,
                     fields.get("error"),
                     fields.get("started") or now,
                     fields.get("finished"),
                     int(fields.get("attempt") or 1),
                     fields.get("digest"),
                     fields.get("approval_token")))
            else:
                sets, vals = [], []
                for key, value in fields.items():
                    if key not in allowed:
                        raise LoopError(
                            "invalid_request",
                            f"unknown step field: {key!r}")
                    if key in ("input", "output"):
                        value = _j(value)
                    sets.append(f"{key}=?")
                    vals.append(value)
                if sets:
                    vals += [run_id, idx]
                    self._conn.execute(
                        f"UPDATE steps SET {', '.join(sets)} "
                        f"WHERE run_id=? AND idx=?", vals)

    def get_step(self, run_id: str, idx: int) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM steps WHERE run_id=? AND idx=?",
                (run_id, idx)).fetchone()
        return self._step_dict(row) if row else None

    def get_steps(self, run_id: str) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM steps WHERE run_id=? ORDER BY idx",
                (run_id,)).fetchall()
        return [self._step_dict(r) for r in rows]

    @staticmethod
    def _step_dict(row) -> Dict[str, Any]:
        out = dict(row)
        out["input"] = _load(row["input"], None)
        out["output"] = _load(row["output"], None)
        return out

    def append_event(self, run_id: str, type_: str,
                     data: Optional[Dict] = None) -> int:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO events(run_id,ts,type,data) VALUES (?,?,?,?)",
                (run_id, time.time(), type_, _j(data or {})))
            return int(cur.lastrowid)

    def get_events(self, run_id: str, after: int = 0,
                   limit: int = 1000) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE run_id=? AND id>? "
                "ORDER BY id ASC LIMIT ?",
                (run_id, max(0, int(after)), max(1, int(limit)))).fetchall()
        return [{"id": r["id"], "ts": r["ts"], "type": r["type"],
                 "data": _load(r["data"], {})} for r in rows]

    def set_checkpoint(self, run_id: str, state: Dict[str, Any]):
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO checkpoints(run_id,state,updated) "
                "VALUES (?,?,?)", (run_id, _j(state), time.time()))

    def get_checkpoint(self, run_id: str) -> Dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT state FROM checkpoints WHERE run_id=?",
                (run_id,)).fetchone()
        return _load(row["state"], {}) if row else {}

    # -- approvals --------------------------------------------------------
    def create_approval(self, run_id: str, step_index: Optional[int],
                        kind: str, payload: Dict[str, Any], *,
                        ttl: float = 300.0, callback_url: Optional[str] = None
                        ) -> Dict[str, Any]:
        token = "ap_" + secrets.token_urlsafe(18)
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO approvals(token,run_id,step_index,kind,payload,"
                "status,created,expires,callback_url) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (token, run_id, step_index, kind, _j(payload), "pending",
                 now, now + max(1.0, float(ttl)), callback_url))
        return self.get_approval(token)

    def get_approval(self, token: str) -> Optional[Dict[str, Any]]:
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM approvals WHERE token=?", (token,)).fetchone()
            if row is None:
                return None
            if row["status"] == "pending" and float(row["expires"]) < now:
                with self._conn:
                    self._conn.execute(
                        "UPDATE approvals SET status='expired' "
                        "WHERE token=? AND status='pending'", (token,))
                row = self._conn.execute(
                    "SELECT * FROM approvals WHERE token=?",
                    (token,)).fetchone()
        out = dict(row)
        out["payload"] = _load(row["payload"], {})
        out["result"] = _load(row["result"], None)
        return out

    def list_approvals(self, status: Optional[str] = None,
                       limit: int = 100) -> List[Dict[str, Any]]:
        self.cleanup()
        with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT token FROM approvals WHERE status=? "
                    "ORDER BY created DESC LIMIT ?",
                    (status, max(1, int(limit)))).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT token FROM approvals ORDER BY created DESC "
                    "LIMIT ?", (max(1, int(limit)),)).fetchall()
        return [a for a in (self.get_approval(r["token"]) for r in rows) if a]

    def decide_approval(self, token: str, approved: bool, by: str = "",
                        note: str = "") -> Dict[str, Any]:
        now = time.time()
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT * FROM approvals WHERE token=?", (token,)).fetchone()
            if row is None:
                raise LoopError("not_found", "unknown approval token",
                                status=404)
            status = row["status"]
            if status == "pending" and float(row["expires"]) < now:
                self._conn.execute(
                    "UPDATE approvals SET status='expired' WHERE token=?",
                    (token,))
                status = "expired"
            if status == "pending":
                new_status = "approved" if approved else "rejected"
                self._conn.execute(
                    "UPDATE approvals SET status=?, decided_by=?, "
                    "decided_at=?, note=? WHERE token=? AND status='pending'",
                    (new_status, str(by or "operator")[:120], now,
                     str(note or "")[:500], token))
        return self.get_approval(token)

    # -- per-run capability tokens ---------------------------------------
    def create_token(self, run_id: str, scope: Iterable[str] = ("read",),
                     ttl: float = 7 * 86400) -> str:
        token = "rt_" + secrets.token_urlsafe(24)
        now = time.time()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO run_tokens(token_hash,run_id,scope,created,"
                "expires) VALUES (?,?,?,?,?)",
                (_sha(token), run_id, _j(list(scope)), now,
                 now + max(60.0, float(ttl))))
        return token

    def verify_token(self, run_id: str, token: Optional[str],
                     capability: Optional[str] = None) -> bool:
        if not token or not isinstance(token, str):
            return False
        now = time.time()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM run_tokens WHERE token_hash=? AND run_id=?",
                (_sha(token), run_id)).fetchone()
        if row is None or row["revoked"] or float(row["expires"]) < now:
            return False
        if capability is None:
            return True
        scope = _load(row["scope"], [])
        return capability in scope or "write" in scope or "*" in scope

    def revoke_tokens(self, run_id: str):
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE run_tokens SET revoked=1 WHERE run_id=?", (run_id,))


# ── response shaping and validation ───────────────────────────────────────

def compact_menu(metas: Iterable[Any], detail: str = "compact"
                 ) -> List[Dict[str, Any]]:
    """Stable, token-efficient tool descriptions for agent contexts."""
    detail = (detail or "compact").lower()
    out = []
    for m in metas or []:
        args = getattr(m, "args", None) or {}
        if detail == "compact":
            props = {}
            for name, spec in args.items():
                if not isinstance(spec, dict):
                    continue
                if not spec.get("required", True) and spec.get("default") is None:
                    continue
                item = {"type": spec.get("type", "string")}
                if spec.get("values") is not None:
                    item["enum"] = list(spec["values"])[:12]
                if spec.get("pattern"):
                    item["pattern"] = spec["pattern"]
                if spec.get("min") is not None or spec.get("max") is not None:
                    item["minimum"] = spec.get("min")
                    item["maximum"] = spec.get("max")
                if spec.get("description"):
                    item["description"] = str(spec["description"])[:120]
                props[name] = item
            desc = str(getattr(m, "description", "") or "")[:160]
            entry = {
                "name": m.name,
                "description": desc,
                "triggers": list(getattr(m, "triggers", None) or [])[:3],
                "args": props,
                "write": bool(getattr(m, "write", False)),
                "confirm": bool(getattr(m, "confirm", False)),
                "profile": "compact",
            }
        else:
            entry = {
                "name": m.name,
                "description": getattr(m, "description", ""),
                "triggers": list(getattr(m, "triggers", None) or []),
                "args": args,
                "write": bool(getattr(m, "write", False)),
                "confirm": bool(getattr(m, "confirm", False)),
                "profile": "full",
            }
        out.append(entry)
    return out


def tool_bundle(metas: Iterable[Any], names: Optional[Iterable[str]] = None,
                detail: str = "compact") -> Dict[str, Any]:
    """Task-scoped tool bundle: a filtered compact/full menu for one task."""
    metas = list(metas or [])
    available = {getattr(m, "name", ""): m for m in metas}
    wanted = None
    if names is not None:
        if isinstance(names, str):
            names = [x.strip() for x in names.split(",") if x.strip()]
        wanted = []
        for raw in names:
            name = str(raw).strip()
            if not name:
                continue
            if name not in available:
                raise LoopError("not_found", f"unknown probe: {name}",
                                status=404)
            if name not in wanted:
                wanted.append(name)
    selected = ([available[n] for n in wanted] if wanted is not None
                else metas)
    entries = compact_menu(selected, detail=detail)
    encoded = json.dumps(entries, ensure_ascii=False, default=str)
    return {
        "ok": True, "detail": detail,
        "names": [getattr(m, "name", "") for m in selected],
        "count": len(entries), "tools": entries,
        "token_estimate": max(1, len(encoded) // 4),
        "bytes": len(encoded.encode()),
        "scope": "task",
    }


def validate_request(inst, body: Dict[str, Any]) -> Dict[str, Any]:
    """Validate a question or explicit probe call WITHOUT executing anything."""
    if not isinstance(body, dict):
        raise LoopError("invalid_request", "body must be an object")
    router = getattr(inst, "router", inst)
    if "probe" in body:
        name = body.get("probe")
        if not isinstance(name, str) or not name.strip():
            raise LoopError("invalid_request", "probe must be a non-empty string")
        meta = next((m for m in router.metas if m.name == name), None)
        if meta is None:
            raise LoopError("not_found", f"unknown probe: {name}", status=404)
        args = body.get("args") or {}
        if not isinstance(args, dict):
            raise LoopError("invalid_request", "args must be an object")
        from .probe import validate_args
        errors = validate_args(meta, args, lenient=False)
        missing = []
        for aname, spec in (getattr(meta, "args", None) or {}).items():
            if (spec.get("required", True) and spec.get("default") is None
                    and aname not in args):
                missing.append({"name": aname, "type": spec.get("type",
                                                                "string"),
                                "description": spec.get("description") or ""})
        return {
            "ok": True, "valid": not errors, "kind": "probe",
            "probe": meta.name, "args": args, "errors": errors,
            "missing_args": missing,
            "requires_approval": bool(getattr(meta, "write", False)
                                      or getattr(meta, "confirm", False)),
            "write": bool(getattr(meta, "write", False)),
            "confirm": bool(getattr(meta, "confirm", False)),
            "would_run": not errors and not getattr(meta, "write", False),
        }
    question = body.get("question")
    if not isinstance(question, str) or not question.strip():
        raise LoopError("invalid_request",
                        "provide 'question' or 'probe' + 'args'")
    dry = router.dry_run(question.strip())
    from .agentic import refusal_contract
    refusal = None
    if not dry.get("would_answer"):
        refusal = refusal_contract({
            "refusal_reason": dry.get("refusal_reason"),
            "scores": dry.get("scores") or [],
            "suggestions": dry.get("suggestions") or []})
    pmeta = next((m for m in router.metas
                  if m.name == dry.get("probe")), None)
    requires = bool(pmeta is not None and (
        getattr(pmeta, "write", False) or getattr(pmeta, "confirm", False)))
    return {
        "ok": True, "valid": bool(dry.get("would_answer")),
        "kind": "question", "question": question,
        "would_answer": bool(dry.get("would_answer")),
        "would_run": bool(dry.get("would_answer")) and not requires,
        "would": dry.get("would"), "probe": dry.get("probe"),
        "refusal_reason": dry.get("refusal_reason"),
        "missing_args": [],
        "scores": dry.get("scores") or [],
        "candidates": dry.get("candidates") or [],
        "refusal": refusal,
        "requires_approval": requires,
    }


def _encode_cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(
        json.dumps({"o": int(offset)}).encode()).decode().rstrip("=")


def _decode_cursor(cursor: Optional[str]) -> int:
    if not cursor:
        return 0
    try:
        pad = "=" * (-len(str(cursor)) % 4)
        data = json.loads(base64.urlsafe_b64decode(
            str(cursor) + pad).decode())
        return max(0, int(data.get("o", 0)))
    except Exception:                                      # noqa: BLE001
        raise LoopError("invalid_request", "invalid cursor") from None


def _project(value: Any, fields: List[str]) -> Any:
    if isinstance(value, list):
        out = []
        for item in value:
            if isinstance(item, dict):
                out.append({k: item[k] for k in fields if k in item})
            else:
                out.append(item)
        return out
    if isinstance(value, dict):
        return {k: value[k] for k in fields if k in value}
    return value


def shape_results(results: Any, *, fields: Optional[Iterable[str]] = None,
                  limit: Optional[int] = None,
                  cursor: Optional[str] = None) -> Tuple[Any, Dict[str, Any]]:
    """Project/paginate a result payload; returns (results, metadata)."""
    meta: Dict[str, Any] = {}
    value = results
    fields_list = None
    if fields:
        if isinstance(fields, str):
            fields = [x.strip() for x in fields.split(",") if x.strip()]
        fields_list = [str(x) for x in fields if str(x)]
        if len(fields_list) > 100:
            raise LoopError("invalid_request", "too many fields requested")
        value = _project(value, fields_list)
        meta["fields"] = fields_list
    offset = _decode_cursor(cursor)
    if isinstance(value, list):
        total = len(value)
        if offset:
            value = value[offset:]
        if limit is not None and len(value) > limit:
            value = value[:limit]
            meta["truncated"] = {
                "why": "row_limit", "next_cursor": _encode_cursor(
                    offset + limit), "total": total,
            }
        elif offset and total > offset + len(value):
            meta["truncated"] = {
                "why": "row_limit", "next_cursor": _encode_cursor(
                    offset + len(value)), "total": total,
            }
    return value, meta


def response_cost(env: Dict[str, Any], *, rows: int = 0,
                  result_bytes: int = 0, cached: bool = False) -> Dict:
    return {
        "latency_ms": env.get("latency_ms"),
        "rows": rows,
        "result_bytes": result_bytes,
        "cached": bool(cached or env.get("cached")
                       or env.get("probe_cached")),
        "mode": env.get("mode"),
        "probe": env.get("probe"),
        "menu_version": env.get("menu_version"),
        "gate_version": env.get("gate_version"),
    }


def apply_response_options(out: Dict[str, Any], env: Dict[str, Any],
                           options: Dict[str, Any]) -> Dict[str, Any]:
    """Apply detail/fields/limit/cursor/explain_cost to an API/MCP ask reply."""
    detail = str(options.get("detail") or "full").lower()
    if detail not in ("auto", "compact", "full"):
        raise LoopError("invalid_request",
                        "detail must be auto, compact or full")
    fields = options.get("fields")
    limit = options.get("limit")
    if limit is not None:
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            raise LoopError("invalid_request", "limit must be an integer")
        if limit < 1 or limit > 1000:
            raise LoopError("invalid_request",
                            "limit must be between 1 and 1000")
    cursor = options.get("cursor")
    if "results" in out and out.get("results") is not None:
        shaped, smeta = shape_results(out["results"], fields=fields,
                                      limit=limit, cursor=cursor)
        out["results"] = shaped
        if smeta.get("truncated"):
            out["truncated"] = smeta["truncated"]
        elif smeta.get("fields"):
            out["fields"] = smeta["fields"]
    if options.get("explain_cost"):
        rows = len(out.get("results")) if isinstance(out.get("results"), list) \
            else 1 if out.get("results") is not None else 0
        rb = len(json.dumps(out.get("results"), default=str,
                            ensure_ascii=False).encode())
        out["cost"] = response_cost(env, rows=rows, result_bytes=rb)
    if detail == "compact":
        keep = {"ok", "instance", "probe", "mode", "refusal_reason",
                "results", "truncated", "fields", "cost", "refusal",
                "request_id", "next_actions", "hint"}
        out = {k: v for k, v in out.items() if k in keep}
        out["detail"] = "compact"
    return out


# ── plan normalisation / validation ───────────────────────────────────────

def _template_keys(value: Any) -> List[str]:
    found = []
    if isinstance(value, str):
        for m in TEMPLATE_RE.finditer(value):
            found.append(m.group(1))
    elif isinstance(value, dict):
        for v in value.values():
            found.extend(_template_keys(v))
    elif isinstance(value, list):
        for v in value:
            found.extend(_template_keys(v))
    return found


def _resolve_templates(value: Any, context: Dict[str, Any]) -> Any:
    if isinstance(value, str):
        def sub(m):
            step, path = m.group(1), m.group(2)
            if step not in context:
                raise LoopError("template_error",
                                f"template references unknown step {step!r}")
            cur = context[step]
            for key in path.split("."):
                if isinstance(cur, dict) and key in cur:
                    cur = cur[key]
                elif isinstance(cur, list) and key.isdigit() \
                        and int(key) < len(cur):
                    cur = cur[int(key)]
                else:
                    raise LoopError(
                        "template_error",
                        f"template path {step}.{path} was not found")
            return cur
        return TEMPLATE_RE.sub(lambda m: str(sub(m)), value)
    if isinstance(value, dict):
        return {k: _resolve_templates(v, context) for k, v in value.items()}
    if isinstance(value, list):
        return [_resolve_templates(v, context) for v in value]
    return value


def _has_template(value: Any) -> bool:
    return bool(_template_keys(value))


def _required_missing(meta, args: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for name, spec in (getattr(meta, "args", None) or {}).items():
        if not isinstance(spec, dict):
            continue
        if spec.get("required", True) and spec.get("default") is None \
                and name not in args:
            out.append({"name": name, "type": spec.get("type", "string"),
                        "description": spec.get("description") or ""})
    return out


def _normalize_step(inst, raw: Any, errors: List[str],
                    risks: List[Dict[str, Any]],
                    missing: List[Dict[str, Any]]) -> Dict[str, Any]:
    router = getattr(inst, "router", inst)
    if not isinstance(raw, dict):
        errors.append("step must be an object")
        return {"kind": "invalid"}
    if "parallel" in raw:
        subs = raw.get("parallel")
        if not isinstance(subs, list) or not subs:
            errors.append("parallel step needs a non-empty 'parallel' list")
            return {"kind": "invalid"}
        out = {"kind": "parallel", "steps": []}
        for sub in subs:
            norm = _normalize_step(inst, sub, errors, risks, missing)
            if norm.get("kind") in ("write", "undo", "parallel"):
                errors.append(
                    "parallel steps are for independent READ fan-out; "
                    "write/undo/nested-parallel steps must run sequentially")
            elif norm.get("kind") == "probe" and norm.get("probe"):
                meta = next((m for m in router.metas
                             if m.name == norm["probe"]), None)
                if meta is not None and (getattr(meta, "write", False)
                                         or getattr(meta, "confirm", False)):
                    errors.append(
                        "parallel steps cannot include write/confirm probes")
            out["steps"].append(norm)
        return out
    kind = str(raw.get("kind") or "").lower().strip()
    if not kind:
        if "write" in raw:
            kind = "write"
        elif "undo" in raw:
            kind = "undo"
        elif "probe" in raw:
            kind = "probe"
        elif "ask" in raw or "question" in raw:
            kind = "ask"
    if kind == "ask":
        question = raw.get("question", raw.get("ask"))
        if not isinstance(question, str) or not question.strip():
            errors.append("ask step needs a non-empty 'question'")
            return {"kind": "invalid"}
        step = {"kind": "ask", "question": question.strip(),
                "retry": max(0, min(3, int(raw.get("retry") or 0)))}
        if not _has_template(question):
            dry = router.dry_run(question)
            step["goal_preview"] = {
                "would": dry.get("would"),
                "would_answer": bool(dry.get("would_answer")),
                "probe": dry.get("probe"),
                "refusal_reason": dry.get("refusal_reason"),
                "scores": dry.get("scores") or [],
            }
            if not dry.get("would_answer") and dry.get("refusal_reason"):
                risks.append({
                    "kind": "ask_refusal",
                    "reason": dry.get("refusal_reason"),
                    "hint": "validate the question or supply missing inputs "
                            "before running",
                })
                if dry.get("refusal_reason") == "args_not_extractable":
                    scores = dry.get("scores") or []
                    if scores:
                        top = next((m for m in router.metas
                                    if m.name == scores[0].get("probe")), None)
                        if top is not None:
                            for item in _required_missing(top, {}):
                                missing.append({"step": 0, "probe": top.name,
                                                **item})
        return step
    if kind in ("probe", "write"):
        name = str(raw.get("probe") or raw.get("write") or "").strip()
        if not name:
            errors.append(f"{kind} step needs a probe name")
            return {"kind": "invalid"}
        meta = next((m for m in router.metas if m.name == name), None)
        if meta is None:
            errors.append(f"unknown probe: {name}")
            return {"kind": "invalid"}
        if kind == "write" and not getattr(meta, "write", False):
            errors.append(f"{name!r} is not a write probe")
            return {"kind": "invalid"}
        if kind == "probe" and getattr(meta, "write", False):
            errors.append(f"{name!r} is a write probe; use kind='write'")
            return {"kind": "invalid"}
        args = raw.get("args") or {}
        if not isinstance(args, dict):
            errors.append(f"{name}: args must be an object")
            args = {}
        unknown = [k for k in args
                   if k not in (getattr(meta, "args", None) or {})]
        if unknown:
            errors.append(f"{name}: unknown argument(s): {', '.join(unknown)}")
        m = _required_missing(meta, args)
        for item in m:
            missing.append({"probe": name, **item})
        if not _has_template(args) and not m:
            from .probe import validate_args
            for err in validate_args(meta, args, lenient=True):
                errors.append(f"{name}: {err}")
        step = {"kind": kind, "probe": name, "args": args,
                "retry": max(0, min(3, int(raw.get("retry") or 0)))}
        if kind == "write":
            step["apply"] = bool(raw.get("apply", True))
            risks.append({"kind": "approval_required", "probe": name,
                          "reason": "write probe requires plan + approval"})
        if getattr(meta, "confirm", False):
            risks.append({"kind": "approval_required", "probe": name,
                          "reason": "confirm probe requires approval"})
        return step
    if kind == "undo":
        name = str(raw.get("probe") or "").strip()
        plan_id = raw.get("undo")
        if not name or not isinstance(plan_id, str) or not plan_id:
            errors.append("undo step needs probe and undo(plan_id)")
            return {"kind": "invalid"}
        if not any(m.name == name for m in router.metas):
            errors.append(f"unknown probe: {name}")
            return {"kind": "invalid"}
        return {"kind": "undo", "probe": name, "undo": plan_id,
                "reason": str(raw.get("reason") or "agent loop undo")}
    errors.append(f"unknown step kind: {kind!r}")
    return {"kind": "invalid"}


def _count_steps(steps: List[Dict[str, Any]]) -> int:
    n = 0
    for step in steps:
        if step.get("kind") == "parallel":
            n += _count_steps(step.get("steps") or [])
        else:
            n += 1
    return n


def normalize_plan(inst, spec: Any) -> Dict[str, Any]:
    """Validate and normalize a goal/steps specification into a stored plan."""
    if not isinstance(spec, dict):
        raise LoopError("invalid_request", "plan spec must be a JSON object")
    router = getattr(inst, "router", inst)
    goal = spec.get("goal")
    raw_steps = spec.get("steps")
    errors: List[str] = []
    risks: List[Dict[str, Any]] = []
    missing: List[Dict[str, Any]] = []
    if raw_steps is None:
        if isinstance(goal, str) and goal.strip():
            raw_steps = [{"kind": "ask", "question": goal.strip()}]
        else:
            raise LoopError("invalid_request",
                            "plan needs 'steps' or a non-empty 'goal'")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise LoopError("invalid_request", "'steps' must be a non-empty list")
    if len(raw_steps) > 50:
        raise LoopError("invalid_request", "too many steps (max 50)")
    steps = []
    for i, raw in enumerate(raw_steps):
        step = _normalize_step(inst, raw, errors, risks, missing)
        raw_deps = raw.get("depends_on") if isinstance(raw, dict) else None
        if raw_deps is not None:
            if not isinstance(raw_deps, list):
                errors.append(f"step {i}: depends_on must be a list")
                step["depends_on"] = []
            else:
                parsed_deps = []
                for x in raw_deps:
                    if isinstance(x, bool):
                        errors.append(
                            f"step {i}: depends_on entry {x!r} must be an "
                            "integer")
                        continue
                    try:
                        parsed_deps.append(int(x))
                    except (TypeError, ValueError):
                        errors.append(
                            f"step {i}: depends_on entry {x!r} must be an "
                            "integer")
                step["depends_on"] = parsed_deps
        elif step.get("kind") != "invalid":
            # Template keys are names like step_0 / step_0.field; the
            # dependency index is the integer suffix.
            deps = sorted({int(k.split("_", 1)[1].split(".")[0])
                           for k in _template_keys(raw)
                           if k.startswith("step_")
                           and k.split("_", 1)[1].split(".")[0].isdigit()})
            if deps:
                step["depends_on"] = deps
        steps.append(step)
    # validate dependency references (forward refs are invalid)
    for idx, step in enumerate(steps):
        for dep in step.get("depends_on") or []:
            if dep < 0 or dep >= len(steps) or dep >= idx:
                errors.append(
                    f"step {idx}: depends_on {dep} must reference an earlier "
                    f"step")
    calls = _count_steps(steps)
    budget = dict(DEFAULT_BUDGET)
    raw_budget = spec.get("budget") or {}
    if isinstance(raw_budget, dict):
        for key in DEFAULT_BUDGET:
            if key in raw_budget:
                try:
                    val = raw_budget[key]
                    budget[key] = (float(val) if key in
                                   ("max_cost", "max_wall_ms") else int(val))
                except (TypeError, ValueError):
                    errors.append(f"budget.{key} must be numeric")
    if budget["max_steps"] < 1 or budget["max_tool_calls"] < 1 \
            or budget["max_wall_ms"] < 1 or budget["max_cost"] < 0 \
            or budget["max_duplicates"] < 1 or budget["max_failures"] < 1 \
            or budget["stagnation_repeats"] < 2:
        errors.append("budget values must be positive and consistent")
    parallel_flag = any(s.get("kind") == "parallel" for s in steps)
    raw_tools = spec.get("tools") if "tools" in spec else spec.get(
        "tool_bundle")
    tools = None
    if raw_tools is not None:
        if isinstance(raw_tools, str):
            raw_tools = [x.strip() for x in raw_tools.split(",") if x.strip()]
        if not isinstance(raw_tools, list) or not raw_tools or not all(
                isinstance(x, str) and x.strip() for x in raw_tools):
            errors.append("tools must be a non-empty list of probe names")
            tools = []
        else:
            meta_names = {m.name for m in router.metas}
            for t in raw_tools:
                if t.strip() not in meta_names:
                    errors.append(f"tools: unknown probe: {t.strip()}")
            tools = sorted({t.strip() for t in raw_tools})
        if tools:
            def _iter_steps(items):
                for it in items:
                    if it.get("kind") == "parallel":
                        yield from _iter_steps(it.get("steps") or [])
                    else:
                        yield it
            for sidx, it in enumerate(_iter_steps(steps)):
                if it.get("probe") and it.get("kind") in (
                        "probe", "write", "undo") and it["probe"] not in tools:
                    errors.append(
                        f"step {sidx}: probe {it['probe']!r} is outside the "
                        "plan's task-scoped tools bundle")
    callback_url = None
    raw_cb = spec.get("callback_url")
    if raw_cb is not None:
        if isinstance(raw_cb, str) and len(raw_cb.strip()) <= 2048:
            from urllib.parse import urlparse
            parsed = urlparse(raw_cb.strip())
            if (parsed.scheme in ("http", "https") and parsed.netloc
                    and not parsed.username and not parsed.password):
                callback_url = raw_cb.strip()
        if callback_url is None:
            errors.append("callback_url must be an http(s) URL without "
                          "embedded credentials")
    approval_ttl = 300.0
    if "approval_ttl" in spec and spec.get("approval_ttl") is not None:
        try:
            approval_ttl = float(spec.get("approval_ttl"))
            if approval_ttl < 1.0 or approval_ttl > 86400.0:
                raise ValueError
        except (TypeError, ValueError):
            errors.append("approval_ttl must be between 1 and 86400 seconds")
            approval_ttl = 300.0
    normalized = {
        "goal": str(goal).strip() if isinstance(goal, str) else "",
        "steps": steps,
        "budget": budget,
        "parallel": parallel_flag,
        "on_failure": str(spec.get("on_failure") or "stop"),
        "capabilities": sorted(set(
            ["read"] + list(spec.get("capabilities") or []))),
        "tools": tools,
        "callback_url": callback_url,
        "approval_ttl": approval_ttl,
    }
    if normalized["on_failure"] not in ("stop", "continue"):
        errors.append("on_failure must be 'stop' or 'continue'")
    requires_approval = any(
        r.get("kind") == "approval_required" for r in risks) or any(
        s.get("kind") == "write" for s in steps)
    if any(s.get("kind") == "undo" for s in steps):
        normalized["capabilities"] = sorted(
            set(normalized["capabilities"] + ["write"]))
    if any(s.get("kind") == "write" for s in steps):
        normalized["capabilities"] = sorted(
            set(normalized["capabilities"] + ["write"]))
    spec_hash = _digest(normalized)
    plan_id = "lp_" + spec_hash
    out = {
        "plan_id": plan_id, "plan_version": LOOP_VERSION,
        "goal": normalized["goal"], "steps": steps,
        "budget": budget, "on_failure": normalized["on_failure"],
        "capabilities": normalized["capabilities"],
        "requires_approval": bool(requires_approval),
        "tools": tools, "callback_url": callback_url,
        "approval_ttl": approval_ttl,
        "risks": risks, "missing_inputs": missing,
        "estimate": {
            "steps": _count_steps(steps),
            "tool_calls": calls,
            "latency_ms": calls * 25,
            "note": "heuristic estimate; not a model promise",
        },
        "valid": not errors, "errors": errors,
        "spec_hash": spec_hash,
    }
    return out


# ── run manager ───────────────────────────────────────────────────────────

class AgentLoop:
    """Plan, run, approve, observe and resume agent loops for one instance."""

    def __init__(self, inst, instance_dir: str,
                 store: Optional[AgentLoopStore] = None,
                 confirm_store=None):
        self.inst = inst
        self.router = getattr(inst, "router", inst)
        self.instance_dir = os.path.abspath(instance_dir)
        self.store = store or AgentLoopStore(self.instance_dir)
        self._threads: Dict[str, threading.Thread] = {}
        self._lock = threading.Lock()
        self._confirm_store = confirm_store or getattr(
            self.router, "confirm_store", None)

    # -- plans ------------------------------------------------------------
    def plan(self, spec: Dict[str, Any], *, meta: Optional[Dict] = None
             ) -> Dict[str, Any]:
        plan = normalize_plan(self.inst, spec)
        self.store.save_plan(plan["plan_id"], plan, status="proposed",
                             meta=meta)
        stored = self.store.get_plan(plan["plan_id"]) or {}
        out = dict(plan)
        out["status"] = stored.get("status", "proposed")
        out["created"] = stored.get("created")
        out["updated"] = stored.get("updated")
        return out

    def get_plan(self, plan_id: str) -> Optional[Dict[str, Any]]:
        row = self.store.get_plan(plan_id)
        if row is None:
            return None
        plan = dict(row.get("spec") or {})
        plan.update({
            "plan_id": row["plan_id"], "status": row["status"],
            "created": row["created"], "updated": row["updated"],
            "approved_by": row.get("approved_by"),
            "approved_at": row.get("approved_at"),
        })
        return plan

    def edit_plan(self, plan_id: str, spec: Dict[str, Any]
                  ) -> Dict[str, Any]:
        old = self.store.get_plan(plan_id)
        if old is None:
            raise LoopError("not_found", f"unknown plan: {plan_id}",
                            status=404)
        new = normalize_plan(self.inst, spec)
        self.store.save_plan(new["plan_id"], new, status="proposed")
        if new["plan_id"] != plan_id:
            self.store.update_plan(plan_id, status="edited")
        out = dict(new)
        row = self.store.get_plan(new["plan_id"]) or {}
        out["status"] = row.get("status", "proposed")
        out["previous_plan_id"] = plan_id
        return out

    def validate_plan(self, spec: Dict[str, Any]) -> Dict[str, Any]:
        plan = normalize_plan(self.inst, spec)
        return {"ok": True, "valid": plan["valid"],
                "errors": plan["errors"], "risks": plan["risks"],
                "missing_inputs": plan["missing_inputs"],
                "requires_approval": plan["requires_approval"],
                "estimate": plan["estimate"],
                "capabilities": plan["capabilities"],
                "plan_id": plan["plan_id"]}

    def approve_plan(self, plan_id: str, *, approved: bool = True,
                     by: str = "") -> Dict[str, Any]:
        row = self.store.get_plan(plan_id)
        if row is None:
            raise LoopError("not_found", f"unknown plan: {plan_id}",
                            status=404)
        status = "approved" if approved else "rejected"
        self.store.update_plan(plan_id, status=status,
                               approved_by=str(by or "operator")[:120],
                               approved_at=time.time(), updated=time.time())
        return self.get_plan(plan_id)

    # -- runs -------------------------------------------------------------
    def _issue_token(self, run_id: str, capabilities: Iterable[str]) -> str:
        return self.store.create_token(
            run_id, scope=list(capabilities) + ["read"] if
            "write" in capabilities else ["read"])

    def start_run(self, *, plan_id: Optional[str] = None,
                  spec: Optional[Dict[str, Any]] = None,
                  agent_id: Optional[str] = None,
                  session_id: Optional[str] = None,
                  budget: Optional[Dict[str, Any]] = None,
                  capabilities: Optional[Iterable[str]] = None,
                  idempotency_key: Optional[str] = None,
                  wait: bool = False, meta: Optional[Dict] = None
                  ) -> Dict[str, Any]:
        if plan_id:
            row = self.store.get_plan(plan_id)
            if row is None:
                raise LoopError("not_found", f"unknown plan: {plan_id}",
                                status=404)
            plan = dict(row.get("spec") or {})
            plan["status"] = row["status"]
            if plan.get("valid") is False:
                raise LoopError(
                    "invalid_plan",
                    "plan is invalid: " + "; ".join(
                        plan.get("errors") or ["unknown validation error"]),
                    status=400, extra={"plan_id": plan_id})
            if plan.get("requires_approval") and row["status"] != "approved":
                raise LoopError(
                    "plan_not_approved",
                    f"plan {plan_id} requires approval before running",
                    status=409,
                    extra={"plan_id": plan_id, "status": row["status"]})
        elif spec is not None:
            normalized = normalize_plan(self.inst, spec)
            if budget and isinstance(budget, dict):
                normalized["budget"].update(
                    {k: v for k, v in budget.items()
                     if k in DEFAULT_BUDGET})
            self.store.save_plan(normalized["plan_id"], normalized,
                                 status="proposed")
            plan = normalized
            plan_id = normalized["plan_id"]
            if normalized.get("valid") is False:
                raise LoopError(
                    "invalid_plan",
                    "plan is invalid: " + "; ".join(
                        normalized.get("errors") or ["unknown validation error"]),
                    status=400, extra={"plan_id": plan_id})
            if normalized.get("requires_approval"):
                raise LoopError(
                    "plan_not_approved",
                    "this plan contains write/confirm steps; create the "
                    "plan and approve it before running",
                    status=409,
                    extra={"plan_id": plan_id,
                           "requires_approval": True})
            row = self.store.get_plan(plan_id) or {}
            plan["status"] = row.get("status", "proposed")
        else:
            raise LoopError("invalid_request",
                            "start_run needs plan_id or spec")
        if budget and isinstance(budget, dict):
            for key in DEFAULT_BUDGET:
                if key in budget:
                    try:
                        plan.setdefault("budget", {})[key] = (
                            float(budget[key]) if key in
                            ("max_cost", "max_wall_ms") else int(budget[key]))
                    except (TypeError, ValueError):
                        raise LoopError("invalid_request",
                                        f"budget.{key} must be numeric")
        caps = list(capabilities or plan.get("capabilities") or ["read"])
        required = set(plan.get("capabilities") or ["read"])
        if not required <= set(caps):
            raise LoopError(
                "write_capability_required",
                "this run needs write capability; read-only is the default",
                status=403,
                extra={"required": sorted(required)})
        key = None
        if idempotency_key:
            key = (f"run:{self.instance_dir}:{idempotency_key}")
            hit = self.store.idem_get(key)
            if hit is not None:
                out = dict(hit)
                out["replayed"] = True
                return out
        run_id = "run_" + uuid.uuid4().hex[:16]
        token = self._issue_token(run_id, caps)
        meta = dict(meta or {})
        if agent_id:
            meta["agent_id"] = agent_id
        if session_id:
            meta["session_id"] = session_id
        if plan_id:
            meta["plan_id"] = plan_id
        self.store.create_run(run_id, plan_id, plan.get("goal"),
                              plan, meta, caps, _sha(token))
        self.store.append_event(run_id, "run_created", {
            "plan_id": plan_id, "goal": plan.get("goal"),
            "steps": _count_steps(plan.get("steps") or []),
            "capabilities": caps})
        out = {"ok": True, "run_id": run_id, "plan_id": plan_id,
               "status": "queued", "run_token": token,
               "capabilities": caps, "created": time.time()}
        if key:
            self.store.idem_put(key, out)
        if wait:
            self._execute(run_id)
            out = {"ok": True, "run_id": run_id, "plan_id": plan_id,
                   "status": self.store.get_run(run_id)["status"],
                   "run_token": token, "capabilities": caps}
        else:
            self._spawn(run_id)
        return out

    def _spawn(self, run_id: str):
        with self._lock:
            existing = self._threads.get(run_id)
            if existing is not None and existing.is_alive():
                return False
            def worker():
                try:
                    self._execute(run_id)
                finally:
                    with self._lock:
                        self._threads.pop(run_id, None)
            th = threading.Thread(target=worker, daemon=True,
                                  name=f"neuralosd-agent-run-{run_id}")
            self._threads[run_id] = th
        th.start()
        return True

    def _context_from_checkpoint(self, cp: Dict[str, Any],
                                 steps: List[Dict[str, Any]]):
        context = dict(cp.get("context") or {})
        if not context:
            for st in steps:
                if st.get("status") in ("done", "applied", "planned",
                                        "undone") \
                        and st.get("output") is not None:
                    out = st["output"]
                    if st.get("status") in ("applied", "planned", "undone"):
                        val = out
                    else:
                        val = out.get("result") if isinstance(out, dict) \
                            and "result" in out else out
                    context[f"step_{st['idx']}"] = val
                    if st.get("name"):
                        context[st["name"]] = val
        return context

    def _execute(self, run_id: str):
        run = self.store.get_run(run_id)
        if run is None:
            return
        if run["status"] in ("cancelled", "running", "done", "failed"):
            return
        plan = run.get("spec") or {}
        steps = plan.get("steps") or []
        budget = dict(DEFAULT_BUDGET)
        budget.update(plan.get("budget") or {})
        callback_url = plan.get("callback_url")
        try:
            approval_ttl = float(plan.get("approval_ttl") or 300.0)
        except (TypeError, ValueError):
            approval_ttl = 300.0
        cp = self.store.get_checkpoint(run_id) or {}
        context = self._context_from_checkpoint(
            cp, self.store.get_steps(run_id))
        usage = {"steps": int(cp.get("steps") or 0),
                 "calls": int(cp.get("calls") or 0),
                 "cost": float(cp.get("cost") or 0.0),
                 "started": cp.get("started") or time.time()}
        seen = dict(cp.get("seen") or {})
        digests = list(cp.get("digests") or [])
        failures = int(cp.get("failures") or 0)
        self.store.update_run(run_id, status="running",
                              started=run.get("started") or time.time())
        self.store.append_event(run_id, "run_started", {})

        def persist():
            self.store.set_checkpoint(run_id, {
                "context": _mask(context), "steps": usage["steps"],
                "calls": usage["calls"], "cost": usage["cost"],
                "started": usage["started"], "seen": seen,
                "digests": digests[-10:], "failures": failures,
            })
            self.store.update_run(run_id, usage=usage)

        def stop(status: str, reason: str, error: Optional[str] = None):
            self.store.update_run(
                run_id, status=status, stop_reason=reason,
                error=error, finished=time.time(), usage=usage)
            self.store.append_event(run_id, "run_" + status, {
                "stop_reason": reason, "usage": usage,
                "error": error})

        def budget_stop(reason: str):
            stop("failed", reason,
                 f"loop guardrail stopped the run: {reason}")
            return True

        # Execute a flat step list; parallel groups are expanded in place.
        flat: List[Tuple[int, Dict[str, Any]]] = []
        for idx, step in enumerate(steps):
            if step.get("kind") == "parallel":
                for j, sub in enumerate(step.get("steps") or []):
                    flat.append(((idx + 1) * 1000 + j,
                                 {**sub, "_parent": idx, "_sub": j}))
            else:
                flat.append((idx, step))

        # Collect parallel groups so they execute concurrently instead of
        # being flattened sequentially.
        parallel_groups: Dict[int, List[Tuple[int, Dict[str, Any]]]] = {}
        for _idx, _st in flat:
            if "_parent" in _st:
                parallel_groups.setdefault(_st["_parent"], []).append(
                    (_idx, _st))

        def _exec_parallel_sub(sub_idx: int, sub_step: Dict[str, Any]):
            """Run one independent READ step; returns a result dict."""
            from .agentic import refusal_contract as _rc
            from .hitl import ConfirmRequired as _CR
            from .router import NoResults as _NR
            cur = self.store.get_run(run_id)
            if cur.get("cancel"):
                return {"idx": sub_idx, "kind": sub_step.get("kind"),
                        "name": str(sub_step.get("probe") or
                                    sub_step.get("question") or "step"),
                        "status": "cancelled", "output": None,
                        "error": None, "stop_reason": "cancelled",
                        "started": time.time(), "finished": time.time(),
                        "input": sub_step}
            kind = sub_step.get("kind")
            name = str(sub_step.get("probe") or
                       sub_step.get("question") or kind)
            started = time.time()
            status, output, error = "done", None, None
            call_key = None
            try:
                resolved = _resolve_templates(sub_step, context)
                if kind == "ask":
                    q = str(resolved.get("question") or "")
                    call_key = "ask:" + " ".join(q.lower().split())
                    retry = int(sub_step.get("retry") or 0)
                    last_exc, env = None, None
                    for attempt in range(retry + 1):
                        try:
                            env = self.inst.ask(q)
                            last_exc = None
                            break
                        except Exception as exc:       # noqa: BLE001
                            last_exc = exc
                            if isinstance(exc, (_NR, _CR)) or attempt >= retry:
                                break
                    if isinstance(last_exc, _NR):
                        env_ref = getattr(last_exc, "envelope", {}) or {}
                        output = {"status": "refused",
                                  "refusal_reason": env_ref.get(
                                      "refusal_reason"),
                                  "refusal": _rc(env_ref),
                                  "probe": env_ref.get("probe")}
                        status = "refused"
                        error = env_ref.get("error")
                    elif isinstance(last_exc, _CR):
                        raise LoopError("confirm_requires_approval",
                                        "parallel step needs approval")
                    elif last_exc is not None:
                        raise last_exc
                    elif isinstance(env, dict):
                        _allowed = plan.get("tools")
                        if _allowed is not None and env.get(
                                "probe") not in _allowed:
                            output = {
                                "status": "refused",
                                "refusal_reason": "tool_not_in_bundle",
                                "refusal": {
                                    "code": "tool_not_in_bundle",
                                    "retryable": False,
                                    "hint": "the question routed to a tool "
                                            "outside this task's bundle",
                                    "next_actions": ["edit_plan"],
                                    "probe": env.get("probe")},
                                "probe": env.get("probe")}
                            status = "refused"
                            error = "tool_not_in_bundle"
                        else:
                            output = {"status": "done",
                                      "probe": env.get("probe"),
                                      "mode": env.get("mode"),
                                      "result": env.get("results")}
                            if env.get("discarded"):
                                output["discarded"] = env.get("discarded")
                    else:
                        raise LoopError("step_error",
                                        "ask produced no envelope")
                elif kind == "probe":
                    pname = sub_step["probe"]
                    meta = next((m for m in self.router.metas
                                 if m.name == pname), None)
                    if meta is None:
                        raise LoopError("no_probe_matches",
                                        f"unknown probe: {pname}", status=404)
                    if getattr(meta, "write", False) or getattr(
                            meta, "confirm", False):
                        raise LoopError("write_requires_approval",
                                        f"{pname} cannot run in parallel")
                    args = resolved.get("args") or {}
                    call_key = "probe:" + pname + ":" + _j(args)
                    from .probe import normalize_args
                    args, errs = normalize_args(meta, args, lenient=False)
                    if errs:
                        raise LoopError("invalid_arguments", "; ".join(errs))
                    verdict = self.router.policy_verdict(pname, pname, args)
                    if verdict:
                        raise LoopError("policy_denied", verdict,
                                        extra={"rule_id": str(verdict)})
                    raw = self._call_with_retry(
                        lambda: meta.function(**args),
                        int(sub_step.get("retry") or 0))
                    output = {"status": "done", "result": _mask(_cap(raw))}
                    status = "done"
                else:
                    raise LoopError("invalid_plan",
                                    f"unsupported parallel step: {kind!r}")
            except Exception as exc:                   # noqa: BLE001
                from . import writes
                if isinstance(exc, LoopError):
                    code, message = exc.code, str(exc)
                elif isinstance(exc, writes.WriteRefused):
                    code, message = exc.reason, str(exc)
                else:
                    code, message = "step_error", (
                        f"{type(exc).__name__}: {str(exc)[:300]}")
                output = {"status": "failed", "error": message,
                          "code": code}
                if isinstance(exc, LoopError) and exc.extra:
                    output.update({k: v for k, v in exc.extra.items()
                                   if k in ("rule_id", "plan_id")})
                status, error = "failed", message
            return {"idx": sub_idx, "kind": kind, "name": name,
                    "status": status, "output": output, "error": error,
                    "call_key": call_key, "started": started,
                    "finished": time.time(), "input": sub_step}

        def _run_parallel_group(parent_idx: int,
                                subs: List[Tuple[int, Dict[str, Any]]]):
            nonlocal failures
            from concurrent.futures import ThreadPoolExecutor
            if usage["steps"] + len(subs) > budget["max_steps"]:
                budget_stop("budget_steps"); return True
            if usage["calls"] + len(subs) > budget["max_tool_calls"]:
                budget_stop("budget_calls"); return True
            elapsed_ms = (time.time() - usage["started"]) * 1000.0
            if elapsed_ms > budget["max_wall_ms"]:
                budget_stop("budget_wall_time"); return True
            if float(budget["max_cost"]) > 0 and \
                    usage["cost"] + len(subs) > float(budget["max_cost"]):
                budget_stop("budget_cost"); return True
            # Duplicate check inside workers is serialized by checking the
            # seen map before submission; keys are deterministic.
            def worker(pair):
                sidx, sst = pair
                kind = sst.get("kind")
                sname = str(sst.get("probe") or sst.get("question") or kind)
                resolved_for_key = None
                try:
                    r = _resolve_templates(sst, context)
                    if kind == "ask":
                        key = "ask:" + " ".join(str(
                            r.get("question") or "").lower().split())
                    elif kind == "probe":
                        key = "probe:" + sname + ":" + _j(
                            r.get("args") or {})
                    else:
                        key = None
                    resolved_for_key = key
                except Exception:                       # noqa: BLE001
                    resolved_for_key = None
                with parallel_lock:
                    if resolved_for_key is not None:
                        if seen.get(resolved_for_key, 0) >= int(
                                budget["max_duplicates"]):
                            return {"idx": sidx, "kind": kind, "name": sname,
                                    "status": "failed", "error":
                                    f"duplicate call refused: {sname}",
                                    "output": {"status": "failed",
                                               "code": "duplicate_call"},
                                    "stop_reason": "duplicate_call",
                                    "started": time.time(),
                                    "finished": time.time(),
                                    "input": sst}
                        seen[resolved_for_key] = seen.get(
                            resolved_for_key, 0) + 1
                return _exec_parallel_sub(sidx, sst)
            with ThreadPoolExecutor(max_workers=min(8, len(subs))) as pool:
                results = list(pool.map(worker, subs))
            results.sort(key=lambda r: r["idx"])
            for r in results:
                if r.get("stop_reason") == "cancelled":
                    stop("cancelled", "cancelled")
                    return True
                if r.get("stop_reason") == "duplicate_call":
                    self.store.upsert_step(
                        run_id, r["idx"], kind=r.get("kind"),
                        name=str(r.get("name")), status="failed",
                        output=r.get("output"), error=r.get("error"),
                        started=r["started"], finished=r["finished"],
                        attempt=1)
                    stop("failed", "duplicate_call", r.get("error"))
                    return True
                sidx, status = r["idx"], r["status"]
                output, error = r.get("output"), r.get("error")
                digest = _digest(output) if output is not None else None
                if status == "failed" or status == "refused":
                    failures += 1
                    if failures >= int(budget["max_failures"]):
                        self.store.upsert_step(
                            run_id, sidx, kind=r.get("kind"),
                            name=str(r.get("name")), status=status,
                            input=_mask(r.get("input")), output=output,
                            error=error, started=r["started"],
                            finished=r["finished"], attempt=1,
                            digest=digest)
                        usage["steps"] += 1
                        usage["calls"] += 1
                        usage["cost"] += 1.0
                        persist()
                        stop("failed", "circuit_breaker",
                             f"{failures} consecutive failures")
                        return True
                else:
                    failures = 0
                    if digest is not None and digests and digests[-1] == digest:
                        if len(digests) >= int(budget["stagnation_repeats"]):
                            self.store.upsert_step(
                                run_id, sidx, kind=r.get("kind"),
                                name=str(r.get("name")), status=status,
                                input=_mask(r.get("input")), output=output,
                                error="stagnation detected",
                                started=r["started"],
                                finished=r["finished"], attempt=1,
                                digest=digest)
                            usage["steps"] += 1
                            usage["calls"] += 1
                            usage["cost"] += 1.0
                            persist()
                            stop("failed", "stagnation",
                                 "identical parallel results")
                            return True
                    digests.append(digest)
                if status in ("done", "applied") and output is not None:
                    val = output.get("result", output) \
                        if isinstance(output, dict) else output
                    context[f"step_{sidx}"] = val
                    if r.get("name"):
                        context[str(r["name"])] = val
                    group_ctx = context.setdefault(
                        f"step_{parent_idx}", {})
                    if isinstance(group_ctx, dict):
                        group_ctx[str(sidx)] = val
                        group_ctx[str(r.get("name"))] = val
                self.store.upsert_step(
                    run_id, sidx, kind=r.get("kind"),
                    name=str(r.get("name")), status=status,
                    input=_mask(r.get("input")), output=output,
                    error=error, started=r["started"],
                    finished=r["finished"], attempt=1, digest=digest)
                usage["steps"] += 1
                usage["calls"] += 1
                usage["cost"] += 1.0
                persist()
                self.store.append_event(run_id, "step_finished", {
                    "step": sidx, "kind": r.get("kind"),
                    "name": str(r.get("name")), "status": status,
                    "error": error, "digest": digest,
                    "parallel_group": parent_idx})
                if status == "failed" and plan.get("on_failure") != "continue":
                    stop("failed", "step_failed", error or "step failed")
                    return True
            return False

        parallel_lock = threading.Lock()
        executed = 0
        for idx, step in flat:
            if "_parent" in step:
                if step.get("_sub") != 0:
                    continue
                parent = step.get("_parent")
                if _run_parallel_group(parent,
                                       parallel_groups.get(parent, [])):
                    return
                continue
            cur = self.store.get_run(run_id)
            if cur.get("cancel") or cur.get("status") == "cancelled":
                stop("cancelled", "cancelled")
                return
            existing = self.store.get_step(run_id, idx)
            if existing and existing.get("status") in (
                    "done", "refused", "applied", "planned", "undone",
                    "rejected", "failed", "skipped"):
                if existing.get("status") in ("done", "applied", "planned",
                                              "undone", "refused", "skipped"):
                    continue
                # failed steps can be retried by resume; fall through
            existing_approval = None
            if existing and existing.get("status") == "waiting_approval":
                token = existing.get("approval_token")
                approval = self.store.get_approval(token) if token else None
                if approval is None or approval["status"] == "pending":
                    self.store.update_run(
                        run_id, status="waiting_approval", updated=time.time())
                    return
                if approval["status"] in ("expired", "rejected"):
                    self.store.upsert_step(
                        run_id, idx, status="rejected",
                        error=f"approval {approval['status']}",
                        finished=time.time())
                    stop("failed", f"approval_{approval['status']}",
                         f"approval {approval['status']}")
                    return
                existing_approval = approval
                # approved: execute the pending action now below
            step = dict(step)
            kind = step.get("kind")
            name = step.get("probe") or step.get("question") or kind
            if kind == "invalid":
                stop("failed", "invalid_plan", "plan contains invalid steps")
                return
            elapsed_ms = (time.time() - usage["started"]) * 1000.0
            if usage["steps"] >= budget["max_steps"]:
                budget_stop("budget_steps"); return
            if usage["calls"] >= budget["max_tool_calls"]:
                budget_stop("budget_calls"); return
            if elapsed_ms > budget["max_wall_ms"]:
                budget_stop("budget_wall_time"); return
            if float(budget["max_cost"]) > 0 and \
                    usage["cost"] >= float(budget["max_cost"]):
                budget_stop("budget_cost"); return
            try:
                resolved = _resolve_templates(step, context)
            except LoopError as exc:
                self.store.upsert_step(
                    run_id, idx, kind=kind, name=str(name),
                    status="failed", error=str(exc),
                    started=time.time(), finished=time.time())
                stop("failed", exc.code, str(exc))
                return
            # Duplicate-call guardrail: derive a stable call key.
            call_key = None
            output = None
            digest = None
            started = time.time()
            status = "done"
            error = None
            try:
                if kind == "ask":
                    q = str(resolved.get("question") or "")
                    call_key = "ask:" + " ".join(q.lower().split())
                    if seen.get(call_key, 0) >= int(budget["max_duplicates"]):
                        _msg = f"duplicate call refused: {q[:120]}"
                        self.store.upsert_step(
                            run_id, idx, kind=kind, name=str(name),
                            status="failed", input=_mask(step),
                            output={"status": "failed",
                                    "code": "duplicate_call"},
                            error=_msg, started=started,
                            finished=time.time(), attempt=1)
                        stop("failed", "duplicate_call", _msg)
                        return
                    seen[call_key] = seen.get(call_key, 0) + 1
                    if existing_approval is not None:
                        payload = existing_approval.get("payload") or {}
                        pname = payload.get("probe")
                        pargs = payload.get("args") or {}
                        pmeta = next((m for m in self.router.metas
                                      if m.name == pname), None)
                        if pmeta is None:
                            raise LoopError("no_probe_matches",
                                            f"approved probe {pname!r} is no "
                                            "longer in the menu")
                        if getattr(pmeta, "write", False):
                            from . import writes
                            out = writes.apply(
                                pmeta, pargs, self.instance_dir,
                                plan_id=payload.get("plan_id") or None,
                                question=plan.get("goal") or "",
                                policy_hooks=self.router.policy_hooks)
                            if out.get("error") or not out.get("applied"):
                                raise LoopError(
                                    "write_failed",
                                    out.get("error") or "write did not apply")
                            output = {"status": "applied",
                                      "probe": pmeta.name,
                                      "plan_id": out.get("plan_id"),
                                      "target": out.get("target"),
                                      "result": _mask(_cap(out.get("result")))}
                            status = "applied"
                        else:
                            try:
                                norm, _moved = self.router._normalize(q)
                            except Exception:              # noqa: BLE001
                                norm = q
                            env = self.router._execute_confirmed(
                                pmeta, pargs, q, norm,
                                uuid.uuid4().hex[:12])
                            if env.get("mode") == "refused":
                                raise LoopError(
                                    env.get("refusal_reason") or "refused",
                                    env.get("error") or "confirmed probe "
                                    "refused")
                            output = {"status": "done", "probe": pmeta.name,
                                      "mode": env.get("mode"),
                                      "result": env.get("results")}
                            status = "done"
                    else:
                        retry = int(step.get("retry") or 0)
                        last_exc = None
                        env = None
                        for attempt in range(retry + 1):
                            try:
                                env = self.inst.ask(q)
                                last_exc = None
                                break
                            except Exception as exc:       # noqa: BLE001
                                from .hitl import ConfirmRequired
                                from .router import NoResults
                                last_exc = exc
                                if isinstance(exc, (NoResults,
                                                    ConfirmRequired)):
                                    break
                                if attempt >= retry:
                                    break
                        from .hitl import ConfirmRequired as _CR
                        from .router import NoResults as _NR
                        from .agentic import refusal_contract as _rc
                        if isinstance(last_exc, _CR):
                            exc = last_exc
                            token = self.store.create_approval(
                                run_id, idx, "confirm", {
                                    "probe": exc.probe_name,
                                    "args": getattr(exc, "args", {}) or {},
                                    "plan_id": getattr(exc, "plan_id", ""),
                                    "question": q,
                                    "reason": getattr(exc, "reason", "")},
                                ttl=approval_ttl,
                                callback_url=callback_url)
                            self.store.upsert_step(
                                run_id, idx, kind=kind, name=exc.probe_name,
                                status="waiting_approval",
                                input={"question": q}, started=started,
                                approval_token=token["token"])
                            self.store.update_run(
                                run_id, status="waiting_approval",
                                updated=time.time(), usage=usage)
                            self.store.append_event(
                                run_id, "approval_requested", {
                                    "token": token["token"],
                                    "step": idx, "kind": "confirm",
                                    "probe": exc.probe_name})
                            return
                        if isinstance(last_exc, _NR):
                            exc = last_exc
                            env_ref = getattr(exc, "envelope", {}) or {}
                            output = {
                                "status": "refused",
                                "refusal_reason": env_ref.get("refusal_reason"),
                                "refusal": _rc(env_ref),
                                "probe": env_ref.get("probe"),
                            }
                            status = "refused"
                            error = env_ref.get("error")
                        elif last_exc is not None:
                            raise last_exc
                        elif isinstance(env, dict):
                            _allowed = plan.get("tools")
                            if _allowed is not None and env.get(
                                    "probe") not in _allowed:
                                output = {
                                    "status": "refused",
                                    "refusal_reason": "tool_not_in_bundle",
                                    "refusal": {
                                        "code": "tool_not_in_bundle",
                                        "retryable": False,
                                        "hint": "the question routed to a "
                                                "tool outside this task's "
                                                "bundle",
                                        "next_actions": ["edit_plan"],
                                        "probe": env.get("probe")},
                                    "probe": env.get("probe"),
                                }
                                status = "refused"
                                error = "tool_not_in_bundle"
                            else:
                                output = {
                                    "status": "done",
                                    "probe": env.get("probe"),
                                    "mode": env.get("mode"),
                                    "result": env.get("results"),
                                }
                                status = "done"
                                if env.get("discarded"):
                                    output["discarded"] = env.get("discarded")
                        else:
                            raise LoopError("step_error",
                                            "ask produced no envelope")
                elif kind == "probe":
                    name = step["probe"]
                    meta = next((m for m in self.router.metas
                                 if m.name == name), None)
                    if meta is None:
                        raise LoopError("no_probe_matches",
                                        f"unknown probe: {name}", status=404)
                    args = resolved.get("args") or {}
                    call_key = "probe:" + name + ":" + _j(args)
                    if seen.get(call_key, 0) >= int(budget["max_duplicates"]):
                        _msg = f"duplicate call refused: {name}"
                        self.store.upsert_step(
                            run_id, idx, kind=kind, name=str(name),
                            status="failed", input=_mask(step),
                            output={"status": "failed",
                                    "code": "duplicate_call"},
                            error=_msg, started=started,
                            finished=time.time(), attempt=1)
                        stop("failed", "duplicate_call", _msg)
                        return
                    seen[call_key] = seen.get(call_key, 0) + 1
                    if getattr(meta, "write", False):
                        raise LoopError("write_requires_approval",
                                        f"{name} is a write probe; use a "
                                        "write step")
                    if getattr(meta, "confirm", False) and \
                            not (existing_approval is not None
                                 and existing_approval.get("status")
                                 == "approved"):
                        token = self.store.create_approval(
                            run_id, idx, "confirm", {
                                "probe": meta.name, "args": args,
                                "question": name},
                            ttl=approval_ttl,
                            callback_url=callback_url)
                        self.store.upsert_step(
                            run_id, idx, kind=kind, name=name,
                            status="waiting_approval",
                            input={"args": args}, started=started,
                            approval_token=token["token"])
                        self.store.update_run(
                            run_id, status="waiting_approval",
                            updated=time.time(), usage=usage)
                        self.store.append_event(
                            run_id, "approval_requested", {
                                "token": token["token"], "step": idx,
                                "kind": "confirm", "probe": name})
                        return
                    from .probe import normalize_args
                    args, errors = normalize_args(meta, args, lenient=False)
                    if errors:
                        raise LoopError("invalid_arguments",
                                        "; ".join(errors))
                    verdict = self.router.policy_verdict(name, name, args)
                    if verdict:
                        raise LoopError("policy_denied", verdict,
                                        extra={"rule_id": str(verdict)})
                    try:
                        raw = self._call_with_retry(
                            lambda: meta.function(**args),
                            int(step.get("retry") or 0))
                    except ModuleNotFoundError as exc:
                        raise LoopError("missing_module", str(exc))
                    raw = _mask(_cap(raw))
                    output = {"status": "done", "result": raw}
                    status = "done"
                elif kind == "write":
                    name = step["probe"]
                    meta = next((m for m in self.router.metas
                                 if m.name == name), None)
                    if meta is None or not getattr(meta, "write", False):
                        raise LoopError("write_illegal",
                                        f"{name!r} is not a write probe")
                    args = resolved.get("args") or {}
                    call_key = "write:" + name + ":" + _j(args)
                    if seen.get(call_key, 0) >= int(budget["max_duplicates"]):
                        _msg = f"duplicate call refused: {name}"
                        self.store.upsert_step(
                            run_id, idx, kind=kind, name=str(name),
                            status="failed", input=_mask(step),
                            output={"status": "failed",
                                    "code": "duplicate_call"},
                            error=_msg, started=started,
                            finished=time.time(), attempt=1)
                        stop("failed", "duplicate_call", _msg)
                        return
                    seen[call_key] = seen.get(call_key, 0) + 1
                    from . import writes
                    plan_out = writes.plan(
                        meta, args, self.instance_dir,
                        question=plan.get("goal") or "",
                        policy_hooks=self.router.policy_hooks)
                    existing_plan_id = None
                    if existing_approval is not None:
                        existing_plan_id = (existing_approval.get("payload")
                                            or {}).get("plan_id")
                    if not step.get("apply", True):
                        output = {"status": "planned", "plan_id":
                                  plan_out["plan_id"],
                                  "state": plan_out["state"],
                                  "diff": plan_out.get("diff") or []}
                        status = "planned"
                    else:
                        approval = (self.store.get_approval(
                            existing.get("approval_token"))
                            if existing and existing.get("approval_token")
                            else None)
                        if approval is None or approval["status"] != "approved":
                            token = self.store.create_approval(
                                run_id, idx, "write", {
                                    "probe": name, "args": args,
                                    "plan_id": plan_out["plan_id"],
                                    "diff": plan_out.get("diff") or [],
                                    "risk_class": plan_out.get("risk_class"),
                                    "amount": plan_out.get("amount")},
                                ttl=approval_ttl,
                                callback_url=callback_url)
                            self.store.upsert_step(
                                run_id, idx, kind=kind, name=name,
                                status="waiting_approval",
                                input={"probe": name, "args": args},
                                started=started,
                                approval_token=token["token"])
                            self.store.update_run(
                                run_id, status="waiting_approval",
                                updated=time.time(), usage=usage)
                            self.store.append_event(
                                run_id, "approval_requested", {
                                    "token": token["token"], "step": idx,
                                    "kind": "write", "probe": name,
                                    "plan_id": plan_out["plan_id"]})
                            return
                        out = writes.apply(
                            meta, args, self.instance_dir,
                            plan_id=existing_plan_id or plan_out["plan_id"],
                            question=plan.get("goal") or "",
                            policy_hooks=self.router.policy_hooks)
                        if out.get("error") or not out.get("applied"):
                            raise LoopError(
                                "write_failed",
                                out.get("error") or "write did not apply")
                        output = {"status": "applied",
                                  "plan_id": out.get("plan_id"),
                                  "target": out.get("target"),
                                  "result": _mask(_cap(out.get("result")))}
                        status = "applied"
                elif kind == "undo":
                    name = step["probe"]
                    meta = next((m for m in self.router.metas
                                 if m.name == name), None)
                    if meta is None:
                        raise LoopError("no_probe_matches",
                                        f"unknown probe: {name}", status=404)
                    from . import writes
                    undo_plan = str(resolved.get("undo") or step["undo"])
                    out = writes.undo(meta, self.instance_dir,
                                      undo_plan,
                                      reason=str(step.get("reason") or
                                                 "agent loop undo"))
                    output = {"status": "undone", "plan_id":
                              undo_plan, "target": out.get("target")}
                    status = "undone"
                else:
                    raise LoopError("invalid_plan",
                                    f"unsupported step kind: {kind}")
            except Exception as exc:                       # noqa: BLE001
                from . import writes
                if isinstance(exc, LoopError):
                    code, message = exc.code, str(exc)
                elif isinstance(exc, writes.WriteRefused):
                    code, message = exc.reason, str(exc)
                else:
                    code, message = "step_error", (
                        f"{type(exc).__name__}: {str(exc)[:300]}")
                output = {"status": "failed", "error": message,
                          "code": code}
                if isinstance(exc, LoopError) and exc.extra:
                    output.update({k: v for k, v in exc.extra.items()
                                   if k in ("rule_id", "plan_id")})
                status = "failed"
                error = message
            finished = time.time()
            # context for dependent steps
            if status in ("done", "applied", "planned", "undone") \
                    and output is not None:
                if status in ("applied", "planned", "undone"):
                    val = output
                else:
                    val = output.get("result", output) \
                        if isinstance(output, dict) else output
                context[f"step_{idx}"] = val
                if step.get("probe"):
                    context[str(step["probe"])] = val
            if output is not None:
                digest = _digest(output)
            # stagnation / failure guardrails
            if status == "failed" or status == "refused":
                failures += 1
                digests.append(digest or status)
                if len(digests) > int(budget["stagnation_repeats"]):
                    digests = digests[-int(budget["stagnation_repeats"]):]
                if failures >= int(budget["max_failures"]):
                    self.store.upsert_step(
                        run_id, idx, kind=kind, name=str(name),
                        status=status, input=_mask(step), output=output,
                        error=error, started=started, finished=finished,
                        attempt=1, digest=digest)
                    usage["steps"] += 1
                    usage["calls"] += 1
                    usage["cost"] += 1.0
                    persist()
                    stop("failed", "circuit_breaker",
                         f"{failures} consecutive failures")
                    return
            else:
                failures = 0
                prev = None
                if digests:
                    prev = digests[-1]
                if digest is not None and prev == digest:
                    digests.append(digest)
                else:
                    digests = [digest] if digest else []
                need = int(budget["stagnation_repeats"])
                if need >= 2 and len(digests) >= need \
                        and len(set(digests[-need:])) == 1:
                    self.store.upsert_step(
                        run_id, idx, kind=kind, name=str(name),
                        status=status, input=_mask(step), output=output,
                        error="stagnation detected", started=started,
                        finished=finished, attempt=1, digest=digest)
                    usage["steps"] += 1
                    usage["calls"] += 1
                    usage["cost"] += 1.0
                    persist()
                    stop("failed", "stagnation",
                         f"{need} identical results in a row")
                    return
            self.store.upsert_step(
                run_id, idx, kind=kind, name=str(name), status=status,
                input=_mask(step), output=output, error=error,
                started=started, finished=finished, attempt=1,
                digest=digest)
            usage["steps"] += 1
            usage["calls"] += 1
            usage["cost"] += 1.0
            executed += 1
            persist()
            self.store.append_event(run_id, "step_finished", {
                "step": idx, "kind": kind, "name": str(name),
                "status": status, "error": error, "digest": digest})
            if status == "failed" and plan.get("on_failure") != "continue":
                stop("failed", "step_failed", error or "step failed")
                return
        # Completed — an unrecovered final refusal is not "done".
        try:
            final_steps = self.store.get_steps(run_id)
            if final_steps and final_steps[-1].get("status") == "refused":
                stop("failed", "step_refused",
                     final_steps[-1].get("error") or "final step refused")
                return
            self.store.update_run(
                run_id, status="done", stop_reason="completed",
                finished=time.time(), usage=usage,
                result={"steps": final_steps,
                        "usage": usage, "outputs": _mask(context)},
                updated=time.time())
            self.store.append_event(run_id, "run_done", {
                "usage": usage, "stop_reason": "completed"})
        except Exception:                                  # noqa: BLE001
            pass

    @staticmethod
    def _call_with_retry(fn: Callable[[], Any], retries: int):
        last = None
        for _ in range(max(0, retries) + 1):
            try:
                return fn()
            except Exception as exc:                       # noqa: BLE001
                last = exc
        if last is not None:
            raise last

    # -- observation / control -------------------------------------------
    def get_run(self, run_id: str) -> Dict[str, Any]:
        run = self.store.get_run(run_id)
        if run is None:
            raise LoopError("not_found", f"unknown run: {run_id}",
                            status=404)
        steps = self.store.get_steps(run_id)
        events = self.store.get_events(run_id)
        pending = [a for a in self.store.list_approvals()
                   if a.get("run_id") == run_id]
        run.pop("token_hash", None)
        run["steps"] = steps
        run["events_count"] = len(events)
        run["approvals"] = [public_approval(a) for a in pending]
        return run

    def events(self, run_id: str, after: int = 0) -> List[Dict[str, Any]]:
        if self.store.get_run(run_id) is None:
            raise LoopError("not_found", f"unknown run: {run_id}",
                            status=404)
        return self.store.get_events(run_id, after=after)

    def wait(self, run_id: str, timeout_ms: int = 5000) -> Dict[str, Any]:
        deadline = time.time() + max(0.0, float(timeout_ms) / 1000.0)
        while True:
            run = self.get_run(run_id)
            if run["status"] in TERMINAL_RUN_STATES:
                return run
            if time.time() >= deadline:
                return run
            time.sleep(0.02)

    def cancel(self, run_id: str, token: Optional[str] = None) -> Dict:
        self.require_token(run_id, token, "read")
        run = self.store.get_run(run_id)
        if run is None:
            raise LoopError("not_found", f"unknown run: {run_id}",
                            status=404)
        if run["status"] in TERMINAL_RUN_STATES:
            return self.get_run(run_id)
        self.store.request_cancel(run_id)
        if run["status"] in ("queued", "waiting_approval"):
            self.store.update_run(
                run_id, status="cancelled", stop_reason="cancelled",
                finished=time.time(), updated=time.time())
            self.store.append_event(run_id, "run_cancelled",
                                    {"stop_reason": "cancelled"})
        return self.get_run(run_id)

    def resume(self, run_id: str, token: Optional[str] = None,
               wait: bool = False) -> Dict:
        self.require_token(run_id, token, "read")
        run = self.store.get_run(run_id)
        if run is None:
            raise LoopError("not_found", f"unknown run: {run_id}",
                            status=404)
        if run["status"] == "done":
            return self.get_run(run_id)
        if run["status"] in ("queued", "running"):
            raise LoopError("run_active",
                            f"run is already {run['status']}",
                            status=409, extra={"run_id": run_id,
                                               "status": run["status"]})
        if run["status"] == "waiting_approval":
            pending = [a for a in self.store.list_approvals()
                       if a.get("run_id") == run_id
                       and a.get("status") == "pending"]
            if pending:
                raise LoopError("approval_pending",
                                "a pending approval must be decided first",
                                status=409)
        self.store.update_run(run_id, cancel=False, status="queued",
                              error=None, stop_reason=None,
                              updated=time.time())
        self.store.append_event(run_id, "run_resumed", {})
        if wait:
            self._execute(run_id)
            return self.get_run(run_id)
        self._spawn(run_id)
        return self.get_run(run_id)

    def decide_approval(self, token: str, approved: bool, by: str = "",
                        note: str = "") -> Dict[str, Any]:
        # Serialise decisions so two concurrent approvals can never both
        # observe "pending" and spawn the same run twice.
        with self._lock:
            approval = self.store.get_approval(token)
            if approval is None:
                raise LoopError("not_found", "unknown approval token",
                                status=404)
            if approval["status"] != "pending":
                raise LoopError("conflict",
                                f"approval is already {approval['status']}",
                                status=409,
                                extra={"approval": public_approval(approval)})
            run_id = approval.get("run_id")
            run = self.store.get_run(run_id) if run_id else None
            if approved and run_id:
                if run is None:
                    raise LoopError(
                        "conflict",
                        "approval has no live run to resume", status=409)
                if run["status"] != "waiting_approval":
                    raise LoopError(
                        "conflict",
                        f"run is {run['status']} and no longer waiting for "
                        "approval", status=409,
                        extra={"run_id": run_id, "status": run["status"]})
            row = self.store.decide_approval(token, approved, by=by,
                                             note=note)
            expected = "approved" if approved else "rejected"
            if row["status"] != expected:
                raise LoopError(
                    "conflict", f"approval is already {row['status']}",
                    status=409, extra={"approval": public_approval(row)})
            public = public_approval(row)
            if approved:
                if run_id:
                    self.store.update_run(run_id, status="queued",
                                          updated=time.time())
            else:
                if run_id and run is not None and \
                        run["status"] == "waiting_approval":
                    idx = row.get("step_index")
                    if idx is not None:
                        self.store.upsert_step(
                            run_id, int(idx), status="rejected",
                            error="approval rejected", finished=time.time())
                    self.store.update_run(
                        run_id, status="failed",
                        stop_reason="approval_rejected",
                        error="approval rejected", finished=time.time(),
                        updated=time.time())
                    self.store.append_event(run_id, "approval_rejected", {
                        "token": token, "by": by})
        if approved:
            self._fire_callback(row.get("callback_url"), {
                "event": "approval_approved", "approval": public})
            if run_id:
                self._spawn(run_id)
        else:
            self._fire_callback(row.get("callback_url"), {
                "event": "approval_rejected", "approval": public})
        return {"ok": True, "approval": public}

    @staticmethod
    def _fire_callback(url: Optional[str], payload: Dict[str, Any]):
        if not url or not isinstance(url, str):
            return
        try:
            from .urls import require_http_url
            url = require_http_url(url, "callback_url")
        except ValueError:
            return

        def run():
            try:
                data = json.dumps(payload, default=str).encode()
                req = urllib.request.Request(
                    url, data=data, method="POST",
                    headers={"Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=3).read()
            except Exception:                              # noqa: BLE001
                pass
        threading.Thread(target=run, daemon=True,
                         name="neuralosd-approval-callback").start()

    def require_token(self, run_id: str, token: Optional[str],
                      capability: str = "read"):
        run = self.store.get_run(run_id)
        if run is None:
            raise LoopError("not_found", f"unknown run: {run_id}",
                            status=404)
        if token is None:
            token = None
        if not self.store.verify_token(run_id, token, capability):
            raise LoopError("unauthorized",
                            "a valid X-Run-Token for this run is required",
                            status=403)

    def approvals(self, status: Optional[str] = None) -> List[Dict]:
        return [public_approval(a) for a in
                self.store.list_approvals(status=status)]

    def public_approval(self, token: str) -> Dict:
        row = self.store.get_approval(token)
        if row is None:
            raise LoopError("not_found", "unknown approval token",
                            status=404)
        return public_approval(row)


def public_approval(row: Dict[str, Any]) -> Dict[str, Any]:
    payload = row.get("payload") or {}
    if not isinstance(payload, dict):
        payload = {"value": payload}
    safe = {}
    for key, value in payload.items():
        if key == "args" and isinstance(value, dict):
            safe[key] = _mask(value)
        elif key in ("diff", "reason", "probe", "plan_id", "question",
                     "risk_class", "amount"):
            safe[key] = _mask(value)
        else:
            safe[key] = _mask(value)
    return {
        "token": row.get("token"), "run_id": row.get("run_id"),
        "step": row.get("step_index"), "kind": row.get("kind"),
        "status": row.get("status"), "created": row.get("created"),
        "expires": row.get("expires"), "decided_by": row.get("decided_by"),
        "decided_at": row.get("decided_at"), "note": row.get("note"),
        "payload": safe,
    }


def explain(inst_or_loop, ident: str) -> Dict[str, Any]:
    """Explain a run, approval, refusal/ask id or plan id from durable state."""
    loop = inst_or_loop if isinstance(inst_or_loop, AgentLoop) else None
    if loop is None:
        raise LoopError("invalid_request", "explain needs an AgentLoop")
    out = {"ok": True, "found": True, "id": ident, "kind": None,
           "explanation": None}
    if ident.startswith("run_"):
        try:
            out["run"] = loop.get_run(ident)
            out["kind"] = "run"
            out["explanation"] = (
                f"run {ident} is {out['run'].get('status')} "
                f"(stop_reason={out['run'].get('stop_reason')})")
            return out
        except LoopError:
            pass
    if ident.startswith("lp_"):
        plan = loop.get_plan(ident)
        if plan:
            out.update({"kind": "plan", "plan": plan,
                        "explanation": (f"plan {ident} is {plan.get('status')}; "
                                        f"{len(plan.get('steps') or [])} step(s)")
                        })
            return out
    if ident.startswith("ap_"):
        ap = loop.store.get_approval(ident)
        if ap:
            out.update({"kind": "approval", "approval": public_approval(ap),
                        "explanation": f"approval {ident} is {ap.get('status')}"})
            return out
    # Search the instance's ask audit ledger and API audit records.
    rows = []
    for name in ("ask_audit.jsonl", "audit.jsonl"):
        path = os.path.join(loop.instance_dir, name)
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict) and (
                            row.get("ask_id") == ident
                            or row.get("request_id") == ident
                            or row.get("plan_id") == ident
                            or row.get("event_id") == ident):
                        rows.append(row)
        except OSError:
            continue
    if rows:
        row = rows[-1]
        reason = row.get("refusal_reason")
        rec = dict(row)
        if reason:
            from .agentic import refusal_contract
            rec["refusal"] = refusal_contract(row)
        out.update({
            "kind": "refusal" if reason else "audit",
            "record": rec,
            "explanation": (rec.get("error") or
                            f"outcome={row.get('outcome')} "
                            f"probe={row.get('probe')}"),
            "next_actions": rec.get("refusal", {}).get("next_actions", [])
            if reason else [],
        })
        return out
    raise LoopError("not_found", f"no run, plan, approval or audit record "
                                  f"for {ident!r}", status=404)


def _trace_sanitize(value: Any) -> Any:
    """Recursively redact secrets/tokens/PII before a trace export."""
    secret_keys = {"token", "run_token", "token_hash", "approval_token",
                   "confirm_token", "password", "api_key", "authorization",
                   "secret"}
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if str(k).lower() in secret_keys:
                out[k] = "***masked***"
            else:
                out[k] = _trace_sanitize(v)
        return _mask(out)
    if isinstance(value, list):
        return [_trace_sanitize(v) for v in value]
    return value


def export_trace(loop: "AgentLoop", run_id: Optional[str] = None,
                 limit: int = 200) -> Dict[str, Any]:
    """Sanitized agent-readable trace export across loop runs and traces.

    Includes durable run timelines (steps/events/approval summaries) and
    MCP/ask trace episodes, with tokens/secrets/PII redacted. Safe to ship to
    an observability sink or hand back to an agent for self-diagnosis.
    """
    limit = max(1, min(int(limit or 200), 1000))
    runs = []
    if run_id:
        row = loop.store.get_run(run_id)
        if row is None:
            raise LoopError("not_found", f"unknown run: {run_id}", status=404)
        raw_runs = [loop.get_run(run_id)]
    else:
        listed = loop.store.list_runs(limit=limit)
        raw_runs = [loop.get_run(r["run_id"]) for r in listed]
    for run in raw_runs:
        rid = run.get("run_id")
        runs.append(_trace_sanitize({
            "run_id": rid,
            "plan_id": run.get("plan_id"),
            "status": run.get("status"),
            "stop_reason": run.get("stop_reason"),
            "error": run.get("error"),
            "created": run.get("created"),
            "started": run.get("started"),
            "finished": run.get("finished"),
            "usage": run.get("usage"),
            "capabilities": run.get("capabilities"),
            "steps": run.get("steps") or [],
            "events": loop.events(rid) if rid else [],
        }))
    traces = {}
    try:
        from .agentic import TraceStore
        store = TraceStore(loop.instance_dir)
        names = [run_id] if run_id else store.runs()[-limit:]
        for name in names:
            if name:
                traces[name] = _trace_sanitize(
                    store.read(name, limit=limit))
    except Exception:                          # noqa: BLE001
        traces = {}
    return {
        "ok": True, "trace_version": LOOP_VERSION,
        "run_id": run_id, "runs": runs, "traces": traces,
        "sanitized": True, "limit": limit,
        "truncated": len(raw_runs) >= limit and not run_id,
        "note": "tokens, secrets and PII are redacted; safe for export",
    }
