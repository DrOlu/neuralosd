"""`neuralosd spec` — validate and export the neuralOS Probe Format (nsp/1).

Three subcommands, one contract:

    neuralosd spec validate ./instance     # declaration checks, CI gate
    neuralosd spec export   ./instance     # canonical nsp/1 JSON
    neuralosd spec schema   [--out FILE]   # machine-readable JSON Schema

The validator is deliberately independent of the data layer: a directory
with a ``needle_menu.json`` is read as declarations without importing its
bridge, so a broken database driver cannot masquerade as a broken spec.
A ``probes.py``-only instance is loaded to recover its decorator metadata.
"""
from __future__ import annotations

import json
import os
import sys

from .. import __version__
from ..probe_format import (PROBE_FORMAT, describe_probe, dumps, has_errors,
                            instance_descriptor, instance_schema,
                            validate_instance, validate_menu,
                            validation_report)


def _read_json(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _menu_entries(blob, path):
    from ..menu_adapter import _extract_menu
    return _extract_menu(blob, path)


def _source(path, load=False):
    """Return (kind, probes, name) where kind is 'instance' or 'menu'.

    ``probes`` is a list of authored entries or canonical descriptors.

    With ``load=True`` a directory is imported so a generated menu cannot hide
    decorator-only governance (pii, gates, risk fields). The menu stays the
    default for validation: it needs no data layer, so a broken driver cannot
    look like a broken declaration. If loading fails during export, the caller
    falls back to the menu rather than losing the export entirely.
    """
    if os.path.isdir(path):
        name = os.path.basename(os.path.abspath(path.rstrip(os.sep)))
        menu_path = os.path.join(path, "needle_menu.json")
        if os.path.isfile(menu_path) and not load:
            return "menu", _menu_entries(_read_json(menu_path), menu_path), name
        # Load the Python declarations: the only way to recover @probe
        # metadata that a generated menu does not carry.
        from ._common import load_instance
        try:
            inst = load_instance(path)
        except SystemExit as exc:
            if os.path.isfile(menu_path):
                print(f"warning: cannot load {path} ({exc}); exporting the "
                      "menu declaration instead", file=sys.stderr)
                return "menu", _menu_entries(_read_json(menu_path),
                                             menu_path), name
            raise SystemExit(f"error: cannot load instance {path}: {exc}")
        metas = [getattr(p, "_probe", None) for p in inst.probes]
        return "menu", [describe_probe(m) for m in metas if m is not None], \
            inst.name
    if not os.path.isfile(path):
        raise SystemExit(f"error: no such file or directory: {path}")
    if not path.endswith(".json"):
        raise SystemExit("error: expected an instance directory or a "
                         "needle_menu.json file")
    blob = _read_json(path)
    if isinstance(blob, dict) and "probe_format" in blob:
        return "instance", list(blob.get("probes") or []), \
            blob.get("name") or os.path.splitext(os.path.basename(path))[0]
    name = os.path.splitext(os.path.basename(path))[0]
    return "menu", _menu_entries(blob, path), name


def _issues_for(kind, probes):
    if kind == "instance":
        return validate_instance({"probe_format": PROBE_FORMAT,
                                  "probes": probes})
    return validate_menu(probes)


def _print_issues(report, stream=None):
    stream = stream or sys.stderr
    for issue in report["issues"]:
        where = issue.get("probe") or "instance"
        if issue.get("arg"):
            where += "." + issue["arg"]
        print(f"{issue['level']} [{issue['code']}] {where}: "
              f"{issue['message']}", file=stream)


def _validate(a):
    kind, probes, name = _source(a.path)
    if kind == "instance":
        # Validate the document AS WRITTEN: probe_format, instance fields and
        # instance_digest are part of the contract, not just the probes array.
        issues = validate_instance(_read_json(a.path))
    else:
        issues = _issues_for(kind, probes)
    report = validation_report(issues, len(probes))
    report["kind"] = kind
    report["name"] = name
    if getattr(a, "json", False):
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(f"{PROBE_FORMAT}: {len(probes)} probe(s) from {name!r}")
        _print_issues(report)
        if report["ok"]:
            print(f"valid — {len(report['warnings'])} warning(s), "
                  "0 error(s)")
        else:
            print(f"INVALID — {len(report['errors'])} error(s), "
                  f"{len(report['warnings'])} warning(s)")
    failed = has_errors(issues) or (
        getattr(a, "strict", False) and bool(report["warnings"]))
    return 1 if failed else 0


def _export(a):
    kind, probes, name = _source(a.path, load=True)
    if a.name:
        name = a.name
    doc = instance_descriptor(probes, name=name,
                              generator=f"neuralosd/{__version__}")
    issues = validate_instance(doc)
    if has_errors(issues):
        report = validation_report(issues, len(doc["probes"]))
        _print_issues(report)
        print("error: refusing to export an invalid probe spec",
              file=sys.stderr)
        return 1
    for issue in issues:
        where = issue.get("probe") or "instance"
        print(f"warning [{issue['code']}] {where}: {issue['message']}",
              file=sys.stderr)
    text = dumps(doc)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as fh:
            fh.write(text)
        print(f"wrote {a.out} ({len(doc['probes'])} probes, "
              f"{PROBE_FORMAT})", file=sys.stderr)
    else:
        sys.stdout.write(text)
    return 0


def _schema(a):
    text = dumps(instance_schema())
    if a.out:
        with open(a.out, "w", encoding="utf-8") as fh:
            fh.write(text)
        print(f"wrote {a.out} (JSON Schema, {PROBE_FORMAT})",
              file=sys.stderr)
    else:
        sys.stdout.write(text)
    return 0


def run(a):
    action = getattr(a, "spec_cmd", None)
    if action == "validate":
        return _validate(a)
    if action == "export":
        return _export(a)
    if action == "schema":
        return _schema(a)
    raise SystemExit("error: spec needs one of: validate, export, schema")
