"""`neuralosd init` — scaffold a working instance from a data source.

Supported sources (self-contained, no external scripts):
  *.csv / *.tsv    — column profiled; count / list / distinct / sum probes
  *.xlsx / *.xlsm  — Excel workbook profiled (needs openpyxl; all sheets)
  *.json / *.jsonl — key profiled; count / list / lookup probes
  *.db / *.sqlite  — SQLite database profiled (stdlib sqlite3; tables,
                     columns, row counts; first table drives the probes)
  syslog:<path>    — syslog text file (RFC3164/RFC5424, stdlib only)
  journal:[UNIT]   — journald via `journalctl -o json` (bounded, newest first)
  wevtutil:<CH>    — Windows Event Log channel via `wevtutil ... /f:XML`
  plasma:<path>    — Plasma EDR events.jsonl (WHIDS/tap/identity events)
  anything else    — a contract template the user fills in
"""
import json
import os
import re
import sys

from .. import instances as _std


def _redact_source(src):
    """The manifest keeps a source reference, never a credential."""
    text = str(src)
    text = re.sub(r"(://)[^/@\s]+@", r"\1***@", text)
    text = re.sub(r"([?&][^=&\s]+=)[^&\s]+", r"\1***", text)
    return text


def profile_any(src):
    """Dispatch a source to the right profiler. Shared with the drift
    re-audit (v2.3.0), which re-profiles the source and checks what broke."""
    if src.endswith((".xlsx", ".xlsm")):
        return _profile_xlsx(src)
    # prefix sources FIRST (a "plasma:/x.jsonl" also ends with .jsonl)
    if src.startswith(("journal:", "journalctl:")):
        return _profile_journal(src)
    if src.startswith(("wevt:", "wevtutil:")):
        return _profile_wevt(src)
    if src.startswith("syslog:"):
        return _profile_syslog(src)
    if src.startswith("plasma:"):
        return _profile_plasma(src)
    if src.startswith(("mitm:", "har:")):
        return _profile_har(src)
    if src.startswith("rea:"):
        return _profile_rea(src)
    if src.startswith("browser:"):
        return _profile_browser(src)
    if src.startswith("api:"):
        return _profile_api(src)
    if src.endswith((".csv", ".tsv")):
        return _profile_delimited(src)
    if src.endswith((".json", ".jsonl")):
        return _profile_json(src)
    if src.endswith((".db", ".sqlite", ".sqlite3")):
        return _profile_sqlite(src)
    if src.endswith((".xlsx", ".xlsm")):
        return _profile_xlsx(src)
    return {"kind": "opaque", "columns": [], "rows": None}


def _init_from_source_plugin(a, src, out):
    """Scaffold an instance backed by a plugin source.

    Contract: the source object exposes `profile(spec) -> dict` (optional,
    used for validation/metadata) and `probes(spec) -> [@probe functions]`.
    The generated probes.py loads the plugin and calls it with the saved spec,
    so data access stays in the plugin and the instance stays reproducible.
    """
    from ..plugins.loader import load_bundle
    from ..plugins.manifest import PluginError

    body = src[len("plugin:"):]
    name, _, spec = body.partition(":")
    name, spec = name.strip(), spec.strip()
    if not name:
        raise SystemExit("error: --source plugin: needs a source name, e.g. "
                         "plugin:acme:events.csv")
    dirs = list(getattr(a, "plugin_dir", None) or [])
    try:
        bundle = load_bundle(out, plugin_dirs=dirs)
    except PluginError as exc:
        raise SystemExit(f"error: cannot load plugin source: {exc}")
    source = bundle.registry.source(name)
    if source is None:
        known = bundle.registry.source_names()
        raise SystemExit(
            f"error: no plugin source named {name!r} "
            f"(known: {', '.join(known) or 'none'}). Pass --plugin-dir.")
    probes_fn = getattr(source, "probes", None)
    if not callable(probes_fn):
        raise SystemExit(
            f"error: source plugin {name!r} has no probes(spec)")
    try:
        probes = list(probes_fn(spec) or [])
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(f"error: plugin source {name!r} failed: {exc}")
    if not probes:
        raise SystemExit(f"error: plugin source {name!r} returned no probes")
    bad = [p for p in probes if getattr(p, "_probe", None) is None]
    if bad:
        raise SystemExit(
            f"error: plugin source {name!r} returned {len(bad)} object(s) "
            "that are not @probe functions")
    profile = {}
    profile_fn = getattr(source, "profile", None)
    if callable(profile_fn):
        try:
            profile = profile_fn(spec) or {}
        except Exception as exc:  # noqa: BLE001
            raise SystemExit(
                f"error: plugin source {name!r} could not profile: {exc}")
    record = bundle.registry.source_owner(name)
    entry = {"name": name, "enabled": True, "config": {}}
    if record is not None and record.manifest.path:
        entry["path"] = record.manifest.path
    elif record is not None:
        entry["entrypoint"] = record.manifest.entrypoint
    with open(os.path.join(out, "plugins.json"), "w",
              encoding="utf-8") as fh:
        # Do NOT write an allow list here: it would silently forbid a
        # backend/sink the operator adds later with --plugin-dir.
        json.dump({"plugins": [entry], "model_provider": None}, fh, indent=2)
        fh.write("\n")
    with open(os.path.join(out, "source.json"), "w", encoding="utf-8") as fh:
        json.dump({"plugin": name, "spec": spec,
                   "profile": profile if isinstance(profile, dict) else {}},
                  fh, indent=2, default=str)
        fh.write("\n")
    probes_py = f'''"""Plugin source instance — generated by `neuralosd init`."""
import json
import os

from neuralosd.plugins.loader import load_bundle

_HERE = os.path.dirname(os.path.abspath(__file__))
_bundle = load_bundle(_HERE)
with open(os.path.join(_HERE, "source.json"), encoding="utf-8") as _fh:
    _spec = json.load(_fh)["spec"]

PROBES = list(_bundle.probes()) + list(
    _bundle.registry.source({name!r}).probes(_spec))
'''
    with open(os.path.join(out, "probes.py"), "w", encoding="utf-8") as fh:
        fh.write(probes_py)
    with open(os.path.join(out, "traps.json"), "w", encoding="utf-8") as fh:
        json.dump({"version": 1, "items": []}, fh, indent=2)
        fh.write("\n")
    from .. import evalgen
    plugin_info = {"kind": "plugin",
                   "rows": profile.get("rows") if isinstance(profile, dict)
                   else None}
    eval_meta = evalgen.build_golden_bank(out, src, plugin_info)
    evalgen.write_golden(out, eval_meta)
    with open(os.path.join(out, "README.md"), "w", encoding="utf-8") as fh:
        fh.write(f"""# {a.name or name}

Scaffolded by `neuralosd init --source plugin:{name}:...`.

- Source plugin: `{name}`
- Spec: `{spec or '(none)'}`
- Probes: {len(probes)}

```sh
neuralosd ask --instance-dir . "how many rows"
neuralosd plugin doctor --instance-dir .
```
""")
    _std.scaffold_standard(
        out, name=a.name or name, generator="neuralosd init",
        kind="plugin", source=f"plugin:{name}",
        extra={"plugin": name})
    if not getattr(a, "no_eval", False):
        try:
            gate = evalgen.run_build_gate(out, src, plugin_info, eval_meta,
                                          budget=30.0, save=True)
            print("\n" + gate["summary_line"])
            print(f"  evals: {gate['status']} (plugin source — unverified)")
            if gate.get("status") == "failed":
                raise SystemExit(
                    "error: build eval failed — the instance is labelled "
                    "evals.status=failed in instance.json")
        except SystemExit:
            raise
        except Exception as e:                       # noqa: BLE001
            msg = f"{type(e).__name__}: {str(e)[:160]}"
            print(f"\nbuild eval: could not run ({msg})")
            try:
                from .. import evalgen as _eg
                _std.update_manifest(out, evals={
                    "framework": _eg.FRAMEWORK, "status": "failed",
                    "ok": False, "problems": [f"build eval crashed: {msg}"],
                    "checked_at": _eg._now_iso()})
            except OSError:
                pass
            raise SystemExit(f"error: build eval could not run: {msg}")
    print(f"instance '{a.name or name}' scaffolded at {out}")
    print(f"  plugin source — {name} ({len(probes)} probe(s))")
    print(f"  catalog       — {os.path.join(out, 'source.json')}")
    print(f"  banks         — golden.json, traps.json (add verified cases)")
    print(f'\ntry:  neuralosd ask --instance-dir {out} "how many rows"')
    return 0


def run(a):
    src = a.source
    if getattr(a, "out", None):
        out = os.path.abspath(a.out)
    else:
        try:
            out = _std.instance_path(a.name)
        except ValueError as exc:
            raise SystemExit(f"error: {exc}") from None
    os.makedirs(out, exist_ok=True)

    if str(src).startswith("plugin:"):
        if getattr(a, "extra_source", None) or getattr(a, "extra_sources", None):
            raise SystemExit("error: plugin: sources do not support "
                             "--extra-source; put the join in the plugin")
        return _init_from_source_plugin(a, src, out)

    info = profile_any(src)
    if info.get("kind") == "api":
        # re-profile with the credential cage (the reference, not the secret)
        info = _profile_api(src, header=getattr(a, "header", None),
                            secret_ref=getattr(a, "secret_ref", None))

    # v2.4.0 multi-source; v2.8.0: extras of ANY source kind
    # NOTE: the CLI dest is "extra_source" (singular); tests may pass
    # "extra_sources" (plural) via SimpleNamespace — accept both
    extras_arg = (getattr(a, "extra_sources", None)
                  or getattr(a, "extra_source", None))
    extras = []
    for extra_src in (extras_arg or []):
        extra_src = str(extra_src)
        if extra_src.startswith("browser:"):
            raise SystemExit(
                "error: --extra-source does not support browser: sources "
                "(live page snapshots do not join reliably) — use api: for "
                "web data")
        ei = profile_any(extra_src)
        if ei.get("kind") in ("opaque", None):
            raise SystemExit(
                f"error: could not profile extra source {extra_src!r}")
        if ":" in extra_src and not os.path.isfile(extra_src):
            name = _safe(extra_src.split(":", 1)[1].split("/")[0].split(
                "?")[0] or "source")
        else:
            name = _safe(os.path.splitext(
                os.path.basename(extra_src))[0])
        ei["_name"] = name
        ei["_path"] = os.path.abspath(extra_src) if os.path.isfile(
            extra_src) else extra_src
        extras.append(ei)
    join_on = getattr(a, "join_on", None)

    _write_bridge(out, src, info, extras=extras, join_on=join_on)
    _write_probes(out, a.name, info, extras=extras, join_on=join_on)
    eval_meta = _write_banks(out, info, src=src)
    if extras:
        skip = [p for p in ("count_in", "joined_count")
                if p in (eval_meta.get("unverified_probes") or [])]
        if skip:
            eval_meta["skip_execute_probes"] = skip
        extra_sources = []
        for e in extras:
            epath = e.get("path") or e.get("_path") or e.get("url")
            sha = None
            if epath and os.path.isfile(str(epath)):
                from ..evalgen import _sha256
                sha = _sha256(str(epath))
            extra_sources.append({"source": epath, "sha256": sha})
        eval_meta["extra_sources"] = extra_sources
    _write_readme(out, a.name, src, info)
    _std.scaffold_standard(
        out, name=a.name, generator="neuralosd init",
        kind=info.get("kind"), source=_redact_source(src),
        extra={"rows": info.get("rows")})

    n = len(info.get("columns", []))
    print(f"instance '{a.name}' scaffolded at {out}")
    print(f"  instance.json — standard {_std.STANDARD_SCHEMA}")
    print(f"  bridge.py     — pure-python data layer ({info.get('kind')})")
    print(f"  probes.py     — {n} column(s) profiled")
    if info.get("sheets"):
        print(f"  sheets        — {', '.join(info['sheets'])}")
    if info.get("tables"):
        print("  tables        — " + ", ".join(
            f"{t} ({v['rows']} rows)"
            for t, v in info["tables"].items()))
    if info.get("kind") == "xlsx":
        nr = info.get("named_ranges") or {}
        if nr:
            print(f"  named ranges  — {', '.join(sorted(nr))}")
        fc = sum(v.get("formulas", 0) for v in
                 (info.get("sheet_info") or {}).values())
        if fc:
            print(f"  formulas      — {fc} across "
                  f"{len(info.get('sheet_info') or {})} sheet(s)")
    if info.get("log"):
        print(f"  events        — {info.get('rows')} entries "
              f"(cap {info.get('cap')}, newest first)")
        if info.get("parse_errors"):
            print(f"  note          — {info['parse_errors']} unparsable "
                  "line(s) skipped (recorded in bridge.py LOG_INTEGRITY)")
    print("  golden.json   — positive bank (fill from verified sessions)")
    print("  traps.json    — refusal bank (what this instance must NOT answer)")
    print("  README.md     — next steps")
    print(f"\ntry:  neuralosd ask --instance-dir {out} \"how many rows\"")

    # Prevention: a bridge import the frozen binary can't satisfy fails at
    # runtime with (at best) an ImportError and (at worst) silence. Catch it
    # at BIRTH — non-fatal here, loud in the report.
    try:
        from .instance_audit import audit_instance, current_runtime_importable, \
            collect_instance_imports, print_report
        mods = collect_instance_imports(out)
        bundled = current_runtime_importable(mods)
        rep = audit_instance(out, bundled, set(bundled))
        if not rep["ok"]:
            print("\n⚠ import audit — this instance will NOT load in the frozen "
                  "binary until fixed:\n")
            print(print_report({"instances": [rep]}))
            print("\n  fix: install the modules into the sidecar "
                  "(neuralosd sidecar --setup --with <mods>) or set NEURALOSD_SIDECAR")
    except Exception:                                    # noqa: BLE001
        pass                                             # never block scaffolding

    # A generated instance is born UNMEASURED, and the two template golden
    # cases say nothing about the other probes. Run the routing half of the
    # build eval now: it executes nothing (dry_run only), so it is safe on
    # any source, and it tells the author immediately which probes are dead,
    # which need an argument the trigger cannot supply, and whether the
    # traps still refuse.
    if getattr(a, "no_eval", False):
        try:
            from .. import evalgen
            _std.update_manifest(out, evals={
                "framework": evalgen.FRAMEWORK, "status": "skipped",
                "ok": None, "reason": "--no-eval",
                "oracle_items": len([i for i in (eval_meta.get("items") or [])
                                     if (i.get("oracle") or {}).get("value")
                                     is not None]),
                "verified_probes": eval_meta.get("verified_probes") or [],
                "unverified_probes": eval_meta.get("unverified_probes") or [],
                "baseline": None,
            })
        except OSError:
            pass
    if not getattr(a, "no_eval", False):
        try:
            from .. import evalgen
            gate = evalgen.run_build_gate(out, src, info, eval_meta,
                                          budget=30.0, save=True)
            report = gate["report"]
            print("\n" + gate["summary_line"])
            print(f"  evals: {gate['status']}"
                  + (f" — {gate['summary']['oracle_items']} oracle value(s)"
                     if gate["summary"].get("oracle_items") else "")
                  + (f", baseline: {gate['summary']['baseline']}"
                     if gate["summary"].get("baseline") else ""))
            if gate["summary"].get("unverified_probes"):
                print("  unverified probes: "
                      + ", ".join(gate["summary"]["unverified_probes"][:12]))
            for row in report["probes"]:
                if row["route"] != "ok":
                    print(f"  {row['route']:<8} {row['probe']}: "
                          f"{row['question']!r} -> {row['winner'] or '-'} "
                          f"[{row['reason'] or '-'}]")
            for warning in report["summary"]["warnings"]:
                print(f"  warning: {warning}")
            for problem in gate["problems"]:
                print(f"  FAIL: {problem}")
            print(f"  details:  neuralosd eval {out}")
            if gate["status"] == "unverified":
                print("  note: source not independently readable at build "
                      "time — marked unverified in instance.json")
            if gate["status"] == "failed":
                raise SystemExit(
                    "error: build eval failed — the instance is labelled "
                    "evals.status=failed in instance.json; fix the source or "
                    "the probe and re-run init")
        except SystemExit:
            raise
        except Exception as e:                           # noqa: BLE001
            msg = f"{type(e).__name__}: {str(e)[:160]}"
            print(f"\nbuild eval: could not run ({msg})")
            try:
                from .. import evalgen as _eg
                _std.update_manifest(out, evals={
                    "framework": _eg.FRAMEWORK, "status": "failed",
                    "ok": False, "problems": [f"build eval crashed: {msg}"],
                    "checked_at": _eg._now_iso()})
            except OSError:
                pass
            raise SystemExit(f"error: build eval could not run: {msg}")


def _write_banks(out, info, src=None):
    """Ship behavioural banks with EVERY instance.

    golden.json: written by the eval-first generator (`evalgen`) with
    source-derived oracle receipts for every independently checkable probe.

    traps.json: refusal cases. A generated instance cannot know its real traps,
    but it CAN know that a nonsense question must refuse - and a bank that
    starts empty stays empty, so two safe smoke traps ship in it.

    These banks are what `neuralosd calibrate` fits thresholds from and what a
    menu-changing install replays before it will complete.
    """
    from .. import evalgen
    eval_meta = evalgen.build_golden_bank(out, src if src is not None else "",
                                          info)
    evalgen.write_golden(out, eval_meta)

    traps = {
        "_comment": "Refusal bank. A trap PASSES only when the router refuses. "
                    "A confident answer to a trap is the worst failure this "
                    "system has. Add one trap per capability you deliberately "
                    "did NOT build.",
        "items": [
            {"q": "xyzzy plugh", "expect_refusal": True,
             "refusal_reason": "no_probe_matches",
             "note": "nonsense must never route"},
            {"q": "how many rows are blocked", "expect_refusal": True,
             "refusal_reason": "dropped_filter",
             "note": "'blocked' is a status this instance cannot filter on"},
        ],
    }
    with open(os.path.join(out, "traps.json"), "w", encoding="utf-8") as fh:
        json.dump(traps, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    return eval_meta


def _profile_xlsx(path):
    """Profile an Excel workbook with openpyxl. First sheet drives the menu."""
    try:
        import openpyxl
    except ImportError:
        raise SystemExit(
            "error: reading .xlsx needs openpyxl.\n"
            "    pip install openpyxl       # or: pip install 'neuralosd[data]'")

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    formulas = _profile_formulas(path, wb.sheetnames)
    named_ranges = _named_ranges(wb)
    sheets = {}
    order = []
    for ws in wb.worksheets:
        order.append(ws.title)
        it = ws.iter_rows(values_only=True)
        header = [str(h) if h is not None else f"col{i}"
                  for i, h in enumerate(next(it, []))]
        sample = []
        n = 0
        for r in it:
            n += 1
            if len(sample) < 500:
                sample.append(r)
        cols = []
        for i, name in enumerate(header):
            vals = [r[i] for r in sample if i < len(r) and r[i] is not None]
            cols.append({"name": name, "type": _infer_type(vals),
                         "card": len(set(vals))})
        sheets[ws.title] = {"columns": cols, "rows": n}
    wb.close()

    for t, f in formulas.items():
        if t in sheets:
            sheets[t]["formulas"] = f["formulas"]
            sheets[t]["formula_samples"] = f["samples"]

    primary = order[0]
    return {"kind": "xlsx", "path": os.path.abspath(path), "sheet": primary,
            "sheets": order, "columns": _annotate(sheets[primary]["columns"]),
            "rows": sheets[primary]["rows"], "sheet_info": sheets,
            "named_ranges": named_ranges,
            "formula_count": formulas.get(primary, {}).get("formulas", 0)}


def _profile_formulas(path, sheetnames):
    """Count formula cells per sheet (data_only=False load shows the formula
    strings; the data_only load shows cached values). Sample up to 5."""
    import openpyxl
    formulas = {t: {"formulas": 0, "samples": []} for t in sheetnames}
    wb = openpyxl.load_workbook(path, read_only=True)
    try:
        for ws in wb.worksheets:
            count = 0
            samples = []
            for row in ws.iter_rows():
                for cell in row:
                    v = cell.value
                    if isinstance(v, str) and v.startswith("="):
                        count += 1
                        if len(samples) < 5:
                            samples.append(v)
            if ws.title in formulas:
                formulas[ws.title] = {"formulas": count, "samples": samples}
    finally:
        wb.close()
    return formulas


def _named_ranges(wb):
    """Workbook defined names -> {name: target}. Tolerates the pre-3.1
    openpyxl shape (a .definedName collection) defensively."""
    out = {}
    try:
        dns = wb.defined_names
    except AttributeError:
        return out
    try:
        for k, v in dns.items():
            out[str(k)] = getattr(v, "value", "") or getattr(v, "attr_text",
                                                             "") or ""
    except AttributeError:
        try:
            for d in dns.definedName:
                out[str(d.name)] = d.value or ""
        except Exception:
            return out
    return out


_ID_HINTS = ("row id", "postal", "zip", " id", "id ", "_id", "code", "sku",
             "phone", "fax")


def _is_measure(col):
    """Numeric, and not an identifier / code / year-like field."""
    if col.get("type") not in ("int", "float"):
        return False
    low = f" {str(col.get('name', '')).lower()} "
    return not any(h in low for h in _ID_HINTS)


def _is_dimension(col):
    """Categorical with few enough values to be useful as a group-by key."""
    card = col.get("card")
    return (col.get("type") in ("str", "bool")
            and card is not None and 2 <= card <= 100)


def _annotate(columns):
    """Attach date_column / dimensions / measures to a profiled column list."""
    date_col = next((c["name"] for c in columns if c.get("type") == "date"), None)
    dims = []
    if date_col:
        dims += ["year", "quarter", "month"]       # derived from the date column
    dims += [c["name"] for c in columns if _is_dimension(c)]
    measures = [c["name"] for c in columns if _is_measure(c)]
    for c in columns:
        c["dimensions"] = dims
        c["measures"] = measures
        c["date_column"] = date_col
    return columns


def _looks_like_date(values):
    import datetime
    seen = 0
    for v in values[:30]:
        t = str(v).strip()
        if not t:
            continue
        seen += 1
        if not any(sep in t for sep in ("-", "/")):
            return False       # a bare year/number is not a date column
        for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d/%m/%Y", "%m/%d/%Y",
                    "%d-%m-%Y", "%Y-%m-%d %H:%M:%S"):
            try:
                datetime.datetime.strptime(t[:19], fmt)
                break
            except ValueError:
                continue
        else:
            return False
    return seen > 0


def _infer_type(values):
    if not values:
        return "str"
    sample = values[:500]
    if all(isinstance(v, bool) for v in sample):
        return "bool"
    if all(isinstance(v, int) and not isinstance(v, bool) for v in sample):
        return "int"
    if all(isinstance(v, (int, float)) and not isinstance(v, bool)
           for v in sample):
        return "float"
    if all(hasattr(v, "year") for v in sample):
        return "date"
    if all(_is_int(v) for v in sample):
        return "int"
    if all(_is_float(v) for v in sample):
        return "float"
    return "str"


def _profile_delimited(path):
    import csv
    delim = "\t" if path.endswith(".tsv") else ","
    with open(path, newline="", encoding="utf-8", errors="replace") as f:
        reader = csv.reader(f, delimiter=delim)
        header = next(reader, [])
        rows = [r for r in reader]
    columns = []
    for i, col in enumerate(header):
        values = [r[i] for r in rows if i < len(r)][:1000]
        infer = "int" if values and all(_is_int(v) for v in values) else (
            "float" if values and all(_is_float(v) for v in values) else "str")
        if infer == "str" and _looks_like_date(values):
            infer = "date"
        columns.append({"name": col, "type": infer,
                        "card": len({v for v in values if v not in (None, "")})})
    return {"kind": "delimited", "path": os.path.abspath(path),
            "columns": _annotate(columns), "rows": len(rows), "delim": delim}


def _profile_sqlite(path):
    """Profile a SQLite database with stdlib sqlite3 — zero new deps, which
    is the whole point: the bundled-sqlite3 story means a frozen neuralosd
    binary can profile a .db file anywhere.

    Every table is profiled (columns, declared types, row counts); the FIRST
    table in creation order is the primary and drives the column-driven
    probes, exactly the scaffold a single-sheet workbook gets. All table
    names ship in the generated probes.py so the menu documents the schema.
    """
    import sqlite3
    conn = sqlite3.connect(f"file:{os.path.abspath(path)}?mode=ro", uri=True)
    try:
        names = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
            " AND name NOT LIKE 'sqlite_%'")]
        tables = {}
        for t in names:
            qt = str(t).replace('"', '""')
            info_rows = list(conn.execute(f'PRAGMA table_info("{qt}")'))
            sample = [tuple(r) for r in conn.execute(
                f'SELECT * FROM "{qt}" LIMIT 500')]
            n = conn.execute(f'SELECT COUNT(*) FROM "{qt}"').fetchone()[0]
            cols = []
            for i, cid in enumerate(info_rows):
                cname, decl = cid[1], (cid[2] or "").upper()
                if decl.startswith(("INT", "BIGINT", "SMALLINT", "TINYINT")):
                    infer = "int"
                elif decl.startswith(("REAL", "FLOA", "DOUB", "NUM",
                                      "DEC")):
                    infer = "float"
                else:
                    vals = [r[i] for r in sample
                            if i < len(r) and r[i] is not None]
                    infer = _infer_type([str(v) for v in vals])
                seen = {r[i] for r in sample if i < len(r)
                        and r[i] is not None}
                cols.append({"name": cname, "type": infer,
                             "card": len(seen)})
            tables[t] = {"columns": _annotate(cols), "rows": n}
    finally:
        conn.close()
    primary = names[0] if names else ""
    return {"kind": "sqlite", "path": os.path.abspath(path),
            "table": primary, "tables": tables,
            "columns": tables[primary]["columns"] if primary else [],
            "rows": tables[primary]["rows"] if primary else 0,
            "total_rows": sum(v["rows"] for v in tables.values())}


# Injectable for tests (and exotic deployments): set init._capture to a
# callable (cmd, cap) -> stdout to run a log source's capture from fixtures.
_capture = None


def _capture_cmd(cmd, cap):
    if _capture is not None:
        return _capture(cmd, cap)
    import subprocess
    from .. import nah
    from ..logsources import decode_tool_output
    try:
        nah.guard_command(cmd, boundary="log-source")
    except nah.NahBlocked as exc:
        raise SystemExit(f"error: {exc}") from None
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=120)
    except FileNotFoundError:
        raise SystemExit(
            f"error: {' '.join(cmd[:2])} is not available on this host.\n"
            "    (this source must be read on the machine that owns the log)")
    if r.returncode != 0:
        err = decode_tool_output(r.stderr or b"").strip()[:200]
        raise SystemExit(f"error: {' '.join(cmd)} failed: {err}")
    return decode_tool_output(r.stdout)


def _log_info(kind, rows, cap, columns, parse_errors=0, truncated=False,
              **extra):
    """Common profile shape for log sources. `rows` are the normalized event
    dicts from neuralosd.logsources; a parse error or a capped read is
    RECORDED, never silent."""
    from ..logsources import log_cap_default
    cols = []
    for name in columns:
        vals = [str(r.get(name)) for r in rows[:500]
                if r.get(name) not in (None, "")]
        cols.append({"name": name,
                     "type": "date" if name == "ts" else "str",
                     "card": len(set(vals))})
    info = {"kind": kind, "log": True,
            "columns": _annotate(cols), "rows": len(rows),
            "cap": cap or log_cap_default(),
            "parse_errors": parse_errors, "truncated": truncated}
    info.update(extra)
    return info


def _profile_browser(src):
    """Profile a page through the agent-browser CLI: the accessibility-tree
    snapshot becomes rows ({role, name, ref, depth}); roles become caged
    enums; refs are the action handles."""
    from ..websources import browser_rows
    url = src.split(":", 1)[1].strip()
    cap = 500
    rows = browser_rows(url, cap=cap, runner=_capture_cmd)
    role_cards = {}
    for r in rows:
        role_cards[r["role"]] = role_cards.get(r["role"], 0) + 1
    cols = [{"name": "role", "type": "str", "card": len(role_cards)},
            {"name": "name", "type": "str", "card": len(rows)},
            {"name": "ref", "type": "str", "card": len(rows)},
            {"name": "depth", "type": "int", "card": 4}]
    return {"kind": "browser", "url": url, "log": False,
            "columns": _annotate(cols), "rows": len(rows), "cap": cap,
            "roles": sorted(role_cards)}


def _profile_api(src, header=None, secret_ref=None):
    """Profile a JSON API (v2.4.0). The instance stores only the secret
    REFERENCE; the header is resolved through the scrt/op/env CLIs at ask
    time and never written to disk."""
    from ..apisources import api_rows
    url = src.split(":", 1)[1].strip()
    rows = api_rows(url, header_name=header, secret_ref=secret_ref)
    keys, seen = [], set()
    for r in rows[:1000]:
        for k in r:
            if k not in seen:
                seen.add(k)
                vals = [str(r[k]) for r in rows[:500] if r.get(k) is not None]
                infer = "int" if vals and all(_is_int(v) for v in vals) else (
                    "float" if vals and all(_is_float(v) for v in vals)
                    else "str")
                keys.append({"name": k, "type": infer,
                             "card": len(set(vals))})
    return {"kind": "api", "url": url, "columns": _annotate(keys),
            "rows": len(rows),
            "header": header or "", "secret_ref": secret_ref or ""}


def _profile_plasma(src):
    """Profile a Plasma events.jsonl store: the security event shape
    ({ts, host, event_type, severity, source, process, account, message})
    is normalized and profiled. Security-specific probes are scaffolded
    (critical_alerts, failed_logons, new_scheduled_tasks, etc.)."""
    from ..plasma import parse_plasma_events
    path = src.split(":", 1)[1].strip()
    cap = 10000
    parsed = parse_plasma_events(path, cap=cap)
    rows = parsed["rows"]
    # collect the union of keys across events (Plasma events are
    # type-dependent: WHIDS rows have technique, identity rows don't)
    all_keys = []
    seen_keys = set()
    for r in rows[:500]:
        for k in r:
            if k not in seen_keys:
                seen_keys.add(k)
                all_keys.append(k)
    cols = []
    for k in all_keys:
        vals = [str(r[k]) for r in rows[:500] if r.get(k) not in (None, "")]
        cols.append({"name": k,
                     "type": "date" if k == "ts" else "str",
                     "card": len(set(vals))})
    return {"kind": "plasma", "log": True, "path": path,
            "columns": _annotate(cols), "rows": len(rows),
            "cap": cap, "parse_errors": parsed["parse_errors"],
            "truncated": parsed["truncated"]}


def _column(name, kind, rows, **extra):
    vals = [str(r.get(name)) for r in rows[:500]
            if isinstance(r, dict) and r.get(name) not in (None, "")]
    return {"name": name, "type": kind, "card": len(set(vals)), **extra}


def _profile_har(src):
    """Profile a mitmproxy HAR capture: request/response rows."""
    from ..mitm import har_rows
    path = src.split(":", 1)[1].strip()
    cap = 5000
    parsed = har_rows(path, cap=cap)
    rows = parsed["rows"]
    cols = [_column("ts", "date", rows),
            _column("method", "str", rows),
            _column("host", "str", rows),
            _column("path", "str", rows),
            _column("status", "int", rows),
            _column("mime", "str", rows),
            _column("size", "int", rows),
            _column("time_ms", "float", rows)]
    dims = [c["name"] for c in cols
            if c["name"] in ("host", "status", "method", "mime")
            and c.get("card")]
    measures = [c["name"] for c in cols
                if c["name"] in ("time_ms", "size")]
    if dims:
        cols[0]["dimensions"] = dims
    if measures:
        cols[0]["measures"] = measures
    return {"kind": "har", "path": path, "columns": cols,
            "rows": len(rows), "cap": cap,
            "parse_errors": parsed["parse_errors"],
            "truncated": parsed["truncated"]}


def _profile_rea(src):
    """Profile one section of a rea evidence bundle."""
    from ..rea import rea_rows
    ref = src.split(":", 1)[1].strip()
    path, _, section = ref.partition("#")
    cap = 5000
    parsed = rea_rows(path, section=section or None, cap=cap)
    if parsed.get("missing_section"):
        available = ", ".join(sorted(parsed["sections"])) or "(none)"
        raise SystemExit(
            f"error: rea bundle has no section {section!r}; "
            f"available: {available}")
    rows = parsed["rows"]
    names, seen = [], set()
    for r in rows[:500]:
        for k in r:
            if k not in seen:
                seen.add(k)
                names.append(k)
    cols = []
    for k in names:
        sample = next((r.get(k) for r in rows
                       if r.get(k) not in (None, "")), None)
        if isinstance(sample, bool):
            kind = "bool"
        elif isinstance(sample, int):
            kind = "int"
        elif isinstance(sample, float):
            kind = "float"
        elif k in ("ts", "timestamp", "created_at"):
            kind = "date"
        else:
            kind = "str"
        cols.append(_column(k, kind, rows))
    dims = [c["name"] for c in cols
            if c["name"] in ("severity", "kind", "type", "confidence")
            and c.get("card")]
    if cols and dims:
        cols[0]["dimensions"] = dims
    return {"kind": "rea", "path": path,
            "section": parsed["section"], "sections": parsed["sections"],
            "columns": cols, "rows": len(rows), "cap": cap,
            "parse_errors": parsed["parse_errors"],
            "truncated": parsed["truncated"]}


def _profile_journal(src):
    from ..logsources import journal_rows, log_cap_default
    unit = src.split(":", 1)[1].strip() or None
    cap = log_cap_default()
    rows = journal_rows(cap=cap, unit=unit, runner=_capture_cmd)
    return _log_info("journald", rows, cap,
                     ("ts", "host", "app", "level", "unit", "message"),
                     unit=unit or "")


def _profile_wevt(src):
    from ..logsources import wevt_rows, log_cap_default
    channel = src.split(":", 1)[1].strip()
    cap = log_cap_default()
    rows = wevt_rows(channel, cap=cap, runner=_capture_cmd)
    return _log_info("wevtutil", rows, cap,
                     ("ts", "host", "app", "level", "event_id", "message"),
                     channel=channel)


def _profile_syslog(src):
    from ..logsources import parse_syslog_file, log_cap_default
    path = os.path.abspath(src.split(":", 1)[1].strip())
    cap = log_cap_default()
    parsed = parse_syslog_file(path, cap=cap)
    return _log_info("syslog", parsed["rows"], cap,
                     ("ts", "host", "app", "level", "message"),
                     parse_errors=parsed["parse_errors"],
                     truncated=parsed["truncated"], path=path)


def _profile_json(path):
    rows = []
    if path.endswith(".jsonl"):
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if line:
                    rows.append(json.loads(line))
    else:
        with open(path, encoding="utf-8", errors="replace") as f:
            data = json.load(f)
        rows = data if isinstance(data, list) else [data]
    keys = []
    if rows and isinstance(rows[0], dict):
        seen = set()
        for r in rows[:1000]:
            if isinstance(r, dict):
                for k in r:
                    if k not in seen:
                        seen.add(k)
                        sample = r.get(k)
                        keys.append({"name": k,
                                     "type": "int" if isinstance(sample, int)
                                     else "float" if isinstance(sample, float)
                                     else "bool" if isinstance(sample, bool)
                                     else "str"})
    return {"kind": "json", "path": os.path.abspath(path),
            "columns": keys, "rows": len(rows)}


def _safe(name):
    return "".join(ch if ch.isalnum() or ch == "_" else "_"
                   for ch in str(name)).lower().strip("_")


def _write_bridge(out, src, info, extras=None, join_on=None):
    sheet = info.get("sheet") or ""
    table = info.get("table") or ""
    kind = info.get("kind") or "opaque"
    date_column = ""
    for c in (info.get("columns") or []):
        if c.get("date_column"):
            date_column = c["date_column"]
            break
    bridge = f'''"""Data layer for the scaffolded instance — pure python, no model calls."""
import csv
import json
import os
import re

SOURCE = {json.dumps(info.get("url") or info.get("path")
                     or os.path.abspath(src))}
SHEET = {json.dumps(sheet)}
TABLE = {json.dumps(table)}
KIND = {json.dumps(kind)}
DATE_COLUMN = {json.dumps(date_column)}
_DATE_PARTS = ("year", "quarter", "month")


def _sqlite_rows():
    import sqlite3
    conn = sqlite3.connect("file:" + SOURCE + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            'SELECT * FROM "' + TABLE + '"')]
    finally:
        conn.close()


def _xlsx_rows():
    import openpyxl
    wb = openpyxl.load_workbook(SOURCE, read_only=True, data_only=True)
    ws = wb[SHEET] if SHEET and SHEET in wb.sheetnames else wb.worksheets[0]
    it = ws.iter_rows(values_only=True)
    header = [str(h) if h is not None else f"col{{i}}"
              for i, h in enumerate(next(it, []))]
    out = []
    for r in it:
        # row 1 was consumed as the header — data starts at row 2, exactly
        # like the CSV path (a header row is not a data point).
        if all(v is None for v in r):
            continue
        out.append({{header[i]: (r[i] if i < len(r) else None)
                    for i in range(len(header))}})
    wb.close()
    return out


def rows():
    if KIND == "plasma":
        return _plasma_rows()
    if KIND == "har":
        return _har_rows()
    if KIND == "rea":
        return _rea_rows()
    if KIND == "browser":
        return _browser_snapshot_rows()
    if KIND == "api":
        return _api_rows()
    if KIND in ("journald", "wevtutil", "syslog"):
        return _log_rows()
    if KIND == "sqlite":
        return _sqlite_rows()
    if SOURCE.endswith((".xlsx", ".xlsm")):
        return _xlsx_rows()
    if SOURCE.endswith((".csv", ".tsv")):
        delim = "\\t" if SOURCE.endswith(".tsv") else ","
        with open(SOURCE, newline="", encoding="utf-8", errors="replace") as f:
            return list(csv.DictReader(f, delimiter=delim))
    if SOURCE.endswith(".json"):
        with open(SOURCE, encoding="utf-8", errors="replace") as f:
            data = json.load(f)
        return data if isinstance(data, list) else [data]
    r = []
    with open(SOURCE, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if line:
                r.append(json.loads(line))
    return r


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _blank(v):
    """A blank cell is MISSING data, not a category called ''. Without this,
    an empty CSV cell becomes its own group and a distinct value."""
    if v is None:
        return None
    if isinstance(v, str) and not v.strip():
        return None
    return v


def count():
    return {{"count": len(rows())}}


def sample(n=10):
    return {{"rows": rows()[:n]}}


# Every probe below reports what it EXCLUDED. Silence is how a wrong answer
# looks correct: a filtered question that quietly drops its filter, or a total
# that counts rows a breakdown did not. rows_in == rows_counted + sum(skipped).

def distinct(column, cap=100):
    vals = [r.get(column) for r in rows()]
    present = [v for v in vals if _blank(v) is not None]
    clean = sorted({{str(v) for v in present}})
    return {{"column": column, "count": len(clean), "distinct": clean[:cap],
            "rows_in": len(vals), "rows_counted": len(present),
            "truncated": max(0, len(clean) - cap),
            "skipped": {{"null": len(vals) - len(present)}}}}


def total(column):
    n_rows = counted = bad = 0
    acc = 0.0
    for r in rows():
        n_rows += 1
        v = _num(r.get(column))
        if v is None:
            bad += 1
            continue
        counted += 1
        acc += v
    return {{"column": column, "sum": round(acc, 2), "n": counted,
            "rows_in": n_rows, "rows_counted": counted,
            "skipped": {{"non_numeric": bad}}}}


def average(column):
    n_rows = counted = bad = 0
    acc = 0.0
    for r in rows():
        n_rows += 1
        v = _num(r.get(column))
        if v is None:
            bad += 1
            continue
        counted += 1
        acc += v
    avg = round(acc / counted, 2) if counted else None
    return {{"column": column, "average": avg, "n": counted,
            "rows_in": n_rows, "rows_counted": counted,
            "skipped": {{"non_numeric": bad}}}}


def _parse_date(v):
    import datetime
    if v is None:
        return None
    if hasattr(v, "year") and hasattr(v, "month"):
        return v
    text = str(v).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%d/%m/%Y", "%m/%d/%Y", "%d-%m-%Y",
                "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.datetime.strptime(text[:19], fmt)
        except ValueError:
            continue
    try:
        return datetime.datetime.fromisoformat(text[:19])
    except ValueError:
        return None


def _date_part(value, part):
    d = _parse_date(value)
    if d is None:
        return None
    if part == "year":
        return str(d.year)
    if part == "quarter":
        return f"{{d.year}}-Q{{(d.month - 1) // 3 + 1}}"
    if part == "month":
        return f"{{d.year}}-{{d.month:02d}}"
    return None


def breakdown(dimension, measure):
    """GROUP BY: sum `measure` per `dimension`.

    `dimension` may be a column, or one of the derived date parts (year,
    quarter, month) read from DATE_COLUMN.
    """
    groups = {{}}
    n_rows = counted = miss_dim = miss_meas = 0
    grand = 0.0
    has_grand = False
    for r in rows():
        n_rows += 1
        value = _num(r.get(measure))
        if value is not None:
            grand += value
            has_grand = True
        if dimension in _DATE_PARTS:
            key = _date_part(r.get(DATE_COLUMN), dimension) if DATE_COLUMN else None
        else:
            key = _blank(r.get(dimension))
        if key is None:
            miss_dim += 1
            continue
        if value is None:
            miss_meas += 1
            continue
        counted += 1
        key = str(key)
        groups[key] = groups.get(key, 0.0) + value
    ordered = sorted(groups.items())
    total = round(sum(groups.values()), 2)
    skipped = {{}}
    if miss_dim:
        skipped["missing_" + dimension] = miss_dim
    if miss_meas:
        skipped["non_numeric_" + measure] = miss_meas
    out = {{"by": dimension, "measure": measure, "groups": len(ordered),
            "rows": [{{dimension: k, measure: round(v, 2)}} for k, v in ordered],
            "total": total, "rows_in": n_rows, "rows_counted": counted}}
    if skipped:
        out["skipped"] = skipped
    # Cross-check the parts against the whole. These differ EXACTLY when rows
    # were dropped for a missing dimension — which used to happen silently,
    # producing a breakdown that added up internally and disagreed with the
    # grand total by 50%.
    if has_grand:
        g = round(grand, 2)
        out["grand_total"] = g
        out["unaccounted"] = round(g - total, 2)
    return out
'''
    if info.get("kind") == "plasma":
        bridge += _plasma_bridge_extra(info)
    elif info.get("kind") == "xlsx":
        bridge += _xlsx_bridge_extra(info)
    elif info.get("log"):
        bridge += _log_bridge_extra(info)
    elif info.get("kind") == "api":
        bridge += _api_bridge_extra(info)
    if info.get("kind") == "browser":
        bridge += _browser_bridge_extra(info)
    if info.get("kind") == "har":
        bridge += _har_bridge_extra(info)
    if info.get("kind") == "rea":
        bridge += _rea_bridge_extra(info)
    if extras:
        bridge += _multi_source_extra(extras, join_on)

    with open(os.path.join(out, "bridge.py"), "w", encoding="utf-8") as f:
        f.write(bridge)


def _plasma_bridge_extra(info):
    """Plasma bridge: reads events.jsonl at ask time via plasma.py."""
    path = info.get("path") or ""
    cap = info.get("cap") or 10000
    return (
        "\n\nPLASMA_CAP = " + repr(int(cap)) + "\n"
        "\n\n"
        "def _plasma_rows():\n"
        "    from neuralosd.plasma import plasma_rows\n"
        "    return plasma_rows(" + repr(path) + ", cap=PLASMA_CAP)\n")


def _har_bridge_extra(info):
    """HAR bridge: reads the mitmproxy capture at ask time via mitm.py."""
    cap = info.get("cap") or 5000
    return (
        "\n\nHAR_CAP = " + repr(int(cap)) + "\n"
        "\n\n"
        "def _har_rows():\n"
        "    from neuralosd.mitm import har_rows\n"
        "    return har_rows(SOURCE, cap=HAR_CAP)['rows']\n"
        "\n\n"
        "def har_by(field):\n"
        "    counts = {}\n"
        "    for r in _har_rows():\n"
        "        k = str(r.get(field) if r.get(field) is not None "
        "else 'unknown')\n"
        "        counts[k] = counts.get(k, 0) + 1\n"
        "    return {('by_' + field): counts}\n"
        "\n\n"
        "def har_errors():\n"
        "    rows = [r for r in _har_rows()\n"
        "            if (r.get('status') or 0) >= 400 or r.get('error')]\n"
        "    return {'count': len(rows), 'requests': rows[:20]}\n"
        "\n\n"
        "def har_slow(n=10):\n"
        "    rows = sorted(_har_rows(),\n"
        "                  key=lambda r: r.get('time_ms') or 0,\n"
        "                  reverse=True)\n"
        "    return {'slowest': rows[:n]}\n")


def _rea_bridge_extra(info):
    """rea bridge: reads one evidence-bundle section at ask time."""
    cap = info.get("cap") or 5000
    section = info.get("section") or ""
    return (
        "\n\nREA_CAP = " + repr(int(cap)) + "\n"
        "REA_SECTION = " + repr(section) + "\n"
        "\n\n"
        "def _rea_rows():\n"
        "    from neuralosd.rea import rea_rows\n"
        "    return rea_rows(SOURCE, section=REA_SECTION or None,\n"
        "                    cap=REA_CAP)['rows']\n")


def _api_bridge_extra(info):
    """API bridge: re-fetch at ask time with the CAGED credential — only the
    secret REFERENCE lives in this file, resolved through scrt/op/env."""
    return (
        "\n\nAPI_CAP = " + json.dumps(500) + "\n"
        "HEADER_NAME = " + json.dumps(info.get("header") or "") + "\n"
        "SECRET_REF = " + json.dumps(info.get("secret_ref") or "") + "\n"
        "\n\n"
        "def _api_rows():\n"
        "    from neuralosd.apisources import api_rows\n"
        "    return api_rows(SOURCE, header_name=HEADER_NAME or None,\n"
        "                    secret_ref=SECRET_REF or None, cap=API_CAP)\n")


def _browser_bridge_extra(info):
    """Browser bridge: re-snapshot at ask time; a caged role filter."""
    return (
        "\n\n"
        "def _browser_snapshot_rows():\n"
        "    from neuralosd.websources import browser_rows\n"
        "    return browser_rows(SOURCE, cap=500)\n"
        "\n\n"
        "def nodes_by_role(role):\n"
        "    rows = [r for r in _browser_snapshot_rows()\n"
        "            if r.get(\"role\") == role]\n"
        "    return {\"role\": role, \"count\": len(rows), "
        "\"rows\": rows[:100]}\n")


def _multi_source_extra(extras, join_on):
    """One instance, several row sources of ANY kind, deterministic joins."""
    specs = {}
    for e in extras:
        spec = {"kind": e.get("kind"), "path": e.get("_path")
                or e.get("path"), "delim": e.get("delim", ","),
                "table": e.get("table"), "sheet": e.get("sheet"),
                "header": e.get("header"), "secret_ref":
                    e.get("secret_ref"), "url": e.get("url")}
        specs[e["_name"]] = spec
    # join spec: "name:key=key" names the extra; bare "key=key" joins the
    # first extra
    join_spec = None
    if join_on:
        if ":" in join_on:
            source_name, keys = join_on.split(":", 1)
            lk, rk = keys.split("=", 1)
            join_spec = {"source": source_name.strip(), "left": lk.strip(),
                         "right": rk.strip()}
        elif extras:
            join_spec = {"source": extras[0]["_name"], "left":
                         join_on.split("=", 1)[0].strip(),
                         "right": join_on.split("=", 1)[1].strip()}
    return (
        "\n\nEXTRA_SOURCES = " + repr(specs) + "\n"
        "JOIN_ON = " + repr(join_spec) + "\n"
        "\n\n"
        "def rows_of(source):\n"
        "    spec = EXTRA_SOURCES[source]\n"
        "    k = spec[\"kind\"]\n"
        "    if k in (\"delimited\", \"csv\", \"tsv\"):\n"
        "        import csv\n"
        "        with open(spec[\"path\"], newline=\"\", "
        "encoding=\"utf-8\",\n"
        "                  errors=\"replace\") as f:\n"
        "            return list(csv.DictReader(\n"
        "                f, delimiter=spec.get(\"delim\", \",\")))\n"
        "    if k == \"sqlite\":\n"
        "        import sqlite3\n"
        "        conn = sqlite3.connect(\"file:\" + spec[\"path\"] + "
        "\"?mode=ro\", uri=True)\n"
        "        conn.row_factory = sqlite3.Row\n"
        "        try:\n"
        "            return [dict(r) for r in conn.execute(\n"
        "                'SELECT * FROM ' + chr(34) + spec[\"table\"] + "
        "chr(34))]\n"
        "        finally:\n"
        "            conn.close()\n"
        "    if k == \"xlsx\":\n"
        "        import openpyxl\n"
        "        wb = openpyxl.load_workbook(spec[\"path\"], "
        "read_only=True,\n"
        "                                    data_only=True)\n"
        "        ws = wb[spec[\"sheet\"]] if spec.get(\"sheet\") else "
        "wb.worksheets[0]\n"
        "        it = ws.iter_rows(values_only=True)\n"
        "        header = [str(h) if h is not None else "
        "'col%d' % i\n"
        "                  for i, h in enumerate(next(it, []))]\n"
        "        out = []\n"
        "        for r in it:\n"
        "            if all(v is None for v in r):\n"
        "                continue\n"
        "            out.append({header[i]: (r[i] if i < len(r) else "
        "None)\n"
        "                        for i in range(len(header))})\n"
        "        wb.close()\n"
        "        return out\n"
        "    if k == \"json\":\n"
        "        import json as _j\n"
        "        with open(spec[\"path\"], encoding=\"utf-8\") as f:\n"
        "            data = _j.load(f)\n"
        "        if isinstance(data, list):\n"
        "            return [r for r in data if isinstance(r, dict)]\n"
        "        if isinstance(data, dict):\n"
        "            lists = [v for v in data.values() "
        "if isinstance(v, list)]\n"
        "            if len(lists) == 1:\n"
        "                return [r for r in lists[0] "
        "if isinstance(r, dict)]\n"
        "            return [data]\n"
        "        return []\n"
        "    if k == \"api\":\n"
        "        from neuralosd.apisources import api_rows\n"
        "        return api_rows(spec[\"url\"],\n"
        "                        header_name=spec.get(\"header\") "
        "or None,\n"
        "                        secret_ref=spec.get(\"secret_ref\") "
        "or None, cap=500)\n"
        "    raise ValueError(\"unknown source kind \" + str(k))\n"
        "\n\n"
        "def count_in(source):\n"
        "    return {\"source\": source, \"count\": len(rows_of(source))}\n"
        "\n\n"
        "def joined_rows():\n"
        "    if not JOIN_ON:\n"
        "        return {\"error\": \"no join key configured at init "
        "(--on)\"}\n"
        "    left_key = JOIN_ON[\"left\"]\n"
        "    right_key = JOIN_ON[\"right\"]\n"
        "    right = rows_of(JOIN_ON[\"source\"])\n"
        "    out = []\n"
        "    for r in rows():\n"
        "        for s in right:\n"
        "            if r.get(left_key) is not None and \\\n"
        "                    str(r.get(left_key)) == str(s.get(right_key)):\n"
        "                merged = dict(r)\n"
        "                merged.update(s)\n"
        "                out.append(merged)\n"
        "    return {\"count\": len(out), \"rows\": out}\n")



def _xlsx_bridge_extra(info):
    """Deep-Excel data layer, appended to the generated bridge.py: per-sheet
    stats, named-range resolution and a formula scan."""
    sheet_info = {t: {"rows": v.get("rows"),
                      "columns": len(v.get("columns") or []),
                      "formulas": v.get("formulas", 0)}
                  for t, v in (info.get("sheet_info") or {}).items()}
    si = json.dumps(sheet_info, ensure_ascii=False)
    nr = json.dumps(info.get("named_ranges") or {}, ensure_ascii=False)
    return (
        "\n\n"
        "SHEET_INFO = " + si + "\n"
        "NAMED_RANGES = " + nr + "\n"
        "\n"
        "\n"
        "def sheet_names():\n"
        "    return {\"sheets\": [dict(sheet=s, **v)\n"
        "                         for s, v in SHEET_INFO.items()]}\n"
        "\n"
        "\n"
        "def _resolve_ref(ws, ref):\n"
        "    from openpyxl.utils import column_index_from_string\n"
        "    m = re.match(r\"^\\$?([A-Z]+)\\$?(\\d+)(?::\\$?([A-Z]+)\\$?(\\d+))?$\", ref)\n"
        "    if not m:\n"
        "        raise ValueError(\"unsupported range: \" + ref)\n"
        "    c1 = column_index_from_string(m.group(1))\n"
        "    r1 = int(m.group(2))\n"
        "    c2 = column_index_from_string(m.group(3)) if m.group(3) else c1\n"
        "    r2 = int(m.group(4)) if m.group(4) else r1\n"
        "    for row in ws.iter_rows(min_row=r1, max_row=r2, min_col=c1,\n"
        "                            max_col=c2, values_only=True):\n"
        "        for v in row:\n"
        "            yield v\n"
        "\n"
        "\n"
        "def named_ranges():\n"
        "    \"\"\"Every defined name with its target and a bounded value preview.\n"
        "\n"
        "    A range that cannot be resolved reports the error on the entry — a\n"
        "    named range that resolves to nothing is a finding, not a silence.\n"
        "    \"\"\"\n"
        "    import openpyxl\n"
        "    out = {}\n"
        "    if not NAMED_RANGES:\n"
        "        return {\"named_ranges\": out}\n"
        "    wb = openpyxl.load_workbook(SOURCE, read_only=True)\n"
        "    try:\n"
        "        for name, target in NAMED_RANGES.items():\n"
        "            entry = {\"target\": target}\n"
        "            try:\n"
        "                sheet_part, ref = target.rsplit(\"!\", 1)\n"
        "                ws = wb[sheet_part.strip(\"'\")]\n"
        "                cells = []\n"
        "                for v in _resolve_ref(ws, ref.replace(\"$\", \"\")):\n"
        "                    cells.append(v)\n"
        "                    if len(cells) >= 100:\n"
        "                        break\n"
        "                entry[\"cells\"] = len(cells)\n"
        "                entry[\"preview\"] = cells[:10]\n"
        "            except Exception as e:\n"
        "                entry[\"error\"] = str(e)\n"
        "            out[name] = entry\n"
        "    finally:\n"
        "        wb.close()\n"
        "    return {\"named_ranges\": out}\n"
        "\n"
        "\n"
        "def formula_scan(sheet=None):\n"
        "    import openpyxl\n"
        "    wb = openpyxl.load_workbook(SOURCE, read_only=True)\n"
        "    try:\n"
        "        targets = [sheet] if sheet else list(SHEET_INFO)\n"
        "        by_sheet = {}\n"
        "        samples = []\n"
        "        for s in targets:\n"
        "            count = 0\n"
        "            for row in wb[s].iter_rows():\n"
        "                for cell in row:\n"
        "                    v = cell.value\n"
        "                    if isinstance(v, str) and v.startswith(\"=\"):\n"
        "                        count += 1\n"
        "                        if len(samples) < 5:\n"
        "                            samples.append(v)\n"
        "            by_sheet[s] = count\n"
        "    finally:\n"
        "        wb.close()\n"
        "    return {\"sheet\": sheet or \"__all__\",\n"
        "            \"formulas\": sum(by_sheet.values()),\n"
        "            \"samples\": samples, \"by_sheet\": by_sheet}\n")


def _log_bridge_extra(info):
    """Log-source data layer, appended to the generated bridge.py: reads the
    live log (bounded, newest first) at ask time via neuralosd.logsources."""
    cap = info.get("cap") or 10000
    kind = info.get("kind")
    # repr(), not json.dumps(): these constants are PYTHON literals — json
    # booleans ("false") are a NameError in the generated bridge.
    header = ("\n\n"
              "LOG_CAP = " + repr(int(cap)) + "\n"
              "LOG_INTEGRITY = " + repr(
                  {"parse_errors": info.get("parse_errors", 0),
                   "truncated": bool(info.get("truncated"))}) + "\n")
    recent = (
        "\n\n"
        "def recent_events(minutes):\n"
        "    from neuralosd.logsources import within_window\n"
        "    rows = [r for r in _log_rows()\n"
        "            if within_window(r.get(\"ts\"), minutes)]\n"
        "    return {\"minutes\": minutes, \"count\": len(rows),\n"
        "            \"rows\": rows[:100]}\n")
    if kind == "journald":
        return (header
                + "LOG_UNIT = " + repr(info.get("unit") or "") + "\n"
                + "\n\n"
                + "def _log_rows():\n"
                + "    from neuralosd.logsources import journal_rows\n"
                + "    return journal_rows(cap=LOG_CAP,\n"
                + "                        unit=LOG_UNIT or None)\n"
                + recent)
    if kind == "wevtutil":
        return (header
                + "LOG_CHANNEL = " + repr(info.get("channel") or "")
                + "\n\n\n"
                + "def _log_rows():\n"
                + "    from neuralosd.logsources import wevt_rows\n"
                + "    return wevt_rows(LOG_CHANNEL, cap=LOG_CAP)\n")
    # syslog: static text file — the SOURCE is the log path
    return (header
            + "\n\n"
            + "def _log_rows():\n"
            + "    from neuralosd.logsources import parse_syslog_file\n"
            + "    parsed = parse_syslog_file("
            + repr(info.get("path") or "") + ", cap=LOG_CAP)\n"
            + "    return parsed[\"rows\"]\n"
            + recent)




def _write_probes(out, name, info, extras=None, join_on=None):
    cols = info.get("columns", [])
    lines = [f'"""@{name} instance — generated probes."""',
             "from neuralosd import (probe, iso8601, freshness_from_days,",
             "                      require_fresh_day, assert_day_is_today)",
             "import bridge",
             ""]
    tables = info.get("tables") or {}
    if tables:
        # The menu documents the whole schema, not just the primary table.
        lines.append("# Source tables: " + ", ".join(
            f"{t} ({v['rows']} rows)" for t, v in tables.items()))
        lines.append(f"TABLES = {sorted(tables)!r}")
        lines.append("")

    lines += [
        '@probe(description="Count rows in the data source",',
        '       triggers=["how many rows", "count", "row count", "size",',
        '                 "how many records", "dataset size"])',
        "def row_count():",
        "    return bridge.count()",
        "",
        '@probe(description="Show a sample of rows",',
        '       triggers=["show rows", "list rows", "sample", "example rows",',
        '                 "preview the data", "first rows"])',
        "def list_rows():",
        "    return bridge.sample(20)",
        "",
    ]
    probe_names = ["row_count", "list_rows"]

    # categorical columns (few distinct values) -> a distinct-values probe
    for col in cols:
        if col.get("type") not in ("str", "bool"):
            continue
        card = col.get("card")
        if card is None or not (2 <= card <= 100):
            continue
        cname = col["name"]
        low = cname.lower()
        safe = _safe(cname)
        lines += [
            f'@probe(description="List the distinct values of {cname}",',
            f'       triggers=["{low} values", "distinct {low}", "what {low}",',
            f'                 "list {low}", "which {low}", "{low} list"])',
            f"def distinct_{safe}():",
            f'    return bridge.distinct("{cname}")',
            "",
        ]
        probe_names.append(f"distinct_{safe}")

    # numeric columns -> total + average (skip ids, codes, years)
    skip = ("row id", "postal", "id", "code", "zip", "year", "date")
    for col in cols:
        if col.get("type") not in ("int", "float"):
            continue
        cname = col["name"]
        if any(s in cname.lower() for s in skip):
            continue
        low = cname.lower()
        safe = _safe(cname)
        lines += [
            f'@probe(description="Total (sum) of {cname}",',
            f'       triggers=["total {low}", "sum of {low}", "sum {low}",',
            f'                 "{low} total", "overall {low}"])',
            f"def total_{safe}():",
            f'    return bridge.total("{cname}")',
            "",
            f'@probe(description="Average of {cname}",',
            f'       triggers=["average {low}", "mean {low}", "avg {low}"])',
            f"def average_{safe}():",
            f'    return bridge.average("{cname}")',
            "",
        ]
        probe_names += [f"total_{safe}", f"average_{safe}"]

    # group-by: one probe, caged args, so both the router and the model can
    # fill "by <dimension>" and pick a measure.
    dims, measures = [], []
    for c in cols:
        dims = c.get("dimensions") or dims
        measures = c.get("measures") or measures
        if dims and measures:
            break
    if dims and measures:
        date_col = next((c.get("date_column") for c in cols
                         if c.get("date_column")), None)
        # "by" and "per" are PREPOSITIONS, not questions: a one-word trigger
        # that any question containing "by" can hit is a false-positive magnet
        # and it out-scores the probe that actually answers the question.
        # (Found by scripts/fp_fn_sweep.py: the generated menu routed
        # "status list" to breakdown because "by"/"per" diluted it.)
        triggers = ["breakdown", "break down", "broken down", "breakdown by",
                    "split by", "group by", "trend", "over time"]
        for d in dims:
            triggers += [f"by {d}", f"per {d}", f"{d} breakdown",
                         f"breakdown by {d}"]
            # "year over year" is a real phrase. "region over region" is not,
            # and a trigger that can never match a real question just dilutes
            # the menu. Inlined rather than referencing the bridge template's
            # own _DATE_PARTS, which lives in the GENERATED file's namespace.
            if d in ("year", "quarter", "month"):
                triggers.append(f"{d} over {d}")
        if date_col:
            triggers += ["year over year", "over the years", "by date"]
        if date_col:
            lines += [
                "# For a rolling 'today' probe built on this date column, use",
                "# require_fresh_day(days, tz=..., max_age_s=86400) and return",
                "# '_freshness' with the result; see examples/probes/",
                "# availability_today.py. Emit timestamps with iso8601(dt).",
                "",
            ]
        lines += [
            '@probe(description="Break a measure down by a dimension '
            '(group by, e.g. sales by year or revenue by region)",',
            '       triggers=' + repr(sorted(set(triggers))) + ',',
            '       args={"dimension": {"type": "enum", "values": '
            + repr(dims) + '},',
            '             "measure": {"type": "enum", "values": '
            + repr(measures) + ', "required": False,',
            '                         "default": ' + repr(measures[0]) + '}})',
            "def breakdown(dimension, measure):",
            "    return bridge.breakdown(dimension, measure)",
            "",
        ]
        probe_names.append("breakdown")

    #     # deep-Excel probes: sheets, named ranges, formula scan (v2.2.0)
    if info.get("kind") == "xlsx" and info.get("sheets"):
        sheet_names = list(info["sheets"])
        lines += [
            '@probe(description="List the workbook sheets with row, column '
            'and formula counts",',
            '       triggers=["list sheets", "sheets", "sheet names",',
            '                 "what sheets", "tabs", "which sheets"])',
            "def sheets():",
            "    return bridge.sheet_names()",
            "",
        ]
        probe_names.append("sheets")
        if info.get("named_ranges"):
            nr = ", ".join(sorted(info["named_ranges"]))
            lines += [
                '@probe(description="List the workbook named ranges '
                f'({nr}) with a value preview",',
                '       triggers=["named ranges", "named range",',
                '                 "defined names", "range names",',
                '                 "list named ranges", "named ranges list"])',
                "def named_ranges():",
                "    return bridge.named_ranges()",
                "",
            ]
            probe_names.append("named_ranges")
        ftrig = ["formula scan", "formulas", "scan formulas",
                 "find formulas", "formula audit", "formulas in"]
        ftrig += [f"formulas in {s.lower()}" for s in sheet_names]
        ftrig += [f"{s.lower()} formulas" for s in sheet_names]
        lines += [
            '@probe(description="Scan a sheet for formulas (count + samples)",',
            "       triggers=" + repr(sorted(set(ftrig))) + ",",
            '       args={"sheet": {"type": "enum", "values": '
            + repr(sheet_names) + ', "required": False}})',
            # Optional in the menu MUST be optional in Python: the router no
            # longer injects the first enum value when the question omits it,
            # so a bare `sheet` raised TypeError and the answer lost its body.
            "def formula_scan(sheet=None):",
            "    return bridge.formula_scan(sheet)",
            "",
        ]
        probe_names.append("formula_scan")

    # v2.4.0 multi-source probes: caged per-source counts + the join
    if extras:
        src_names = [e["_name"] for e in extras]
        lines += [
            '@probe(description="Count rows in one of the extra sources",',
            '       triggers=["rows in", "count in", "how many rows in",',
            '                 "row count in"],',
            '       args={"source": {"type": "enum", "values": '
            + repr(src_names) + '}})',
            "def count_in(source):",
            "    return bridge.count_in(source)",
            "",
        ]
        probe_names.append("count_in")
        if join_on:
            lines += [
                '@probe(description="Rows joined across the sources on the '
                'configured key",',
                '       triggers=["joined count", "joined rows",',
                '                 "join count", "joined"])',
                "def joined_count():",
                "    return bridge.joined_rows()",
                "",
            ]
            probe_names.append("joined_count")

    # v2.4.0 browser: the page's roles become a caged enum
    if info.get("kind") == "browser":
        roles = sorted(set(info.get("roles") or []))
        lines += [
            '@probe(description="Snapshot nodes with one role",',
            '       triggers=["nodes with role", "role nodes",',
            '                 "elements of role", "nodes by role"],',
            '       args={"role": {"type": "enum", "values": '
            + repr(roles) + '}})',
            "def nodes_by_role(role):",
            "    return bridge.nodes_by_role(role)",
            "",
        ]
        probe_names.append("nodes_by_role")

    # v2.4.0 streaming window: caged recent-events probe for log instances
    if info.get("kind") in ("journald", "syslog"):
        lines += [
            '@probe(description="Events within the last N minutes",',
            '       triggers=["recent events", "events in the last",',
            '                 "last hour of events", "events last hour"],',
            '       args={"minutes": {"type": "integer", "min": 1,',
            '                         "max": 1440, "default": 60,',
            '                         "required": False}})',
            "def recent_events(minutes):",
            "    return bridge.recent_events(minutes)",
            "",
        ]
        probe_names.append("recent_events")

    # v2.9.0 Plasma security probes
    if info.get("kind") == "plasma":
        sec = [
            "@probe(description=\"Critical and high severity events\",\n"
            "       triggers=[\"critical alerts\", \"high severity\",\n"
            "                 \"critical events\", \"severity high\",\n"
            "                 \"critical\", \"high\"])\n"
            "def critical_alerts():\n"
            "    rows = [r for r in bridge._plasma_rows()\n"
            "            if str(r.get(\"severity\", \"\")).lower() in "
            "(\"critical\", \"high\")]\n"
            "    return {\"count\": len(rows), \"rows\": rows[:25],\n"
            "            \"_tool\": \"critical_alerts\"}\n",
            "@probe(description=\"Failed logon events (4625)\",\n"
            "       triggers=[\"failed logons\", \"failed logins\",\n"
            "                 \"logon failures\", \"4625\", \"bad logons\"])\n"
            "def failed_logons():\n"
            "    rows = []\n"
            "    for r in bridge._plasma_rows():\n"
            "        text = (str(r.get(\"event_type\", \"\")) + \" \" +\n"
            "                str(r.get(\"message\", \"\"))).lower()\n"
            "        if ((\"logon\" in text or \"login\" in text) and\n"
            "                (\"fail\" in text or \"4625\" in text)):\n"
            "            rows.append(r)\n"
            "    by_account = {}\n"
            "    for r in rows:\n"
            "        acct = r.get(\"account\", \"?\")\n"
            "        by_account[acct] = by_account.get(acct, 0) + 1\n"
            "    return {\"count\": len(rows), \"by_account\": by_account,\n"
            "            \"rows\": rows[:25], \"_tool\": \"failed_logons\"}\n",
            "@probe(description=\"New or modified scheduled tasks\",\n"
            "       triggers=[\"new scheduled tasks\", \"scheduled tasks\",\n"
            "                 \"schtasks\", \"persistence\", \"new tasks\"])\n"
            "def new_scheduled_tasks():\n"
            "    rows = [r for r in bridge._plasma_rows()\n"
            "            if \"schtask\" in str(r.get(\"event_type\", "
            "\"\")).lower()]\n"
            "    return {\"count\": len(rows), \"rows\": rows[:25],\n"
            "            \"_tool\": \"new_scheduled_tasks\"}\n",
            "@probe(description=\"Event counts grouped by event_type\",\n"
            "       triggers=[\"events by type\", \"event types\",\n"
            "                 \"events by event_type\", \"count by type\"])\n"
            "def events_by_type():\n"
            "    counts = {}\n"
            "    for r in bridge._plasma_rows():\n"
            "        et = r.get(\"event_type\", \"?\")\n"
            "        counts[et] = counts.get(et, 0) + 1\n"
            "    rows = [{\"event_type\": k, \"count\": v}\n"
            "            for k, v in sorted(counts.items(), "
            "key=lambda x: -x[1])]\n"
            "    return {\"rows\": rows, \"count\": len(rows),\n"
            "            \"_tool\": \"events_by_type\"}\n",
            "@probe(description=\"Event counts grouped by host\",\n"
            "       triggers=[\"events by host\", \"events per host\",\n"
            "                 \"count by host\", \"events by machine\"])\n"
            "def events_by_host():\n"
            "    counts = {}\n"
            "    for r in bridge._plasma_rows():\n"
            "        h = r.get(\"host\", \"?\")\n"
            "        counts[h] = counts.get(h, 0) + 1\n"
            "    rows = [{\"host\": k, \"count\": v}\n"
            "            for k, v in sorted(counts.items(), "
            "key=lambda x: -x[1])]\n"
            "    return {\"rows\": rows, \"count\": len(rows),\n"
            "            \"_tool\": \"events_by_host\"}\n",
            "@probe(description=\"Event counts grouped by severity\",\n"
            "       triggers=[\"events by severity\", \"severity breakdown\",\n"
            "                 \"alerts by severity\", \"count by severity\"])\n"
            "def events_by_severity():\n"
            "    counts = {}\n"
            "    for r in bridge._plasma_rows():\n"
            "        s = str(r.get(\"severity\") or \"unknown\").lower()\n"
            "        counts[s] = counts.get(s, 0) + 1\n"
            "    return {\"by_severity\": counts,\n"
            "            \"_tool\": \"events_by_severity\"}\n",
            "@probe(description=\"Event counts grouped by account\",\n"
            "       triggers=[\"events by account\", \"top accounts\",\n"
            "                 \"events per user\", \"events by user\"])\n"
            "def top_accounts():\n"
            "    counts = {}\n"
            "    for r in bridge._plasma_rows():\n"
            "        a = r.get(\"account\", \"?\")\n"
            "        counts[a] = counts.get(a, 0) + 1\n"
            "    rows = [{\"account\": k, \"count\": v}\n"
            "            for k, v in sorted(counts.items(), "
            "key=lambda x: -x[1])]\n"
            "    return {\"rows\": rows, \"count\": len(rows),\n"
            "            \"_tool\": \"top_accounts\"}\n",
            "@probe(description=\"Network connection and DNS events\",\n"
            "       triggers=[\"network events\", \"network connections\",\n"
            "                 \"connections\", \"dns events\"])\n"
            "def network_events():\n"
            "    rows = []\n"
            "    for r in bridge._plasma_rows():\n"
            "        et = str(r.get(\"event_type\", \"\")).lower()\n"
            "        if any(k in et for k in\n"
            "               (\"net\", \"connect\", \"dns\", \"socket\")):\n"
            "            rows.append(r)\n"
            "    return {\"count\": len(rows), \"rows\": rows[:25],\n"
            "            \"_tool\": \"network_events\"}\n",
        ]
        lines += sec
        probe_names += ["critical_alerts", "failed_logons",
                        "new_scheduled_tasks", "events_by_type",
                        "events_by_host", "events_by_severity",
                        "top_accounts", "network_events"]

    # mitmproxy HAR capture: request-level questions the generic column
    # probes cannot express ("failed requests" is a predicate, not a value).
    if info.get("kind") == "har":
        lines += [
            "@probe(description=\"Count HTTP requests in the capture\",\n"
            "       triggers=[\"how many requests\", \"request count\",\n"
            "                 \"number of requests\", \"request total\"])\n"
            "def request_count():\n"
            "    return bridge.count()\n",
            "@probe(description=\"Requests by HTTP status\",\n"
            "       triggers=[\"requests by status\", \"status breakdown\",\n"
            "                 \"status codes\", \"http status\"])\n"
            "def requests_by_status():\n"
            "    return bridge.har_by(\"status\")\n",
            "@probe(description=\"Failed requests (4xx/5xx or transport error)\",\n"
            "       triggers=[\"failed requests\", \"request errors\",\n"
            "                 \"4xx responses\", \"5xx responses\"])\n"
            "def failed_requests():\n"
            "    return bridge.har_errors()\n",
            "@probe(description=\"Slowest requests in the capture\",\n"
            "       triggers=[\"slowest requests\", \"slow requests\",\n"
            "                 \"highest latency\"])\n"
            "def slowest_requests():\n"
            "    return bridge.har_slow(10)\n",
            "@probe(description=\"Requests by host\",\n"
            "       triggers=[\"requests by host\", \"top hosts\",\n"
            "                 \"which hosts\"])\n"
            "def requests_by_host():\n"
            "    return bridge.har_by(\"host\")\n",
        ]
        probe_names += ["request_count", "requests_by_status",
                        "failed_requests", "slowest_requests",
                        "requests_by_host"]

    # rea evidence bundle: the chosen section's count and listing.
    if info.get("kind") == "rea":
        lines += [
            "@probe(description=\"Count entries in the selected evidence section\",\n"
            "       triggers=[\"how many findings\", \"how many entries\",\n"
            "                 \"finding count\", \"entry count\"])\n"
            "def entry_count():\n"
            "    return bridge.count()\n",
            "@probe(description=\"List the entries in the selected section\",\n"
            "       triggers=[\"list findings\", \"show findings\",\n"
            "                 \"list entries\", \"show entries\"])\n"
            "def list_entries():\n"
            "    return bridge.sample(20)\n",
        ]
        probe_names += ["entry_count", "list_entries"]

    lines.append("PROBES = [" + ", ".join(probe_names) + "]")
    lines.append("")

    with open(os.path.join(out, "probes.py"), "w", encoding="utf-8") as f:
        f.write("\n".join(lines))


def _write_readme(out, name, src, info):
    readme = f"""# {name}

Scaffolded neuralOS instance from `{src}`.

Kind: **{info.get('kind')}**  ·  rows: **{info.get('rows')}**
Columns: {', '.join(c['name'] for c in info.get('columns', [])) or '(none detected)'}

## Files

| File | Purpose |
|---|---|
| `instance.json` | Standard manifest (`neuralosd.instance/1`) |
| `probes.py` | `@probe` declarations (edit the triggers and add your own) |
| `bridge.py` | Pure-python data layer the probes call |
| `golden.json` | Positive question bank |
| `traps.json` | Refusal question bank |
| `README.md` | This file |

Instances created without `--out` live under `~/neuralos-instances/`.

## Use it

```bash
neuralosd ask --instance-dir . "how many rows"
neuralosd ask --instance-dir . "list the <column> values"
neuralosd lint probes.py
neuralosd serve --instance-dir . --port 8877
```

## Next steps

1. Tighten the `triggers=[...]` in `probes.py` to the phrasings your users use.
2. Add domain probes (joins, aggregates) as new `@probe` functions.
3. Add a `golden.json` and run `neuralosd golden --dir .` in CI.
"""
    with open(os.path.join(out, "README.md"), "w", encoding="utf-8") as f:
        f.write(readme)


def _is_int(v):
    try:
        int(v)
        return True
    except (ValueError, TypeError):
        return False


def _is_float(v):
    try:
        float(v)
        return True
    except (ValueError, TypeError):
        return False