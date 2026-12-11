#!/usr/bin/env python3
"""Unit tests for gzip zlib.decompressobj 35MB cap, >3MB board-concurrency=1, rate limiter, and 429 Retry-After."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import json
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import MagicMock, patch
import zlib

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.http_client import (  # noqa: E402
    ATSHttpClient,
    ATSHttpError,
    LARGE_PAYLOAD_BYTES,
    LargePayloadBoardGate,
    MAX_DECOMPRESSED_BYTES,
    PayloadTooLargeError,
    PerHostRateLimiter,
    RedirectBlockedError,
    USER_AGENT,
    decompress_and_read_stream,
    parse_retry_after,
)


def _gzip_bytes(raw: bytes) -> bytes:
    comp = zlib.compressobj(level=6, wbits=16 + zlib.MAX_WBITS)
    return comp.compress(raw) + comp.flush()


class HttpStreamingTests(unittest.TestCase):
    def test_gzip_decompression_and_35mb_bomb_cap(self) -> None:
        sample = b'{"jobs": [{"title": "Rust Engineer"}]}'
        gz = _gzip_bytes(sample)
        pos = [0]

        def read_small(n: int) -> bytes:
            out = gz[pos[0] : pos[0] + n]
            pos[0] += len(out)
            return out

        decoded, c_bytes, d_bytes, gated = decompress_and_read_stream(
            read_small, content_encoding="gzip"
        )
        self.assertEqual(decoded, sample)
        self.assertEqual(c_bytes, len(gz))
        self.assertEqual(d_bytes, len(sample))
        self.assertFalse(gated)

        # Simulate a gzip bomb expanding beyond MAX_DECOMPRESSED_BYTES (35MB).
        bomb_plain = b"A" * (MAX_DECOMPRESSED_BYTES + 128 * 1024)
        bomb_gz = _gzip_bytes(bomb_plain)
        del bomb_plain
        bpos = [0]

        def read_bomb(n: int) -> bytes:
            out = bomb_gz[bpos[0] : bpos[0] + n]
            bpos[0] += len(out)
            return out

        with self.assertRaises(PayloadTooLargeError):
            decompress_and_read_stream(read_bomb, content_encoding="gzip")

    def test_board_concurrency_1_when_payload_over_3mb(self) -> None:
        big_payload = json.dumps({"jobs": [{"id": i, "pad": "x" * 100} for i in range(30_000)]}).encode("utf-8")
        self.assertGreater(len(big_payload), LARGE_PAYLOAD_BYTES)
        big_gz = _gzip_bytes(big_payload)
        del big_payload

        gate = LargePayloadBoardGate()
        in_flight_process = 0
        max_in_flight_process = 0
        lock = threading.Lock()

        def slow_transport(url: str, headers: dict[str, str], timeout: float):
            pos = [0]

            def read_fn(n: int) -> bytes:
                chunk = big_gz[pos[0] : pos[0] + n]
                pos[0] += len(chunk)
                return chunk

            return 200, {"content-encoding": "gzip"}, read_fn, lambda: None

        client = ATSHttpClient(
            rate_limiter=PerHostRateLimiter(max_rps=100.0),
            large_board_gate=gate,
            transport=slow_transport,
        )

        def fetch_and_process(idx: int) -> int:
            def _proc(data: object) -> int:
                nonlocal in_flight_process, max_in_flight_process
                with lock:
                    in_flight_process += 1
                    if in_flight_process > max_in_flight_process:
                        max_in_flight_process = in_flight_process
                time.sleep(0.08)
                with lock:
                    in_flight_process -= 1
                assert isinstance(data, dict)
                return len(data["jobs"])

            res = client.get_json(f"https://api.ashbyhq.com/posting-api/job-board/board{idx}", process_fn=_proc)
            self.assertTrue(res.large_board_gated)
            return int(res.data)

        with ThreadPoolExecutor(max_workers=3) as pool:
            counts = list(pool.map(fetch_and_process, [1, 2, 3]))

        self.assertEqual(counts, [30_000, 30_000, 30_000])
        self.assertEqual(gate.max_concurrent_large_boards, 1)
        self.assertEqual(max_in_flight_process, 1)
        self.assertEqual(gate.large_board_acquisitions, 3)

    def test_rate_limiter_enforces_max_2_rps_per_host(self) -> None:
        fake_now = [100.0]
        sleeps: list[float] = []

        def clock() -> float:
            return fake_now[0]

        def sleeper(dt: float) -> None:
            sleeps.append(dt)
            fake_now[0] += dt

        limiter = PerHostRateLimiter(max_rps=2.0, clock=clock, sleeper=sleeper)
        timestamps: list[float] = []
        for _ in range(5):
            limiter.acquire("api.lever.co")
            timestamps.append(fake_now[0])

        # First request immediate; next 4 spaced >= 0.505s apart -> total elapsed >= 2.02s for 5 requests.
        self.assertGreaterEqual(timestamps[-1] - timestamps[0], 2.0)
        for i in range(1, len(timestamps)):
            self.assertGreaterEqual(timestamps[i] - timestamps[i - 1], 0.5)

    def test_429_retry_after_and_identifiable_user_agent(self) -> None:
        seen_uas: list[str] = []
        sleeps: list[float] = []
        attempt = [0]

        def transport(url: str, headers: dict[str, str], timeout: float):
            seen_uas.append(headers.get("User-Agent", ""))
            attempt[0] += 1
            if attempt[0] == 1:
                return 429, {"retry-after": "2"}, lambda n: b"", lambda: None
            payload = b'{"jobs": []}'
            pos = [0]

            def read_fn(n: int) -> bytes:
                out = payload[pos[0] : pos[0] + n]
                pos[0] += len(out)
                return out

            return 200, {}, read_fn, lambda: None

        client = ATSHttpClient(
            rate_limiter=PerHostRateLimiter(max_rps=100.0, sleeper=lambda _: None),
            sleeper=lambda dt: sleeps.append(dt),
            transport=transport,
        )
        res = client.get_json("https://boards-api.greenhouse.io/v1/boards/stripe/jobs")
        self.assertEqual(res.status, 200)
        self.assertEqual(attempt[0], 2)
        self.assertEqual(sleeps, [2.0])
        self.assertEqual(seen_uas[0], USER_AGENT)
        self.assertIn("AureliaATSHiringSignals", USER_AGENT)

        # HTTP-date Retry-After parsing
        future = datetime.now(timezone.utc) + timedelta(seconds=7)
        parsed_delay = parse_retry_after(format_datetime(future), now_epoch=datetime.now(timezone.utc).timestamp())
        assert parsed_delay is not None
        self.assertTrue(5.0 <= parsed_delay <= 8.0)

        # Excessive Retry-After (>30s) aborts cleanly without sleeping forever
        def harsh_429(url: str, headers: dict[str, str], timeout: float):
            return 429, {"retry-after": "120"}, lambda n: b"", lambda: None

        client2 = ATSHttpClient(rate_limiter=PerHostRateLimiter(max_rps=100.0), transport=harsh_429)
        with self.assertRaises(ATSHttpError) as ctx:
            client2.get_json("https://api.ashbyhq.com/posting-api/job-board/linear")
        self.assertEqual(ctx.exception.status, 429)

    def test_post_json_uses_pinned_https_connection_and_blocks_private_or_bad_hosts(self) -> None:
        import socket

        wd_url = "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/NVIDIAExternalCareerSite/jobs"
        client = ATSHttpClient(rate_limiter=PerHostRateLimiter(max_rps=1000.0), sleeper=lambda _: None)

        # 1. Invalid hosts blocked before DNS or socket creation
        for bad_url in (
            "https://evil.com/wday/cxs/x/y/jobs",
            "https://bad.myworkdayjobs.com/wday/cxs/bad/site/jobs",
            "https://nvidia.wdx.myworkdayjobs.com/wday/cxs/nvidia/site/jobs",
            "https://a.b.wd5.myworkdayjobs.com/wday/cxs/a/site/jobs",
            "http://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/NVIDIAExternalCareerSite/jobs",
        ):
            with self.assertRaises(ATSHttpError, msg=bad_url):
                client.post_json(bad_url, {"limit": 20, "offset": 0})

        # 2. Private/loopback IPs blocked even when host matches Workday regex
        for private_ip in ("127.0.0.1", "10.0.0.5", "192.168.1.10", "169.254.169.254"):
            fake_dns = lambda *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (private_ip, 443))]
            with patch("src.security.DNS_RESOLVER", fake_dns):
                with self.assertRaises(ATSHttpError, msg=private_ip) as ctx:
                    client.post_json(wd_url, {"limit": 20, "offset": 0})
                self.assertIn("non-public IP", str(ctx.exception))

        # 3. Public IP resolution pins IP into _PinnedHTTPSConnection and sends POST JSON
        captured: dict[str, object] = {}

        class _FakeConn:
            def __init__(self, host: str, port: int, *, pinned_targets, timeout: float) -> None:
                captured["host"] = host
                captured["port"] = port
                captured["pinned_targets"] = pinned_targets
                captured["timeout"] = timeout

            def request(self, method: str, path_query: str, body=None, headers=None) -> None:
                captured["method"] = method
                captured["path_query"] = path_query
                captured["body"] = body
                captured["headers"] = dict(headers or {})

            def getresponse(self):
                resp = MagicMock()
                resp.status = 200
                resp.getheaders.return_value = [("Content-Type", "application/json")]
                payload = b'{"total": 1, "jobPostings": [{"title": "GPU Engineer", "externalPath": "/job/GPU_1"}]}'
                pos = [0]

                def _read(n: int) -> bytes:
                    out = payload[pos[0] : pos[0] + n]
                    pos[0] += len(out)
                    return out

                resp.read = _read
                return resp

            def close(self) -> None:
                captured["closed"] = True

        public_dns = lambda *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with patch("src.security.DNS_RESOLVER", public_dns), patch("src.http_client._PinnedHTTPSConnection", _FakeConn):
            resp = client.post_json(wd_url, {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": ""})

        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.data["total"], 1)
        self.assertEqual(captured["host"], "nvidia.wd5.myworkdayjobs.com")
        self.assertEqual(captured["port"], 443)
        self.assertEqual(captured["pinned_targets"], ((socket.AF_INET, socket.SOCK_STREAM, 6, ("93.184.216.34", 443)),))
        self.assertEqual(captured["method"], "POST")
        self.assertEqual(captured["path_query"], "/wday/cxs/nvidia/NVIDIAExternalCareerSite/jobs")
        self.assertEqual(json.loads(captured["body"].decode("utf-8"))["limit"], 20)  # type: ignore[union-attr]
        self.assertEqual(captured["headers"]["Content-Type"], "application/json")  # type: ignore[index]
        self.assertTrue(captured.get("closed"))

        # 4. Redirects on POST are strictly blocked
        redir_client = ATSHttpClient(
            rate_limiter=PerHostRateLimiter(max_rps=1000.0),
            transport=lambda url, headers, timeout, method="POST", body=None: (
                302,
                {"location": "https://evil.example.com/"},
                lambda n: b"",
                lambda: None,
            ),
        )
        with self.assertRaises(RedirectBlockedError):
            redir_client.post_json(wd_url, {"limit": 20})


if __name__ == "__main__":
    unittest.main()
