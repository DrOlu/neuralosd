"""Unit tests — `neuralosd embed` (info + bundle) and the help contract.

Engine parts (libneedle3, needle3.cact) may or may not exist in the test
environment: every test is honest in BOTH worlds — paths resolve when the
engine is installed, and the command degrades to clear, structured
not-found output when it is not.
"""
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from neuralosd._cmd import embed as embed_cmd          # noqa: E402
from neuralosd.help import TOPICS                       # noqa: E402


class _A:
    """Argument namespace stand-in."""
    json = False
    out = None


class TestEmbedInfo(unittest.TestCase):
    def test_platform_bundle_name_for_each_os(self):
        cases = {("darwin", "arm64"): "macos-arm64",
                 ("darwin", "x86_64"): "unsupported",
                 ("linux", "x86_64"): "linux-x64",
                 ("linux", "aarch64"): "linux-arm64",
                 ("win32", "AMD64"): "windows-x64"}
        for (sysname, machine), want in cases.items():
            with mock.patch.object(embed_cmd.sys, "platform", sysname), \
                 mock.patch.object(embed_cmd.platform, "machine",
                                   return_value=machine):
                self.assertEqual(embed_cmd.platform_bundle_name(), want,
                                 (sysname, machine))

    def test_release_url_follows_platform(self):
        with mock.patch.object(embed_cmd, "platform_bundle_name",
                               return_value="linux-x64"):
            self.assertIn("neuralosd-embed-linux-x64.tar.gz",
                          embed_cmd.release_bundle_url())
        # Intel macOS ships no bundle either
        with mock.patch.object(embed_cmd, "platform_bundle_name",
                               return_value="unsupported"):
            self.assertIsNone(embed_cmd.release_bundle_url())
        with mock.patch.object(embed_cmd, "platform_bundle_name",
                               return_value="unknown"):
            self.assertIsNone(embed_cmd.release_bundle_url())

    def test_info_never_crashes_without_engine(self):
        with mock.patch.object(embed_cmd, "find_engine_library",
                               return_value=(None, "not installed")), \
             mock.patch.object(embed_cmd, "find_weights",
                               return_value=None), \
             mock.patch.object(embed_cmd, "find_header",
                               return_value=None):
            payload = self._info_json()
        self.assertEqual(sorted(payload["missing"]),
                         ["c_header", "engine_library", "weights"])
        self.assertIn("pip install", payload["hint"])
        self.assertIsNone(payload["weights_sha256"])

    def test_info_json_with_all_parts_present(self):
        with mock.patch.object(embed_cmd, "find_engine_library",
                               return_value=("/tmp/libneedle3.so", None)), \
             mock.patch.object(embed_cmd, "find_weights",
                               return_value="/tmp/needle3.cact"), \
             mock.patch.object(embed_cmd, "find_header",
                               return_value="/tmp/needle.h"), \
             mock.patch.object(embed_cmd, "_sha256",
                               return_value="a" * 64):
            payload = self._info_json()
        self.assertNotIn("missing", payload)
        self.assertEqual(payload["engine_library"], "/tmp/libneedle3.so")
        self.assertEqual(payload["weights_sha256"], "a" * 64)
        self.assertIn("needle_complete", payload["abi"])

    def _info_json(self):
        a = _A()
        a.json = True
        buf = _capture(lambda: embed_cmd.cmd_info(a))
        return json.loads(buf)


class TestEmbedBundle(unittest.TestCase):
    def test_bundle_assembles_lib_weights_header_and_sums(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            src_dir = tempfile.mkdtemp()
            paths = {}
            for name, body in (("libneedle3.so", b"\xcf\xfa\xed\xfe" + b"0" * 16),
                               ("needle3.cact", b"CACT" + b"1" * 32),
                               ("needle.h", b"#ifndef NEEDLE_H\n")):
                p = os.path.join(src_dir, name)
                with open(p, "wb") as fh:
                    fh.write(body)
                paths[name] = p
            out = os.path.join(tmp, "bundle")
            with mock.patch.object(embed_cmd, "find_engine_library",
                                   return_value=(paths["libneedle3.so"], None)), \
                 mock.patch.object(embed_cmd, "find_weights",
                                   return_value=paths["needle3.cact"]), \
                 mock.patch.object(embed_cmd, "find_header",
                                   return_value=paths["needle.h"]):
                a = _A()
                a.out = out
                a.json = True
                buf = _capture(lambda: embed_cmd.cmd_bundle(a))
                payload = json.loads(buf)
            files = sorted(os.listdir(out))
            self.assertEqual(sorted(os.listdir(out)),
                             ["SHA256SUMS", "libneedle3.so",
                              "needle.h", "needle3.cact"])
            self.assertEqual(payload["files"],
                             ["libneedle3.so", "needle3.cact", "needle.h"])
            with open(os.path.join(out, "SHA256SUMS"),
                      encoding="utf-8") as fh:
                sums = fh.read()
            self.assertEqual(len(sums.strip().splitlines()), 3)
            for line in sums.strip().splitlines():
                digest, name = line.split()
                self.assertEqual(len(digest), 64)
                self.assertIn(name, paths)

    def test_bundle_refuses_honestly_without_engine_parts(self):
        with mock.patch.object(embed_cmd, "find_engine_library",
                               return_value=(None, "not installed")), \
             mock.patch.object(embed_cmd, "find_weights", return_value=None), \
             mock.patch.object(embed_cmd, "find_header", return_value=None):
            a = _A()
            a.out = "/tmp/should-not-exist-embed-bundle"
            a.json = True
            code, buf = _capture_code(lambda: embed_cmd.cmd_bundle(a))
        self.assertEqual(code, 1)
        self.assertNotIn("bundle_dir", buf)


class TestEmbedHelp(unittest.TestCase):
    def test_help_topic_exists_and_is_complete(self):
        entry = TOPICS["embed"]
        for field in ("summary", "description", "usage", "examples",
                      "exits", "safety"):
            self.assertTrue(entry[field], field)
        for phrase in ("embed info", "embed bundle", "SHA256SUMS"):
            self.assertIn(phrase, entry["description"] + entry["usage"]
                          + " ".join(entry["examples"]))
        # the safety contract is part of the help, not an afterthought
        self.assertIn("only selects", entry["safety"])

    def test_parser_registers_both_subcommands(self):
        import argparse
        from neuralosd._cmd.embed import build_parser
        ap = argparse.ArgumentParser()
        sub = ap.add_subparsers(dest="command")
        build_parser(sub)
        a = ap.parse_args(["embed", "info"])
        self.assertEqual(a.embed_cmd, "info")
        a = ap.parse_args(["embed", "bundle", "--out", "/tmp/x"])
        self.assertEqual(a.embed_cmd, "bundle")
        self.assertEqual(a.out, "/tmp/x")
        a = ap.parse_args(["embed"])          # default: info
        self.assertIsNone(a.embed_cmd)


def _capture(fn):
    import io
    import contextlib
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        fn()
    return buf.getvalue()


def _capture_code(fn):
    import io
    import contextlib
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            code = fn()
    except SystemExit as exc:
        code = exc.code
    return code, buf.getvalue()


if __name__ == "__main__":
    unittest.main()
