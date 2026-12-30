"""Result-shape fingerprints — a probe's answer structure, observed and frozen.

The framework had no result contract at all: a probe declared its INPUT (the
menu's `parameters`, caged and enforced) and returned whatever its data layer
produced. Nothing noticed when a digest quietly changed — `{"count": 5}`
becoming `{"total": 5}`, a `by_month` series disappearing, a row table
turning into a single object. A value oracle in `golden.json` catches a wrong
NUMBER, but a structurally different answer that keeps a plausible value
passed.

The fix is deliberately NOT a hand-written `returns=` schema. A second
contract over the callable's output is one a human must keep in sync with the
digest — the same drift class as menu args vs signature, except larger: digests
gain fields as an instance matures, and a hand-written schema either rots or
loosens to `object`, which says nothing. Instead this module OBSERVES the
answer once and freezes its structure:

    neuralosd shapes <instance_dir> --record   # observe + freeze
    neuralosd shapes <instance_dir>            # diff against the freeze

A fingerprint records types and keys, never values: JSON-able, small, no PII,
no row counts (a count that moves is data, not structure). `diff_shapes`
reports a REMOVED key or a changed type as drift (the probe broke its promise)
and an ADDED key as a note (the probe grew — not a failure). Golden/self-test
runs compare every answer against `shapes.json` when it exists, so a broken
shape is reported as a broken PROBE rather than discovered by a client.

The same fingerprint becomes the `results` schema in the per-instance OpenAPI,
so an embedded client can generate types from what the probe actually returns.
"""
import json
import os
import re

FINGERPRINT_VERSION = 1
ENVELOPE_FIELDS = ("data_as_of", "freshness", "verification.freshness_gate",
                   "summary", "headline", "ts_utc", "checked_utc",
                   "checked_at", "cached_at", "age_s", "timeout", "warnings",
                   "suggestions", "audit")
_RESERVED_KEYS = ("_freshness", "_summary")
_TS_CANDIDATE_RE = re.compile(
    r"(?<![0-9-])\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}"
    r"(?::\d{2}(?:\.\d+)?)?")
_OFFSET_AFTER_RE = re.compile(r"^\s*(?:Z|[+-]\d{2}:?\d{2})(?:\b|$)")


def _has_naive_timestamp(text: str) -> bool:
    for match in _TS_CANDIDATE_RE.finditer(text):
        if not _OFFSET_AFTER_RE.match(text[match.end():]):
            return True
    return False
SHAPES_FILE = "shapes.json"
_MAX_DEPTH = 4
_MERGE_ROWS = 50

_SCALARS = {bool: "boolean", int: "integer", float: "number", str: "string",
            type(None): "null"}


def client_view(name: str, out):
    """The answer a client receives for one probe's return value.

    A dict result is a single row, so it is wrapped in a one-row list and
    tagged with `_tool` — the same envelope the router returns
    (router.py:1882, api.py:808, sidecar.py:157). A list is already a result
    list and passes through. Anything else is not a result list and passes
    through unchanged (the caller decides what that means).

    Shape freezes and shape diffs MUST both go through this function: a
    fingerprint of the raw return value describes something no client ever
    sees, and compares as drift against a freeze recorded the client's way.
    That was the eval false positive of 3.11.6–3.11.8: a dict probe froze as
    an ARRAY of one tagged row, but eval fingerprinted the bare OBJECT.
    """
    if isinstance(out, dict):
        cleaned = {k: v for k, v in out.items() if k not in _RESERVED_KEYS}
        return [{**cleaned, "_tool": name}]
    if isinstance(out, list):
        return [(dict((k, v) for k, v in row.items()
                      if k not in _RESERVED_KEYS))
                if isinstance(row, dict) else row for row in out]
    return out


def find_naive_timestamps(value, path: str = "results",
                           depth: int = 0, max_hits: int = 50):
    """Paths of string values containing naive datetimes (no offset/Z).

    A bare `YYYY-MM-DD HH:MM:SS` has no defined instant; the core lint/shape
    check flags it so APIs can render or reject it before consumers guess.
    """
    hits = []
    if depth > 8 or len(hits) >= max_hits:
        return hits
    if isinstance(value, dict):
        for key, item in value.items():
            if len(hits) >= max_hits:
                break
            hits.extend(find_naive_timestamps(
                item, f"{path}.{key}", depth + 1, max_hits - len(hits)))
    elif isinstance(value, list):
        for idx, item in enumerate(value[:500]):
            if len(hits) >= max_hits:
                break
            hits.extend(find_naive_timestamps(
                item, f"{path}[{idx}]", depth + 1, max_hits - len(hits)))
    elif isinstance(value, str):
        if _has_naive_timestamp(value):
            hits.append(path)
    return hits


def normalize_result(name: str, out, pii_mask: bool = True):
    """The result a client sees, normalized the same way ask() does.

    `jsonable` converts Decimal/date/bytes; masking replaces PII values with
    strings. Fingerprints must be taken AFTER both, or a frozen shape says
    "integer" while the client receives "string" and reports false drift.
    """
    from .router import jsonable, mask_pii
    view = client_view(name, out)
    if pii_mask:
        view = mask_pii(view)
    return jsonable(view)


def fingerprint(value, depth: int = 0):
    """The structure of a result: types and keys, never values.

    Booleans are checked before integers (bool is an int subclass). Arrays
    merge the keys of up to 50 object rows so a key present in SOME rows is
    recorded (and marked optional), not just the first row's. Depth is capped:
    a digest nested four levels deep is a JSON blob, not a shape anyone can
    reason about, and recursing further buys nothing but cost.
    """
    if depth > _MAX_DEPTH:
        return {"type": "any"}
    if isinstance(value, list):
        rows = [fingerprint(item, depth + 1) for item in value[:_MERGE_ROWS]]
        if not rows:
            return {"type": "array", "items": {"type": "any"}}
        kinds = {row["type"] for row in rows}
        if kinds == {"object"}:
            merged, seen = {}, {}
            for row in rows:
                for key, fp in row["keys"].items():
                    merged.setdefault(key, fp)
                    seen.setdefault(key, 0)
                    seen[key] += 1
            optional = sorted(k for k, n in seen.items() if n < len(rows))
            items = {"type": "object", "keys": merged}
            if optional:
                items["optional"] = optional
            return {"type": "array", "items": items}
        if len(kinds) == 1:
            return {"type": "array", "items": rows[0]}
        return {"type": "array", "items": {"type": "any"}}
    if isinstance(value, dict):
        return {"type": "object",
                "keys": {str(k): fingerprint(v, depth + 1)
                         for k, v in value.items()}}
    return {"type": _SCALARS.get(type(value), "any")}


def diff_shapes(expected, actual, path="results"):
    """(drift, notes) between a frozen shape and a live answer.

    drift: a key REMOVED or a type CHANGED — the answer is no longer the shape
    the instance froze, so a client relying on it is broken.
    notes: a key ADDED — the probe grew. Reported, never failed: an additive
    change is how an instance matures, and refusing it would freeze the menu.
    """
    drift, notes = [], []
    et, at = expected.get("type"), actual.get("type")
    # `any` is the fingerprint's "shape not visible" (empty list, depth cap
    # or an unrepresentable Python type). It is a wildcard, never an exact
    # claim — comparing it literally caused false drift ("any -> object").
    if et == "any" or at == "any":
        return drift, notes
    if et != at:
        drift.append(f"{path}: type {et} -> {at}")
        return drift, notes
    if et == "object":
        ek, ak = expected.get("keys") or {}, actual.get("keys") or {}
        optional = set(expected.get("optional") or [])
        for key in ek:
            if key not in ak:
                if key in optional:
                    continue
                drift.append(f"{path}.{key}: missing (was "
                             f"{ek[key].get('type')})")
            else:
                d, n = diff_shapes(ek[key], ak[key], f"{path}.{key}")
                drift.extend(d)
                notes.extend(n)
        for key in ak:
            if key not in ek:
                notes.append(f"{path}.{key}: added "
                             f"({ak[key].get('type')})")
    elif et == "array":
        d, n = diff_shapes(expected.get("items") or {"type": "any"},
                           actual.get("items") or {"type": "any"},
                           f"{path}[0]")
        drift.extend(d)
        notes.extend(n)
    return drift, notes


def load_shapes(instance_dir) -> dict:
    """The frozen fingerprints, or {} when none were recorded.

    A missing file is not an error — shapes are opt-in — but an UNREADABLE
    file is a broken freeze, and an instance that cannot say what it promised
    must not pretend it promised nothing.
    """
    path = os.path.join(instance_dir, SHAPES_FILE)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            blob = json.load(fh)
    except (OSError, json.JSONDecodeError) as e:
        raise SystemExit(f"error: {path} exists but cannot be read as shape "
                         f"fingerprints ({e}) — fix or remove it")
    shapes = blob.get("shapes") if isinstance(blob, dict) else None
    return shapes if isinstance(shapes, dict) else {}


def save_shapes(instance_dir, shapes: dict) -> str:
    """Write the freeze atomically (tmp + os.replace), values never included."""
    path = os.path.join(instance_dir, SHAPES_FILE)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"version": FINGERPRINT_VERSION, "shapes": shapes},
                  fh, indent=2, ensure_ascii=False, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)
    return path


def to_json_schema(fp) -> dict:
    """A fingerprint as a (loose) JSON Schema for the OpenAPI response.

    Fingerprints are observations, not declarations: an object's keys are all
    optional (a row may omit one), and `any` is the empty schema. This is
    enough for a codegen client to know "an object with these keys" without
    claiming more than was seen.
    """
    kind = fp.get("type")
    if kind in ("integer", "number", "string", "boolean"):
        return {"type": kind}
    if kind == "null":
        return {"type": "null"}
    if kind == "array":
        return {"type": "array", "items": to_json_schema(fp.get("items") or {})}
    if kind == "object":
        return {"type": "object",
                "properties": {k: to_json_schema(v)
                               for k, v in (fp.get("keys") or {}).items()}}
    return {}
