#!/usr/bin/env python3
"""Apify Pay-Per-Event Actor & Local 0-credit CLI Entrypoint for ATS Hiring Signals MCP."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable, Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import json
import os
from pathlib import Path
import re
import signal
import sys
import threading
import time
from typing import Any
import urllib.parse
import urllib.request

from .adapters import (
    CompanyExtractionResult,
    DEFAULT_MAX_JOBS_PER_COMPANY,
    coerce_max_jobs,
    extract_company_jobs,
)
from .http_client import ATSHttpClient, _SSL_CTX
from .mcp_server import _text_result as _mcp_text_result
from .mcp_server import handle_mcp_request
from .security import parse_company_input
from .signals import (
    build_kv_company_signals_json,
    build_kv_hiring_signals_report_md,
    is_non_empty_signal,
    synthesize_company_signal,
)
from .standby_billing import StandbyBilling

SNAPSHOT_KV_STORE_NAME = "ats-hiring-snapshots"
MAX_SEEN_IDS_STORED = 10_000
MAX_HTTP_BODY_BYTES = 1 * 1024 * 1024


def _safe_kv_key(monitor_key: str, target_key: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_.-]+", "_", f"{monitor_key}__{target_key}")
    return clean[:120]


def _company_snapshot_key(monitor_key: str, raw_company: str) -> str:
    try:
        parsed = parse_company_input(raw_company)
        stem = parsed.canonical_stem or parsed.explicit_slug or raw_company
    except ValueError:
        stem = raw_company
    return _safe_kv_key(monitor_key, stem.lower())


def _canonical_snapshot_key(monitor_key: str, ats_provider: str, board_slug: str) -> str:
    return _safe_kv_key(monitor_key, f"{ats_provider.strip().lower()}__{board_slug.strip().lower()}")


def _known_tier0_board(raw_company: str) -> tuple[str, str] | None:
    try:
        parsed = parse_company_input(raw_company)
    except ValueError:
        return None
    if parsed.kind == "tier0_url" and parsed.explicit_provider and parsed.explicit_slug:
        return (parsed.explicit_provider.lower(), parsed.explicit_slug.lower())
    return None


def _company_input_dedupe_key(raw_company: str) -> str:
    cleaned = raw_company.strip()
    try:
        parsed = parse_company_input(cleaned)
    except ValueError:
        return f"raw:{cleaned.lower()}"
    if parsed.kind == "tier0_url" and parsed.explicit_provider and parsed.explicit_slug:
        return f"tier0:{parsed.explicit_provider.lower()}:{parsed.explicit_slug.lower()}"
    if parsed.kind == "domain" and parsed.requested_domain:
        return f"domain:{parsed.requested_domain.lower()}"
    if parsed.kind == "slug":
        return f"slug:{cleaned.lower()}"
    return f"raw:{cleaned.lower()}"


def _normalize_companies_input(raw_companies: Any, *, default: list[str] | None = None) -> list[str]:
    if isinstance(raw_companies, str) and raw_companies.strip():
        raw_list = [raw_companies.strip()]
    elif isinstance(raw_companies, list):
        raw_list = [str(c).strip() for c in raw_companies if isinstance(c, str) and str(c).strip()]
    else:
        raw_list = []

    if not raw_list:
        return list(default) if default is not None else ["stripe"]

    deduped: list[str] = []
    seen_keys: set[str] = set()
    for comp in raw_list:
        key = _company_input_dedupe_key(comp)
        if key not in seen_keys:
            seen_keys.add(key)
            deduped.append(comp)
    return deduped


def _merge_seen_lists(*snaps: Any) -> list[str]:
    merged: dict[str, None] = {}
    for snap in snaps:
        for uid in _snapshot_seen_list(snap):
            merged.setdefault(uid, None)
    return list(merged)


def _board_key_from_result(res: CompanyExtractionResult) -> tuple[str, str] | None:
    provider_l = (res.ats_provider or "").strip().lower()
    slug_l = (res.board_slug or "").strip().lower()
    if provider_l and slug_l:
        return (provider_l, slug_l)
    return None


def _select_candidate_jobs(
    res: CompanyExtractionResult,
    *,
    baseline_only: bool,
    only_new_jobs: bool,
    merged_seen_set: set[str],
    delivered_job_uids: set[str],
) -> list[dict[str, Any]]:
    if baseline_only:
        return []
    out: list[dict[str, Any]] = []
    seen_in_batch: set[str] = set()
    for job in res.jobs:
        uid = str(job.get("job_uid") or "").strip()
        if uid:
            if uid in delivered_job_uids or uid in seen_in_batch:
                continue
            if only_new_jobs and uid in merged_seen_set:
                continue
            seen_in_batch.add(uid)
        out.append(job)
    return out


def _extract_prev_open_roles(ats_provider: str, *snaps: Any) -> int | None:
    provider_l = ats_provider.strip().lower()
    for snap in snaps:
        if not isinstance(snap, Mapping):
            continue
        snap_provider = str(snap.get("ats_provider") or "").strip().lower()
        if snap_provider and provider_l and snap_provider != provider_l:
            continue
        raw_count = snap.get("total_open_roles")
        if isinstance(raw_count, (int, float)) and not isinstance(raw_count, bool):
            return int(raw_count)
    return None


def _extract_pricing_state(actor: Any) -> tuple[bool | None, set[str], dict[str, Decimal], Decimal | None]:
    """Inspect active pricing & max_total_charge_usd via Actor.get_charging_manager().get_pricing_info()."""
    env_max: Decimal | None = None
    raw_env_max = (os.environ.get("ACTOR_MAX_TOTAL_CHARGE_USD") or "").strip()
    if raw_env_max:
        try:
            env_max = Decimal(raw_env_max)
        except InvalidOperation:
            env_max = None

    get_cm = getattr(actor, "get_charging_manager", None)
    if not callable(get_cm):
        return None, set(), {}, env_max
    try:
        cm = get_cm()
        get_info = getattr(cm, "get_pricing_info", None)
        if not callable(get_info):
            return None, set(), {}, env_max
        pricing_info = get_info()
    except Exception:
        return None, set(), {}, env_max

    if pricing_info is None:
        return None, set(), {}, env_max

    if isinstance(pricing_info, Mapping):
        raw_is_ppe = pricing_info.get("is_pay_per_event")
        if raw_is_ppe is None and "pricingModel" in pricing_info:
            raw_is_ppe = pricing_info.get("pricingModel") == "PAY_PER_EVENT"
        elif raw_is_ppe is None and "pricing_model" in pricing_info:
            raw_is_ppe = pricing_info.get("pricing_model") == "PAY_PER_EVENT"
        is_ppe = raw_is_ppe if isinstance(raw_is_ppe, bool) else None

        events_map = pricing_info.get("per_event_prices")
        if not isinstance(events_map, Mapping):
            ppe_block = pricing_info.get("pricingPerEvent") or pricing_info.get("pricing_per_event")
            if isinstance(ppe_block, Mapping):
                events_map = ppe_block.get("actorChargeEvents") or ppe_block.get("actor_charge_events")
        raw_max = pricing_info.get("max_total_charge_usd")
    else:
        raw_is_ppe = getattr(pricing_info, "is_pay_per_event", None)
        if not isinstance(raw_is_ppe, bool):
            pm = getattr(pricing_info, "pricing_model", None)
            raw_is_ppe = (pm == "PAY_PER_EVENT") if isinstance(pm, str) else None
        is_ppe = raw_is_ppe if isinstance(raw_is_ppe, bool) else None

        events_map = getattr(pricing_info, "per_event_prices", None)
        if not isinstance(events_map, Mapping):
            ppe_block = getattr(pricing_info, "pricing_per_event", None)
            events_map = getattr(ppe_block, "actor_charge_events", None) if ppe_block is not None else None
        raw_max = getattr(pricing_info, "max_total_charge_usd", None)

    max_usd = env_max
    if isinstance(raw_max, Decimal) and raw_max.is_finite():
        max_usd = raw_max if max_usd is None else min(max_usd, raw_max)
    elif isinstance(raw_max, (int, float)) and not isinstance(raw_max, bool):
        d_raw = Decimal(str(raw_max))
        if d_raw.is_finite():
            max_usd = d_raw if max_usd is None else min(max_usd, d_raw)

    configured_events: set[str] = set()
    event_prices: dict[str, Decimal] = {}
    if isinstance(events_map, Mapping):
        for name, val in events_map.items():
            if isinstance(name, str) and val is not None:
                configured_events.add(name)
                if isinstance(val, Decimal) and val.is_finite():
                    event_prices[name] = val
                elif isinstance(val, (int, float)) and not isinstance(val, bool):
                    d_val = Decimal(str(val))
                    if d_val.is_finite():
                        event_prices[name] = d_val
                elif isinstance(val, Mapping) and val.get("eventPriceUsd") is not None:
                    raw_ev_price = val["eventPriceUsd"]
                    if not isinstance(raw_ev_price, bool):
                        try:
                            d_val = Decimal(str(raw_ev_price))
                            if d_val.is_finite():
                                event_prices[name] = d_val
                        except InvalidOperation:
                            pass

    return is_ppe, configured_events, event_prices, max_usd


def _parse_charge_result(charge_res: Any) -> tuple[int, bool]:
    """Return (charged_count, event_charge_limit_reached) safely across SDK models and mocks."""
    if charge_res is None:
        return 1, False
    if isinstance(charge_res, Mapping):
        raw_count = charge_res.get("charged_count", 0)
        raw_limit = charge_res.get("event_charge_limit_reached", False)
    else:
        raw_count = getattr(charge_res, "charged_count", 0)
        raw_limit = getattr(charge_res, "event_charge_limit_reached", False)

    if isinstance(raw_count, (int, float)) and not isinstance(raw_count, bool):
        charged_count = int(raw_count)
    else:
        try:
            charged_count = int(raw_count)
        except (TypeError, ValueError):
            charged_count = 0

    if isinstance(raw_limit, bool):
        limit_reached = raw_limit
    elif isinstance(raw_limit, (int, float)):
        limit_reached = bool(raw_limit)
    else:
        limit_reached = False

    return charged_count, limit_reached


def _supports_kwarg(fn: Callable[..., Any], kwarg_name: str) -> bool:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for name, param in sig.parameters.items():
        if name == kwarg_name or param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
    return False


async def _write_default_kv(
    actor_obj: Any,
    default_kvs: Any,
    key: str,
    value: str,
    content_type: str,
) -> None:
    set_fn = getattr(actor_obj, "set_value", None)
    if callable(set_fn):
        if _supports_kwarg(set_fn, "content_type"):
            await set_fn(key, value, content_type=content_type)
        else:
            await set_fn(key, value)
        return
    if default_kvs is not None:
        kvs_set = getattr(default_kvs, "set_value", None)
        if callable(kvs_set):
            if _supports_kwarg(kvs_set, "content_type"):
                await kvs_set(key, value, content_type=content_type)
            else:
                await kvs_set(key, value)


def _snapshot_payload(
    res: CompanyExtractionResult,
    *,
    prev_seen_ids: Iterable[str],
    pushed_jobs: list[dict[str, Any]],
    mark_board_seen: bool = False,
) -> dict[str, Any]:
    """Build the onlyNewJobs snapshot document.

    Invariant: a job ID is recorded as seen ONLY if it was actually delivered (``pushed_jobs``) or was already
    seen in a previous run. Jobs cut by ``maxJobsPerCompany``, skipped by a filter, whose detail fetch failed, or
    that were not billed because the budget ran out are NOT recorded, so a later run still returns them.
    ``mark_board_seen=True`` (explicit baseline mode) additionally records every ID currently on the board.
    """
    merged: dict[str, None] = dict.fromkeys(str(x) for x in prev_seen_ids)
    if mark_board_seen:
        merged.update(dict.fromkeys(str(x) for x in res.all_board_job_ids))
    for job in pushed_jobs:
        uid = job.get("job_uid")
        if uid:
            merged.setdefault(str(uid), None)

    # Forget IDs of closed postings, but only when the adapter listed the complete board (SmartRecruiters/Workday
    # pagination is partial on purpose) and the listing is non-empty (an empty listing must never wipe the history).
    if res.ats_provider not in ("smartrecruiters", "workday") and res.all_board_job_ids:
        on_board = set(res.all_board_job_ids)
        merged = {k: None for k in merged if k in on_board}

    merged_ids = list(merged)
    if len(merged_ids) > MAX_SEEN_IDS_STORED:
        merged_ids = merged_ids[-MAX_SEEN_IDS_STORED:]

    return {
        "schema_version": "1.1",
        "updated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "ats_provider": res.ats_provider,
        "board_slug": res.board_slug,
        "total_open_roles": res.total_open_roles,
        "seen_job_ids": merged_ids,
    }


def _snapshot_seen_list(prev_snap: Any) -> list[str]:
    """Previously seen job IDs (insertion ordered) from a stored snapshot; tolerant of corrupt documents."""
    if not isinstance(prev_snap, Mapping):
        return []
    raw = prev_snap.get("seen_job_ids")
    if not isinstance(raw, list):
        return []
    return [str(x) for x in raw if isinstance(x, str) and x]


def _actor_deadline_monotonic(safety_secs: float = 45.0) -> float | None:
    """Translate Apify's ACTOR_TIMEOUT_AT (ISO-8601) into a time.monotonic() deadline, minus a safety margin."""
    raw = os.environ.get("ACTOR_TIMEOUT_AT")
    if not raw:
        return None
    try:
        timeout_at = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
        if timeout_at.tzinfo is None:
            timeout_at = timeout_at.replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    remaining = (timeout_at - datetime.now(timezone.utc)).total_seconds() - safety_secs
    return time.monotonic() + max(0.0, remaining)

def _is_at_home() -> bool:
    return (os.environ.get("APIFY_IS_AT_HOME") or "").strip().lower() in ("1", "true", "yes")


def _is_standby_handler_context(actor_obj: Any) -> bool:
    env_origin = (os.environ.get("APIFY_META_ORIGIN") or "").strip().upper()
    if env_origin:
        return env_origin == "STANDBY"
    cfg = getattr(actor_obj, "configuration", None)
    meta_origin = str(getattr(cfg, "meta_origin", "") or "").strip().upper()
    return meta_origin in ("STANDBY", "")


def _is_standby_mode(actor_obj: Any) -> bool:
    env_origin = (os.environ.get("APIFY_META_ORIGIN") or "").strip().upper()
    if env_origin == "STANDBY":
        return True
    cfg = getattr(actor_obj, "configuration", None)
    meta_origin = str(getattr(cfg, "meta_origin", "") or "").strip().upper()
    return meta_origin == "STANDBY"


def _standby_port(actor_obj: Any) -> int:
    raw_port = (os.environ.get("ACTOR_WEB_SERVER_PORT") or "").strip()
    if raw_port.isdigit():
        return int(raw_port)
    cfg = getattr(actor_obj, "configuration", None)
    cfg_port = getattr(cfg, "web_server_port", None)
    if isinstance(cfg_port, int) and cfg_port > 0:
        return cfg_port
    return 4321


def _normalize_tenancy(deployment: Any) -> str:
    """Map an Apify ``run.standby.deployment`` value (e.g. ``MULTI_TENANT_abc``) to a canonical tenancy label."""
    txt = str(deployment or "").strip().upper()
    for label in ("MULTI_TENANT", "SINGLE_TENANT"):
        if txt.startswith(label):
            return label
    return "UNKNOWN"


def _fetch_run_tenancy() -> str:
    """Query ``GET /v2/actor-runs/{ACTOR_RUN_ID}`` -> ``standby.deployment`` for the current run tenancy."""
    run_id = (os.environ.get("ACTOR_RUN_ID") or "").strip()
    token = (os.environ.get("APIFY_TOKEN") or "").strip()
    if not run_id or not token:
        return "UNKNOWN"
    base = (os.environ.get("APIFY_API_PUBLIC_BASE_URL") or "https://api.apify.com").strip().rstrip("/")
    req = urllib.request.Request(
        f"{base}/v2/actor-runs/{urllib.parse.quote(run_id, safe='')}",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10.0, context=_SSL_CTX) as resp:  # noqa: S310
            doc = json.loads(resp.read().decode("utf-8", errors="replace"))
        standby = ((doc or {}).get("data") or {}).get("standby")
        return _normalize_tenancy(standby.get("deployment") if isinstance(standby, Mapping) else "")
    except Exception:  # noqa: BLE001 - /health must degrade to UNKNOWN, never crash the server
        return "UNKNOWN"


class _TenancyProbe:
    """Resolve run tenancy OFF the request path so ``/health`` stays O(1) and never blocks on upstream I/O."""

    def __init__(self, fetcher: Callable[[], str] | None = None, *, retry_secs: float = 20.0) -> None:
        self._fetcher = fetcher or _fetch_run_tenancy
        self._retry_secs = retry_secs
        self._value = "UNKNOWN"
        self._last_attempt = float("-inf")
        self._inflight = False
        self._lock = threading.Lock()

    def _refresh(self) -> None:
        try:
            value = _normalize_tenancy(self._fetcher())
        except Exception:  # noqa: BLE001
            value = "UNKNOWN"
        with self._lock:
            if value != "UNKNOWN":
                self._value = value
            self._inflight = False

    def get(self) -> str:
        with self._lock:
            if self._value != "UNKNOWN":
                return self._value
            now = time.monotonic()
            if self._inflight or now - self._last_attempt < self._retry_secs:
                return self._value
            self._inflight = True
            self._last_attempt = now
        threading.Thread(target=self._refresh, name="tenancy-probe", daemon=True).start()
        return "UNKNOWN"


def build_standby_http_server(
    actor_obj: Any,
    *,
    host: str = "0.0.0.0",
    port: int = 4321,
    client: ATSHttpClient | None = None,
    loop: asyncio.AbstractEventLoop | None = None,
    tenancy_probe: _TenancyProbe | None = None,
) -> ThreadingHTTPServer:
    """Create a stdlib ThreadingHTTPServer serving Apify readiness probes and stateless /mcp Streamable HTTP."""
    shared_client = client or ATSHttpClient()
    is_ppe, configured_events, event_prices, max_total_charge_usd = _extract_pricing_state(actor_obj)
    billing = StandbyBilling(
        actor_obj,
        loop,
        required=hasattr(actor_obj, "charge") and is_ppe is True,
        configured_events=configured_events,
        event_prices=event_prices,
        max_total_charge_usd=max_total_charge_usd,
    )
    billable_tool = "extract_ats_hiring_signals"
    probe = tenancy_probe if tenancy_probe is not None else _TenancyProbe()
    tools_semaphore = threading.BoundedSemaphore(8)

    class _StandbyMCPHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_bytes(
            self,
            status: int,
            content_type: str,
            data: bytes,
            *,
            extra_headers: Mapping[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(hk, hv)
            self.end_headers()
            if data:
                self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            path = urllib.parse.urlparse(self.path).path
            if "x-apify-container-server-readiness-probe" in {k.lower(): v for k, v in self.headers.items()}:
                self._send_bytes(200, "text/plain; charset=utf-8", b"ok")
                return
            if path in ("/", "/health", "/healthz"):
                health = {
                    "status": "ok",
                    "mcp_path": "/mcp",
                    "billing_ready": bool(billing.is_ready()),
                    "billing_required": bool(billing.required),
                    "required": bool(billing.required),
                    "tenancy": probe.get(),
                }
                self._send_bytes(200, "application/json; charset=utf-8", json.dumps(health).encode("utf-8"))
                return
            if path == "/mcp":
                self._send_bytes(405, "application/json; charset=utf-8", b'{"error":"Method Not Allowed: POST /mcp"}')
                return
            self._send_bytes(404, "application/json; charset=utf-8", b'{"error":"Not Found"}')

        def do_DELETE(self) -> None:  # noqa: N802
            self._send_bytes(204, "text/plain; charset=utf-8", b"")

        def do_POST(self) -> None:  # noqa: N802
            path = urllib.parse.urlparse(self.path).path
            if path not in ("/mcp", "/"):
                self._send_bytes(404, "application/json; charset=utf-8", b'{"error":"Not Found"}')
                return

            try:
                content_len = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self._send_bytes(400, "application/json; charset=utf-8", b'{"error":"Invalid Content-Length"}')
                return
            if content_len < 0 or content_len > MAX_HTTP_BODY_BYTES:
                self._send_bytes(413, "application/json; charset=utf-8", b'{"error":"Payload Too Large"}')
                return

            raw = self.rfile.read(content_len) if content_len > 0 else b""
            try:
                req_obj = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                err = json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
                self._send_bytes(200, "application/json; charset=utf-8", err.encode("utf-8"))
                return

            if isinstance(req_obj, list):
                err = json.dumps(
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: batches unsupported"}}
                )
                self._send_bytes(200, "application/json; charset=utf-8", err.encode("utf-8"))
                return

            is_tools_call = isinstance(req_obj, dict) and req_obj.get("method") == "tools/call"
            if not is_tools_call:
                resp_obj = handle_mcp_request(req_obj, client=shared_client, billing=None)
                if resp_obj is None:
                    self._send_bytes(202, "application/json; charset=utf-8", b"")
                    return
                self._send_bytes(200, "application/json; charset=utf-8", json.dumps(resp_obj, ensure_ascii=False).encode("utf-8"))
                return

            if not tools_semaphore.acquire(blocking=False):
                busy_body = json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": req_obj.get("id"),
                        "error": {"code": -32000, "message": "Server busy: concurrency limit (8) reached"},
                    }
                ).encode("utf-8")
                self._send_bytes(
                    503,
                    "application/json; charset=utf-8",
                    busy_body,
                    extra_headers={"Retry-After": "2"},
                )
                return

            try:
                session = None
                if "id" in req_obj:
                    params = req_obj.get("params")
                    tname = str(params.get("name") or "") if isinstance(params, dict) else ""
                    if tname == billable_tool:
                        if _is_at_home() and _is_standby_handler_context(actor_obj) and (
                            is_ppe is not True or not billing.is_ready()
                        ):
                            misconfigured = {
                                "error": "billing_misconfigured",
                                "message": "Pay-per-event billing is not properly configured for this Standby run; no data was fetched or delivered.",
                            }
                            body = json.dumps(
                                {
                                    "jsonrpc": "2.0",
                                    "id": req_obj.get("id"),
                                    "result": _mcp_text_result(misconfigured, is_error=True),
                                },
                                ensure_ascii=False,
                            ).encode("utf-8")
                            self._send_bytes(200, "application/json; charset=utf-8", body)
                            return

                        if billing.required or billing.is_multi_tenant:
                            actor_request_id = (self.headers.get("X-Actor-Request-ID") or "").strip()
                            if not actor_request_id:
                                refusal = {
                                    "error": "missing_request_id",
                                    "message": "This pay-per-event tool requires the X-Actor-Request-ID header; no data was fetched or charged.",
                                }
                                body = json.dumps(
                                    {
                                        "jsonrpc": "2.0",
                                        "id": req_obj.get("id"),
                                        "result": _mcp_text_result(refusal, is_error=True),
                                    },
                                    ensure_ascii=False,
                                ).encode("utf-8")
                                self._send_bytes(200, "application/json; charset=utf-8", body)
                                return
                            session = billing.session(actor_request_id)

                resp_obj = handle_mcp_request(req_obj, client=shared_client, billing=session)
                if resp_obj is None:
                    self._send_bytes(202, "application/json; charset=utf-8", b"")
                    return
                self._send_bytes(200, "application/json; charset=utf-8", json.dumps(resp_obj, ensure_ascii=False).encode("utf-8"))
            finally:
                tools_semaphore.release()

    server = ThreadingHTTPServer((host, port), _StandbyMCPHandler)
    server.daemon_threads = True
    return server


async def _run_standby_session(actor_obj: Any, *, client: ATSHttpClient | None = None) -> None:
    port = _standby_port(actor_obj)
    loop = asyncio.get_running_loop()
    server = build_standby_http_server(actor_obj, host="0.0.0.0", port=port, client=client, loop=loop)
    log = getattr(actor_obj, "log", None)
    if log and hasattr(log, "info"):
        log.info(f"Starting Standby MCP Streamable HTTP server on 0.0.0.0:{port} (/mcp)")

    stop_event = asyncio.Event()
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except (NotImplementedError, RuntimeError):
                pass

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        await stop_event.wait()
    except (asyncio.CancelledError, KeyboardInterrupt):
        pass
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5.0)


async def _run_actor_session(
    actor_obj: Any,
    *,
    client: ATSHttpClient | None = None,
    extract_fn: Callable[..., CompanyExtractionResult] | None = None,
) -> None:
    if _is_standby_mode(actor_obj):
        await _run_standby_session(actor_obj, client=client)
        return

    actor_input: dict[str, Any] = await actor_obj.get_input() or {}

    companies = _normalize_companies_input(actor_input.get("companies"), default=["stripe"])

    only_new_jobs = bool(actor_input.get("onlyNewJobs", False))
    baseline_only = bool(actor_input.get("baselineOnly", False))
    include_signals = bool(actor_input.get("includeHiringSignals", True))
    department_filter = actor_input.get("departmentFilter")
    keyword_filter = actor_input.get("keywordFilter")
    raw_wk_details = actor_input.get("includeWorkableDetails")
    include_workable_details = bool(raw_wk_details) if raw_wk_details is not None else None
    monitor_key = str(actor_input.get("monitorKey") or "default-hiring-monitor")

    is_ppe, configured_events, _event_prices, _max_total = _extract_pricing_state(actor_obj)
    charging_enabled = hasattr(actor_obj, "charge") and (is_ppe is not False)
    charge_job_event = (not configured_events) or ("job_extracted" in configured_events)
    charge_signal_event = (not configured_events) or ("company_signal_synthesized" in configured_events)

    log = getattr(actor_obj, "log", None)

    def _warn(msg: str) -> None:
        if log and hasattr(log, "warning"):
            log.warning(msg)

    try:
        max_jobs = coerce_max_jobs(actor_input.get("maxJobsPerCompany"))
    except ValueError as exc:
        _warn(f"Invalid maxJobsPerCompany ({exc}); falling back to {DEFAULT_MAX_JOBS_PER_COMPANY}.")
        max_jobs = DEFAULT_MAX_JOBS_PER_COMPANY
    if baseline_only:
        # Baseline mode returns/bills nothing: it only records the board; one job is enough to resolve it.
        max_jobs = 1
        only_new_jobs = False
    run_deadline = _actor_deadline_monotonic()

    snapshot_kvs = await actor_obj.open_key_value_store(name=SNAPSHOT_KV_STORE_NAME)
    default_kvs = None
    if not callable(getattr(actor_obj, "set_value", None)):
        default_kvs = await actor_obj.open_key_value_store()

    http_client = client or ATSHttpClient()
    resolved_extract = extract_fn or extract_company_jobs

    exhausted_events: set[str] = set()
    stop_due_to_limit = False
    pushed_jobs_all: list[dict[str, Any]] = []
    pushed_signals_all: list[dict[str, Any]] = []
    delivered_boards: set[tuple[str, str]] = set()
    delivered_job_uids: set[str] = set()
    snapshot_cache: dict[str, Any] = {}

    async def _get_snapshot_cached(key: str) -> Any:
        if key not in snapshot_cache:
            snapshot_cache[key] = await snapshot_kvs.get_value(key)
        return snapshot_cache[key]

    async def _load_pre_extract_context(raw_comp: str) -> tuple[str, list[str]]:
        legacy_key = _company_snapshot_key(monitor_key, raw_comp)
        tier0_board = _known_tier0_board(raw_comp)
        pre_canon_key = (
            _canonical_snapshot_key(monitor_key, tier0_board[0], tier0_board[1])
            if tier0_board is not None
            else None
        )
        legacy_snap = await _get_snapshot_cached(legacy_key)
        canon_snap = (
            await _get_snapshot_cached(pre_canon_key)
            if pre_canon_key and pre_canon_key != legacy_key
            else None
        )
        return legacy_key, _merge_seen_lists(legacy_snap, canon_snap)

    def _run_company_sync(raw_comp: str, seen_ids: set[str]) -> CompanyExtractionResult:
        kwargs: dict[str, Any] = {
            "max_jobs_per_company": max_jobs,
            "department_filter": department_filter,
            "keyword_filter": keyword_filter,
            "only_new_jobs": only_new_jobs,
            "seen_job_ids": seen_ids,
            "include_workable_details": include_workable_details,
            "deadline": run_deadline,
            "baseline": baseline_only,
        }
        return resolved_extract(http_client, raw_comp, **kwargs)

    async def _charge_before_push(event_name: str, context_label: str) -> bool:
        """Charge 1 event BEFORE push_data; returns True iff push is paid & permitted."""
        if not charging_enabled:
            return True
        if event_name in exhausted_events:
            _warn(f"{event_name} budget exhausted before {context_label}; stopping.")
            return False
        charge_res = await actor_obj.charge(event_name=event_name, count=1)
        charged_count, limit_reached = _parse_charge_result(charge_res)
        if limit_reached:
            exhausted_events.add(event_name)
        if charged_count == 0:
            exhausted_events.add(event_name)
            _warn(f"Charge limit reached before pushing {context_label} ({event_name}); stopping.")
            return False
        return True

    async def _deliver_company_result(
        res: CompanyExtractionResult,
        legacy_key: str,
    ) -> None:
        nonlocal stop_due_to_limit
        board_key = _board_key_from_result(res)

        # Skip duplicate board aliases BEFORE any charge, push, or KV write.
        if board_key is not None and board_key in delivered_boards:
            return

        prev_snap_legacy = await _get_snapshot_cached(legacy_key)
        canon_key: str | None = None
        prev_snap_canon: Any = None
        prev_snap_slug_legacy: Any = None
        if board_key is not None:
            canon_key = _canonical_snapshot_key(monitor_key, board_key[0], board_key[1])
            if canon_key != legacy_key:
                prev_snap_canon = await _get_snapshot_cached(canon_key)
            slug_legacy_key = _company_snapshot_key(monitor_key, res.board_slug)
            if prev_snap_canon is None and slug_legacy_key not in (legacy_key, canon_key):
                prev_snap_slug_legacy = await _get_snapshot_cached(slug_legacy_key)

        merged_prev_seen = _merge_seen_lists(prev_snap_legacy, prev_snap_canon, prev_snap_slug_legacy)
        merged_seen_set = set(merged_prev_seen)
        prev_count_int = _extract_prev_open_roles(
            board_key[0] if board_key else "", prev_snap_canon, prev_snap_legacy, prev_snap_slug_legacy
        )

        if res.deadline_reached:
            _warn(f"Run time budget reached while extracting {res.board_slug or res.input_raw}; returning partial results.")

        candidate_jobs = _select_candidate_jobs(
            res,
            baseline_only=baseline_only,
            only_new_jobs=only_new_jobs,
            merged_seen_set=merged_seen_set,
            delivered_job_uids=delivered_job_uids,
        )

        pushed_for_company: list[dict[str, Any]] = []
        for job in candidate_jobs:
            job_uid = str(job.get("job_uid") or "").strip()
            if job_uid and job_uid in delivered_job_uids:
                continue
            if charging_enabled and charge_job_event:
                ok = await _charge_before_push("job_extracted", job_uid or res.input_raw)
                if not ok:
                    stop_due_to_limit = True
                    break
            await actor_obj.push_data(job)
            if job_uid:
                delivered_job_uids.add(job_uid)
            pushed_for_company.append(job)
            pushed_jobs_all.append(job)

        # Update named KV snapshot honestly (both legacy key and canonical provider__slug key).
        if res.status in ("extracted", "no_matching_jobs") and (
            res.all_board_job_ids or pushed_for_company or merged_prev_seen
        ):
            snap_doc = _snapshot_payload(
                res,
                prev_seen_ids=merged_prev_seen,
                pushed_jobs=pushed_for_company,
                mark_board_seen=baseline_only,
            )
            write_keys = [legacy_key]
            if canon_key and canon_key != legacy_key:
                write_keys.append(canon_key)
            for wk in write_keys:
                await snapshot_kvs.set_value(wk, snap_doc)
                snapshot_cache[wk] = snap_doc

        # Synthesize & charge company_signal_synthesized ONLY when >=1 job pushed & signal is non-empty.
        if not stop_due_to_limit and include_signals and len(pushed_for_company) >= 1:
            signal = synthesize_company_signal(
                res,
                jobs_override=pushed_for_company if len(pushed_for_company) != len(res.jobs) else None,
                previous_job_count=prev_count_int,
                only_new_jobs=only_new_jobs,
            )
            if is_non_empty_signal(signal):
                assert signal is not None
                allowed = True
                if charging_enabled and charge_signal_event:
                    allowed = await _charge_before_push("company_signal_synthesized", f"signal:{res.board_slug}")
                    if not allowed:
                        stop_due_to_limit = True
                if allowed:
                    await actor_obj.push_data(signal)
                    pushed_signals_all.append(signal)

        if board_key is not None and res.status in ("extracted", "no_matching_jobs"):
            delivered_boards.add(board_key)

    if not charging_enabled:
        # Free tier: preload snapshots and extract concurrently, then deliver/dedupe sequentially.
        preload_keys: list[str] = []
        preload_seen: set[str] = set()
        company_keys: list[tuple[str, str, str | None]] = []
        for raw_comp in companies:
            leg_key = _company_snapshot_key(monitor_key, raw_comp)
            tier0_board = _known_tier0_board(raw_comp)
            can_key = (
                _canonical_snapshot_key(monitor_key, tier0_board[0], tier0_board[1])
                if tier0_board is not None
                else None
            )
            company_keys.append((raw_comp, leg_key, can_key))
            for k in (leg_key, can_key):
                if k and k not in preload_seen:
                    preload_seen.add(k)
                    preload_keys.append(k)
        if preload_keys:
            loaded_vals = await asyncio.gather(*(snapshot_kvs.get_value(k) for k in preload_keys))
            for k, val in zip(preload_keys, loaded_vals):
                snapshot_cache[k] = val

        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = []
            for raw_comp, leg_key, can_key in company_keys:
                seen = set(
                    _merge_seen_lists(
                        snapshot_cache.get(leg_key),
                        snapshot_cache.get(can_key) if can_key else None,
                    )
                )
                futures.append(asyncio.wrap_future(executor.submit(_run_company_sync, raw_comp, seen)))
            results = list(await asyncio.gather(*futures))
        for res, (_raw_comp, leg_key, _can_key) in zip(results, company_keys):
            await _deliver_company_result(res, leg_key)
    else:
        # Paid tier: process company-by-company so budget exhaustion stops immediately without wasted fetches.
        loop = asyncio.get_running_loop()
        with ThreadPoolExecutor(max_workers=1) as executor:
            for raw_comp in companies:
                if stop_due_to_limit or (charge_job_event and "job_extracted" in exhausted_events):
                    break
                if run_deadline is not None and time.monotonic() >= run_deadline:
                    _warn("Run time budget exhausted; remaining companies were skipped (re-run to continue).")
                    break
                tier0_board = _known_tier0_board(raw_comp)
                if tier0_board is not None and tier0_board in delivered_boards:
                    continue
                leg_key, merged_seen_list = await _load_pre_extract_context(raw_comp)
                res = await loop.run_in_executor(executor, _run_company_sync, raw_comp, set(merged_seen_list))
                await _deliver_company_result(res, leg_key)
                if stop_due_to_limit:
                    break

    # Persist KV artifacts strictly from already-billed & pushed items.
    await _write_default_kv(
        actor_obj,
        default_kvs,
        "COMPANY_SIGNALS.json",
        build_kv_company_signals_json(pushed_signals_all),
        "application/json; charset=utf-8",
    )
    await _write_default_kv(
        actor_obj,
        default_kvs,
        "HIRING_SIGNALS_REPORT.md",
        build_kv_hiring_signals_report_md(pushed_signals_all, pushed_jobs_all, monitor_key=monitor_key),
        "text/markdown; charset=utf-8",
    )


async def run_apify_actor(
    *,
    actor: Any | None = None,
    client: ATSHttpClient | None = None,
    extract_fn: Callable[..., CompanyExtractionResult] | None = None,
) -> None:
    if actor is None:
        from apify import Actor as _default_actor  # type: ignore[import-not-found]

        async with _default_actor:
            await _run_actor_session(_default_actor, client=client, extract_fn=extract_fn)
        return

    if hasattr(actor, "__aenter__"):
        async with actor:
            await _run_actor_session(actor, client=client, extract_fn=extract_fn)
    else:
        await _run_actor_session(actor, client=client, extract_fn=extract_fn)


def _read_local_snapshot_file(path: Path | None) -> Any:
    if path is None or not path.is_file():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print(f"warning: ignoring unreadable snapshot {path}", file=sys.stderr)
        return {}


def run_local_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Local 0-credit CLI for ATS Hiring Signals MCP")
    parser.add_argument("companies", nargs="*", default=["linear"])
    parser.add_argument("--max-jobs", type=int, default=DEFAULT_MAX_JOBS_PER_COMPANY)
    parser.add_argument("--department", default="", help="Comma-separated department filter")
    parser.add_argument("--keyword", default="", help="Comma-separated keyword filter")
    parser.add_argument("--only-new", action="store_true", help="Only output jobs not in snapshot dir")
    parser.add_argument("--no-signals", action="store_true", help="Skip company hiring signal synthesis")
    parser.add_argument("--no-workable-details", action="store_true", help="Disable Workable ?details=true flag")
    parser.add_argument("--snapshot-dir", default="", help="Optional local folder for onlyNewJobs KV snapshots")
    parser.add_argument(
        "--baseline",
        action="store_true",
        help="Record the whole current board as already seen in --snapshot-dir WITHOUT returning any job (start monitoring from now)",
    )
    parser.add_argument("--standby", action="store_true", help="Run local Standby HTTP MCP server on --port")
    parser.add_argument("--port", type=int, default=4321)
    args = parser.parse_args(argv)

    if args.standby:
        class _LocalActor:
            pass

        srv = build_standby_http_server(_LocalActor(), host="127.0.0.1", port=args.port)
        print(f"Standby MCP listening on http://127.0.0.1:{args.port}/mcp", flush=True)
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            srv.shutdown()
            srv.server_close()
        return 0

    if args.baseline and not args.snapshot_dir:
        parser.error("--baseline requires --snapshot-dir")

    snap_dir = Path(args.snapshot_dir) if args.snapshot_dir else None
    if snap_dir:
        snap_dir.mkdir(parents=True, exist_ok=True)

    http_client = ATSHttpClient()
    output_items: list[dict[str, Any]] = []
    companies = _normalize_companies_input(args.companies, default=["linear"])
    delivered_boards: set[tuple[str, str]] = set()
    delivered_job_uids: set[str] = set()

    for raw_comp in companies:
        tier0_board = _known_tier0_board(raw_comp)
        if tier0_board is not None and tier0_board in delivered_boards:
            continue

        legacy_key = _company_snapshot_key("local", raw_comp)
        legacy_file = (snap_dir / f"{legacy_key}.json") if snap_dir else None
        prev_snap_legacy = _read_local_snapshot_file(legacy_file)
        pre_canon_key = (
            _canonical_snapshot_key("local", tier0_board[0], tier0_board[1])
            if tier0_board is not None
            else None
        )
        pre_canon_snap = (
            _read_local_snapshot_file(snap_dir / f"{pre_canon_key}.json")
            if (snap_dir and pre_canon_key and pre_canon_key != legacy_key)
            else {}
        )
        pre_seen_ids = set(_merge_seen_lists(prev_snap_legacy, pre_canon_snap))

        res = extract_company_jobs(
            http_client,
            raw_comp,
            max_jobs_per_company=1 if args.baseline else args.max_jobs,
            department_filter=args.department or None,
            keyword_filter=args.keyword or None,
            only_new_jobs=False if args.baseline else args.only_new,
            seen_job_ids=pre_seen_ids,
            include_workable_details=False if args.no_workable_details else None,
            baseline=args.baseline,
        )

        board_key = _board_key_from_result(res)
        if board_key is not None and board_key in delivered_boards:
            continue

        canon_key = _canonical_snapshot_key("local", board_key[0], board_key[1]) if board_key is not None else None
        canon_file = (snap_dir / f"{canon_key}.json") if (snap_dir and canon_key) else None
        prev_snap_canon = (
            _read_local_snapshot_file(canon_file)
            if (canon_file and canon_key != legacy_key)
            else {}
        )
        prev_snap_slug_legacy: Any = {}
        if snap_dir and board_key is not None and not prev_snap_canon:
            slug_legacy_key = _company_snapshot_key("local", res.board_slug)
            if slug_legacy_key not in (legacy_key, canon_key):
                prev_snap_slug_legacy = _read_local_snapshot_file(snap_dir / f"{slug_legacy_key}.json")

        merged_prev_seen = _merge_seen_lists(prev_snap_legacy, prev_snap_canon, prev_snap_slug_legacy)
        merged_seen_set = set(merged_prev_seen)
        prev_count = _extract_prev_open_roles(
            board_key[0] if board_key else "", prev_snap_canon, prev_snap_legacy, prev_snap_slug_legacy
        )

        delivered_jobs = _select_candidate_jobs(
            res,
            baseline_only=args.baseline,
            only_new_jobs=args.only_new,
            merged_seen_set=merged_seen_set,
            delivered_job_uids=delivered_job_uids,
        )
        for job in delivered_jobs:
            uid = str(job.get("job_uid") or "").strip()
            if uid:
                delivered_job_uids.add(uid)
        output_items.extend(delivered_jobs)

        if not args.no_signals and delivered_jobs:
            sig = synthesize_company_signal(
                res,
                jobs_override=delivered_jobs if len(delivered_jobs) != len(res.jobs) else None,
                previous_job_count=prev_count,
                only_new_jobs=args.only_new,
            )
            if is_non_empty_signal(sig):
                assert sig is not None
                output_items.append(sig)

        if snap_dir and res.status in ("extracted", "no_matching_jobs") and (
            res.all_board_job_ids or delivered_jobs or merged_prev_seen
        ):
            snap_doc = _snapshot_payload(
                res, prev_seen_ids=merged_prev_seen, pushed_jobs=delivered_jobs, mark_board_seen=args.baseline
            )
            payload_text = json.dumps(snap_doc, indent=2)
            assert legacy_file is not None
            legacy_file.write_text(payload_text, encoding="utf-8")
            if canon_file and canon_key != legacy_key:
                canon_file.write_text(payload_text, encoding="utf-8")

        if board_key is not None and res.status in ("extracted", "no_matching_jobs"):
            delivered_boards.add(board_key)

    print(json.dumps(output_items, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        import apify  # noqa: F401
        import os

        run_as_actor = len(sys.argv) <= 1 and (
            os.environ.get("APIFY_IS_AT_HOME") == "1"
            or (os.environ.get("APIFY_META_ORIGIN") or "").strip().upper() == "STANDBY"
            or bool(os.environ.get("APIFY_LOCAL_STORAGE_DIR"))
            or bool(os.environ.get("ACTOR_TEST_PAY_PER_EVENT"))
        )
        if run_as_actor:
            asyncio.run(run_apify_actor())
        else:
            raise SystemExit(run_local_cli())
    except ImportError:
        raise SystemExit(run_local_cli())
