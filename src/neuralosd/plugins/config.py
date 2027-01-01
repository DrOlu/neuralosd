"""Layered plugin configuration validation (plugin API v2).

The manifest's `config_schema` is a useful contract only if the host checks
it before a plugin runs. This implements the JSON-Schema subset plugins use
(type/required/properties/enum/minimum/maximum/pattern/items/
additionalProperties) with clear error paths, stdlib-only.
"""
import re
from typing import Any, Dict, List, Optional

from .manifest import PluginError


def _type_ok(value: Any, expected: Any) -> bool:
    if isinstance(expected, list):
        return any(_type_ok(value, item) for item in expected)
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "null":
        return value is None
    return True


def validate_config(config: Any, schema: Optional[Dict[str, Any]] = None,
                    plugin_name: str = "plugin") -> List[str]:
    """Return a list of human-readable validation errors (empty = valid)."""
    errors: List[str] = []
    if not isinstance(schema, dict) or not schema:
        if not isinstance(config, dict):
            return [f"{plugin_name}: config must be an object"]
        return errors

    def walk(value: Any, sch: Dict[str, Any], path: str) -> None:
        if not isinstance(sch, dict):
            return
        if "type" in sch and not _type_ok(value, sch["type"]):
            errors.append(f"{path}: expected {sch['type']}")
            return
        if "enum" in sch and isinstance(sch["enum"], list) and \
                value not in sch["enum"]:
            errors.append(f"{path}: must be one of {sch['enum']!r}")
        if "pattern" in sch and isinstance(value, str):
            try:
                if not re.search(str(sch["pattern"]), value):
                    errors.append(f"{path}: does not match pattern "
                                  f"{sch['pattern']!r}")
            except re.error:
                pass
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if "minimum" in sch and value < sch["minimum"]:
                errors.append(f"{path}: below minimum {sch['minimum']}")
            if "maximum" in sch and value > sch["maximum"]:
                errors.append(f"{path}: above maximum {sch['maximum']}")
        if isinstance(value, dict):
            for key in sch.get("required") or []:
                if key not in value:
                    errors.append(f"{path}.{key}: required")
            props = sch.get("properties") or {}
            for key, item in value.items():
                if key in props:
                    walk(item, props[key], f"{path}.{key}")
                elif sch.get("additionalProperties") is False:
                    errors.append(f"{path}.{key}: additional property not "
                                  "allowed")
        if isinstance(value, list) and isinstance(sch.get("items"), dict):
            for i, item in enumerate(value):
                walk(item, sch["items"], f"{path}[{i}]")

    walk(config, schema, "config")
    return errors


def check_config(config: Any, schema: Optional[Dict[str, Any]] = None,
                 plugin_name: str = "plugin") -> None:
    errors = validate_config(config, schema, plugin_name)
    if errors:
        raise PluginError(f"{plugin_name}: invalid config: " +
                          "; ".join(errors[:8]))


def merge_config(base: Optional[Dict[str, Any]] = None,
                 override: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Shallow merge with nested dict merge (base < override)."""
    out = dict(base or {})
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge_config(out[key], value)
        else:
            out[key] = value
    return out


def layered_config(instance_config: Dict[str, Any], plugin_name: str,
                   entry: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Resolve config layers: plugins.json defaults < entry config < env.

    Environment overrides use `NEURALOSD_PLUGIN_<NAME>_<KEY>` for scalar /
    JSON values (names uppercased, non-alphanumerics -> `_`).
    """
    import json
    import os
    out: Dict[str, Any] = {}
    defaults = instance_config.get("plugin_defaults")
    if isinstance(defaults, dict):
        if isinstance(defaults.get(plugin_name), dict):
            out = merge_config(out, defaults[plugin_name])
        elif isinstance(defaults.get("config"), dict):
            # global defaults for every plugin
            out = merge_config(out, defaults["config"])
    entry = entry or {}
    if isinstance(entry.get("config"), dict):
        out = merge_config(out, entry["config"])
    prefix = "NEURALOSD_PLUGIN_" + re.sub(
        r"[^A-Za-z0-9]+", "_", plugin_name).upper() + "_"
    for env_key, raw in os.environ.items():
        if not env_key.startswith(prefix):
            continue
        key = env_key[len(prefix):].lower()
        if not key:
            continue
        val: Any = raw
        if raw.lower() in ("true", "false"):
            val = raw.lower() == "true"
        else:
            try:
                val = json.loads(raw)
            except ValueError:
                val = raw
        out[key] = val
    return out
