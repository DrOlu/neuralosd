#!/usr/bin/env python3
"""Embed the 121M neuralOS engine in ANY Python process — no packages.

    python3 ask_ctypes.py <libneedle3> <needle3.cact> <menu.json> "question"

This is the whole integration: load the 1.3 MB engine, feed it the 35 MB
weights, hand it a JSON tool menu, ask in natural language. The host app
executes whichever tool the model selects (here we just print the raw
selection) — deterministic, offline, on CPU.

The engine is NOT thread-safe across instances: one generation at a time.
"""
import ctypes
import json
import sys

BUFFER_SIZE = 65536


def main() -> int:
    if len(sys.argv) < 5:
        print(__doc__)
        return 2
    lib_path, weights_path, menu_path, question = sys.argv[1:5]

    lib = ctypes.CDLL(lib_path)
    lib.needle_load.argtypes = [ctypes.c_char_p, ctypes.c_uint64]
    lib.needle_load.restype = ctypes.c_int
    lib.needle_init.argtypes = [ctypes.c_char_p, ctypes.c_char_p,
                                ctypes.c_char_p]
    lib.needle_init.restype = ctypes.c_int
    lib.needle_complete.argtypes = [ctypes.c_char_p, ctypes.c_int,
                                    ctypes.c_char_p, ctypes.c_int]
    lib.needle_complete.restype = ctypes.c_int

    with open(weights_path, "rb") as fh:
        weights = fh.read()
    if lib.needle_load(weights, len(weights)) < 0:
        print("error: needle_load failed", file=sys.stderr)
        return 1

    system = ("You are an embedded assistant. Pick the ONE best tool for "
              "the request and answer from its result.")
    with open(menu_path, "r", encoding="utf-8") as fh:
        tools = fh.read()
    prefix = lib.needle_init(system.encode(), tools.encode(), None)
    if prefix < 0:
        print("error: needle_init failed (%d)" % prefix, file=sys.stderr)
        return 1

    out = ctypes.create_string_buffer(BUFFER_SIZE)
    code = lib.needle_complete(question.encode(), 256, out, BUFFER_SIZE)
    if code < 0:
        print("error: needle_complete failed (%d)" % code, file=sys.stderr)
        return 1
    response = out.value.decode("utf-8")
    print(json.dumps({"question": question, "engine_output": response},
                     ensure_ascii=False, indent=1))
    return 0 if response.strip() else 3


if __name__ == "__main__":
    raise SystemExit(main())
