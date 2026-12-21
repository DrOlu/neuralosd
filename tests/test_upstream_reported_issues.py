"""Regression tests for reported upstream neuralosd issues.

Everything here is synthetic and offline: temporary instance directories,
fake probes and local loopback servers only — no live instances, data,
credentials or hostnames.
"""
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from neuralosd import probe as probe_dec
from neuralosd import writes
from neuralosd._cmd import ask as ask_cmd
from neuralosd._cmd._common import load_instance
from neuralosd.hitl import ConfirmRequired, ConfirmStore
from neuralosd.multi import MultiInstanceServer, make_handler
from neuralosd.plugins.providers import ModelProvider, fallback_from_provider
from neuralosd.router import NoResults, Router
from neuralosd.service import serve


# ── helpers ───────────────────────────────────────────────────────────────

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _classic(tmp_path, name, menu, bridge):
    d = tmp_path / name
    _write(d / "needle_menu.json", json.dumps(menu))
    _write(d / "bridge.py", bridge)
    return d


def _probes_instance(tmp_path, name, src):
    d = tmp_path / name
    _write(d / "probes.py", src)
    return d


def _http(base, method, path, body=None, headers=None):
    hdrs = {"Content-Type": "application/json"}
    hdrs.update(headers or {})
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method,
                                 headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            raw = r.read()
            return r.status, json.loads(raw or b"{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        return exc.code, json.loads(raw or b"{}")


def _wait_health(base, path="/healthz", headers=None):
    for _ in range(120):
        try:
            req = urllib.request.Request(base + path, headers=headers or {})
            urllib.request.urlopen(req, timeout=1).read()
            return
        except Exception:                              # noqa: BLE001
            time.sleep(0.05)
    raise AssertionError("server did not start")


def _start_multi(tmp_path, probes_src="", auth_token="secret-token"):
    estate = tmp_path / "estate"
    _probes_instance(estate, "a", probes_src)
    server = MultiInstanceServer(instances_dir=str(estate))
    httpd = ThreadingHTTPServer(("127.0.0.1", 0),
                                make_handler(server, auth_token=auth_token))
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    _wait_health(base)
    return base, httpd


def _start_service(inst, auth_token="tok"):
    port = _free_port()
    thread = threading.Thread(
        target=serve,
        kwargs={"instance": inst, "port": port, "host": "127.0.0.1",
                "auth_token": auth_token},
        daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    _wait_health(base)
    return base


ROW_PROBES = '''\
from neuralosd import probe

@probe(description="Count rows", triggers=["how many rows"],
       name="row_count")
def row_count():
    return {"count": 3}

PROBES = [row_count]
'''


# ── Issue 1: read vs write overlap and tie-breaking ───────────────────────

def _overlap_probes(order, fired):
    def read_users():
        return {"count": 3}

    def create_user():
        fired.append("create")
        return {"ok": True}

    read = probe_dec(
        description="List users", triggers=["list users", "user status",
                                            "show users"],
        name="list_users")(read_users)
    write = probe_dec(
        description="Create user", triggers=["list users", "user status",
                                             "show users", "create user"],
        name="create_user", write=True)(create_user)
    return [read, write] if order == "read-first" else [write, read]


@pytest.mark.parametrize("order", ["read-first", "write-first"])
def test_read_question_never_selects_overlapping_write_probe(tmp_path, order):
    fired = []
    router = Router(_overlap_probes(order, fired),
                    cache_file=str(tmp_path / "c.json"),
                    audit_file=str(tmp_path / "a.jsonl"),
                    config_dir=str(tmp_path))
    for question in ("list users", "user status", "show users"):
        dry = router.dry_run(question)
        assert dry["probe"] == "list_users", (order, question, dry)
        env = router.ask(question, use_cache=False)
        assert env["probe"] == "list_users", (order, question, env)
        assert env["results"][0]["count"] == 3
    assert fired == []


@pytest.mark.parametrize("write_first", [False, True])
def test_read_write_tie_breaks_toward_read_in_either_registration_order(
        tmp_path, write_first):
    fired = []
    args = {"region": {"type": "enum", "values": ["EMEA", "APAC"]}}
    read = probe_dec(
        description="Run report status",
        triggers=["run report", "report status"], args=args,
        name="report_status")(lambda region: {"region": region, "rows": 1})

    def write_report(region):
        fired.append(region)
        return {"ok": True, "region": region}

    write = probe_dec(
        description="Run report status",
        triggers=["run report", "report status"], args=args,
        name="report_write", write=True)(write_report)
    probes = [write, read] if write_first else [read, write]
    router = Router(probes, cache_file=str(tmp_path / "c.json"),
                    audit_file=str(tmp_path / "a.jsonl"),
                    config_dir=str(tmp_path))
    question = "run report for region EMEA"
    dry = router.dry_run(question)
    assert dry["probe"] == "report_status", dry
    env = router.ask(question, use_cache=False)
    assert env["probe"] == "report_status", env
    assert env["results"][0]["rows"] == 1
    assert fired == []


def test_action_question_still_reaches_a_write_probe_and_plans(tmp_path):
    fired = []
    write = probe_dec(
        description="Create a user account", triggers=["create user"],
        name="create_user", write=True)(
            lambda: fired.append(1) or {"ok": True, "_target": "usr-1"})
    router = Router([write], cache_file=str(tmp_path / "c.json"),
                    audit_file=str(tmp_path / "a.jsonl"),
                    config_dir=str(tmp_path))
    assert router.dry_run("create user")["probe"] == "create_user"
    with pytest.raises(ConfirmRequired) as exc:
        router.ask("create user", use_cache=False)
    assert exc.value.plan_id.startswith("plan-")
    assert fired == []


# ── Issue 2: only probes exposed by the instance contract dispatch ────────

def test_classic_menu_does_not_expose_undeclared_bridge_callable(tmp_path):
    bridge = '''\
def visible_count():
    return {"count": 1}

def hidden_secret():
    return {"secret": 42}
'''
    d = _classic(tmp_path, "classic", [{
        "name": "visible_count", "description": "Visible count",
        "triggers": ["visible count"],
        "parameters": {"type": "object", "properties": {}}}], bridge)
    inst = load_instance(str(d))
    assert [m.name for m in inst.router.metas] == ["visible_count"]
    assert [m["name"] for m in inst.menu] == ["visible_count"]
    with pytest.raises(NoResults) as exc:
        inst.ask("hidden secret", use_cache=False)
    assert exc.value.envelope["refusal_reason"] == "no_probe_matches"
    assert exc.value.envelope["probe"] is None


def test_probes_py_probes_list_hides_unregistered_decorated_probe(tmp_path):
    src = '''\
from neuralosd import probe

@probe(description="Visible count", triggers=["visible count"],
       name="visible_count")
def visible_count():
    return {"count": 1}

@probe(description="Hidden secret", triggers=["hidden secret"],
       name="hidden_secret")
def hidden_secret():
    return {"secret": 42}

PROBES = [visible_count]
'''
    d = _probes_instance(tmp_path, "decorated", src)
    inst = load_instance(str(d))
    assert [m.name for m in inst.router.metas] == ["visible_count"]
    with pytest.raises(NoResults) as exc:
        inst.ask("hidden secret", use_cache=False)
    assert exc.value.envelope["refusal_reason"] == "no_probe_matches"


def test_model_fallback_result_for_unexposed_probe_is_refused(tmp_path):
    visible = probe_dec(description="Visible", triggers=["visible question"],
                        name="visible")(lambda: {"v": 1})

    def fallback(question, metas):
        return [{"leaked": True, "_tool": "hidden_not_exposed"}]

    router = Router([visible], model_fallback=fallback,
                    cache_file=str(tmp_path / "c.json"),
                    audit_file=str(tmp_path / "a.jsonl"),
                    config_dir=str(tmp_path))
    with pytest.raises(NoResults) as exc:
        router.ask("xyzzy plugh", use_cache=False)
    env = exc.value.envelope
    assert env["refusal_reason"] == "no_probe_matches"
    assert env["probe"] is None
    assert env["results"] is None
    assert "hidden_not_exposed" in env["error"]
    assert "leaked" not in json.dumps(env)


def test_model_fallback_cannot_pick_menu_probe_outside_offered_candidates(
        tmp_path):
    caged = probe_dec(
        description="Revenue by period",
        triggers=["revenue by period"],
        args={"period": {"type": "enum", "values": ["monthly", "annual"]}},
        name="revenue_by_period")(lambda period: {"period": period})
    other = probe_dec(description="Other read", triggers=["other question"],
                      name="other_read")(lambda: {"ok": True})
    seen = {}

    def fallback(question, metas):
        seen["names"] = [m.name for m in metas]
        return [{"ok": True, "_tool": "other_read"}]

    router = Router([caged, other], model_fallback=fallback,
                    cache_file=str(tmp_path / "c.json"),
                    audit_file=str(tmp_path / "a.jsonl"),
                    config_dir=str(tmp_path))
    with pytest.raises(NoResults) as exc:
        router.ask("revenue by period", use_cache=False)
    assert seen["names"] == ["revenue_by_period"]
    assert exc.value.envelope["refusal_reason"] == "no_probe_matches"
    assert "other_read" in exc.value.envelope["error"]


@pytest.mark.parametrize("gated", ["write", "confirm"])
def test_model_fallback_never_executes_write_or_confirm_probe(tmp_path,
                                                              gated):
    fired = []
    kwargs = {"write": True} if gated == "write" else {"confirm": True}
    probe = probe_dec(description="Gated action", triggers=["gated action"],
                      name="gated_action", **kwargs)(
        lambda: fired.append(gated) or {"ok": True, "_target": "u-1"})

    class PickGated(ModelProvider):
        def select(self, question, menu, k=8):
            return {"probe": "gated_action", "args": {}}

    # Direct provider adapter refuses a gated probe.
    direct = fallback_from_provider(PickGated())
    assert direct("anything", [probe._probe]) is None
    assert fired == []

    # Router never offers a write/confirm probe to a fallback, so even an
    # unrelated question cannot execute it without plan/confirmation.
    router = Router([probe], model_fallback=fallback_from_provider(
        PickGated()), cache_file=str(tmp_path / "c.json"),
        audit_file=str(tmp_path / "a.jsonl"), config_dir=str(tmp_path))
    with pytest.raises(NoResults) as exc:
        router.ask("please do the thing", use_cache=False)
    assert exc.value.envelope["refusal_reason"] == "no_probe_matches"
    assert fired == []
    assert not Path(writes.journal_path(str(tmp_path))).exists()


def test_model_bridge_filters_gated_probes_before_building_engine(monkeypatch):
    from neuralosd._cmd import model_bridge
    write = probe_dec(description="Write", triggers=["write thing"],
                      name="write_thing", write=True)(lambda: {"ok": True})
    confirm = probe_dec(description="Confirm", triggers=["confirm thing"],
                        name="confirm_thing", confirm=True)(
                            lambda: {"ok": True})
    called = []
    monkeypatch.setattr(model_bridge, "_get_engine",
                        lambda metas: called.append(metas) or None)
    assert model_bridge.model_ask("anything", [write._probe,
                                               confirm._probe]) is None
    assert called == []


# ── Issue 3: multi-instance /ask honours --auth-token ──────────────────────

def test_multi_instance_ask_requires_and_honours_auth_token(tmp_path):
    base, httpd = _start_multi(tmp_path, ROW_PROBES, auth_token="secret-token")
    try:
        body = {"question": "how many rows"}
        assert _http(base, "POST", "/a/ask", body)[0] == 401
        assert _http(base, "POST", "/a/ask", body,
                     headers={"Authorization": "Bearer wrong"})[0] == 401
        assert _http(base, "POST", "/a/ask", body,
                     headers={"X-API-Token": "wrong"})[0] == 401
        code, out = _http(base, "POST", "/a/ask", body,
                          headers={"Authorization": "Bearer secret-token"})
        assert code == 200 and out["probe"] == "row_count"
        assert out["results"][0]["count"] == 3
        code, out = _http(base, "POST", "/a/ask", body,
                          headers={"X-API-Token": "secret-token"})
        assert code == 200 and out["probe"] == "row_count"
        # The un-namespaced /ask path is locked down too.
        assert _http(base, "POST", "/ask", body)[0] == 401
        # Liveness remains open.
        assert _http(base, "GET", "/healthz")[0] == 200
    finally:
        httpd.shutdown()
        httpd.server_close()


# ── Issue 4: write-plan and confirmation enforcement ───────────────────────

AUTO_WRITE_MENU = [{
    "name": "create_user",
    "description": "Create a user account",
    "triggers": ["create user"],
    "parameters": {"type": "object", "properties": {}},
    "write": True,
    "auto_execute": True,
    "undo": "revoke_user",
}]

CONFIRM_MENU = [{
    "name": "submit_payroll",
    "description": "Submit payroll",
    "triggers": ["submit payroll"],
    "parameters": {"type": "object", "properties": {}},
    "confirm": True,
    "auto_execute": True,
}]

SIDE_EFFECT_BRIDGE = '''\
import os

def _ran():
    return os.path.exists(os.path.join(os.path.dirname(__file__), "ran.txt"))

def create_user():
    open(os.path.join(os.path.dirname(__file__), "ran.txt"), "w").write("x")
    return {"ok": True, "_target": "usr-1"}

def revoke_user(target, reason):
    return {"ok": True}

def submit_payroll():
    open(os.path.join(os.path.dirname(__file__), "ran.txt"), "w").write("x")
    return {"submitted": True}
'''


def test_auto_execute_write_menu_still_plans_and_never_executes_on_ask(
        tmp_path):
    d = _classic(tmp_path, "auto-write", AUTO_WRITE_MENU, SIDE_EFFECT_BRIDGE)
    inst = load_instance(str(d))
    assert inst.router.dry_run("create user")["probe"] == "create_user"
    assert inst.router.confirm_store is None
    with pytest.raises(ConfirmRequired) as exc:
        inst.ask("create user", use_cache=False)
    assert exc.value.plan_id.startswith("plan-")
    assert not (d / "ran.txt").exists()
    rows = writes.read_journal(str(d))
    assert [r["op"] for r in rows] == ["plan"]
    assert rows[0]["probe"] == "create_user"

    # With a store, confirmation applies the journaled plan exactly once.
    store = ConfirmStore()
    inst.router.confirm_store = store
    with pytest.raises(ConfirmRequired) as exc:
        inst.ask("create user", use_cache=False)
    out = store.confirm(exc.value.token)
    assert out["mode"] == "applied"
    assert out["write"]["state"] == "applied"
    assert (d / "ran.txt").exists()
    assert [r["op"] for r in writes.read_journal(str(d))] == ["plan", "apply"]
    again = store.confirm(exc.value.token)
    assert again["code"] == "already_used"


def test_confirm_menu_always_pauses_without_store_and_rejects_injection(
        tmp_path):
    d = _classic(tmp_path, "auto-confirm", CONFIRM_MENU, SIDE_EFFECT_BRIDGE)
    inst = load_instance(str(d))
    assert inst.router.dry_run("submit payroll")["probe"] == "submit_payroll"
    assert inst.router.confirm_store is None
    with pytest.raises(ConfirmRequired):
        inst.ask("submit payroll", use_cache=False)
    assert not (d / "ran.txt").exists()
    # The injected kwarg is not an approval path: it is rejected outright.
    with pytest.raises(TypeError):
        inst.ask("submit payroll", confirm="CONFIRM")
    assert not (d / "ran.txt").exists()

    # A store makes it a genuine two-step HITL flow.
    store = ConfirmStore()
    inst.router.confirm_store = store
    with pytest.raises(ConfirmRequired) as exc:
        inst.ask("submit payroll", use_cache=False)
    assert not (d / "ran.txt").exists()
    out = store.confirm(exc.value.token)
    assert out["mode"] == "confirmed"
    assert (d / "ran.txt").exists()


def test_confirm_probe_in_probes_py_pauses_in_library_and_cli(tmp_path,
                                                               capsys):
    src = '''\
import os
from neuralosd import probe

@probe(description="Submit payroll", triggers=["submit payroll"],
       name="submit_payroll", confirm=True)
def submit_payroll():
    open(os.path.join(os.path.dirname(__file__), "ran.txt"), "w").write("x")
    return {"submitted": True}

PROBES = [submit_payroll]
'''
    d = _probes_instance(tmp_path, "probes-confirm", src)
    inst = load_instance(str(d))
    with pytest.raises(ConfirmRequired):
        inst.ask("submit payroll", use_cache=False)
    assert not (d / "ran.txt").exists()

    # CLI ask has no token store: it must print a pending envelope, not run.
    args = SimpleNamespace(instance_dir=str(d), batch=None, as_of=None,
                           model=False, role=None, model_provider=None,
                           plugin_dir=None, strict=False, explain=False,
                           question=["submit payroll"], auto_extend=False,
                           auto_write=False, auto_model=None,
                           auto_provider=None, auto_timeout=None,
                           auto_max_per_hour=None)
    rc = ask_cmd.run(args)
    assert rc == 0
    env = json.loads(capsys.readouterr().out)
    assert env["mode"] == "pending_confirmation"
    assert env["probe"] == "submit_payroll"
    assert not (d / "ran.txt").exists()


def test_service_ask_confirmation_menu_ignores_extra_confirm_field(tmp_path):
    d = _classic(tmp_path, "svc-confirm", CONFIRM_MENU, SIDE_EFFECT_BRIDGE)
    inst = load_instance(str(d))
    base = _start_service(inst, auth_token="tok")
    headers = {"Authorization": "Bearer tok"}
    code, body = _http(base, "POST", "/ask",
                       {"question": "submit payroll", "confirm": "CONFIRM"},
                       headers=headers)
    assert code == 202, body
    assert body["mode"] == "pending_confirmation"
    assert not (d / "ran.txt").exists()
    token = body["confirm_token"]
    code, done = _http(base, "POST", f"/v1/confirm/{token}", {},
                       headers=headers)
    assert code == 200 and done["mode"] == "confirmed"
    assert (d / "ran.txt").exists()
    code, _ = _http(base, "POST", f"/v1/confirm/{token}", {}, headers=headers)
    assert code == 404


def test_service_auto_execute_write_menu_plans_then_confirms_once(tmp_path):
    d = _classic(tmp_path, "svc-write", AUTO_WRITE_MENU, SIDE_EFFECT_BRIDGE)
    inst = load_instance(str(d))
    base = _start_service(inst, auth_token="tok")
    headers = {"Authorization": "Bearer tok"}
    code, body = _http(base, "POST", "/ask",
                       {"question": "create user", "confirm": "CONFIRM"},
                       headers=headers)
    assert code == 202, body
    assert body["mode"] == "pending_confirmation"
    assert body["plan_id"].startswith("plan-")
    assert not (d / "ran.txt").exists()
    assert [r["op"] for r in writes.read_journal(str(d))] == ["plan"]
    code, done = _http(base, "POST", f"/v1/confirm/{body['confirm_token']}",
                       {}, headers=headers)
    assert code == 200 and done["mode"] == "applied"
    assert done["write"]["state"] == "applied"
    assert (d / "ran.txt").exists()
    assert [r["op"] for r in writes.read_journal(str(d))] == ["plan", "apply"]


def test_multi_confirm_route_is_authenticated_and_single_use(tmp_path):
    base, httpd = _start_multi(
        tmp_path,
        '''\
import os
from neuralosd import probe

@probe(description="Submit payroll", triggers=["submit payroll"],
       name="submit_payroll", confirm=True)
def submit_payroll():
    open(os.path.join(os.path.dirname(__file__), "ran.txt"), "w").write("x")
    return {"submitted": True}

PROBES = [submit_payroll]
''', auth_token="secret-token")
    try:
        headers = {"Authorization": "Bearer secret-token"}
        code, body = _http(base, "POST", "/a/ask",
                           {"question": "submit payroll",
                            "confirm": "CONFIRM"}, headers=headers)
        assert code == 409, body
        assert body["mode"] == "pending_confirmation"
        assert body["probe"] == "submit_payroll"
        token = body["confirm_token"]
        ran = tmp_path / "estate" / "a" / "ran.txt"
        assert not ran.exists()
        assert _http(base, "POST", f"/a/confirm/{token}", {})[0] == 401
        code, done = _http(base, "POST", f"/a/confirm/{token}", {},
                           headers=headers)
        assert code == 200 and done["mode"] == "confirmed"
        assert done["content_trust"] == "untrusted"
        assert ran.exists()
        code, again = _http(base, "POST", f"/a/confirm/{token}", {},
                            headers=headers)
        assert code == 404 and again["code"] == "already_used"
    finally:
        httpd.shutdown()
        httpd.server_close()


# ── Issue 5: golden error-field classification (verify fixed) ─────────────

@pytest.mark.parametrize("result,passes", [
    ({"error": None, "count": 3}, True),
    ({"error": "", "count": 3}, True),
    ({"error": 0, "count": 3}, True),
    ({"error": ["not an error"], "count": 3}, True),
    ({"count": 3}, True),
    ({"error": "source unavailable"}, False),
])
def test_golden_error_field_classification_is_permanent(tmp_path, result,
                                                        passes):
    src = (
        "from neuralosd import probe\n"
        f"_RESULT = {result!r}\n"
        "@probe(description='Count rows', triggers=['how many rows'], "
        "name='row_count')\n"
        "def row_count():\n"
        "    return dict(_RESULT)\n"
        "PROBES = [row_count]\n")
    d = _probes_instance(tmp_path, f"err-{passes}-{abs(hash(str(result)))}",
                         src)
    inst = load_instance(str(d))
    summary = inst.golden_run({"items": [
        {"q": "how many rows", "expect_probe": "row_count"}]})
    if passes:
        assert summary["correct"] == 1 and summary["wrong"] == 0, summary
    else:
        assert summary["correct"] == 0 and summary["wrong"] == 1, summary
