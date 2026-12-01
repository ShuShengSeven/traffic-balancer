import re
import shutil
import signal
import threading
import time
import unittest
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from traffic_balancer.config import Source
from traffic_balancer.download import Cancellation, curl_args, receive


class ResponseHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    limit = 256 * 1024
    data = b"x" * limit

    def log_message(self, *_):
        pass

    def do_GET(self):
        match = re.fullmatch(r"bytes=0-([0-9]+)", self.headers.get("Range", ""))
        if not match:
            self.send_error(400)
            return
        length = int(match[1]) + 1
        if self.path == "/throttled":
            self.send_response(429)
            self.send_header("Retry-After", "2400")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if self.path == "/chunked":
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            self.end_headers()
            with suppress(BrokenPipeError, ConnectionResetError):
                self.wfile.write(f"{len(self.data):x}\r\n".encode() + self.data + b"\r\n0\r\n\r\n")
            return
        if self.path == "/oversized":
            self.send_response(200)
            length *= 2
        elif self.path == "/html":
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            length = 30
        else:
            self.send_response(206)
            self.send_header("Content-Range", f"bytes 0-{length - 1}/{length * 2}")
        self.send_header("Content-Length", str(length))
        self.send_header("Connection", "close")
        self.end_headers()
        with suppress(BrokenPipeError, ConnectionResetError):
            if self.path == "/partial":
                self.wfile.write(self.data[: length // 2])
            elif self.path == "/slow":
                for _ in range(0, length, 4096):
                    self.wfile.write(self.data[:4096])
                    time.sleep(0.03)
            else:
                self.wfile.write(self.data[:length])


@unittest.skipUnless(shutil.which("curl"), "curl is required")
class HTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            cls.server = ThreadingHTTPServer(("127.0.0.1", 0), ResponseHandler)
        except PermissionError as error:
            raise unittest.SkipTest("loopback sockets are unavailable") from error
        thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        thread.start()
        cls.addClassCleanup(cls.server.server_close)
        cls.addClassCleanup(thread.join, 2)
        cls.addClassCleanup(cls.server.shutdown)

    def transfer(self, path, *, deadline=4, stop_after=None):
        url = f"http://127.0.0.1:{self.server.server_port}{path}"
        end = time.monotonic() + deadline

        def loopback_args(*args):
            command = curl_args(*args)
            binding = command.index("--interface") + 1
            self.assertEqual(command[binding], "if!lo")
            # The test runner's loopback proxy accepts source-address binding.
            command[binding] = "host!127.0.0.1"
            return command

        with Cancellation() as cancellation, patch("traffic_balancer.download.curl_args", loopback_args):
            if stop_after:
                timer = threading.Timer(stop_after, signal.raise_signal, args=(signal.SIGTERM,))
                timer.start()
                self.addCleanup(timer.cancel)
            return receive(
                Source("test", url, True), "lo", 64 * 1024, 12_500_000,
                lambda: end - time.monotonic(), cancellation, lambda _: None,
            )

    def test_range_and_tail_limit(self):
        result = self.transfer("/range")
        self.assertEqual(result.status, 206)
        self.assertEqual(result.bytes_received, 64 * 1024)
        self.assertIsNone(result.error(64 * 1024))

    def test_ignored_range_and_unknown_length(self):
        oversized = self.transfer("/oversized")
        self.assertEqual(oversized.bytes_received, 0)
        self.assertEqual(oversized.returncode, 63)
        self.assertIsNotNone(oversized.error(64 * 1024))
        chunked = self.transfer("/chunked")
        self.assertEqual(chunked.bytes_received, 64 * 1024)
        self.assertIsNone(chunked.error(64 * 1024))

    def test_partial_response_and_html(self):
        partial = self.transfer("/partial")
        self.assertEqual(partial.bytes_received, 32 * 1024)
        self.assertIsNotNone(partial.error(64 * 1024))
        self.assertEqual(self.transfer("/html").error(64 * 1024), "响应为 HTML 页面")

    def test_server_cooldown(self):
        result = self.transfer("/throttled")
        self.assertEqual(result.status, 429)
        self.assertEqual(result.cooldown_until(100), 2500)
        self.assertEqual(result.bytes_received, 0)

    def test_cancellation_and_deadline_preserve_partial_counts(self):
        for options in ({"stop_after": 0.15}, {"deadline": 0.15}):
            with self.subTest(options=options):
                result = self.transfer("/slow", **options)
                self.assertGreater(result.bytes_received, 0)
                self.assertLess(result.bytes_received, 64 * 1024)
                self.assertTrue(result.stopped or result.returncode == 28)


if __name__ == "__main__":
    unittest.main()
