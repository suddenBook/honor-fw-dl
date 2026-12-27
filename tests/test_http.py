import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import honorfw.http
from honorfw.http import Client, GaveUp, Unanswered

HANG_UP, STALL = "hang up", "stall"


class Handler(BaseHTTPRequestHandler):
    """Gives each request the next scripted reply."""

    protocol_version = "HTTP/1.1"

    def do_GET(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append((self.command, self.path, self.headers, body, self.client_address))
        reply = self.server.script.pop(0)
        self.close_connection = self.server.drop_idle or isinstance(reply, str)
        if reply == STALL:
            self.server.closing.wait(5)
        if isinstance(reply, str):
            return
        status, content = reply
        self.send_response(status)
        self.send_header("Content-Length", str(len(content)))
        self.send_header("X-Mixed-Case", "kept")
        self.end_headers()
        self.wfile.write(content)

    do_POST = do_GET

    def log_message(self, *arguments):
        pass


class Server(ThreadingHTTPServer):
    """A local web server with a script of replies and a record of the requests."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.script, self.seen, self.drop_idle = [], [], False
        self.closing = threading.Event()

    def handle_error(self, request, client_address):
        if not isinstance(sys.exception(), ConnectionError):
            super().handle_error(request, client_address)


class Clock:
    """Stands in for the time module: sleeping only moves the clock."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class ClientTest(unittest.TestCase):
    def setUp(self):
        self.server = Server()
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}/files/a.zip?x=1"
        self.clock = Clock()
        self.client = Client(rate=2.0)
        patcher = mock.patch.object(honorfw.http, "time", self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.stop)

    def stop(self):
        self.server.closing.set()
        for connection in self.client._connections.open.values():
            connection.close()
        self.server.shutdown()
        self.server.server_close()

    def script(self, *replies):
        self.server.script.extend(replies)

    def test_found_and_absent_are_answers(self):
        self.script((200, b"all"), (404, b"no such file"))
        self.assertEqual(self.client.get(self.url).body, b"all")
        self.assertEqual(self.client.get(self.url).status, 404)
        self.assertEqual(self.server.seen[0][:2], ("GET", "/files/a.zip?x=1"))

    def test_byte_ranges_are_inclusive(self):
        self.script((206, b"part"), (206, b"rest"))
        self.assertEqual(self.client.get(self.url, 5, 8).status, 206)
        self.client.get(self.url, 5)
        self.assertEqual([seen[2]["Range"] for seen in self.server.seen], ["bytes=5-8", "bytes=5-"])

    def test_a_server_that_ignores_the_range_gives_no_answer(self):
        self.script(*[(200, b"the whole file")] * 3)
        with self.assertRaises(Unanswered):
            self.client.get(self.url, 0, 3)

    def test_headers_ignore_case(self):
        self.script((200, b""))
        headers = self.client.get(self.url).headers
        self.assertEqual(headers["x-mixed-CASE"], "kept")
        self.assertIn("X-MIXED-CASE", headers)
        self.assertIsNone(headers.get("absent"))

    def test_errors_are_retried_after_a_growing_pause(self):
        self.script((503, b""), (429, b""), (200, b"at last"))
        self.assertEqual(self.client.get(self.url).body, b"at last")
        self.assertEqual(self.clock.now, 2.0 + 4.0)

    def test_errors_and_refusals_are_never_absent(self):
        for status in (301, 403, 429, 500, 503, 514, 567):
            with self.subTest(status=status):
                self.script(*[(status, b"")] * 3)
                with self.assertRaisesRegex(Unanswered, f"HTTP {status}"):
                    self.client.get(self.url)

    def test_silence_is_never_absent(self):
        for silence in (HANG_UP, STALL):
            with self.subTest(silence=silence):
                self.script(silence, silence, silence)
                with mock.patch.object(honorfw.http, "TIMEOUT", 0.05):
                    with self.assertRaises(Unanswered):
                        self.client.get(self.url)

    def test_after_many_refusals_it_stops_asking(self):
        self.use_up_patience((403, b""))

    def test_after_much_silence_it_stops_asking(self):
        self.use_up_patience(HANG_UP)

    def use_up_patience(self, reply):
        self.script(*[reply] * 100)
        for _ in range(30):
            with self.assertRaises(Unanswered):
                self.client.get(self.url)
        self.assertEqual(len(self.server.seen), honorfw.http.PATIENCE)
        with self.assertRaises(GaveUp):
            self.client.get(self.url)

    def test_an_answer_restores_patience(self):
        self.script((403, b""), (200, b""), (403, b""), (200, b""))
        self.client.get(self.url)
        self.client.get(self.url)
        self.assertEqual(self.client._silence, 0)
        self.assertLess(self.clock.now, 6.0)

    def test_post_returns_any_status(self):
        self.script((500, b"trouble"), (403, b"refused"))
        self.assertEqual(self.client.post(self.url, b"{}", {"X-Id": "7"}).body, b"trouble")
        self.assertEqual(self.client.post(self.url, b"{}", {}).status, 403)
        command, _, headers, body, _ = self.server.seen[0]
        self.assertEqual((command, headers["X-Id"], body), ("POST", "7", b"{}"))

    def test_connections_are_kept(self):
        self.script((200, b"1"), (200, b"2"))
        self.client.get(self.url)
        self.client.get(self.url)
        self.assertEqual(self.server.seen[0][4], self.server.seen[1][4])

    def test_a_dropped_idle_connection_costs_no_pause(self):
        self.server.drop_idle = True
        self.script((200, b"1"), (200, b"2"))
        self.client.get(self.url)
        time.sleep(0.05)
        self.assertEqual(self.client.get(self.url).body, b"2")
        self.assertEqual(self.clock.now, 0.5)

    def test_requests_keep_the_rate(self):
        self.script(*[(200, b"")] * 5)
        for _ in range(5):
            self.client.get(self.url)
        self.assertEqual(self.clock.now, 2.0)

    def test_threads_share_the_rate(self):
        self.script(*[(200, b"")] * 8)
        client = Client(rate=100.0)
        with mock.patch.object(honorfw.http, "time", time):
            started = time.monotonic()
            workers = [threading.Thread(target=self.fetch, args=(client,)) for _ in range(4)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()
        self.assertGreaterEqual(time.monotonic() - started, 0.07)
        self.assertEqual(len({seen[4] for seen in self.server.seen}), 4)

    def fetch(self, client):
        client.get(self.url)
        client.get(self.url)
        for connection in client._connections.open.values():
            connection.close()


if __name__ == "__main__":
    unittest.main()
