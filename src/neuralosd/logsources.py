"""Log source connectors — Windows Event Log, journald, syslog.

One contract: every log source normalizes to event ROWS (plain dicts) with
a stable shape — {ts, host, app, level, message} (+ source-specific extras
like event_id) — so the standard generated probes (row_count, distinct_*)
work unchanged on top of them.

Bounded by a cap: a log is read NEWEST-FIRST up to `cap` entries (the
generated bridge embeds the cap resolved at init; default 10000). A capped
read is a deliberate snapshot, never a silent truncation — the profile and
the generated bridge record the cap.

Capture is injectable (`runner=` callable taking (cmd, cap) -> stdout), so
journald / wevtutil profiles are unit-testable on hosts that lack the
native tools, and the generated bridges read the live log at ask time.
"""
import datetime
import json
import os
import re

_LOG_CAP_DEFAULT = 10000

_SYSLOG_RE = re.compile(
    r"^(?P<mon>[A-Z][a-z]{2})\s+(?P<day>\d{1,2})\s+"
    r"(?P<time>\d{2}:\d{2}:\d{2})\s+"
    r"(?P<host>\S+)\s+"
    r"(?P<app>[\w\-./]+?)(?:\[(?P<pid>\d+)\])?:\s?(?P<msg>.*)$")

_RFC5424_RE = re.compile(
    r"^<(?P<pri>\d{1,3})>\d*\s*(?P<ts>\S+)\s+(?P<host>\S+)\s+"
    r"(?P<app>\S+)\s+\S+\s+\S+\s+(?P<msg>.*)$")

_JOURNAL_LEVELS = {0: "emerg", 1: "alert", 2: "crit", 3: "err",
                   4: "warning", 5: "notice", 6: "info", 7: "debug"}

_WEVT_LEVELS = {0: "info", 1: "critical", 2: "error", 3: "warning",
                4: "info", 5: "verbose"}


def log_cap_default():
    try:
        return max(1, int(os.environ.get("NEURALOSD_LOG_CAP",
                        _LOG_CAP_DEFAULT)))
    except ValueError:
        return _LOG_CAP_DEFAULT


def within_window(row_ts, minutes=60, now=None):
    """True iff an ISO event timestamp falls within the last `minutes`.
    Unparsable timestamps are OUT of the window — an unknown when is not a
    recent when."""
    import datetime
    if not row_ts:
        return False
    try:
        ts = datetime.datetime.fromisoformat(
            str(row_ts).replace("Z", "+00:00"))
    except ValueError:
        return False
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=datetime.timezone.utc)
    return (now - ts).total_seconds() <= minutes * 60


def priority_to_level(p):
    """journald PRIORITY (0-7) -> human level."""
    try:
        return _JOURNAL_LEVELS.get(int(p), "info")
    except (TypeError, ValueError):
        return "info"


def wevt_level_to_name(level):
    """wevtutil Event/System/Level (0-5) -> human level."""
    try:
        return _WEVT_LEVELS.get(int(level), "info")
    except (TypeError, ValueError):
        return "info"


# ── syslog (file, stdlib only) ─────────────────────────────────────────────

def _rfc3164_iso(mon, day, time_s, now=None):
    """RFC3164 has no year: resolve it to the most recent occurrence in ISO."""
    import datetime
    now = now or datetime.datetime.now(datetime.timezone.utc)
    try:
        dt = datetime.datetime.strptime(
            f"{now.year} {mon} {int(day):02d} {time_s}",
            "%Y %b %d %H:%M:%S").replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return f"{mon} {int(day):2d} {time_s}"
    if dt > now + datetime.timedelta(days=1):
        try:
            dt = dt.replace(year=now.year - 1)
        except ValueError:
            pass
    return dt.isoformat()


def parse_syslog_line(line, now=None):
    """One RFC3164 line -> {ts, host, app, message, pid?} | None.

    A line that does not parse is NOT an event: the caller counts it as a
    parse error (a hole), never silently drops it into the rows. RFC3164
    timestamps carry no year; `ts` is normalized to ISO-8601 (current year,
    or previous year when the month/day would otherwise lie in the future)
    so `within_window` and time-filtered probes work on syslog rows.
    """
    text = line.rstrip("\r\n")
    if not text.strip():
        return None
    if text.startswith("<"):
        m = _RFC5424_RE.match(text)
        if m:
            d = m.groupdict()
            return {"ts": d["ts"], "host": d["host"], "app": d["app"],
                    "level": _syslog_pri_level(d.get("pri")),
                    "message": d["msg"]}
        return None
    m = _SYSLOG_RE.match(text)
    if not m:
        return None
    d = m.groupdict()
    row = {"ts": _rfc3164_iso(d["mon"], d["day"], d["time"], now=now),
           "host": d["host"], "app": d["app"],
           "level": "info", "message": d["msg"]}
    if d.get("pid"):
        row["pid"] = d["pid"]
    return row


def _syslog_pri_level(pri):
    try:
        severity = int(str(pri)) % 8
        return _JOURNAL_LEVELS.get(severity, "info")
    except (TypeError, ValueError):
        return "info"


def parse_syslog_file(path, cap=None):
    """Parse a syslog text file (bounded). Returns a dict — never a bare
    list — because the PARSE ERRORS are part of the answer:

        {"rows": [...], "parse_errors": n, "truncated": bool}
    """
    cap = cap or log_cap_default()
    import collections
    import datetime
    now = datetime.datetime.now(datetime.timezone.utc)
    # syslog files are chronological (oldest first); the contract is
    # NEWEST-FIRST up to `cap`. Stream the file keeping only the last `cap`
    # events so a capped read is both the newest slice and bounded in memory.
    newest = collections.deque(maxlen=max(1, int(cap)))
    valid = errors = 0
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            ev = parse_syslog_line(line, now=now)
            if ev is None:
                if line.strip():
                    errors += 1
                continue
            valid += 1
            newest.append(ev)
    rows = list(reversed(newest))
    return {"rows": rows, "parse_errors": errors,
            "truncated": valid > cap}


# ── journald (journalctl) ──────────────────────────────────────────────────

def _check_tool_arg(value, label):
    """Reject option-like/control-char values passed to a native tool argv."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or value.startswith("-") \
            or any(ord(c) < 32 for c in value):
        raise SystemExit(f"error: invalid {label}: {value!r}")
    return value


def journal_rows(cap=None, unit=None, runner=None):
    """Read journald via `journalctl -o json` (json-lines), newest first.

    `runner(cmd, cap) -> stdout` overrides execution (tests inject here).
    Returns a list of normalized event rows. Lines that fail to parse are
    skipped (machine-generated json: a parse failure is a capture bug, not
    a data hole — the exit code check is where capture errors surface).
    """
    cap = cap or log_cap_default()
    cmd = ["journalctl", "-o", "json", "--no-pager", "-n", str(cap)]
    if unit:
        _check_tool_arg(unit, "systemd unit")
        cmd += ["-u", unit]
    out = _execute(cmd, cap, runner)
    rows = []
    for line in out.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        rows.append({
            "ts": _journal_ts(entry.get("__REALTIME_TIMESTAMP")),
            "host": entry.get("_HOSTNAME") or "",
            "app": (entry.get("SYSLOG_IDENTIFIER")
                    or entry.get("_COMM")
                    or entry.get("_SYSTEMD_UNIT") or ""),
            "level": priority_to_level(entry.get("PRIORITY")),
            "unit": entry.get("_SYSTEMD_UNIT") or "",
            "message": entry.get("MESSAGE") or "",
        })
    return rows


def _journal_ts(micros):
    try:
        sec = int(micros) / 1_000_000.0
        return datetime.datetime.fromtimestamp(
            sec, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


# ── Windows Event Log (wevtutil) ───────────────────────────────────────────

def wevt_rows(channel, cap=None, runner=None):
    """Read a Windows Event Log channel via `wevtutil qe <channel>
    /f:XML /rd:true /c:<cap>`. Returns normalized event rows.

    Message text is not part of the XML render (it needs a separate
    /format:Text pass per event) — the row carries the structured System
    fields (event_id, provider, level, computer, time), which is what the
    count/breakdown probes need.
    """
    cap = cap or log_cap_default()
    if not isinstance(channel, str) or not channel.strip() \
            or channel.startswith("/") \
            or any(ord(c) < 32 for c in channel):
        raise SystemExit(f"error: invalid event channel: {channel!r}")
    cmd = ["wevtutil", "qe", channel, f"/c:{max(1, int(cap))}", "/rd:true", "/f:XML"]
    out = _execute(cmd, cap, runner)
    return parse_wevt_xml(out)


def parse_wevt_xml(text):
    """Parse concatenated wevtutil XML <Event> fragments into rows.

    Defensive on purpose — wevtutil's redirected render varies by Windows
    release: XML namespaces in double OR single quotes, an XML declaration
    before (or between) fragments, BOM'd UTF-16 already decoded upstream.
    A capture that parses to zero rows is the classic silent failure, so
    every quirk is normalized here rather than trusted.
    """
    rows = []
    if not text or not text.strip():
        return rows
    # normalize: strip declarations, namespaces (both quote styles), BOMs
    text = re.sub(r"<\?xml[^>]*\?>", "", text)
    text = text.replace("\ufeff", "").replace("\ufffe", "")
    # Refuse DTD/ENTITY declarations: event XML is data, never a document
    # that may define entities (billion-laughs / XXE). defusedxml is used
    # when installed; the explicit rejection is the fallback.
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", text, re.I):
        return rows
    text = re.sub(r"\sxmlns='[^']*'", "", text)
    wrapped = "<__events__>" + text + "</__events__>"
    wrapped = re.sub(r'\sxmlns="[^"]*"', "", wrapped)

    def _safe_parse(xml_text):
        import xml.etree.ElementTree as ET
        try:
            from defusedxml import ElementTree as DET
            return DET.fromstring(xml_text)
        except ImportError:
            if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", xml_text, re.I):
                raise ET.ParseError("DTD/ENTITY is not allowed")
            return ET.fromstring(xml_text)

    try:
        root = _safe_parse(wrapped)
    except Exception:
        # tolerate a truncated capture: salvage complete <Event> blocks
        blocks = re.findall(r"<Event[\s>].*?</Event>", wrapped, flags=re.S)
        salvaged = []
        for b in blocks:
            try:
                salvaged.append(_safe_parse(b))
            except Exception:
                continue
        root = {"__salvaged__": salvaged}

    events = (root if isinstance(root, list)
              else list(root) if not isinstance(root, dict) else None)
    if events is None:
        events = root["__salvaged__"]
    for ev in events:
        sys_node = ev.find("System") if hasattr(ev, "find") else None
        if sys_node is None:
            continue
        def _t(tag):
            node = sys_node.find(tag)
            return node.text if node is not None and node.text else ""
        provider = sys_node.find("Provider")
        time_node = sys_node.find("TimeCreated")
        rows.append({
            "ts": (time_node.get("SystemTime", "")
                   if time_node is not None else ""),
            "host": _t("Computer"),
            "app": (provider.get("Name", "")
                    if provider is not None else ""),
            "level": wevt_level_to_name(_t("Level")),
            "event_id": _t("EventID"),
            "message": "",
        })
    return rows


# ── execution ──────────────────────────────────────────────────────────────

def decode_tool_output(data):
    """Decode native-tool stdout, BOM-aware — with a NUL heuristic fallback.

    wevtutil writes UTF-16LE when its output is redirected (the classic way
    a Windows Event Log capture comes back as zero parseable events: the
    XML is there, every other byte is a NUL). Some Windows builds emit the
    UTF-16 WITHOUT the BOM, so decoded-as-UTF-8-with-NULs is detected and
    retried as UTF-16LE. Everything else (journalctl, text logs) is UTF-8.
    """
    if isinstance(data, str):
        return data
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16")
    if b"\x00" in data[:4096]:
        # text tool output never contains NULs — this is UTF-16 without BOM
        try:
            return data.decode("utf-16-le", errors="strict")
        except UnicodeDecodeError:
            pass
    return data.decode("utf-8", errors="replace")


def _execute(cmd, cap, runner):
    if runner is not None:
        return runner(cmd, cap)
    import subprocess
    from . import nah
    try:
        nah.guard_command(cmd, boundary="log-source")
    except nah.NahBlocked as exc:
        raise SystemExit(f"error: {exc}") from None
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=120)
    except FileNotFoundError:
        raise SystemExit(
            f"error: {' '.join(cmd[:2])} is not available on this host.\n"
            "    (this source must be read on the machine that owns the log)")
    if r.returncode != 0:
        err = decode_tool_output(r.stderr or b"").strip()[:200]
        raise SystemExit(f"error: {' '.join(cmd)} failed: {err}")
    return decode_tool_output(r.stdout)
