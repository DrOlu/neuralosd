"""Regression tests for the 3.11.33 audit pass.

Every case here pins a concrete bug fixed in the audit: a false positive or
false negative, an implicit state-machine hole, an argument/type edge, or a
cross-instance leak. Tests execute the real code paths rather than asserting
source text.
"""
import datetime
import io
import json
import os
import socket
import sys
import threading
import time
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from neuralosd import probe as probe_dec
from neuralosd import writes
from neuralosd._cmd._common import _cage_rows, load_instance
from neuralosd.instance import Instance
from neuralosd.oracles import check_answer, result_health
from neuralosd.probe import normalize_args, validate_args
from neuralosd.router import (NoResults, Router, extract_args, pii_policy)


def _probe(name, triggers, fn=None, **kw):
    fn = fn or (lambda **_kw: {"ok": True})
    fn.__name__ = name
    return probe_dec(description=kw.pop("description", name.replace("_", " ")),
                     triggers=list(triggers), name=name, **kw)(fn)


def _meta(name, args, fn=None):
    return _probe(name, [name.replace("_", " ")], fn, args=args)._probe


def _router(tmp_path, probes, **kw):
    return Router(probes=probes,
                  cache_file=str(tmp_path / ".ask_cache.json"),
                  audit_file=str(tmp_path / "ask_audit.jsonl"),
                  config_dir=str(tmp_path), **kw)


# ── probe argument validation / normalization ─────────────────────────────

def test_validate_args_checks_bounds_and_string_lengths():
    meta = _meta("p", {
        "n": {"type": "integer", "min": 1, "max": 5},
        "x": {"type": "number", "minimum": 0.5, "maximum": 2.5},
        "born": {"type": "boolean"},
        "s": {"type": "string", "minLength": 3, "maxLength": 5},
    })
    assert validate_args(meta, {"n": 3, "x": 1.5, "born": True,
                                "s": "abc"}) == []
    assert any("below minimum" in e for e in
               validate_args(meta, {"n": 0, "x": 1.5, "born": True,
                                    "s": "abc"}))
    assert any("above maximum" in e for e in
               validate_args(meta, {"n": 3, "x": 9, "born": True,
                                    "s": "abc"}))
    assert any("must be a boolean" in e for e in
               validate_args(meta, {"n": 3, "x": 1.5, "born": "yes",
                                    "s": "abc"}, lenient=False))
    assert any("shorter than" in e for e in
               validate_args(meta, {"n": 3, "x": 1.5, "born": True,
                                    "s": "ab"}))
    assert any("longer than" in e for e in
               validate_args(meta, {"n": 3, "x": 1.5, "born": True,
                                    "s": "abcdef"}))


def test_normalize_args_returns_trimmed_and_coerced_values():
    meta = _meta("p", {
        "n": {"type": "integer", "min": 1, "max": 10},
        "x": {"type": "number", "min": 0, "max": 10},
        "ok": {"type": "boolean"},
        "s": {"type": "string"},
    })
    args, errors = normalize_args(
        meta, {"n": " 5 ", "x": "2.5", "ok": "yes", "s": "  hi "},
        lenient=True)
    assert errors == []
    assert args == {"n": 5, "x": 2.5, "ok": True, "s": "hi"}
    # strict mode refuses coercion and reports rather than mutating
    _, errs = normalize_args(meta, {"n": "5", "x": 1, "ok": True, "s": "a"},
                             lenient=False)
    assert any("must be an integer" in e for e in errs)


# ── router: policy hooks, cache, learning, verification ───────────────────

def test_policy_hook_denies_read_probe_before_execution(tmp_path):
    fired = []

    def list_accounts():
        fired.append(1)
        return {"rows": [{"id": 1}]}

    r = _router(tmp_path, [_probe("list_accounts", ["list accounts"],
                                  list_accounts)])
    r.policy_hooks.append(
        lambda q, p, a: "policy_no_accounts" if p == "list_accounts" else None)
    with pytest.raises(NoResults) as exc:
        r.ask("list accounts", use_cache=False)
    assert exc.value.envelope["refusal_reason"] == "policy_no_accounts"
    assert fired == []


def test_policy_hook_denies_confirmed_probe_execution(tmp_path):
    fired = []

    def risky():
        fired.append(1)
        return {"ok": True}

    p = _probe("risky", ["risky"], risky, confirm=True)
    r = _router(tmp_path, [p])
    r.policy_hooks.append(lambda q, n, a: "policy_blocked")
    env = r._execute_confirmed(p._probe, {}, "risky", "risky", "ask-1")
    assert env["mode"] == "refused"
    assert env["refusal_reason"] == "policy_blocked"
    assert fired == []


def test_use_cache_false_bypasses_question_and_result_cache(tmp_path):
    fired = []

    def list_users():
        fired.append(1)
        return {"rows": [{"name": "a"}]}

    r = _router(tmp_path, [_probe("list_users", ["list users"], list_users)])
    assert r.ask("list users", use_cache=False)["probe"] == "list_users"
    r.ask("list users", use_cache=False)
    assert len(fired) == 2
    r.ask("list users")                       # cache was warmed by the clean run
    r.ask("list users")
    assert len(fired) == 2


def test_pii_policy_bypasses_both_question_and_result_caches(tmp_path):
    fired = []

    def list_people():
        fired.append(1)
        return {"rows": [{"name": "Jane", "email": "jane@acme.com"}]}

    p = _probe("list_people", ["list people"], list_people, pii=["email"])
    r = _router(tmp_path, [p])
    with pii_policy(False):
        e1 = r.ask("list people", use_cache=False)
        e2 = r.ask("list people", use_cache=False)
    assert len(fired) == 2
    assert e1["results"][0]["rows"][0]["email"] == "jane@acme.com"
    assert e2["results"][0]["rows"][0]["email"] == "jane@acme.com"


def test_dry_run_defers_to_model_when_no_probe_scores(tmp_path):
    called = []

    def fallback(question, metas):
        called.append(question)
        return None

    r = _router(tmp_path, [_probe("rows", ["show rows"],
                                  lambda: {"rows": []})],
                model_fallback=fallback)
    dr = r.dry_run("quantum entanglement statistics")
    assert dr["would"] == "defer_to_model"
    assert dr["would_answer"] is True
    assert called == []                       # dry_run never calls the model


def test_extract_args_enum_key_number_boolean_and_bounds():
    def f(period="november", region="north"):
        return {"period": period, "region": region}

    meta = _probe("f", ["show report"], f, args={
        "period": {"type": "enum", "enum": ["november", "december"]},
        "region": {"type": "enum", "enum": ["north", "south"],
                   "required": False},
    })._probe
    assert extract_args(meta, "show report for december") == {
        "period": "december"}
    assert extract_args(meta, "show report for december in south") == {
        "period": "december", "region": "south"}
    assert extract_args(meta, "show report") is None

    def gi(count=2):
        return {}

    meta_i = _probe("gi", ["find items"], gi, args={
        "count": {"type": "integer", "min": 2, "max": 4},
    })._probe
    assert extract_args(meta_i, "find items 3")["count"] == 3
    with pytest.raises(Exception):
        extract_args(meta_i, "find items 99")
    assert extract_args(meta_i, "find items") is None

    def gn(score=0.2):
        return {}

    meta_n = _probe("gn", ["find items"], gn, args={
        "score": {"type": "number", "min": 0.1, "max": 0.9,
                  "required": False, "default": 0.2},
    })._probe
    assert extract_args(meta_n, "find items 0.5")["score"] == 0.5
    assert extract_args(meta_n, "find items")["score"] == 0.2

    def gb(active=False):
        return {}

    meta_b = _probe("gb", ["find items"], gb, args={
        "active": {"type": "boolean", "required": False, "default": False},
    })._probe
    assert extract_args(meta_b, "find items true")["active"] is True
    assert extract_args(meta_b, "find items false")["active"] is False
    assert extract_args(meta_b, "find items")["active"] is False

def test_text_set_oracle_verifies_whole_list_not_first_item(tmp_path):
    d = tmp_path / "inst"
    d.mkdir()
    (d / "probes.py").write_text(
        "from neuralosd import probe\n"
        "@probe(description='regions', triggers=['list regions'])\n"
        "def regions():\n"
        "    return {'distinct': ['north', 'south'], 'count': 2}\n",
        encoding="utf-8")
    (d / "golden.json").write_text(json.dumps({"items": [{
        "q": "list regions", "expect_probe": "regions",
        "oracle": {"value": ["south", "north"], "shape": "text_set",
                   "path": "distinct"}}]}), encoding="utf-8")
    inst = load_instance(str(d))
    v = inst.ask("list regions")["verification"]
    assert v["level"] == "golden"
    assert v["golden"]["oracle"] == "passed"


def test_golden_run_treats_error_envelope_as_not_answered(tmp_path):
    d = tmp_path / "inst"
    d.mkdir()
    (d / "probes.py").write_text(
        "from neuralosd import probe\n"
        "@probe(description='rows', triggers=['how many rows'])\n"
        "def row_count():\n"
        "    return {'error': 'source unavailable'}\n"
        "@probe(description='other', triggers=['show rows'])\n"
        "def other():\n"
        "    return {'error': 'down'}\n", encoding="utf-8")
    inst = load_instance(str(d))
    summary = inst.golden_run({"items": [
        {"q": "how many rows", "expect_probe": "row_count"},
        {"q": "show rows", "expect_probe": "row_count"},
    ]})
    assert summary["correct"] == 0
    assert summary["wrong"] == 2
    assert summary["failed"] == ["how many rows", "show rows"]


# ── writes: tickets, failed apply, duplicate gc ───────────────────────────

def _write_meta(fn=None, require_ticket=False):
    return _probe(
        "disable_stale_accounts", ["disable stale accounts"],
        fn or (lambda **_k: {"ok": True, "_target": "usr-1"}),
        write=True, require_ticket=require_ticket,
        undo=lambda target, reason: None)._probe


def test_require_ticket_refuses_without_reference_and_accepts_one(tmp_path):
    meta = _write_meta(require_ticket=True)
    with pytest.raises(writes.WriteRefused) as exc:
        writes.plan(meta, {}, str(tmp_path), question="disable stale accounts")
    assert exc.value.reason == "write_ticket_required"
    plan = writes.plan(meta, {}, str(tmp_path),
                       question="disable stale accounts for CHG-1234")
    assert plan["plan_id"]
    with pytest.raises(writes.WriteRefused) as exc:
        writes.apply(meta, {}, str(tmp_path), plan_id=plan["plan_id"],
                     question="disable stale accounts")
    assert exc.value.reason == "write_ticket_required"


def test_failed_write_probe_is_not_recorded_as_applied(tmp_path):
    fired = []

    def failing(**_k):
        fired.append(1)
        return {"error": "backend rejected the change"}

    meta = _write_meta(failing)
    plan = writes.plan(meta, {}, str(tmp_path), question="disable stale accounts")
    out = writes.apply(meta, {}, str(tmp_path), plan_id=plan["plan_id"],
                       question="disable stale accounts")
    assert out.get("applied") is not True
    assert "backend rejected" in out["error"]
    rows = writes.read_journal(str(tmp_path))
    assert not any(r.get("op") == "apply" for r in rows)
    assert writes.state_of(rows, plan["plan_id"]) == "planned"
    assert len(fired) == 1


def test_failed_write_envelope_is_refused_and_state_preserved(tmp_path):
    meta = _write_meta(lambda **_k: {"error": "nope"})
    r = _router(tmp_path, [meta.function])
    plan = writes.plan(meta, {}, str(tmp_path), question="disable stale accounts")
    env = r._execute_write(meta, {}, plan["plan_id"], "disable stale accounts",
                           "disable stale accounts", "ask-1")
    assert env["mode"] == "refused"
    assert env["refusal_reason"] == "write_failed"
    assert env["results"] is None
    assert env["write"]["state"] == "planned"


def test_gc_plans_does_not_emit_duplicate_expire_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("NEURALOSD_PLAN_TTL", "10")
    meta = _write_meta()
    plan = writes.plan(meta, {}, str(tmp_path), question="disable stale accounts")
    later = time.time() + 1000
    assert writes.gc_plans(str(tmp_path), now=later) == 1
    assert writes.gc_plans(str(tmp_path), now=later + 50) == 0
    rows = writes.read_journal(str(tmp_path))
    assert sum(1 for r in rows if r.get("op") == "expire"
               and r.get("plan_id") == plan["plan_id"]) == 1


# ── shapes / oracles / instance health ────────────────────────────────────

def test_shapes_normalize_result_masks_pii_and_jsonables():
    from decimal import Decimal
    from neuralosd.shapes import normalize_result

    out = normalize_result("p", {"amount": Decimal("1.5"),
                                 "when": datetime.date(2026, 12, 20),
                                 "email": "a@b.com"},
                           pii_mask=True)
    assert out[0]["amount"] == "1.5"
    assert out[0]["when"] == "2026-12-20"
    assert out[0]["email"] != "a@b.com"
    assert out[0]["_tool"] == "p"


def test_diff_shapes_wildcard_and_optional_keys():
    from neuralosd.shapes import diff_shapes

    expected = {"type": "array", "items": {
        "type": "object", "optional": ["b"],
        "keys": {"a": {"type": "integer"}, "b": {"type": "string"}}}}
    actual = {"type": "array", "items": {
        "type": "object", "keys": {"a": {"type": "integer"}}}}
    drift, notes = diff_shapes(expected, actual)
    assert drift == []
    drift, _ = diff_shapes({"type": "any"}, {"type": "object", "keys": {}})
    assert drift == []


def test_result_health_ignores_data_rows_named_validation():
    nested = [{"rows": [{"validation": {"parsed": 0, "failed": 5}}]}]
    assert result_health(nested) == []
    assert result_health({"validation": {"parsed": 0, "failed": 5}})
    assert result_health([{"validation": {"parsed": 18, "failed": 2}}]) != []
    assert result_health([{"validation": {"parsed": 19, "failed": 1}}]) == []
    assert result_health([{"validation": {"parsed": 20, "failed": 1}}]) == []
    assert check_answer("text_set", ["a", "b"], ["B", "a"]) is True


# ── sources: syslog tail/ISO and browser runner/injection ─────────────────

def test_syslog_parser_timestamps_are_iso_and_windowed():
    from neuralosd.logsources import parse_syslog_line, within_window

    now = datetime.datetime(2026, 12, 20, 12, 0, tzinfo=datetime.timezone.utc)
    ev = parse_syslog_line("Dec 20 11:30:00 web01 sshd[42]: ok", now=now)
    assert ev["ts"].startswith("2026-12-20T11:30:00")
    assert within_window(ev["ts"], minutes=60, now=now) is True
    # Dec 31 seen from Jan 1 resolves to the previous year (never future).
    jan1 = datetime.datetime(2026, 1, 1, 0, 30, tzinfo=datetime.timezone.utc)
    old = parse_syslog_line("Dec 31 23:55:00 web01 sshd[1]: bye", now=jan1)
    assert old["ts"].startswith("2025-12-31T23:55:00")
    assert within_window(old["ts"], minutes=60, now=jan1) is True


def test_syslog_file_returns_newest_first_under_cap(tmp_path):
    from neuralosd.logsources import parse_syslog_file

    p = tmp_path / "syslog"
    p.write_text(
        "Nov  2 03:11:00 h a[1]: first\n"
        "garbage line\n"
        "Nov  2 03:12:00 h a[1]: second\n"
        "Nov  2 03:13:00 h a[1]: third\n"
        "Nov  2 03:14:00 h a[1]: fourth\n", encoding="utf-8")
    out = parse_syslog_file(str(p), cap=2)
    assert [r["message"] for r in out["rows"]] == ["fourth", "third"]
    assert out["truncated"] is True
    assert out["parse_errors"] == 1


def test_browser_session_op_uses_injected_runner_and_rejects_flags():
    from neuralosd import websources

    seen = []

    def runner(cmd, cap=None, timeout=120):
        seen.append(cmd)
        return "ok"

    assert websources.browser_session_op(
        session="s", op="open", url="https://example.com",
        runner=runner) == "ok"
    assert seen[-1] == ["--session", "s", "open", "https://example.com"]
    websources.browser_session_op(session="s", op="click", target="e1",
                                  runner=runner)
    assert seen[-1] == ["--session", "s", "click", "@e1"]
    with pytest.raises(SystemExit):
        websources.browser_session_op(session="s", op="open",
                                      url="--session", runner=runner)
    with pytest.raises(SystemExit):
        websources.browser_session_op(session="s", op="fill", target="e1",
                                      text="-rf", runner=runner)


# ── roles / multi / service cache ─────────────────────────────────────────

def test_caged_probe_metadata_points_to_the_caged_callable():
    def rows():
        return {"rows": [{"region": "North"}, {"region": "South"}]}

    p = _probe("rows", ["show rows"], rows)
    caged = _cage_rows(p, {"column": "region", "in": ["North"]})
    assert caged._probe.function is caged
    assert caged()["rows"] == [{"region": "North"}]
    assert p._probe.function is p


def test_menu_instance_role_limits_probes_and_rows(tmp_path):
    d = tmp_path / "menu"
    d.mkdir()
    (d / "bridge.py").write_text(
        "def rows():\n"
        "    return {'rows': [{'region': 'North', 'v': 1}, "
        "{'region': 'South', 'v': 2}]}\n"
        "def count():\n"
        "    return {'count': 2}\n", encoding="utf-8")
    (d / "needle_menu.json").write_text(json.dumps([
        {"name": "rows", "description": "show rows", "triggers": ["show rows"]},
        {"name": "count", "description": "how many rows",
         "triggers": ["how many rows"]},
    ]), encoding="utf-8")
    (d / "acl.json").write_text(json.dumps({"roles": {"north": {
        "allow": ["rows"], "row_filter": {"column": "region",
                                           "in": ["North"]}}}}),
        encoding="utf-8")
    inst = load_instance(str(d), role="north")
    assert [m.name for m in inst.router.metas] == ["rows"]
    assert inst.ask("show rows", use_cache=False)["results"][0]["rows"] == [
        {"region": "North", "v": 1}]


def test_role_cache_is_scoped_by_instance_dir(tmp_path, monkeypatch):
    from neuralosd import service
    from neuralosd._cmd import _common
    d1, d2 = tmp_path / "a", tmp_path / "b"
    d1.mkdir()
    d2.mkdir()
    monkeypatch.setattr(service, "acl_roles", lambda d: {"ops": {}})
    calls = []

    def fake_load(path, role=None, **kw):
        calls.append((path, role))
        return SimpleNamespace(path=path, role=role)

    monkeypatch.setattr(_common, "load_instance", fake_load)
    cache = {}
    a, err = service.resolve_role_instance("ops", object(), str(d1), cache)
    b, err2 = service.resolve_role_instance("ops", object(), str(d2), cache)
    assert err is None and err2 is None
    assert a is not b
    assert calls == [(str(d1), "ops"), (str(d2), "ops")]


def test_multi_get_rejects_traversal_and_strict_propagates(tmp_path):
    from neuralosd.multi import MultiInstanceServer

    (tmp_path / "a").mkdir()
    fake = SimpleNamespace(router=SimpleNamespace(strict_discards=False))
    srv = MultiInstanceServer(instances_dir=str(tmp_path), strict=True,
                              loader=lambda name, d: fake)
    assert srv.get("../a") is None
    assert srv.get("a/../a") is None
    assert srv.get("a") is fake
    assert fake.router.strict_discards is True


def test_multi_rejects_oversize_body_and_transfer_encoding(tmp_path):
    from http.server import ThreadingHTTPServer
    from neuralosd.multi import MultiInstanceServer, make_handler

    (tmp_path / "a").mkdir()
    fake = SimpleNamespace(router=SimpleNamespace(strict_discards=False,
                                                   menu_version="m1"),
                           menu=[], ask=lambda q: {"results": [{"ok": True}]})
    srv = MultiInstanceServer(instances_dir=str(tmp_path),
                              loader=lambda name, d: fake)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0),
                                make_handler(srv, auth_token="tok"))
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        def raw(req_bytes):
            with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
                s.sendall(req_bytes)
                data = b""
                while True:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    data += chunk
                return data
        big = raw(b"POST /a/ask HTTP/1.1\r\nHost: x\r\n"
                  b"Authorization: Bearer tok\r\n"
                  b"Content-Type: application/json\r\n"
                  b"Content-Length: 2000000\r\n\r\n")
        assert b" 413 " in big
        te = raw(b"POST /a/ask HTTP/1.1\r\nHost: x\r\n"
                 b"Authorization: Bearer tok\r\n"
                 b"Transfer-Encoding: chunked\r\n\r\n"
                 b"0\r\n\r\n")
        assert b" 411 " in te and b"Transfer-Encoding" in te
    finally:
        httpd.shutdown()


# ── CLI / sidecar / synapse ───────────────────────────────────────────────

def test_cli_serve_rejects_both_instance_flags(tmp_path, monkeypatch):
    from neuralosd import cli

    monkeypatch.setattr(sys, "argv", [
        "neuralosd", "serve", "--instance-dir", str(tmp_path),
        "--instances-dir", str(tmp_path)])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2


def test_serve_run_multi_wires_strict_into_server(tmp_path, monkeypatch):
    from neuralosd import multi, cli
    from neuralosd._cmd import serve as serve_mod

    d = tmp_path / "insts"
    (d / "a").mkdir(parents=True)
    captured = {}

    class FakeServer:
        def __init__(self, **kw):
            captured.update(kw)

    monkeypatch.setattr(multi, "MultiInstanceServer", FakeServer)
    monkeypatch.setattr(multi, "serve_multi", lambda *a, **k: None)
    ns = SimpleNamespace(instances_dir=str(d), instance_dir=None,
                         api_key="k", auth_token=None, api_key_file=None,
                         auto_extend=False, host="127.0.0.1", port=9999,
                         strict=True, no_auth=False, unix_socket=None,
                         no_tcp=False)
    serve_mod.run_multi(ns)
    assert captured["strict"] is True
    assert captured["instances_dir"] == str(d)


def test_sidecar_concurrent_start_spawns_one_process(tmp_path, monkeypatch):
    from neuralosd import sidecar_client as sc

    spawns = []

    class FakeProc:
        def __init__(self):
            self.stdin = io.StringIO()
            self.stdout = io.StringIO("")
            self.stderr = io.StringIO("")

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    def fake_popen(*a, **k):
        spawns.append(a)
        return FakeProc()

    monkeypatch.setattr(sc.subprocess, "Popen", fake_popen)
    c = sc.SidecarClient(str(tmp_path), command=["fake"])
    monkeypatch.setattr(c, "_handshake", lambda: None)
    barrier = threading.Barrier(6)
    errors = []

    def go():
        try:
            barrier.wait(timeout=5)
            c.start()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=go) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    c.close()
    assert errors == []
    assert len(spawns) == 1


def test_synapse_token_resolver_skips_comments_and_handles_export(tmp_path,
                                                                monkeypatch):
    from neuralosd.synapse import SynapseHTTP

    monkeypatch.delenv("REACTORPRO_GATEWAY_TOKEN", raising=False)
    p = tmp_path / "gateway.env"
    p.write_text("# LIVEAGENT_GATEWAY_TOKEN=commented\n"
                 "TOKEN_TTL=60\n"
                 "export LIVEAGENT_GATEWAY_TOKEN='real-token'\n",
                 encoding="utf-8")
    assert SynapseHTTP._resolve_token(str(p)) == "real-token"


def test_synapse_quotes_path_params_and_query_values(monkeypatch):
    from neuralosd import synapse
    seen = []

    def fake_http(url, headers=None, data=None, timeout=30.0, method=None):
        seen.append((method, url))
        return b'{"ok": true}'

    monkeypatch.setattr(synapse, "_http", fake_http)
    c = synapse.SynapseHTTP(gateway="http://gw.test", token="t")
    c.get_task("a/b?x=1")
    c.cancel_task("t 2")
    c.retry_task("r#3")
    c.heartbeat("agent/1")
    c.agents(capabilities="a b&c", availability="up now")
    assert seen[0][1] == "http://gw.test/api/mesh/tasks/a%2Fb%3Fx%3D1"
    assert seen[1][1] == "http://gw.test/api/mesh/tasks/t%202/cancel"
    assert seen[2][1] == "http://gw.test/api/mesh/tasks/r%233/retry"
    assert seen[3][1] == "http://gw.test/api/mesh/agents/agent%2F1/heartbeat"
    assert seen[4][1] == ("http://gw.test/api/mesh/agents?"
                          "capabilities=a+b%26c&availability=up+now")


# ── evalgen / eval / API / MCP / plugins ──────────────────────────────────

def test_distinct_oracle_over_100_values_uses_count_not_truncated_set(tmp_path):
    rows = ["group,amount"] + [f"g{i:03d},{i}" for i in range(120)]
    src = tmp_path / "many.csv"
    src.write_text("\n".join(rows) + "\n", encoding="utf-8")
    inst_dir = tmp_path / "inst"
    inst_dir.mkdir()
    (inst_dir / "probes.py").write_text(
        "from neuralosd import probe\n"
        "@probe(description='groups', triggers=['distinct group'])\n"
        "def distinct_group():\n"
        "    return {'distinct': [], 'count': 120}\n", encoding="utf-8")
    info = {"kind": "delimited", "path": str(src), "rows": 120,
            "columns": [{"name": "group", "type": "str", "card": 50},
                        {"name": "amount", "type": "int", "card": 120}]}
    bank = __import__("neuralosd.evalgen", fromlist=["x"]).build_golden_bank(
        str(inst_dir), str(src), info)
    item = next(i for i in bank["items"]
                if i["expect_probe"] == "distinct_group"
                and i["q"] == "distinct group")
    assert item["oracle"]["shape"] == "count"
    assert item["oracle"]["path"] == "count"
    assert item["oracle"]["value"] == 120


def test_unverified_build_gate_still_fails_on_answered_trap_and_lists_probes(
        tmp_path):
    from neuralosd.evalgen import run_build_gate

    d = tmp_path / "inst"
    d.mkdir()
    (d / "probes.py").write_text(
        "from neuralosd import probe\n"
        "@probe(description='rows', triggers=['how many rows'])\n"
        "def row_count():\n"
        "    return {'count': 3}\n"
        "@probe(description='show', triggers=['show rows'])\n"
        "def list_rows():\n"
        "    return {'rows': [{'id': 1}]}\n", encoding="utf-8")
    (d / "traps.json").write_text(json.dumps({"items": [
        {"q": "how many rows", "expect_refusal": True}]}), encoding="utf-8")
    meta = {"status": "unverified", "items": [], "verified_probes": [],
            "unverified_probes": [], "rows_read": None, "profile_rows": None}
    rep = run_build_gate(str(d), "opaque", {}, meta, save=False)
    assert rep["ok"] is False
    assert rep["status"] == "failed"
    assert set(rep["summary"]["unverified_probes"]) >= {"row_count",
                                                        "list_rows"}
    assert any("trap" in p for p in rep["problems"])


def test_eval_execute_skip_skips_only_named_probes(tmp_path):
    from neuralosd.eval import evaluate

    d = tmp_path / "inst"
    d.mkdir()
    (d / "probes.py").write_text(
        "from neuralosd import probe\n"
        "@probe(description='rows', triggers=['how many rows'])\n"
        "def row_count():\n"
        "    return {'count': 3}\n"
        "@probe(description='show', triggers=['show rows'])\n"
        "def list_rows():\n"
        "    return {'rows': [{'id': 1}]}\n", encoding="utf-8")
    inst = load_instance(str(d))
    rep = evaluate(inst, str(d), execute=True, budget=30,
                   execute_skip={"list_rows"})
    rows = {p["probe"]: p for p in rep["probes"]}
    assert rows["row_count"].get("execute") == "ok"
    assert rows["list_rows"].get("execute") == "skipped"
    assert "unverified source" in rows["list_rows"].get("reason", "")


def test_source_drift_tracks_extra_sources(tmp_path):
    from neuralosd.evalgen import source_drift, _sha256

    src = tmp_path / "main.csv"
    extra = tmp_path / "extra.csv"
    src.write_text("a\n1\n", encoding="utf-8")
    extra.write_text("b\n2\n", encoding="utf-8")
    inst = tmp_path / "inst"
    inst.mkdir()
    (inst / "instance.json").write_text(json.dumps({
        "schema": "neuralosd.instance/1", "name": "inst",
        "evals": {"status": "verified", "source": str(src),
                  "source_sha256": _sha256(str(src)),
                  "extra_sources": [{"source": str(extra),
                                     "sha256": _sha256(str(extra))}]}
    }), encoding="utf-8")
    assert source_drift(str(inst))["changed"] is False
    extra.write_text("b\n999\n", encoding="utf-8")
    drift = source_drift(str(inst))
    assert drift["changed"] is True
    assert drift["changed_extra_sources"] == [str(extra)]
    extra.unlink()
    drift = source_drift(str(inst))
    assert drift["changed"] is True and "missing" in drift["reason"]


def test_api_reload_preserves_runtime_policy_and_extender(tmp_path):
    from neuralosd.api import Handler, _reload_instance

    d = tmp_path / "inst"
    d.mkdir()
    (d / "probes.py").write_text(
        "from neuralosd import probe\n"
        "@probe(description='rows', triggers=['how many rows'])\n"
        "def row_count():\n"
        "    return {'count': 3}\n", encoding="utf-8")
    old = load_instance(str(d))
    hook = lambda q, p, a: None
    old.router.policy_hooks = [hook]
    old.router.strict_discards = True
    old.router.pii_mask = False
    old.router.ttl = 123
    new = _reload_instance(old, str(d), confirm_store="cs")
    assert new.router.policy_hooks == [hook]
    assert new.router.strict_discards is True
    assert new.router.pii_mask is False
    assert new.router.ttl == 123
    assert new.router.confirm_store == "cs"

    old2 = load_instance(str(d))
    state = SimpleNamespace(inst=old2, path=str(d), confirm="cs2",
                            extender=SimpleNamespace(instance=old2))
    Handler._reload_state(None, state)
    assert state.inst is not old2
    assert state.extender.instance is state.inst


def test_api_probe_run_bool_strings_and_policy_and_openapi_routes(tmp_path):
    from test_api import _start, _req
    from neuralosd.openapi_api import route_paths

    paths = route_paths()
    assert "/v1/instances/{instance}/plans/{plan_id}/diff" in paths
    assert "/v1/instances/{instance}/exceptions" in paths
    assert "/v1/instances/{instance}/exceptions/{plan_id}/ack" in paths

    def add_hook(inst):
        inst.router.policy_hooks.append(
            lambda q, p, a: "denied_by_hook" if p == "count_rows" else None)

    base, _d, _p, _s = _start(tmp_path, mutate=add_hook)
    code, body = _req(base, "POST",
                      "/v1/instances/fake/probes/count_rows/run",
                      {"args": {}})
    assert code == 403
    assert body["refusal_reason"] == "denied_by_hook"

    (tmp_path / "second").mkdir()
    base2, _d2, plan_id, _s2 = _start(tmp_path / "second")
    code, body = _req(base2, "POST",
                      "/v1/instances/fake/probes/total_revenue/run",
                      {"args": {}, "include_envelope": "false"})
    assert code == 200
    assert "envelope" not in body
    code, body = _req(base2, "POST",
                      "/v1/instances/fake/probes/total_revenue/run",
                      {"args": {}, "include_envelope": "true"})
    assert code == 200 and "envelope" in body


def test_api_idempotency_keys_are_scoped_to_plan(tmp_path):
    from test_api import _start, _req
    from neuralosd.actuate import actuate

    base, d, plan1, _s = _start(tmp_path)
    plan2 = actuate("block_ip", "5.6.7.8", "reviewed", "ops", str(d),
                    side_effect=None, stub=True)["plan_id"]
    headers = {"Idempotency-Key": "shared"}
    c1, b1 = _req(base, "POST",
                  f"/v1/instances/fake/plans/{plan1}/apply",
                  {"reason": "one"}, headers=headers)
    c2, b2 = _req(base, "POST",
                  f"/v1/instances/fake/plans/{plan2}/apply",
                  {"reason": "two"}, headers=headers)
    assert c1 == 200 and c2 == 200
    assert b2.get("replayed") is not True
    assert b2["plan_id"] == plan2


def test_mcp_confirm_requires_admin_and_bool_arg_parses_strings(tmp_path):
    from neuralosd import mcp
    from neuralosd.mcp import handle, _bool_arg

    assert _bool_arg("false") is False
    assert _bool_arg("0") is False
    assert _bool_arg("true") is True
    assert _bool_arg("yes") is True
    assert _bool_arg("junk", default=False) is False

    d = tmp_path / "inst"
    d.mkdir()
    (d / "probes.py").write_text(
        "from neuralosd import probe\n"
        "@probe(description='rows', triggers=['how many rows'])\n"
        "def row_count():\n"
        "    return {'count': 3}\n", encoding="utf-8")
    (d / "acl.json").write_text(json.dumps({"agents": {"worker": {}}}),
                                encoding="utf-8")
    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "confirm",
                      "arguments": {"token": "abc", "agent_id": "worker"}}}
    result = handle(req, str(d))["result"]
    assert result["isError"] is True
    assert result["structuredContent"]["code"] == "policy_denied"


def test_mcp_budget_is_scoped_by_instance_dir(tmp_path):
    from neuralosd import mcp
    from neuralosd.agentic import BudgetExceeded

    ids = []
    for name in ("a", "b"):
        d = tmp_path / name
        d.mkdir()
        agent = f"budget-agent-{name}-{os.getpid()}"
        ids.append((d, agent))
        (d / "acl.json").write_text(json.dumps({"agents": {
            agent: {"budget": {"calls": 1, "window": 3600}}}}),
            encoding="utf-8")
    (d1, a1), (d2, a2) = ids
    inst1 = SimpleNamespace(state_dir=str(d1))
    inst2 = SimpleNamespace(state_dir=str(d2))
    mcp._policy(inst1, a1, charge=True)
    with pytest.raises(BudgetExceeded):
        mcp._policy(inst1, a1, charge=True)
    # a separate instance has its own budget even with the same agent name
    (d2 / "acl.json").write_text(json.dumps({"agents": {
        a1: {"budget": {"calls": 1, "window": 3600}}}}), encoding="utf-8")
    inst2 = SimpleNamespace(state_dir=str(d2))
    mcp._policy(inst2, a1, charge=True)


def test_plugin_relative_paths_and_close_bundle_shutdown(tmp_path):
    from neuralosd.plugins.loader import (PluginBundle, _entry_path,
                                          close_bundle)

    inst = tmp_path / "inst"
    inst.mkdir()
    assert _entry_path({"path": "plugins/x"}, str(inst)) == \
        str(inst / "plugins" / "x")

    class P:
        closed = 0

        def shutdown(self):
            P.closed += 1

    b = PluginBundle(process_plugins=[P()])
    close_bundle(b)
    close_bundle(b)
    assert P.closed == 2                  # loader shutdown itself is idempotent
    assert close_bundle(None) is None


def test_autopilot_reload_preserves_policy_and_runtime_settings(tmp_path):
    from neuralosd.autopilot import AutoExtender

    d = tmp_path / "inst"
    d.mkdir()
    (d / "probes.py").write_text(
        "from neuralosd import probe\n"
        "@probe(description='rows', triggers=['how many rows'])\n"
        "def row_count():\n"
        "    return {'count': 3}\n", encoding="utf-8")
    old = load_instance(str(d))
    hook = lambda q, p, a: None
    old.router.policy_hooks = [hook]
    old.router.strict_discards = True
    old.router.pii_mask = False
    old.router.ttl = 77
    ext = AutoExtender(old, str(d))
    ext._reload_in_place()
    assert ext.instance is old
    assert old.router.policy_hooks == [hook]
    assert old.router.strict_discards is True
    assert old.router.pii_mask is False
    assert old.router.ttl == 77


def test_model_bridge_wrap_probe_normalizes_lenient_numbers(tmp_path):
    from neuralosd._cmd.model_bridge import _wrap_probe

    seen = []

    def find_items(count=1):
        seen.append(count)
        return {"count": count}

    meta = _probe("find_items", ["find items"], find_items, args={
        "count": {"type": "integer", "min": 1, "max": 5}})._probe
    called, invalid, order = [], [], []
    tool = _wrap_probe(meta, called, invalid=invalid, order=order)
    out = json.loads(tool(count=" 3 "))
    assert out["count"] == 3 and seen == [3]
    assert called == ["find_items"] and invalid == []
    bad = json.loads(tool(count="99"))
    assert bad.get("_invalid") is True
    assert "above maximum" in bad["error"]
    assert len(invalid) == 1


def test_autopilot_reload_passes_model_and_plugin_context(tmp_path, monkeypatch):
    from neuralosd import autopilot
    from neuralosd._cmd import _common
    from neuralosd.autopilot import AutoExtender

    d = tmp_path / "inst"
    d.mkdir()
    (d / "probes.py").write_text(
        "from neuralosd import probe\n"
        "@probe(description='rows', triggers=['how many rows'])\n"
        "def row_count():\n"
        "    return {'count': 3}\n", encoding="utf-8")
    plug = tmp_path / "plugins"
    plug.mkdir()
    (plug / "plugin.py").write_text("def register(ctx):\n    pass\n",
                                    encoding="utf-8")
    (plug / "neuralosd-plugin.json").write_text(json.dumps({
        "schema": "neuralosd.plugin/1", "name": "noop", "version": "1.0.0",
        "plugin_api": "1", "kinds": ["probes"],
        "entrypoint": "plugin:register", "runtime": "inprocess",
    }), encoding="utf-8")
    old = load_instance(str(d))
    old._model_provider = "deterministic"
    old._plugin_dirs = [str(plug)]
    calls = []
    real_load = _common.load_instance

    def spy(path, **kw):
        calls.append((path, kw))
        return real_load(path, **kw)

    monkeypatch.setattr(_common, "load_instance", spy)
    ext = AutoExtender(old, str(d))
    ext._reload_in_place()
    assert calls and calls[0][1]["model_provider"] == "deterministic"
    assert calls[0][1]["plugin_dirs"] == [str(plug)]
    assert old._model_provider == "deterministic"
    assert old._plugin_dirs == [str(plug)]
