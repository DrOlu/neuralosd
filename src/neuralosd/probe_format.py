"""neuralOS Probe Format (nsp/1) — canonical declarations, export, validation.

A probe is the unit of capability in neuralOSd: a named, trigger-routed,
argument-caged function over a data source. This module defines the *portable*
form of that declaration so instances can be reviewed, diffed, signed and
validated by tools that never import the data layer.

The format is deliberately a superset of the classic ``needle_menu.json``
entry: every existing menu validates as nsp/1, and the governance fields
(``pii``, ``conf_gate``, ``min_coverage``, ``write``, risk and rate controls)
become first-class rather than runtime-only metadata.

Two forms exist on purpose:

* **authored form** — ``needle_menu.json`` entries and ``@probe(...)`` calls;
* **canonical form** — the JSON emitted by ``neuralosd spec export``.

The canonical form uses the menu/OpenAPI spelling of arguments
(``parameters.properties`` with standard JSON Schema types and ``enum``),
*not* the router's internal aliases (``args`` + ``values`` + ``type: enum``).
The adapter performs that lift at load time; standardising on the wire shape
keeps one document consumable by OpenAPI, MCP, code generators and humans.
"""
from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, Iterable, List, Optional

PROBE_FORMAT = "nsp/1"
SCHEMA_URL = "https://drolu.github.io/neuralOS/probe-format/probe.schema.json"

# The engine's routing vocabulary maps onto JSON Schema types in the wire
# form. These are the only authored types the format accepts.
ARG_TYPES = ("enum", "pattern", "integer", "number", "string", "boolean")

_TOP_KEYS = {
    "name", "description", "triggers", "parameters", "pii", "conf_gate",
    "min_coverage", "tier", "confirm", "write", "undo", "preflight",
    "verify", "risk_class", "amount_arg", "max_amount", "daily_amount",
    "require_ticket", "target_rate", "target_burst", "digest",
}
_PARAM_KEYS = {"type", "properties", "required"}
_ARG_KEYS = {"type", "enum", "values", "pattern", "minimum", "maximum",
             "min", "max", "minLength", "maxLength", "default", "description",
             "required"}
_INSTANCE_KEYS = {
    "$schema", "probe_format", "name", "description", "generator",
    "probe_count", "instance_digest", "probes",
}
_GOVERNANCE_ON_WRITE = ("undo", "preflight", "verify", "risk_class",
                        "amount_arg", "max_amount", "daily_amount",
                        "require_ticket", "target_rate", "target_burst")

_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_AMOUNT_RE = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.[0-9]{1,6})?$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")


# ── small helpers ─────────────────────────────────────────────────────────

def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _is_scalar(value: Any) -> bool:
    return isinstance(value, (str, int, float, bool)) and value is not None


def _issue(level: str, code: str, message: str, probe: Optional[str] = None,
           arg: Optional[str] = None) -> Dict[str, Any]:
    out = {"level": level, "code": code, "message": message}
    if probe is not None:
        out["probe"] = probe
    if arg is not None:
        out["arg"] = arg
    return out


def _err(code, message, probe=None, arg=None):
    return _issue("error", code, message, probe, arg)


def _warn(code, message, probe=None, arg=None):
    return _issue("warning", code, message, probe, arg)


def _enum_json_type(values: List[Any]) -> str:
    """The JSON Schema type for an enum list.

    All-integers (years, codes) are ``integer``; everything else is
    ``string``. Mixed lists stay strings and are flagged by validation.
    """
    if values and all(isinstance(v, int) and not isinstance(v, bool)
                      for v in values):
        return "integer"
    return "string"


def _arg_property(spec: Dict[str, Any]) -> Dict[str, Any]:
    """Lift one router arg spec into its canonical wire property."""
    spec = spec if isinstance(spec, dict) else {}
    t = spec.get("type")
    values = spec.get("values")
    if values is None:
        values = spec.get("enum")
    pattern = spec.get("pattern")
    out: Dict[str, Any] = {}

    if values is not None:
        vals = list(values or [])
        # An enum is a constraint, not a JSON Schema type. Keep an explicit
        # compatible type (a year list stays `integer`); otherwise infer.
        out["type"] = (t if t in ("string", "integer", "number")
                       else _enum_json_type(vals))
        out["enum"] = vals
        if pattern:
            out["pattern"] = str(pattern)
    elif t == "pattern" or (pattern and t not in ARG_TYPES):
        out["type"] = "string"
        out["pattern"] = str(pattern or "")
    elif t in ("integer", "number"):
        out["type"] = t
        lo = spec.get("min", spec.get("minimum"))
        hi = spec.get("max", spec.get("maximum"))
        if _is_number(lo):
            out["minimum"] = lo
        if _is_number(hi):
            out["maximum"] = hi
    elif t == "boolean":
        out["type"] = "boolean"
    elif t == "string" or t is None:
        out["type"] = "string"
        if pattern:
            out["pattern"] = str(pattern)
    else:
        # Unknown declarations are preserved so validation can name them.
        out["type"] = str(t)
        if pattern:
            out["pattern"] = str(pattern)
        if values is not None:
            out["enum"] = list(values)

    for length_key in ("minLength", "maxLength"):
        if _is_number(spec.get(length_key)):
            out[length_key] = int(spec[length_key])
    if "default" in spec and spec["default"] is not None:
        out["default"] = spec["default"]
    if spec.get("description"):
        out["description"] = str(spec["description"])
    return out


def _canonical_arg(spec: Dict[str, Any]) -> Dict[str, Any]:
    """Normalise an authored arg spec into the canonical property."""
    spec = dict(spec) if isinstance(spec, dict) else {}
    extensions = {k: v for k, v in spec.items() if str(k).startswith("x-")}
    if "values" in spec and "enum" not in spec:
        spec["enum"] = spec.pop("values")
    if "min" in spec and "minimum" not in spec:
        spec["minimum"] = spec.pop("min")
    if "max" in spec and "maximum" not in spec:
        spec["maximum"] = spec.pop("max")
    if spec.get("enum") is not None and "type" not in spec:
        spec["type"] = _enum_json_type(list(spec["enum"]))
    elif spec.get("pattern") and spec.get("enum") is None \
            and "type" not in spec:
        spec["type"] = "string"
    out = _arg_property(spec)
    # Extensions are part of the declaration and survive round-trip.
    out.update(extensions)
    return out


def _parameters(args: Any) -> Dict[str, Any]:
    """Canonical ``parameters`` object from router args or menu parameters."""
    if not isinstance(args, dict):
        return {"type": "object", "properties": {}}
    if args.get("type") == "object" or "properties" in args:
        props_in = args.get("properties") or {}
        required = [str(r) for r in (args.get("required") or [])]
        props = {}
        for aname, spec in props_in.items():
            prop = _canonical_arg(spec)
            # An arg-level `required` is folded into the object-level list.
            if isinstance(spec, dict) and spec.get("required") is not None:
                if spec["required"] and aname not in required:
                    required.append(aname)
                if not spec["required"] and aname in required:
                    required.remove(aname)
            props[str(aname)] = prop
        out = {"type": "object", "properties": props}
        if required:
            out["required"] = required
        return out
    # Router spelling: args = {name: spec, ...}; required lives per arg.
    props, required = {}, []
    for aname, spec in args.items():
        prop = _arg_property(spec)
        props[str(aname)] = prop
        if isinstance(spec, dict) and spec.get("required", True):
            required.append(str(aname))
    out = {"type": "object", "properties": props}
    if required:
        out["required"] = required
    return out


def _callable_name(value: Any) -> Optional[str]:
    if value is None:
        return None
    name = getattr(value, "__name__", None)
    if name:
        return str(name)
    return str(value) if isinstance(value, str) and value else None


# ── canonical descriptors ────────────────────────────────────────────────

def describe_probe(meta: Any) -> Dict[str, Any]:
    """Canonical nsp/1 descriptor from a ``ProbeMeta`` (no digest)."""
    d: Dict[str, Any] = {
        "name": meta.name,
        "description": meta.description,
        "triggers": [str(t) for t in (meta.triggers or [])],
        "parameters": _parameters(getattr(meta, "args", None) or {}),
        "confirm": bool(getattr(meta, "confirm", False)),
        "write": bool(getattr(meta, "write", False)),
    }
    pii = list(getattr(meta, "pii", None) or [])
    if pii:
        d["pii"] = pii
    if getattr(meta, "conf_gate", None) is not None:
        d["conf_gate"] = meta.conf_gate
    if getattr(meta, "min_coverage", None) is not None:
        d["min_coverage"] = meta.min_coverage
    tier = getattr(meta, "tier", None)
    if tier and tier != "in-process":
        d["tier"] = str(tier)
    if d["write"]:
        undo = _callable_name(getattr(meta, "undo", None))
        if undo:
            d["undo"] = undo
        preflight = _callable_name(getattr(meta, "preflight", None))
        if preflight:
            d["preflight"] = preflight
        verify = _callable_name(getattr(meta, "verify", None))
        if verify:
            d["verify"] = verify
        for key in ("risk_class", "amount_arg", "max_amount", "daily_amount",
                    "require_ticket", "target_rate", "target_burst"):
            value = getattr(meta, key, None)
            if value is not None and value != "" and value is not False:
                d[key] = value
    return d


def normalize_probe(entry: Dict[str, Any]) -> Dict[str, Any]:
    """Normalise an authored menu entry (or descriptor) into canonical form."""
    entry = dict(entry) if isinstance(entry, dict) else {}
    extensions = {k: v for k, v in entry.items() if str(k).startswith("x-")}
    d: Dict[str, Any] = {
        "name": entry.get("name", ""),
        "description": entry.get("description", ""),
        "triggers": [str(t) for t in (entry.get("triggers") or [])],
        "parameters": _parameters(entry.get("parameters") or {}),
        "confirm": bool(entry.get("confirm", False)),
        "write": bool(entry.get("write", False)),
    }
    pii = list(entry.get("pii") or [])
    if pii:
        d["pii"] = pii
    for key in ("conf_gate", "min_coverage"):
        if entry.get(key) is not None:
            d[key] = entry[key]
    if entry.get("tier") and entry.get("tier") != "in-process":
        d["tier"] = str(entry["tier"])
    if d["write"]:
        for key in ("undo", "preflight", "verify", "risk_class", "amount_arg",
                    "max_amount", "daily_amount", "require_ticket",
                    "target_rate", "target_burst"):
            value = entry.get(key)
            if value is not None and value != "" and value is not False:
                d[key] = value
    d.update(extensions)
    return d


def probe_digest(descriptor: Dict[str, Any]) -> str:
    """Stable sha256 of a declaration, excluding the digest itself."""
    body = {k: v for k, v in descriptor.items() if k != "digest"}
    blob = json.dumps(body, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"))
    return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


def with_digest(descriptor: Dict[str, Any]) -> Dict[str, Any]:
    d = dict(descriptor)
    d["digest"] = probe_digest(d)
    return d


def instance_descriptor(probes: Iterable[Any], name: Optional[str] = None,
                        generator: Optional[str] = None,
                        with_digests: bool = True) -> Dict[str, Any]:
    """Build a canonical instance document from metad objects or descriptors.

    ``probes`` may be callables carrying ``_probe`` metadata (as registered in
    an ``Instance``) or already-normalised descriptor dictionaries.
    """
    descriptors: List[Dict[str, Any]] = []
    for item in probes:
        meta = getattr(item, "_probe", None)
        if meta is not None:
            d = describe_probe(meta)
        elif isinstance(item, dict):
            d = normalize_probe(item)
        else:
            continue
        if with_digests:
            d = with_digest(d)
        descriptors.append(d)

    out: Dict[str, Any] = {
        "$schema": SCHEMA_URL,
        "probe_format": PROBE_FORMAT,
        "probes": descriptors,
    }
    if name:
        out["name"] = str(name)
    if generator:
        out["generator"] = str(generator)
    out["probe_count"] = len(descriptors)
    out["instance_digest"] = _instance_digest(descriptors)
    return out


def _instance_digest(descriptors: List[Dict[str, Any]]) -> str:
    body = sorted(
        ({"name": d.get("name"),
          "digest": d.get("digest") or probe_digest(d)} for d in descriptors),
        key=lambda x: str(x["name"]))
    blob = json.dumps(body, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"))
    return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ── validation ───────────────────────────────────────────────────────────

def validate_probe(raw: Any, probe_name: Optional[str] = None) -> List[Dict]:
    """Validate one probe declaration. Returns errors and warnings."""
    issues: List[Dict] = []
    if not isinstance(raw, dict):
        return [_err("probe_not_object",
                     "a probe must be a JSON object")]

    name = raw.get("name", probe_name)
    for key in raw:
        if key not in _TOP_KEYS and not str(key).startswith("x-"):
            issues.append(_warn("unknown_probe_key",
                                f"unknown probe field {key!r}", name or "?"))
    if not isinstance(raw.get("name"), str) or not raw.get("name"):
        issues.append(_err("probe_name_missing",
                           "a probe needs a non-empty string name", name))
        name = name or "?"
    elif not _NAME_RE.match(raw["name"]):
        issues.append(_err("probe_name_invalid",
                           "name must match ^[A-Za-z_][A-Za-z0-9_]*$ "
                           "(it is bound as a callable)", raw["name"]))
    if not isinstance(raw.get("description"), str) \
            or not raw.get("description", "").strip():
        issues.append(_err("description_missing",
                           "description is required and must be non-empty", name))

    triggers = raw.get("triggers")
    if not isinstance(triggers, list) or not triggers:
        issues.append(_err("triggers_missing",
                           "triggers must be a non-empty array", name))
    else:
        seen = set()
        for i, t in enumerate(triggers):
            if not isinstance(t, str) or not t.strip():
                issues.append(_err("trigger_invalid",
                                   f"trigger {i} must be a non-empty string",
                                   name))
                continue
            if t in seen:
                issues.append(_warn("trigger_duplicate",
                                    f"trigger {t!r} is listed twice", name))
            seen.add(t)
        if len(triggers) > 40:
            issues.append(_warn("trigger_bloat",
                                f"{len(triggers)} triggers (over 40) make "
                                "routing ambiguous", name))

    if "parameters" not in raw:
        issues.append(_err("parameters_missing",
                           "parameters is required (use an empty object for "
                           "a probe with no arguments)", name))
    else:
        issues.extend(_validate_parameters(raw.get("parameters"), name))
    issues.extend(_validate_governance(raw, name))

    digest = raw.get("digest")
    if digest is not None:
        if not isinstance(digest, str) or not _DIGEST_RE.match(digest):
            issues.append(_err("digest_invalid",
                               "digest must be 'sha256:<64 hex>'", name))
        elif digest != probe_digest(normalize_probe(raw)):
            issues.append(_err("digest_mismatch",
                               "digest does not match the declaration; the "
                               "probe was edited after export", name))
    return issues


def _validate_parameters(params: Any, probe: Optional[str]) -> List[Dict]:
    issues: List[Dict] = []
    if not isinstance(params, dict):
        return [_err("parameters_not_object",
                     "parameters must be a JSON object", probe)]
    if params.get("type", "object") != "object":
        issues.append(_err("parameters_type",
                           "parameters.type must be 'object'", probe))
    props = params.get("properties", {})
    if not isinstance(props, dict):
        return [_err("parameters_properties",
                     "parameters.properties must be an object", probe)]
    required = params.get("required", [])
    if not isinstance(required, list) or any(
            not isinstance(r, str) for r in required):
        issues.append(_err("parameters_required",
                           "parameters.required must be an array of names",
                           probe))
        required = []
    for key in params:
        if key not in _PARAM_KEYS and not str(key).startswith("x-"):
            issues.append(_warn("unknown_parameters_key",
                                f"unknown parameters field {key!r}", probe))
    for aname, spec in props.items():
        issues.extend(_validate_arg(str(aname), spec, probe))
    for aname in required:
        if aname not in props:
            issues.append(_err("required_unknown",
                               f"required names undeclared argument {aname!r}",
                               probe, aname))
    if len(set(required)) != len(required):
        issues.append(_warn("required_duplicate",
                            "parameters.required lists a name twice", probe))
    return issues


def _validate_arg(aname: str, spec: Any, probe: Optional[str]) -> List[Dict]:
    issues: List[Dict] = []
    if not isinstance(spec, dict):
        return [_err("arg_not_object",
                     f"argument {aname!r} must be an object", probe, aname)]
    for key in spec:
        if key not in _ARG_KEYS and not str(key).startswith("x-"):
            issues.append(_warn("unknown_arg_key",
                                f"argument {aname!r}: unknown field {key!r}",
                                probe, aname))
    t = spec.get("type")
    if t is None:
        issues.append(_err("arg_type_missing",
                           f"argument {aname!r} has no type", probe, aname))
        return issues
    if t not in ("string", "integer", "number", "boolean"):
        issues.append(_err("arg_type_invalid",
                           f"argument {aname!r}: type {t!r} is not one of "
                           "string, integer, number, boolean", probe, aname))
        return issues

    values = spec.get("enum")
    if values is not None:
        if not isinstance(values, list) or not values:
            issues.append(_err("enum_empty",
                               f"argument {aname!r}: enum must be a "
                               "non-empty array", probe, aname))
            values = None
        else:
            if any(not _is_scalar(v) for v in values):
                issues.append(_err(
                    "enum_value",
                    f"argument {aname!r}: enum values must be strings, "
                    "numbers or booleans", probe, aname))
            types = {type(v).__name__ for v in values}
            if len(types) > 1:
                joined_types = ", ".join(sorted(types))
                issues.append(_warn(
                    "enum_mixed",
                    f"argument {aname!r}: enum mixes JSON types ({joined_types})",
                    probe, aname))
            if t == "integer" and any(not isinstance(v, int)
                                      or isinstance(v, bool) for v in values):
                issues.append(_err(
                    "enum_type_mismatch",
                    f"argument {aname!r}: integer enum contains a non-integer",
                    probe, aname))
            if t == "string" and any(not isinstance(v, str) for v in values):
                issues.append(_warn(
                    "enum_type_mismatch",
                    f"argument {aname!r}: string enum contains a "
                    "non-string; the selector will compare textually",
                    probe, aname))

    pattern = spec.get("pattern")
    if pattern is not None:
        if not isinstance(pattern, str) or not pattern:
            issues.append(_err("pattern_invalid",
                               f"argument {aname!r}: pattern must be a "
                               "non-empty string", probe, aname))
        else:
            try:
                re.compile(pattern)
            except re.error as exc:
                issues.append(_err("pattern_compile",
                                   f"argument {aname!r}: pattern does not "
                                   f"compile ({exc})", probe, aname))

    lo, hi = spec.get("minimum"), spec.get("maximum")
    for label, value in (("minimum", lo), ("maximum", hi)):
        if value is not None and not _is_number(value):
            issues.append(_err("range_not_number",
                               f"argument {aname!r}: {label} must be a "
                               "number", probe, aname))
    if _is_number(lo) and _is_number(hi) and lo > hi:
        issues.append(_err("range_inverted",
                           f"argument {aname!r}: minimum {lo} is above "
                           f"maximum {hi}", probe, aname))

    mlen, xlen = spec.get("minLength"), spec.get("maxLength")
    for label, value in (("minLength", mlen), ("maxLength", xlen)):
        if value is not None and (not isinstance(value, int)
                                  or isinstance(value, bool) or value < 0):
            issues.append(_err("length_invalid",
                               f"argument {aname!r}: {label} must be a "
                               "non-negative integer", probe, aname))
    if isinstance(mlen, int) and isinstance(xlen, int) and mlen > xlen:
        issues.append(_err("length_inverted",
                           f"argument {aname!r}: minLength {mlen} is above "
                           f"maxLength {xlen}", probe, aname))

    default = spec.get("default")
    if default is not None:
        if not _is_scalar(default):
            issues.append(_err("default_invalid",
                               f"argument {aname!r}: default must be a "
                               "scalar", probe, aname))
        elif values is not None and default not in values:
            issues.append(_err("default_outside_enum",
                               f"argument {aname!r}: default {default!r} is "
                               "not in the enum", probe, aname))
        elif t == "integer" and (not isinstance(default, int)
                                 or isinstance(default, bool)):
            issues.append(_err("default_type",
                               f"argument {aname!r}: default must be an "
                               "integer", probe, aname))
        elif t == "number" and not _is_number(default):
            issues.append(_err("default_type",
                               f"argument {aname!r}: default must be a "
                               "number", probe, aname))
        elif t == "boolean" and not isinstance(default, bool):
            issues.append(_err("default_type",
                               f"argument {aname!r}: default must be a "
                               "boolean", probe, aname))
        elif t == "string" and not isinstance(default, str):
            issues.append(_err("default_type",
                               f"argument {aname!r}: default must be a "
                               "string", probe, aname))
        elif t == "integer" and isinstance(default, int) \
                and _is_number(lo) and default < lo:
            issues.append(_err("default_out_of_range",
                               f"argument {aname!r}: default {default} is "
                               f"below minimum {lo}", probe, aname))
        elif t == "integer" and isinstance(default, int) \
                and _is_number(hi) and default > hi:
            issues.append(_err("default_out_of_range",
                               f"argument {aname!r}: default {default} is "
                               f"above maximum {hi}", probe, aname))
        elif isinstance(default, str) and pattern:
            try:
                if re.fullmatch(pattern, default) is None:
                    issues.append(_err("default_outside_pattern",
                                       f"argument {aname!r}: default "
                                       f"{default!r} does not match the "
                                       "pattern", probe, aname))
            except re.error:
                pass
        elif isinstance(default, str) \
                and (isinstance(mlen, int) and len(default) < mlen
                     or isinstance(xlen, int) and len(default) > xlen):
            issues.append(_err("default_outside_length",
                               f"argument {aname!r}: default length violates "
                               "minLength/maxLength", probe, aname))
    if "required" in spec and not isinstance(spec["required"], bool):
        issues.append(_err("arg_required_type",
                           f"argument {aname!r}: required must be a boolean",
                           probe, aname))
    return issues


def _validate_governance(raw: Dict[str, Any], probe: Optional[str]) -> List[Dict]:
    issues: List[Dict] = []
    write = raw.get("write", False)
    if not isinstance(write, bool):
        issues.append(_err("write_not_bool", "write must be a boolean", probe))
        write = bool(write)
    if not isinstance(raw.get("confirm", False), bool):
        issues.append(_err("confirm_not_bool", "confirm must be a boolean",
                           probe))

    pii = raw.get("pii")
    if pii is not None:
        if not isinstance(pii, list) or any(not isinstance(p, str)
                                            for p in pii):
            issues.append(_err("pii_invalid",
                               "pii must be an array of field names", probe))
    for key in ("conf_gate", "min_coverage"):
        value = raw.get(key)
        if value is not None:
            if not _is_number(value) or not (0 <= float(value) <= 1):
                issues.append(_err("gate_out_of_range",
                                   f"{key} must be a number in 0..1", probe))
    if "tier" in raw and (not isinstance(raw["tier"], str)
                          or not raw["tier"].strip()):
        issues.append(_err("tier_invalid", "tier must be a non-empty string",
                           probe))

    for key in _GOVERNANCE_ON_WRITE:
        if raw.get(key) not in (None, "", False) and not write:
            issues.append(_warn(
                "governance_on_read",
                f"{key} is set on a read probe and will be ignored", probe))

    if write:
        for key in ("undo", "preflight", "verify"):
            value = raw.get(key)
            if value is not None and (not isinstance(value, str)
                                      or not value.strip()):
                issues.append(_err("reference_invalid",
                                   f"{key} must name a callable", probe))
            elif isinstance(value, str) and value and not _NAME_RE.match(value):
                issues.append(_err(
                    "reference_invalid",
                    f"{key} {value!r} is not a callable name (a lambda cannot "
                    "be resolved after export; use a named function)", probe))
        if not raw.get("undo"):
            issues.append(_warn(
                "write_without_undo",
                "a write without undo is journaled but irreversible; declare "
                "one or accept that explicitly", probe))
        if raw.get("undo") and raw.get("undo") == raw.get("preflight"):
            issues.append(_warn("undo_is_preflight",
                                "undo and preflight name the same callable; "
                                "they have different contracts", probe))
        amount_arg = raw.get("amount_arg")
        props = (raw.get("parameters") or {}).get("properties") or {}
        if amount_arg is not None:
            if not isinstance(amount_arg, str) or amount_arg not in props:
                issues.append(_err(
                    "amount_arg_unknown",
                    f"amount_arg {amount_arg!r} is not a declared parameter",
                    probe))
            elif props[amount_arg].get("type") not in ("integer", "number"):
                issues.append(_err(
                    "amount_arg_type",
                    f"amount_arg {amount_arg!r} must be integer or number",
                    probe))
        for key in ("max_amount", "daily_amount"):
            value = raw.get(key)
            if value is None:
                continue
            if not isinstance(value, str) or not _AMOUNT_RE.match(value):
                issues.append(_err(
                    "amount_format",
                    f"{key} must be a plain decimal STRING such as "
                    "\"1000.00\" (no commas, signs or exponents)", probe))
                continue
            try:
                dec = Decimal(value)
            except (InvalidOperation, ValueError):
                issues.append(_err("amount_invalid",
                                   f"{key} must be a decimal string", probe))
                continue
            if dec < 0:
                issues.append(_err("amount_negative",
                                   f"{key} must not be negative", probe))
        if raw.get("amount_arg") is None and (
                raw.get("max_amount") or raw.get("daily_amount")):
            issues.append(_warn(
                "amount_without_arg",
                "max_amount/daily_amount set without amount_arg; no amount "
                "will be checked", probe))
        rate = raw.get("target_rate")
        if rate is not None:
            if not _is_number(rate) or float(rate) <= 0:
                issues.append(_err("target_rate_invalid",
                                   "target_rate must be a positive number",
                                   probe))
        burst = raw.get("target_burst")
        if burst is not None:
            if not isinstance(burst, int) or isinstance(burst, bool) \
                    or burst < 1:
                issues.append(_err("target_burst_invalid",
                                   "target_burst must be a positive integer",
                                   probe))
        if raw.get("risk_class") is not None and (
                not isinstance(raw.get("risk_class"), str)
                or not raw["risk_class"].strip()):
            issues.append(_err("risk_class_invalid",
                               "risk_class must be a non-empty string", probe))
    return issues


def validate_menu(entries: Any) -> List[Dict]:
    """Validate a list of authored menu entries or descriptors."""
    if not isinstance(entries, list):
        return [_err("menu_not_list", "a menu must be a JSON array")]
    issues: List[Dict] = []
    if not entries:
        issues.append(_warn("menu_empty", "the menu has no probes"))
    seen = set()
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            issues.append(_err("probe_not_object",
                               f"entry {i} is not a JSON object"))
            continue
        name = entry.get("name") if isinstance(entry.get("name"), str) else \
            f"entry-{i}"
        if name in seen:
            issues.append(_err("probe_name_duplicate",
                               f"probe name {name!r} is declared more than "
                               "once", name))
        seen.add(name)
        issues.extend(validate_probe(entry))
    return issues


def validate_instance(doc: Any) -> List[Dict]:
    """Validate a full canonical instance document."""
    if not isinstance(doc, dict):
        return [_err("instance_not_object",
                     "an instance document must be a JSON object")]
    issues: List[Dict] = []
    for key in doc:
        if key not in _INSTANCE_KEYS and not str(key).startswith("x-"):
            issues.append(_warn("unknown_instance_key",
                                f"unknown instance field {key!r}"))
    fmt = doc.get("probe_format")
    if fmt != PROBE_FORMAT:
        issues.append(_err("probe_format_unsupported",
                           f"probe_format must be {PROBE_FORMAT!r}, got "
                           f"{fmt!r}"))
    if "$schema" in doc and not isinstance(doc["$schema"], str):
        issues.append(_err("schema_url_invalid", "$schema must be a string"))
    if "name" in doc and (not isinstance(doc["name"], str)
                          or not doc["name"].strip()):
        issues.append(_err("instance_name_invalid",
                           "name must be a non-empty string"))
    probes = doc.get("probes")
    if not isinstance(probes, list):
        return issues + [_err("probes_missing",
                              "probes must be an array")]
    probe_issues = validate_menu(probes)
    issues.extend(probe_issues)
    declared = doc.get("probe_count")
    if declared is not None:
        if not isinstance(declared, int) or isinstance(declared, bool):
            issues.append(_err("probe_count_invalid",
                               "probe_count must be an integer"))
        elif declared != len(probes):
            issues.append(_warn("probe_count_mismatch",
                               f"probe_count is {declared}, probes has "
                               f"{len(probes)}"))
    digest = doc.get("instance_digest")
    if digest is not None:
        if not isinstance(digest, str) or not _DIGEST_RE.match(digest):
            issues.append(_err("instance_digest_invalid",
                               "instance_digest must be 'sha256:<64 hex>'"))
        else:
            want = _instance_digest([normalize_probe(p) if isinstance(p, dict)
                                     else {} for p in probes])
            if digest != want:
                issues.append(_err("instance_digest_mismatch",
                                   "instance_digest does not match the "
                                   "declared probes"))
    return issues


def validation_report(issues: List[Dict], probe_count: int) -> Dict[str, Any]:
    errors = [i for i in issues if i.get("level") == "error"]
    warnings = [i for i in issues if i.get("level") == "warning"]
    return {
        "probe_format": PROBE_FORMAT,
        "ok": not errors,
        "probe_count": probe_count,
        "errors": errors,
        "warnings": warnings,
        "issues": list(issues),
    }


def has_errors(issues: List[Dict]) -> bool:
    return any(i.get("level") == "error" for i in issues)


# ── JSON Schema (draft 2020-12) ──────────────────────────────────────────

def instance_schema() -> Dict[str, Any]:
    """The machine-readable JSON Schema for an nsp/1 instance document."""
    scalar = {"type": ["string", "number", "boolean"]}
    arg = {
        "type": "object",
        "required": ["type"],
        "properties": {
            "type": {"enum": ["string", "integer", "number", "boolean"]},
            "enum": {"type": "array", "minItems": 1,
                     "items": {"type": ["string", "number", "boolean"]}},
            "pattern": {"type": "string", "minLength": 1},
            "minimum": {"type": "number"},
            "maximum": {"type": "number"},
            "minLength": {"type": "integer", "minimum": 0},
            "maxLength": {"type": "integer", "minimum": 0},
            "default": scalar,
            "description": {"type": "string"},
            "required": {"type": "boolean"},
        },
        "patternProperties": {"^x-": {}},
        "additionalProperties": False,
    }
    probe = {
        "type": "object",
        "required": ["name", "description", "triggers", "parameters"],
        "properties": {
            "name": {"type": "string",
                     "pattern": "^[A-Za-z_][A-Za-z0-9_]*$"},
            "description": {"type": "string", "minLength": 1},
            "triggers": {"type": "array", "minItems": 1,
                         "items": {"type": "string", "minLength": 1}},
            "parameters": {
                "type": "object",
                "properties": {
                    "type": {"const": "object"},
                    "properties": {"type": "object",
                                   "additionalProperties":
                                       {"$ref": "#/$defs/argument"}},
                    "required": {"type": "array", "uniqueItems": True,
                                 "items": {"type": "string"}},
                },
                "patternProperties": {"^x-": {}},
                "additionalProperties": False,
            },
            "pii": {"type": "array", "items": {"type": "string"}},
            "conf_gate": {"type": "number", "minimum": 0, "maximum": 1},
            "min_coverage": {"type": "number", "minimum": 0, "maximum": 1},
            "tier": {"type": "string", "minLength": 1},
            "confirm": {"type": "boolean"},
            "write": {"type": "boolean"},
            "undo": {"type": "string", "minLength": 1},
            "preflight": {"type": "string", "minLength": 1},
            "verify": {"type": "string", "minLength": 1},
            "risk_class": {"type": "string", "minLength": 1},
            "amount_arg": {"type": "string", "minLength": 1},
            "max_amount": {"type": "string",
                           "pattern": "^(?:0|[1-9][0-9]*)(?:\\.[0-9]{1,6})?$"},
            "daily_amount": {"type": "string",
                             "pattern": "^(?:0|[1-9][0-9]*)(?:\\.[0-9]{1,6})?$"},
            "require_ticket": {"type": "boolean"},
            "target_rate": {"type": "number", "exclusiveMinimum": 0},
            "target_burst": {"type": "integer", "minimum": 1},
            "digest": {"type": "string",
                       "pattern": "^sha256:[0-9a-f]{64}$"},
        },
        "patternProperties": {"^x-": {}},
        "additionalProperties": False,
    }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": SCHEMA_URL,
        "title": "neuralOS Probe Format (nsp/1)",
        "description": "A versioned, portable probe declaration: routing "
                       "triggers, JSON-Schema-style argument cages, and the "
                       "governance fields for writes, risk and rate limits.",
        "type": "object",
        "required": ["probe_format", "probes"],
        "properties": {
            "$schema": {"type": "string"},
            "probe_format": {"const": PROBE_FORMAT},
            "name": {"type": "string", "minLength": 1},
            "description": {"type": "string"},
            "generator": {"type": "string"},
            "probe_count": {"type": "integer", "minimum": 0},
            "instance_digest": {"type": "string",
                               "pattern": "^sha256:[0-9a-f]{64}$"},
            "probes": {"type": "array",
                       "items": {"$ref": "#/$defs/probe"}},
        },
        "patternProperties": {"^x-": {}},
        "additionalProperties": False,
        "$defs": {"probe": probe, "argument": arg},
    }


def dumps(doc: Any, *, indent: Optional[int] = 2) -> str:
    """Deterministic JSON for specs (stable key order as built)."""
    return json.dumps(doc, indent=indent, ensure_ascii=False,
                      separators=None if indent else (",", ":")) + "\n"
