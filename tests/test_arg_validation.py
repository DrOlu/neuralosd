"""validate_args: the declaration is enforced BEFORE a probe runs.

Two policies share one implementation:

* **strict** — the by-name ``/probes/<name>/run`` path. A programmatic caller
  gets exactly what the menu declares: enum membership, pattern fullmatch,
  integer type and range.
* **lenient** — the model fallback. The menu's enum is routing VOCABULARY and
  is often narrower than the data layer's grammar (the slot menu's period
  enum lists ``november`` but the bridge parses ``nov 2026`` and ``2026-11``),
  so a value that misses the enum but matches the declared pattern still runs,
  and a numeric string is coerced.

Neither mode ever CLAMPS a number: silently turning ``user 999`` into user 10
is answering a different question, which is what ArgOutOfRange exists to
prevent. Everything a probe could crash on is an error in BOTH modes.

The bridge tests below pin the refusal contract: an invalid model call is
reported back to the model as data (so it may retry), and a run that produced
NO valid call raises InvalidArgumentsError, which the router turns into
``refusal_reason: invalid_arguments`` — never a TypeError and never a guess.
"""
import sys
import types

import pytest

from neuralosd import probe as probe_dec
from neuralosd.probe import InvalidArgumentsError, validate_args
from neuralosd.router import REFUSAL_REASONS, NoResults, Router


# ── helpers ────────────────────────────────────────────────────────────────

def _meta(fn, args, name="by_period"):
    fn.__name__ = name
    return probe_dec(description="by period, caged", triggers=["by period"],
                     args=args, name=name)(fn)._probe


def _period_probe(**spec):
    def by_period(period="november"):
        return {"period": period}
    s = {"type": "enum", "values": ["november", "october", "q3"]}
    s.update(spec)
    return _meta(by_period, {"period": s})


def _router(tmp_path, probes, **kw):
    return Router(probes=probes,
                  cache_file=str(tmp_path / ".ask_cache.json"),
                  audit_file=str(tmp_path / "ask_audit.jsonl"),
                  config_dir=str(tmp_path), **kw)


# ── the accepted cases ─────────────────────────────────────────────────────

def test_a_declared_enum_value_is_valid_in_both_modes():
    meta = _period_probe()
    assert validate_args(meta, {"period": "november"}, lenient=False) == []
    assert validate_args(meta, {"period": "november"}, lenient=True) == []


def test_an_optional_enum_may_be_omitted():
    meta = _period_probe(required=False)
    assert validate_args(meta, {}, lenient=False) == []
    assert validate_args(meta, {}, lenient=True) == []


def test_a_missing_required_arg_with_a_function_default_is_valid():
    """The declaration says required but the CALLABLE defaults it.

    probe(args={...}) without `required: False` is common, and the
    deterministic path has always honoured the function's own default. A model
    call that omits it is not a defect — the earlier rule refused valid calls
    like `revenue()` before they ran.
    """
    meta = _period_probe()
    assert validate_args(meta, {}, lenient=False) == []
    assert validate_args(meta, {}, lenient=True) == []


# ── unknown / missing ──────────────────────────────────────────────────────

def test_an_unknown_argument_is_an_error_in_both_modes():
    meta = _period_probe()
    for lenient in (False, True):
        errors = validate_args(meta, {"period": "november", "bogus": 1},
                               lenient=lenient)
        assert errors and "unknown argument 'bogus'" in errors[0]
        assert "accepted: period" in errors[0]


def test_a_missing_required_arg_with_no_default_is_an_error():
    def strict(period):
        return {"period": period}
    meta = _meta(strict, {"period": {"type": "enum", "values": ["november"]}})
    for lenient in (False, True):
        errors = validate_args(meta, {}, lenient=lenient)
        assert errors == ["missing required argument 'period'"]


def test_arguments_that_are_not_an_object_are_rejected():
    meta = _period_probe()
    assert validate_args(meta, ["november"]) == [
        "arguments must be a JSON object"]


# ── enum: strict vs lenient ────────────────────────────────────────────────

def test_strict_rejects_an_off_enum_value_that_the_pattern_would_accept():
    """The run path gets exactly the declared set — no alias widening."""
    meta = _period_probe(pattern=r"(nov|november)( 20[2-9][0-9])?")
    errors = validate_args(meta, {"period": "nov 2026"}, lenient=False)
    assert errors and "must be one of" in errors[0]


def test_lenient_accepts_an_off_enum_value_matching_the_pattern():
    """THE slot defect: the enum lists `november`, the bridge parses
    `nov 2026`. Refusing it at the schema layer turns a working answer into
    a false refusal."""
    meta = _period_probe(pattern=r"(nov|november)( 20[2-9][0-9])?")
    assert validate_args(meta, {"period": "nov 2026"}, lenient=True) == []


def test_lenient_still_rejects_a_value_that_matches_neither():
    meta = _period_probe(pattern=r"(nov|november)( 20[2-9][0-9])?")
    errors = validate_args(meta, {"period": "sometime soon"}, lenient=True)
    assert errors and "must be one of" in errors[0]


def test_the_enum_error_names_the_choices_and_stays_small():
    values = [f"value{i}" for i in range(40)]
    meta = _meta(lambda period: {}, {"period": {"type": "enum",
                                                "values": values}})
    errors = validate_args(meta, {"period": "nope"}, lenient=False)
    assert errors
    assert "value0" in errors[0]
    assert "value39" not in errors[0]      # capped at 12 shown
    assert "(40 total)" in errors[0]


def test_enum_membership_accepts_a_coerced_string_for_an_int_enum():
    def by_year(year):
        return {"year": year}
    meta = _meta(by_year, {"year": {"type": "enum", "values": [2025, 2026]}})
    assert validate_args(meta, {"year": "2025"}, lenient=True) == []
    assert validate_args(meta, {"year": "2025"}, lenient=False) != []


# ── integers and numbers ───────────────────────────────────────────────────

def _int_probe(**spec):
    def top(limit=10):
        return {"limit": limit}
    s = {"type": "integer", "min": 1, "max": 50}
    s.update(spec)
    return _meta(top, {"limit": s}, name="top")


def test_integers_accept_int_and_lenient_coerces_a_numeric_string():
    meta = _int_probe()
    assert validate_args(meta, {"limit": 5}) == []
    assert validate_args(meta, {"limit": "5"}, lenient=True) == []
    errors = validate_args(meta, {"limit": "5"}, lenient=False)
    assert errors == ["'limit' must be an integer"]


def test_integers_reject_bools_floats_and_non_numeric_strings():
    meta = _int_probe()
    for bad in (True, 5.0, "five", "5.5", None):
        for lenient in (False, True):
            errors = validate_args(meta, {"limit": bad}, lenient=lenient)
            assert errors and "must be an integer" in errors[0], (bad, lenient)


def test_an_out_of_range_integer_is_an_error_never_a_clamp():
    meta = _int_probe()
    for lenient in (False, True):
        assert validate_args(meta, {"limit": 999}, lenient=lenient) == [
            "'limit' above maximum 50"]
        assert validate_args(meta, {"limit": 0}, lenient=lenient) == [
            "'limit' below minimum 1"]


def test_minimum_and_maximum_spellings_are_honoured():
    """JSON Schema says minimum/maximum; the menu uses min/max. Both."""
    meta = _int_probe(minimum=3, maximum=4)
    meta.args["limit"].pop("min")
    meta.args["limit"].pop("max")
    assert validate_args(meta, {"limit": 2}) == ["'limit' below minimum 3"]
    assert validate_args(meta, {"limit": 5}) == ["'limit' above maximum 4"]
    assert validate_args(meta, {"limit": 3}) == []


def test_numbers_accept_int_and_float_and_lenient_coerces_a_string():
    def price(amount=1.0):
        return {"amount": amount}
    meta = _meta(price, {"amount": {"type": "number"}}, name="price")
    for good in (1, 1.5):
        assert validate_args(meta, {"amount": good}) == []
    assert validate_args(meta, {"amount": "2.5"}, lenient=True) == []
    assert validate_args(meta, {"amount": "2.5"}, lenient=False) != []
    assert validate_args(meta, {"amount": True}) != []
    assert validate_args(meta, {"amount": "lots"}, lenient=True) != []


# ── strings and patterns ───────────────────────────────────────────────────

def test_a_string_arg_rejects_a_non_string():
    def search(query="x"):
        return {"query": query}
    meta = _meta(search, {"query": {"type": "string"}}, name="search")
    assert validate_args(meta, {"query": "phone"}) == []
    errors = validate_args(meta, {"query": 5})
    assert errors == ["'query' must be a string"]


def test_a_pattern_only_string_arg_must_match_the_whole_value():
    def invoice(name="x"):
        return {"name": name}
    meta = _meta(invoice, {"name": {"type": "pattern",
                                    "pattern": r"INC\d+"}}, name="invoice")
    assert validate_args(meta, {"name": "INC42"}) == []
    assert validate_args(meta, {"name": "INC42 (draft)"}) != []
    assert validate_args(meta, {"name": "42"}) != []


def test_a_broken_pattern_does_not_reject_every_call():
    """A declaration that does not compile is the DECLARATION's bug. Turning
    it into a per-call refusal would hide the probe entirely."""
    meta = _period_probe()
    meta.args["period"]["pattern"] = "("
    assert validate_args(meta, {"period": "november"}) == []


# ── the bridge: invalid model calls become a typed refusal ─────────────────

class _FakeEngine:
    def __init__(self, tools, calls):
        self.tools, self.calls = tools, calls

    def reset(self):
        pass

    def run(self, query, max_steps=8, max_new_tokens=512):
        results = [self.tools[0](**kw) for kw in self.calls]
        return {"type": "respond", "success": True, "error": None,
                "function_calls": [], "results": results}

    def close(self):
        pass


@pytest.fixture
def fake_needle(monkeypatch):
    """A fake `needle` whose engine calls the first tool with fixed kwargs."""
    state = {"calls": [], "tools": []}
    mod = types.ModuleType("needle")

    def tool(fn=None, *, triggers=None):
        def deco(f):
            f._triggers = triggers
            return f
        return deco(fn) if fn is not None else deco

    def Needle(tools=None, **kw):
        state["tools"] = list(tools or [])
        return _FakeEngine(state["tools"], state["calls"])

    mod.tool = tool
    mod.Needle = Needle
    monkeypatch.setitem(sys.modules, "needle", mod)
    from neuralosd._cmd import model_bridge
    model_bridge.clear_cache()
    yield state
    model_bridge.clear_cache()


def _bridge_metas():
    def by_period(period="november"):
        return {"period": period}
    return [_meta(by_period, {"period": {
        "type": "enum", "values": ["november", "october", "q3"],
        "pattern": r"(nov|november|oct|october|q[1-4])( 20[2-9][0-9])?"}},
        name="by_period")]


def test_the_model_may_name_an_alias_the_pattern_accepts(fake_needle):
    fake_needle["calls"].append({"period": "nov 2026"})
    from neuralosd._cmd.model_bridge import model_ask
    got = model_ask("revenue for nov 2026", _bridge_metas())
    assert got and got[0]["period"] == "nov 2026"


def test_an_invalid_model_call_is_reported_as_data_so_it_can_retry(
        fake_needle):
    """One invalid attempt then a valid one: the valid call ANSWERED, so the
    user gets an answer — the invalid attempt is a diagnostic, not a refusal.
    """
    fake_needle["calls"].extend([{"bogus": 1}, {"period": "november"}])
    from neuralosd._cmd.model_bridge import model_ask
    got = model_ask("revenue by period", _bridge_metas())
    assert got and got[0]["period"] == "november"
    assert any("invalid_arguments" in str(r.get("error"))
               for r in got) is False        # the failure is not the answer


def test_a_run_with_only_invalid_calls_raises_invalid_arguments(fake_needle):
    fake_needle["calls"].append({"bogus": 1})
    from neuralosd._cmd.model_bridge import model_ask
    with pytest.raises(InvalidArgumentsError) as exc:
        model_ask("revenue by period", _bridge_metas())
    detail = exc.value.details[0]
    assert detail["probe"] == "by_period"
    assert any("unknown argument 'bogus'" in e for e in detail["errors"])
    assert "invalid arguments for by_period" in str(exc.value)


def test_the_router_turns_invalid_arguments_into_a_declared_refusal(tmp_path):
    """The envelope carries the bare token and the detail; the audit row too."""
    def by_period(period="november"):
        return {"period": period}
    probes = [probe_dec(description="by period, caged",
                        triggers=["by period"],
                        args={"period": {"type": "enum",
                                         "values": ["november"]}},
                        name="by_period")(by_period)]

    def bad_fallback(question, metas):
        raise InvalidArgumentsError([{"probe": "by_period",
                                      "arguments": {"period": "someday"},
                                      "errors": ["'period' must be one of "
                                                 "['november']"]}])

    r = _router(tmp_path, probes, model_fallback=bad_fallback,
                min_question_coverage=0.0, floor=0.0, margin=0.0)
    with pytest.raises(NoResults) as exc:
        r.ask("xyzzy plugh")        # no overlap: the model is consulted
    env = exc.value.envelope
    assert env["refusal_reason"] == "invalid_arguments"
    assert env["refusal_reason"] in REFUSAL_REASONS
    assert env["results"] is None
    assert env["invalid_arguments"][0]["probe"] == "by_period"
    assert "invalid_arguments" in env["error"]
    # audited with the score vector, like every other refusal
    import json
    rows = [json.loads(l) for l in
            open(tmp_path / "ask_audit.jsonl", encoding="utf-8")
            if l.strip()]
    assert rows[-1]["refusal_reason"] == "invalid_arguments"
