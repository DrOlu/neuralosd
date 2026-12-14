"""3.11.20 — classic-menu writes, read/write separation, multi auth, paraphrase.

The reviewer's five findings, pinned:

* a classic `needle_menu.json` can declare `write`, `undo` and risk fields;
* a read question cannot reach a write probe by trigger overlap;
* multi-instance serving refuses to start without a credential, and honours
  a role header;
* `eval --paraphrase` requires three phrasings to pick the same probe.
"""
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from neuralosd import probe as probe_dec
from neuralosd._cmd._common import load_instance
from neuralosd.eval import evaluate
from neuralosd.hitl import ConfirmRequired
from neuralosd.instance import Instance
from neuralosd.multi import MultiInstanceServer, serve_multi
from neuralosd.router import Router


# ── classic menu: a write is declarable, and it does not run on ask ───────

MENU = [{
    "name": "create_user",
    "description": "Create a user account",
    "parameters": {"type": "object", "properties": {}},
    "triggers": ["create user"],
    "write": True,
    "undo": "revoke_user",
    "risk_class": "master_data",
    "preflight": "check_user",
}]

BRIDGE = '''
import os

def check_user(args):
    return {"ok": True, "checks": ["not a duplicate"],
            "before": {}, "after": {}}

def create_user():
    open(os.path.join(os.path.dirname(__file__), "ran.txt"), "w").write("x")
    return {"ok": True, "_target": "usr-9"}

def revoke_user(target, reason):
    return {"ok": True}
'''


def _classic(tmp_path):
    d = tmp_path / "classic"
    d.mkdir()
    (d / "needle_menu.json").write_text(json.dumps(MENU), encoding="utf-8")
    (d / "bridge.py").write_text(BRIDGE, encoding="utf-8")
    return d


def test_a_classic_menu_entry_can_declare_a_write(tmp_path):
    d = _classic(tmp_path)
    inst = load_instance(str(d))
    meta = next(m for m in inst.router.metas if m.name == "create_user")
    assert meta.write is True
    assert meta.risk_class == "master_data"
    assert callable(meta.undo) and callable(meta.preflight)


def test_a_classic_write_does_not_execute_on_ask(tmp_path):
    d = _classic(tmp_path)
    inst = load_instance(str(d))
    with pytest.raises(ConfirmRequired) as exc:
        inst.ask("create user")
    assert exc.value.plan_id.startswith("plan-")
    assert not (d / "ran.txt").exists()   # the probe never ran


# ── read questions cannot reach a write probe ────────────────────────────

def _router(tmp_path):
    read = probe_dec(description="Count users", triggers=["user count"],
                     name="user_count")(lambda: {"count": 3})
    write = probe_dec(description="Create a user", triggers=["create user"],
                      name="create_user", write=True)(lambda: {"ok": True})
    return Router([read, write],
                  cache_file=str(tmp_path / ".cache.json"),
                  audit_file=str(tmp_path / "audit.jsonl"),
                  config_dir=str(tmp_path))


def test_a_health_question_cannot_reach_a_write_probe(tmp_path):
    router = _router(tmp_path)
    for question in ("health check", "find user", "user count"):
        out = router.dry_run(question)
        assert out.get("probe") != "create_user", question


def test_an_action_question_still_reaches_the_write_probe(tmp_path):
    router = _router(tmp_path)
    assert router.dry_run("create user").get("probe") == "create_user"
    with pytest.raises(ConfirmRequired) as exc:
        router.ask("create user")
    assert exc.value.probe_name == "create_user"


# ── multi-instance: a credential is required; roles are honoured ──────────

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_multi_refuses_to_start_without_a_credential(tmp_path):
    from neuralosd._cmd import serve as serve_cmd

    d = tmp_path / "estate"
    d.mkdir()
    args = SimpleNamespace(
        instances_dir=str(d), port=8899, host="127.0.0.1",
        auth_token=None, api_key=None, api_key_file=None, no_auth=False,
        strict=False, unix_socket=None, no_tcp=False)
    with pytest.raises(SystemExit) as exc:
        serve_cmd.run_multi(args)
    assert "credential" in str(exc.value)


def test_multi_honours_the_role_header(tmp_path):
    d = tmp_path / "estate"
    inst_dir = d / "a"
    inst_dir.mkdir(parents=True)
    (inst_dir / "probes.py").write_text(
        "from neuralosd import probe\n"
        "@probe(description='count', triggers=['how many rows'], name='row_count')\n"
        "def row_count():\n    return {'count': 1}\n"
        "PROBES = [row_count]\n", encoding="utf-8")
    (inst_dir / "acl.json").write_text(json.dumps({"roles": {
        "reader": {"allow": ["row_count"]}}}), encoding="utf-8")
    server = MultiInstanceServer(instances_dir=str(d))
    port = _free_port()
    thread = threading.Thread(
        target=serve_multi,
        kwargs={"server": server, "host": "127.0.0.1", "port": port,
                "auth_token": "k"},
        daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(base + "/healthz", timeout=1).read()
            break
        except Exception:
            time.sleep(0.05)
    else:
        pytest.fail("multi server did not start")

    def post(path, headers):
        req = urllib.request.Request(
            base + path, data=json.dumps({"question": "how many rows"}).encode(),
            method="POST", headers={"Content-Type": "application/json", **headers})
        try:
            with urllib.request.urlopen(req, timeout=3) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    code, body = post("/a/ask", {"Authorization": "Bearer k",
                                  "X-NeuralOS-Role": "nope"})
    assert code == 403 and "role" in body["error"]
    code, body = post("/a/ask", {"Authorization": "Bearer k"})
    assert code == 200 and body["probe"] == "row_count"


# ── eval --paraphrase: three phrasings, one winner ───────────────────────

def test_paraphrase_passes_when_all_three_route(tmp_path):
    read = probe_dec(description="Count rows", triggers=["how many rows"],
                     name="row_count")(lambda: {"count": 1})
    report = evaluate(Instance(name="t", probes=[read],
                               state_dir=str(tmp_path)), str(tmp_path),
                      paraphrase=True)
    assert report["summary"]["paraphrase_tested"] == 1
    assert report["summary"]["paraphrase_failed"] == 0


def test_summary_line_counts_paraphrase_failures():
    from neuralosd.eval import summary_line
    line = summary_line({"summary": {
        "probes": 1, "routable": 1, "needs_argument": 0,
        "executed": 0, "traps": 0, "traps_refused": 0,
        "shape_drift": 0, "answered_traps": 0,
        "paraphrase_failed": 2}})
    assert "2 paraphrase failure" in line


def test_paraphrase_is_reported_per_probe(tmp_path):
    read = probe_dec(description="Count rows", triggers=["how many rows"],
                     name="row_count")(lambda: {"count": 1})
    report = evaluate(Instance(name="t", probes=[read],
                               state_dir=str(tmp_path)), str(tmp_path),
                      paraphrase=True)
    rows = report["paraphrase"]
    assert rows[0]["probe"] == "row_count"
    assert len(rows[0]["variants"]) == 3
