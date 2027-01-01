"""Plugin API v2, enterprise capabilities and REST improvements."""
import json
import os
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest

from neuralosd import probe as probe_dec
from neuralosd._cmd._common import load_instance
from neuralosd.api import Api, ApiState, serve_api
from neuralosd.plugins import (PluginError, PluginRecord, Registry,
                               load_manifest, validate_manifest)
from neuralosd.plugins.api import PluginContext
from neuralosd.plugins.config import layered_config, validate_config
from neuralosd.plugins.enterprise import (ApprovalWebhookChannel,
                                          EnvSecretProvider,
                                          FileCacheStore, FileStateStore,
                                          HashedKeyAuthProvider,
                                          HeaderTenantResolver, HttpExporter,
                                          JsonPolicyEngine, JsonlExporter,
                                          MappingSecretProvider,
                                          MemoryCacheStore, MemoryStateStore,
                                          RecordingNotifier, RedactTransformer,
                                          RequiredFieldValidator,
                                          StaticAuthProvider,
                                          WeightedRetriever, WormExporter)
from neuralosd.plugins.middleware import Pipeline
from neuralosd.plugins.sbom import (build_sbom, conformance_report,
                                    verify_instance_plugins)
from neuralosd.router import NoResults


def _manifest(**over):
    data = {
        "schema": "neuralosd.plugin/2", "name": "acme", "version": "1.0.0",
        "plugin_api": "2", "kinds": ["probes"],
        "entrypoint": "plugin:register", "runtime": "inprocess",
    }
    data.update(over)
    return data


def _plugin_dir(tmp_path, name, source, kinds=("probes",), **over):
    d = tmp_path / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.py").write_text(source, encoding="utf-8")
    data = _manifest(name=name, kinds=list(kinds),
                     **{k: v for k, v in over.items()
                        if k in ("permissions", "config_schema",
                                 "depends_on", "runtime", "command",
                                 "entrypoint", "sandbox", "scopes")})
    if over.get("plugin_api"):
        data["plugin_api"] = over["plugin_api"]
    (d / "neuralosd-plugin.json").write_text(
        json.dumps(data), encoding="utf-8")
    return d


def _inst_dir(tmp_path, plugins=None, probes_src=None):
    import pathlib
    base = pathlib.Path(tmp_path)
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
    return {"rows": 3}
''', encoding="utf-8")
    (d / "plugins.json").write_text(
        json.dumps({"plugins": plugins or []}), encoding="utf-8")
    return d


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _http(base, method, path, body=None, key="testkey", headers=None):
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
            raw = resp.read()
            try:
                payload = json.loads(raw.decode()) if raw else None
            except ValueError:
                payload = raw.decode()
            return resp.status, payload, dict(resp.headers)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            payload = json.loads(raw.decode()) if raw else None
        except ValueError:
            payload = raw.decode()
        return exc.code, payload, dict(exc.headers)


def _serve_instance(d, inst=None, api_keys=("testkey",), **kw):
    if inst is None:
        inst = load_instance(str(d))
    state = ApiState(d.name, str(d), inst)
    port = _free_port()
    kwargs = {"instance_dirs": [str(d)], "states": [state],
              "host": "127.0.0.1", "port": port, "api_keys": list(api_keys),
              "quiet": True}
    kwargs.update(kw)
    threading.Thread(target=serve_api, kwargs=kwargs, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(120):
        try:
            urllib.request.urlopen(base + "/healthz", timeout=1).read()
            break
        except Exception:
            time.sleep(0.05)
    return base, state, inst


# ── manifest / config / registry v2 ───────────────────────────────────────

def test_manifest_v2_accepts_new_kinds_and_rejects_bad_versions():
    kinds = ["transformer", "validator", "retriever", "auth_provider",
             "secret_provider", "cache_store", "state_store", "notifier",
             "approval_channel", "exporter", "tenant_resolver", "widget",
             "adapter", "policy_engine", "sandbox_runtime"]
    m = validate_manifest(_manifest(kinds=kinds, plugin_api="2",
                                    depends_on=["base"], scopes=["tenant"],
                                    tags=["ent"], sandbox="process",
                                    permissions={"secrets": ["env:TOKEN"],
                                                 "fs_read": ["/tmp"],
                                                 "timeout_seconds": 5}))
    assert m.plugin_api == "2" and m.depends_on == ["base"]
    assert m.sandbox == "process" and m.scopes == ["tenant"]
    assert validate_manifest(_manifest(plugin_api="1")).plugin_api == "1"
    with pytest.raises(PluginError, match="plugin API"):
        validate_manifest(_manifest(plugin_api="3"))
    with pytest.raises(PluginError, match="kind"):
        validate_manifest(_manifest(kinds=["nonsense"]))
    with pytest.raises(PluginError, match="sandbox"):
        validate_manifest(_manifest(sandbox="quantum"))
    with pytest.raises(PluginError, match="timeout_seconds"):
        validate_manifest(_manifest(permissions={"timeout_seconds": "x"}))


def test_config_schema_validation_and_layering(tmp_path, monkeypatch):
    schema = {"type": "object", "required": ["tag"],
              "properties": {"tag": {"type": "string", "pattern": "ok"},
                             "n": {"type": "integer", "minimum": 1},
                             "nested": {"type": "object",
                                        "properties": {"flag":
                                                       {"type": "boolean"}}}},
              "additionalProperties": False}
    assert validate_config({"tag": "ok1", "n": 2}, schema) == []
    errs = validate_config({"n": 0, "nested": {"flag": "x"}, "extra": 1},
                           schema)
    assert any("tag" in e for e in errs)
    assert any("minimum" in e for e in errs)
    assert any("additional" in e for e in errs)
    assert any("boolean" in e for e in errs)
    cfg = {"plugin_defaults": {"p": {"tag": "base", "n": 1}},
           "plugins": []}
    monkeypatch.setenv("NEURALOSD_PLUGIN_P_N", "5")
    out = layered_config(cfg, "p", {"config": {"tag": "ok1"}})
    assert out["tag"] == "ok1" and out["n"] == 5


def test_plugin_context_v2_registration_and_permissions(tmp_path):
    from neuralosd.plugins.manifest import load_manifest
    m = validate_manifest(_manifest(
        name="p", kinds=["exporter", "policy_engine", "widget"],
        permissions={"secrets": ["env:S"], "state": ["k1"]}))
    store = MemoryStateStore()
    ctx = PluginContext(m, str(tmp_path), {"a": 1}, state_store=store,
                        config_by_tenant={"t": {"a": 2}},
                        config_by_role={"r": {"a": 3}})
    assert ctx.config_for() == {"a": 1}
    assert ctx.config_for(tenant="t") == {"a": 2}
    assert ctx.config_for(tenant="t", role="r") == {"a": 3}
    assert ctx.has_permission("secrets", "env:S")
    assert not ctx.has_permission("secrets", "env:OTHER")
    assert not ctx.has_permission("fs_read", "/etc")
    ctx.state_set("k1", {"x": 1})
    assert ctx.state_get("k1") == {"x": 1}
    with pytest.raises(PluginError, match="permission"):
        ctx.state_get("k2")
    os.environ["S"] = "secret-value"
    try:
        assert ctx.resolve_secret("env:S") == "secret-value"
    finally:
        os.environ.pop("S", None)
    with pytest.raises(PluginError, match="permission"):
        ctx.resolve_secret("env:OTHER")
    ctx.register_exporter("e", lambda row: None)
    ctx.register_policy_engine("pe", JsonPolicyEngine([]))
    ctx.register_widget({"name": "w", "title": "Widget"})
    ctx.register_middleware("policy", lambda p: None, mode="veto")
    assert ctx.record.exporters and ctx.record.policy_engines
    assert ctx.record.widgets and ctx.record.middlewares


def test_registry_collects_all_v2_capabilities_and_capabilities_dict():
    m = validate_manifest(_manifest(name="x"))
    rec = PluginRecord(manifest=m)
    reg = Registry()
    reg.add(rec)
    reg.register_transformer(rec, "t", lambda v, c: v)
    reg.register_validator(rec, "v", lambda *a: None)
    reg.register_retriever(rec, "r", lambda q, ms, k=8: ms)
    reg.register_auth_provider(rec, "a", lambda h, t: None)
    reg.register_secret_provider(rec, "s", lambda r: None)
    reg.register_cache_store(rec, "mc", MemoryCacheStore())
    reg.register_state_store(rec, "ms", MemoryStateStore())
    reg.register_notifier(rec, "n", RecordingNotifier())
    reg.register_approval_channel(rec, "ac", lambda p: {})
    reg.register_exporter(rec, "e", lambda r: None)
    reg.register_tenant_resolver(rec, "tr", lambda h, i: None)
    reg.register_widget(rec, {"name": "w"})
    reg.register_adapter(rec, "ad", lambda spec: [])
    reg.register_policy_engine(rec, "pe", JsonPolicyEngine([]))
    reg.register_middleware(rec, "policy", lambda p: None, priority=5,
                            mode="veto")
    caps = reg.capabilities()
    for key in ("transformers", "validators", "retrievers",
                "auth_providers", "secret_providers", "cache_stores",
                "state_stores", "notifiers", "approval_channels", "exporters",
                "tenant_resolvers", "widgets", "adapters", "policy_engines",
                "middlewares"):
        assert caps[key], key
    assert reg.middlewares("policy")[0][1]["priority"] == 5


# ── enterprise helper units ────────────────────────────────────────────────

def test_enterprise_identity_policies_secrets_and_stores(tmp_path):
    import hashlib
    sp = StaticAuthProvider({"tok": {"subject": "u1", "roles": ["admin"],
                                     "tenant": "acme"}})
    ident = sp.authenticate({}, "tok")
    assert ident["subject"] == "u1" and ident["tenant"] == "acme"
    assert sp.authenticate({}, "bad") is None
    digest = hashlib.sha256(b"tok").hexdigest()
    hp = HashedKeyAuthProvider({digest: {"subject": "u2"}})
    assert hp.authenticate({}, "tok")["subject"] == "u2"
    assert hp.authenticate({}, "bad") is None
    res = HeaderTenantResolver(trusted_proxy=True, allowed=["acme"])
    assert res.resolve({"x-neuralos-tenant": "acme"}, {}) == "acme"
    assert res.resolve({"X-NeuralOS-Tenant": "acme"}, {}) == "acme"
    with pytest.raises(PluginError):
        res.resolve({"X-NeuralOS-Tenant": "evil"}, {})
    assert res.resolve({}, {"tenant": "acme"}) == "acme"
    pe = JsonPolicyEngine([
        {"id": "allow-admin", "probe": "*", "role": "admin", "effect": "allow"},
        {"id": "deny-refunds", "probe": "refunds*", "effect": "deny",
         "reason": "no_refunds"},
        {"id": "deny-args", "probe": "rows", "args": {"region": "X"},
         "effect": "deny", "reason": "bad_region"},
        {"id": "deny-text", "question_contains": ["salary", "band"],
         "effect": "deny", "reason": "pii"},
        {"id": "deny-tenant", "tenant": "evil", "effect": "deny",
         "reason": "tenant_blocked"},
    ])
    assert pe.evaluate({"probe": "refunds_list", "role": "user"})[
        "reason"] == "no_refunds"
    assert pe.evaluate({"probe": "refunds_list", "role": "admin"})[
        "allow"] is True
    assert pe.evaluate({"probe": "rows", "args": {"region": "X"}})[
        "reason"] == "bad_region"
    assert pe.evaluate({"probe": "rows", "question": "salary band"})[
        "reason"] == "pii"
    assert pe.evaluate({"probe": "rows", "tenant": "evil"})[
        "reason"] == "tenant_blocked"
    assert pe.evaluate({"probe": "rows"}) is None
    assert JsonPolicyEngine([], default_deny=True).evaluate({})[
        "reason"] == "policy_default_deny"
    os.environ["MYSECRET"] = "v"
    try:
        assert EnvSecretProvider().resolve("env:MYSECRET") == "v"
        assert MappingSecretProvider({"a": "b"}).resolve("a") == "b"
    finally:
        os.environ.pop("MYSECRET", None)
    ms = MemoryStateStore()
    ms.set("k", 1)
    assert ms.get("k") == 1 and ms.keys() == ["k"]
    ms.delete("k")
    assert ms.get("k") is None
    fs = FileStateStore(str(tmp_path / "state.json"))
    fs.set("k", {"v": 2})
    assert fs.get("k") == {"v": 2}
    fc = FileCacheStore(str(tmp_path / "cache.json"))
    fc.write({"a": {"x": 1}})
    assert fc.read() == {"a": {"x": 1}}
    n = RecordingNotifier()
    n.notify("evt", {"a": 1})
    assert n.events == [("evt", {"a": 1})]
    t = RedactTransformer(keys=["secret"], patterns=[r"\d{4}-\d{4}"])
    out = t.transform([{"secret": "x", "note": "card 1234-5678"}])
    assert out == [{"secret": "[redacted]", "note": "card [redacted]"}]
    assert RequiredFieldValidator("p", required=["a"], forbidden=["b"],
                                  reason="bad").validate("q", "p", {"a": 1}) \
        is None
    assert RequiredFieldValidator("p", required=["a"]).validate(
        "q", "p", {}) == "validator_blocked"
    class M:
        def __init__(self, name): self.name = name; self.description = ""
    metas = [M("a"), M("b")]
    w = WeightedRetriever({"b": 5})
    assert [m.name for m in w.rerank("b question", metas)] == ["b", "a"]


def test_exporters_jsonl_and_worm(tmp_path):
    j = JsonlExporter(str(tmp_path / "audit.jsonl"))
    j.export({"seq": 1, "x": 1})
    j.export({"seq": 2, "x": 2})
    lines = (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 and json.loads(lines[0])["seq"] == 1
    worm = WormExporter(str(tmp_path / "worm"))
    worm.export({"seq": 1, "probe": "a"})
    worm.export({"seq": 2, "probe": "b"})
    files = sorted((tmp_path / "worm").iterdir())
    assert len(files) == 2
    first = json.loads(files[0].read_text(encoding="utf-8"))
    second = json.loads(files[1].read_text(encoding="utf-8"))
    assert first["prev"] == "00" and second["prev"] == first["hash"]
    assert second["hash"] and first["hash"]


# ── loader: lifecycle, deps, bundles, config, cache/state stores ───────────

def test_dependencies_order_cycles_missing_and_bundles(tmp_path):
    src = '''from neuralosd import probe
@probe(description="X", triggers=["x probe"])
def x():
    return {"ok": True}
def register(ctx):
    ctx.register_probe(x)
'''
    base = _plugin_dir(tmp_path, "base", src)
    dep = _plugin_dir(tmp_path, "dep", src.replace("x probe", "dep probe"),
                      depends_on=["base"])
    # order even if dep listed first; dependency must be loaded first
    d = _inst_dir(tmp_path, plugins=[
        {"path": str(dep), "enabled": True, "name": "dep"},
        {"path": str(base), "enabled": True, "name": "base"}])
    inst = load_instance(str(d))
    names = [r for r in inst.plugins.registry.records]
    assert names.index("base") < names.index("dep")
    # missing dependency
    d2 = _inst_dir(tmp_path, plugins=[{"path": str(dep), "enabled": True}])
    with pytest.raises(PluginError, match="depends on"):
        load_instance(str(d2))
    # cycle
    cyc_a = _plugin_dir(tmp_path, "ca", src.replace("x probe", "ca probe"),
                        depends_on=["cb"])
    cyc_b = _plugin_dir(tmp_path, "cb", src.replace("x probe", "cb probe"),
                        depends_on=["ca"])
    d3 = _inst_dir(tmp_path, plugins=[{"path": str(cyc_a), "enabled": True},
                                      {"path": str(cyc_b), "enabled": True}])
    with pytest.raises(PluginError, match="cycle"):
        load_instance(str(d3))
    # bundle/profile filter
    d4 = _inst_dir(tmp_path, plugins=[
        {"path": str(base), "enabled": True, "name": "base"},
        {"path": str(dep), "enabled": True, "name": "dep"}])
    cfg = json.loads((d4 / "plugins.json").read_text(encoding="utf-8"))
    cfg["bundles"] = {"core": ["base"]}
    cfg["profile"] = "core"
    (d4 / "plugins.json").write_text(json.dumps(cfg), encoding="utf-8")
    inst4 = load_instance(str(d4))
    assert list(inst4.plugins.registry.records) == ["base"]
    # disabled/quarantined skipped, unknown profile fails
    cfg["profile"] = "missing"
    (d4 / "plugins.json").write_text(json.dumps(cfg), encoding="utf-8")
    with pytest.raises(PluginError, match="bundle/profile"):
        load_instance(str(d4))


def test_quarantine_disables_plugin_and_preserves_config(tmp_path):
    src = '''from neuralosd import probe
@probe(description="Q", triggers=["q probe"])
def q():
    return {"ok": True}
def register(ctx):
    ctx.register_probe(q)
'''
    plug = _plugin_dir(tmp_path, "qplug", src)
    d = _inst_dir(tmp_path, plugins=[{"name": "qplug", "path": str(plug),
                                      "enabled": True, "config": {"v": 1}}])
    assert "qplug_q" in {m.name for m in load_instance(str(d)).router.metas}
    from neuralosd._cmd import plugin as plugin_cli
    assert plugin_cli.run(SimpleNamespace(plugin_cmd="quarantine",
                                          name="qplug",
                                          instance_dir=str(d))) == 0
    inst = load_instance(str(d))
    assert "qplug_q" not in {m.name for m in inst.router.metas}
    assert plugin_cli.run(SimpleNamespace(plugin_cmd="unquarantine",
                                          name="qplug",
                                          instance_dir=str(d))) == 0
    assert "qplug_q" in {m.name for m in load_instance(str(d)).router.metas}
    cfg = json.loads((d / "plugins.json").read_text(encoding="utf-8"))
    assert cfg["plugins"][0]["config"] == {"v": 1}


def test_plugin_cache_store_and_state_store_are_wired(tmp_path):
    src = '''from neuralosd import probe
from neuralosd.plugins.enterprise import FileCacheStore, FileStateStore

def register(ctx):
    cfg = ctx.config
    ctx.register_cache_store("file", FileCacheStore(cfg["cache_path"]))
    ctx.register_state_store("state", FileStateStore(cfg["state_path"]))
    @probe(description="Cached", triggers=["cached plugin probe"])
    def cached():
        return {"value": ctx.state_get("hits", 0) + 1}
    ctx.register_probe(cached)
'''
    plug = _plugin_dir(tmp_path, "storeplug", src, kinds=("probes",
                                                          "cache_store",
                                                          "state_store"),
                       permissions={"state": ["*"]},
                       config_schema={"type": "object", "required":
                                      ["cache_path", "state_path"]})
    d = _inst_dir(tmp_path, plugins=[{
        "path": str(plug), "enabled": True,
        "config": {"cache_path": str(tmp_path / "plug_cache.json"),
                   "state_path": str(tmp_path / "plug_state.json")}}])
    inst = load_instance(str(d))
    assert inst.router.cache_store is not None
    env = inst.ask("cached plugin probe")
    assert env["results"][0]["value"] == 1
    assert (tmp_path / "plug_cache.json").is_file()
    env2 = inst.ask("cached plugin probe")
    assert env2["cached"] is True
    # missing required config fails loudly
    cfg = json.loads((d / "plugins.json").read_text(encoding="utf-8"))
    cfg["plugins"][0]["config"] = {}
    (d / "plugins.json").write_text(json.dumps(cfg), encoding="utf-8")
    with pytest.raises(PluginError, match="required"):
        load_instance(str(d))


# ── middleware pipeline / transformers / validators / policy / retrieval ───

PIPELINE_PLUGIN = '''\
from neuralosd import probe
from neuralosd.plugins.enterprise import (JsonPolicyEngine,
                                          RedactTransformer,
                                          RequiredFieldValidator,
                                          RecordingNotifier,
                                          WeightedRetriever)

@probe(description="Vault rows", triggers=["vault rows"])
def vault_rows():
    return {"rows": [{"name": "a", "note": "top", "other": "x"}]}

@probe(description="Plain rows", triggers=["plain rows"])
def plain_rows():
    return {"rows": [{"name": "b", "note": "top"}]}

def register(ctx):
    ctx.register_probe(vault_rows)
    ctx.register_probe(plain_rows)
    ctx.register_transformer("redact", RedactTransformer(keys=["note"]))
    ctx.register_validator("req", RequiredFieldValidator(
        "redactp_plain_rows", required=["must_exist"],
        reason="validator_blocked"))
    ctx.register_policy_engine("rules", JsonPolicyEngine(ctx.config.get("rules") or []))
    ctx.register_notifier("rec", RecordingNotifier())
    ctx.register_retriever("boost", WeightedRetriever(ctx.config.get("boosts") or {}))
    def veto(payload):
        if ctx.config.get("block"):
            return "middleware_blocked"
        return None
    ctx.register_middleware("validate_args", veto, mode="veto", priority=1)
'''


def _pipeline_instance(tmp_path, rule=None, boosts=None, extra_config=None):
    plug = _plugin_dir(tmp_path, "redactp", PIPELINE_PLUGIN,
                       kinds=("probes", "transformer", "validator",
                              "policy_engine", "notifier", "retriever"))
    cfg = {"rules": rule or [], "boosts": boosts or {}}
    if extra_config:
        cfg.update(extra_config)
    d = _inst_dir(tmp_path, plugins=[{"path": str(plug), "enabled": True,
                                      "config": cfg}])
    return d, load_instance(str(d))


def test_transformer_runs_records_effect_and_lineage(tmp_path):
    d, inst = _pipeline_instance(tmp_path)
    env = inst.ask("vault rows")
    assert env["probe"] == "redactp_vault_rows"
    assert env["results"][0]["rows"][0]["note"] == "[redacted]"
    assert any(e["plugin"] == "redactp" and e["stage"] == "transform_result"
               and e["name"] == "redact" for e in env["plugin_effects"])
    lin = env["lineage"]
    assert lin["probe"] == "redactp_vault_rows"
    assert lin["plugin"] == "redactp" and lin["plugin_version"] == "1.0.0"
    assert lin["code_hash"] and lin["menu_version"]
    assert any(e["name"] == "redact" for e in lin["effects"])
    # plugin_effects persisted in the cache payload too
    env2 = inst.ask("vault rows")
    assert env2["cached"] is True
    assert any(e["name"] == "redact" for e in env2["plugin_effects"])


def test_validator_middleware_veto_and_policy_engine_refuse(tmp_path):
    d, inst = _pipeline_instance(tmp_path)
    # validator refuses plain rows (required arg missing by design)
    with pytest.raises(NoResults) as e:
        inst.ask("plain rows", use_cache=False)
    assert e.value.envelope["refusal_reason"] == "validator_blocked"
    # middleware veto (separate instance configured to veto)
    d_mw, inst_mw = _pipeline_instance(
        tmp_path / "mw", extra_config={"block": True})
    with pytest.raises(NoResults) as e2:
        inst_mw.ask("vault rows", use_cache=False)
    assert e2.value.envelope["refusal_reason"] == "middleware_blocked"
    # policy engine deny
    d2, inst2 = _pipeline_instance(
        tmp_path / "p2",
        rule=[{"probe": "redactp_vault_rows", "effect": "deny",
               "reason": "policy_denied"}])
    with pytest.raises(NoResults) as e3:
        inst2.ask("vault rows")
    assert e3.value.envelope["refusal_reason"] == "policy_denied"
    # allow rule lets it through
    d3, inst3 = _pipeline_instance(
        tmp_path / "p3",
        rule=[{"probe": "redactp_vault_rows", "effect": "allow"}])
    assert inst3.ask("vault rows")["results"]


def test_retriever_can_reorder_only_within_closed_menu(tmp_path):
    probes = '''\
from neuralosd import probe
@probe(description="Alpha", triggers=["alpha metric"])
def alpha():
    return {"which": "alpha"}
@probe(description="Beta", triggers=["beta metric"])
def beta():
    return {"which": "beta"}
'''
    plug_src = '''\
from neuralosd.plugins.enterprise import WeightedRetriever
def register(ctx):
    ctx.register_retriever("r", WeightedRetriever({"metric": 10}))
'''
    plug = _plugin_dir(tmp_path, "retr", plug_src, kinds=("retriever",))
    d = _inst_dir(tmp_path, plugins=[{"path": str(plug), "enabled": True}],
                  probes_src=probes)
    inst = load_instance(str(d))
    # retriever returns metas ordered; ask still routes to the matching probe
    env = inst.ask("beta metric")
    assert env["probe"] == "beta"
    # a retriever returning a fabricated name cannot add it to the menu
    bad_src = '''\
def register(ctx):
    ctx.register_retriever("bad", lambda q, ms, k=8: ["invented_probe"])
'''
    plug2 = _plugin_dir(tmp_path, "retrbad", bad_src,
                        kinds=("retriever",))
    d2 = _inst_dir(tmp_path / "i2", plugins=[{"path": str(plug2),
                                              "enabled": True}],
                   probes_src=probes)
    inst2 = load_instance(str(d2))
    assert "invented_probe" not in {m.name for m in inst2.router.metas}
    assert inst2.ask("alpha metric")["probe"] == "alpha"


# ── process protocol v2 and permissions ────────────────────────────────────

PROC_V2 = '''\
import json, os, sys
for line in sys.stdin:
    req = json.loads(line)
    method, rid, params = req.get("method"), req.get("id"), req.get("params") or {}
    if method == "init":
        result = {"protocol": "2", "probes": [{"name": "echo",
                  "description": "Echo", "triggers": ["echo probe"],
                  "args": {}}], "providers": [],
                  "capabilities": {"protocol": "2"}}
    elif method == "probe":
        result = {"seen_env": os.environ.get("ALLOWED_TOKEN"),
                  "hidden_env": os.environ.get("HIDDEN_TOKEN"),
                  "config_tag": None}
    elif method == "reload_config":
        result = {"reloaded": True, "tag": params.get("config", {}).get("tag")}
    elif method == "event":
        result = {"got": params.get("event")}
    elif method == "health":
        result = {"ok": True, "protocol": "2", "tag": "h"}
    elif method == "shutdown":
        print(json.dumps({"jsonrpc": "2.0", "id": rid,
                          "result": {"ok": True}}), flush=True)
        break
    else:
        result = None
    print(json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}),
          flush=True)
'''


def test_process_plugin_protocol_v2_env_grant_reload_and_event(tmp_path,
                                                                 monkeypatch):
    d = _plugin_dir(tmp_path, "proc2", PROC_V2, kinds=("probes",),
                    runtime="process",
                    command=[sys.executable, str(tmp_path / "proc2" /
                                                 "plugin.py")],
                    permissions={"timeout_seconds": 10,
                                 "env_read": ["ALLOWED_TOKEN"]})
    monkeypatch.setenv("ALLOWED_TOKEN", "yes")
    monkeypatch.setenv("HIDDEN_TOKEN", "no")
    inst_dir = _inst_dir(tmp_path, plugins=[{"path": str(d),
                                             "enabled": True}])
    inst = load_instance(str(inst_dir))
    env = inst.ask("echo probe")
    row = env["results"][0]
    assert row["seen_env"] == "yes"
    assert row["hidden_env"] is None
    proc = inst.plugins.process_plugins[0]
    assert proc.protocol == "2"
    health = proc.health()
    assert health["ok"] is True and health["protocol"] == "2"
    assert proc.reload_config({"tag": "new"})["tag"] == "new"
    assert proc.notify("test_event", {"a": 1})["got"] == "test_event"
    proc.shutdown()


# ── lock v2 / sbom / verify / conformance CLI ──────────────────────────────

def test_lock_v2_sbom_verify_conformance_and_plugin_api_example(tmp_path,
                                                                 capsys):
    from neuralosd._cmd import plugin as plugin_cli
    src = '''from neuralosd import probe
@probe(description="S", triggers=["s probe"])
def s():
    return {"ok": True}
def register(ctx):
    ctx.register_probe(s)
'''
    plug = _plugin_dir(tmp_path, "sp", src)
    d = _inst_dir(tmp_path, plugins=[{"path": str(plug), "enabled": True}])
    assert plugin_cli.run(SimpleNamespace(plugin_cmd="lock",
                                          instance_dir=str(d))) == 0
    capsys.readouterr()
    lock = json.loads((d / "plugins.lock").read_text(encoding="utf-8"))
    assert lock["schema"] == "neuralosd.plugins.lock/2"
    assert lock["lock_version"] == 2
    entry = lock["plugins"]["sp"]
    assert entry["plugin_api"] == "2" and entry["kinds"] == ["probes"]
    assert entry["files"] and entry["integrity"]
    rep = verify_instance_plugins(str(d))
    assert rep["ok"] is True
    sbom = build_sbom(str(d), "inst")
    assert sbom["bomFormat"] == "CycloneDX"
    comp = next(c for c in sbom["components"] if c["name"] == "sp")
    assert comp["version"] == "1.0.0" and comp["hashes"]
    assert plugin_cli.run(SimpleNamespace(plugin_cmd="verify", json=True,
                                          instance_dir=str(d))) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert plugin_cli.run(SimpleNamespace(plugin_cmd="sbom", json=True,
                                          instance_dir=str(d))) == 0
    assert json.loads(capsys.readouterr().out)["bomFormat"] == "CycloneDX"
    assert plugin_cli.run(SimpleNamespace(plugin_cmd="conformance",
                                          target=str(plug), json=True)) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
    # tamper after lock -> verify fails
    (plug / "plugin.py").write_text(src + "\n# tampered\n", encoding="utf-8")
    rep2 = verify_instance_plugins(str(d))
    assert rep2["ok"] is False
    assert any("integrity" in e for e in rep2["errors"])
    assert plugin_cli.run(SimpleNamespace(plugin_cmd="verify", json=True,
                                          instance_dir=str(d))) == 1
    capsys.readouterr()
    # shipped enterprise example conforms
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ex = os.path.join(root, "examples", "plugins", "enterprise-suite")
    assert conformance_report(ex)["ok"] is True


def test_plugin_new_scaffolds_many_kinds_and_conform(tmp_path):
    from neuralosd._cmd import plugin as plugin_cli
    for kind in ("probes", "model_provider", "transformer", "validator",
                 "retriever", "policy_engine", "exporter", "audit_sink",
                 "policy_hook", "notifier", "approval_channel",
                 "auth_provider", "tenant_resolver", "secret_provider",
                 "cache_store", "state_store", "widget", "adapter",
                 "source", "backend"):
        out = tmp_path / f"p-{kind}"
        assert plugin_cli.run(SimpleNamespace(plugin_cmd="new",
                                              name=f"p_{kind}", out=str(out),
                                              kind=kind)) == 0
        rep = conformance_report(str(out))
        assert rep["ok"], (kind, rep["errors"])


# ── REST API: plugin management + REST correctness ────────────────────────

def test_rest_plugin_endpoints_lifecycle_and_read_only(tmp_path):
    src = '''from neuralosd import probe
from neuralosd.plugins.enterprise import RedactTransformer
@probe(description="Rows", triggers=["plug rows"])
def rows():
    return {"rows": [{"name": "a", "secret": "x"}]}
def register(ctx):
    ctx.register_probe(rows)
    ctx.register_transformer("red", RedactTransformer(
        keys=list(ctx.config.get("keys") or ["secret"])))
'''
    plug = _plugin_dir(tmp_path, "apiplug", src,
                       kinds=("probes", "transformer"),
                       config_schema={"type": "object", "properties": {
                           "keys": {"type": "array"}}})
    d = _inst_dir(tmp_path, plugins=[{"path": str(plug), "enabled": True,
                                      "config": {"keys": ["secret"]}}])
    base, state, inst = _serve_instance(d)
    code, body, hdrs = _http(base, "GET", "/v1/instances/inst/plugins")
    assert code == 200 and body["count"] == 1
    row = body["plugins"][0]
    assert row["name"] == "apiplug" and row["loaded"] is True
    assert row["kinds_registered"] == ["transformer", "probes"] or \
        set(row["kinds_registered"]) == {"probes", "transformer"}
    assert "apiplug_rows" in row["capabilities"]["probes"]
    code, one, _ = _http(base, "GET",
                         "/v1/instances/inst/plugins/apiplug")
    assert code == 200 and one["plugin"]["plugin_api"] == "2"
    code, h, _ = _http(base, "GET",
                       "/v1/instances/inst/plugins/apiplug/health")
    assert code == 200 and h["health"]["ok"] is True
    code, missing, _ = _http(base, "GET",
                             "/v1/instances/inst/plugins/nope")
    assert code == 404
    # PATCH config changes plugin behaviour after reload
    code, patched, _ = _http(
        base, "PATCH", "/v1/instances/inst/plugins/apiplug",
        {"config": {"keys": ["name", "secret"]}})
    assert code == 200 and patched["plugin"]["loaded"] is True
    code, ans, _ = _http(base, "POST", "/v1/instances/inst/ask",
                         {"question": "plug rows"})
    assert code == 200
    assert ans["results"][0]["rows"][0]["name"] == "[redacted]"
    # invalid config -> 400 and plugin remains old behaviour/config
    code, bad, _ = _http(
        base, "PATCH", "/v1/instances/inst/plugins/apiplug",
        {"config": {"keys": "not-a-list"}})
    assert code == 400 and bad["code"] == "invalid_request"
    # unknown field -> 400
    code, bad2, _ = _http(base, "PATCH",
                          "/v1/instances/inst/plugins/apiplug",
                          {"nonsense": 1})
    assert code == 400
    # quarantine true -> unloaded; list still shows it
    code, q, _ = _http(base, "PATCH",
                       "/v1/instances/inst/plugins/apiplug",
                       {"quarantined": True})
    assert code == 200
    code, lst, _ = _http(base, "GET", "/v1/instances/inst/plugins")
    row = lst["plugins"][0]
    assert row["quarantined"] is True and row["loaded"] is False
    code, ans2, _ = _http(base, "POST", "/v1/instances/inst/ask",
                          {"question": "plug rows"})
    assert code == 422  # plugin probe gone -> refusal
    # reload endpoint + DELETE disables
    code, rel, _ = _http(base, "POST",
                         "/v1/instances/inst/plugins/apiplug/reload", {})
    assert code == 200 and rel["reloaded"] == "apiplug"
    code, dele, _ = _http(base, "DELETE",
                          "/v1/instances/inst/plugins/apiplug")
    assert code == 200 and dele["disabled"] == "apiplug"
    code, lst2, _ = _http(base, "GET", "/v1/instances/inst/plugins")
    assert lst2["plugins"][0]["enabled"] is False
    # read-only refuses PATCH/DELETE/reload
    base_ro, _s, _i = _serve_instance(d, read_only=True)
    for method, path, body in (
            ("PATCH", "/v1/instances/inst/plugins/apiplug", {"enabled": True}),
            ("DELETE", "/v1/instances/inst/plugins/apiplug", None),
            ("POST", "/v1/instances/inst/plugins/apiplug/reload", {})):
        code, out, _ = _http(base_ro, method, path, body)
        assert code == 403


def test_rest_api_etag_head_options_405_and_problem_errors(tmp_path):
    d = _inst_dir(tmp_path, plugins=[])
    base, state, inst = _serve_instance(d)
    code, body, hdrs = _http(base, "GET", "/v1/instances")
    assert code == 200
    etag = hdrs.get("ETag")
    assert etag and etag.startswith('"')
    assert hdrs.get("X-Content-Type-Options") == "nosniff"
    assert hdrs.get("Cache-Control") == "no-store"
    code, cond, hdrs2 = _http(base, "GET", "/v1/instances",
                              headers={"If-None-Match": etag})
    assert code == 304 and cond is None
    assert hdrs2.get("ETag") == etag
    # HEAD returns headers and no body
    code, body, hdrs = _http(base, "HEAD", "/v1/instances")
    assert code == 200 and body is None
    assert hdrs.get("ETag")
    # OPTIONS advertises methods
    code, body, hdrs = _http(base, "OPTIONS", "/v1/instances/inst/ask",
                             key=None)
    assert code == 204 and "POST" in (hdrs.get("Allow") or "")
    # 405 with Allow for wrong method
    code, body, hdrs = _http(base, "PATCH", "/v1/instances/inst/ask", {})
    assert code == 405 and body["code"] == "method_not_allowed"
    assert "POST" in (hdrs.get("Allow") or "")
    assert body["title"] == "Method Not Allowed" and body["status"] == 405
    assert body["type"].endswith("/method_not_allowed")
    # 401 carries WWW-Authenticate
    code, body, hdrs = _http(base, "GET", "/v1/instances", key=None)
    assert code == 401 and hdrs.get("WWW-Authenticate") == "Bearer"
    # compliance + sbom endpoints
    code, comp, _ = _http(base, "GET", "/v1/instances/inst/compliance")
    assert code == 200 and "controls" in comp
    code, sbom, _ = _http(base, "GET", "/v1/instances/inst/sbom")
    assert code == 200 and sbom["sbom"]["bomFormat"] == "CycloneDX"


def test_api_auth_provider_tenant_resolver_and_audit_attribution(tmp_path):
    src = '''from neuralosd.plugins.enterprise import StaticAuthProvider, HeaderTenantResolver
def register(ctx):
    ctx.register_auth_provider("static", StaticAuthProvider({
        "plugin-token": {"subject": "alice", "roles": ["analyst"],
                         "tenant": "acme"}}))
    ctx.register_tenant_resolver("header", HeaderTenantResolver(
        trusted_proxy=True))
'''
    plug = _plugin_dir(tmp_path, "authplug", src,
                       kinds=("auth_provider", "tenant_resolver"))
    d = _inst_dir(tmp_path, plugins=[{"path": str(plug), "enabled": True}])
    base, state, inst = _serve_instance(d)
    # static key still works
    code, b, _ = _http(base, "GET", "/v1/instances")
    assert code == 200
    # provider token works, identity role travels into the ask/audit
    code, b, _ = _http(base, "POST", "/v1/instances/inst/ask",
                       {"question": "rows"}, key="plugin-token",
                       headers={"X-NeuralOS-Tenant": "acme"})
    assert code == 200
    # bad token rejected
    code, b, hdrs = _http(base, "GET", "/v1/instances", key="wrong")
    assert code == 401
    # audit row has tenant/subject/key_id
    rows = [json.loads(line) for line in
            (d / "audit.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()]
    ask_row = [r for r in rows if r.get("path", "").endswith("/ask")]
    assert ask_row and ask_row[-1]["tenant"] == "acme"
    assert ask_row[-1]["subject"] == "alice"
    # ask row in ask ledger also has tenant from context
    ask_rows = [json.loads(line) for line in
                (d / "ask_audit.jsonl").read_text(encoding="utf-8")
                .splitlines() if line.strip()]
    assert ask_rows and ask_rows[-1].get("tenant") == "acme"


def test_rate_limit_returns_429_with_retry_after(tmp_path):
    d = _inst_dir(tmp_path, plugins=[])
    base, state, inst = _serve_instance(
        d, api_keys=("testkey", "otherkey"), rate_limit=2, rate_window=60)
    assert _http(base, "GET", "/v1/instances")[0] == 200
    assert _http(base, "GET", "/v1/instances")[0] == 200
    code, body, hdrs = _http(base, "GET", "/v1/instances")
    assert code == 429 and body["code"] == "rate_limited"
    assert int(hdrs.get("Retry-After", "0")) >= 1
    assert hdrs.get("X-RateLimit-Remaining") == "0"
    # /healthz stays open and unthrottled
    assert _http(base, "GET", "/healthz", key=None)[0] == 200
    # a different key has its own bucket
    assert _http(base, "GET", "/v1/instances", key="otherkey")[0] == 200


def test_compliance_cli_and_audit_chain_tamper_detection(tmp_path, capsys):
    d = _inst_dir(tmp_path, plugins=[])
    inst = load_instance(str(d))
    inst.ask("rows")
    # create an API audit row via server for API chain too
    base, _s, _i = _serve_instance(d, inst=inst)
    assert _http(base, "GET", "/v1/instances")[0] == 200
    from neuralosd import cli
    old_argv = sys.argv
    try:
        sys.argv = ["neuralosd", "compliance", "--instance-dir", str(d),
                    "--json"]
        with pytest.raises(SystemExit) as e:
            cli.main()
        assert e.value.code == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is True
        assert out["controls"]["audit_ask_chain_ok"] is True
        assert out["controls"]["audit_api_chain_ok"] is True
        # tamper ask ledger -> failed compliance
        ledger = d / "ask_audit.jsonl"
        lines = ledger.read_text(encoding="utf-8").splitlines()
        row = json.loads(lines[0])
        row["probe"] = "tampered"
        lines[0] = json.dumps(row)
        ledger.write_text("\n".join(lines) + "\n", encoding="utf-8")
        sys.argv = ["neuralosd", "compliance", "--instance-dir", str(d),
                    "--json"]
        with pytest.raises(SystemExit) as e2:
            cli.main()
        assert e2.value.code == 1
        out2 = json.loads(capsys.readouterr().out)
        assert out2["controls"]["audit_ask_chain_ok"] is False
    finally:
        sys.argv = old_argv


def test_trusted_header_auth_provider_unit():
    from neuralosd.plugins.enterprise import TrustedHeaderAuthProvider
    prov = TrustedHeaderAuthProvider()
    ident = prov.authenticate({
        "X-Auth-Request-User": "bob",
        "X-Auth-Request-Groups": "analyst,ops",
        "X-Auth-Request-Tenant": "acme",
        "X-Auth-Request-Email": "bob@example.test"}, "")
    assert ident["subject"] == "bob"
    assert ident["roles"] == ["analyst", "ops"]
    assert ident["tenant"] == "acme"
    assert ident["email"] == "bob@example.test"
    assert ident["key_id"].startswith("sso:")
    assert prov.authenticate({}, "token") is None


def test_config_secret_reference_requires_permission_and_resolves(tmp_path,
                                                                  monkeypatch):
    src = '''from neuralosd import probe
def register(ctx):
    @probe(description="Cfg", triggers=["config secret probe"])
    def cfg():
        return {"label": ctx.config.get("label")}
    ctx.register_probe(cfg)
'''
    plug = _plugin_dir(tmp_path, "secp", src, kinds=("probes",),
                       permissions={},
                       config_schema={"type": "object", "properties": {
                           "label": {"type": "string"}}})
    monkeypatch.setenv("PLUGIN_TEST_SECRET", "s3cr3t")
    d = _inst_dir(tmp_path, plugins=[{
        "path": str(plug), "enabled": True,
        "config": {"label": {"$secret": "env:PLUGIN_TEST_SECRET"}}}])
    with pytest.raises(PluginError, match="permissions.secrets"):
        load_instance(str(d))
    # grant the secret and reload -> resolves before config validation
    manifest = json.loads((plug / "neuralosd-plugin.json").read_text(
        encoding="utf-8"))
    manifest["permissions"] = {"secrets": ["env:PLUGIN_TEST_SECRET"]}
    (plug / "neuralosd-plugin.json").write_text(json.dumps(manifest),
                                                encoding="utf-8")
    inst = load_instance(str(d))
    env = inst.ask("config secret probe")
    assert env["results"][0]["label"] == "s3cr3t"


def test_exporter_notifier_and_approval_channel_on_write(tmp_path):
    src = '''from neuralosd import probe
def register(ctx):
    out = ctx.config["out"]
    ctx.register_exporter("file", lambda row: open(
        out + ".export", "a", encoding="utf-8").write(str(row.get("probe")) + "\\n"))
    ctx.register_notifier("note", lambda event, payload: open(
        out + ".note", "a", encoding="utf-8").write(event + "\\n"))
    ctx.register_approval_channel("chan", lambda payload: open(
        out + ".approval", "a", encoding="utf-8").write(
            str(payload.get("probe")) + "\\n") or {"sent": True})
'''
    plug = _plugin_dir(tmp_path, "oldplug", src,
                       kinds=("exporter", "notifier", "approval_channel"))
    d = _inst_dir(tmp_path, plugins=[{
        "path": str(plug), "enabled": True,
        "config": {"out": str(tmp_path / "evt")}}],
        probes_src='''from neuralosd import probe
@probe(description="Rows", triggers=["rows"])
def rows():
    return {"rows": 3}
@probe(description="Delete rows", triggers=["delete rows"], write=True)
def delete_rows():
    return {"deleted": 1}
''')
    from neuralosd.hitl import ConfirmRequired
    inst = load_instance(str(d))
    assert inst.ask("rows")["results"][0]["rows"] == 3
    assert (tmp_path / "evt.export").read_text(
        encoding="utf-8").strip() == "rows"
    with pytest.raises(ConfirmRequired):
        inst.ask("delete rows")
    assert "write_pending" in (tmp_path / "evt.note").read_text(
        encoding="utf-8")
    assert "delete_rows" in (tmp_path / "evt.approval").read_text(
        encoding="utf-8")


def test_tenant_scoped_cache_and_audit(tmp_path):
    from neuralosd import identity
    d = _inst_dir(tmp_path, plugins=[])
    inst = load_instance(str(d))
    with identity.tenant_scope("a"):
        e1 = inst.ask("rows")
        assert e1["cached"] is False
    with identity.tenant_scope("b"):
        e2 = inst.ask("rows")
        assert e2["cached"] is False
    with identity.tenant_scope("a"):
        e3 = inst.ask("rows")
        assert e3["cached"] is True
    rows = [json.loads(line) for line in
            (d / "ask_audit.jsonl").read_text(encoding="utf-8")
            .splitlines() if line.strip()]
    assert [r.get("tenant") for r in rows] == ["a", "b", "a"]


def test_legal_hold_cli_api_and_retention_prune(tmp_path, capsys):
    from neuralosd.audit_bundle import prune
    d = _inst_dir(tmp_path, plugins=[])
    inst = load_instance(str(d))
    inst.ask("rows")
    old = time.time() - 1000 * 86400
    rep = prune(str(d), now=old + 2000 * 86400, days=1, apply=True)
    assert rep.get("legal_hold") is not True
    # set hold via CLI
    from neuralosd import cli
    old_argv = sys.argv
    try:
        sys.argv = ["neuralosd", "compliance", "--instance-dir", str(d),
                    "--legal-hold", "on", "--reason", "audit",
                    "--by", "alice", "--json"]
        with pytest.raises(SystemExit) as e:
            cli.main()
        assert e.value.code == 0
        out = json.loads(capsys.readouterr().out)
        assert out["controls"]["legal_hold"]["enabled"] is True
        rep2 = prune(str(d), now=time.time() + 1000 * 86400, days=1,
                     apply=True)
        assert rep2.get("legal_hold") is True
        # API can clear it; read-only refuses
        base, _s, _i = _serve_instance(d)
        code, body, _ = _http(base, "POST",
                              "/v1/instances/inst/legal-hold",
                              {"enabled": False})
        assert code == 200 and body["legal_hold"]["enabled"] is False
        code, body, _ = _http(base, "POST",
                              "/v1/instances/inst/legal-hold",
                              {"enabled": True, "reason": "api"})
        assert code == 200 and body["legal_hold"]["enabled"] is True
        code, _, _ = _http(base, "POST", "/v1/instances/inst/legal-hold",
                           {"reason": "missing enabled"})
        assert code == 400
        base_ro, _s2, _i2 = _serve_instance(d, read_only=True)
        code, _, _ = _http(base_ro, "POST", "/v1/instances/inst/legal-hold",
                           {"enabled": False})
        assert code == 403
    finally:
        sys.argv = old_argv


def test_api_trusted_header_sso_and_tenant_without_bearer(tmp_path):
    src = '''from neuralosd.plugins.enterprise import TrustedHeaderAuthProvider, HeaderTenantResolver
def register(ctx):
    ctx.register_auth_provider("sso", TrustedHeaderAuthProvider())
    ctx.register_tenant_resolver("tenant", HeaderTenantResolver(
        trusted_proxy=True))
'''
    plug = _plugin_dir(tmp_path, "ssoplug", src,
                       kinds=("auth_provider", "tenant_resolver"))
    d = _inst_dir(tmp_path, plugins=[{"path": str(plug), "enabled": True}])
    base, state, inst = _serve_instance(d)
    # no bearer/API key, but trusted proxy identity headers authenticate
    code, body, _ = _http(
        base, "GET", "/v1/instances", key=None,
        headers={"X-Auth-Request-User": "bob",
                 "X-Auth-Request-Groups": "analyst,ops",
                 "X-NeuralOS-Tenant": "acme"})
    assert code == 200
    # missing identity headers -> 401
    code, _, hdrs = _http(base, "GET", "/v1/instances", key=None)
    assert code == 401
    code, b, _ = _http(base, "POST", "/v1/instances/inst/ask",
                       {"question": "rows"}, key=None,
                       headers={"X-Auth-Request-User": "bob",
                                "X-NeuralOS-Tenant": "acme"})
    assert code == 200
    rows = [json.loads(line) for line in
            (d / "audit.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()]
    assert any(r.get("subject") == "bob" and r.get("tenant") == "acme"
               for r in rows)


def test_secret_provider_plugin_and_write_policy_engine(tmp_path, monkeypatch):
    src = '''from neuralosd import probe
from neuralosd.plugins.enterprise import JsonPolicyEngine
class Vault:
    def resolve(self, ref):
        return "vault-value" if ref == "vault:demo" else None
def register(ctx):
    ctx.register_secret_provider("vault", Vault())
    ctx.register_policy_engine("rules", JsonPolicyEngine(
        ctx.config.get("rules") or []))
    @probe(description="Secret", triggers=["secret probe"])
    def secret_probe():
        return {"label": ctx.resolve_secret("vault:demo")}
    ctx.register_probe(secret_probe)
'''
    plug = _plugin_dir(tmp_path, "vaultp", src,
                       kinds=("probes", "secret_provider", "policy_engine"),
                       permissions={"secrets": ["vault:demo"]})
    d = _inst_dir(tmp_path, plugins=[{"path": str(plug), "enabled": True}])
    inst = load_instance(str(d))
    assert inst.ask("secret probe")["results"][0]["label"] == "vault-value"
    # policy engine blocks a write probe before a plan/confirmation is minted
    d2 = _inst_dir(tmp_path, plugins=[{
        "path": str(plug), "enabled": True,
        "config": {"rules": [{"kind": "write", "probe": "delete_rows",
                              "effect": "deny", "reason": "write_policy"}]}}],
        probes_src='''from neuralosd import probe
@probe(description="Rows", triggers=["rows"])
def rows():
    return {"rows": 3}
@probe(description="Delete rows", triggers=["delete rows"], write=True)
def delete_rows():
    return {"deleted": 1}
''')
    inst2 = load_instance(str(d2))
    with pytest.raises(NoResults) as e:
        inst2.ask("delete rows")
    assert e.value.envelope["refusal_reason"] == "write_policy"
