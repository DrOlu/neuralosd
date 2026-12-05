"""Never answer a different question because the right one needs a value.

Found by sweeping 23 real instances: the best-ranked probe scored 2x the
runner-up but needed an argument the question did not carry ("dns records"
for a probe that takes a zone), so the router executed a lower-ranked
executable probe and returned ITS answer. That is the substitution this
system refuses everywhere else. The rule is strict: only a STRICTLY lower
lexical score blocks; a tie is genuine ambiguity, and the executable
candidate is the one that can answer the question as asked.
"""
import pytest

from neuralosd import probe as probe_dec
from neuralosd.router import NoResults, Router


def _p(name, triggers, fn=None, args=None):
    fn = fn or (lambda **_kw: {"ok": name})
    fn.__name__ = name
    return probe_dec(description=name.replace("_", " "), triggers=triggers,
                     args=args or {}, name=name)(fn)


def _router(tmp_path, probes):
    return Router(probes=probes, cache_file=str(tmp_path / "c.json"),
                  audit_file=str(tmp_path / "a.jsonl"),
                  config_dir=str(tmp_path))


ZONE_ARG = {"zone": {"type": "string", "required": True}}


def _strict_pair(tmp_path):
    caged = _p("cf_dns", ["dns records"], args=ZONE_ARG)
    other = _p("cf_shared_ips", ["shared records"])
    return _router(tmp_path, [caged, other]), caged, other


def test_a_strictly_lower_executable_probe_is_not_substituted(tmp_path):
    r, caged, other = _strict_pair(tmp_path)
    with pytest.raises(NoResults) as e:
        r.ask("dns records")
    env = e.value.envelope
    assert env["refusal_reason"] == "args_not_extractable"
    assert env["probe"] is None
    assert env["results"] is None
    dry = r.dry_run("dns records")
    assert dry["would"] == "refused" and dry["refusal_reason"] == \
        "args_not_extractable"
    # the lower probe was never executed
    assert other() == {"ok": "cf_shared_ips"}


def test_a_tie_resolves_to_the_executable_candidate(tmp_path):
    caged = _p("cf_dns", ["dns records"], args=ZONE_ARG)
    other = _p("cf_dns_ip", ["dns records"])   # identical phrasing: a real tie
    r = _router(tmp_path, [caged, other])
    env = r.ask("dns records")
    assert env["probe"] == "cf_dns_ip"          # tied score, executable wins
    dry = r.dry_run("dns records")
    assert dry["would"] == "answered" and dry["probe"] == "cf_dns_ip"


def test_the_model_fallback_gets_the_chance_instead_of_substitution(tmp_path):
    caged = _p("cf_dns", ["dns records"], args=ZONE_ARG)
    other = _p("cf_shared_ips", ["shared records"])
    seen = {}

    def fallback(question, metas):
        seen["metas"] = [m.name for m in metas]
        return [{"from": "model", "_tool": "cf_dns"}]

    r = Router(probes=[caged, other], model_fallback=fallback,
               cache_file=str(tmp_path / "c.json"),
               audit_file=str(tmp_path / "a.jsonl"),
               config_dir=str(tmp_path))
    env = r.ask("dns records")
    assert env["mode"] == "model"
    assert "cf_dns" in seen["metas"]
