from __future__ import annotations

import contextlib
import threading
import weakref
from typing import TYPE_CHECKING

import truststore
import truststore._api as truststore_api

if TYPE_CHECKING:
    import ssl
    from collections import abc


def _patch_openssl_configure_context() -> None:
    """Cache truststore's automatic Linux/OpenSSL verify-path setup per SSLContext.

    truststore's OpenSSL backend calls ctx.set_default_verify_paths() on every
    wrap_bio() / wrap_socket() call. On OpenSSL 3.0-3.3 (e.g. Debian 12, Ubuntu
    22.04/24.04), each repeated call appends a duplicate default CApath entry to
    X509_LOOKUP_store (fixed in OpenSSL 3.4, openssl/openssl#24140). Over hours
    of reusing aiohttp's shared SSLContext, every TLS handshake scans
    /usr/lib/ssl/certs N times (O(N^2) total opendir/getdents64 calls), stalling
    the asyncio event loop at 100% CPU (sethmlarson/truststore#212).
    """
    try:
        import truststore._openssl as truststore_openssl
    except ImportError:
        return

    orig_configure = getattr(truststore_openssl, "_configure_context", None)
    api_configure = getattr(truststore_api, "_configure_context", None)
    if (
        orig_configure is None
        or api_configure is not orig_configure
        or getattr(orig_configure, "_tdm_cached", False)
    ):
        return

    configure_lock = threading.RLock()
    configured_contexts: weakref.WeakSet[ssl.SSLContext] = weakref.WeakSet()

    @contextlib.contextmanager
    def _cached_configure_context(ctx: ssl.SSLContext) -> abc.Iterator[None]:
        with configure_lock:
            if ctx not in configured_contexts:
                with orig_configure(ctx):
                    pass
                configured_contexts.add(ctx)
        yield

    _cached_configure_context._tdm_cached = True  # type: ignore[attr-defined]
    truststore_openssl._configure_context = _cached_configure_context
    truststore_api._configure_context = _cached_configure_context


def inject_truststore() -> None:
    """Inject truststore into ssl and prevent repeated Linux CApath registration."""
    _patch_openssl_configure_context()
    truststore.inject_into_ssl()
