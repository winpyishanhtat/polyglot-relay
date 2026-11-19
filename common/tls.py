"""Encryption for the relay's own TCP traffic: mutual TLS with a private cluster CA.

Set all three of POLYGLOT_TLS_CERT, POLYGLOT_TLS_KEY and POLYGLOT_TLS_CA (tools/make_certs.py writes them, and
compose.tls.yaml mounts them) and every connection between brokers, workers, the dashboard and caption listeners
is encrypted. Both ends must present a certificate signed by the cluster CA, so TLS also authenticates: a process
without such a certificate cannot even complete the handshake. Host names are not checked, because containers
are addressed by changing IPs and service names; the private CA is the trust anchor. The cluster secret
(POLYGLOT_CLUSTER_SECRET) still works on top, for defence in depth. Without the settings nothing changes.
"""
from __future__ import annotations

import os
import socket
import ssl
import threading

HANDSHAKE_TIMEOUT = 5.0
_lock = threading.Lock()
_cache: dict[tuple, tuple[ssl.SSLContext, ssl.SSLContext]] = {}


def settings() -> tuple[str, str, str] | None:
    paths = (os.getenv("POLYGLOT_TLS_CERT") or "", os.getenv("POLYGLOT_TLS_KEY") or "", os.getenv("POLYGLOT_TLS_CA") or "")
    return paths if all(paths) else None


def enabled() -> bool:
    return settings() is not None


def _contexts() -> tuple[ssl.SSLContext, ssl.SSLContext]:
    paths = settings()
    if paths is None:
        raise RuntimeError("TLS is not configured")
    with _lock:
        cached = _cache.get(paths)
        if cached:
            return cached
        cert, key, ca = paths
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        client = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        for context in (server, client):
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(cert, key)
            context.load_verify_locations(ca)
            context.verify_mode = ssl.CERT_REQUIRED          # both sides must show a cluster certificate
        client.check_hostname = False                         # the cluster CA, not a host name, is what is trusted
        _cache[paths] = (server, client)
        return server, client


def client_wrap(sock: socket.socket) -> socket.socket:
    """Encrypt an outgoing connection (the handshake runs within the socket's timeout)."""
    _server, client = _contexts()
    try:
        return client.wrap_socket(sock)
    except (OSError, ValueError):
        sock.close()
        raise


def server_wrap(sock: socket.socket) -> socket.socket:
    """Encrypt an accepted connection; the peer must present a cluster certificate within HANDSHAKE_TIMEOUT."""
    server, _client = _contexts()
    previous = sock.gettimeout()
    sock.settimeout(HANDSHAKE_TIMEOUT)
    try:
        wrapped = server.wrap_socket(sock, server_side=True)
    except (OSError, ValueError):
        sock.close()
        raise
    wrapped.settimeout(previous)
    return wrapped
