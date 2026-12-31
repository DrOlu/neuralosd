"""Shared helpers for neuralosd CLI commands."""
import importlib.util
import json
import os
import sys
from typing import Any, Dict, List, Optional


# Every directory an instance was EVER loaded from (this process). A probe
# exec's `import bridge` binds whatever "bridge" sits in sys.modules — after
# several loads that is a PREVIOUS instance's bridge, answering from the
# wrong data file. Purging all instance-dir modules before every load keeps
# each instance's data layer its own.
_INSTANCE_DIRS = set()


def _purge_instance_modules():
    for mname, m in list(sys.modules.items()):
        if mname.startswith("neuralosd_inst_"):
            continue
        f = getattr(m, "__file__", None)
        if f:
            d = os.path.dirname(os.path.realpath(f))
            if d in _INSTANCE_DIRS:
                sys.modules.pop(mname, None)


# Missing-module -> (human label, pip package). Used to turn a bare
# "No module named 'pymysql'" into an actionable message. A probe's data
# layer may import any of these lazily at call time.
_MODULE_HINTS = {
    "pymysql": ("the MySQL driver", "pymysql"),
    "MySQLdb": ("the MySQL driver (mysqlclient)", "mysqlclient"),
    "mysql": ("the MySQL connector", "mysql-connector-python"),
    "psycopg2": ("the PostgreSQL driver", "psycopg2-binary"),
    "psycopg": ("the PostgreSQL driver", "psycopg[binary]"),
    "pyodbc": ("the ODBC / SQL Server driver", "pyodbc"),
    "oracledb": ("the Oracle driver", "oracledb"),
    "cx_Oracle": ("the Oracle driver", "cx_Oracle"),
    "sqlalchemy": ("SQLAlchemy", "sqlalchemy"),
    "pandas": ("pandas", "pandas"),
    "openpyxl": ("the Excel reader", "openpyxl"),
    "requests": ("the HTTP client", "requests"),
    "boxlite": ("the BoxLite sandbox backend", "boxlite"),
    "microsandbox": ("the Microsandbox backend", "microsandbox"),
    "needle": ("the on-device neuralOS model", "neuralos"),
    "pydantic": ("Pydantic", "pydantic"),
}


def _is_frozen() -> bool:
    """True inside a Nuitka / PyInstaller standalone build."""
    if getattr(sys, "frozen", False):
        return True
    try:
        return bool(__compiled__)  # type: ignore[name-defined]  # noqa: F821
    except NameError:
        return False


def _missing_module_help(missing: str, source: str) -> str:
    root = (missing or "").split(".")[0] or "<unknown>"
    hint = _MODULE_HINTS.get(root)
    out = [f"error: {source} needs the Python module '{missing}',",
           "       which is not available in this environment.", ""]
    if _is_frozen():
        out += [
            "You are running the standalone binary. It embeds the neuralosd",
            "framework, the docs, the skills, pydantic and the on-device model —",
            "but a frozen binary is sealed: you cannot pip install into it.",
            "",
        ]
    if hint:
        label, pkg = hint
        out += [f"'{missing}' is {label}. Install it where neuralosd can see it:",
                "", f"    pip install {pkg}"]
        if root in ("boxlite", "microsandbox", "needle"):
            out.append("    pip install 'neuralosd[all]'      # everything at once")
    else:
        out += ["Install the missing module:", "", f"    pip install {root}"]
    out += ["", "Or switch to the full install:  pip install 'neuralosd[all]'",
            "See:  neuralosd docs usage"]
    if _is_frozen():
        out += ["",
                f"Or provision a sidecar so this binary can use {root} from the",
                f"host Python:  neuralosd sidecar --setup --with {root}"]
    return "\n".join(out)


def _load_menu_instance(instance_dir: str, with_model: bool = False,
                        role: Optional[str] = None):
    """Load a classic needle-menu instance (menu JSON + callables)."""
    from ..menu_adapter import load_menu_instance

    errors: Dict[str, str] = {}
    inst = load_menu_instance(instance_dir, errors=errors, role=role)
    if inst is None:
        msg = (f"error: {instance_dir}/needle_menu.json declares no probe that a "
               f"callable actually backs\n"
               f"hint: the menu names must match functions in bridge.py or "
               f"instance.py in the same directory")
        # An import failure inside bridge.py/instance.py looks exactly like a
        # name mismatch from the outside — surface it, or the user debugs the
        # wrong thing (e.g. a frozen Windows binary missing the sqlite3 DLL).
        if errors:
            detail = "\n".join(f"  {mod}.py: {err}" for mod, err in sorted(errors.items()))
            msg += ("\n\nmodule import failures (the real cause, most likely):\n"
                    f"{detail}")
        raise SystemExit(msg)
    # Menu-lifted probes get the SAME sidecar machinery as probes.py probes:
    # without this, a classic-layout instance (needle_menu.json + bridge.py)
    # had no call-time ModuleNotFoundError retry at all — the wrapper is what
    # turns a lazy helper import into a sidecar delegation (v2.0.4 gap).
    inst.probes = _maybe_redirect_tier_sidecar(inst.probes, instance_dir)
    inst.probes = _wrap_with_sidecar_fallback(inst.probes, instance_dir)
    if with_model:
        inst.router.model_fallback = _build_model_fallback(inst.probes)
    return inst


def _load_acl(instance_dir):
    path = os.path.join(instance_dir, "acl.json")
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (ValueError, OSError):
        return {}


def _apply_role(probes, spec, role):
    allow = spec.get("allow")
    if allow is not None:
        probes = [p for p in probes
                  if getattr(p, "_probe", None) is None
                  or getattr(p, "_probe").name in set(allow)]
    if not probes:
        raise SystemExit(f"error: role {role!r} allows no probes — an empty "
                         f"menu cannot serve")
    row_filter = spec.get("row_filter") or {}
    if row_filter.get("column"):
        probes = [_cage_rows(p, row_filter) for p in probes]
    return probes


def _cage_rows(p, row_filter):
    """Wrap a probe so its served ROWS respect the role's filter. Structured
    results (lists of dicts, and dicts carrying a "rows" list) are filtered;
    scalars pass — the filter is about WHOSE rows, not the number."""
    def caged(*args, **kwargs):
        res = p(*args, **kwargs)
        return _filter_rows(res, row_filter)
    meta = getattr(p, "_probe", None)
    if meta is not None:
        import copy
        meta = copy.copy(meta)
        meta.function = caged
    caged._probe = meta
    caged.__name__ = getattr(p, "__name__", "caged")
    return caged


def _filter_rows(res, row_filter):
    col = row_filter.get("column")
    allowed = set(row_filter.get("in") or [])

    def keep(r):
        if not isinstance(r, dict):
            return True
        v = r.get(col)
        return v is None or str(v) in allowed

    if isinstance(res, list):
        return [r for r in res if keep(r)]
    if isinstance(res, dict):
        out = dict(res)
        for key in ("rows",):
            if isinstance(out.get(key), list):
                filtered = [r for r in out[key] if keep(r)]
                out[key] = filtered
                # a caged view must be SELF-CONSISTENT: if the probe
                # reported a count next to its rows, the count describes
                # the role's rows now — leaving the old number would tell
                # the role "1 row" and "count: 2" at the same time
                if "count" in out and isinstance(out.get("count"),
                                                 (int, float)):
                    out["count"] = len(filtered)
        return out
    return res


def _mothballed_names(instance_dir):
    path = os.path.join(instance_dir, "mothballed.json")
    if not os.path.isfile(path):
        return []
    try:
        with open(path, encoding="utf-8") as fh:
            return list(json.load(fh).get("names", []))
    except (ValueError, OSError):
        return []


def load_instance(instance_dir: str, with_model: bool = False,
                  router_overrides: Optional[Dict[str, Any]] = None,
                  role: Optional[str] = None,
                  observations_override=None,
                  model_provider: Optional[str] = None,
                  plugin_dirs: Optional[List[str]] = None):
    """Load an :class:`~neuralosd.instance.Instance` from a directory.

    Resolution order:
      1. ``<dir>/probes.py``                    -> single instance in ``dir``
      2. exactly one ``<dir>/*/probes.py``       -> that sub-instance
      3. ``<dir>/needle_menu.json``              -> a classic needle-menu instance
      4. otherwise raise SystemExit with a helpful message

    The instance dir is added to ``sys.path`` so sibling modules
    (``bridge.py``, ``models.py``) import normally. Probes come from a
    module-level ``PROBES`` list, falling back to every ``@probe``-decorated
    function in the module.

    Derived metrics from ``derived.json`` are appended to the probes in both
    cases, so a metric the reasoning loop has installed is routable immediately.
    """
    from ..instance import Instance

    instance_dir = os.path.abspath(os.path.expanduser(instance_dir))
    probes_py = os.path.join(instance_dir, "probes.py")

    if not os.path.isfile(probes_py):
        if not os.path.isdir(instance_dir):
            raise SystemExit(f"error: instance dir not found: {instance_dir}")
        subs = [d for d in sorted(os.listdir(instance_dir))
                if os.path.isfile(os.path.join(instance_dir, d, "probes.py"))]
        if len(subs) == 1:
            instance_dir = os.path.join(instance_dir, subs[0])
            probes_py = os.path.join(instance_dir, "probes.py")
        elif subs:
            raise SystemExit(
                f"error: {instance_dir} contains multiple instances "
                f"({', '.join(subs)}); pass one of them explicitly")
        else:
            # Not a generated instance. It may be a classic needle-menu
            # instance (the chinook layout), which carries the same declaration
            # in JSON instead of in @probe decorators.
            if os.path.isfile(os.path.join(instance_dir, "needle_menu.json")):
                inst = _load_menu_instance(instance_dir, with_model, role=role)
                from ..plugins.loader import apply_to_instance
                apply_to_instance(inst, instance_dir,
                                  model_provider=model_provider,
                                  plugin_dirs=plugin_dirs)
                inst._plugin_dirs = list(plugin_dirs) if plugin_dirs else None
                inst._model_provider = model_provider
                return inst
            raise SystemExit(
                f"error: no probes.py or needle_menu.json found in {instance_dir}\n"
                "hint: create one with `neuralosd init --source <file> --name <n>`"
                " (it lands in ~/neuralos-instances/<n>)"
                " or point --instance-dir at an instance directory")

    name = os.path.basename(instance_dir.rstrip("/")) or "instance"

    try:
        probes = _load_probes_in_process(probes_py, instance_dir, name)
    except ModuleNotFoundError as e:
        # A probe (or its bridge) imports a driver/model this environment
        # does not have. Before giving up, try the sidecar: a host-Python
        # helper where arbitrary libraries CAN be installed.
        probes = _probes_via_sidecar_or_die(
            instance_dir, name, probes_py, getattr(e, "name", ""))
    except SystemExit:
        raise
    except Exception as e:  # noqa: BLE001
        raise SystemExit(f"error: failed to load {probes_py}: {e}") from e

    # Probes explicitly declared tier="sidecar" run in the host Python even
    # when the instance loaded fine here (e.g. to use a library the frozen
    # binary lacks while everything else stays in-process).
    probes = _maybe_redirect_tier_sidecar(probes, instance_dir)

    # Derived metrics from derived.json are appended on BOTH paths, so a metric
    # the reasoning loop has installed is routable immediately. They are built
    # from the STORED observation snapshot — zero probe calls here. Loading must
    # never fire a probe: they may be slow, remote or rate-limited, and this
    # runs on every single ask.
    from ..menu_adapter import (dedup_probes, derived_probes as _derived_probes)
    probes = dedup_probes(probes, _derived_probes(
        instance_dir, observations=observations_override))

    # RBAC (v2.4.0): a role limits the probe allow-list and cages the served
    # rows. No acl.json / no role = today's behaviour, unchanged.
    acl = _load_acl(instance_dir)
    if role and role in acl.get("roles", {}):
        probes = _apply_role(probes, acl["roles"][role], role)

    # MENU HYGIENE (v2.3.0): mothballed probes are kept on disk but demoted
    # from the menu. The filter never empties the menu — a mute instance is
    # worse than a stale one.
    mothballed = set(_mothballed_names(instance_dir))
    if mothballed:
        kept = [p for p in probes
                if getattr(p, "_probe", None) is None
                or getattr(p, "_probe").name not in mothballed]
        if kept:
            probes = kept


    # A probe's dependency is often imported INSIDE the function, so a missing
    # library shows up at CALL time, not load time — the module imports fine
    # and the failure would otherwise be swallowed into an error envelope
    # (a false negative: never delegated). Wrap every locally-run probe so a
    # call-time ModuleNotFoundError retries in the sidecar.
    probes = _wrap_with_sidecar_fallback(probes, instance_dir)

    model_fallback = _build_model_fallback(probes) if with_model else None
    inst = Instance(name=name, probes=probes,
                    model_fallback=model_fallback, state_dir=instance_dir)
    for key, value in (router_overrides or {}).items():
        if hasattr(inst.router, key):
            setattr(inst.router, key, value)

    from ..plugins.loader import apply_to_instance
    apply_to_instance(inst, instance_dir, model_provider=model_provider,
                      plugin_dirs=plugin_dirs)
    inst._plugin_dirs = list(plugin_dirs) if plugin_dirs else None
    inst._model_provider = model_provider
    return inst


def _wrap_with_sidecar_fallback(probes, instance_dir):
    """Retry a probe in the sidecar when its (lazy) import is missing here.

    The sidecar is started lazily — only on the first call that actually needs
    it — so instances whose dependencies are all present never pay for a
    subprocess.
    """
    holder = {"client": None, "tried": False}

    def client():
        if not holder["tried"]:
            holder["tried"] = True
            from ..sidecar_client import (SidecarClient, SidecarError,
                                          sidecar_command)
            if sidecar_command():
                try:
                    holder["client"] = SidecarClient(instance_dir).start()
                except SidecarError:
                    holder["client"] = None
        return holder["client"]

    out = []
    for fn in probes:
        meta = getattr(fn, "_probe", None)
        if meta is None or getattr(fn, "_sidecar_backed", False) \
                or getattr(fn, "_derived", False):
            # Already a forwarding stub, or a derived metric: pure computation
            # over a stored snapshot, with no import to retry. Wrapping one in
            # a fresh function would silently drop its markers — which is how
            # `_derived` was lost and the metric stopped being recognisable.
            out.append(fn)
            continue
        out.append(_make_fallback_probe(fn, meta, client))
    return out


def _make_fallback_probe(fn, meta, client):
    def wrapper(**kwargs):
        try:
            return fn(**kwargs)
        except ModuleNotFoundError as e:
            c = client()
            if c is None:
                raise SystemExit(_missing_module_help(
                    getattr(e, "name", "") or "<unknown>",
                    f"probe '{meta.name}'"))
            return c.call(meta.name, kwargs)

    wrapper.__name__ = meta.name
    wrapper._probe = meta
    meta.function = wrapper
    # Preserve any marker the original carried. Dropping one is how a derived
    # metric became indistinguishable from a quantity probe.
    for attr in ("_derived", "_sidecar_backed"):
        if hasattr(fn, attr):
            setattr(wrapper, attr, getattr(fn, attr))
    return wrapper


def _load_probes_in_process(probes_py, instance_dir, name):
    """Import probes.py here. Raises ModuleNotFoundError when a probe's
    dependency is missing (the caller may then fall back to the sidecar)."""
    if instance_dir not in sys.path:
        sys.path.insert(0, instance_dir)
    _purge_instance_modules()
    modname = f"neuralosd_inst_{name}"
    spec = importlib.util.spec_from_file_location(modname, probes_py)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[modname] = mod
    before = frozenset(sys.modules)
    # Compile the CURRENT source directly instead of SourceFileLoader's
    # bytecode cache: an edit within the same mtime second and the same file
    # size can otherwise execute a stale __pycache__ copy (and the code_hash
    # fingerprint would say the code changed while the old function runs).
    with open(probes_py, "rb") as _fh:
        _source = importlib.util.decode_source(_fh.read())
    exec(compile(_source, probes_py, "exec"), mod.__dict__)

    # An instance's sibling modules (bridge.py, models.py, ...) import under
    # BARE names, so the second instance loaded in one process would silently
    # reuse the FIRST instance's bridge and answer from the wrong data file
    # (a sqlite ledger counted through a CSV bridge from another tmp dir).
    # Drop the modules this exec freshly imported from the instance dir: the
    # loaded probes keep their references via their module globals, so
    # nothing that already loaded can break.
    for mname, m in list(sys.modules.items()):
        if mname in before or mname == modname:
            continue
        f = getattr(m, "__file__", None)
        if f and os.path.dirname(os.path.realpath(f)) == \
                os.path.realpath(instance_dir):
            del sys.modules[mname]

    _INSTANCE_DIRS.add(os.path.realpath(instance_dir))
    probes = list(getattr(mod, "PROBES", []))
    if not probes:
        probes = [v for v in vars(mod).values()
                  if callable(v) and hasattr(v, "_probe")]
    if not probes:
        raise SystemExit(
            f"error: {probes_py} defines no probes.\n"
            "hint: add `PROBES = [my_probe, ...]` or decorate functions "
            "with @probe(...)")
    return probes


def _probes_via_sidecar_or_die(instance_dir, name, probes_py, missing):
    """Build sidecar-backed probes, or exit with the actionable message."""
    from ..sidecar_client import SidecarClient, SidecarError, sidecar_command

    if not sidecar_command():
        raise SystemExit(_missing_module_help(missing, probes_py))
    try:
        client = SidecarClient(instance_dir).start()
        metas = client.menu()
    except SidecarError as e:
        msg = _missing_module_help(missing, probes_py)
        raise SystemExit(
            f"{msg}\n\nthe sidecar was found but failed: {e}\n"
            "(the sidecar runs in the HOST python — install the missing "
            "library there, e.g. `pip install " + (missing or "<lib>") + "`)")
    return _stubs_from_menu(metas, client)


def _stubs_from_menu(metas, client):
    """Turn a sidecar menu into probe functions that forward their calls."""
    from ..probe import ProbeMeta

    out = []
    for m in metas:
        def make(meta):
            def fn(**kwargs):
                return client.call(meta["name"], kwargs)
            fn.__name__ = meta["name"]
            fn._probe = ProbeMeta(
                name=meta["name"],
                description=meta.get("description", ""),
                triggers=list(meta.get("triggers") or []),
                args=dict(meta.get("args") or {}),
                pii=list(meta.get("pii") or []),
                conf_gate=meta.get("conf_gate"),
                tier=meta.get("tier") or "sidecar",
                confirm=bool(meta.get("confirm")),
                function=None,
            )
            fn._probe.function = fn
            fn._sidecar_backed = True   # already delegates; don't re-wrap
            return fn
        out.append(make(m))
    return out


def _maybe_redirect_tier_sidecar(probes, instance_dir):
    """Replace tier="sidecar" probes with forwarding stubs (needs a sidecar)."""
    wanted = [p for p in probes
              if getattr(getattr(p, "_probe", None), "tier", None) == "sidecar"]
    if not wanted:
        return probes
    from ..sidecar_client import SidecarClient, SidecarError, sidecar_command
    if not sidecar_command():
        raise SystemExit(
            "error: this instance has probes with tier=\"sidecar\", but no "
            "sidecar was found.\n"
            "hint: pip install neuralosd   (provides the neuralosd-sidecar "
            "command) or set $NEURALOSD_SIDECAR")
    try:
        client = SidecarClient(instance_dir).start()
        metas = {m["name"]: m for m in client.menu()}
    except SidecarError as e:
        raise SystemExit(f"error: sidecar unavailable for tier=\"sidecar\" "
                         f"probes: {e}")

    names = {p._probe.name for p in wanted}
    stubs = {p._probe.name: p for p in _stubs_from_menu(
        [metas[n] for n in names if n in metas], client)}
    out = []
    for p in probes:
        out.append(stubs.get(p._probe.name, p))
    return out


def _build_model_fallback(probes):
    """Model fallback using the on-device neuralOS/needle model.

    Only called when the caller explicitly asked for it (``--model``). If the
    model runtime is missing, this is a hard error — the user asked for the
    model and silently ignoring it would be worse than failing.
    """
    try:
        import needle  # noqa: F401
    except ModuleNotFoundError as e:
        raise SystemExit(_missing_module_help(
            getattr(e, "name", "needle") or "needle", "the --model flag"))

    def _fallback(question, metas):
        # Imported lazily so needle (and the model) load only if the fallback
        # is genuinely reached. Engine errors deliberately propagate: the
        # user asked for the model, so silently degrading would be worse.
        from .model_bridge import model_ask
        return model_ask(question, metas)
    return _fallback