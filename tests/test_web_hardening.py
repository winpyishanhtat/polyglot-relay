"""The dashboard's defences found by the security review: cross-site changes (CSRF), request bodies with a
negative length or the wrong shape, room slots that a stranger could use up, and floods of connections or
push streams. Also that Compose publishes the dashboard on 127.0.0.1 unless told otherwise."""

import json
import os
import pathlib
import re
import socket
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

import hermetic  # noqa: F401  (drops real API keys so no test reaches the network)

import web_ui
from web_ui import DashboardHandler, DashboardRuntime, DashboardServer

ROOT = pathlib.Path(__file__).resolve().parent.parent


def wait_for(condition, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


class ServerTestCase(unittest.TestCase):
    env: dict = {}

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"POLYGLOT_HISTORY_FILE": "", "POLYGLOT_ACCESS_TOKEN": "",
                                               "POLYGLOT_VIEW_TOKEN": "", "POLYGLOT_MAX_ROOMS": "5", **self.env})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.runtime = DashboardRuntime()
        self.runtime.producer = mock.Mock()
        DashboardHandler.runtime = self.runtime
        DashboardHandler.limiter = web_ui.RequestRateLimiter()
        self.server = DashboardServer(("127.0.0.1", 0), DashboardHandler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.runtime.stop)

    def post(self, path, body, headers=None, raw=False):
        data = body if raw else json.dumps(body).encode()
        request = urllib.request.Request(self.base + path, data=data, method="POST",
                                         headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read() or b"{}")

    def raw(self, data: bytes, timeout=5.0) -> bytes:
        """Send bytes as they are and read until the server closes the connection."""
        with socket.create_connection(("127.0.0.1", self.port), timeout=timeout) as conn:
            conn.sendall(data)
            reply = b""
            while chunk := conn.recv(65536):
                reply += chunk
            return reply

    def submitted(self):
        return list(self.runtime.outbox.queue)


class CrossSiteTests(ServerTestCase):
    env = {"POLYGLOT_ALLOWED_ORIGINS": "https://captions.example.org/"}

    def test_a_post_from_another_website_is_refused_and_does_nothing(self):
        for origin in ("https://evil.example", "null", f"http://127.0.0.1:{self.port}.evil.example"):
            with self.subTest(origin=origin):
                status, body = self.post("/api/captions", {"text": "from elsewhere", "source_lang": "en"},
                                         {"Origin": origin, "Content-Type": "text/plain"})
                self.assertEqual(status, 403)
                self.assertIn("own page", body["error"])
        status, _ = self.post("/api/clear", {}, {"Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(self.submitted(), [])

    def test_the_dashboards_own_page_may_post(self):
        status, _ = self.post("/api/captions", {"text": "from the page", "source_lang": "en"},
                              {"Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(status, 202)
        self.assertEqual(self.submitted(), [("from the page", "en")])

    def test_an_origin_listed_for_a_reverse_proxy_may_post(self):
        status, _ = self.post("/api/captions", {"text": "via the proxy", "source_lang": "en"},
                              {"Origin": "https://CAPTIONS.example.org"})
        self.assertEqual(status, 202)

    def test_scripts_without_an_origin_still_work(self):
        status, _ = self.post("/api/captions", {"text": "from curl", "source_lang": "en"})
        self.assertEqual(status, 202)

    def test_a_cross_site_fetch_without_origin_is_refused(self):
        status, _ = self.post("/api/captions", {"text": "x", "source_lang": "en"}, {"Sec-Fetch-Site": "cross-site"})
        self.assertEqual(status, 403)

    def test_reading_is_not_affected(self):
        request = urllib.request.Request(self.base + "/api/status", headers={"Origin": "https://evil.example"})
        with urllib.request.urlopen(request, timeout=5) as response:
            self.assertEqual(response.status, 200)


class RequestBodyTests(ServerTestCase):
    def test_a_negative_content_length_is_refused_at_once(self):
        # It used to pass the size check and make the server read until the client stopped sending.
        start = time.monotonic()
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as conn:
            conn.sendall(b"POST /api/captions HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                         b"Content-Length: -1\r\n\r\n" + b"A" * 4096)      # and the connection stays open
            reply = b""
            try:
                while b"}" not in reply and (chunk := conn.recv(4096)):
                    reply += chunk
            except ConnectionError:      # Windows resets a connection closed with unread data in it
                pass
        self.assertIn(b" 400 ", reply.split(b"\r\n")[0])
        self.assertIn(b"Invalid Content-Length", reply)
        self.assertLess(time.monotonic() - start, 3)

    def test_a_body_that_is_not_a_json_object_is_a_400_not_a_crash(self):
        for body in (b"[1, 2]", b"\"text\"", b"3"):
            with self.subTest(body=body):
                status, reply = self.post("/api/captions", body, raw=True)
                self.assertEqual(status, 400)
                self.assertIn("JSON object", reply["error"])


class RoomSlotTests(unittest.TestCase):
    def runtime(self, **env):
        patcher = mock.patch.dict(os.environ, {"POLYGLOT_HISTORY_FILE": "", **env})
        patcher.start()
        self.addCleanup(patcher.stop)
        runtime = DashboardRuntime()
        runtime.producer = mock.Mock()
        self.addCleanup(runtime.stop)
        return runtime

    def test_rooms_that_were_only_looked_at_give_their_place_to_a_new_one(self):
        runtime = self.runtime(POLYGLOT_MAX_ROOMS="3")
        runtime.room("peek-1")
        runtime.room("peek-2")
        runtime.room("real")                                   # full: the oldest empty room gives way
        self.assertEqual(sorted(runtime.rooms), ["main", "peek-2", "real"])

    def test_rooms_in_use_are_never_given_away(self):
        runtime = self.runtime(POLYGLOT_MAX_ROOMS="4")
        runtime.room("history").record_original("history~1", "said here", "en")
        runtime.room("watched").streams = 1
        runtime.room("busy").pending = 1
        with self.assertRaisesRegex(ValueError, "already has 4 rooms"):
            runtime.room("new")
        self.assertEqual(sorted(runtime.rooms), ["busy", "history", "main", "watched"])

    def test_a_cleared_room_nobody_watches_can_be_reused(self):
        runtime = self.runtime(POLYGLOT_MAX_ROOMS="2")
        old = runtime.room("old")
        old.record_original("old~1", "said here", "en")
        old.clear()
        runtime.room("new")
        self.assertEqual(sorted(runtime.rooms), ["main", "new"])

    def test_the_main_room_is_never_given_away(self):
        runtime = self.runtime(POLYGLOT_MAX_ROOMS="1")
        with self.assertRaises(ValueError):
            runtime.room("other")
        self.assertIn("main", runtime.rooms)


class EventStreamLimitTests(ServerTestCase):
    env = {"POLYGLOT_MAX_EVENT_STREAMS": "1"}

    def test_past_the_ceiling_a_browser_is_told_to_retry_later(self):
        first = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.addCleanup(first.close)
        first.sendall(b"GET /api/events?room=hall HTTP/1.1\r\nHost: x\r\n\r\n")
        greeting = b""
        while b"event: hello" not in greeting:
            greeting += first.recv(4096)
        self.assertTrue(wait_for(lambda: self.server.event_streams == 1))
        self.assertEqual(self.runtime.room("hall").streams, 1)

        second = self.raw(b"GET /api/events?room=hall HTTP/1.1\r\nHost: x\r\n\r\n")
        self.assertIn(b" 200 ", second.split(b"\r\n")[0])
        self.assertIn(b"retry: 15000", second)
        self.assertIn(b"event: busy", second)
        self.assertEqual(self.server.event_streams, 1)

        first.close()
        self.runtime.room("hall").event("wake the stream so it notices")
        self.assertTrue(wait_for(lambda: self.server.event_streams == 0, timeout=20))
        self.assertEqual(self.runtime.room("hall").streams, 0)


class ConnectionLimitTests(ServerTestCase):
    env = {"POLYGLOT_MAX_CONNECTIONS": "10"}

    def test_past_the_ceiling_a_connection_gets_a_503_and_the_slots_come_back(self):
        held = []
        for _ in range(10):
            conn = socket.create_connection(("127.0.0.1", self.port), timeout=5)
            conn.sendall(b"GET /health HTTP/1.1\r\n")               # headers never finished
            held.append(conn)
        self.assertTrue(wait_for(lambda: self.server.active == 10))
        reply = self.raw(b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n")
        self.assertIn(b" 503 ", reply.split(b"\r\n")[0])
        self.assertEqual(self.server.refused, 1)
        for conn in held:
            conn.close()
        self.assertTrue(wait_for(lambda: self.server.active == 0, timeout=10))
        self.assertIn(b" 200 ", self.raw(b"GET /health HTTP/1.1\r\nHost: x\r\n\r\n").split(b"\r\n")[0])


class SilentClientTests(ServerTestCase):
    def test_a_request_that_stops_arriving_is_dropped(self):
        with mock.patch.object(DashboardHandler, "timeout", 0.5):
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as conn:
                conn.sendall(b"GET /health HTTP/1.1\r\nHost: x\r\n")      # and then nothing
                start = time.monotonic()
                self.assertEqual(conn.recv(100), b"")                     # the server hangs up
                self.assertLess(time.monotonic() - start, 4)
        self.assertTrue(wait_for(lambda: self.server.active == 0))

    def test_the_default_timeout_is_set(self):
        self.assertEqual(DashboardHandler.timeout, web_ui.HTTP_TIMEOUT_SECONDS)
        self.assertGreater(web_ui.HTTP_TIMEOUT_SECONDS, EVENTS_KEEPALIVE := web_ui.EVENTS_KEEPALIVE_SECONDS)
        self.assertGreater(EVENTS_KEEPALIVE, 0)


class ComposeBindingTests(unittest.TestCase):
    def test_the_dashboard_is_published_on_localhost_unless_told_otherwise(self):
        compose = ROOT / "compose.yaml"
        if not compose.exists():
            self.skipTest("compose.yaml is not in this copy (e.g. inside the image)")
        ports = re.findall(r'ports:\s*\[([^\]]*)\]', compose.read_text(encoding="utf-8"))
        published = [p.strip().strip('"') for group in ports for p in group.split(",")]
        ui = [p for p in published if p.endswith(":8080")]
        self.assertEqual(ui, ["${POLYGLOT_UI_BIND:-127.0.0.1}:8000:8080"])
        for port in published:                                     # nothing else is on every interface
            self.assertTrue(port.startswith(("127.0.0.1:", "${POLYGLOT_UI_BIND:-127.0.0.1}")), port)


if __name__ == "__main__":
    unittest.main()
