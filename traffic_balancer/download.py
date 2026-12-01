import json
import os
import re
import selectors
import signal
import subprocess
import time
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from .common import ToolError


COOLDOWN_CODES = {403, 429, 503}
READ_SIZE = 64 * 1024
CONNECT_TIMEOUT = 10
MIN_CURL_VERSION = (8, 4)


def check_version(output):
    version = re.match(r"curl ([0-9]+)\.([0-9]+)", output)
    if not version or tuple(map(int, version.groups())) < MIN_CURL_VERSION:
        raise ToolError("需要 curl 8.4 或更高版本以限制未知长度的响应")


class Cancellation:
    def __init__(self):
        self.requested = False
        self.handlers = {}

    def __enter__(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            self.handlers[sig] = signal.signal(sig, self.cancel)
        return self

    def __exit__(self, *_):
        for sig, handler in self.handlers.items():
            signal.signal(sig, handler)

    def cancel(self, *_):
        self.requested = True


@dataclass(frozen=True)
class Transfer:
    bytes_received: int
    status: int
    first_byte_seconds: float
    bytes_per_second: int
    headers: dict
    returncode: int
    stopped: bool

    def error(self, limit):
        if self.stopped:
            return "下载已停止"
        if self.status not in (200, 206):
            return f"HTTP {self.status}" if self.status else f"连接失败（curl {self.returncode}）"
        content_type = self.headers.get("content-type", [""])[0].split(";")[0].strip().lower()
        if content_type in {"text/html", "application/xhtml+xml"}:
            return "响应为 HTML 页面"
        if self.status == 206:
            value = self.headers.get("content-range", [""])[0]
            matched = re.fullmatch(r"bytes 0-([0-9]{1,20})/([0-9]{1,20}|\*)", value, re.IGNORECASE)
            if not matched:
                return "Content-Range 无效"
            length = int(matched[1]) + 1
            total = int(matched[2]) if matched[2] != "*" else None
            if length != self.bytes_received or length > limit or (total is not None and length > total):
                return "实际下载长度与 Content-Range 不一致"
        if self.status == 200 and self.returncode == 63:
            if self.bytes_received == limit:
                return None
            return "服务端忽略 Range 且文件超过本次下载上限"
        if self.returncode:
            return f"下载失败（curl {self.returncode}）"
        if not 0 < self.bytes_received <= limit:
            return "下载正文长度无效"
        return None

    def cooldown_until(self, now):
        if self.status not in COOLDOWN_CODES:
            return None
        retry_at = now
        for value in self.headers.get("retry-after", []):
            try:
                if re.fullmatch(r"[0-9]{1,20}", value):
                    wait_until = now + int(value)
                else:
                    date = parsedate_to_datetime(value)
                    if date.tzinfo is None:
                        date = date.replace(tzinfo=timezone.utc)
                    wait_until = date.timestamp()
                retry_at = max(retry_at, wait_until)
            except (ValueError, TypeError, OverflowError, OSError):
                continue
        return max(now + 30 * 60, retry_at)


def read_transfer(bytes_received, metadata, returncode, stopped, elapsed):
    try:
        status, first_byte, speed, headers = metadata.decode("utf-8", errors="replace").split("\n", 3)
        return Transfer(
            bytes_received, int(status), float(first_byte), int(speed), json.loads(headers), returncode, stopped,
        )
    except (ValueError, TypeError):
        return Transfer(bytes_received, 0, 0.0, int(bytes_received / max(0.001, elapsed)), {}, returncode, stopped)


def curl_args(source, interface, limit, rate, timeout):
    protocols = "=https" if urlsplit(source.url).scheme == "https" else "=http,https"
    return [
        "curl", "--disable", "--silent", "--fail",
        "--globoff", "--noproxy", "*", "--proto", "=http,https",
        "--proto-redir", protocols, "--location", "--max-redirs", "3",
        "--user-agent", "TrafficBalancer/1.0", "--header", "Accept-Encoding: identity",
        "--interface", f"if!{interface}", "--connect-timeout", str(CONNECT_TIMEOUT),
        "--max-time", f"{max(0.001, timeout):.3f}", "--limit-rate", str(rate),
        "--range", f"0-{limit - 1}", "--max-filesize", str(limit),
        "--no-buffer", "--output", "-",
        "--write-out", r"%{stderr}%{http_code}\n%{time_starttransfer}\n%{speed_download}\n%{header_json}\n",
        "--url", source.url,
    ]


def receive(source, interface, limit, rate, seconds_left, cancellation, progress):
    remaining = seconds_left()
    if cancellation.requested or remaining <= 0:
        return Transfer(0, 0, 0.0, 0, {}, 0, True)
    timeout = min(remaining, 30 + 4 * limit / rate)
    start = time.monotonic()
    received = 0
    metadata = bytearray()
    paced_until = start
    body_read_size = min(READ_SIZE, max(1, rate // 50))
    terminate_at = None
    next_progress = start + 1
    process = subprocess.Popen(
        curl_args(source, interface, limit, rate, timeout),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        env={**os.environ, "LC_ALL": "C"},
    )
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            selector.register(process.stderr, selectors.EVENT_READ)
            while selector.get_map():
                now = time.monotonic()
                left = seconds_left()
                if terminate_at is None and (cancellation.requested or left <= 0):
                    process.terminate()
                    terminate_at = now
                if terminate_at is not None and now >= terminate_at + 1:
                    process.kill()
                events = selector.select(0.2 if terminate_at is not None else min(0.2, left))
                for key, _ in events:
                    body = key.fileobj is process.stdout
                    chunk = os.read(key.fd, body_read_size if body else READ_SIZE)
                    if not chunk:
                        selector.unregister(key.fileobj)
                    elif body:
                        # Account for partial responses even when curl exits before --write-out.
                        received += len(chunk)
                        if terminate_at is None:
                            # Backpressure smooths the short bursts allowed by curl's rate limiter.
                            now = time.monotonic()
                            paced_until = max(paced_until, now - 0.02) + len(chunk) / rate
                            delay = min(paced_until - now, seconds_left())
                            if delay > 0.004:
                                time.sleep(delay)
                    elif len(metadata) < 512 * 1024:
                        metadata.extend(chunk)
                if now >= next_progress:
                    progress(received)
                    next_progress = now + 1
        returncode = process.wait(timeout=2)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdout.close()
        process.stderr.close()
    return read_transfer(received, metadata, returncode, terminate_at is not None, time.monotonic() - start)
