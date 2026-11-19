"""Mutual TLS for the relay's own traffic (common/tls.py, tools/make_certs.py, compose.tls.yaml)."""

import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import hermetic  # noqa: F401  (no real API keys or deployment settings leak into the run)

try:
    import cryptography  # noqa: F401  (only to create test certificates; the relay itself needs only ssl)
except ImportError:
    cryptography = None

from common import netutil, tls
from common.protocol import decode_stream, encode, recv_one
from test_broker_server import wait_for

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))


def certificates(directory):
    import make_certs
    return make_certs.make(Path(directory))


@unittest.skipUnless(cryptography is not None, "cryptography is not installed (needed only to make test certificates)")
class TlsTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.files = certificates(directory.name)
        self.env = {"POLYGLOT_TLS_CERT": str(self.files["cert"]), "POLYGLOT_TLS_KEY": str(self.files["key"]),
                    "POLYGLOT_TLS_CA": str(self.files["ca"])}
        patcher = mock.patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)
        tls._cache.clear()
        self.addCleanup(tls._cache.clear)

    def tls_server(self, handler):
        """A one-connection TLS server on localhost running `handler(conn)`; returns its port."""
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(4)
        self.addCleanup(server.close)

        def serve():
            try:
                conn, _ = server.accept()
                conn = tls.server_wrap(conn)
                handler(conn)
            except OSError:
                pass
        threading.Thread(target=serve, daemon=True).start()
        return server.getsockname()[1]


class SettingsTests(unittest.TestCase):
    def test_tls_needs_all_three_settings(self):
        with mock.patch.dict(os.environ, {"POLYGLOT_TLS_CERT": "a", "POLYGLOT_TLS_KEY": "b", "POLYGLOT_TLS_CA": ""}):
            self.assertFalse(tls.enabled())
        with mock.patch.dict(os.environ, {"POLYGLOT_TLS_CERT": "a", "POLYGLOT_TLS_KEY": "b", "POLYGLOT_TLS_CA": "c"}):
            self.assertTrue(tls.enabled())

    def test_without_tls_a_connection_is_a_plain_socket(self):
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        self.addCleanup(server.close)
        with netutil.connect("127.0.0.1", server.getsockname()[1], 2) as sock:
            self.assertNotIn("SSL", type(sock).__name__)


class HandshakeTests(TlsTestCase):
    def test_both_sides_with_cluster_certificates_talk_encrypted(self):
        def handler(conn):
            conn.sendall(encode({"type": "heartbeat_ack", "sender_id": 1}))
        port = self.tls_server(handler)
        with netutil.connect("127.0.0.1", port, 3) as sock:
            self.assertIn("SSL", type(sock).__name__)
            self.assertEqual(recv_one(sock)["type"], "heartbeat_ack")
            self.assertTrue(sock.version().startswith("TLSv1."))

    def read_as(self, port, context):
        """What a client with this TLS context receives (TLS 1.3 may finish the client's side of the handshake
        and only then close the connection, so a refusal shows as an error or as nothing at all)."""
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=3) as raw:
                with context.wrap_socket(raw) as sock:
                    sock.sendall(b"hello\n")
                    return sock.recv(100)
        except OSError:
            return b""

    def test_a_client_without_a_certificate_is_never_served(self):
        import ssl
        served = []
        port = self.tls_server(lambda conn: served.append(True) or conn.sendall(b"secret\n"))
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.load_verify_locations(str(self.files["ca"]))
        self.assertNotIn(b"secret", self.read_as(port, context))
        self.assertEqual(served, [])

    def test_a_certificate_from_another_ca_is_never_served(self):
        import ssl
        served = []
        port = self.tls_server(lambda conn: served.append(True) or conn.sendall(b"secret\n"))
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        files = certificates(other.name)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.load_cert_chain(str(files["cert"]), str(files["key"]))
        context.load_verify_locations(str(self.files["ca"]))          # it even trusts our server
        self.assertNotIn(b"secret", self.read_as(port, context))
        self.assertEqual(served, [])

    def test_a_client_refuses_a_server_from_another_ca(self):
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        files = certificates(other.name)
        import ssl
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)                    # a server with the other CA's certificate
        context.load_cert_chain(str(files["cert"]), str(files["key"]))
        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        self.addCleanup(server.close)

        def serve():
            try:
                conn, _ = server.accept()
                with context.wrap_socket(conn, server_side=True) as wrapped:
                    wrapped.sendall(b"secret\n")
            except OSError:
                pass
        threading.Thread(target=serve, daemon=True).start()
        port = server.getsockname()[1]
        with self.assertRaises(OSError):
            netutil.connect("127.0.0.1", port, 3)                          # our client does not trust it

    def test_a_plaintext_client_gets_nothing(self):
        port = self.tls_server(lambda conn: conn.sendall(b"secret\n"))
        with socket.create_connection(("127.0.0.1", port), timeout=3) as sock:
            sock.sendall(encode({"type": "heartbeat", "sender_id": 9}))
            try:
                data = sock.recv(100)
            except OSError:
                data = b""
        self.assertNotIn(b"secret", data)


class FramingTests(TlsTestCase):
    def test_frames_arriving_together_are_split_correctly_over_tls(self):
        def handler(conn):
            conn.sendall(encode({"type": "register_ack", "accepted": True}) + encode({"type": "heartbeat", "n": 1})
                         + encode({"type": "heartbeat", "n": 2}))
            time.sleep(0.2)
            conn.close()
        port = self.tls_server(handler)
        with netutil.connect("127.0.0.1", port, 3) as sock:
            self.assertEqual(recv_one(sock)["type"], "register_ack")         # read ahead: the rest is kept
            self.assertEqual([m["n"] for m in decode_stream(sock)], [1, 2])

    def test_two_reads_of_one_frame_each(self):
        port = self.tls_server(lambda conn: conn.sendall(encode({"type": "heartbeat", "n": 1}) + encode({"type": "heartbeat", "n": 2})))
        with netutil.connect("127.0.0.1", port, 3) as sock:
            self.assertEqual((recv_one(sock)["n"], recv_one(sock)["n"]), (1, 2))


class Recorder:
    """A TCP relay between a client and a server that keeps every byte it carries - an eavesdropper."""

    def __init__(self, target_port):
        self.seen = bytearray()
        self.server = socket.socket()
        self.server.bind(("127.0.0.1", 0))
        self.server.listen(4)
        self.port = self.server.getsockname()[1]
        self.target = target_port
        threading.Thread(target=self._accept, daemon=True).start()

    def _pipe(self, source, sink):
        try:
            while True:
                data = source.recv(65536)
                if not data:
                    break
                self.seen.extend(data)
                sink.sendall(data)
        except OSError:
            pass
        finally:
            for s in (source, sink):
                try:
                    s.close()
                except OSError:
                    pass

    def _accept(self):
        while True:
            try:
                client, _ = self.server.accept()
            except OSError:
                return
            upstream = socket.create_connection(("127.0.0.1", self.target))
            threading.Thread(target=self._pipe, args=(client, upstream), daemon=True).start()
            threading.Thread(target=self._pipe, args=(upstream, client), daemon=True).start()

    def close(self):
        self.server.close()


class RealClusterTests(TlsTestCase):
    """Two brokers and a translator worker as real processes, all with TLS; an eavesdropper sees no protocol."""

    PORTS = (17841, 17842)

    def start(self, extra_env):
        env = {**os.environ, **extra_env, "POLYGLOT_BROKER_COUNT": "2",
               "POLYGLOT_BROKER_1_HOST": "127.0.0.1", "POLYGLOT_BROKER_2_HOST": "127.0.0.1",
               "POLYGLOT_BROKER_1_PORT": str(self.PORTS[0]), "POLYGLOT_BROKER_2_PORT": str(self.PORTS[1]),
               "POLYGLOT_HEARTBEAT_INTERVAL": "0.2", "POLYGLOT_HEARTBEAT_TIMEOUT": "0.6",
               "POLYGLOT_ELECTION_TIMEOUT": "0.2", "POLYGLOT_CONNECT_TIMEOUT": "0.5"}
        processes = [subprocess.Popen([sys.executable, *cmd], cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                     for cmd in (["broker.py", "--id", "1"], ["broker.py", "--id", "2"], ["translator_worker.py", "--lang", "th", "--mock"])]

        def stop():
            for p in processes:
                p.terminate()
            for p in processes:
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
        self.addCleanup(stop)

    def status(self, port):
        try:
            with netutil.connect("127.0.0.1", port, 1) as sock:
                sock.settimeout(1)
                sock.sendall(encode({"type": "heartbeat", "sender_id": "dashboard", "role": "broker"}))
                return recv_one(sock)
        except OSError:
            return None

    def test_the_cluster_runs_over_tls_and_an_eavesdropper_sees_no_protocol(self):
        self.start(self.env)
        self.assertTrue(wait_for(lambda: any(m.get("lang") == "th" for m in (self.status(self.PORTS[1]) or {}).get("members", [])), 20),
                        "the worker did not register over TLS")
        recorder = Recorder(self.PORTS[1])
        self.addCleanup(recorder.close)
        reply = self.status(recorder.port)
        self.assertTrue(reply and reply.get("is_leader"))
        time.sleep(0.2)
        self.assertGreater(len(recorder.seen), 100)
        for visible in (b"heartbeat", b"is_leader", b"members", b'"type"'):
            self.assertNotIn(visible, bytes(recorder.seen))
        healthcheck = subprocess.run([sys.executable, "-m", "common.healthcheck", "--port", str(self.PORTS[0])], cwd=ROOT,
                                     env={**os.environ, **self.env}, capture_output=True, timeout=15)
        self.assertEqual(healthcheck.returncode, 0, healthcheck.stderr)

    def test_without_tls_the_same_eavesdropper_reads_everything(self):
        plain = {"POLYGLOT_TLS_CERT": "", "POLYGLOT_TLS_KEY": "", "POLYGLOT_TLS_CA": ""}
        with mock.patch.dict(os.environ, plain):
            self.start(plain)
            self.assertTrue(wait_for(lambda: self.status(self.PORTS[1]) is not None, 15))
            recorder = Recorder(self.PORTS[1])
            self.addCleanup(recorder.close)
            self.status(recorder.port)
            time.sleep(0.2)
        self.assertIn(b"heartbeat", bytes(recorder.seen))

    def test_a_plaintext_process_cannot_talk_to_a_tls_broker(self):
        self.start(self.env)
        self.assertTrue(wait_for(lambda: self.status(self.PORTS[1]) is not None, 15))
        with socket.create_connection(("127.0.0.1", self.PORTS[1]), timeout=3) as sock:
            sock.sendall(encode({"type": "register", "role": "worker", "lang": "th", "worker_id": "intruder", "host": "x", "port": 1}))
            try:
                answer = sock.recv(200)
            except OSError:
                answer = b""
        self.assertNotIn(b"register_ack", answer)
        members = (self.status(self.PORTS[1]) or {}).get("members", [])
        self.assertNotIn("intruder", [m.get("worker_id") for m in members])


class MakeCertsTests(unittest.TestCase):
    @unittest.skipUnless(cryptography is not None, "cryptography is not installed")
    def test_the_tool_writes_a_ca_and_a_node_certificate_signed_by_it(self):
        import make_certs
        from cryptography import x509
        with tempfile.TemporaryDirectory() as directory:
            files = make_certs.make(Path(directory))
            ca = x509.load_pem_x509_certificate(files["ca"].read_bytes())
            node = x509.load_pem_x509_certificate(files["cert"].read_bytes())
            self.assertEqual(node.issuer, ca.subject)
            ca.public_key().verify(node.signature, node.tbs_certificate_bytes,
                                   __import__("cryptography.hazmat.primitives.asymmetric.ec", fromlist=["ECDSA"]).ECDSA(node.signature_hash_algorithm))
            names = node.extensions.get_extension_for_class(x509.SubjectAlternativeName).value.get_values_for_type(x509.DNSName)
            self.assertIn("broker-1", names)

    def test_certificates_are_kept_out_of_git_and_images(self):
        # Inside the Docker image .gitignore is itself left out (by .dockerignore), so check what is there.
        checked = 0
        for name, entry in ((".gitignore", "certs/"), (".dockerignore", "certs")):
            if (ROOT / name).exists():
                self.assertIn(entry, (ROOT / name).read_text(encoding="utf-8").splitlines(), name)
                checked += 1
        if not checked:
            self.skipTest("no ignore files in this copy of the project")


if __name__ == "__main__":
    unittest.main()
