"""Bridge from the @probe menu to the on-device neuralOS (needle) model.

The model is a **fallback router**, never the primary path. Lexical retrieval
and deterministic argument extraction run first; only when they cannot produce
an answer is the model asked. It then chooses among the instance's *real*
probes and fills their arguments. The probe itself still executes in the data
layer, so the answer stays verified — the model routes, it does not invent.

Notes learned from the live engine (needle 3.10):

* ``function_calls`` is **empty even on success** — the answer is in
  ``results``, so gate on that and never on ``function_calls``.
* ``results`` are JSON *strings*, one per tool call. They must be parsed.
* Because ``function_calls`` is empty we cannot read which probe ran from the
  envelope, so the wrapper records the calls itself.
* Loading a ``Needle`` engine is expensive (model + tool index), so engines are
  cached per tool-set and reused across questions.
* The engine keeps every turn of its conversation. Questions are independent,
  so the conversation is cleared with ``reset()`` before each run — otherwise
  earlier questions bleed into later ones and the model's own warning fires
  after four turns ("unrelated queries lose accuracy and confidence").
* ``ThreadingHTTPServer`` can serve concurrent asks, and the engine is not
  thread-safe, so runs are serialised with a lock.
"""
import collections
import inspect
import json
import os
import threading
from typing import Any, Dict, List, Optional

from ..probe import InvalidArgumentsError, normalize_args

__all__ = ["model_ask", "clear_cache"]

# The probe's docstring promises "results must be small (row cap)"; the model
# context is the place where that promise matters most — a 50k-row list sent
# back as tool output does not fit the 121M selector's window and silently
# truncates in the engine. Cap it here, visibly, with a smaller default than
# the answer cap: the model only needs enough rows to know what it got.
MODEL_MAX_ROWS = 50

# cache key -> {"engine": Needle, "called": [names], "invalid": [...],
#               "order": [names]}
#
# Bounded: each entry pins a loaded 121M engine, and a long-lived `serve
# --model` that sees menu edits would otherwise accumulate one engine per
# menu version for the life of the process. Four is enough for the normal
# case (one instance, a menu edit or two) and small enough to bound memory.
_CACHE: "collections.OrderedDict[Any, Dict[str, Any]]" = \
    collections.OrderedDict()
MODEL_CACHE_MAX = 4

# The needle engine is NOT thread-safe — not merely its inference: building
# two engines on two threads segfaults the process (reproduced live: six
# parallel /ask calls against `serve --model` killed the server, while the
# deterministic path stayed healthy). Serialising only run() was not enough,
# so ALL model work — construction included — sits behind one lock. The model
# is a fallback, so serialising it costs little and the deterministic path
# remains fully concurrent.
_MODEL_LOCK = threading.RLock()


def clear_cache():
    """Drop cached engines (closing them). Used by tests and after menu edits."""
    with _MODEL_LOCK:
        items = list(_CACHE.values())
        _CACHE.clear()
        for item in items:
            try:
                item["engine"].close()
            except Exception:  # noqa: BLE001
                pass


def _model_max_rows() -> int:
    """Rows a tool result may show the model (NEURALOSD_MODEL_MAX_ROWS)."""
    try:
        limit = int(os.environ.get("NEURALOSD_MODEL_MAX_ROWS", "")
                    or MODEL_MAX_ROWS)
    except (TypeError, ValueError):
        limit = MODEL_MAX_ROWS
    return max(1, limit)


def cap_model_rows(value, limit: int):
    """Truncate long lists anywhere in a tool result, with a visible marker.

    Recursive because a probe result is usually a digest dict with a rows list
    inside it. The marker is a dict at the END of the list, not a wrapper, so
    the model still sees a plain array it can count — and it says what was
    dropped, so a capped answer cannot be mistaken for a complete one.
    """
    if isinstance(value, list):
        kept = [cap_model_rows(item, limit) for item in value[:limit]]
        if len(value) > limit:
            kept.append({"_truncated": True,
                         "rows_total": len(value),
                         "rows_returned": limit,
                         "note": "tool result capped; ask for a narrower "
                                 "slice (a filter or period) for the rest"})
        return kept
    if isinstance(value, dict):
        return {k: cap_model_rows(v, limit) for k, v in value.items()}
    return value


def _as_json(value) -> str:
    return json.dumps(cap_model_rows(value, _model_max_rows()), default=str)


def _parse(raw):
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {"text": raw}
    return raw


def _key(metas) -> tuple:
    """Identify a tool-set so an engine can be reused across questions.

    The argument SPECS are part of the key, not just their names: the engine
    is built with the tool schemas, so a menu edit that widens an enum or
    changes a pattern must build a new engine. Keying on names alone kept
    serving the old schema for the life of the process.
    """
    return tuple((m.name,
                  tuple(m.triggers or ()),
                  tuple(sorted(
                      (a, json.dumps(s, sort_keys=True, default=str))
                      for a, s in (m.args or {}).items())))
                 for m in metas)


def _cache_max() -> int:
    try:
        return max(1, int(os.environ.get("NEURALOSD_MODEL_CACHE_MAX", "")
                          or MODEL_CACHE_MAX))
    except (TypeError, ValueError):
        return MODEL_CACHE_MAX


def _evict(limit: int) -> None:
    """Close and drop least-recently-used engines until the cache fits.

    Caller must hold ``_MODEL_LOCK``. Closing an evicted engine is safe here
    because every run is serialised by the same lock.
    """
    while len(_CACHE) > limit:
        _key_, entry = _CACHE.popitem(last=False)
        try:
            entry["engine"].close()
        except Exception:  # noqa: BLE001 — eviction must not fail a request
            pass


def _arg_defaults(meta) -> Dict[str, bool]:
    """argname -> whether the CALLABLE gives it a default."""
    fn = getattr(meta, "function", None)
    if fn is None:
        return {}
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return {}
    return {n: p.default is not p.empty for n, p in sig.parameters.items()}


def _declared_signature(meta):
    """The probe's DECLARED arguments as an inspect.Signature.

    Kept alongside `_needle_tool` so the wrapper is honest under
    introspection: `inspect.signature(tool)` names the menu's arguments, not
    the blind `(**kwargs)` of the lifting wrapper.
    """
    defaults = _arg_defaults(meta)
    params = []
    for name, spec in (meta.args or {}).items():
        if not isinstance(spec, dict):
            continue
        required = spec.get("required", True) and not defaults.get(name, False)
        default = (inspect.Parameter.empty if required
                   else spec.get("default"))
        kind = spec.get("type")
        annotation = (int if kind in ("integer", "int")
                      else float if kind in ("number", "float")
                      else bool if kind == "boolean" else str)
        params.append(inspect.Parameter(
            name, inspect.Parameter.KEYWORD_ONLY,
            default=default, annotation=annotation))
    return inspect.Signature(params) if params else None


def _tool_schema(meta) -> Dict[str, Any]:
    """The needle tool schema, built from the probe's DECLARATION.

    Building it from the wrapped callable's signature was blind for every
    classic needle-menu instance: `menu_backed_probes` wraps each callable in
    `def wrapper(**kwargs)`, so `build_schema` saw no properties and the
    121M selector had to GUESS argument names, enums and patterns that the
    menu already declared. The declaration is the contract the router routes
    and extracts against; the model deserves the same one.

    `values`/`enum` become a JSON-Schema `enum` on a string type, a `pattern`
    type becomes `string` + `pattern`, and `min`/`max` become
    `minimum`/`maximum` — exactly what needle uses to drive generation.
    """
    defaults = _arg_defaults(meta)
    props, required = {}, []
    for name, spec in (meta.args or {}).items():
        if not isinstance(spec, dict):
            continue
        values = spec.get("values")
        if values is None:
            values = spec.get("enum")
        kind = spec.get("type")
        schema: Dict[str, Any] = {}
        if values is not None:
            schema["type"] = kind if kind in ("integer", "number", "boolean") \
                else "string"
            schema["enum"] = list(values)
        elif kind in ("integer", "int"):
            schema["type"] = "integer"
        elif kind in ("number", "float"):
            schema["type"] = "number"
        elif kind == "boolean":
            schema["type"] = "boolean"
        else:
            schema["type"] = "string"
        if spec.get("pattern"):
            schema["pattern"] = spec["pattern"]
        if spec.get("min") is not None:
            schema["minimum"] = spec["min"]
        if spec.get("max") is not None:
            schema["maximum"] = spec["max"]
        if spec.get("description"):
            schema["description"] = spec["description"]
        if "default" in spec:
            schema["default"] = spec["default"]
        props[name] = schema
        if spec.get("required", True) and not defaults.get(name, False):
            required.append(name)
    parameters: Dict[str, Any] = {"type": "object", "properties": props}
    if required:
        parameters["required"] = required
    return {"name": meta.name,
            "description": meta.description or meta.name,
            "triggers": list(meta.triggers or []),
            "parameters": parameters}


def _declared_value(spec, question: str):
    """The value THIS argument's own declaration names in the question.

    `extract_args` refuses the whole probe when a menu marks an argument
    required but the callable defaults it, so a period the pattern clearly
    carries ("2025") never reached the hybrid. Here each argument stands on
    its own: an enum value it names, else a pattern span it matches.
    """
    from ..router import match_enum_value
    pattern = spec.get("pattern")
    if pattern:
        import re
        try:
            found = re.search(pattern, question)
        except re.error:
            found = None
        if found:
            # Pattern FIRST, and the FULL match: it copies the span
            # ("november 2025"), while the enum can only name a value
            # ("november") and silently drops the year the user wrote. Taking
            # group(1) instead would keep only the month and lose the rest.
            return found.group(0).strip()
    values = spec.get("values")
    if values is None:
        values = spec.get("enum")
    if values:
        return match_enum_value(list(values), question)
    return None


def _hybrid_args(meta, kwargs: Dict[str, Any], question: str) -> Dict[str, Any]:
    """Deterministic extraction wins where it is GROUNDED in the question.

    The engine fills arguments from what it can see; the deterministic
    extractor already parses the question with the declared pattern. On a
    menu where a period pattern carries the year, the engine emitted
    "year to date" for "total sales for 2025" while `extract_args` saw
    "2025". The model picks the PROBE; the extractor fills what it can prove:

    * a deterministic value that appears in the question replaces a model
      value that does not (the model invented it);
    * a longer deterministic span replaces a model value it contains (the
      engine dropped the year: "november 2025" over "november");
    * optional defaults the extractor fills are never substituted — they are
      not evidence from the question.

    Anything ambiguous keeps the model's choice, so the engine still owns
    what it alone can infer.
    """
    if not question:
        return kwargs
    try:
        from ..router import extract_args
        det = extract_args(meta, question)
    except Exception:  # noqa: BLE001 — extraction is an optimisation, not a gate
        det = None
    det = det or {}
    ql = question.lower()
    merged = dict(kwargs)
    for name in (meta.args or {}):
        dval = det.get(name)
        spec = (meta.args or {}).get(name) or {}
        if isinstance(spec, dict):
            # Per-argument fallback: the declaration may name a LONGER span
            # than extract_args (its enum branch returns "november" while the
            # pattern sees "november 2025"), so prefer the declared span.
            span = _declared_value(spec, question)
            if span is not None and (dval is None
                                     or len(str(span)) > len(str(dval))):
                dval = span
        if dval is None:
            continue
        mval = merged.get(name)
        if mval is not None and dval == mval:
            continue
        ds = str(dval).strip().lower()
        ms = str(mval).strip().lower() if mval is not None else ""
        if not ds or ds not in ql:
            continue           # not grounded: an extractor default
        if mval is None or (ms and ms not in ql) or (ms and ms in ds):
            merged[name] = dval
    return merged


def _wrap_probe(meta, called: List[str],
                invalid: Optional[List[Dict[str, Any]]] = None,
                order: Optional[List[str]] = None,
                holder: Optional[Dict[str, Any]] = None):
    """Expose one probe as a callable tool, recording that the model used it.

    Arguments are validated against the probe's declaration BEFORE the probe
    runs. A model-generated call used to reach the function unchecked, so an
    unknown keyword surfaced as ``TypeError: unexpected keyword`` — prose, not
    a structured refusal — and a missing required argument could reach a data
    layer that defaults it into a DIFFERENT question. An invalid call is
    recorded and reported back to the model as data so it may retry; if the
    run ends with no successful call, model_ask raises InvalidArgumentsError
    and the router refuses with a typed reason.

    `order` records every attempt (valid or not) in call order, so result
    attribution survives an invalid call that never ran a probe. `holder`
    carries the question being answered: the hybrid resolver needs it, and
    engine runs are serialised under the model lock, so one slot is enough.
    """
    fn = getattr(meta, "function", None)
    if fn is None:
        return None
    if invalid is None:
        invalid = []
    if order is None:
        order = []
    if holder is None:
        holder = {}

    def call(**kwargs):
        order.append(meta.name)
        kwargs = _hybrid_args(meta, kwargs, str(holder.get("question") or ""))
        kwargs, errors = normalize_args(meta, kwargs, lenient=True)
        if errors:
            invalid.append({"probe": meta.name,
                            "arguments": kwargs,
                            "errors": errors})
            return _as_json({"error":
                             "invalid_arguments: " + "; ".join(errors),
                             "_invalid": True, "_tool": meta.name})
        called.append(meta.name)
        try:
            out = fn(**kwargs)
        except Exception as e:  # noqa: BLE001 — surfaced to the model as data
            out = {"error": f"{type(e).__name__}: {e}"}
        return _as_json(out)

    call.__name__ = meta.name
    call.__doc__ = meta.description or meta.name
    # The declaration, not the wrapper's blind (**kwargs) signature.
    call._needle_tool = _tool_schema(meta)
    sig = _declared_signature(meta)
    if sig is not None:
        call.__signature__ = sig
    call._neuralosd_probe = meta.name
    return call


def _get_engine(metas):
    """Build (once per tool-set) or reuse a needle engine.

    Caller must hold ``_MODEL_LOCK``.
    """
    import needle

    key = _key(metas)
    hit = _CACHE.get(key)
    if hit:
        _CACHE.move_to_end(key)      # LRU: a hit is a recent use
        return hit

    called: List[str] = []
    invalid: List[Dict[str, Any]] = []
    order: List[str] = []
    holder: Dict[str, Any] = {}
    tools = []
    for m in metas:
        # The wrapper carries its own `_needle_tool` (built from the probe
        # declaration). `needle.tool(...)` would REBUILD the schema from the
        # wrapper's signature and throw it away — the empty-schema bug.
        c = _wrap_probe(m, called, invalid, order, holder)
        if c is None:
            continue
        tools.append(c)
    if not tools:
        return None

    entry = {"engine": needle.Needle(tools=tools), "called": called,
             "invalid": invalid, "order": order, "holder": holder}
    _CACHE[key] = entry
    _evict(_cache_max())
    return entry


def model_ask(question: str, metas, max_steps: int = 8,
              max_new_tokens: int = 512) -> Optional[List[Dict[str, Any]]]:
    """Ask the on-device model to route ``question`` over ``metas``.

    Returns a list of result dicts (each tagged with ``_tool``) or ``None``
    when the model produced no tool result. Raises ``RuntimeError`` only when
    the engine itself reports an error.
    """
    # Never expose a write or confirm-gated probe as a model tool: the model
    # wrapper calls the probe function directly, so offering one here would
    # bypass the router's plan/confirmation gate.
    metas = [m for m in (metas or [])
             if getattr(m, "function", None) is not None
             and not getattr(m, "write", False)
             and not getattr(m, "confirm", False)]
    if not metas:
        return None

    # One lock for the whole interaction: build, run and read-back.
    with _MODEL_LOCK:
        entry = _get_engine(metas)
        if entry is None:
            return None
        engine, called = entry["engine"], entry["called"]
        called.clear()
        entry["invalid"].clear()
        entry["order"].clear()
        entry["holder"]["question"] = question
        engine.reset()     # independent questions: drop earlier turns
        out = engine.run(question, max_steps=max_steps,
                         max_new_tokens=max_new_tokens)
        calls = list(called)
        order = list(entry["order"])
        bad = list(entry["invalid"])

    if not isinstance(out, dict):
        return None
    if out.get("error"):
        raise RuntimeError(f"on-device model error: {out['error']}")
    if bad and not calls:
        # Every executed call was invalid. The model does not get to retry
        # forever inside one run, and a refusal with the argument detail is
        # more useful than the TypeError the function would have raised.
        raise InvalidArgumentsError(bad)
    if not out.get("success"):
        return None

    results: List[Dict[str, Any]] = []
    for i, raw in enumerate(out.get("results") or []):
        parsed = _parse(raw)
        if not isinstance(parsed, dict):
            parsed = {"result": parsed}
        if parsed.get("_invalid"):
            # The model's failed attempt was fed back to it as data so it
            # could retry; it is not part of the ANSWER. A refusal carries
            # the detail instead (see the raise above).
            continue
        # `function_calls` is empty, so attribute by call order when we can.
        tool = order[i] if i < len(order) else (order[-1] if order else None)
        if tool and "_tool" not in parsed:
            parsed = {**parsed, "_tool": tool}
        results.append(parsed)
    return results or None
