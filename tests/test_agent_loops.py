"""Agent-loop surface: planning, durable runs, guardrails, approvals,
missions, MCP tools, multi-instance discovery and HTTP routes.

All tests use synthetic probes and temporary directories — no live instance,
data source or credential is touched.
"""
import json
import threading
import time
import urllib.error
import urllib.request

import pytest

from neuralosd._cmd._common import load_instance
from neuralosd.agentloop import (AgentLoop, AgentLoopStore, LoopError,
                                 apply_response_options, compact_menu,
                                 explain, export_trace, normalize_plan,
                                 shape_results, validate_request)
from neuralosd.api import ApiState, serve_api
from neuralosd.agentic import refusal_contract
from neuralosd.mcp import handle as mcp_handle
from neuralosd.multi import MultiInstanceServer
from neuralosd.missions import (build_default_scenarios, run_missions,
                                run_mission)
from neuralosd.probe import validate_args

PROBES = '''\
import time
from neuralosd import probe


def _undo(target, reason):
    return {"undone": target, "reason": reason}


@probe(description="How many rows", triggers=["how many rows", "row count"])
def count_rows():
    return {"count": 3}


@probe(description="Total revenue", triggers=["total revenue", "revenue total"])
def total_revenue():
    return {"total": 100, "currency": "NGN"}


@probe(description="Rows by region", triggers=["rows by region"],
       args={"region": {"type": "enum", "values": ["EMEA", "APAC"]}})
def rows_by_region(region):
    return {"region": region, "count": 2}


@probe(description="Slow read one", triggers=["slow read one"])
def slow_one():
    time.sleep(0.25)
    return {"which": "one"}


@probe(description="Slow read two", triggers=["slow read two"])
def slow_two():
    time.sleep(0.25)
    return {"which": "two"}


@probe(description="Slow read three", triggers=["slow read three"])
def slow_three():
    time.sleep(0.25)
    return {"which": "three"}


@probe(description="Broken read", triggers=["broken read"])
def broken_read():
    raise RuntimeError("boom")


@probe(description="Provision access", triggers=["provision access"],
       confirm=True, write=True, undo=_undo)
def provision_access():
    return {"ok": True, "_target": "usr-1"}


@probe(description="Provision seat", triggers=["provision seat"],
       confirm=True, write=True, undo=_undo)
def provision_seat():
    return {"ok": True, "_target": "seat-7"}
'''

GOLDEN = {"items": [
    {"q": "how many rows", "expect_probe": "count_rows"},
    {"q": "total revenue", "expect_probe": "total_revenue"},
    {"q": "quantum entanglement statistics", "expect_refusal": True},
]}


def _make(tmp_path, name="inst", probes=PROBES, golden=GOLDEN):
    d = tmp_path / name
    d.mkdir()
    (d / "probes.py").write_text(probes, encoding="utf-8")
    if golden is not None:
        (d / "golden.json").write_text(json.dumps(golden), encoding="utf-8")
    inst = load_instance(str(d))
    return d, inst


@pytest.fixture
def env(tmp_path):
    d, inst = _make(tmp_path)
    loop = AgentLoop(inst, str(d))
    return d, inst, loop


def _run_plan(loop, spec, **kw):
    plan = loop.plan(spec)
    if plan.get("requires_approval"):
        loop.approve_plan(plan["plan_id"], approved=True, by="test")
    caps = kw.pop("capabilities", plan.get("capabilities") or ["read"])
    out = loop.start_run(plan_id=plan["plan_id"], capabilities=caps,
                         wait=True, **kw)
    return plan, out, loop.get_run(out["run_id"])


# ── refusal contract / validation / shaping ──────────────────────────────

def test_refusal_contract_is_actionable(env):
    _d, inst, _loop = env
    with pytest.raises(Exception) as exc:
        inst.ask("quantum entanglement statistics")
    env_ref = getattr(exc.value, "envelope", {}) or {
        "refusal_reason": getattr(exc.value, "reason", None)}
    c = refusal_contract(env_ref)
    assert c["retryable"] is True
    assert c["hint"]
    assert c["next_actions"]
    assert isinstance(c.get("missing_args"), list)


def test_validate_request_question_and_probe(env):
    _d, inst, _loop = env
    ok = validate_request(inst, {"question": "how many rows"})
    assert ok["valid"] is True and ok["would_run"] is True
    bad = validate_request(inst, {"probe": "rows_by_region", "args": {}})
    assert bad["valid"] is False
    assert any(m["name"] == "region" for m in bad["missing_args"])
    valid = validate_request(inst, {"probe": "rows_by_region",
                                    "args": {"region": "EMEA"}})
    assert valid["valid"] is True
    assert valid["requires_approval"] is False
    write = validate_request(inst, {"probe": "provision_access",
                                    "args": {}})
    assert write["requires_approval"] is True
    assert write["would_run"] is False
    with pytest.raises(LoopError) as exc:
        validate_request(inst, {"probe": "nope", "args": {}})
    assert exc.value.code == "not_found"


def test_compact_menu_is_smaller_and_complete(env):
    from types import SimpleNamespace
    _d, inst, _loop = env
    full = compact_menu(inst.router.metas, detail="full")
    compact = compact_menu(inst.router.metas, detail="compact")
    assert len(full) == len(compact)
    row = next(x for x in compact if x["name"] == "rows_by_region")
    assert row["profile"] == "compact"
    assert "enum" in row["args"]["region"]
    assert all(x["profile"] == "compact" for x in compact)
    verbose = SimpleNamespace(
        name="big", write=False, confirm=False,
        description="A very long description " * 20,
        triggers=["one", "two", "three", "four", "five", "six"],
        args={"required": {"type": "enum", "values": ["a", "b"],
                           "description": "x" * 100},
              "optional": {"type": "string", "required": False,
                           "description": "y" * 100}})
    cf = compact_menu([verbose], detail="full")
    cc = compact_menu([verbose], detail="compact")
    assert len(json.dumps(cc)) < len(json.dumps(cf))
    assert len(cc[0]["triggers"]) == 3
    assert "optional" not in cc[0]["args"]
    assert "required" in cc[0]["args"]


def test_shape_results_fields_limit_cursor_and_truncation():
    rows = [{"a": i, "b": i * 2, "secret": "x"} for i in range(5)]
    out, meta = shape_results(rows, fields=["a"], limit=2)
    assert out == [{"a": 0}, {"a": 1}]
    assert meta["truncated"]["why"] == "row_limit"
    assert meta["truncated"]["total"] == 5
    cursor = meta["truncated"]["next_cursor"]
    out2, meta2 = shape_results(rows, fields=["a"], limit=2, cursor=cursor)
    assert out2 == [{"a": 2}, {"a": 3}]
    assert meta2["truncated"]["next_cursor"]
    out3, meta3 = shape_results(rows, fields="a,b", limit=10)
    assert len(out3) == 5 and "secret" not in out3[0]
    assert "truncated" not in meta3


def test_apply_response_options_detail_compact_and_cost():
    env = {"ok": True, "probe": "count_rows", "mode": "answered",
           "results": [{"a": 1, "b": 2}, {"a": 3, "b": 4}],
           "extra_verbose": "drop me", "menu_version": "x"}
    compact = apply_response_options(dict(env), env, {"detail": "compact"})
    assert compact["detail"] == "compact"
    assert "extra_verbose" not in compact
    shaped = apply_response_options(dict(env), env, {
        "fields": ["a"], "limit": 1, "explain_cost": True})
    assert shaped["results"] == [{"a": 1}]
    assert shaped["truncated"]["why"] == "row_limit"
    assert shaped["cost"]["rows"] == 1
    with pytest.raises(LoopError):
        apply_response_options(dict(env), env, {"detail": "weird"})
    with pytest.raises(LoopError):
        apply_response_options(dict(env), env, {"limit": 0})


# ── plans ────────────────────────────────────────────────────────────────

def test_plan_normalization_risks_missing_and_estimate(env):
    _d, inst, loop = env
    plan = loop.plan({
        "goal": "region count",
        "steps": [
            {"kind": "ask", "question": "rows by region"},
            {"kind": "probe", "probe": "rows_by_region",
             "args": {"region": "{{step_0.region}}"}},
        ],
    })
    assert plan["valid"] is True
    assert plan["estimate"]["steps"] == 2
    assert plan["estimate"]["tool_calls"] == 2
    assert plan["risks"]  # first ask is likely missing an argument
    assert any(x["probe"] == "rows_by_region"
               for x in plan["missing_inputs"])
    got = loop.get_plan(plan["plan_id"])
    assert got["goal"] == "region count"
    # edit creates a new plan and marks the old one edited
    edited = loop.edit_plan(plan["plan_id"], {
        "goal": "count rows", "steps": [{"kind": "ask",
                                         "question": "how many rows"}]})
    assert edited["previous_plan_id"] == plan["plan_id"]
    assert loop.get_plan(plan["plan_id"])["status"] == "edited"


def test_plan_validation_rejects_bad_steps(env):
    _d, inst, loop = env
    with pytest.raises(LoopError):
        normalize_plan(inst, {"steps": []})
    bad = normalize_plan(inst, {"steps": [
        {"kind": "probe", "probe": "provision_access", "args": {}},
        {"kind": "parallel", "parallel": [
            {"kind": "write", "probe": "provision_access", "args": {}}]},
        {"kind": "ask", "question": "how many rows",
         "depends_on": [99]},
    ]})
    assert bad["valid"] is False
    joined = " ".join(bad["errors"])
    assert "write step" in joined or "write probe" in joined
    assert "parallel" in joined
    assert "depends_on" in joined
    v = loop.validate_plan({"steps": [{"kind": "nonsense"}]})
    assert v["valid"] is False and v["errors"]
    assert "unknown step kind" in " ".join(v["errors"])


def test_run_read_plan_and_events(env):
    _d, inst, loop = env
    plan, _out, run = _run_plan(loop, {
        "goal": "read", "steps": [
            {"kind": "ask", "question": "how many rows"},
            {"kind": "probe", "probe": "rows_by_region",
             "args": {"region": "EMEA"}},
        ]})
    assert run["status"] == "done" and run["stop_reason"] == "completed"
    assert [s["status"] for s in run["steps"]] == ["done", "done"]
    assert run["steps"][1]["output"]["result"]["region"] == "EMEA"
    assert run["usage"]["steps"] == 2
    ev = loop.events(run["run_id"])
    types = [e["type"] for e in ev]
    assert types[0] == "run_created"
    assert types[-1] == "run_done"
    assert types.count("step_finished") == 2
    assert loop.wait(run["run_id"], timeout_ms=100)["status"] == "done"


def test_idempotency_replays_without_second_run(env):
    _d, inst, loop = env
    plan = loop.plan({"goal": "idem", "steps": [
        {"kind": "ask", "question": "how many rows"}]})
    first = loop.start_run(plan_id=plan["plan_id"], wait=True,
                           idempotency_key="key-1")
    second = loop.start_run(plan_id=plan["plan_id"], wait=True,
                            idempotency_key="key-1")
    assert second["run_id"] == first["run_id"]
    assert second.get("replayed") is True
    assert second["run_token"] == first["run_token"]


def test_run_token_and_capability_enforcement(env):
    _d, inst, loop = env
    plan = loop.plan({"goal": "tok", "steps": [
        {"kind": "ask", "question": "how many rows"}]})
    out = loop.start_run(plan_id=plan["plan_id"], wait=True)
    with pytest.raises(LoopError) as exc:
        loop.cancel(out["run_id"])
    assert exc.value.status == 403
    with pytest.raises(LoopError) as exc:
        loop.cancel(out["run_id"], token="wrong-token")
    assert exc.value.status == 403
    wplan = loop.plan({"goal": "w", "steps": [
        {"kind": "write", "probe": "provision_access", "args": {}}]})
    loop.approve_plan(wplan["plan_id"], approved=True)
    with pytest.raises(LoopError) as exc:
        loop.start_run(plan_id=wplan["plan_id"], capabilities=["read"],
                       wait=True)
    assert exc.value.code == "write_capability_required"


# ── guardrails / budgets ─────────────────────────────────────────────────

def test_unapproved_write_plan_refused(env):
    _d, inst, loop = env
    plan = loop.plan({"goal": "w", "steps": [
        {"kind": "write", "probe": "provision_access", "args": {}}]})
    assert plan["requires_approval"] is True
    assert "write" in plan["capabilities"]
    with pytest.raises(LoopError) as exc:
        loop.start_run(plan_id=plan["plan_id"],
                       capabilities=["read", "write"], wait=True)
    assert exc.value.code == "plan_not_approved"
    assert exc.value.status == 409


def test_duplicate_stagnation_and_circuit_guards(env):
    _d, inst, loop = env
    # duplicate: three identical asks
    p1, _o1, r1 = _run_plan(loop, {
        "goal": "dups", "steps": [{"kind": "ask",
                                   "question": "how many rows"}] * 3})
    assert r1["status"] == "failed"
    assert r1["stop_reason"] == "duplicate_call"
    # stagnation: same probe result twice in a row
    p2, _o2, r2 = _run_plan(loop, {
        "goal": "stagnant", "budget": {"stagnation_repeats": 2},
        "steps": [{"kind": "probe", "probe": "count_rows", "args": {}}] * 2})
    assert r2["status"] == "failed"
    assert r2["stop_reason"] == "stagnation"
    # circuit breaker: two consecutive failing probes with continue
    p3, _o3, r3 = _run_plan(loop, {
        "goal": "fails", "on_failure": "continue",
        "budget": {"max_failures": 2},
        "steps": [{"kind": "probe", "probe": "broken_read", "args": {}},
                  {"kind": "probe", "probe": "broken_read", "args": {}}]})
    assert r3["status"] == "failed"
    assert r3["stop_reason"] == "circuit_breaker"
    # budget steps
    p4, _o4, r4 = _run_plan(loop, {
        "goal": "budget", "budget": {"max_steps": 1},
        "steps": [{"kind": "ask", "question": "how many rows"},
                  {"kind": "ask", "question": "total revenue"}]})
    assert r4["status"] == "failed"
    assert r4["stop_reason"] == "budget_steps"
    # budget cost
    p5, _o5, r5 = _run_plan(loop, {
        "goal": "cost", "budget": {"max_cost": 0.5},
        "steps": [{"kind": "ask", "question": "how many rows"},
                  {"kind": "ask", "question": "total revenue"}]})
    assert r5["stop_reason"] == "budget_cost"


def test_wall_budget(env):
    _d, inst, loop = env
    # fast wall budget: 1ms; run with one slow probe -> after starting it
    # finishes, the next check fires budget_wall_time only with 2 steps.
    _p, _o, run = _run_plan(loop, {
        "goal": "wall",
        "budget": {"max_wall_ms": 1, "max_steps": 5},
        "steps": [{"kind": "probe", "probe": "slow_one", "args": {}},
                  {"kind": "probe", "probe": "slow_two", "args": {}}]})
    assert run["status"] == "failed"
    assert run["stop_reason"] == "budget_wall_time"


def test_parallel_read_fanout_is_concurrent(env):
    _d, inst, loop = env
    started = time.time()
    plan, _out, run = _run_plan(loop, {
        "goal": "fanout",
        "steps": [{"kind": "parallel", "parallel": [
            {"kind": "probe", "probe": "slow_one", "args": {}},
            {"kind": "probe", "probe": "slow_two", "args": {}},
            {"kind": "probe", "probe": "slow_three", "args": {}},
        ]}]})
    elapsed = time.time() - started
    assert run["status"] == "done", run
    assert elapsed < 0.65, f"parallel fan-out was sequential ({elapsed:.2f}s)"
    outs = [s["output"]["result"]["which"] for s in run["steps"]]
    assert sorted(outs) == ["one", "three", "two"]


def test_cancel_and_resume(env):
    _d, inst, loop = env
    plan = loop.plan({"goal": "slow", "steps": [
        {"kind": "probe", "probe": "slow_one", "args": {}},
        {"kind": "probe", "probe": "slow_two", "args": {}}]})
    out = loop.start_run(plan_id=plan["plan_id"], wait=False)
    rid, tok = out["run_id"], out["run_token"]
    loop.cancel(rid, token=tok)
    run = loop.wait(rid, timeout_ms=5000)
    assert run["status"] == "cancelled"
    loop.resume(rid, token=tok, wait=True)
    done = loop.wait(rid, timeout_ms=5000)
    assert done["status"] == "done"
    assert [s["status"] for s in done["steps"]] == ["done", "done"]
    assert any(e["type"] == "run_resumed" for e in loop.events(rid))
    again = loop.resume(rid, token=tok)
    assert again["status"] == "done"


# ── write plan -> approve -> apply -> undo ───────────────────────────────

def test_write_plan_approval_apply_undo_flow(env):
    _d, inst, loop = env
    plan = loop.plan({"goal": "provision", "steps": [
        {"kind": "write", "probe": "provision_access", "args": {}},
        {"kind": "undo", "probe": "provision_access",
         "undo": "{{step_0.plan_id}}"}]})
    assert plan["valid"] is True
    assert plan["requires_approval"] is True
    with pytest.raises(LoopError) as exc:
        loop.start_run(plan_id=plan["plan_id"],
                       capabilities=["read", "write"], wait=True)
    assert exc.value.code == "plan_not_approved"
    loop.approve_plan(plan["plan_id"], approved=True, by="reviewer")
    out = loop.start_run(plan_id=plan["plan_id"],
                         capabilities=["read", "write"], wait=True)
    run = loop.wait(out["run_id"], timeout_ms=5000)
    assert run["status"] == "waiting_approval"
    pending = [a for a in loop.approvals(status="pending")
               if a["run_id"] == out["run_id"]]
    assert len(pending) == 1
    assert pending[0]["kind"] == "write"
    assert "token" in pending[0]
    assert any(e["type"] == "approval_requested"
               for e in loop.events(out["run_id"]))
    decided = loop.decide_approval(pending[0]["token"], True, by="approver",
                                   note="ok")
    assert decided["approval"]["status"] == "approved"
    done = loop.wait(out["run_id"], timeout_ms=5000)
    assert done["status"] == "done", done
    statuses = [s["status"] for s in done["steps"]]
    assert statuses == ["applied", "undone"], done
    applied_plan = done["steps"][0]["output"]["plan_id"]
    from neuralosd import writes
    state = writes.state_of(writes.read_journal(str(_d)), applied_plan)
    assert state == "undone"
    # explain resolves run/plan/approval
    ex_run = explain(loop, out["run_id"])
    assert ex_run["found"] is True
    ex_plan = explain(loop, plan["plan_id"])
    assert ex_plan["found"] is True
    ex_ap = explain(loop, pending[0]["token"])
    assert ex_ap["found"] is True
    trace = export_trace(loop, run_id=out["run_id"])
    assert trace["sanitized"] is True
    blob = json.dumps(trace)
    assert pending[0]["token"] not in blob


def test_write_approval_reject_fails_run(env):
    _d, inst, loop = env
    plan = loop.plan({"goal": "provision", "steps": [
        {"kind": "write", "probe": "provision_access", "args": {}}]})
    loop.approve_plan(plan["plan_id"], approved=True)
    out = loop.start_run(plan_id=plan["plan_id"],
                         capabilities=["read", "write"], wait=True)
    pending = [a for a in loop.approvals(status="pending")
               if a["run_id"] == out["run_id"]]
    assert pending
    loop.decide_approval(pending[0]["token"], False, by="reviewer",
                         note="no")
    failed = loop.wait(out["run_id"], timeout_ms=3000)
    assert failed["status"] == "failed"
    assert failed["stop_reason"] == "approval_rejected"


# ── missions ─────────────────────────────────────────────────────────────

def test_missions_default_suite_passes_and_metrics(env):
    _d, inst, _loop = env
    summary = run_missions(inst, str(_d))
    assert summary["ok"] is True, summary
    assert summary["passed"] >= 3
    assert summary["failed"] == 0
    assert summary["tool_choice_total"] >= 2
    assert summary["tool_choice_accuracy"] == 1.0
    assert summary["refusal_recoveries"] >= 1
    assert summary["refusal_recovery_rate"] == 1.0
    assert summary["duplicates_prevented"] >= 1
    assert summary["avg_loop_length"] > 0
    assert summary["max_loop_length"] >= 3
    names = {r["name"] for r in summary["results"]}
    assert {"read_tool_choice", "refusal_recovery",
            "duplicate_guard"} <= names


def test_missions_write_undo_suite(env):
    _d, inst, _loop = env
    summary = run_missions(inst, str(_d), include_write=True)
    assert summary["ok"] is True, summary
    w = next(r for r in summary["results"]
             if r["name"] == "write_plan_approve_undo")
    assert w["ok"] is True, w
    assert summary["write_applied"] >= 1
    assert summary["undo_undone"] >= 1
    assert summary["approvals"] >= 1


def test_missions_cancel_resume_custom_scenario(env):
    _d, inst, _loop = env
    scenario = {
        "name": "slow_cancel_resume", "kind": "cancel_resume",
        "steps": [{"kind": "probe", "probe": "slow_one", "args": {}},
                  {"kind": "probe", "probe": "slow_two", "args": {}}],
        "expect_status": "done",
    }
    res = run_mission(inst, str(_d), scenario)
    assert res["ok"] is True, res
    assert res["metrics"]["cancelled"] == 1
    assert res["metrics"]["resumed"] == 1
    assert res["metrics"]["status"] == "done"


def test_build_default_scenarios_shape(env):
    _d, inst, _loop = env
    sc = build_default_scenarios(inst, str(_d), include_write=True)
    names = [s["name"] for s in sc]
    assert "read_tool_choice" in names
    assert "write_plan_approve_undo" in names


# ── MCP ──────────────────────────────────────────────────────────────────

def _mcp(d, name, arguments=None):
    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": name, "arguments": arguments or {}}}
    return mcp_handle(req, str(d))["result"]


def test_mcp_tools_include_agent_surface(env):
    d, _inst, _loop = env
    out = mcp_handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                     str(d))
    names = [t["name"] for t in out["result"]["tools"]]
    for required in ("ask", "validate", "dry_run", "agent_plan",
                     "agent_run", "explain", "describe"):
        assert required in names
    ask = next(t for t in out["result"]["tools"] if t["name"] == "ask")
    props = ask["inputSchema"]["properties"]
    for key in ("detail", "fields", "limit", "cursor", "explain_cost"):
        assert key in props


def test_mcp_validate_dry_run_shaping_and_loop(env):
    d, _inst, _loop = env
    val = _mcp(d, "validate", {"probe": "rows_by_region", "args": {}})
    payload = json.loads(val["content"][0]["text"])
    assert payload["valid"] is False
    assert payload["missing_args"]
    dry = _mcp(d, "dry_run", {"question": "how many rows"})
    dry_payload = json.loads(dry["content"][0]["text"])
    assert dry_payload["would_answer"] is True
    shaped = _mcp(d, "ask", {"question": "total revenue",
                             "detail": "compact", "fields": ["total"],
                             "explain_cost": True})
    ans = json.loads(shaped["content"][0]["text"])
    assert ans["detail"] == "compact"
    assert ans["results"] == [{"total": 100}]
    assert ans["cost"]["rows"] == 1
    plan = _mcp(d, "agent_plan", {"op": "create", "goal": "how many rows"})
    plan_body = json.loads(plan["content"][0]["text"])
    assert plan_body["valid"] is True
    run = _mcp(d, "agent_run", {"op": "start",
                                "plan_id": plan_body["plan_id"],
                                "wait": True})
    run_body = json.loads(run["content"][0]["text"])
    assert run_body["status"] == "done"
    status = _mcp(d, "agent_run", {"op": "status",
                                   "run_id": run_body["run_id"]})
    assert json.loads(status["content"][0]["text"])["status"] == "done"


# ── HTTP API ─────────────────────────────────────────────────────────────

def _free_port():
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _req(base, method, path, body=None, key="testkey", headers=None,
         raw=False):
    hdrs = {"Content-Type": "application/json"}
    if key:
        hdrs["Authorization"] = f"Bearer {key}"
    if headers:
        hdrs.update(headers)
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(base + path, data=data, headers=hdrs,
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            text = resp.read().decode()
            return resp.status, text if raw else json.loads(text)
    except urllib.error.HTTPError as exc:
        text = exc.read().decode()
        try:
            return exc.code, json.loads(text)
        except ValueError:
            return exc.code, text


@pytest.fixture
def api(tmp_path):
    d, inst = _make(tmp_path, name="fake")
    state = ApiState("fake", str(d), inst)
    port = _free_port()
    threading.Thread(
        target=serve_api,
        kwargs={"instance_dirs": [str(d)], "states": [state],
                "host": "127.0.0.1", "port": port,
                "api_keys": ["testkey"], "quiet": True},
        daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(120):
        try:
            urllib.request.urlopen(base + "/healthz", timeout=1).read()
            break
        except Exception:
            time.sleep(0.05)
    else:                                             # pragma: no cover
        pytest.fail("API server did not start")
    return base, d, inst


def test_api_validate_menu_compact_and_ask_shaping(api):
    base, _d, _inst = api
    code, body = _req(base, "POST", "/v1/instances/fake/validate",
                      {"probe": "rows_by_region", "args": {}})
    assert code == 200 and body["valid"] is False
    assert body["missing_args"]
    code, body = _req(base, "GET",
                      "/v1/instances/fake/menu?detail=compact")
    assert code == 200 and body["detail"] == "compact"
    assert "profile" in body["menu"][0] and body["menu"][0]["profile"] == "compact"
    code, body = _req(base, "POST", "/v1/instances/fake/ask",
                      {"question": "total revenue", "detail": "compact",
                       "fields": ["total"], "explain_cost": True})
    assert code == 200
    assert body["detail"] == "compact"
    assert body["results"] == [{"total": 100}]
    assert body["cost"]["rows"] == 1
    code, body = _req(base, "POST", "/v1/instances/fake/ask",
                      {"question": "quantum entanglement statistics"})
    assert code == 422
    ref = body.get("refusal") or {}
    assert ref.get("retryable") is True
    assert ref.get("next_actions")


def test_api_agent_plan_run_approve_trace_flow(api):
    base, _d, _inst = api
    code, plan = _req(base, "POST", "/v1/instances/fake/agent/plan",
                      {"goal": "provision",
                       "steps": [{"kind": "write",
                                  "probe": "provision_access",
                                  "args": {}}]})
    assert code == 200 and plan["requires_approval"] is True
    pid = plan["plan_id"]
    # unapproved run refused
    code, err = _req(base, "POST", f"/v1/instances/fake/agent/plans/{pid}/run",
                     {"capabilities": ["read", "write"]})
    assert code == 409 and err["code"] == "plan_not_approved"
    code, appr = _req(base, "POST",
                      f"/v1/instances/fake/agent/plans/{pid}/approve",
                      {"approve": True, "by": "tester"})
    assert code == 200 and appr["plan"]["status"] == "approved"
    code, started = _req(base, "POST", "/v1/instances/fake/agent/runs",
                         {"plan_id": pid, "wait": True,
                          "capabilities": ["read", "write"]})
    assert code == 200
    rid = started["run_id"]
    token = started["run_token"]
    assert started["run"]["status"] == "waiting_approval"
    code, aps = _req(base, "GET",
                     "/v1/instances/fake/agent/approvals?status=pending")
    assert code == 200 and aps["approvals"]
    ap = next(a for a in aps["approvals"] if a["run_id"] == rid)
    code, dec = _req(base, "POST",
                     f"/v1/instances/fake/agent/approvals/{ap['token']}/decide",
                     {"approve": True, "by": "tester"})
    assert code == 200 and dec["approval"]["status"] == "approved"
    code, waited = _req(base, "GET",
                        f"/v1/instances/fake/agent/runs/{rid}/wait?timeout_ms=5000")
    assert code == 200 and waited["run"]["status"] == "done"
    code, events = _req(base, "GET",
                        f"/v1/instances/fake/agent/runs/{rid}/events")
    assert code == 200 and events["events"]
    code, nd = _req(base, "GET",
                    f"/v1/instances/fake/agent/runs/{rid}/events?format=ndjson",
                    raw=True)
    assert code == 200 and "step_finished" in nd
    code, sse = _req(base, "GET",
                     f"/v1/instances/fake/agent/runs/{rid}/events?format=sse",
                     raw=True)
    assert code == 200 and "event: run_done" in sse
    # cancel/resume requires token
    code, bad = _req(base, "POST",
                     f"/v1/instances/fake/agent/runs/{rid}/cancel", {})
    assert code == 403
    code, trace = _req(base, "GET",
                       f"/v1/instances/fake/agent/trace?run_id={rid}")
    assert code == 200 and trace["sanitized"] is True
    assert ap["token"] not in json.dumps(trace)
    code, expl = _req(base, "GET",
                      f"/v1/instances/fake/agent/explain/{rid}")
    assert code == 200 and expl["found"] is True
    # run list/get
    code, runs = _req(base, "GET", "/v1/instances/fake/agent/runs")
    assert code == 200 and any(r["run_id"] == rid for r in runs["runs"])
    code, one = _req(base, "GET", f"/v1/instances/fake/agent/runs/{rid}")
    assert code == 200 and one["run"]["status"] == "done"
    # idempotent start returns the same run
    code, again = _req(base, "POST", "/v1/instances/fake/agent/runs",
                       {"goal": "how many rows", "wait": True},
                       headers={"Idempotency-Key": "api-key-1"})
    code2, again2 = _req(base, "POST", "/v1/instances/fake/agent/runs",
                         {"goal": "how many rows", "wait": True},
                         headers={"Idempotency-Key": "api-key-1"})
    assert code in (200, 202) and code2 in (200, 202)
    assert again["run_id"] == again2["run_id"]
    # legacy ask idempotency is durable through the same store
    code, a1 = _req(base, "POST", "/v1/instances/fake/ask",
                    {"question": "how many rows"},
                    headers={"Idempotency-Key": "ask-key-1"})
    code, a2 = _req(base, "POST", "/v1/instances/fake/ask",
                    {"question": "how many rows"},
                    headers={"Idempotency-Key": "ask-key-1"})
    assert a1["results"] == a2["results"]


def test_api_ask_still_handles_agent_query_param_and_plan_edit(api):
    base, _d, _inst = api
    code, body = _req(base, "POST", "/v1/instances/fake/agent/plan",
                      {"goal": "edit me",
                       "steps": [{"kind": "ask",
                                  "question": "how many rows"}]})
    assert code == 200
    old = body["plan_id"]
    code, edited = _req(base, "POST",
                        f"/v1/instances/fake/agent/plans/{old}/edit",
                        {"goal": "edited",
                         "steps": [{"kind": "ask",
                                    "question": "total revenue"}]})
    assert code == 200 and edited["plan_id"] != old
    code, oldp = _req(base, "GET", f"/v1/instances/fake/agent/plans/{old}")
    assert code == 200 and oldp["plan"]["status"] == "edited"


# ── multi-instance discovery / unified call surface ──────────────────────

def _serve_multi(tmp_path, names=("alpha", "beta"), auth="mtoken"):
    srv = MultiInstanceServer(instances_dir=str(tmp_path))
    # api module is reached through service? multi's handler uses server.get
    from neuralosd.multi import make_handler
    from http.server import ThreadingHTTPServer
    handler = make_handler(srv, auth_token=auth)
    ht = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    port = ht.server_address[1]
    threading.Thread(target=ht.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{port}", srv, ht


def test_multi_capabilities_ask_validate_and_auth(tmp_path):
    for name in ("alpha", "beta"):
        _make(tmp_path, name=name)
    base, srv, ht = _serve_multi(tmp_path)
    try:
        code, body = _req(base, "GET", "/capabilities?q=revenue",
                          key="mtoken")
        assert code == 200
        assert body["count"] >= 2
        assert {c["instance"] for c in body["capabilities"]} == {
            "alpha", "beta"}
        assert all("instance" in c and "role" in c
                   for c in body["capabilities"])
        # compact vs full
        code, comp = _req(base, "GET",
                          "/capabilities?detail=compact&q=region", key="mtoken")
        assert code == 200
        assert all(c["profile"] == "compact" for c in comp["capabilities"])
        # auth enforced on new route too
        code, _ = _req(base, "GET", "/capabilities", key=None)
        assert code == 401
        code, _ = _req(base, "POST", "/ask", {"question": "how many rows"},
                       key=None)
        assert code == 401
        # unified ask fan-out with provenance
        code, fan = _req(base, "POST", "/ask",
                         {"question": "total revenue"}, key="mtoken")
        assert code == 200
        assert fan["answered"] >= 1
        assert fan["selected"] in ("alpha", "beta")
        assert len(fan["provenance"]) == 2
        for ans in fan["answers"]:
            assert ans["instance"] in ("alpha", "beta")
            assert "provenance" in ans
        # single-instance routed ask
        code, one = _req(base, "POST", "/ask",
                         {"question": "how many rows", "instance": "beta"},
                         key="mtoken")
        assert code == 200
        assert one["provenance"]["instance"] == "beta"
        assert one["provenance"]["surface"] == "multi/ask"
        res = one["results"]
        assert (res[0]["count"] if isinstance(res, list) else res["count"]) == 3
        # refusal still carries provenance + refusal contract
        code, ref = _req(base, "POST", "/ask",
                         {"question": "quantum entanglement statistics",
                          "instance": "alpha"}, key="mtoken")
        assert code == 422
        assert ref["provenance"]["instance"] == "alpha"
        # validate fan-out
        code, val = _req(base, "POST", "/validate",
                         {"probe": "rows_by_region", "args": {}},
                         key="mtoken")
        assert code == 200
        assert val["count"] == 2
        assert all(r["valid"] is False for r in val["results"])
        code, val1 = _req(base, "POST", "/validate",
                          {"question": "how many rows", "instance": "alpha"},
                          key="mtoken")
        assert code == 200 and val1["valid"] is True
        assert val1["instance"] == "alpha"
    finally:
        ht.shutdown()


# ── CLI ──────────────────────────────────────────────────────────────────

def test_cli_validate_agent_and_missions_commands(tmp_path, capsys):
    from neuralosd import cli
    d, _inst = _make(tmp_path, name="cli_inst")
    parser = cli.build_parser()

    def run_argv(argv):
        old = __import__("sys").argv
        __import__("sys").argv = ["neuralosd"] + argv
        try:
            try:
                cli._main()
            except SystemExit as exc:
                return exc.code or 0
            return 0
        finally:
            __import__("sys").argv = old

    rc = run_argv(["validate", "--instance-dir", str(d), "how many rows"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["valid"] is True
    rc = run_argv(["agent", "plan", "--instance-dir", str(d),
                   "--goal", "how many rows"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["valid"] is True
    plan_id = out["plan_id"]
    rc = run_argv(["agent", "run", "--instance-dir", str(d),
                   "--plan-id", plan_id, "--wait"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["run"]["status"] == "done"
    rid = out["run_id"]
    rc = run_argv(["agent", "status", "--instance-dir", str(d),
                   "--run-id", rid])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["status"] == "done"
    rc = run_argv(["agent", "explain", "--instance-dir", str(d),
                   "--id", rid])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["found"] is True
    rc = run_argv(["missions", "--instance-dir", str(d)])
    out = json.loads(capsys.readouterr().out)
    assert rc == 0 and out["ok"] is True


def test_store_cleanup_removes_expired_runs_and_dependents(env, monkeypatch):
    import time as _time
    d, inst, loop = env
    plan = loop.plan({"goal": "old", "steps": [
        {"kind": "ask", "question": "how many rows"}]})
    out = loop.start_run(plan_id=plan["plan_id"], wait=True)
    rid = out["run_id"]
    loop.store._conn.execute("UPDATE runs SET created=0 WHERE run_id=?",
                             (rid,))
    loop.store._conn.commit()
    loop.store.cleanup(now=_time.time())
    assert loop.store.get_run(rid) is None
    assert loop.store.get_steps(rid) == []
    assert loop.store.get_events(rid) == []


def test_multi_role_scoped_discovery_and_ask(tmp_path):
    d, _inst = _make(tmp_path, name="alpha")
    (d / "acl.json").write_text(json.dumps({"roles": {
        "reader": {"allow": ["count_rows"]}}}), encoding="utf-8")
    base, _srv, ht = _serve_multi(tmp_path, names=("alpha",),
                                  auth="mtoken")
    try:
        code, caps = _req(base, "GET", "/capabilities",
                          key="mtoken",
                          headers={"X-NeuralOS-Role": "reader"})
        assert code == 200
        assert caps["capabilities"]
        assert {c["name"] for c in caps["capabilities"]} == {
            "count_rows"}
        assert all(c["role"] == "reader" for c in caps["capabilities"])
        code, ans = _req(base, "POST", "/ask",
                         {"question": "how many rows",
                          "instance": "alpha"}, key="mtoken",
                         headers={"X-NeuralOS-Role": "reader"})
        assert code == 200
        assert ans["provenance"]["role"] == "reader"
        code, denied = _req(base, "POST", "/ask",
                            {"question": "how many rows",
                             "instance": "alpha"}, key="mtoken",
                            headers={"X-NeuralOS-Role": "ghost"})
        assert code == 403
        code, denied2 = _req(base, "GET", "/capabilities", key="mtoken",
                             headers={"X-NeuralOS-Role": "ghost"})
        assert code == 403
    finally:
        ht.shutdown()


def test_bundled_docs_topic_agent_loops(capsys):
    from neuralosd import docs
    text = docs("agent-loops")
    assert "Agent loops" in text and "/agent/trace" in text


def test_tool_bundle_and_plan_scope(env):
    from neuralosd.agentloop import tool_bundle
    _d, inst, loop = env
    bundle = tool_bundle(inst.router.metas,
                         names=["count_rows", "rows_by_region"])
    assert bundle["count"] == 2
    assert bundle["names"] == ["count_rows", "rows_by_region"]
    assert bundle["token_estimate"] > 0
    assert all(t["profile"] == "compact" for t in bundle["tools"])
    full = tool_bundle(inst.router.metas, names="count_rows", detail="full")
    assert full["count"] == 1 and full["tools"][0]["profile"] == "full"
    with pytest.raises(LoopError):
        tool_bundle(inst.router.metas, names=["missing_probe"])
    bad = normalize_plan(inst, {
        "goal": "scoped",
        "tools": ["count_rows"],
        "steps": [{"kind": "probe", "probe": "rows_by_region",
                   "args": {"region": "EMEA"}}]})
    assert bad["valid"] is False
    assert "outside the plan's task-scoped tools bundle" in " ".join(
        bad["errors"])
    # ask routing outside the bundle is refused as tool_not_in_bundle
    plan, _out, run = _run_plan(loop, {
        "goal": "scoped ask", "tools": ["total_revenue"],
        "steps": [{"kind": "ask", "question": "how many rows"}]})
    assert run["status"] == "failed"
    assert run["steps"][0]["status"] == "refused"
    out = run["steps"][0]["output"]
    assert out["refusal_reason"] == "tool_not_in_bundle"
    assert out["refusal"]["retryable"] is False
    # in-bundle ask succeeds
    _p, _o, run2 = _run_plan(loop, {
        "goal": "scoped ok", "tools": ["total_revenue"],
        "steps": [{"kind": "ask", "question": "total revenue"}]})
    assert run2["status"] == "done"


def test_policy_denial_records_rule_id(env):
    _d, inst, loop = env

    def deny(question, probe, args):
        return "POL-001-no-export"

    loop.router.policy_hooks.append(deny)
    plan, _out, run = _run_plan(loop, {
        "goal": "denied", "on_failure": "continue",
        "steps": [{"kind": "probe", "probe": "count_rows", "args": {}}]})
    step = run["steps"][0]
    assert step["status"] == "failed"
    assert step["output"]["code"] == "policy_denied"
    assert step["output"]["rule_id"] == "POL-001-no-export"


def test_api_agent_tools_bundle(api):
    base, _d, _inst = api
    code, body = _req(base, "GET",
                      "/v1/instances/fake/agent/tools?names=count_rows"
                      "&detail=compact")
    assert code == 200
    assert body["count"] == 1
    assert body["tools"][0]["name"] == "count_rows"
    assert body["token_estimate"] > 0
    code, body = _req(base, "GET",
                      "/v1/instances/fake/agent/tools?detail=full")
    assert code == 200 and body["detail"] == "full"


def test_approval_callback_and_expiry(env):
    import http.server
    _d, inst, loop = env
    received = []

    class Hook(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            received.append(json.loads(self.rfile.read(n) or b"{}"))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Hook)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/hook"
        plan = loop.plan({
            "goal": "cb", "callback_url": url,
            "steps": [{"kind": "write", "probe": "provision_access",
                       "args": {}}]})
        assert plan["valid"] is True
        assert plan["callback_url"] == url
        bad = normalize_plan(inst, {
            "goal": "bad cb", "callback_url": "file:///etc/passwd",
            "steps": [{"kind": "ask", "question": "how many rows"}]})
        assert bad["valid"] is False
        loop.approve_plan(plan["plan_id"], approved=True)
        out = loop.start_run(plan_id=plan["plan_id"],
                             capabilities=["read", "write"], wait=True)
        pending = [a for a in loop.approvals(status="pending")
                   if a["run_id"] == out["run_id"]]
        loop.decide_approval(pending[0]["token"], True, by="tester")
        loop.wait(out["run_id"], timeout_ms=5000)
        for _ in range(100):
            if received:
                break
            time.sleep(0.02)
        assert received and received[0]["event"] == "approval_approved"
    finally:
        srv.shutdown()

    # expiry: an approval past its expiry cannot be decided and resume fails
    plan2 = loop.plan({"goal": "exp", "approval_ttl": 5,
                       "steps": [{"kind": "write",
                                  "probe": "provision_seat", "args": {}}]})
    loop.approve_plan(plan2["plan_id"], approved=True)
    out2 = loop.start_run(plan_id=plan2["plan_id"],
                          capabilities=["read", "write"], wait=True)
    pend2 = [a for a in loop.approvals(status="pending")
             if a["run_id"] == out2["run_id"]]
    token = pend2[0]["token"]
    loop.store._conn.execute(
        "UPDATE approvals SET expires=0 WHERE token=?", (token,))
    loop.store._conn.commit()
    with pytest.raises(LoopError) as exc:
        loop.decide_approval(token, True, by="tester")
    assert exc.value.code == "conflict"
    loop.resume(out2["run_id"], token=out2["run_token"], wait=True)
    failed = loop.wait(out2["run_id"], timeout_ms=2000)
    assert failed["status"] == "failed"
    assert failed["stop_reason"] == "approval_expired"
