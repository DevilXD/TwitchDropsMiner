"""Regression tests for Linux OpenSSL truststore O(N^2) capath scan / 100% CPU hang."""

from __future__ import annotations

import ast
import gc
import os
import socket
import ssl
import tempfile
import threading
import types
import unittest
import weakref
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import aiohttp.connector
import truststore
import truststore._api as truststore_api
import truststore._openssl as truststore_openssl

from ssl_setup import inject_truststore


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _spy_set_default_verify_paths(ctx: truststore.SSLContext) -> list[int]:
    calls: list[int] = []
    orig = ctx._ctx.set_default_verify_paths

    def spy() -> None:
        calls.append(1)
        orig()

    ctx._ctx.set_default_verify_paths = spy  # type: ignore[method-assign]
    return calls


class TestLinuxTruststoreSetup(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmpdir.name)
        self.capath = self.tmp_path / "certs"
        self.capath.mkdir()
        (self.capath / "002c0b4f.0").write_text("", encoding="utf-8")

        self._orig_openssl_configure = truststore_openssl._configure_context
        self._orig_api_configure = truststore_api._configure_context
        self._orig_api_verify = truststore_api._verify_peercerts_impl
        self._orig_get_default = truststore_openssl.ssl.get_default_verify_paths
        self._orig_listdir = truststore_openssl.os.listdir
        self._orig_candidates = truststore_openssl._CA_FILE_CANDIDATES

        truststore_api._configure_context = self._orig_openssl_configure
        truststore_api._verify_peercerts_impl = truststore_openssl._verify_peercerts_impl
        truststore_openssl._configure_context = self._orig_openssl_configure

        self.counters = {
            "get_default_verify_paths": 0,
            "listdir": 0,
        }
        defaults = types.SimpleNamespace(
            cafile=None,
            capath=str(self.capath),
            openssl_cafile_env="SSL_CERT_FILE",
            openssl_cafile=str(self.tmp_path / "cert.pem"),
            openssl_capath_env="SSL_CERT_DIR",
            openssl_capath=str(self.capath),
        )

        def fake_get_default_verify_paths():
            self.counters["get_default_verify_paths"] += 1
            return defaults

        real_listdir = os.listdir

        def spy_listdir(path="."):
            if os.fspath(path) == str(self.capath):
                self.counters["listdir"] += 1
            return real_listdir(path)

        truststore_openssl.ssl.get_default_verify_paths = fake_get_default_verify_paths
        truststore_openssl.os.listdir = spy_listdir

    def tearDown(self) -> None:
        truststore.extract_from_ssl()
        truststore_openssl._configure_context = self._orig_openssl_configure
        truststore_api._configure_context = self._orig_api_configure
        truststore_api._verify_peercerts_impl = self._orig_api_verify
        truststore_openssl.ssl.get_default_verify_paths = self._orig_get_default
        truststore_openssl.os.listdir = self._orig_listdir
        truststore_openssl._CA_FILE_CANDIDATES = self._orig_candidates
        self._tmpdir.cleanup()

    def test_reused_ssl_context_configures_verify_paths_once(self) -> None:
        inject_truststore()

        ctx = aiohttp.connector._make_ssl_context(verified=True)
        self.assertIsInstance(ctx, truststore.SSLContext)
        set_default_calls = _spy_set_default_verify_paths(ctx)

        for _ in range(50):
            ctx.wrap_bio(
                ssl.MemoryBIO(),
                ssl.MemoryBIO(),
                server_hostname="gql.twitch.tv",
            )

        self.assertEqual(len(set_default_calls), 1)
        self.assertEqual(self.counters["get_default_verify_paths"], 1)
        self.assertEqual(self.counters["listdir"], 1)

    def test_reused_ssl_context_wrap_socket_configures_once(self) -> None:
        inject_truststore()

        ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        set_default_calls = _spy_set_default_verify_paths(ctx)

        for _ in range(10):
            s1, s2 = socket.socketpair()
            try:
                wrapped = ctx.wrap_socket(
                    s1,
                    do_handshake_on_connect=False,
                    server_hostname="gql.twitch.tv",
                )
                wrapped.close()
            finally:
                s1.close()
                s2.close()

        self.assertEqual(len(set_default_calls), 1)
        self.assertEqual(self.counters["listdir"], 1)

    def test_separate_contexts_each_configured_once_and_gc_collected(self) -> None:
        inject_truststore()

        ctx1 = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx2 = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        calls1 = _spy_set_default_verify_paths(ctx1)
        calls2 = _spy_set_default_verify_paths(ctx2)
        ref1 = weakref.ref(ctx1._ctx)

        for _ in range(5):
            ctx1.wrap_bio(ssl.MemoryBIO(), ssl.MemoryBIO(), server_hostname="usher.ttvnw.net")
            ctx2.wrap_bio(
                ssl.MemoryBIO(), ssl.MemoryBIO(), server_hostname="pubsub-edge.twitch.tv"
            )

        self.assertEqual(len(calls1), 1)
        self.assertEqual(len(calls2), 1)
        self.assertEqual(self.counters["listdir"], 2)

        del ctx1, calls1
        gc.collect()
        self.assertIsNone(ref1())

    def test_fallback_cafile_loaded_once_per_context(self) -> None:
        fallback_ca = self.tmp_path / "ca-bundle.crt"
        fallback_ca.write_text("", encoding="utf-8")

        truststore_openssl.ssl.get_default_verify_paths = (
            lambda: types.SimpleNamespace(cafile=None, capath=None)
        )
        truststore_openssl._CA_FILE_CANDIDATES = [str(fallback_ca)]

        inject_truststore()
        ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        loaded_cafiles: list[object] = []

        def fake_load_verify_locations(cafile=None, capath=None, cadata=None):
            loaded_cafiles.append(cafile)

        ctx._ctx.load_verify_locations = fake_load_verify_locations  # type: ignore[method-assign]

        for _ in range(10):
            ctx.wrap_bio(ssl.MemoryBIO(), ssl.MemoryBIO(), server_hostname="www.twitch.tv")

        self.assertEqual(loaded_cafiles, [str(fallback_ca)])

    def test_explicit_set_default_verify_paths_still_passes_through(self) -> None:
        inject_truststore()

        ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        set_default_calls = _spy_set_default_verify_paths(ctx)

        ctx.wrap_bio(ssl.MemoryBIO(), ssl.MemoryBIO(), server_hostname="gql.twitch.tv")
        ctx.wrap_bio(ssl.MemoryBIO(), ssl.MemoryBIO(), server_hostname="gql.twitch.tv")
        self.assertEqual(len(set_default_calls), 1)

        ctx.set_default_verify_paths()
        self.assertEqual(len(set_default_calls), 2)

    def test_failed_configuration_is_not_cached(self) -> None:
        inject_truststore()

        ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        attempts = 0
        orig = ctx._ctx.set_default_verify_paths

        def flaky_set_default():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("transient cert store error")
            orig()

        ctx._ctx.set_default_verify_paths = flaky_set_default  # type: ignore[method-assign]

        with self.assertRaisesRegex(OSError, "transient cert store error"):
            ctx.wrap_bio(ssl.MemoryBIO(), ssl.MemoryBIO(), server_hostname="gql.twitch.tv")

        ctx.wrap_bio(ssl.MemoryBIO(), ssl.MemoryBIO(), server_hostname="gql.twitch.tv")
        ctx.wrap_bio(ssl.MemoryBIO(), ssl.MemoryBIO(), server_hostname="gql.twitch.tv")
        self.assertEqual(attempts, 2)

    def test_inject_truststore_is_idempotent(self) -> None:
        inject_truststore()
        wrapped = truststore_api._configure_context

        inject_truststore()
        self.assertIs(truststore_api._configure_context, wrapped)

    def test_non_openssl_backend_is_untouched(self) -> None:
        sentinel = object()
        truststore_api._configure_context = sentinel
        inject_truststore()
        self.assertIs(truststore_api._configure_context, sentinel)

    def test_reentrant_configuration_does_not_deadlock(self) -> None:
        inject_truststore()

        nested_done = False
        outer_ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        orig = outer_ctx._ctx.set_default_verify_paths

        def reentrant_set_default():
            nonlocal nested_done
            orig()
            if not nested_done:
                nested_done = True
                inner_ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                inner_ctx.wrap_bio(
                    ssl.MemoryBIO(), ssl.MemoryBIO(), server_hostname="localhost"
                )

        outer_ctx._ctx.set_default_verify_paths = reentrant_set_default  # type: ignore[method-assign]
        outer_ctx.wrap_bio(ssl.MemoryBIO(), ssl.MemoryBIO(), server_hostname="localhost")
        self.assertTrue(nested_done)

    def test_concurrent_wrap_bio_configures_once(self) -> None:
        inject_truststore()

        ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        set_default_calls = _spy_set_default_verify_paths(ctx)
        barrier = threading.Barrier(8)

        def worker(_: int) -> None:
            barrier.wait(timeout=5)
            for _ in range(10):
                ctx.wrap_bio(
                    ssl.MemoryBIO(), ssl.MemoryBIO(), server_hostname="gql.twitch.tv"
                )

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(worker, range(8)))

        self.assertEqual(len(set_default_calls), 1)

    def test_main_injects_truststore_before_twitch_import(self) -> None:
        source = (PROJECT_ROOT / "main.py").read_text(encoding="utf-8")
        tree = ast.parse(source)

        inject_line: int | None = None
        raw_inject_line: int | None = None
        twitch_import_line: int | None = None

        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name) and node.func.id == "inject_truststore":
                    inject_line = node.lineno
                elif (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == "inject_into_ssl"
                ):
                    raw_inject_line = node.lineno
            elif isinstance(node, ast.ImportFrom) and node.module == "twitch":
                twitch_import_line = node.lineno

        self.assertIsNone(raw_inject_line)
        self.assertIsNotNone(inject_line)
        self.assertIsNotNone(twitch_import_line)
        assert inject_line is not None and twitch_import_line is not None
        self.assertLess(inject_line, twitch_import_line)


if __name__ == "__main__":
    unittest.main()
