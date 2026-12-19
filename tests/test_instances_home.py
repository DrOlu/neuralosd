"""Standard instance home and layout: ~/neuralos-instances + instance.json.

Every generator (init, plugin source, plasma) writes the same standard files
and every created instance lands under the user's instance home unless an
explicit --out is given. The `instances` command lists, checks and adopts.
"""
import json
import os
import sys
from types import SimpleNamespace

import pytest

from neuralosd import instances as std


def _home(tmp_path, monkeypatch):
    base = tmp_path / "neuralos-instances"
    monkeypatch.setenv("NEURALOSD_INSTANCES_HOME", str(base))
    return base


def _fake_home(tmp_path, monkeypatch):
    """Set the user home on POSIX (HOME) and Windows (USERPROFILE)."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("NEURALOSD_INSTANCES_HOME", raising=False)


def _minimal_probes(path):
    path.mkdir(parents=True, exist_ok=True)
    (path / "probes.py").write_text(
        'from neuralosd import probe\n\n'
        '@probe(description="How many rows", triggers=["how many rows"],\n'
        '       name="row_count")\n'
        'def row_count():\n'
        '    return {"count": 1}\n', encoding="utf-8")


def _standard_instance(path, name="demo"):
    _minimal_probes(path)
    std.scaffold_standard(str(path), name=name, generator="test",
                          kind="probes", readme=f"# {name}\n")
    return str(path)


# ── home directory ───────────────────────────────────────────────────────

def test_instances_home_defaults_to_home_neuralos_instances(
        tmp_path, monkeypatch):
    _fake_home(tmp_path, monkeypatch)
    assert std.instances_home() == str(tmp_path / "neuralos-instances")


def test_instances_home_env_override_expands_tilde(tmp_path, monkeypatch):
    _fake_home(tmp_path, monkeypatch)
    monkeypatch.setenv("NEURALOSD_INSTANCES_HOME", "~/custom-inst")
    assert std.instances_home() == str(tmp_path / "custom-inst")


def test_ensure_instances_home_creates_the_directory(tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    assert not home.exists()
    assert std.ensure_instances_home() == str(home)
    assert home.is_dir()
    assert std.ensure_instances_home() == str(home)       # idempotent


def test_instance_path_is_a_subfolder_and_rejects_traversal(
        tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    p = std.instance_path("Global Sales")
    assert os.path.dirname(p) == str(home)
    assert os.path.basename(p) == "Global-Sales"
    assert home.is_dir()
    # separators are neutralised, never allowed to escape
    evil = std.instance_path("../../etc/passwd")
    assert os.path.commonpath([str(home), evil]) == str(home)
    for bad in ("", "   ", "..", "."):
        with pytest.raises(ValueError):
            std.instance_path(bad)


# ── manifest ─────────────────────────────────────────────────────────────

def test_write_manifest_roundtrip_schema_and_created_at(tmp_path, monkeypatch):
    d = tmp_path / "inst"
    stamps = iter(["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"])
    monkeypatch.setattr(std, "_now", lambda: next(stamps))
    m1 = std.write_manifest(str(d), name="sales", generator="neuralosd init",
                            kind="csv", source="/data/sales.csv",
                            extra={"rows": 12})
    assert m1["schema"] == std.STANDARD_SCHEMA
    assert m1["standard_version"] == std.STANDARD_VERSION
    assert m1["name"] == "sales"
    assert m1["kind"] == "csv"
    assert m1["rows"] == 12
    assert m1["created_at"] == "2026-01-01T00:00:00Z"
    assert m1["updated_at"] == "2026-01-01T00:00:00Z"
    m2 = std.write_manifest(str(d), generator="neuralosd init",
                            extra={"rows": 13})
    assert m2["created_at"] == "2026-01-01T00:00:00Z"     # preserved
    assert m2["updated_at"] == "2026-01-02T00:00:00Z"
    assert m2["name"] == "sales"                          # preserved
    on_disk = json.loads((d / "instance.json").read_text(encoding="utf-8"))
    assert on_disk == m2
    assert std.read_manifest(str(d)) == m2


def test_read_manifest_tolerates_missing_and_corrupt(tmp_path):
    assert std.read_manifest(str(tmp_path)) is None
    (tmp_path / "instance.json").write_text("{not json", encoding="utf-8")
    assert std.read_manifest(str(tmp_path)) is None
    (tmp_path / "instance.json").write_text("[]", encoding="utf-8")
    assert std.read_manifest(str(tmp_path)) is None


def test_touch_manifest_records_last_build_and_creates_if_absent(tmp_path):
    d = tmp_path / "inst"
    _minimal_probes(d)
    m = std.touch_manifest(str(d), event="build", generator="pi")
    assert m["schema"] == std.STANDARD_SCHEMA
    assert m["name"] == "inst"
    assert m["last_build"]["event"] == "build"
    assert m["last_build"]["generator"] == "pi"
    m2 = std.touch_manifest(str(d), event="durable_build", generator="pi")
    assert m2["created_at"] == m["created_at"]
    assert m2["last_build"]["event"] == "durable_build"


# ── standard files ───────────────────────────────────────────────────────

def test_scaffold_standard_adds_missing_files_without_overwriting(tmp_path):
    d = tmp_path / "inst"
    _minimal_probes(d)
    custom_golden = {"items": [{"q": "how many rows",
                                "expect_probe": "row_count"}]}
    (d / "golden.json").write_text(json.dumps(custom_golden),
                                   encoding="utf-8")
    res = std.scaffold_standard(str(d), name="inst", generator="test",
                                readme="# custom\n", extra={"x": 1})
    assert set(res["added"]) == {"traps.json", "README.md", "instance.json"}
    assert json.loads((d / "golden.json").read_text(
        encoding="utf-8")) == custom_golden
    assert (d / "traps.json").is_file()
    assert (d / "README.md").read_text(encoding="utf-8") == "# custom\n"
    assert res["manifest"]["x"] == 1
    assert std.check_standard(str(d))["ok"] is True


def test_check_standard_reports_every_missing_piece(tmp_path):
    d = tmp_path / "empty"
    d.mkdir()
    rep = std.check_standard(str(d))
    assert rep["ok"] is False
    joined = "; ".join(rep["issues"])
    for needle in ("instance.json", "probes.py", "golden.json",
                   "traps.json", "README.md"):
        assert needle in joined
    # a malformed bank is flagged specifically
    (d / "golden.json").write_text("[]", encoding="utf-8")
    assert any("golden.json" in i for i in std.check_standard(str(d))["issues"])


def test_fix_instance_adopts_a_legacy_menu_instance(tmp_path):
    d = tmp_path / "legacy"
    d.mkdir()
    (d / "needle_menu.json").write_text(json.dumps([
        {"name": "count", "description": "count",
         "parameters": {"type": "object", "properties": {}},
         "triggers": ["how many"]}
    ]), encoding="utf-8")
    golden = {"items": [{"q": "how many", "expect_probe": "count"}]}
    (d / "golden.json").write_text(json.dumps(golden), encoding="utf-8")
    assert std.check_standard(str(d))["ok"] is False
    res = std.fix_instance(str(d))
    assert "instance.json" in res["added"]
    assert "golden.json" not in res["added"]              # kept existing
    assert json.loads((d / "golden.json").read_text(
        encoding="utf-8")) == golden
    rep = std.check_standard(str(d))
    assert rep["ok"] is True
    assert rep["manifest"]["kind"] == "menu"
    assert rep["manifest"]["name"] == "legacy"


def test_fix_instance_refuses_a_directory_that_is_not_an_instance(tmp_path):
    with pytest.raises(ValueError, match="not an instance"):
        std.fix_instance(str(tmp_path))
    with pytest.raises(ValueError, match="not a directory"):
        std.fix_instance(str(tmp_path / "missing"))


def test_list_instances_and_survey_only_see_instance_subfolders(
        tmp_path, monkeypatch):
    home = _home(tmp_path, monkeypatch)
    good = home / "good"
    _standard_instance(good, "good")
    legacy = home / "legacy"
    _minimal_probes(legacy)
    (home / "not-an-instance").mkdir()
    (home / "README.txt").write_text("x", encoding="utf-8")

    found = [os.path.basename(p) for p in std.list_instances(str(home))]
    assert found == ["good", "legacy"]
    rep = std.survey(str(home))
    assert rep["ok"] is False
    by_name = {r["name"]: r for r in rep["instances"]}
    assert by_name["good"]["ok"] is True
    assert by_name["legacy"]["ok"] is False

    std.fix_instance(str(legacy))
    assert std.survey(str(home))["ok"] is True
    one = std.survey(str(home), ["good"])
    assert [r["name"] for r in one["instances"]] == ["good"]


# ── generators ───────────────────────────────────────────────────────────

def test_init_defaults_to_the_instances_home_and_writes_manifest(
        tmp_path, monkeypatch, capsys):
    from neuralosd import cli
    home = _home(tmp_path, monkeypatch)
    csv = tmp_path / "sales.csv"
    csv.write_text("region,units\nNorth,1\nSouth,2\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", [
        "neuralosd", "init", "--source", str(csv), "--name", "My Sales",
        "--no-eval"])
    cli.main()
    out = capsys.readouterr().out
    assert "instance.json" in out
    inst = home / "My-Sales"
    assert inst.is_dir()
    assert (inst / "probes.py").is_file()
    manifest = json.loads((inst / "instance.json").read_text(
        encoding="utf-8"))
    assert manifest["schema"] == std.STANDARD_SCHEMA
    assert manifest["name"] == "My Sales"
    assert manifest["kind"] == "delimited"
    assert manifest["generator"] == "neuralosd init"
    assert manifest["source"] == str(csv)
    rep = std.check_standard(str(inst))
    assert rep["ok"] is True, rep["issues"]


def test_init_explicit_out_is_respected_and_still_standard(
        tmp_path, monkeypatch):
    from neuralosd._cmd import init as init_cmd
    _home(tmp_path, monkeypatch)
    csv = tmp_path / "sales.csv"
    csv.write_text("region,units\nNorth,1\n", encoding="utf-8")
    out = tmp_path / "custom-place"
    init_cmd.run(SimpleNamespace(source=str(csv), name="sales", out=str(out),
                                 packages="", extra_sources=None,
                                 join_on=None, since=None, header=None,
                                 secret_ref=None, plugin_dir=None,
                                 no_eval=True))
    assert (out / "instance.json").is_file()
    assert std.check_standard(str(out))["ok"] is True


def test_init_redacts_credentials_from_the_manifest_source(tmp_path):
    from neuralosd._cmd.init import _redact_source
    red = _redact_source("mysql://user:secret@db.host:3306/app?token=abc")
    assert "secret" not in red and "abc" not in red
    assert red.startswith("mysql://***@db.host")
    assert _redact_source("/data/sales.csv") == "/data/sales.csv"


def test_plasma_write_probe_module_writes_standard_layout(
        tmp_path, monkeypatch):
    from neuralosd import plasma
    _home(tmp_path, monkeypatch)
    d = tmp_path / "plasma-inst"
    catalog = {"version": "9.9.9", "commands": []}
    plasma.write_probe_module(str(d), catalog, catalog_path="catalog.json",
                              root=".plasma")
    for name in ("probes.py", "catalog.json", "golden.json", "traps.json",
                 "README.md", "instance.json"):
        assert (d / name).is_file(), name
    m = json.loads((d / "instance.json").read_text(encoding="utf-8"))
    assert m["schema"] == std.STANDARD_SCHEMA
    assert m["kind"] == "plasma"
    assert m["generator"] == "neuralosd plasma init"
    assert "9.9.9" in m["source"]
    assert std.check_standard(str(d))["ok"] is True


def test_plasma_init_defaults_to_the_instances_home(tmp_path, monkeypatch):
    from neuralosd import plasma
    from neuralosd._cmd import plasma as plasma_cli
    home = _home(tmp_path, monkeypatch)
    monkeypatch.setattr(plasma, "load_catalog",
                        lambda bin_path=None, timeout=60: {
                            "version": "9.9.9", "commands": []})
    monkeypatch.setattr(plasma, "build_probes",
                        lambda catalog, **kw: [])
    a = SimpleNamespace(plasma_cmd="init", plasma_bin="plasma", timeout=10,
                        json=False, root=".plasma", events=None, out=None,
                        group=None, include=None)
    assert plasma_cli.run(a) == 0
    d = home / "plasma-instance"
    assert (d / "probes.py").is_file()
    assert (d / "instance.json").is_file()
    assert std.check_standard(str(d))["ok"] is True


def test_pi_build_contract_forbids_touching_the_manifest_and_touches_it(
        tmp_path, monkeypatch):
    from neuralosd import pisources
    assert "instance.json" in pisources._FORBIDDEN
    assert "instance.json" in pisources._BUILDER_CONTRACT

    _home(tmp_path, monkeypatch)
    csv = tmp_path / "s.csv"
    csv.write_text("region,units\nNorth,100\nSouth,200\n", encoding="utf-8")
    from neuralosd._cmd import init as init_cmd
    out = tmp_path / "inst"
    init_cmd.run(SimpleNamespace(source=str(csv), name="inst", out=str(out),
                                 packages="", extra_sources=None,
                                 join_on=None, since=None, header=None,
                                 secret_ref=None, plugin_dir=None,
                                 no_eval=True))
    m0 = json.loads((out / "instance.json").read_text(encoding="utf-8"))
    assert "last_build" not in m0

    report = pisources.build_capability(
        "add something", instance_dir=str(out),
        execute=lambda argv, cwd=None, timeout=None: "noop",
        timeout=30)
    assert report["ok"] is True
    m1 = json.loads((out / "instance.json").read_text(encoding="utf-8"))
    assert m1["last_build"]["event"] == "build"
    assert m1["created_at"] == m0["created_at"]


# ── CLI command ──────────────────────────────────────────────────────────

def test_instances_cli_lists_checks_and_fixes(tmp_path, monkeypatch, capsys):
    from neuralosd import cli
    home = _home(tmp_path, monkeypatch)
    _standard_instance(home / "good", "good")
    legacy = home / "legacy"
    _minimal_probes(legacy)

    monkeypatch.setattr(sys, "argv", ["neuralosd", "instances", "--json"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is False
    assert {r["name"] for r in report["instances"]} == {"good", "legacy"}

    monkeypatch.setattr(sys, "argv", ["neuralosd", "instances", "--check"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
    capsys.readouterr()

    monkeypatch.setattr(sys, "argv", ["neuralosd", "instances", "--fix"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "2 instance(s), 2 standard" in out
    assert (legacy / "instance.json").is_file()

    monkeypatch.setattr(sys, "argv", ["neuralosd", "instances", "--check",
                                      "good"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0


def test_cli_startup_creates_the_instances_home(tmp_path, monkeypatch):
    from neuralosd import cli
    _fake_home(tmp_path, monkeypatch)
    monkeypatch.setattr(sys, "argv", ["neuralosd", "version"])
    cli.main()
    assert (tmp_path / "neuralos-instances").is_dir()


def test_npm_launcher_creates_the_instances_home():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    path = os.path.join(root, "npm", "neuralosd", "bin", "neuralosd.mjs")
    src = open(path, encoding="utf-8").read()
    assert 'path.join(homedir(), "neuralos-instances")' in src
    assert "mkdir(INSTANCES_DIR" in src
