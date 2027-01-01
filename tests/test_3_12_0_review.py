"""3.12.0 code-review regressions: fail-closed plugins, state machines, API safety."""
import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from neuralosd import probe as probe_dec
from neuralosd import writes
from neuralosd._cmd._common import load_instance
from neuralosd.agentloop import (AgentLoop, LoopError, normalize_plan)
from neuralosd.api import ApiState, serve_api
from neuralosd.plugins import PluginError, PluginRecord, Registry
from neuralosd.plugins.manifest import PluginManifest
from neuralosd.plugins.enterprise import (HttpExporter, WebhookNotifier)
from neuralosd.plugins.loader import plugin_config
from neuralosd.plugins.manifest import tree_digest
from neuralosd.plugins.middleware import Pipeline
from neuralosd.router import NoResults

PIPELINE_SRC = '''\
from neuralosd.plugins.enterprise import RedactTransformer

def register(ctx):
    cfg = ctx.config or {}
    ctx.register_transformer("redact", RedactTransformer(keys=["note"]))
    if cfg.get("fail_transformer"):
        def bad(value, context):
            raise RuntimeError("transformer exploded")
        ctx.register_transformer("bad", bad)
    if cfg.get("fail_validator"):
        ctx.register_validator("bad", lambda *a: (_ for _ in ()).throw(
            RuntimeError("validator exploded")))
    if cfg.get("fail_policy"):
        ctx.register_policy_engine("bad", lambda req: (_ for _ in ()).throw(
            RuntimeError("policy exploded")))
    if cfg.get("fail_reload"):
        raise RuntimeError("reload exploded")
'''


def _inst_dir(tmp_path, plugins=None, probes_src=None):
    base = Path(tmp_path)
    base.mkdir(parents=True, exist_ok=True)
    d = base / "inst"
    n = 2
    while d.exists():
        d = base / f"inst{n}"
        n += 1
    d.mkdir()
    (d / "probes.py").write_text(probes_src or '''\
from neuralosd import probe

@probe(description="Rows", triggers=["rows"])
def rows():
    return {"rows": [{"note": "secret"}]}
''', encoding="utf-8")
    (d / "plugins.json").write_text(
        json.dumps({"plugins": plugins or []}), encoding="utf-8")
    return d


def _plugin_dir(tmp_path, name, source, kinds=("transformer",), **over):
    d = Path(tmp_path) / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.py").write_text(source, encoding="utf-8")
    manifest = {
        "schema": "neuralosd.plugin/2", "name": name, "version": "1.0.0",
        "plugin_api": "2", "kinds": list(kinds),
        "entrypoint": "plugin:register", "runtime": "inprocess",
    }
    manifest.update(over)
    (d / "neuralosd-plugin.json").write_text(json.dumps(manifest),
                                             encoding="utf-8")
    return d


# ── plugin registry / manifest / middleware ────────────────────────────────

def _record(name):
    return PluginRecord(PluginManifest(
        name=name, version="1.0.0", kinds=["probes"],
        entrypoint="plugin:register", path=None))

def test_registry_widget_error_is_clean_and_add_is_transactional():
    reg = Registry()
    rec = _record("w")
    with pytest.raises(PluginError) as exc:
        reg.register_widget(rec, {"title": "x"})
    assert "widget" in str(exc.value)

    p1 = probe_dec(description="a", triggers=["a"], name="dup_probe")(
        lambda: {"a": 1})
    p2 = probe_dec(description="b", triggers=["b"], name="dup_probe")(
        lambda: {"b": 2})
    reg.register_probe(_record("owner"), p1)
    bad = _record("bad")
    bad.probes = [p2]
    with pytest.raises(PluginError):
        reg.add(bad)
    assert "bad" not in reg.records
    assert "dup_probe" not in [getattr(f, "_probe").name for r in reg.records.values()
                               for f in r.probes if r.name == "bad"]


def test_plugin_tree_digest_rejects_symlinks(tmp_path):
    d = Path(tmp_path) / "p"
    d.mkdir()
    (d / "a.py").write_text("x = 1\n", encoding="utf-8")
    outside = Path(tmp_path) / "outside.py"
    outside.write_text("secret\n", encoding="utf-8")
    os.symlink(outside, d / "link.py")
    with pytest.raises(PluginError):
        tree_digest(str(d))


def test_middleware_fail_closed_on_veto_validator_policy():
    reg = Registry()
    rec = _record("p")
    rec.middlewares.append({"name": "v", "stage": "policy", "mode": "veto",
                            "priority": 0, "fn": lambda ctx: 1 / 0})
    reg.add(rec)
    pipe = Pipeline(reg)
    assert pipe.veto("policy", {}) == "plugin_error:policy"

    def bad_validator(*a):
        raise RuntimeError("boom")
    rec2 = _record("p2")
    reg.register_validator(rec2, "v", bad_validator)
    reg.add(rec2)
    assert Pipeline(reg).run_validators("q", "probe", {}) == \
        "plugin_validator_error"

    def bad_policy(req):
        raise RuntimeError("boom")
    rec3 = _record("p3")
    rec3.policy_engines.append(("pe", bad_policy))
    reg.add(rec3)
    assert Pipeline(reg).run_policy_engines({}) == "policy_engine_error"


def test_transformer_failure_refuses_answer_and_records_effect(tmp_path):
    plug = _plugin_dir(tmp_path, "boom", PIPELINE_SRC)
    d = _inst_dir(tmp_path, plugins=[{"path": str(plug), "enabled": True,
                                      "config": {"fail_transformer": True}}])
    inst = load_instance(str(d))
    with pytest.raises(NoResults) as exc:
        inst.ask("rows", use_cache=False)
    env = exc.value.envelope
    assert env["refusal_reason"] == "plugin_transform_failed"


def test_failing_policy_hook_and_validator_refuse(tmp_path):
    plug = _plugin_dir(tmp_path, "boom", PIPELINE_SRC)
    d = _inst_dir(tmp_path, plugins=[{"path": str(plug), "enabled": True}])
    inst = load_instance(str(d))
    inst.router.policy_hooks.append(lambda *a: (_ for _ in ()).throw(
        RuntimeError("hook exploded")))
    with pytest.raises(NoResults) as exc:
        inst.ask("rows", use_cache=False)
    assert exc.value.envelope["refusal_reason"] == "policy_error"

    meta = probe_dec(description="w", triggers=["w"], name="w",
                     write=True)(lambda: {"_target": "t"})
    meta = meta._probe
    wdir = tmp_path / "wdir"
    wdir.mkdir()
    with pytest.raises(writes.WriteRefused) as werr:
        writes.plan(meta, {}, str(wdir),
                    policy_hooks=[lambda *a: 1 / 0])
    assert werr.value.reason == "write_refused"
    assert "policy_error" in str(werr.value) or werr.value.reason == "policy_error"


def test_webhook_and_http_exporter_reject_file_urls(tmp_path):
    with pytest.raises(ValueError):
        WebhookNotifier("file:///etc/passwd")
    with pytest.raises(ValueError):
        HttpExporter("gopher://example.com/x")
    with pytest.raises(PluginError):
        WebhookNotifier("http://example.com", headers={"X-A": "a\r\nb"})


def test_plugin_fingerprint_changes_with_config_and_invalidates_cache(tmp_path):
    plug = _plugin_dir(tmp_path, "red", PIPELINE_SRC)
    cfg = {"plugins": [{"path": str(plug), "enabled": True,
                        "config": {"tag": "a"}}]}
    d = _inst_dir(tmp_path, plugins=cfg["plugins"])
    inst = load_instance(str(d))
    env = inst.ask("rows")
    assert env["results"][0]["rows"][0]["note"] == "[redacted]"
    fp1 = inst.router.plugin_fingerprint
    old_key = inst.router._key("rows")
    assert fp1

    # edit plugin config -> fingerprint and cache key change; old entry misses
    cfg["plugins"][0]["config"]["tag"] = "b"
    (d / "plugins.json").write_text(json.dumps(cfg), encoding="utf-8")
    inst2 = load_instance(str(d))
    fp2 = inst2.router.plugin_fingerprint
    assert fp2 and fp2 != fp1
    assert inst2.router._key("rows") != old_key
    assert inst2.router._cache_load(old_key) is None
    # the cache file now stores the new fingerprint and evicts the old entry
    env2 = inst2.ask("rows")
    assert env2["cached"] is False
    doc = json.loads((d / ".ask_cache.json").read_text(encoding="utf-8"))
    assert all(v.get("plugin_fingerprint") == fp2 for v in doc.values())


# ── writes state machine ───────────────────────────────────────────────────

def _write_probe(name="disable_user", undo=None, seen=None):
    def fn(user):
        return {"ok": True, "_target": user}
    probe = probe_dec(description="Disable user", triggers=["disable user"],
                      name=name, write=True, undo=undo,
                      args={"user": {"type": "string"}})(fn)
    return probe._probe


def test_undo_passes_stored_args_and_journals_undo_exception(tmp_path):
    calls = []

    def undo(target, reason):
        calls.append((target, reason))
    meta = _write_probe(undo=undo)
    p = writes.plan(meta, {"user": "u1"}, str(tmp_path))
    writes.apply(meta, {"user": "u1"}, str(tmp_path), plan_id=p["plan_id"])
    row = [r for r in writes.read_journal(str(tmp_path))
           if r["op"] == "apply"][0]
    assert row["args"]["user"] == "u1"
    out = writes.undo(meta, str(tmp_path), p["plan_id"], reason="cleanup")
    assert out["undone"] is True
    assert calls == [("u1", "cleanup")]
    assert writes.state_of(writes.read_journal(str(tmp_path)),
                           p["plan_id"]) == "undone"

    def bad_undo(target, reason):
        raise RuntimeError("undo failed")
    meta2 = _write_probe(name="disable_user2", undo=bad_undo)
    p2 = writes.plan(meta2, {"user": "u2"}, str(tmp_path))
    writes.apply(meta2, {"user": "u2"}, str(tmp_path), plan_id=p2["plan_id"])
    out2 = writes.undo(meta2, str(tmp_path), p2["plan_id"])
    assert out2["undone"] is False and "error" in out2
    assert writes.state_of(writes.read_journal(str(tmp_path)),
                           p2["plan_id"]) == "applied"


def test_plan_ttl_expiry_latest_plan_and_list_plans(monkeypatch, tmp_path):
    monkeypatch.setenv("NEURALOSD_PLAN_TTL", "10")
    meta = _write_probe()
    clock = [1000.0]
    rows = [{"op": "plan", "plan_id": "p1", "ts": clock[0], "probe": "x"}]
    assert writes.plan_expires_at(rows, "p1") == 1010.0
    rows.append({"op": "expire", "plan_id": "p1", "ts": 1015})
    rows.append({"op": "plan", "plan_id": "p1", "ts": 2000.0, "probe": "x"})
    assert writes.plan_expires_at(rows, "p1") == 2010.0
    assert writes.state_of(rows, "p1", now=2005.0) == "planned"

    # journal with an expired plan: list_plans reports expired
    p = writes.plan(meta, {"user": "old"}, str(tmp_path))
    jpath = Path(str(tmp_path)) / "write_journal.jsonl"
    lines = [json.loads(l) for l in jpath.read_text(encoding="utf-8").splitlines()]
    lines[0]["ts"] = time.time() - 100
    jpath.write_text("\n".join(json.dumps(r) for r in lines) + "\n",
                     encoding="utf-8")
    listed = [r for r in writes.list_plans(str(tmp_path))
              if r["plan_id"] == p["plan_id"]]
    assert listed and listed[0]["state"] == "expired"


def test_open_exceptions_ack_does_not_hide_later_exception(tmp_path):
    e1 = writes.record_exception(str(tmp_path), "p1", "probe", "first")
    first_ts = e1["ts"]
    writes.ack_exception(str(tmp_path), "p1", "op", "done")
    assert writes.open_exceptions(str(tmp_path)) == []
    e2 = {"op": "exception", "plan_id": "p1", "probe": "probe",
          "reason": "second", "ts": first_ts + 100000}
    with open(writes.exceptions_path(str(tmp_path)), "a",
              encoding="utf-8") as fh:
        fh.write(json.dumps(e2) + "\n")
    opened = writes.open_exceptions(str(tmp_path))
    assert [r["reason"] for r in opened] == ["second"]


# ── agent loop state machine ───────────────────────────────────────────────

def test_upsert_step_rejects_unknown_field(tmp_path):
    from neuralosd.agentloop import AgentLoopStore
    store = AgentLoopStore(str(tmp_path))
    for out in (store,):
        try:
            out.upsert_step("run1", 0, status="pending",
                            **{"status=? --": "x"})
        except LoopError as exc:
            assert exc.code == "invalid_request"
        else:
            raise AssertionError("unknown field accepted")


def test_normalize_plan_rejects_malformed_depends_on(tmp_path):
    d = _inst_dir(tmp_path)
    inst = load_instance(str(d))
    out = normalize_plan(inst, {
        "goal": "x",
        "steps": [
            {"kind": "ask", "question": "rows"},
            {"kind": "ask", "question": "rows", "depends_on": ["nope"]},
        ]})
    assert out["valid"] is False
    assert any("integer" in e for e in out["errors"])


def test_approval_cannot_resurrect_cancelled_run(tmp_path):
    probes = '''\
from neuralosd import probe

def _undo(target, reason):
    return {"undone": target}

@probe(description="Provision access", triggers=["provision access"],
       confirm=True, write=True, undo=_undo)
def provision_access():
    return {"ok": True, "_target": "usr-1"}
'''
    d = _inst_dir(tmp_path, probes_src=probes)
    inst = load_instance(str(d))
    loop = AgentLoop(inst, str(d))
    plan = loop.plan({"goal": "p", "steps": [
        {"kind": "write", "probe": "provision_access", "args": {}}]})
    loop.approve_plan(plan["plan_id"], approved=True)
    out = loop.start_run(plan_id=plan["plan_id"],
                         capabilities=["read", "write"], wait=True)
    run_id = out["run_id"]
    pending = [a for a in loop.approvals(status="pending")
               if a["run_id"] == run_id]
    assert pending
    loop.cancel(run_id, token=out["run_token"])
    with pytest.raises(LoopError) as exc:
        loop.decide_approval(pending[0]["token"], True)
    assert exc.value.code == "conflict"
    run = loop.get_run(run_id)
    assert run["status"] == "cancelled"


# ── API rollback / transport ───────────────────────────────────────────────

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _serve_instance(d):
    inst = load_instance(str(d))
    state = ApiState(d.name, str(d), inst)
    port = _free_port()
    threading.Thread(target=serve_api, kwargs={
        "instance_dirs": [str(d)], "states": [state], "host": "127.0.0.1",
        "port": port, "api_keys": ["testkey"], "quiet": True},
        daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(120):
        try:
            urllib.request.urlopen(base + "/healthz", timeout=1).read()
            break
        except Exception:
            time.sleep(0.05)
    return base, state


def _http(base, method, path, body=None):
    req = urllib.request.Request(
        base + path, data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer testkey"}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode() or "{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        return exc.code, json.loads(raw) if raw else {}


def test_plugin_patch_rolls_back_when_reload_fails(tmp_path):
    plug = _plugin_dir(tmp_path, "reloadboom", PIPELINE_SRC)
    d = _inst_dir(tmp_path, plugins=[{"path": str(plug), "enabled": True,
                                      "config": {"tag": "a"}}])
    base, state = _serve_instance(d)
    status, out = _http(base, "PATCH", "/v1/instances/inst/plugins/reloadboom",
                        {"config": {"fail_reload": True}})
    assert status == 400
    assert out.get("code") == "invalid_request"
    assert plugin_config(str(d))["plugins"][0]["config"] == {"tag": "a"}
    # the old plugin instance is still serving with the old config
    status2, listing = _http(base, "GET", "/v1/instances/inst/plugins")
    assert status2 == 200
    names = [r["name"] for r in listing.get("plugins", [])]
    assert "reloadboom" in names


def test_api_drains_unread_body_for_keep_alive(tmp_path):
    d = _inst_dir(tmp_path)
    base, _state = _serve_instance(d)
    port = int(base.rsplit(":", 1)[1])
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        req = ("GET /healthz HTTP/1.1\r\nHost: x\r\nContent-Length: 5\r\n\r\n"
               "hello"
               "GET /healthz HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        s.sendall(req.encode())
        data = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            data += chunk
    assert data.count(b"HTTP/1.1 200") == 2


def test_api_internal_error_does_not_leak_exception_text(tmp_path):
    d = _inst_dir(tmp_path)
    base, state = _serve_instance(d)
    # make a route handler blow up with a secret-looking message
    from neuralosd import api as api_mod
    handler_cls = api_mod.Handler
    orig_fn = handler_cls._h_instances
    def boom(self, params, body, query, rid):
        raise RuntimeError("TOP_SECRET_VALUE_123")
    handler_cls._h_instances = boom
    try:
        status, out = _http(base, "GET", "/v1/instances")
    finally:
        handler_cls._h_instances = orig_fn
    assert status == 500
    blob = json.dumps(out)
    assert "TOP_SECRET_VALUE_123" not in blob
