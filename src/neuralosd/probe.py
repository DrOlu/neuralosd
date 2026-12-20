"""The @probe decorator — the "route decorator" of intelligence."""
import inspect
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional


@dataclass
class ProbeMeta:
    """Everything the framework needs to route, cage, verify, and audit."""
    name: str
    description: str
    triggers: List[str]
    args: Dict[str, Dict[str, Any]]      # argname -> spec
    pii: List[str]
    conf_gate: Optional[float]
    tier: str
    confirm: bool
    function: Callable
    min_coverage: Optional[float] = None
    # A write probe changes a system. The router NEVER executes it on `ask`:
    # it mints a plan and returns a pending confirmation. `undo` reverses
    # one applied target; a write without one is journaled but not reversible.
    write: bool = False
    undo: Optional[Callable] = None
    # Risk is declared in code, never in a prompt: the class, the money
    # argument and its ceilings, and a READ-ONLY preflight callable.
    risk_class: Optional[str] = None
    amount_arg: Optional[str] = None
    max_amount: Optional[str] = None
    daily_amount: Optional[str] = None
    preflight: Optional[Callable] = None
    require_ticket: bool = False
    # The target system's own limits, so the agent cannot lock humans out.
    target_rate: Optional[float] = None
    target_burst: Optional[int] = None
    # Outcome verification for writes: a callable invoked after apply/undo
    # that inspects the real end state and returns truthy / {"ok": bool}.
    # It never replaces code/source oracles; it checks the side effect itself.
    verify: Optional[Callable] = None

    def _vocab_tokens(self):
        """Every token this probe can be said to know: triggers, name,
        and enum values. Used by the router's question-coverage
        check - a question token absent from here is a domain noun this probe
        has never heard of."""
        from .router import tokens
        v = set()
        for t in self.triggers or []:
            v |= tokens(t)
        v |= tokens(self.name.replace("_", " "))
        for spec in (self.args or {}).values():
            for val in spec.get("values") or []:
                v |= tokens(str(val))
        return frozenset(v)
    """Fraction of the probe's best trigger that the question must contain.

    Token-overlap scoring is happy with a 2-token question matching 2 of an
    8-token trigger, which is how an installed derived metric captured the
    unrelated question "total revenue". Coverage asks a stricter question:
    is this probe's trigger SUBSTANTIALLY present, or merely touching?

    None keeps the original scoring, so every existing probe is unaffected.
    """


def arg(spec: Dict[str, Any]) -> Dict[str, Any]:
    """Raw arg spec (escape hatch)."""
    return dict(spec)


def enum_arg(values: List[str], required: bool = True) -> Dict[str, Any]:
    s = {"type": "enum", "values": list(values)}
    if not required:
        s["required"] = False
    return s


def pattern_arg(pattern: str, required: bool = True) -> Dict[str, Any]:
    """Regex with ONE capture group = the extracted value."""
    s = {"type": "pattern", "pattern": pattern}
    if not required:
        s["required"] = False
    return s


def int_arg(minimum: int = 1, maximum: int = 100,
            default: Optional[int] = None) -> Dict[str, Any]:
    s = {"type": "integer", "min": minimum, "max": maximum}
    if default is not None:
        s["default"] = default
        s["required"] = False
    return s


def probe(description: str, triggers: List[str],
          args: Optional[Dict[str, Dict[str, Any]]] = None,
          pii: Optional[List[str]] = None,
          conf_gate: Optional[float] = None,
          tier: str = "in-process",
          name: Optional[str] = None,
          confirm: bool = False,
          min_coverage: Optional[float] = None,
          write: bool = False,
          undo: Optional[Callable] = None,
          risk_class: Optional[str] = None,
          amount_arg: Optional[str] = None,
          max_amount: Optional[str] = None,
          daily_amount: Optional[str] = None,
          preflight: Optional[Callable] = None,
          require_ticket: bool = False,
          target_rate: Optional[float] = None,
          target_burst: Optional[int] = None,
          verify: Optional[Callable] = None) -> Callable:
    """Declare a typed capability.

    The decorated function must be a PURE function of its args -> the data
    layer. No model calls inside a probe. Results must be small (row cap).
    """
    def deco(fn: Callable) -> Callable:
        fn._probe = ProbeMeta(
            name=name or fn.__name__,
            description=description,
            triggers=list(triggers),
            args=dict(args or {}),
            pii=list(pii or []),
            conf_gate=conf_gate,
            tier=tier,
            confirm=confirm,
            function=fn,
            min_coverage=min_coverage,
            write=write,
            undo=undo,
            risk_class=risk_class,
            amount_arg=amount_arg,
            max_amount=max_amount,
            daily_amount=daily_amount,
            preflight=preflight,
            require_ticket=require_ticket,
            target_rate=target_rate,
            target_burst=target_burst,
            verify=verify,
        )
        return fn
    return deco


class InvalidArgumentsError(Exception):
    """A call named arguments its probe's declaration does not allow.

    Raised by the model bridge when the on-device selector emits a call that
    would fail inside the probe (an unknown keyword, a missing required
    argument, a value outside its enum/pattern/range). The router turns this
    into a `refusal_reason: invalid_arguments` envelope with the per-probe
    detail, instead of letting a TypeError surface as if it were data.
    """

    def __init__(self, details):
        # details: [{"probe": name, "arguments": {...}, "errors": [...]}]
        self.details = list(details)
        probe_name = self.details[0].get("probe", "?") if self.details else "?"
        errors = "; ".join(e for d in self.details for e in d.get("errors", []))
        super().__init__(f"invalid arguments for {probe_name}: {errors}")


def _pattern_ok(pattern: str, value: str) -> bool:
    """Does a string value satisfy the declared pattern (whole value)?

    A hand-written pattern that does not compile must not make every call
    invalid — the declaration is the bug, not the call, and refusing there
    would hide the probe entirely.
    """
    try:
        return re.fullmatch(pattern, value) is not None
    except re.error:
        return True


def _signature_defaults(meta) -> Dict[str, bool]:
    """argname -> whether the CALLABLE supplies a default for it.

    The declaration says an argument is required, but the function may still
    default it (probe(args={...}) without `required: False` is common). A call
    that omits such an argument is not a defect: the probe answers with its
    own default, which is what the deterministic path does too.
    """
    fn = getattr(meta, "function", None)
    if fn is None:
        return {}
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return {}
    return {n: p.default is not p.empty for n, p in sig.parameters.items()}


def validate_args(meta, args, lenient: bool = False) -> List[str]:
    """Check a call's arguments against the probe's declaration.

    Returns a list of human-readable errors; an empty list means valid.

    Strict mode (the by-name HTTP/MCP run path) rejects any value that is not
    exactly what the menu declares. Lenient mode (model-generated calls) is
    deliberately more forgiving in two ways, because the menu's enum is
    routing vocabulary and is often NARROWER than the data layer's grammar:

    * an enum miss is accepted when the value still matches the declared
      pattern ("nov 2026" is a valid period even if the enum lists only
      "november");
    * an integer written as a JSON string ("5") is coerced.

    Everything a probe could crash on — an unknown keyword, a missing
    required argument, a non-numeric integer, an out-of-range number — is an
    error in both modes. No validation ever CLAMPS a value: silently turning
    user 999 into user 10 answers a different question (see ArgOutOfRange).
    """
    if not isinstance(args, dict):
        return ["arguments must be a JSON object"]
    declared = getattr(meta, "args", None) or {}
    defaults = _signature_defaults(meta)
    errors: List[str] = []
    for name in args:
        if name not in declared:
            accepted = ", ".join(sorted(declared)) or "none"
            errors.append(
                f"unknown argument {name!r} (accepted: {accepted})")
    for name, spec in declared.items():
        if not isinstance(spec, dict):
            continue
        required = spec.get("required", True) and not defaults.get(name, False)
        if name not in args:
            if required:
                errors.append(f"missing required argument {name!r}")
            continue
        value = args[name]
        if isinstance(value, str):
            value = value.strip()
        kind = spec.get("type")
        values = spec.get("values")
        if values is None:
            values = spec.get("enum")
        pattern = spec.get("pattern")
        if kind in ("integer", "int"):
            if lenient and isinstance(value, str) \
                    and re.fullmatch(r"[+-]?\d+", value):
                value = int(value)
            if isinstance(value, bool) or not isinstance(value, int):
                errors.append(f"{name!r} must be an integer")
                continue
            lo = spec.get("min", spec.get("minimum"))
            hi = spec.get("max", spec.get("maximum"))
            if lo is not None and value < lo:
                errors.append(f"{name!r} below minimum {lo}")
            elif hi is not None and value > hi:
                errors.append(f"{name!r} above maximum {hi}")
        elif kind in ("number", "float"):
            if lenient and isinstance(value, str):
                try:
                    value = float(value)
                except ValueError:
                    pass
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                errors.append(f"{name!r} must be a number")
                continue
            lo = spec.get("min", spec.get("minimum"))
            hi = spec.get("max", spec.get("maximum"))
            if lo is not None and value < lo:
                errors.append(f"{name!r} below minimum {lo}")
            elif hi is not None and value > hi:
                errors.append(f"{name!r} above maximum {hi}")
        elif kind in ("boolean", "bool"):
            if lenient and isinstance(value, str) and \
                    value.lower() in ("true", "false", "yes", "no", "on", "off"):
                value = value.lower() in ("true", "yes", "on")
            if not isinstance(value, bool):
                errors.append(f"{name!r} must be a boolean")
                continue
        elif values is not None:
            hit = value in values
            if not hit and lenient:
                hit = str(value) in {str(v) for v in values}
            if not hit and lenient and pattern and isinstance(value, str):
                # The enum is the gate's vocabulary; the pattern is what the
                # data layer actually parses. A value the pattern accepts is
                # answerable even when the enum does not list it.
                hit = _pattern_ok(pattern, value)
            if not hit:
                shown = ", ".join(sorted(map(str, values))[:12])
                more = "" if len(values) <= 12 else f", ... ({len(values)} total)"
                errors.append(f"{name!r} must be one of [{shown}{more}]")
                continue        # the enum message is the useful one
        elif kind == "enum":
            errors.append(f"{name!r} must be one of the declared values")
            continue
        elif kind == "string" and not isinstance(value, str):
            errors.append(f"{name!r} must be a string")
            continue
        if pattern and isinstance(value, str) and values is None \
                and not _pattern_ok(pattern, value):
            errors.append(f"{name!r} does not match the pattern")
        if isinstance(value, str):
            min_len = spec.get("minLength")
            max_len = spec.get("maxLength")
            if min_len is not None and len(value) < min_len:
                errors.append(f"{name!r} is shorter than {min_len}")
            if max_len is not None and len(value) > max_len:
                errors.append(f"{name!r} is longer than {max_len}")
    return errors


def normalize_args(meta, args, lenient: bool = False):
    """Return ``(normalized_args, errors)`` after validation.

    ``validate_args`` accepts lenient coercions (a JSON ``"5"`` for an integer
    argument, surrounding whitespace on strings) but historically returned
    only errors, so callers still passed the original uncoerced value to the
    probe. This returns the values validation actually proved safe.
    """
    errors = validate_args(meta, args, lenient=lenient)
    if errors or not isinstance(args, dict):
        return dict(args) if isinstance(args, dict) else args, errors
    declared = getattr(meta, "args", None) or {}
    out = dict(args)
    for name, spec in declared.items():
        if name not in out or not isinstance(spec, dict):
            continue
        value = out[name]
        if isinstance(value, str):
            value = value.strip()
            kind = spec.get("type")
            if lenient and kind in ("integer", "int") and \
                    re.fullmatch(r"[+-]?\d+", value):
                value = int(value)
            elif lenient and kind in ("number", "float"):
                try:
                    value = float(value)
                except ValueError:
                    pass
            elif lenient and kind in ("boolean", "bool") and \
                    value.lower() in ("true", "false", "yes", "no", "on", "off"):
                value = value.lower() in ("true", "yes", "on")
        out[name] = value
    return out, []
