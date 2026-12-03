"""Menu and callable must agree: drift is warned at load, not discovered live.

The menu is the contract the router routes, gates and extracts against; the
callable is what executes. When they diverge — an argument added to
`instance.py` and not to `needle_menu.json`, or a callable parameter the menu
never declares — the router extracts an argument the function cannot accept
(or cannot supply one it requires). That used to be silent until a question
failed. `menu_backed_probes` now warns once per probe per process.
"""
import json

import pytest

from neuralosd.menu_adapter import (MenuDriftWarning, probes_from_menu,
                                    signature_drift)


def _instance(tmp_path, menu, source):
    (tmp_path / "needle_menu.json").write_text(json.dumps(menu),
                                               encoding="utf-8")
    (tmp_path / "bridge.py").write_text(source, encoding="utf-8")
    return str(tmp_path)


def _entry(name, args=None, triggers=None):
    return {"name": name,
            "description": name.replace("_", " "),
            "triggers": triggers or [name.replace("_", " ")],
            "parameters": {"type": "object",
                           "properties": args or {},
                           "required": [a for a, s in (args or {}).items()
                                        if s.get("required", True)]}}


PERIOD = {"period": {"type": "string", "enum": ["november", "october"]}}


def test_an_aligned_menu_loads_without_a_warning(tmp_path):
    menu = [_entry("by_period", args=PERIOD)]
    src = ('from neuralosd import probe\n'
           '@probe(description="by period", triggers=["by period"], '
           'args={"period": {"type": "enum", "values": ["november", '
           '"october"]}}, name="by_period")\n'
           'def by_period(period="november"):\n'
           '    return {"period": period}\n'
           'PROBES = [by_period]\n')
    d = _instance(tmp_path, menu, src)
    with _no_warning():
        probes = probes_from_menu(d, errors={})
    assert [p._probe.name for p in probes] == ["by_period"]


class _no_warning:
    """Assert no MenuDriftWarning is raised inside the block."""

    def __enter__(self):
        import warnings
        self._ctx = warnings.catch_warnings(record=True)
        self._records = self._ctx.__enter__()
        warnings.simplefilter("always")
        return self

    def __exit__(self, *exc):
        self._ctx.__exit__(*exc)
        drift = [w for w in self._records
                 if issubclass(w.category, MenuDriftWarning)]
        assert not drift, [str(w.message) for w in drift]


def test_a_menu_arg_the_callable_cannot_accept_is_warned(tmp_path):
    menu = [_entry("by_period", args=PERIOD)]
    src = ('from neuralosd import probe\n'
           '@probe(description="by period", triggers=["by period"], '
           'args={"period": {"type": "enum", "values": ["november"]}}, '
           'name="by_period")\n'
           'def by_period():\n'
           '    return {"ok": True}\n')
    d = _instance(tmp_path, menu, src)
    with pytest.warns(MenuDriftWarning) as rec:
        probes_from_menu(d, errors={})
    messages = [str(w.message) for w in rec]
    assert any("declares argument 'period'" in m and "does not accept it" in m
               for m in messages)


def test_a_callable_parameter_the_menu_does_not_declare_is_warned(tmp_path):
    menu = [_entry("by_period")]          # declares NO arguments
    src = ('from neuralosd import probe\n'
           '@probe(description="by period", triggers=["by period"], '
           'name="by_period")\n'
           'def by_period(period):\n'
           '    return {"period": period}\n')
    d = _instance(tmp_path, menu, src)
    with pytest.warns(MenuDriftWarning) as rec:
        probes_from_menu(d, errors={})
    messages = [str(w.message) for w in rec]
    assert any("requires 'period'" in m
               and "menu does not declare it" in m for m in messages)


def test_a_callable_default_satisfies_a_menu_declared_required_arg(tmp_path):
    """The declaration says required; the function defaults it. That is not
    drift — the deterministic path hands the function its own default, and
    validate_args accepts the omission in both modes."""
    menu = [_entry("top", args={"limit": {"type": "integer", "min": 1,
                                          "max": 50}})]
    src = ('from neuralosd import probe\n'
           '@probe(description="top", triggers=["top"], '
           'args={"limit": {"type": "integer", "min": 1, "max": 50}}, '
           'name="top")\n'
           'def top(limit=10):\n'
           '    return {"limit": limit}\n')
    d = _instance(tmp_path, menu, src)
    with _no_warning():
        probes_from_menu(d, errors={})


def test_a_kwargs_callable_accepts_anything(tmp_path):
    menu = [_entry("search", args={"q": {"type": "string"}})]
    src = ('from neuralosd import probe\n'
           '@probe(description="search", triggers=["search"], '
           'args={"q": {"type": "string"}}, name="search")\n'
           'def search(**kw):\n'
           '    return {"q": kw.get("q")}\n')
    d = _instance(tmp_path, menu, src)
    with _no_warning():
        probes_from_menu(d, errors={})


def test_the_warning_is_emitted_once_per_process(tmp_path):
    menu = [_entry("by_period", args=PERIOD)]
    src = ('from neuralosd import probe\n'
           '@probe(description="by period", triggers=["by period"], '
           'name="by_period")\n'
           'def by_period():\n'
           '    return {"period": "november"}\n')
    d = _instance(tmp_path, menu, src)
    with pytest.warns(MenuDriftWarning):
        probes_from_menu(d, errors={})
    with _no_warning():       # the registry reloaded: no second warning
        probes_from_menu(d, errors={})


def test_signature_drift_is_pure_and_reports_both_directions():
    def fn(period, limit=5):
        return {}

    drift = signature_drift(fn, {"period": {"type": "string"},
                                 "bogus": {"type": "string"}})
    assert any("declares argument 'bogus'" in m for m in drift)
    assert not any("'limit'" in m for m in drift)   # defaulted, not required
    assert signature_drift(fn, {"period": {"type": "string"},
                                "limit": {"type": "integer"}}) == []
    assert signature_drift(fn, {}) == [
        "fn requires 'period' but the menu does not declare it"]
