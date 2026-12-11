#!/usr/bin/env python3
"""Polite, SSRF-pinned, streaming HTTP client with zlib.decompressobj (35MB cap) & large-board concurrency gate."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import http.client
import inspect
import json
import re
import socket
import ssl
import threading
import time
from typing import Any, Iterator
import urllib.parse
import zlib

from . import __version__
from .security import ResolvedTarget, validate_and_resolve_ats_url

try:
    import certifi  # type: ignore[import-not-found]

    _SSL_CTX = ssl.create_default_context(cafile=certifi.where())
except Exception:
    _SSL_CTX = ssl.create_default_context()

USER_AGENT = f"AureliaATSHiringSignals/{__version__} (+https://apify.com/aurelia-labs/ats-hiring-signals-mcp)"

MAX_REQUESTS_PER_SEC_PER_HOST = 2.0
MAX_DECOMPRESSED_BYTES = 35 * 1024 * 1024  # 35 MB hard decompressed ceiling
MAX_COMPRESSED_BYTES = 35 * 1024 * 1024    # 35 MB wire ceiling
LARGE_PAYLOAD_BYTES = 3 * 1024 * 1024      # 3 MB threshold -> board-concurrency = 1
STREAM_CHUNK_BYTES = 64 * 1024             # 64 KB chunks
MAX_RETRY_AFTER_SECS = 30.0
MAX_429_RETRIES = 2


class ATSHttpError(RuntimeError):
    """Base HTTP/transport error for ATS API requests."""

    def __init__(self, message: str, *, status: int = 0, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class PayloadTooLargeError(ATSHttpError):
    """Raised mid-stream if compressed or decompressed ATS response exceeds 35MB."""


class RedirectBlockedError(ATSHttpError):
    """Raised when an ATS endpoint responds with an HTTP 3xx redirect (redirects disabled)."""


@dataclass(frozen=True)
class HttpJsonResponse:
    """Decoded JSON response with streaming size telemetry."""

    status: int
    headers: dict[str, str]
    data: Any
    compressed_bytes: int
    decompressed_bytes: int
    large_board_gated: bool


def parse_retry_after(raw_value: str | None, *, now_epoch: float | None = None) -> float | None:
    """Parse HTTP Retry-After header (delta-seconds or RFC 7231 HTTP-date)."""
    if not raw_value:
        return None
    text = raw_value.strip()
    if not text:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return max(0.0, float(text))
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now_ts = now_epoch if now_epoch is not None else time.time()
        return max(0.0, dt.timestamp() - now_ts)
    except Exception:
        return None


class PerHostRateLimiter:
    """Thread-safe strict <=2 req/s/host rate limiter with shared Retry-After backoff propagation."""

    def __init__(
        self,
        max_rps: float = MAX_REQUESTS_PER_SEC_PER_HOST,
        *,
        clock: Callable[[], float] | None = None,
        sleeper: Callable[[float], None] | None = None,
    ) -> None:
        if max_rps <= 0:
            raise ValueError("max_rps must be positive")
        # Slight safety margin (+1%) guarantees <=2 request starts in any 1.000s window.
        self._min_interval = (1.0 / max_rps) * 1.01
        self._clock = clock or time.monotonic
        self._sleeper = sleeper or time.sleep
        self._lock = threading.Lock()
        self._next_allowed: dict[str, float] = {}

    def acquire(self, host: str) -> float:
        """Wait until `host` is eligible for a request; returns seconds slept."""
        slept = 0.0
        norm_host = (host or "").strip().lower()
        while True:
            with self._lock:
                now = self._clock()
                ready_at = self._next_allowed.get(norm_host, now)
                if now >= ready_at:
                    self._next_allowed[norm_host] = now + self._min_interval
                    return slept
                wait_for = ready_at - now
            self._sleeper(wait_for)
            slept += wait_for

    def apply_backoff(self, host: str, delay_seconds: float) -> None:
        """Push back `next_allowed` for all threads targeting `host` (e.g. after 429 Retry-After)."""
        if delay_seconds <= 0:
            return
        norm_host = (host or "").strip().lower()
        with self._lock:
            now = self._clock()
            target = now + delay_seconds
            current = self._next_allowed.get(norm_host, 0.0)
            if target > current:
                self._next_allowed[norm_host] = target


class LargePayloadBoardGate:
    """Enforces board-concurrency=1 whenever a payload crosses the 3MB threshold."""

    def __init__(self) -> None:
        self._sem = threading.Semaphore(1)
        self._metrics_lock = threading.Lock()
        self.active_large_boards = 0
        self.max_concurrent_large_boards = 0
        self.large_board_acquisitions = 0

    @contextmanager
    def hold(self) -> Iterator[None]:
        self._sem.acquire()
        with self._metrics_lock:
            self.active_large_boards += 1
            self.large_board_acquisitions += 1
            if self.active_large_boards > self.max_concurrent_large_boards:
                self.max_concurrent_large_boards = self.active_large_boards
        try:
            yield
        finally:
            with self._metrics_lock:
                self.active_large_boards -= 1
            self._sem.release()


def _connect_pinned(targets: tuple[ResolvedTarget, ...], timeout: float) -> socket.socket:
    last_err: OSError | None = None
    for af, socktype, proto, sockaddr in targets:
        sock: socket.socket | None = None
        try:
            sock = socket.socket(af, socktype, proto)
            sock.settimeout(timeout)
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            last_err = exc
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
    if last_err is not None:
        raise last_err
    raise OSError("No validated public IP targets available")


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection pinned to SSRF-validated IP targets with SNI + certifi SSL context."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        pinned_targets: tuple[ResolvedTarget, ...],
        timeout: float,
    ) -> None:
        super().__init__(host, port=port, timeout=timeout, context=_SSL_CTX)
        self._pinned_targets = pinned_targets

    def connect(self) -> None:
        raw_sock = _connect_pinned(self._pinned_targets, float(self.timeout or 20.0))
        try:
            raw_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)


def decompress_and_read_stream(
    read_chunk: Callable[[int], bytes],
    *,
    content_encoding: str,
    max_decompressed_bytes: int = MAX_DECOMPRESSED_BYTES,
    max_compressed_bytes: int = MAX_COMPRESSED_BYTES,
    large_payload_threshold: int = LARGE_PAYLOAD_BYTES,
    on_large_payload: Callable[[], Any] | None = None,
) -> tuple[bytes, int, int, bool]:
    """Stream-read and decompress response body via zlib.decompressobj with strict 35MB ceiling.

    When decompressed size crosses `large_payload_threshold` (3MB), invokes `on_large_payload()` once
    so callers can enforce `board-concurrency=1` before continuing to buffer/parse.
    Returns `(decoded_bytes, compressed_bytes, decompressed_bytes, crossed_large_threshold)`.
    """
    enc = (content_encoding or "").strip().lower()
    decomp: Any = None
    if enc == "gzip":
        decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
    elif enc == "deflate":
        decomp = zlib.decompressobj(zlib.MAX_WBITS)

    chunks: list[bytes] = []
    compressed_total = 0
    decompressed_total = 0
    gate_entered = False

    def _maybe_enter_gate() -> None:
        nonlocal gate_entered
        if not gate_entered and decompressed_total > large_payload_threshold:
            gate_entered = True
            if on_large_payload is not None:
                on_large_payload()

    while True:
        chunk = read_chunk(STREAM_CHUNK_BYTES)
        if not chunk:
            break
        compressed_total += len(chunk)
        if compressed_total > max_compressed_bytes:
            raise PayloadTooLargeError(
                f"Compressed stream exceeded {max_compressed_bytes} byte cap",
                status=413,
            )

        if decomp is None:
            remaining = max_decompressed_bytes - decompressed_total
            if len(chunk) > remaining:
                raise PayloadTooLargeError(
                    f"Response body exceeded {max_decompressed_bytes} byte cap",
                    status=413,
                )
            chunks.append(chunk)
            decompressed_total += len(chunk)
            _maybe_enter_gate()
        else:
            remaining = max_decompressed_bytes - decompressed_total
            if remaining <= 0:
                raise PayloadTooLargeError(
                    f"Decompressed payload exceeded {max_decompressed_bytes} byte cap",
                    status=413,
                )
            try:
                out = decomp.decompress(chunk, remaining)
            except zlib.error:
                if enc == "deflate" and compressed_total == len(chunk):
                    decomp = zlib.decompressobj(-zlib.MAX_WBITS)
                    out = decomp.decompress(chunk, remaining)
                else:
                    raise
            if out:
                chunks.append(out)
                decompressed_total += len(out)
                _maybe_enter_gate()
            if decomp.unconsumed_tail:
                raise PayloadTooLargeError(
                    f"Decompressed payload exceeded {max_decompressed_bytes} byte cap",
                    status=413,
                )

    if decomp is not None:
        remaining = max_decompressed_bytes - decompressed_total
        tail = decomp.flush(remaining) if remaining > 0 else b""
        if tail:
            chunks.append(tail)
            decompressed_total += len(tail)
            _maybe_enter_gate()
        if decompressed_total > max_decompressed_bytes:
            raise PayloadTooLargeError(
                f"Decompressed payload exceeded {max_decompressed_bytes} byte cap",
                status=413,
            )

    raw_payload = b"".join(chunks)
    chunks.clear()
    del chunks
    return raw_payload, compressed_total, decompressed_total, gate_entered


class ATSHttpClient:
    """SSRF-pinned, redirect-free, rate-limited JSON HTTP client for allowlisted ATS APIs."""

    def __init__(
        self,
        *,
        rate_limiter: PerHostRateLimiter | None = None,
        large_board_gate: LargePayloadBoardGate | None = None,
        timeout: float = 20.0,
        user_agent: str = USER_AGENT,
        sleeper: Callable[[float], None] | None = None,
        transport: Callable[[str, dict[str, str], float], tuple[int, dict[str, str], Callable[[int], bytes], Callable[[], None]]] | None = None,
    ) -> None:
        self.rate_limiter = rate_limiter or PerHostRateLimiter()
        self.large_board_gate = large_board_gate or LargePayloadBoardGate()
        self.timeout = timeout
        self.user_agent = user_agent
        self._sleeper = sleeper or time.sleep
        self._has_custom_sleeper = sleeper is not None
        self._transport = transport

    @staticmethod
    def _transport_supports_kwarg(fn: Callable[..., Any], kwarg_name: str) -> bool:
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return False
        for name, param in sig.parameters.items():
            if name == kwarg_name or param.kind == inspect.Parameter.VAR_KEYWORD:
                return True
        return False

    def _default_transport(
        self,
        url: str,
        headers: dict[str, str],
        timeout: float,
        *,
        method: str = "GET",
        body: bytes | None = None,
    ) -> tuple[int, dict[str, str], Callable[[int], bytes], Callable[[], None]]:
        ok, reason, pinned = validate_and_resolve_ats_url(url)
        if not ok:
            raise ATSHttpError(f"SSRF/Allowlist blocked {url}: {reason}", status=0)

        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").strip().lower()
        path_query = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        conn = _PinnedHTTPSConnection(host, 443, pinned_targets=pinned, timeout=timeout)
        try:
            conn.request(method, path_query, body=body, headers=headers)
            resp = conn.getresponse()
        except Exception:
            conn.close()
            raise
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        return int(resp.status), resp_headers, resp.read, conn.close

    def _call_transport(
        self,
        method: str,
        url: str,
        req_headers: dict[str, str],
        body_bytes: bytes | None,
    ) -> tuple[int, dict[str, str], Callable[[int], bytes], Callable[[], None]]:
        if self._transport is None:
            return self._default_transport(url, req_headers, self.timeout, method=method, body=body_bytes)
        kwargs: dict[str, Any] = {}
        if self._transport_supports_kwarg(self._transport, "method"):
            kwargs["method"] = method
        if self._transport_supports_kwarg(self._transport, "body"):
            kwargs["body"] = body_bytes
        if kwargs:
            return self._transport(url, req_headers, self.timeout, **kwargs)  # type: ignore[call-arg]
        return self._transport(url, req_headers, self.timeout)

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        payload: Any = None,
        headers: dict[str, str] | None = None,
        force_large_board_gate: bool = False,
        accept_404: bool = False,
        process_fn: Callable[[Any], Any] | None = None,
    ) -> HttpJsonResponse:
        """Execute a redirect-free, rate-limited JSON HTTP request with streaming decompression and 429 retry."""
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").strip().lower()
        req_headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json",
            "Accept-Encoding": "gzip",
            "Connection": "close",
        }
        body_bytes: bytes | None = None
        if method == "POST":
            if isinstance(payload, bytes):
                body_bytes = payload
            else:
                body_bytes = json.dumps({} if payload is None else payload, ensure_ascii=False).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
            req_headers["Content-Length"] = str(len(body_bytes))
        if headers:
            req_headers.update(headers)

        last_err: Exception | None = None
        for attempt in range(MAX_429_RETRIES + 1):
            self.rate_limiter.acquire(host)
            entered_gate_ctx = False
            gate_stack: Any = None
            raw_payload: bytes | None = None

            def _enter_large_gate() -> None:
                nonlocal entered_gate_ctx, gate_stack
                if not entered_gate_ctx:
                    gate_stack = self.large_board_gate.hold()
                    gate_stack.__enter__()
                    entered_gate_ctx = True

            close_fn: Callable[[], None] = lambda: None
            try:
                if force_large_board_gate:
                    _enter_large_gate()

                status, resp_headers, read_chunk, close_fn = self._call_transport(
                    method, url, req_headers, body_bytes
                )

                # Redirects strictly forbidden by War-Room spec ("tắt follow redirect").
                if status in (301, 302, 303, 307, 308):
                    raise RedirectBlockedError(
                        f"Redirects disabled on ATS discovery/fetch (HTTP {status} from {host})",
                        status=status,
                    )

                if status == 429 or (status == 503 and "retry-after" in resp_headers):
                    retry_after = parse_retry_after(resp_headers.get("retry-after"))
                    delay = retry_after if retry_after is not None else min(2.0 * (attempt + 1), MAX_RETRY_AFTER_SECS)
                    if delay > MAX_RETRY_AFTER_SECS or attempt >= MAX_429_RETRIES:
                        raise ATSHttpError(
                            f"Rate limited by {host} (HTTP {status}, Retry-After={delay:.1f}s)",
                            status=status,
                            retry_after=delay,
                        )
                    self.rate_limiter.apply_backoff(host, delay)
                    self._sleeper(delay)
                    continue

                # Pre-acquire large board gate if Content-Length signals a >3MB payload (or >1MB compressed).
                cl_raw = resp_headers.get("content-length", "")
                if cl_raw.isdigit():
                    cl_val = int(cl_raw)
                    enc = resp_headers.get("content-encoding", "").lower()
                    if cl_val > LARGE_PAYLOAD_BYTES or (enc in ("gzip", "deflate") and cl_val > 1_000_000):
                        _enter_large_gate()

                if status == 404 and accept_404:
                    return HttpJsonResponse(
                        status=404,
                        headers=resp_headers,
                        data=None,
                        compressed_bytes=0,
                        decompressed_bytes=0,
                        large_board_gated=entered_gate_ctx,
                    )

                raw_payload, comp_bytes, decomp_bytes, gated = decompress_and_read_stream(
                    read_chunk,
                    content_encoding=resp_headers.get("content-encoding", ""),
                    on_large_payload=_enter_large_gate,
                )

                if status >= 400:
                    snippet = raw_payload[:240].decode("utf-8", errors="replace")
                    del raw_payload
                    raw_payload = None
                    raise ATSHttpError(f"HTTP {status} from {host}: {snippet}", status=status)

                parsed_json = json.loads(raw_payload)
                del raw_payload
                raw_payload = None

                result_data = parsed_json
                if process_fn is not None:
                    result_data = process_fn(parsed_json)
                    del parsed_json

                return HttpJsonResponse(
                    status=status,
                    headers=resp_headers,
                    data=result_data,
                    compressed_bytes=comp_bytes,
                    decompressed_bytes=decomp_bytes,
                    large_board_gated=gated or entered_gate_ctx,
                )
            except (RedirectBlockedError, PayloadTooLargeError):
                raise
            except ATSHttpError as exc:
                if exc.status in (400, 401, 403, 404, 429):
                    raise
                last_err = exc
                if attempt >= MAX_429_RETRIES:
                    raise
                self._sleeper(0.5 * (attempt + 1))
            except (OSError, TimeoutError, ssl.SSLError, http.client.HTTPException) as exc:
                last_err = exc
                if attempt >= MAX_429_RETRIES:
                    raise ATSHttpError(f"Network error from {host}: {exc}", status=0) from exc
                self._sleeper(0.5 * (attempt + 1))
            except json.JSONDecodeError as exc:
                raise ATSHttpError(f"Invalid JSON from {host}: {exc}", status=0) from exc
            finally:
                raw_payload = None
                try:
                    close_fn()
                except Exception:
                    pass
                if entered_gate_ctx and gate_stack is not None:
                    gate_stack.__exit__(None, None, None)

        raise ATSHttpError(f"Request failed for {url}: {last_err}", status=0)

    def get_json(
        self,
        url: str,
        *,
        force_large_board_gate: bool = False,
        accept_404: bool = False,
        process_fn: Callable[[Any], Any] | None = None,
    ) -> HttpJsonResponse:
        """Fetch JSON from allowlisted ATS API without following redirects, respecting 429/Retry-After.

        When `process_fn` is provided, it executes inside the `LargePayloadBoardGate` (if entered)
        and `parsed_json` is deleted before the gate releases, keeping large-board peak RAM strictly bounded.
        """
        return self._request_json(
            "GET",
            url,
            force_large_board_gate=force_large_board_gate,
            accept_404=accept_404,
            process_fn=process_fn,
        )

    def post_json(
        self,
        url: str,
        payload: Any = None,
        *,
        headers: dict[str, str] | None = None,
        force_large_board_gate: bool = False,
        accept_404: bool = False,
        process_fn: Callable[[Any], Any] | None = None,
    ) -> HttpJsonResponse:
        """POST JSON via SSRF-pinned _PinnedHTTPSConnection without following redirects, respecting 429/Retry-After."""
        return self._request_json(
            "POST",
            url,
            payload=payload,
            headers=headers,
            force_large_board_gate=force_large_board_gate,
            accept_404=accept_404,
            process_fn=process_fn,
        )

    def fetch_large_aware(self, url: str, *, accept_404: bool = False) -> HttpJsonResponse:
        """Convenience wrapper that delegates directly to `get_json`."""
        return self.get_json(url, accept_404=accept_404)
