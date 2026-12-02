"""`neuralosd embed` — put the brainbox inside another app.

Two subcommands:

* ``embed info`` — where the engine lives on THIS machine (library,
  weights, C header), which release bundle matches this platform, and
  what the five-call ABI is. Honest "not found" for anything missing;
  never guesses.
* ``embed bundle --out DIR`` — assemble a local embed bundle from the
  installed engine: libneedle3 + needle3.cact + needle.h + SHA256SUMS,
  ready to drop into a host build. The release bundles produced by CI
  additionally carry the runnable per-language examples; a local bundle
  is everything a host needs to link and run.

The engine is the sqlite-scale embed point: ~1.3 MB library + ~35 MB
weights, five C calls (needle_load / needle_init / needle_complete /
needle_embed / needle_reset), no server, no Python on the host.
"""
import argparse
import hashlib
import json
import os
import platform
import sys


def _needle_package_dirs():
    try:
        import importlib.util
        spec = importlib.util.find_spec("needle")
    except (ImportError, ValueError):
        return []
    if not spec or not spec.submodule_search_locations:
        return []
    return list(spec.submodule_search_locations)


def find_engine_library():
    """Path to libneedle3 on this machine, or None with a reason."""
    from ..ffi import find_library
    try:
        return find_library(), None
    except Exception as exc:                       # noqa: BLE001 — report, not raise
        return None, str(exc)[:200]


def find_weights():
    candidates = []
    for base in _needle_package_dirs():
        candidates.append(os.path.join(base, "needle3.cact"))
    # mirror the known venv locations the library finder searches
    candidates += [
        os.path.expanduser("~/.neuralosd/venv/lib/python3.14/site-packages/"
                           "needle/needle3.cact"),
        os.path.expanduser("~/.neuralosd/venv/lib/python3.13/site-packages/"
                           "needle/needle3.cact"),
    ]
    for candidate in candidates:
        if os.path.isfile(candidate):
            return candidate
    return None


def find_header():
    """needle.h ships inside the neuralosd wheel (include/)."""
    try:
        from importlib import resources
        files = resources.files("neuralosd")
        for rel in ("include/needle.h", "neuralosd/include/needle.h"):
            candidate = files.joinpath(rel)
            if candidate.is_file():
                return str(candidate)
    except Exception:                              # noqa: BLE001
        pass
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidate = os.path.join(here, "include", "needle.h")
    return candidate if os.path.isfile(candidate) else None


def platform_bundle_name():
    """The release bundle name for THIS platform (macos-arm64, linux-x64, …)."""
    system = sys.platform
    machine = platform.machine().lower()
    if system == "darwin":
        # Bundles are arm64-only, like the binaries: an Intel Mac reports
        # "unsupported" rather than the name of a bundle that was never
        # published.
        return "macos-arm64" if machine in ("arm64", "aarch64") else "unsupported"
    if system == "win32":
        return "windows-x64"
    if system.startswith("linux"):
        return "linux-arm64" if machine in ("arm64", "aarch64") else "linux-x64"
    return "unknown"


def release_bundle_url():
    name = platform_bundle_name()
    if name in ("unknown", "unsupported"):
        return None
    return ("https://github.com/DrOlu/neuralosd/releases/latest/download/"
            "neuralosd-embed-%s.tar.gz" % name)


ABI = ("int needle_load(const void *weights, uint64_t len);\n"
       "int needle_init(const char *system, const char *tools_json, "
       "const char *index_path);\n"
       "int needle_complete(const char *text, int max_tokens, char *out, "
       "int out_len);\n"
       "int needle_embed(const char *text, float *out, int dim);"
       "  /* dim=0 returns the size */\n"
       "void needle_reset(void);")


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def cmd_info(a) -> int:
    lib, lib_err = find_engine_library()
    weights = find_weights()
    header = find_header()
    payload = {
        "platform_bundle": platform_bundle_name(),
        "release_bundle_url": release_bundle_url(),
        "engine_library": lib,
        "engine_library_note": lib_err,
        "weights": weights,
        "c_header": header,
        "weights_sha256": (_sha256(weights) if weights else None),
        "abi": ABI,
        "docs": "https://drolu.github.io/neuralosd/embedding/",
    }
    missing = [k for k, v in (("engine_library", lib),
                              ("weights", weights),
                              ("c_header", header)) if not v]
    if missing:
        payload["missing"] = missing
        payload["hint"] = ("pip install neuralos --platform <your-platform> "
                           "--only-binary :all: (or download the release "
                           "bundle) — see --help")
    if getattr(a, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=1))
    else:
        print("embed info — the sqlite-scale engine on this machine")
        print("  platform bundle : %s" % payload["platform_bundle"])
        print("  release bundle  : %s" % (payload["release_bundle_url"]
                                           or "n/a"))
        print("  engine library  : %s" % (lib or ("NOT FOUND: " + (lib_err or "?"))))
        print("  weights         : %s" % (weights or "NOT FOUND"))
        if weights:
            print("  weights sha256  : %s…" % payload["weights_sha256"][:16])
        print("  C header        : %s" % (header or "NOT FOUND"))
        print("  ABI:\n    " + ABI.replace("\n", "\n    "))
        if missing:
            print("  missing: %s — see the hint in --json output" % ", ".join(missing))
            return 1
    return 0 if not missing else (0 if getattr(a, "json", False) else 1)


def cmd_bundle(a) -> int:
    out = os.path.abspath(a.out)
    lib, lib_err = find_engine_library()
    weights = find_weights()
    header = find_header()
    problems = []
    if not lib:
        problems.append("engine library (%s)" % (lib_err or "not found"))
    if not weights:
        problems.append("weights (needle3.cact from the `neuralos` wheel)")
    if not header:
        problems.append("needle.h (ships in the neuralosd wheel)")
    if problems:
        print("error: cannot assemble a bundle — missing %s"
              % "; ".join(problems), file=sys.stderr)
        return 1
    os.makedirs(out, exist_ok=True)
    copied = []
    for src, name in ((lib, os.path.basename(lib)),
                      (weights, "needle3.cact"),
                      (header, "needle.h")):
        dest = os.path.join(out, name)
        with open(src, "rb") as fh_in, open(dest, "wb") as fh_out:
            fh_out.write(fh_in.read())
        copied.append(dest)
    lines = []
    for path in sorted(copied):
        lines.append("%s  %s" % (_sha256(path), os.path.basename(path)))
    sums = os.path.join(out, "SHA256SUMS")
    with open(sums, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    if getattr(a, "json", False):
        print(json.dumps({"bundle_dir": out, "files": [os.path.basename(c)
                                                       for c in copied],
                          "sha256sums": sums}, indent=1))
    else:
        print("embed bundle written to %s" % out)
        for line in lines:
            print("  " + line)
        print("point your host build at this directory; verify SHA256SUMS "
              "before load.\n"
              "CI release bundles additionally carry examples/embed/ with "
              "runnable hosts in C, Python, Go, Rust and Deno.")
    return 0


def run(a):
    if getattr(a, "embed_cmd", None) == "bundle":
        raise SystemExit(cmd_bundle(a))
    raise SystemExit(cmd_info(a))


def build_parser(sub):
    """Registered from cli.build_parser (kept here so the command owns its
    own flags)."""
    p = sub.add_parser("embed", help="Embed the on-device engine in another "
                                     "app (info / local bundle)")
    esub = p.add_subparsers(dest="embed_cmd")
    e_info = esub.add_parser("info", help="Engine paths, weights hash, ABI, "
                                          "matching release bundle")
    e_info.add_argument("--json", action="store_true",
                        help="machine-readable output")
    e_bundle = esub.add_parser("bundle", help="Assemble a local embed bundle "
                                              "(lib + weights + header + checksums)")
    e_bundle.add_argument("--out", default="./neuralosd-embed",
                          help="output directory (default: ./neuralosd-embed)")
    e_bundle.add_argument("--json", action="store_true",
                          help="machine-readable output")
    return p
