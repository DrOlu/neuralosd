"""The @probe decorator — the "route decorator" of intelligence."""
import datetime as _dt
import inspect
import json
import re
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

try:
    from zoneinfo import ZoneInfo
except Exception:                                  # pragma: no cover - py<3.9
    ZoneInfo = None

# Windows (and minimal containers) often lack the IANA tzdata database that
# stdlib zoneinfo needs. Keep deterministic fixed-offset fallbacks for common
# zones so core helpers never require a third-party tzdata package; when the
# real database is present it wins (DST-aware).
_FALLBACK_TZ_OFFSETS = {
    "UTC": 0, "Etc/UTC": 0, "GMT": 0,
    "Africa/Lagos": 1, "Africa/Abidjan": 0, "Africa/Accra": 0,
    "Africa/Nairobi": 3, "Africa/Johannesburg": 2, "Africa/Cairo": 2,
    "Europe/London": 0, "Europe/Paris": 1, "Europe/Berlin": 1,
    "Europe/Madrid": 1, "Europe/Rome": 1, "Europe/Amsterdam": 1,
    "America/New_York": -5, "America/Chicago": -6,
    "America/Denver": -7, "America/Los_Angeles": -8,
    "America/Sao_Paulo": -3, "Asia/Dubai": 4, "Asia/Karachi": 5,
    "Asia/Kolkata": 5.5, "Asia/Calcutta": 5.5, "Asia/Dhaka": 6,
    "Asia/Singapore": 8, "Asia/Shanghai": 8, "Asia/Hong_Kong": 8,
    "Asia/Tokyo": 9, "Asia/Seoul": 9, "Australia/Sydney": 10,
    "Pacific/Auckland": 12,
}

FRESHNESS_KEY = "_freshness"
SUMMARY_KEY = "_summary"
FRESHNESS_ALLOWED_KINDS = ("timestamp", "day", "interval")


def utc_now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def iso8601(dt: _dt.datetime) -> str:
    """Return a UTC ISO-8601 timestamp ending in Z. Naive datetimes refused.

    Every core-emitted timestamp is UTC ISO-8601 with an explicit `Z`
    designator. A naive datetime has no defined instant (it is not "local",
    UTC, or anything else), so passing one is a bug — raise ValueError
    instead of silently guessing a timezone.
    """
    if not isinstance(dt, _dt.datetime):
        raise TypeError(f"iso8601 expects datetime, got {type(dt).__name__}")
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        raise ValueError("iso8601 refuses naive datetimes; pass an aware "
                         "datetime (e.g. datetime.now(timezone.utc))")
    out = dt.astimezone(_dt.timezone.utc).isoformat()
    if out.endswith("+00:00"):
        out = out[:-6] + "Z"
    return out


def iso8601_timestamp(ts: Any) -> Optional[str]:
    """ISO-8601 Z for an epoch timestamp (or None if not numeric)."""
    if ts is None:
        return None
    try:
        return iso8601(_dt.datetime.fromtimestamp(float(ts), _dt.timezone.utc))
    except (TypeError, ValueError, OSError, OverflowError):
        return None


def utc_now_iso() -> str:
    return iso8601(utc_now())


def _resolve_tz(tz: Any) -> _dt.tzinfo:
    if tz is None or tz == "UTC" or tz == "Z":
        return _dt.timezone.utc
    if isinstance(tz, _dt.tzinfo):
        return tz
    label = str(tz)
    if ZoneInfo is not None:
        try:
            return ZoneInfo(label)
        except Exception:                        # noqa: BLE001
            pass
    if label in _FALLBACK_TZ_OFFSETS:
        return _dt.timezone(_dt.timedelta(hours=_FALLBACK_TZ_OFFSETS[label]),
                            label)
    raise ValueError(f"unknown timezone {tz!r}")


def _tz_label(tz: Any) -> str:
    if tz is None:
        return "UTC"
    if isinstance(tz, str):
        return tz or "UTC"
    return getattr(tz, "key", None) or str(tz)


def parse_iso8601(value: Any) -> _dt.datetime:
    """Parse an ISO-8601 string/datetime that MUST carry an offset."""
    if isinstance(value, _dt.datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError("empty timestamp")
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = _dt.datetime.fromisoformat(text)
        except ValueError as exc:
            raise ValueError(f"not an ISO-8601 timestamp: {value!r}") from exc
    else:
        raise TypeError(f"expected datetime or ISO string, got "
                        f"{type(value).__name__}")
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        raise ValueError("naive timestamp refused: include a timezone offset "
                         "(e.g. 2026-10-29T00:00:00+01:00 or ...Z)")
    return dt


def _iso_with_offset(dt: _dt.datetime) -> str:
    out = dt.isoformat()
    if out.endswith("+00:00"):
        out = out[:-6] + "Z"
    return out


def _parse_day_value(value: Any) -> Optional[_dt.date]:
    if isinstance(value, _dt.datetime):
        return value.date()
    if isinstance(value, _dt.date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if len(text) < 10:
            return None
        try:
            return _dt.date.fromisoformat(text[:10])
        except ValueError:
            return None
    return None


def newest_day(days: Any, key: str = "date") -> Optional[_dt.date]:
    """Newest date found in `days` rows (list of dicts or date values)."""
    best = None
    if isinstance(days, dict):
        days = [days]
    if not isinstance(days, (list, tuple)):
        return None
    for row in days:
        value = row.get(key) if isinstance(row, dict) else row
        parsed = _parse_day_value(value)
        if parsed is not None and (best is None or parsed > best):
            best = parsed
    return best


_NAIVE_TS_TOKEN_RE = re.compile(
    r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?")
_OFFSET_SUFFIX_RE = re.compile(r"^\s*(?:Z|[+-]\d{2}:?\d{2})(?:\b|$)")


def _explicit_tz(tz: Any) -> _dt.tzinfo:
    """Resolve an EXPLICIT timezone for normalization (never guess)."""
    if tz is None or (isinstance(tz, str) and not tz.strip()):
        raise ValueError("an explicit tz is required (e.g. 'UTC' or '+01:00')")
    if isinstance(tz, _dt.tzinfo):
        return tz
    if not isinstance(tz, str):
        raise ValueError("tz must be a timezone offset/name or tzinfo")
    text = tz.strip()
    if re.fullmatch(r"[+-]\d{2}:?\d{2}", text):
        sign = 1 if text[0] == "+" else -1
        digits = text[1:].replace(":", "")
        hours, mins = int(digits[:2]), int(digits[2:])
        if hours > 23 or mins > 59:
            raise ValueError(f"invalid timezone offset: {tz!r}")
        return _dt.timezone(sign * _dt.timedelta(hours=hours,
                                                 minutes=mins), text)
    return _resolve_tz(text)


def normalize_timestamps(value: Any, tz: Any = None) -> Any:
    """Rewrite naive "YYYY-MM-DD HH:MM:SS" strings as ISO-8601 with offset.

    `tz` is REQUIRED and explicit (e.g. ``"UTC"``, ``"+01:00"`` or an IANA
    name) — the helper never guesses a server timezone. Aware timestamps and
    date-only values are left untouched. Dicts/lists are copied recursively.
    """
    tzinfo = _explicit_tz(tz)

    def fix_text(text: str) -> str:
        if not _NAIVE_TS_TOKEN_RE.search(text):
            return text
        out = []
        last = 0
        for m in _NAIVE_TS_TOKEN_RE.finditer(text):
            if _OFFSET_SUFFIX_RE.match(text[m.end():]):
                continue
            raw = m.group(0)
            try:
                naive = _dt.datetime.fromisoformat(raw.replace(" ", "T"))
            except ValueError:
                continue
            aware = naive.replace(tzinfo=tzinfo)
            out.append(text[last:m.start()])
            out.append(_iso_with_offset(aware))
            last = m.end()
        if not out:
            return text
        out.append(text[last:])
        return "".join(out)

    def walk(item: Any) -> Any:
        if isinstance(item, str):
            return fix_text(item)
        if isinstance(item, dict):
            return {k: walk(v) for k, v in item.items()}
        if isinstance(item, list):
            return [walk(v) for v in item]
        if isinstance(item, tuple):
            return tuple(walk(v) for v in item)
        return item

    return walk(value)


def _grace_ok(newest: Optional[_dt.date], today: _dt.date, now_local: _dt.datetime,
              grace_s: int) -> bool:
    if newest is None:
        return False
    if newest == today:
        return True
    if grace_s > 0 and newest == today - _dt.timedelta(days=1):
        midnight = _dt.datetime.combine(today, _dt.time.min,
                                        tzinfo=now_local.tzinfo)
        return now_local < midnight + _dt.timedelta(seconds=grace_s)
    return False


def freshness_from_days(days: Any, key: str = "date", tz: Any = "UTC",
                        max_age_s: Optional[int] = None,
                        grace_s: Optional[int] = None) -> Dict[str, Any]:
    """Build a probe `_freshness` declaration from day-bucket rows.

    The newest `key` value (YYYY-MM-DD) becomes `data_as_of` at local midnight
    in `tz`, with `kind: "day"` so a "today" probe is stale whenever that local
    date is not today in the probe's timezone (even if midnight was less than
    max_age_s ago). Returns {} when no valid day is present.
    """
    newest = newest_day(days, key=key)
    tzinfo = _resolve_tz(tz)
    if newest is None:
        out = {}
        if max_age_s is not None:
            out["max_age_s"] = int(max_age_s)
        return out
    dt = _dt.datetime.combine(newest, _dt.time.min, tzinfo=tzinfo)
    out = {"data_as_of": _iso_with_offset(dt), "kind": "day",
           "timezone": _tz_label(tz)}
    if max_age_s is not None:
        out["max_age_s"] = int(max_age_s)
    if grace_s is not None:
        if int(grace_s) < 0:
            raise ValueError("grace_s must be >= 0")
        out["grace_s"] = int(grace_s)
    return out


def freshness_from_timestamp(value: Any, max_age_s: Optional[int] = None,
                            tz: Any = None) -> Dict[str, Any]:
    """Build a probe `_freshness` declaration from an aware timestamp.

    Accepts an aware datetime, an ISO-8601 string with offset/Z, or an epoch
    number. Naive datetimes are refused (see `iso8601`). If `tz` is given the
    instant is rendered in that timezone's offset; otherwise its own offset
    is preserved.
    """
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        dt = _dt.datetime.fromtimestamp(float(value), _dt.timezone.utc)
    elif isinstance(value, _dt.datetime):
        parse_iso8601(value)                    # enforces awareness
        dt = value
    elif isinstance(value, str):
        dt = parse_iso8601(value)
    else:
        raise TypeError(f"freshness_from_timestamp cannot read "
                        f"{type(value).__name__}")
    if tz is not None:
        dt = dt.astimezone(_resolve_tz(tz))
    out = {"data_as_of": _iso_with_offset(dt), "kind": "timestamp"}
    if max_age_s is not None:
        out["max_age_s"] = int(max_age_s)
    return out


class StaleDataError(Exception):
    """Raised by assert_day_is_today / require_fresh_day(on_stale='raise')."""

    def __init__(self, message: str, *, newest_day: Optional[str] = None,
                 today: Optional[str] = None,
                 data_as_of: Optional[str] = None,
                 freshness: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.newest_day = newest_day
        self.today = today
        self.data_as_of = data_as_of
        self.freshness = freshness or {}


def _today_for(tz: Any, now: Any = None) -> _dt.date:
    tzinfo = _resolve_tz(tz)
    if now is None:
        return _dt.datetime.now(tzinfo).date()
    if isinstance(now, str):
        parsed = _parse_day_value(now)
        if parsed is None:
            raise ValueError(f"cannot parse now={now!r}")
        if len(now.strip()) > 10:
            try:
                return parse_iso8601(now).astimezone(tzinfo).date()
            except ValueError:
                pass
        return parsed
    if isinstance(now, _dt.datetime):
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware when a datetime")
        return now.astimezone(tzinfo).date()
    if isinstance(now, _dt.date):
        return now
    raise TypeError("now must be datetime, date, ISO string or None")


def assert_day_is_today(days: Any, tz: Any = "UTC", key: str = "date",
                        now: Any = None, grace_s: int = 0) -> bool:
    """True when the newest day equals today in `tz`; raises StaleDataError.

    Built for probes named/typed "today": a rolling log whose newest bucket is
    not today's local date must not silently present old data as today. Use
    `require_fresh_day` when you prefer returning results marked stale.
    """
    grace = max(0, int(grace_s or 0))
    newest = newest_day(days, key=key)
    tzinfo = _resolve_tz(tz)
    if isinstance(now, _dt.datetime):
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        now_local = now.astimezone(tzinfo)
    else:
        today_override = _today_for(tz, now)
        now_local = _dt.datetime.combine(
            today_override, _dt.time.min, tzinfo=tzinfo)
    today = now_local.date()
    fr = freshness_from_days(days, key=key, tz=tz,
                             grace_s=grace if grace else None)
    if not _grace_ok(newest, today, now_local, grace):
        raise StaleDataError(
            "newest day %s is not today (%s) in %s" % (
                newest.isoformat() if newest else None, today.isoformat(),
                _tz_label(tz)),
            newest_day=newest.isoformat() if newest else None,
            today=today.isoformat(), data_as_of=fr.get("data_as_of"),
            freshness=fr)
    return True


def require_fresh_day(days: Any, tz: Any = "UTC", key: str = "date",
                      max_age_s: Optional[int] = 86400,
                      now: Any = None, on_stale: str = "mark",
                      grace_s: int = 0) -> Dict[str, Any]:
    """Freshness declaration for a "today" probe.

    Returns a `_freshness` dict usable directly in the probe result:
        return {"days": days, "_freshness": require_fresh_day(days, tz=...)}

    With `on_stale="mark"` (the default) an old newest day is returned in the
    declaration so the router marks the answer unmistakably stale; with
    `on_stale="raise"` a StaleDataError is raised instead (refusal/error path).
    """
    if on_stale not in ("mark", "raise"):
        raise ValueError("on_stale must be 'mark' or 'raise'")
    grace = max(0, int(grace_s or 0))
    newest = newest_day(days, key=key)
    tzinfo = _resolve_tz(tz)
    if now is None:
        now_local = _dt.datetime.now(tzinfo)
    elif isinstance(now, _dt.datetime):
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        now_local = now.astimezone(tzinfo)
    else:
        today_override = _today_for(tz, now)
        now_local = _dt.datetime.combine(
            today_override, _dt.time.min, tzinfo=tzinfo)
    today = now_local.date()
    fr = freshness_from_days(days, key=key, tz=tz, max_age_s=max_age_s,
                             grace_s=grace if grace else None)
    if not _grace_ok(newest, today, now_local, grace) and on_stale == "raise":
        raise StaleDataError(
            "newest day %s is not today (%s) in %s" % (
                newest.isoformat() if newest else None, today.isoformat(),
                _tz_label(tz)),
            newest_day=newest.isoformat() if newest else None,
            today=today.isoformat(), data_as_of=fr.get("data_as_of"),
            freshness=fr)
    return fr


def extract_reserved_metadata(results: Any):
    """Strip & collect reserved probe metadata (`_freshness`, `_summary`).

    Returns (cleaned_results, meta) where meta has keys `freshness`,
    `summary_text`, `headline`, `warnings`. The input is never mutated (it may
    be a cached payload); row dicts are rebuilt without the reserved keys.
    """
    meta: Dict[str, Any] = {"freshness": None, "summary_text": None,
                            "headline": None, "warnings": []}

    def take(row: Dict[str, Any]) -> Dict[str, Any]:
        if FRESHNESS_KEY in row:
            val = row.pop(FRESHNESS_KEY)
            if isinstance(val, dict):
                if meta["freshness"] is None:
                    meta["freshness"] = val
            elif val is not None:
                meta["warnings"].append("malformed _freshness metadata ignored")
        if SUMMARY_KEY in row:
            val = row.pop(SUMMARY_KEY)
            if isinstance(val, dict):
                text = val.get("text")
                if isinstance(text, str) and text.strip():
                    if meta["summary_text"] is None:
                        meta["summary_text"] = text.strip()[:240]
                elif text is not None and not isinstance(text, str):
                    meta["warnings"].append("malformed _summary.text ignored")
                headline = val.get("headline")
                if isinstance(headline, dict) and headline and                         meta["headline"] is None:
                    meta["headline"] = headline
            elif val is not None:
                meta["warnings"].append("malformed _summary metadata ignored")
        return row

    if isinstance(results, dict):
        cleaned = take(dict(results))
    elif isinstance(results, list):
        cleaned = []
        for row in results:
            cleaned.append(take(dict(row)) if isinstance(row, dict) else row)
    else:
        cleaned = results
    return cleaned, meta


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
    # Optional freshness contract: {"max_age_s": int,
    # "kind": "timestamp"|"day"|"interval", "timezone": "UTC"}. Probes can
    # also return reserved `_freshness` metadata per result row; row values
    # override this declaration.
    freshness: Optional[Dict[str, Any]] = None
    # Optional per-probe ask/result cache TTL in seconds (None = router TTL,
    # 0 = do not cache this probe's answers).
    cache_ttl_s: Optional[float] = None
    # Optional per-probe execution timeout in seconds (None = router config).
    timeout_s: Optional[float] = None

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
          verify: Optional[Callable] = None,
          freshness: Optional[Dict[str, Any]] = None,
          cache_ttl_s: Optional[float] = None,
          timeout_s: Optional[float] = None) -> Callable:
    """Declare a typed capability.

    The decorated function must be a PURE function of its args -> the data
    layer. No model calls inside a probe. Results must be small (row cap).

    Optional governance/integration fields:
      freshness    {"max_age_s": int, "kind": "timestamp"|"day"|"interval",
                    "timezone": "UTC"} — or return reserved `_freshness`
                    metadata in a result row (helpers below build it).
      cache_ttl_s  per-probe ask/result cache TTL in seconds (0 disables).
      timeout_s    per-probe execution timeout in seconds (None = config).
    Reserved result keys `_freshness` and `_summary` are promoted to the
    envelope and stripped from public results; use helpers:
    freshness_from_days, freshness_from_timestamp, require_fresh_day,
    assert_day_is_today, iso8601.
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
            freshness=dict(freshness) if isinstance(freshness, dict) else None,
            cache_ttl_s=cache_ttl_s,
            timeout_s=timeout_s,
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
