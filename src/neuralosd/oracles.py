"""Typed answer oracles (v2.4.0) — the golden bank verifies the ANSWER,
not just the routing.

A golden case with `oracle: {value: V, shape: S}` asserts that the probe's
answer EQUALS V under the rules of shape S — with the shape's invariants
enforced (a count cannot be negative, a percent cannot exceed 100, a date
must parse). Wrong value ≠ pass, even when routing is perfect: a probe that
routes confidently to the wrong number is the worst failure this system has.
"""
import datetime

_TOL = 1e-6


def error_message(value):
    """Return a genuine failure message, or "" when the value is not one.

    A probe result may legitimately contain a field named ``error`` whose
    value is null, empty, zero, a count, or a data list/dict. Only a
    non-empty string is a failure message. (3.11.33 briefly treated any
    ``"error"`` key as an error, causing valid golden answers to fail.)
    """
    if isinstance(value, str):
        return value.strip()
    return ""


def result_error_message(result):
    """Genuine error message from one probe result object, or ""."""
    if isinstance(result, dict):
        return error_message(result.get("error"))
    return ""


def results_error_message(results):
    """Genuine error message from a raw result or client-wrapped result list."""
    if isinstance(results, list):
        for row in results:
            msg = result_error_message(row)
            if msg:
                return msg
        return ""
    if isinstance(results, dict):
        return result_error_message(results)
    return ""


def check_answer(shape, expected, actual):
    """True iff `actual` satisfies the typed oracle (expected, shape)."""
    if expected is None:
        return False
    # A non-str shape (a schema dict forwarded by mistake) used to raise
    # AttributeError inside the oracle, taking down the verify loop that
    # depends on a plain True/False. An unusable oracle is a failed check.
    if shape is not None and not isinstance(shape, str):
        return False
    shape = (shape or "count").strip().lower()
    if shape in ("count", "integer", "int"):
        try:
            e, a = float(expected), float(actual)
        except (TypeError, ValueError):
            return False
        return float(e).is_integer() and a == e and a >= 0
    if shape in ("percent", "ratio", "money", "number", "float"):
        try:
            e, a = float(expected), float(actual)
        except (TypeError, ValueError):
            return False
        if a != a or e != e:                       # NaN
            return False
        if shape == "percent" and not (0.0 <= a <= 100.0):
            return False                            # invariant
        if shape == "ratio" and a < 0:
            return False
        return abs(a - e) <= _TOL * max(1.0, abs(e))
    if shape == "date":
        return (_parse_date(actual) is not None
                and str(_parse_date(actual)) == str(_parse_date(expected)))
    if shape == "text":
        if actual is None:
            return False
        return str(actual).strip().casefold() == \
            str(expected).strip().casefold()
    if shape in ("set", "text_set"):
        if not isinstance(expected, (list, tuple)) or \
                not isinstance(actual, (list, tuple)):
            return False
        norm = lambda xs: sorted(str(x).strip().casefold() for x in xs)
        return norm(expected) == norm(actual)
    return False


def _parse_date(v):
    if v is None:
        return None
    if isinstance(v, datetime.datetime):
        return v
    text = str(v).strip()
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%S", "%Y/%m/%d", "%d/%m/%Y",
                "%m/%d/%Y"):
        try:
            return datetime.datetime.strptime(text[:len(fmt) + 6], fmt)
        except ValueError:
            continue
    try:
        return datetime.datetime.fromisoformat(text[:19])
    except ValueError:
        return None


def extract_answer(results, path=None):
    """Pull the answer a value-oracle should check out of a probe envelope's
    results.

    With `path` ("count", "rows[0].region", "total"): a precise dotted walk.
    Without: a scan of every leaf — numeric leaves preferred for numeric
    shapes — and the match must still satisfy the shape's rules, so a wrong
    number anywhere in the tree cannot masquerade as the oracle value
    (the caller compares, this only finds candidates).
    Returns a list of candidate leaves; empty when nothing is found.
    """
    leaves = []

    def walk(node, dotted):
        if len(leaves) > 500:                      # bounded
            return
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, f"{dotted}.{k}" if dotted else str(k))
        elif isinstance(node, list):
            for i, v in enumerate(node[:100]):
                walk(v, f"{dotted}[{i}]")
        else:
            leaves.append((dotted, node))

    walk(results, "")
    if path:
        # Precise walk from the root first. `results` is usually a one-item
        # list wrapper ([{"count": N}]) because the client envelope tags one
        # row; unwrap it when the requested key is inside that dict. This
        # also returns a whole list/list field (e.g. "distinct") intact.
        _MISS = object()

        def _direct(node, dotted):
            cur = node
            import re as _re
            for seg in dotted.split("."):
                if not seg:
                    continue
                m = _re.match(r"^([^\[\]]+)((?:\[\d+\])*)$", seg)
                if m:
                    key, indices = m.group(1), m.group(2)
                    if isinstance(cur, dict):
                        if key not in cur:
                            return _MISS
                        cur = cur[key]
                    elif isinstance(cur, list) and key.isdigit():
                        i = int(key)
                        if i >= len(cur):
                            return _MISS
                        cur = cur[i]
                    else:
                        return _MISS
                elif seg.startswith("["):
                    idx_match = _re.match(r"^\[(\d+)\]$", seg)
                    if not idx_match or not isinstance(cur, list):
                        return _MISS
                    i = int(idx_match.group(1))
                    if i >= len(cur):
                        return _MISS
                    cur = cur[i]
                    indices = ""
                else:
                    return _MISS
                for idx in _re.findall(r"\[(\d+)\]", indices):
                    if not isinstance(cur, list):
                        return _MISS
                    i = int(idx)
                    if i >= len(cur):
                        return _MISS
                    cur = cur[i]
            return cur

        got = _direct(results, path)
        if got is _MISS and isinstance(results, list):
            for item in results:
                got = _direct(item, path)
                if got is not _MISS:
                    break
        if got is not _MISS:
            return got
        want = [p for p in path.split(".") if p]
        for dotted, v in leaves:
            parts = [p for p in (seg.split("[")[0]
                                 for seg in dotted.split(".")) if p]
            if parts == want:
                return v
        return None
    # No path: a scan of every leaf — numeric leaves first, then strings.
    numerics = [v for _, v in leaves
                if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if numerics:
        return numerics
    strings = [v for _, v in leaves if isinstance(v, str) and v.strip()]
    return strings


def result_health(results):
    """Data-quality issues visible in a probe result envelope.

    The documented bridge envelope puts `validation: {parsed, failed}` at the
    top of the probe result (or inside the one-row client wrapper list). A
    bridge that reports validation counts must never look healthy when every
    record failed validation or coverage fell below 95%: that is a data
    error, not a legitimate zero/empty answer. We deliberately do NOT scan
    arbitrary row payloads for a key named "validation": a data column with
    that name and a dict value is data, not an envelope health claim.
    """
    issues = []
    seen = set()

    def check(node, path=""):
        if not isinstance(node, dict):
            return
        val = node.get("validation")
        if isinstance(val, dict):
            parsed, failed = val.get("parsed"), val.get("failed")
            if isinstance(parsed, (int, float)) and \
                    isinstance(failed, (int, float)) and \
                    not isinstance(parsed, bool) and \
                    not isinstance(failed, bool):
                total = parsed + failed
                if total > 0:
                    cov = float(parsed) / total
                    key = (path, parsed, failed)
                    if key not in seen:
                        seen.add(key)
                        if parsed == 0 and failed > 0:
                            issues.append(
                                f"{path or 'result'}: all {int(failed)} "
                                "record(s) failed validation")
                        elif cov < 0.95:
                            issues.append(
                                f"{path or 'result'}: validation coverage "
                                f"{int(parsed)}/{int(total)} is below 95%")

    if isinstance(results, list):
        for i, item in enumerate(results[:50]):
            check(item, f"[{i}]")
    else:
        check(results)
    return issues
