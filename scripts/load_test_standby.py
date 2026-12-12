#!/usr/bin/env python3
"""Local 8-way concurrent Standby MCP load test (offline Greenhouse fixture, psutil peak RSS <= 360MB check)."""

from __future__ import annotations

import asyncio
from decimal import Decimal
import gc
import json
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any
import urllib.request

import psutil

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.http_client import ATSHttpClient, PerHostRateLimiter  # noqa: E402
from src.main import _TenancyProbe, build_standby_http_server  # noqa: E402

LOAD_TEST_OUTPUT = ROOT / "LOAD_TEST_RSS.json"
STANDBY_POLICY_PATH = ROOT / ".actor" / "standby_policy.json"


def _make_reader(data: bytes):
    pos = [0]

    def read_fn(n: int) -> bytes:
        out = data[pos[0] : pos[0] + n]
        pos[0] += len(out)
        return out

    return read_fn


def _build_fixture_client(*, board_jobs: int = 750) -> ATSHttpClient:
    """Offline mocked Greenhouse fixture (~3.8MB JSON payload) exercising large-board gating, HTML, tech stack & salary."""
    url = "https://boards-api.greenhouse.io/v1/boards/datadog/jobs?content=true"
    jobs = []
    for idx in range(board_jobs):
        dept = "Engineering" if idx % 3 != 0 else "Product"
        loc = "Remote, US" if idx % 2 == 0 else "New York, NY (Hybrid)"
        html_desc = (
            "<p>Build distributed telemetry systems using Python, Go, Kubernetes, Kafka, "
            "PostgreSQL, Terraform, and OpenTelemetry across multi-region clusters.</p>"
            "<p>Compensation range: $175,000 - $235,000 USD base salary plus equity.</p>"
            + ("<p>Scale high-throughput ingestion pipelines and low-latency query engines across distributed cloud services.</p>" * 36)
        )
        jobs.append(
            {
                "id": 900000 + idx,
                "title": f"Senior Distributed Systems Engineer {idx}",
                "company_name": "Datadog",
                "absolute_url": f"https://boards.greenhouse.io/datadog/jobs/{900000 + idx}",
                "location": {"name": loc},
                "departments": [{"name": dept}],
                "first_published": "2026-12-01T10:00:00Z",
                "updated_at": f"2026-12-{(idx % 10) + 1:02d}T12:00:00Z",
                "content": html_desc,
            }
        )
    raw_bytes = json.dumps({"jobs": jobs}).encode("utf-8")

    def transport(req_url: str, headers: dict[str, str], timeout: float):
        if req_url == url:
            return 200, {"content-type": "application/json"}, _make_reader(raw_bytes), lambda: None
        return 404, {}, _make_reader(b""), lambda: None

    return ATSHttpClient(rate_limiter=PerHostRateLimiter(max_rps=10_000.0), transport=transport)


class _LoadActor:
    def get_charging_manager(self) -> Any:
        class _Info:
            is_pay_per_event = True
            per_event_prices = {
                "job_extracted": Decimal("0.002"),
                "company_signal_synthesized": Decimal("0.01"),
            }
            max_total_charge_usd = None

        class _CM:
            is_multi_tenant = True

            def get_pricing_info(self) -> Any:
                return _Info()

        return _CM()

    async def charge(
        self,
        event_name: str,
        *,
        count: int = 1,
        request_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        return {"charged_count": count, "event_charge_limit_reached": False}


def run_load_test(*, concurrency: int = 8, max_jobs_per_company: int = 50, board_jobs: int = 750) -> dict[str, Any]:
    proc = psutil.Process(os.getpid())
    gc.collect()
    baseline_rss = proc.memory_info().rss

    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever, daemon=True)
    loop_thread.start()

    client = _build_fixture_client(board_jobs=board_jobs)
    server = build_standby_http_server(
        _LoadActor(),
        host="127.0.0.1",
        port=0,
        client=client,
        loop=loop,
        tenancy_probe=_TenancyProbe(lambda: "MULTI_TENANT_load"),
    )
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()

    peak_rss = [baseline_rss]
    stop_sampling = threading.Event()

    def sampler() -> None:
        while not stop_sampling.is_set():
            rss = proc.memory_info().rss
            if rss > peak_rss[0]:
                peak_rss[0] = rss
            time.sleep(0.005)

    sampler_thread = threading.Thread(target=sampler, daemon=True)
    sampler_thread.start()

    results: list[dict[str, Any]] = []
    errors: list[str] = []
    res_lock = threading.Lock()
    start_barrier = threading.Barrier(concurrency, timeout=10.0)

    def worker(idx: int) -> None:
        payload = {
            "jsonrpc": "2.0",
            "id": idx + 1,
            "method": "tools/call",
            "params": {
                "name": "extract_ats_hiring_signals",
                "arguments": {
                    "companies": ["https://boards.greenhouse.io/datadog"],
                    "maxJobsPerCompany": max_jobs_per_company,
                    "includeHiringSignals": True,
                },
            },
        }
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/mcp",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-Actor-Request-ID": f"load-req-{idx}"},
            method="POST",
        )
        start_barrier.wait()
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                doc = json.loads(resp.read().decode("utf-8"))
            res_obj = doc["result"]
            inner = json.loads(res_obj["content"][0]["text"])
            cnt = sum(len(c.get("jobs") or []) for c in inner["companies"])
            with res_lock:
                results.append(
                    {
                        "worker": idx,
                        "http_status": resp.status,
                        "is_error": bool(res_obj.get("isError")),
                        "jobs_count": cnt,
                    }
                )
        except Exception as exc:  # noqa: BLE001
            with res_lock:
                errors.append(f"worker-{idx}: {type(exc).__name__}: {exc}")

    t0 = time.monotonic()
    threads = [threading.Thread(target=worker, args=(i,)) for i in range(concurrency)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    elapsed_secs = round(time.monotonic() - t0, 3)

    stop_sampling.set()
    sampler_thread.join(timeout=2)
    server.shutdown()
    server.server_close()
    srv_thread.join(timeout=5)
    loop.call_soon_threadsafe(loop.stop)
    loop_thread.join(timeout=5)

    gc.collect()
    post_gc_rss = proc.memory_info().rss

    mib = 1024 * 1024
    baseline_mb = round(baseline_rss / mib, 2)
    peak_mb = round(peak_rss[0] / mib, 2)
    post_gc_mb = round(post_gc_rss / mib, 2)
    rss_limit_mb = 360.0
    exceeds_360 = peak_mb > rss_limit_mb

    report = {
        "concurrent_calls": concurrency,
        "board_jobs_fixture": board_jobs,
        "max_jobs_per_company": max_jobs_per_company,
        "min_jobs_per_call": min((r["jobs_count"] for r in results), default=0),
        "total_jobs_delivered": sum(r["jobs_count"] for r in results),
        "all_succeeded": (len(errors) == 0 and len(results) == concurrency and all(not r["is_error"] for r in results)),
        "errors": errors,
        "elapsed_secs": elapsed_secs,
        "baseline_rss_bytes": baseline_rss,
        "baseline_rss_mb": baseline_mb,
        "peak_rss_bytes": peak_rss[0],
        "peak_rss_mb": peak_mb,
        "post_gc_rss_mb": post_gc_mb,
        "rss_limit_mb": rss_limit_mb,
        "peak_exceeds_360mb": exceeds_360,
        "recommended_standby_policy": (
            {"desiredRequestsPerActorRun": 2, "maxRequestsPerActorRun": 4}
            if exceeds_360
            else {"desiredRequestsPerActorRun": 4, "maxRequestsPerActorRun": 8}
        ),
        "workers": sorted(results, key=lambda x: x["worker"]),
    }

    if exceeds_360 and STANDBY_POLICY_PATH.is_file():
        pol = json.loads(STANDBY_POLICY_PATH.read_text(encoding="utf-8"))
        pol["desiredRequestsPerActorRun"] = 2
        pol["maxRequestsPerActorRun"] = 4
        STANDBY_POLICY_PATH.write_text(json.dumps(pol, indent=2) + "\n", encoding="utf-8")

    LOAD_TEST_OUTPUT.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


if __name__ == "__main__":
    out = run_load_test()
    print(json.dumps(out, indent=2))
    raise SystemExit(0 if out["all_succeeded"] and out["min_jobs_per_call"] >= 50 else 1)
