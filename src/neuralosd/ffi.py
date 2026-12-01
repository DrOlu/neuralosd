"""ctypes bindings for libneedle3 — the on-device engine's C ABI.

This is the embed point for hosts that want the 121M model without the
Python runtime. The ABI is documented in `src/neuralosd/include/needle.h`
and already shipped inside the needle wheel.

The library is not thread-safe across instances: one generation is active
at a time. Callers that mix instances must serialise `complete` / `embed`.
"""
from __future__ import annotations

import ctypes
import json
import os
from typing import Optional

_LIB_CANDIDATES = [
    # venv / pip install needle
    "~/.neuralosd/venv/lib/python3.14/site-packages/needle/libneedle3.dylib",
    "~/.neuralosd/venv/lib/python3.14/site-packages/needle/libneedle3.so",
    # frozen / packaged
    "libneedle3.dylib",
    "libneedle3.so",
]

_ERROR_BUF = 512


class NeedleError(RuntimeError):
    """The engine failed to load, initialise, complete, or embed."""


def _expand(path: str) -> str:
    return os.path.expanduser(path)


def _needle_package_dirs():
    """Directories of an installed `needle` wheel, if any."""
    try:
        import importlib.util
        spec = importlib.util.find_spec("needle")
    except (ImportError, ValueError):
        return []
    if not spec or not spec.submodule_search_locations:
        return []
    return list(spec.submodule_search_locations)


def find_library() -> str:
    """Return a path to libneedle3, or raise NeedleError.

    Search order: $NEURALOSD_NEEDLE_LIB, the known venv/frozen spots,
    the installed `needle` wheel (any Python, not just the 3.14 venv),
    then beside the running interpreter.
    """
    env = os.environ.get("NEURALOSD_NEEDLE_LIB")
    if env and os.path.isfile(env):
        return env
    for raw in _LIB_CANDIDATES:
        path = _expand(raw)
        if os.path.isfile(path):
            return path
    for root in _needle_package_dirs():
        for name in ("libneedle3.dylib", "libneedle3.so"):
            path = os.path.join(root, name)
            if os.path.isfile(path):
                return path
    # Next to the running interpreter (frozen builds)
    exe_dir = os.path.dirname(os.path.abspath(os.sys.executable))
    for name in ("libneedle3.dylib", "libneedle3.so"):
        path = os.path.join(exe_dir, name)
        if os.path.isfile(path):
            return path
    raise NeedleError(
        "libneedle3 not found (set NEURALOSD_NEEDLE_LIB, pip install needle, "
        "or place the library beside the binary)")


def _bind(lib, generation: int = 3) -> None:
    lib.needle_init.argtypes = [ctypes.c_char_p, ctypes.c_char_p,
                                ctypes.c_char_p]
    lib.needle_init.restype = ctypes.c_int
    lib.needle_complete.argtypes = [ctypes.c_char_p, ctypes.c_int,
                                    ctypes.c_char_p, ctypes.c_int]
    lib.needle_complete.restype = ctypes.c_int
    lib.needle_reset.argtypes = []
    lib.needle_reset.restype = None
    lib.needle_load.argtypes = [ctypes.c_char_p, ctypes.c_uint64]
    lib.needle_load.restype = ctypes.c_int
    lib.needle_last_error.argtypes = []
    lib.needle_last_error.restype = ctypes.c_char_p
    if generation >= 3:
        lib.needle_embed.argtypes = [
            ctypes.c_char_p, ctypes.POINTER(ctypes.c_float), ctypes.c_int]
        lib.needle_embed.restype = ctypes.c_int


class Needle:
    """A loaded Needle engine. One generation active at a time."""

    def __init__(self, weights: Optional[str] = None,
                 system: str = "answer from the menu probes.",
                 tools_json: str = "[]", index: Optional[str] = None,
                 buffer_size: int = 8192, generation: int = 3):
        if generation not in (2, 3):
            raise NeedleError(f"unsupported needle generation: {generation}")
        library = find_library()
        self.lib = ctypes.CDLL(library)
        _bind(self.lib, generation)
        self.generation = generation
        self.buffer = ctypes.create_string_buffer(buffer_size)
        self.buffer_size = buffer_size
        self._closed = False
        self._system = system.encode("utf-8")
        self._tools = (tools_json if isinstance(tools_json, str)
                       else json.dumps(tools_json)).encode("utf-8")
        self._index = (os.fspath(index).encode("utf-8")
                       if index else None)
        if weights:
            data = open(weights, "rb").read() if os.path.isfile(weights) \
                else weights.encode("utf-8") if isinstance(weights, str) \
                else weights
            if self.lib.needle_load(data, len(data)) < 0:
                raise NeedleError(f"needle_load failed for {weights}")
        if self.lib.needle_init(self._system, self._tools,
                                self._index) < 0:
            raise NeedleError("needle_init failed")

    def complete(self, text: str, max_new_tokens: int = 512) -> str:
        if self._closed:
            raise NeedleError("Needle instance is closed")
        code = self.lib.needle_complete(text.encode("utf-8"),
                                        int(max_new_tokens),
                                        self.buffer, self.buffer_size)
        if code < 0:
            err = self.lib.needle_last_error()
            raise NeedleError(f"needle_complete failed ({code}): "
                              f"{err.decode() if err else 'unknown'}")
        return self.buffer.value.decode("utf-8", errors="replace")

    def embed(self, text: str) -> list[float]:
        if self.generation < 3:
            raise NeedleError("embeddings require a Needle 3 model")
        if self._closed:
            raise NeedleError("Needle instance is closed")
        dim = self.lib.needle_embed(text.encode("utf-8"), None, 0)
        if dim <= 0:
            raise NeedleError(f"needle_embed failed (code {dim})")
        embedding = (ctypes.c_float * dim)()
        code = self.lib.needle_embed(text.encode("utf-8"), embedding, dim)
        if code != dim:
            raise NeedleError(f"needle_embed failed (code {code})")
        return list(embedding)

    def reset(self) -> None:
        self.lib.needle_reset()

    def close(self) -> None:
        self._closed = True


def _weights_from_cact(path: str) -> bytes:
    """Read the .cact archive bytes for needle_load."""
    with open(path, "rb") as fh:
        return fh.read()


def find_weights() -> str:
    """Return a path to needle3.cact, or raise NeedleError.

    Search order: $NEURALOSD_NEEDLE_CACT, the known 3.14 venv, the
    installed `needle` wheel (any Python).
    """
    env = os.environ.get("NEURALOSD_NEEDLE_CACT")
    if env and os.path.isfile(env):
        return env
    default = os.path.expanduser(
        "~/.neuralosd/venv/lib/python3.14/site-packages/needle/needle3.cact")
    if os.path.isfile(default):
        return default
    for root in _needle_package_dirs():
        path = os.path.join(root, "needle3.cact")
        if os.path.isfile(path):
            return path
    raise NeedleError(
        "needle3.cact not found (set NEURALOSD_NEEDLE_CACT or pip install "
        "needle)")


class LoadedNeedle(Needle):
    """A Needle engine with weights loaded from a .cact archive."""

    def __init__(self, weights_path: Optional[str] = None, **kw):
        if weights_path is None:
            weights_path = find_weights()
        super().__init__(weights=weights_path, **kw)
