"""Adapter: serve a classic needle-menu instance from the neuralosd router.

The chinook instance (and every instance built before neuralosd) is a
`needle_menu.json` plus a module of callables — no `probes.py`. Rather than
require a rewrite, this lifts the existing menu into `ProbeMeta` objects so the
same router, the same argument caging and the same accounting apply.

Nothing is re-implemented: the menu's own `parameters` (enum values, regex
patterns, defaults) become the caged args, and each callable is invoked exactly
as the old engine invoked it.
"""
from __future__ import annotations

import importlib.util
import inspect
import json
import os
import sys
import warnings
from typing import Any, Callable, Dict, List, Optional

# Warnings already emitted in this process: an instance loads on every ask in
# some surfaces, and a drift warning repeated per request is noise, not signal.
_WARNED_DRIFT = set()


class MenuDriftWarning(RuntimeWarning):
    """A menu entry's declared arguments and its callable disagree.

    The menu is the contract (triggers, arg names, cages) and the callable is
    the implementation. When they diverge — the slot instance had an argument
    added to `instance.py` and not to `needle_menu.json` — the router extracts
    an argument the function does not accept (or the function requires one the
    menu never asks for). That was silent; this warning makes it visible at
    load time, before a question fails.
    """

MENU_FILE = "needle_menu.json"
DERIVED_FILE = "derived.json"


def _load_module(path: str, name: str):
    """Import a sibling module by path, without polluting sys.modules.

    The registration is only so exec_module can resolve self-references;
    on SUCCESS the name is popped again. Leaving `bridge` registered here
    meant the next instance loaded in this process silently reused THIS
    instance's data layer (the same cross-instance contamination the
    probes.py path had — fixed there in v2.1.0, here in v2.2.0).
    """
    from ._cmd._common import _purge_instance_modules, _INSTANCE_DIRS
    _purge_instance_modules()
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        return None, f"no import spec for {path}"
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    _INSTANCE_DIRS.add(os.path.dirname(os.path.realpath(path)))
    before = frozenset(sys.modules)
    try:
        spec.loader.exec_module(mod)
    except Exception as e:                            # noqa: BLE001
        sys.modules.pop(name, None)
        return None, f"{type(e).__name__}: {e}"
    # pop the direct module AND every sibling it freshly imported
    # (instance.py does `from models import ...` — a leaked `models` would
    # silently bind the NEXT instance to THIS instance's models)
    sys.modules.pop(name, None)
    mod_dir = os.path.dirname(os.path.realpath(path))
    for mname, m in list(sys.modules.items()):
        if mname in before:
            continue
        f = getattr(m, "__file__", None)
        if f and os.path.dirname(os.path.realpath(f)) == mod_dir:
            sys.modules.pop(mname, None)
    return mod, None


def _extract_menu(blob, path: str) -> list:
    """Extract the menu list from any known wrapping shape.

    Accepts: bare list, {"menu": [...]}, {"probes": [...]}. Anything else
    raises ValueError naming the file and the shape — a silent empty menu
    is how the wrapped-menu divergence stayed invisible for hours.
    """
    if isinstance(blob, list):
        return blob
    if isinstance(blob, dict):
        for key in ("menu", "probes"):
            if key in blob and isinstance(blob[key], list):
                return blob[key]
    raise ValueError(
        f"{path}: expected a JSON array of menu entries, got "
        f"{'a ' + type(blob).__name__ if not isinstance(blob, dict) else 'a dict with keys: ' + ', '.join(blob.keys())}"
    )


def read_menu(instance_dir: str) -> List[Dict[str, Any]]:
    path = os.path.join(instance_dir, MENU_FILE)
    if not os.path.isfile(path):
        return []
    with open(path, encoding="utf-8") as fh:
        blob = json.load(fh)
    menu = _extract_menu(blob, path)
    return [e for e in menu if isinstance(e, dict) and e.get("name")]


def args_from_entry(entry: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """The menu's declared parameters, as the router's arg specs.

    A parameter that is not in the entry's `required` list is optional here,
    which matters: optional args fall back to their declared default instead of
    making the probe unroutable.
    """
    params = entry.get("parameters") or {}
    props = params.get("properties") or {}
    required = set(params.get("required") or [])
    args: Dict[str, Dict[str, Any]] = {}
    for aname, spec in props.items():
        if not isinstance(spec, dict):
            continue
        s = {k: v for k, v in spec.items() if k in
             ("type", "enum", "values", "pattern", "min", "max",
              "minLength", "maxLength", "description", "default")}
        # JSON Schema spells the bounds minimum/maximum; the router spells
        # them min/max. The canonical nsp/1 form is the former, so lift both.
        if "minimum" in spec and "min" not in s:
            s["min"] = spec["minimum"]
        if "maximum" in spec and "max" not in s:
            s["max"] = spec["maximum"]
        # the menu carries enums as {"type":"string","enum":[...]}
        if "enum" in s and "values" not in s:
            s["values"] = s.pop("enum")
        if "values" in s and "type" not in s:
            s["type"] = "enum"
        s["required"] = aname in required
        args[aname] = s
    return args


def signature_drift(fn: Callable, args: Dict[str, Dict[str, Any]],
                    accepts_kwargs: bool = False) -> List[str]:
    """Differences between a menu entry's args and the callable's signature.

    Pure and side-effect free; `menu_backed_probes` turns the result into a
    MenuDriftWarning. Returns human-readable messages, empty when aligned.
    """
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return []
    params = sig.parameters
    takes_kwargs = accepts_kwargs or any(
        p.kind is p.VAR_KEYWORD for p in params.values())
    out: List[str] = []
    if not takes_kwargs:
        for aname in args:
            if aname not in params:
                out.append(f"the menu declares argument {aname!r} but "
                           f"{getattr(fn, '__name__', 'the probe')} does not "
                           f"accept it")
    for pname, param in params.items():
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        if pname in args:
            continue
        if param.default is param.empty:
            out.append(f"{getattr(fn, '__name__', 'the probe')} requires "
                       f"{pname!r} but the menu does not declare it")
    return out


def warnings_for(instance_dir: str, name: str, fn: Callable,
                 args: Dict[str, Dict[str, Any]]) -> List[str]:
    """Drift messages for one probe, each warned at most once per process."""
    fresh = []
    for message in signature_drift(fn, args):
        key = (os.path.realpath(instance_dir), name, message)
        if key in _WARNED_DRIFT:
            continue
        _WARNED_DRIFT.add(key)
        fresh.append(message)
        warnings.warn(f"{name}: {message}", MenuDriftWarning, stacklevel=3)
    return fresh


def probes_from_menu(instance_dir: str,
                     module_names: Optional[List[str]] = None,
                     errors: Optional[Dict[str, str]] = None) -> List[Callable]:
    """Every menu entry that has a callable behind it, as a routable probe.

    Pass `errors` (a dict) to collect why a module failed to import. Without it,
    a database driver that is not installed looks exactly like a menu whose
    names do not match its functions — and you go looking in the wrong place.
    """
    menu = read_menu(instance_dir)
    if not menu:
        return []
    if instance_dir not in sys.path:
        sys.path.insert(0, instance_dir)

    mods = []
    for name in (module_names or ["bridge", "instance", "probes"]):
        path = os.path.join(instance_dir, name + ".py")
        if not os.path.isfile(path):
            continue
        m, err = _load_module(
            path, f"_nsk_{os.path.basename(instance_dir)}_{name}")
        if m is not None:
            mods.append(m)
        elif errors is not None:
            errors[name] = err

    return menu_backed_probes(instance_dir, mods, menu)


def menu_backed_probes(instance_dir: str, mods: List,
                       menu: Optional[List[Dict[str, Any]]] = None) -> List[Callable]:
    """Lift menu entries onto imported callables, as routable probes.

    Shared by the in-binary adapter (probes_from_menu) and the sidecar's
    menu-only loader, so both sides lift identically.
    """
    from .probe import ProbeMeta

    if menu is None:
        menu = read_menu(instance_dir)
    if not menu:
        return []
    if instance_dir not in sys.path:
        sys.path.insert(0, instance_dir)

    out: List[Callable] = []
    for entry in menu:
        name = entry["name"]
        fn = next((getattr(m, name) for m in mods
                   if callable(getattr(m, name, None))), None)
        if fn is None:
            continue
        args = args_from_entry(entry)
        warnings_for(instance_dir, name, fn, args)
        triggers = [str(t) for t in (entry.get("triggers") or [])]

        def make(orig=fn):
            def wrapper(**kwargs):
                return orig(**kwargs)
            return wrapper

        def named(key):
            """A callable named by the menu entry (undo/preflight), or None."""
            ref = entry.get(key)
            if not isinstance(ref, str) or not ref:
                return None
            for module in mods:
                fn_ref = getattr(module, ref, None)
                if callable(fn_ref):
                    return fn_ref
            return None

        w = make()
        w.__name__ = name
        # Attach the meta directly: the menu already IS the declaration, and
        # re-decorating would risk reinterpreting its argument specs.
        w._probe = ProbeMeta(
            name=name,
            description=str(entry.get("description") or name),
            triggers=triggers,
            args=args,
            pii=list(entry.get("pii") or []),
            conf_gate=entry.get("conf_gate"),
            # Honored from the menu entry — the classic-layout escape hatch:
            # "tier": "sidecar" marks a probe as sidecar-bound, same as
            # @probe(tier="sidecar") in a probes.py instance.
            tier=str(entry.get("tier") or "in-process"),
            confirm=bool(entry.get("confirm")),
            function=w,
            # The classic menu predates min_coverage; a menu that declares it
            # must not silently lose it at lift time.
            min_coverage=entry.get("min_coverage"),
            # A classic menu could not declare a write at all, so a create-user
            # probe ran like a read. These keys make the same guarantee the
            # decorator does: "write": true, "undo"/"preflight": a bridge name.
            write=bool(entry.get("write")),
            undo=named("undo"),
            risk_class=entry.get("risk_class"),
            amount_arg=entry.get("amount_arg"),
            max_amount=entry.get("max_amount"),
            daily_amount=entry.get("daily_amount"),
            preflight=named("preflight"),
            verify=named("verify"),
            require_ticket=bool(entry.get("require_ticket")),
            target_rate=entry.get("target_rate"),
            target_burst=entry.get("target_burst"))
        out.append(w)
    return out


def dedup_probes(probes: List[Callable],
                 extra: List[Callable]) -> List[Callable]:
    """Append `extra` probes whose names are not already present.

    Guards against the same metric entering a menu twice — via the probes.py
    path AND the needle-menu path on an instance that has both files.
    """
    have = {getattr(p, "_probe").name for p in probes
            if getattr(p, "_probe", None) is not None}
    out = list(probes)
    for p in extra:
        meta = getattr(p, "_probe", None)
        if meta is None or meta.name in have:
            continue
        have.add(meta.name)
        out.append(p)
    return out


def derived_probes(instance_dir: str,
                   observations: Optional[Dict[str, Dict]] = None,
                   snapshot_ts: Optional[float] = None) -> List[Callable]:
    """Load derived.json and turn each metric into a routable probe.

    Pass `observations` (what `reason` just observed) to evaluate against fresh
    numbers. WITHOUT them the metrics are built from the STORED snapshot in
    derived_snapshot.json — which costs zero probe calls, so `load_instance` may
    append these on every ask without firing anything. A metric with no
    snapshot at all still routes, and refuses with the refresh command.
    """
    from .derived import as_probe, load as load_derived, load_snapshot

    metrics = load_derived(os.path.join(instance_dir, DERIVED_FILE))
    if not metrics:
        return []
    if observations is None:
        observations, snapshot_ts = load_snapshot(instance_dir)
    out = []
    for m in metrics:
        if m.shadow is not None:
            # SHADOW MODE: the metric exists and is evaluated, but does not
            # serve traffic until it promotes (loop.shadow_promote).
            continue
        p = as_probe(m, observations, snapshot_ts)
        if p is not None:
            out.append(p)
    return out


def observe(instance_dir: str,
            module_names: Optional[List[str]] = None) -> Dict[str, Dict]:
    """Call every probe once and record its output.

    This is what makes the closed inventory TRUE: every id a model may choose
    comes from something a probe really returned.

    Handles BOTH instance shapes — a classic needle menu, and a generated
    `probes.py`. The menu path is tried first because it is the only one that
    can be read without importing the data layer.
    """
    from .derived import is_derived
    from .reasoning import observations_from

    probes = probes_from_menu(instance_dir, module_names)
    if not probes:
        from ._cmd._common import load_instance
        try:
            probes = list(load_instance(instance_dir).probes)
        except SystemExit:
            return {}
    return observations_from([p for p in probes if not is_derived(p)])


def load_menu_instance(instance_dir: str,
                       errors: Optional[Dict[str, str]] = None,
                       role: Optional[str] = None):
    """Build an `Instance` from a needle_menu.json directory.

    Pass `errors` (a dict) to collect why a module failed to import — the
    caller should surface it, because "menu names do not match functions"
    and "bridge.py raised ImportError" look identical from the outside.
    """
    from .instance import Instance

    probes = probes_from_menu(instance_dir, errors=errors)
    if not probes:
        return None
    probes = dedup_probes(probes, derived_probes(instance_dir))
    if role:
        from ._cmd._common import _apply_role, _load_acl
        acl = _load_acl(instance_dir)
        if role in acl.get("roles", {}):
            probes = _apply_role(probes, acl["roles"][role], role)
    name = os.path.basename(os.path.abspath(instance_dir).rstrip(os.sep))
    return Instance(name=name, probes=probes, state_dir=instance_dir)
