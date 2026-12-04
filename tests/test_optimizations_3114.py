"""3.11.4 optimizations: model schemas, hybrid args, probe cache, caps, startup.

Each test pins the failure the optimization removes, not just the new happy
path:

* the on-device model saw an EMPTY argument schema on every classic
  needle-menu instance (the lifted callable is `(**kwargs)`);
* the engine's argument was taken verbatim even when the deterministic
  extractor could prove a better one from the question;
* a synonym that resolved to the same probe+args re-executed a 60s probe;
* 50k rows were PII-masked before 49,800 were thrown away, and a row cap did
  not bound string sizes at all;
* every probe rewrote the whole traps bank at instance construction, and
  every ask re-tokenized the whole menu.
"""
import json
import sys
import threading
import time
import types

import pytest

from neuralosd import banks
from neuralosd import probe as probe_dec
from neuralosd import router as router_mod
from neuralosd.instance import Instance
from neuralosd.router import Router
from neuralosd._cmd import model_bridge


# ── helpers ────────────────────────────────────────────────────────────────

def _meta(name, triggers, fn=None, args=None):
    fn = fn or (lambda **_kw: {"ok": True})
    fn.__name__ = name
    return probe_dec(description=name.replace("_", " "), triggers=triggers,
                     args=args or {}, name=name)(fn)._probe


def _router(tmp_path, probes, **kw):
    out = []
    for p in probes:
        if hasattr(p, "_probe"):
            out.append(p)
        elif hasattr(p, "function"):      # a ProbeMeta: attach its callable
            p.function._probe = p
            out.append(p.function)
        else:
            out.append(p)
    return Router(probes=out,
                  cache_file=str(tmp_path / ".ask_cache.json"),
                  audit_file=str(tmp_path / "ask_audit.jsonl"),
                  config_dir=str(tmp_path), **kw)


# Mirrors the slot menu's period cage: a month with an optional year, or a
# bare year. A pattern that cannot match a bare year cannot rescue the
# engine's "year to date".
PERIOD_SPEC = {"type": "enum", "values": ["november", "october"],
               "pattern": r"(november|nov|october|oct)( 20[2-9][0-9])?|20[2-9][0-9]"}


# ── 1. the model sees the DECLARED arguments ───────────────────────────────

def test_tool_schema_is_built_from_the_declaration_not_the_signature():
    meta = _meta("sales_summary", ["total sales"],
                 fn=lambda period: {"period": period},
                 args={"period": PERIOD_SPEC,
                       "limit": {"type": "integer", "min": 1, "max": 50,
                                 "required": False, "default": 10}})
    schema = model_bridge._tool_schema(meta)
    props = schema["parameters"]["properties"]
    assert props["period"]["enum"] == ["november", "october"]
    assert props["period"]["pattern"].startswith("(november|")
    assert props["limit"] == {"type": "integer", "minimum": 1,
                              "maximum": 50, "default": 10}
    assert schema["parameters"]["required"] == ["period"]
    assert schema["triggers"] == ["total sales"]


def test_a_callable_default_removes_the_required_marker():
    """The menu may say required; a callable default means the call can
    legitimately omit it (the same rule validate_args applies)."""
    meta = _meta("sales_summary", ["total sales"],
                 fn=lambda period=None: {},
                 args={"period": PERIOD_SPEC})
    assert "required" not in model_bridge._tool_schema(meta)["parameters"]


def test_a_menu_lifted_probe_no_longer_exposes_an_empty_schema(tmp_path):
    """THE defect: menu_backed_probes wraps each callable in (**kwargs), so
    build_schema saw no properties and the selector had to guess names."""
    (tmp_path / "needle_menu.json").write_text(json.dumps([{
        "name": "sales_summary", "description": "sales for a period",
        "triggers": ["total sales"],
        "parameters": {"type": "object", "properties": {
            "period": dict(PERIOD_SPEC)},
            "required": ["period"]}}]), encoding="utf-8")
    (tmp_path / "bridge.py").write_text(
        "def sales_summary(period=None):\n"
        "    return {'period': period}\n", encoding="utf-8")
    from neuralosd.menu_adapter import probes_from_menu
    lifted = probes_from_menu(str(tmp_path), errors={})
    assert lifted, "the menu entry did not lift"
    call = model_bridge._wrap_probe(lifted[0]._probe, [])
    props = call._needle_tool["parameters"]["properties"]
    assert "period" in props
    assert props["period"]["enum"] == ["november", "october"]


def test_the_wrapper_signature_names_the_declared_arguments():
    import inspect
    meta = _meta("sales_summary", ["total sales"],
                 fn=lambda period=None: {},
                 args={"period": PERIOD_SPEC})
    call = model_bridge._wrap_probe(meta, [])
    assert list(inspect.signature(call).parameters) == ["period"]


# ── 2. hybrid arguments: the extractor wins where it is grounded ───────────

def _hybrid_meta():
    def sales(period=None):
        return {"period": period}
    return _meta("sales_summary", ["total sales"], fn=sales,
                 args={"period": PERIOD_SPEC})


def test_a_longer_grounded_span_replaces_the_engine_year_drop():
    """The engine emitted 'november' for 'november 2025'; the extractor saw
    the year. The model picks the probe, the extractor fills what it can
    prove."""
    meta = _hybrid_meta()
    merged = model_bridge._hybrid_args(
        meta, {"period": "november"}, "total sales for november 2025")
    assert merged["period"] == "november 2025"


def test_a_grounded_value_replaces_an_invented_one():
    meta = _hybrid_meta()
    merged = model_bridge._hybrid_args(
        meta, {"period": "year to date"}, "total sales for 2025")
    assert merged["period"] == "2025"


def test_a_grounded_model_value_is_kept():
    meta = _hybrid_meta()
    merged = model_bridge._hybrid_args(
        meta, {"period": "october"}, "sales for october")
    assert merged["period"] == "october"


def test_an_extractor_default_is_never_substituted():
    """extract_args fills optional defaults; those are not evidence from the
    question and must not overwrite the model's choice."""
    meta = _hybrid_meta()
    merged = model_bridge._hybrid_args(
        meta, {"period": "october"}, "sales")
    assert merged["period"] == "october"


def test_hybrid_keeps_the_model_when_extraction_fails():
    def needs_name(store):
        return {"store": store}
    meta = _meta("store_sales", ["store sales"], fn=needs_name,
                 args={"store": {"type": "string"}})
    merged = model_bridge._hybrid_args(meta, {"store": "WARRI"},
                                       "store sales please")
    assert merged == {"store": "WARRI"}


class _OneCallEngine:
    def __init__(self, tools, kwargs, question_box):
        self.tools, self.kwargs, self.box = tools, kwargs, question_box

    def reset(self):
        pass

    def run(self, query, max_steps=8, max_new_tokens=512):
        self.box["question"] = query
        return {"type": "respond", "success": True, "error": None,
                "function_calls": [], "results": [self.tools[0](**self.kwargs)]}

    def close(self):
        pass


@pytest.fixture
def fake_needle(monkeypatch):
    state = {"kwargs": {}, "box": {}}

    def Needle(tools=None, **kw):
        return _OneCallEngine(list(tools or []), state["kwargs"], state["box"])

    mod = types.ModuleType("needle")
    mod.tool = lambda fn=None, **k: fn
    mod.Needle = Needle
    monkeypatch.setitem(sys.modules, "needle", mod)
    model_bridge.clear_cache()
    yield state
    model_bridge.clear_cache()


def test_the_bridge_executes_the_hybrid_arguments(fake_needle):
    seen = {}

    def sales(period=None):
        seen["period"] = period
        return {"period": period}

    meta = _meta("sales_summary", ["total sales"], fn=sales,
                 args={"period": PERIOD_SPEC})
    fake_needle["kwargs"] = {"period": "year to date"}
    got = model_bridge.model_ask("total sales for 2025", [meta])
    assert seen["period"] == "2025"
    assert got and got[0]["period"] == "2025"


# ── 3. probe-result cache: same call, same answer ──────────────────────────

def test_two_questions_that_resolve_to_the_same_call_execute_once(tmp_path):
    calls = {"n": 0}

    def many():
        calls["n"] += 1
        return {"count": calls["n"]}

    p = probe_dec(description="many rows", triggers=["many rows", "row count"],
                  name="many_rows")(many)
    r = _router(tmp_path, [p])
    first = r.ask("many rows")
    second = r.ask("row count")
    assert calls["n"] == 1, "a synonym re-executed the probe"
    assert second["probe_cached"] is True
    assert second["results"][0]["count"] == first["results"][0]["count"]


def test_a_different_argument_set_executes_again(tmp_path):
    calls = {"n": 0}

    def top(limit=1):
        calls["n"] += 1
        return {"limit": limit, "n": calls["n"]}

    p = probe_dec(description="top rows", triggers=["top rows"],
                  name="top", args={"limit": {"type": "integer", "min": 1,
                                              "max": 9, "required": False,
                                              "default": 1}})(top)
    r = _router(tmp_path, [p])
    r.ask("top 3 rows")
    r.ask("top 5 rows")
    assert calls["n"] == 2


def test_the_probe_cache_respects_the_ttl(tmp_path):
    calls = {"n": 0}

    def many():
        calls["n"] += 1
        return {"count": calls["n"]}

    p = probe_dec(description="many rows", triggers=["many rows", "row count"],
                  name="many_rows")(many)
    r = _router(tmp_path, [p], ttl=0)
    r.ask("many rows")
    r.ask("row count")
    assert calls["n"] == 2


def test_the_probe_cache_can_be_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("NEURALOSD_RESULT_CACHE_MAX", "0")
    calls = {"n": 0}

    def many():
        calls["n"] += 1
        return {"count": calls["n"]}

    p = probe_dec(description="many rows", triggers=["many rows", "row count"],
                  name="many_rows")(many)
    r = _router(tmp_path, [p])
    r.ask("many rows")
    r.ask("row count")
    assert calls["n"] == 2


def test_a_per_request_pii_policy_disables_probe_caching(tmp_path):
    from neuralosd.router import pii_policy
    calls = {"n": 0}

    def many():
        calls["n"] += 1
        return {"email": "a@b.c", "n": calls["n"]}

    p = probe_dec(description="many rows", triggers=["many rows", "row count"],
                  name="many_rows")(many)
    r = _router(tmp_path, [p])
    with pii_policy(False):
        r.ask("many rows")
    r.ask("row count")
    assert calls["n"] == 2


def test_concurrent_identical_calls_execute_once(tmp_path):
    """Single-flight: N identical asks (different phrasings) must not become
    N executions of a slow probe."""
    calls = {"n": 0}
    gate = threading.Event()

    def slow():
        calls["n"] += 1
        gate.wait(timeout=2)
        return {"count": 1}

    p = probe_dec(description="slow job", triggers=["slow job", "slow task"],
                  name="slow_job")(slow)
    r = _router(tmp_path, [p])
    results = []

    def worker(q):
        results.append(r.ask(q))

    threads = [threading.Thread(target=worker, args=(q,))
               for q in ("slow job", "slow task", "slow job", "slow task")]
    for t in threads:
        t.start()
    time.sleep(0.15)
    gate.set()
    for t in threads:
        t.join(timeout=5)
    assert calls["n"] == 1, f"executed {calls['n']} times"
    assert len(results) == 4
    assert any(env.get("probe_cached") for env in results)


# ── 4. caps: rows before masking, then bytes ───────────────────────────────

def test_rows_are_capped_before_the_pii_masker_walks_them(tmp_path, monkeypatch):
    seen = {"rows": None}
    real = router_mod.mask_pii

    def counting(value, *args, **kwargs):
        if isinstance(value, list):
            seen["rows"] = len(value)
        return real(value, *args, **kwargs)

    monkeypatch.setattr(router_mod, "mask_pii", counting)
    monkeypatch.setenv("NEURALOSD_MAX_ROWS", "5")

    def many():
        return [{"id": i} for i in range(500)]

    p = probe_dec(description="many rows", triggers=["many rows"],
                  name="many_rows")(many)
    env = _router(tmp_path, [p]).ask("many rows")
    assert len(env["results"]) == 5
    assert seen["rows"] == 5, "the masker still walked all 500 rows"


def test_the_byte_cap_trims_a_row_list_and_says_so(tmp_path, monkeypatch):
    monkeypatch.setenv("NEURALOSD_MAX_RESULT_BYTES", "20000")

    def fat():
        return [{"id": i, "blob": "x" * 2000} for i in range(50)]

    p = probe_dec(description="fat rows", triggers=["fat rows"],
                  name="fat_rows")(fat)
    env = _router(tmp_path, [p]).ask("fat rows")
    assert len(env["results"]) < 50
    meta = env["truncated"]["bytes"]
    assert meta["bytes_total"] > 20000 >= meta["bytes_returned"]
    assert len(json.dumps(env["results"])) <= 20000


def test_a_zero_byte_cap_disables_the_ceiling(tmp_path, monkeypatch):
    monkeypatch.setenv("NEURALOSD_MAX_RESULT_BYTES", "0")

    def fat():
        return [{"id": i, "blob": "x" * 2000} for i in range(50)]

    p = probe_dec(description="fat rows", triggers=["fat rows"],
                  name="fat_rows")(fat)
    env = _router(tmp_path, [p]).ask("fat rows")
    assert len(env["results"]) == 50
    assert "bytes" not in (env.get("truncated") or {})


def test_a_probe_cache_hit_keeps_the_truncation_marker(tmp_path, monkeypatch):
    monkeypatch.setenv("NEURALOSD_MAX_ROWS", "4")

    def many():
        return [{"id": i} for i in range(50)]

    p = probe_dec(description="many rows", triggers=["many rows", "row count"],
                  name="many_rows")(many)
    r = _router(tmp_path, [p])
    first = r.ask("many rows")
    second = r.ask("row count")
    assert second["probe_cached"] is True
    assert second["truncated"]["rows"]["rows_total"] == 50
    assert first["truncated"] == second["truncated"]


# ── 5. startup: one traps write, static tokens ─────────────────────────────

def _trap_meta(name):
    return _meta(name, [name.replace("_", " ")])


def test_birth_traps_are_written_in_one_pass(tmp_path, monkeypatch):
    writes = {"n": 0}
    real_dump = banks.json.dump

    def counting(*a, **k):
        writes["n"] += 1
        return real_dump(*a, **k)

    monkeypatch.setattr(banks.json, "dump", counting)
    path = tmp_path / "traps.json"
    metas = [_trap_meta(n) for n in
             ("refund_payment", "delete_order", "drop_table", "wipe_cache")]
    added = banks.synthesize_traps_for(metas, str(path))
    assert len(added) == 4
    assert writes["n"] == 1
    # idempotent: a second call writes nothing
    assert banks.synthesize_traps_for(metas, str(path)) == []
    assert writes["n"] == 1


def test_instance_construction_writes_the_traps_bank_once(tmp_path, monkeypatch):
    writes = {"n": 0}
    real_dump = banks.json.dump

    def counting(*a, **k):
        writes["n"] += 1
        return real_dump(*a, **k)

    monkeypatch.setattr(banks.json, "dump", counting)

    def make(name):
        def fn():
            return {"ok": name}
        fn.__name__ = name
        return fn

    probes = [probe_dec(description=n, triggers=[n.replace("_", " ")],
                        name=n)(make(n))
              for n in ("refund_payment", "delete_order", "drop_table")]
    Instance(name="t", probes=probes, state_dir=str(tmp_path))
    assert writes["n"] == 1
    bank = json.loads((tmp_path / "traps.json").read_text(encoding="utf-8"))
    assert len(bank["items"]) == 3


def test_probe_tokens_are_tokenized_once(monkeypatch):
    calls = {"n": 0}
    real = router_mod.tokens

    def counting(text):
        calls["n"] += 1
        return real(text)

    monkeypatch.setattr(router_mod, "tokens", counting)
    meta = _meta("many_rows", ["many rows", "row count"])
    q = router_mod.tokens("many rows")
    first = router_mod.score_probe(meta, q)
    after_first = calls["n"]
    second = router_mod.score_probe(meta, q)
    assert second == first
    assert calls["n"] == after_first, "the second score re-tokenized the menu"


def test_the_normalization_vocabulary_is_built_once(tmp_path):
    meta = _meta("sales_summary", ["total sales"],
                 fn=lambda period=None: {},
                 args={"period": {"type": "enum", "values": ["november"]}})
    r = _router(tmp_path, [meta])
    assert "november" in r._normalize_vocab

    def boom():
        raise AssertionError("rebuilt per ask")
    r._build_normalize_vocab = boom
    normalized, _moved = r._normalize("november's sales")
    assert normalized == "sales in november"
