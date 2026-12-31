"""Trigger collision linter — library + CLI."""
import ast
import os
import re
from typing import Dict, List

_STRFTIME_DIRECTIVE_RE = re.compile(r"%[-_0^#]*[YymdHMS]")
_STRFTIME_TZ_RE = re.compile(r"%[-_0^#]*[zZ]")


def _tokens(text):
    STOP = set("the a an of in on for to and or is are was were what which who "
               "how many show me give list all with their from by at it its do "
               "does did i we you this that those these there have has had more "
               "than one not use between during along per into over under about "
               "their".split())
    return set(re.findall(r"[a-z0-9_]+", str(text).lower())) - STOP


def _score(probe, q_tokens):
    s = 0.0
    for trig in probe.get("triggers", []):
        s += 3.0 * len(q_tokens & _tokens(trig))
    s += 1.0 * len(q_tokens & _tokens(probe["name"].replace("_", " ")))
    s += 0.3 * len(q_tokens & _tokens(probe.get("description", "")))
    return s


def _similar(a, b):
    """True when two trigger token-sets share >=80%% of the smaller set."""
    if not a or not b:
        return False
    shared = len(a & b)
    return shared / min(len(a), len(b)) >= 0.8


class TriggerLinter:
    def __init__(self, menu: List[Dict], top: int = 8):
        self.menu = menu
        self.top = top

    def lint(self):
        hard, soft, bloat, spam = [], [], [], []
        for probe in self.menu:
            name = probe["name"]
            n_trig = len(probe.get("triggers", []))
            if n_trig > 40:
                bloat.append((name, n_trig))
            # TRIGGER-SPAM: >=3 trigger variants sharing >=80%% of their
            # tokens. This is the shape that once gamed the routing score's
            # breadth term (22 variants of "<qualifier> detections"
            # outranked the probe triggered by the question verbatim) — a
            # probe should earn coverage by covering the QUESTION, not by
            # repeating one noun across many near-duplicate synonyms.
            tt = [_tokens(trig) for trig in probe.get("triggers", [])]
            parent = list(range(len(tt)))

            def _find(i):
                while parent[i] != i:
                    parent[i] = parent[parent[i]]
                    i = parent[i]
                return i

            for i in range(len(tt)):
                for j in range(i + 1, len(tt)):
                    if _similar(tt[i], tt[j]):
                        parent[_find(i)] = _find(j)
            clusters: Dict[int, List[int]] = {}
            for i in range(len(tt)):
                clusters.setdefault(_find(i), []).append(i)
            for members in clusters.values():
                if len(members) >= 3:
                    spam.append((name, len(members),
                                 probe.get("triggers", [])[members[0]]))
            for trig in probe.get("triggers", []):
                qt = _tokens(trig)
                scored = sorted(((_score(p, qt), p) for p in self.menu),
                                key=lambda x: -x[0])
                winners = [p["name"] for s, p in scored[:self.top] if s > 0]
                if winners and winners[0] != name:
                    if name in winners:
                        soft.append((name, trig, winners[0]))
                    else:
                        hard.append((name, trig, winners[0]))
        return {"hard": hard, "soft": soft, "bloat": bloat,
                "trigger_spam": spam}


def _docstring_nodes(tree: ast.AST):
    """Addresses of string Constants used as module/class/function docstrings."""
    skip = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                             ast.AsyncFunctionDef)):
            body = getattr(node, "body", None)
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                skip.add(id(body[0].value))
    return skip


def scan_naive_timestamps_source(instance_dir: str) -> List[Dict]:
    """Report naive timestamp formatting in an instance's Python sources.

    Source-aware counterpart of `shapes.find_naive_timestamps`: a timestamp
    built as `YYYY-MM-DD HH:MM:SS` without an offset/Z is flagged before it
    ever reaches a client. Two forms are detected:

      * a `.strftime(...)` call whose literal format has date/time
        directives and no `%z`/`%Z`;
      * a naive timestamp string literal (e.g. a DB helper fixture value or
        a hard-coded timestamp) outside docstrings.

    Findings carry the same `naive_timestamp` code as result-shape warnings,
    plus `source: "python"`, the relative file `path`, and `line`.
    """
    from .router import _code_source_files
    from .shapes import _has_naive_timestamp
    findings: List[Dict] = []
    for rel, full in _code_source_files(instance_dir):
        try:
            with open(full, encoding="utf-8") as fh:
                text = fh.read()
            tree = ast.parse(text, filename=rel)
        except (OSError, SyntaxError, UnicodeError):
            continue
        skip_docs = _docstring_nodes(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                fn = node.func
                if (isinstance(fn, ast.Attribute) and fn.attr == "strftime"
                        and node.args
                        and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)):
                    fmt = node.args[0].value
                    if (_STRFTIME_DIRECTIVE_RE.search(fmt)
                            and not _STRFTIME_TZ_RE.search(fmt)):
                        findings.append({
                            "code": "naive_timestamp",
                            "kind": "source",
                            "source": "python",
                            "path": rel,
                            "line": node.lineno,
                            "col": node.col_offset + 1,
                            "message": ("strftime format has date/time "
                                        "directives but no timezone "
                                        "offset (%z/%Z); use iso8601() or "
                                        "normalize_timestamps()"),
                            "format": fmt[:120],
                        })
                # f-string format specs like f"{dt:%Y-%m-%d %H:%M:%S}"
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if id(node) in skip_docs:
                    continue
                val = node.value
                if _has_naive_timestamp(val):
                    findings.append({
                        "code": "naive_timestamp",
                        "kind": "source",
                        "source": "python",
                        "path": rel,
                        "line": node.lineno,
                        "col": node.col_offset + 1,
                        "message": ("string literal contains a naive "
                                    "timestamp (no timezone offset/Z); use "
                                    "iso8601() or normalize_timestamps()"),
                        "sample": val[:120],
                    })
            elif isinstance(node, ast.FormattedValue):
                spec = node.format_spec
                if isinstance(spec, ast.JoinedStr):
                    parts = [v.value for v in spec.values
                             if isinstance(v, ast.Constant)
                             and isinstance(v.value, str)]
                    fmt = "".join(parts)
                    if (_STRFTIME_DIRECTIVE_RE.search(fmt)
                            and not _STRFTIME_TZ_RE.search(fmt)):
                        findings.append({
                            "code": "naive_timestamp",
                            "kind": "source",
                            "source": "python",
                            "path": rel,
                            "line": node.lineno,
                            "col": node.col_offset + 1,
                            "message": ("f-string datetime format has "
                                        "date/time directives but no "
                                        "timezone offset (%z/%Z); use "
                                        "iso8601() or normalize_timestamps()"),
                            "format": fmt[:120],
                        })
    return findings
