"""Tests-first: v2.6.0 — pi as builder and operator (out of the box).

Pi (https://pi.dev, badlogic/pi-mono) is a coding agent that runs headless
(`pi --provider P --model M --print`). neuralosd drives it two ways:

  BUILDER  `neuralosd build "average shipping cost per unit by region"`
           pi works inside the instance directory and writes the probe code;
           NEURALOSD then judges it: forbidden files must be untouched, the
           instance must load, and BOTH banks must replay green. Any
           failure -> the instance is restored to its pre-pi state.
  OPERATOR `neuralosd pi ask "why did refusals go up?"` — pi investigates
           using the closed list of neuralosd commands; its command runs
           are audited like any other subprocess.

Safety model, unchanged: pi proposes, neuralosd verifies. Pi never marks
its own homework as done.

All unit tests run with an INJECTABLE runner — no pi, no model, no network.
One e2e test exercises the REAL pi with the z-ai/glm-5.3-flash model and
is skipped when pi or its auth is absent.
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

CSV = "region,units\nNorth,100\nSouth,200\nEast,50\nNorth,30\n"

DEFAULT_MODEL = "z-ai/glm-5.3-flash"
DEFAULT_PROVIDER = "openrouter"


def _build(tmp_path, name="inst", csv=CSV):
    from types import SimpleNamespace
    from neuralosd._cmd import init as init_cmd
    src = tmp_path / "s.csv"
    src.write_text(csv, encoding="utf-8")
    out = str(tmp_path / name)
    os.makedirs(out, exist_ok=True)
    init_cmd.run(SimpleNamespace(source=str(src), out=out, name=name,
                                 packages=None, extra_sources=None,
                                 join_on=None, since=None, header=None,
                                 secret_ref=None, secret_header=None))
    return out


# ── the runner: command construction + execution ──────────────────────────

def test_pi_command_construction_pins_model_and_scopes_the_agent(monkeypatch):
    # Hermetic: on a host where the optional nah guard is enabled and the Pi
    # hook is installed, pi_command deliberately omits --no-extensions.
    monkeypatch.delenv("NEURALOSD_NAH", raising=False)
    from neuralosd.pisources import pi_command
    argv = pi_command("check the gaps", model=DEFAULT_MODEL,
                      provider=DEFAULT_PROVIDER)
    joined = " ".join(argv)
    assert "pi" == argv[0]
    assert "--print" in argv                      # headless, non-TUI
    assert "--no-session" in argv                 # stateless one-shot
    assert argv[argv.index("--provider") + 1] == DEFAULT_PROVIDER
    assert argv[argv.index("--model") + 1] == DEFAULT_MODEL
    # scoped: extensions/MCP/skills/context files off — the task prompt is
    # the whole world, nothing else leaks in
    for flag in ("--no-extensions", "--no-mcp", "--no-skills",
                 "--no-context-files"):
        assert flag in argv
    assert "check the gaps" in argv[-1]


def test_pi_run_uses_the_instance_dir_as_cwd_and_names_missing_pi(tmp_path):
    from neuralosd import pisources
    seen = {}

    def fake_execute(argv, cwd=None, timeout=None):
        seen["cwd"] = cwd
        seen["argv"] = argv
        return "pi says: done"

    out = pisources.pi_run(["pi", "--print", "hi"], cwd=str(tmp_path),
                           execute=fake_execute)
    assert out == "pi says: done"
    assert seen["cwd"] == str(tmp_path)

    def boom(argv, cwd=None, timeout=None):
        raise FileNotFoundError("pi")

    with pytest.raises(SystemExit) as e:
        pisources.pi_run(["pi", "--print", "hi"], execute=boom)
    assert "pi" in str(e.value).lower()
    assert "install" in str(e.value).lower()


# ── setup: honest checks, like agent-browser ──────────────────────────────

def test_setup_green_when_pi_and_model_work():
    from neuralosd.pisources import setup
    report = setup(which_fn=lambda n: "/usr/local/bin/pi" if n == "pi"
                   else None,
                   runner=lambda argv, cwd=None, timeout=None:
                       _fake_runner_ok(argv),
                   model=DEFAULT_MODEL, provider=DEFAULT_PROVIDER)
    assert report["installed"] is True
    assert report["ping_ok"] is True
    assert report["model_ok"] is True


def _fake_runner_ok(argv):
    if "--list-models" in argv or "--model" in argv:
        return "ready"                            # model resolves, pi answers
    return "ok"


def test_setup_without_pi_names_the_install():
    from neuralosd.pisources import setup
    with pytest.raises(SystemExit) as e:
        setup(which_fn=lambda n: None,
              runner=lambda argv, cwd=None, timeout=None: "",
              model=DEFAULT_MODEL, provider=DEFAULT_PROVIDER)
    blob = str(e.value).lower()
    assert "pi" in blob and "install" in blob
    assert "npm" in blob or "pi-mono" in blob


def test_setup_with_an_unknown_model_says_so(tmp_path):
    """A model pattern that resolves to nothing is its own honest failure —
    the fix is --list-models, not a silent fallback to some other model."""
    from neuralosd.pisources import setup
    from neuralosd import pisources

    def runner(argv, cwd=None, timeout=None):
        if "--model" in argv:
            raise SystemExit('Error: Model "*nope*" not found. '
                             "Use --list-models to see available models.")
        return "ok"

    report = setup(which_fn=lambda n: "/usr/local/bin/pi", runner=runner,
                   model="*nope*", provider=DEFAULT_PROVIDER)
    assert report["ping_ok"] is False
    assert "list-models" in (report.get("error") or "")


# ── the builder: pi writes, neuralosd judges ──────────────────────────────

def test_build_prompt_carries_the_contract(tmp_path):
    from neuralosd.pisources import build_prompt
    out = _build(tmp_path)
    prompt = build_prompt("average shipping cost per unit by region",
                          instance_dir=out)
    blob = prompt.lower()
    assert "probe" in blob
    assert "@probe" in prompt                    # the decorator contract
    assert "triggers" in prompt.lower()
    assert "golden" in blob and "traps" in blob  # banks are off-limits
    assert "do not" in blob or "never" in blob   # explicit prohibitions


def test_build_restores_the_instance_when_banks_go_red(tmp_path):
    """Pi 'succeeds' but leaves the instance broken (a bank regresses).
    The builder must RESTORE the pre-pi instance and report failure — a
    broken capability must never be presented as delivered."""
    from neuralosd.pisources import build_capability
    out = _build(tmp_path)
    before = open(os.path.join(out, "probes.py"), encoding="utf-8").read()
    golden_before = open(os.path.join(out, "golden.json"),
                         encoding="utf-8").read()

    def bad_pi(argv, cwd=None, timeout=None):
        # corrupt the probes file AND tamper with the trap bank
        with open(os.path.join(cwd, "probes.py"), "a",
                  encoding="utf-8") as fh:
            fh.write("\nTHIS IS NOT PYTHON\n")
        with open(os.path.join(cwd, "traps.json"), "w",
                  encoding="utf-8") as fh:
            fh.write('{"items": []}')

    report = build_capability("add a probe", instance_dir=out,
                              execute=bad_pi, model=DEFAULT_MODEL,
                              provider=DEFAULT_PROVIDER)
    assert report["ok"] is False
    assert open(os.path.join(out, "probes.py"),
                encoding="utf-8").read() == before
    assert open(os.path.join(out, "golden.json"),
                encoding="utf-8").read() == golden_before


def test_build_reports_success_when_verification_passes(tmp_path):
    from neuralosd.pisources import build_capability
    out = _build(tmp_path)
    before = open(os.path.join(out, "probes.py"), encoding="utf-8").read()

    def harmless_pi(argv, cwd=None, timeout=None):
        pass                                     # pi did nothing harmful

    report = build_capability("add something", instance_dir=out,
                              execute=harmless_pi, model=DEFAULT_MODEL,
                              provider=DEFAULT_PROVIDER)
    assert report["ok"] is True
    assert open(os.path.join(out, "probes.py"),
                encoding="utf-8").read() == before
    assert report["verified"] is True            # banks replayed green


def test_new_probes_are_born_trapped_via_the_builder(tmp_path):
    """The v2.1.0 birth-trap contract holds for pi-built probes too: after a
    successful build, every probe in the menu has its misuse trap banked."""
    from neuralosd.pisources import build_capability
    out = _build(tmp_path)

    def add_real_probe(argv, cwd=None, timeout=None):
        path = os.path.join(cwd, "probes.py")
        src = open(path, encoding="utf-8").read()
        # a VALID edit: define the probe BEFORE registering it in PROBES
        src = src.replace("PROBES = [", """
@probe(description="The single largest units value",
       triggers=["max units", "largest units"])
def max_units():
    vals = [float(r["units"]) for r in bridge.rows()
            if r.get("units") not in (None, "")]
    return {"max": max(vals), "_tool": "max_units"}

PROBES = [max_units, """)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(src)

    report = build_capability("add a max-units probe", instance_dir=out,
                              execute=add_real_probe, model=DEFAULT_MODEL,
                              provider=DEFAULT_PROVIDER)
    assert report["ok"] is True
    from neuralosd._cmd._common import load_instance
    traps = json.loads(open(os.path.join(out, "traps.json"),
                            encoding="utf-8").read())
    qs = [t["q"] for t in traps["items"]]
    assert any("max_units" in q for q in qs), (
        "the pi-built probe must be born with its misuse trap")

    inst = load_instance(out)
    env = inst.ask("max units", use_cache=False)
    assert env["probe"] == "max_units"


# ── the operator: pi drives the closed command list ───────────────────────

def test_operator_prompt_lists_the_closed_command_set(tmp_path):
    from neuralosd.pisources import operator_prompt
    prompt = operator_prompt("why did refusals go up?", instance_dir=str(
        _build(tmp_path)))
    for cmd in ("gaps", "slo", "golden", "mothball", "synonyms", "drift"):
        assert cmd in prompt


def test_operator_runs_in_the_instance_dir(tmp_path):
    from neuralosd.pisources import operate
    out = _build(tmp_path)
    seen = {}

    def fake_execute(argv, cwd=None, timeout=None):
        seen["cwd"] = cwd
        return "refusals clustered around shipping cost"

    answer = operate("why did refusals go up?", instance_dir=out,
                     execute=fake_execute, model=DEFAULT_MODEL,
                     provider=DEFAULT_PROVIDER)
    assert "shipping cost" in answer
    assert seen["cwd"] == out


# ── the REAL thing: glm-5.3-flash builds and the instance answers ─────────

@pytest.mark.skipif(os.environ.get("NEURALOSD_PI_E2E") != "1",
                    reason="set NEURALOSD_PI_E2E=1 to run the real "
                           "glm-5.3-flash build (needs pi + auth + network)")
def test_e2e_real_pi_builds_a_working_probe(tmp_path):
    from neuralosd.pisources import build_capability
    out = _build(tmp_path)
    report = build_capability(
        'Add a new probe named max_units that answers "what is the maximum '
        'units": return {"max": <largest units value>} from the units '
        'column. Give it triggers ["max units", "largest units"].',
        instance_dir=out, model=DEFAULT_MODEL, provider=DEFAULT_PROVIDER,
        timeout=900)
    assert report["ok"] is True, f"pi build failed: {report}"
    from neuralosd._cmd._common import load_instance
    inst = load_instance(out)
    env = inst.ask("max units", use_cache=False)
    assert env["probe"] == "max_units"
    assert _first(_res(env)) == 200             # North 100 + 30, South 200
    traps = json.loads(open(os.path.join(out, "traps.json"),
                            encoding="utf-8").read())
    assert any("max_units" in t["q"] for t in traps["items"])


def _first(res):
    res = res[0] if isinstance(res, list) else res
    return res.get("max")


def _res(env):
    res = env.get("results")
    return res[0] if isinstance(res, list) else res


# ── v2.4.1 hotfix follow-ups: delta gating + stale-trap retraction ────────

def test_build_gates_on_the_delta_not_preexisting_red(tmp_path):
    """A bank that was ALREADY red before pi ran is a pre-existing condition
    — reported as a warning, never attributed to the builder. The gate
    measures the delta."""
    from neuralosd.banks import record_golden
    from neuralosd.pisources import build_capability
    out = _build(tmp_path)
    record_golden(out, q="how many rows", expect_probe="row_count",
                  value=999, shape="count", by="olu", source="manual",
                  method="count")                    # pre-existing red
    def harmless_pi(argv, cwd=None, timeout=None):
        pass
    report = build_capability("add something", instance_dir=out,
                              execute=harmless_pi, model=DEFAULT_MODEL,
                              provider=DEFAULT_PROVIDER)
    assert report["ok"] is True                      # delta zero -> deliver
    assert report["pre_existing"], "the pre-existing red must be reported"


def test_build_still_blocks_on_new_failures_it_introduces(tmp_path):
    # earlier tests in the full-suite order leave the shared
    # neuralosd_inst_inst module bound to THEIR probes module — this test
    # needs a clean namespace or the wreck below would be invisible
    import sys as _sys
    for _m in ("neuralosd_inst_inst", "bridge", "models"):
        _sys.modules.pop(_m, None)
    from neuralosd.banks import record_golden
    from neuralosd.pisources import build_capability
    out = _build(tmp_path)
    import shutil as _shutil
    def bank_wrecker(argv, cwd=None, timeout=None):
        # genuinely break the probe: the golden case errors out
        p = os.path.join(cwd, "probes.py")
        src = open(p, encoding="utf-8").read()
        src = src.replace("    return bridge.count()",
                          '    raise RuntimeError("wrecked by pi")')
        open(p, "w", encoding="utf-8").write(src)
        _shutil.rmtree(os.path.join(cwd, "__pycache__"),
                       ignore_errors=True)
    record_golden(out, q="how many rows", expect_probe="row_count",
                  value=4, shape="count", by="olu", source="manual",
                  method="count")
    report = build_capability("break routing", instance_dir=out,
                              execute=bank_wrecker, model=DEFAULT_MODEL,
                              provider=DEFAULT_PROVIDER)
    print("WRECK2:", json.dumps({k: report[k] for k in ("ok", "error")
                                 if k in report}))
    row_count_src = [l for l in open(os.path.join(out, "probes.py"),
                                     encoding="utf-8").read().splitlines()
                     if "return bridge.count" in l or "raise RuntimeError" in l]
    print("WRECK-FILE:", row_count_src)
    from neuralosd._cmd._common import load_instance as _li
    _inst = _li(out)
    _fn = _inst.router.by_name.get("row_count")
    try:
        print("WRECK-CALL:", _fn())
    except Exception as _e:
        print("WRECK-CALL raised:", str(_e)[:60])
    env = _inst.ask("how many rows", use_cache=False)
    print("WRECK-ASK:", json.dumps(env.get("results"))[:150])
    import sys as _s
    print("LEAKED:", sorted(m for m in _s.modules
                            if m in ("bridge", "models", "instance",
                                     "needle")))
    assert report["ok"] is False
    assert "NEW failure" in report["error"]


def test_retract_stale_traps_touches_auto_traps_only(tmp_path):
    from neuralosd.banks import retract_stale_traps
    out = _build(tmp_path)
    traps_path = os.path.join(out, "traps.json")
    bank = json.loads(open(traps_path, encoding="utf-8").read())
    bank["items"].append({
        "q": "warehouse values distinct_warehouse",
        "expect_refusal": True,
        "note": "auto-synthesized misuse trap for distinct_warehouse"})
    bank["items"].append({
        "q": "human wrote this one", "expect_refusal": True,
        "note": "added by hand after the incident"})
    with open(traps_path, "w", encoding="utf-8") as fh:
        json.dump(bank, fh, indent=2)

    # birth traps only exist after a load — same as real usage
    from neuralosd._cmd._common import load_instance
    load_instance(out)
    menu = [m.name for m in load_instance(out).router.metas]
    result = retract_stale_traps(out, menu)
    assert any("distinct_warehouse" in q for q in result["retracted"])
    bank = json.loads(open(traps_path, encoding="utf-8").read())
    qs = [i["q"] for i in bank["items"]]
    assert "warehouse values distinct_warehouse" not in qs
    assert "human wrote this one" in qs              # human traps: untouchable
    assert "how many rows row_count" in qs           # live probe: kept


def test_bank_replays_bypass_the_ask_cache(tmp_path):
    """A cached answer must never mask a broken probe: the ask cache is for
    SERVING, bank replays are for VERIFYING. Found during the real
    global-superstore build — pinned so it stays fixed."""
    from neuralosd.banks import record_golden
    out = _build(tmp_path)
    record_golden(out, q="how many rows", expect_probe="row_count",
                  value=4, shape="count", by="olu", source="manual",
                  method="count")
    from neuralosd._cmd._common import load_instance
    inst = load_instance(out)
    inst.ask("how many rows", use_cache=True)    # prime the cache (v=4)

    # NOW break the probe:
    p = os.path.join(out, "probes.py")
    src = open(p, encoding="utf-8").read()
    src = src.replace("    return bridge.count()",
                      '    raise RuntimeError("broken after caching")')
    open(p, "w", encoding="utf-8").write(src)

    fresh = load_instance(out)
    golden = json.loads(open(os.path.join(out, "golden.json"),
                             encoding="utf-8").read())
    summary = fresh.golden_run(golden)
    assert summary["wrong"] >= 1, (
        "a broken probe must fail the bank even with a cached answer")
