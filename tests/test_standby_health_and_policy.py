#!/usr/bin/env python3
"""Standby /health contract (billing_ready + tenancy), stateless KV guard, concurrency 503, and policy tests."""

from __future__ import annotations

import asyncio
from decimal import Decimal
import json
from pathlib import Path
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src import main as main_mod  # noqa: E402
from src.http_client import ATSHttpClient, PerHostRateLimiter  # noqa: E402
from src.main import (  # noqa: E402
    _TenancyProbe,
    _fetch_run_tenancy,
    _normalize_tenancy,
    _run_actor_session,
    build_standby_http_server,
)
from src.mcp_server import handle_mcp_request  # noqa: E402
from tests.test_billing_and_diff import _sample_jobs  # noqa: E402
from tests.test_standby_billing_and_mcp import _StandbyActor  # noqa: E402


class _Health:
    """Start a real Standby server (ephemeral port) and inspect /health and /mcp."""

    def __init__(self, actor: object, probe: _TenancyProbe) -> None:
        self.loop = asyncio.new_event_loop()
        self._lt = threading.Thread(target=self.loop.run_forever, daemon=True)
        self._lt.start()
        self.server = build_standby_http_server(actor, host="127.0.0.1", port=0, loop=self.loop, tenancy_probe=probe)
        self.port = self.server.server_address[1]
        self._st = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._st.start()

    def get(self, path: str = "/health", *, headers: dict[str, str] | None = None) -> tuple[int, str]:
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", headers=headers or {}, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, exc.read().decode("utf-8")
            finally:
                exc.close()

    def get_json(self, path: str = "/health") -> tuple[int, dict]:
        code, raw = self.get(path)
        return code, json.loads(raw)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._st.join(timeout=5)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._lt.join(timeout=5)


def _wait_for(pred, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def _mock_greenhouse_client(slug: str = "datadog", count: int = 12) -> ATSHttpClient:
    url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
    jobs = [
        {
            "id": 5000 + i,
            "title": f"Senior Systems Engineer {i}",
            "company_name": slug.capitalize(),
            "absolute_url": f"https://boards.greenhouse.io/{slug}/jobs/{5000 + i}",
            "location": {"name": "Remote"},
            "departments": [{"name": "Engineering"}],
            "first_published": "2026-12-01T10:00:00Z",
            "updated_at": "2026-12-05T10:00:00Z",
            "content": "<p>Python, Go, Kubernetes, PostgreSQL</p>",
        }
        for i in range(count)
    ]

    def transport(req_url: str, headers: dict[str, str], timeout: float):
        if req_url == url:
            raw = json.dumps({"jobs": jobs}).encode("utf-8")
            pos = [0]

            def read_fn(n: int) -> bytes:
                out = raw[pos[0] : pos[0] + n]
                pos[0] += len(out)
                return out

            return 200, {"content-type": "application/json"}, read_fn, lambda: None
        return 404, {}, lambda n: b"", lambda: None

    return ATSHttpClient(rate_limiter=PerHostRateLimiter(max_rps=1000.0), transport=transport)


class HealthContractTests(unittest.TestCase):
    def _health(self, actor: object, tenancy: str = "MULTI_TENANT") -> dict:
        h = _Health(actor, _TenancyProbe(lambda: tenancy))
        try:
            _wait_for(lambda: h.get_json()[1]["tenancy"] != "UNKNOWN" or tenancy == "UNKNOWN", 5.0)
            status, body = h.get_json()
            self.assertEqual(status, 200)
            return body
        finally:
            h.close()

    def test_ppe_actor_reports_billing_ready_and_tenancy(self) -> None:
        body = self._health(_StandbyActor())
        self.assertIs(body["billing_ready"], True)
        self.assertIs(body["billing_required"], True)
        self.assertIs(body["required"], True)
        self.assertEqual(body["tenancy"], "MULTI_TENANT")
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["mcp_path"], "/mcp")

    def test_non_ppe_actor_is_not_billing_ready(self) -> None:
        body = self._health(_StandbyActor(is_ppe=False))
        self.assertIs(body["billing_ready"], False)
        self.assertIs(body["billing_required"], False)
        self.assertIs(body["required"], False)

    def test_event_missing_from_pricing_is_not_billing_ready(self) -> None:
        body = self._health(_StandbyActor(events={"job_extracted": Decimal("0.002")}))
        self.assertIs(body["billing_ready"], False, "company_signal_synthesized missing => not billing_ready")

    def test_actor_without_charge_channel_is_not_billing_ready(self) -> None:
        class _NoCharge:
            pass

        body = self._health(_NoCharge())
        self.assertIs(body["billing_ready"], False)

    def test_single_tenant_is_reported_truthfully(self) -> None:
        self.assertEqual(self._health(_StandbyActor(), tenancy="SINGLE_TENANT")["tenancy"], "SINGLE_TENANT")

    def test_unresolved_tenancy_is_unknown_not_multi_tenant(self) -> None:
        h = _Health(_StandbyActor(), _TenancyProbe(lambda: "UNKNOWN"))
        try:
            self.assertEqual(h.get_json()[1]["tenancy"], "UNKNOWN")
        finally:
            h.close()

    def test_health_never_blocks_on_slow_tenancy_lookup(self) -> None:
        release = threading.Event()
        probe = _TenancyProbe(lambda: (release.wait(10) and "MULTI_TENANT") or "UNKNOWN")
        h = _Health(_StandbyActor(), probe)
        try:
            t0 = time.monotonic()
            _, body = h.get_json()
            self.assertLess(time.monotonic() - t0, 2.0)
            self.assertEqual(body["tenancy"], "UNKNOWN")
        finally:
            release.set()
            h.close()

    def _post_mcp(self, port: int, payload: dict, *, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], dict | None]:
        req_headers = {"Content-Type": "application/json"}
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}/mcp",
            data=json.dumps(payload).encode("utf-8"),
            headers=req_headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read().decode("utf-8")
                body = json.loads(raw) if raw else None
            finally:
                hdrs = {k.lower(): v for k, v in exc.headers.items()}
                exc.close()
            return exc.code, hdrs, body

    def test_standby_http_probes_and_methods(self) -> None:
        h = _Health(_StandbyActor(), _TenancyProbe(lambda: "MULTI_TENANT"))
        try:
            c_probe, b_probe = h.get("/", headers={"x-apify-container-server-readiness-probe": "1"})
            self.assertEqual(c_probe, 200)
            self.assertEqual(b_probe, "ok")

            c_get_mcp, _ = h.get("/mcp")
            self.assertEqual(c_get_mcp, 405)

            req_del = urllib.request.Request(f"http://127.0.0.1:{h.port}/mcp", method="DELETE")
            with urllib.request.urlopen(req_del, timeout=5) as resp:
                self.assertEqual(resp.status, 204)

            c_notif, _, b_notif = self._post_mcp(h.port, {"jsonrpc": "2.0", "method": "notifications/initialized"})
            self.assertEqual(c_notif, 202)
            self.assertIsNone(b_notif)
        finally:
            h.close()

    def test_standby_at_home_without_ppe_returns_billing_misconfigured_and_no_data(self) -> None:
        class _NoChargeActor:
            pass

        for actor in (
            _StandbyActor(is_ppe=False),
            _NoChargeActor(),
            _StandbyActor(events={"job_extracted": Decimal("0.002")}),
        ):
            with self.subTest(actor=type(actor).__name__):
                with patch.dict("os.environ", {"APIFY_IS_AT_HOME": "1", "APIFY_META_ORIGIN": "STANDBY"}):
                    h = _Health(actor, _TenancyProbe(lambda: "MULTI_TENANT"))
                    try:
                        _, h_body = h.get_json()
                        self.assertIs(h_body["billing_ready"], False)
                        with patch("src.mcp_server.extract_company_jobs") as extract_mock:
                            code, _, rpc = self._post_mcp(
                                h.port,
                                {
                                    "jsonrpc": "2.0",
                                    "id": 101,
                                    "method": "tools/call",
                                    "params": {
                                        "name": "extract_ats_hiring_signals",
                                        "arguments": {"companies": ["stripe"]},
                                    },
                                },
                                headers={"X-Actor-Request-ID": "req-misconf"},
                            )
                        self.assertEqual(code, 200)
                        assert rpc is not None
                        self.assertTrue(rpc["result"]["isError"])
                        inner = json.loads(rpc["result"]["content"][0]["text"])
                        self.assertEqual(inner["error"], "billing_misconfigured")
                        extract_mock.assert_not_called()
                    finally:
                        h.close()

    def test_standby_handler_is_stateless_and_never_touches_kv(self) -> None:
        class _KvForbiddenActor(_StandbyActor):
            async def get_input(self):
                raise AssertionError("get_input must not be called in Standby")

            async def open_key_value_store(self, *args, **kwargs):  # noqa: ANN002, ANN003
                raise AssertionError("open_key_value_store must not be called in Standby")

            async def get_value(self, *args, **kwargs):  # noqa: ANN002, ANN003
                raise AssertionError("get_value must not be called in Standby")

            async def set_value(self, *args, **kwargs):  # noqa: ANN002, ANN003
                raise AssertionError("set_value must not be called in Standby")

        actor = _KvForbiddenActor(is_multi_tenant=True)
        h = _Health(actor, _TenancyProbe(lambda: "MULTI_TENANT"))
        try:
            with (
                patch.object(_KvForbiddenActor, "open_key_value_store", side_effect=RuntimeError("KV disabled")),
                patch.object(_KvForbiddenActor, "get_value", side_effect=RuntimeError("KV disabled")),
                patch.object(_KvForbiddenActor, "set_value", side_effect=RuntimeError("KV disabled")),
                patch("src.mcp_server.extract_company_jobs", return_value=_sample_jobs("acme", ["1", "2"], set(), False)),
            ):
                status, health_doc = h.get_json("/health")
                self.assertEqual(status, 200)
                self.assertEqual(health_doc["status"], "ok")

                for mid, method in ((1, "initialize"), (2, "ping"), (3, "tools/list")):
                    c, _, r = self._post_mcp(h.port, {"jsonrpc": "2.0", "id": mid, "method": method, "params": {}})
                    self.assertEqual(c, 200)
                    assert r is not None
                    self.assertIn("result", r)

                c_call, _, r_call = self._post_mcp(
                    h.port,
                    {
                        "jsonrpc": "2.0",
                        "id": 4,
                        "method": "tools/call",
                        "params": {
                            "name": "extract_ats_hiring_signals",
                            "arguments": {"companies": ["acme"], "includeHiringSignals": True},
                        },
                    },
                    headers={"X-Actor-Request-ID": "req-stateless"},
                )
                self.assertEqual(c_call, 200)
                assert r_call is not None
                self.assertFalse(r_call["result"]["isError"])
                self.assertEqual(actor.calls, [("job_extracted", 2, "req-stateless"), ("company_signal_synthesized", 1, "req-stateless")])
        finally:
            h.close()

        # Verify _run_actor_session routes STANDBY origin directly to Standby without calling get_input or KV.
        kv_actor = _KvForbiddenActor(is_multi_tenant=True)
        with (
            patch.dict("os.environ", {"APIFY_META_ORIGIN": "STANDBY"}),
            patch("src.main._run_standby_session", return_value=None) as run_sb,
        ):
            asyncio.run(_run_actor_session(kv_actor))
            run_sb.assert_called_once()

    def test_standby_semaphore_bounds_tools_call_to_8_returns_503_and_keeps_control_plane_o1(self) -> None:
        actor = _StandbyActor(is_multi_tenant=True)
        h = _Health(actor, _TenancyProbe(lambda: "MULTI_TENANT"))
        all_8_entered = threading.Event()
        release_8 = threading.Event()
        counter_lock = threading.Lock()
        in_flight = [0]

        def slow_extract(client, raw_comp, **kwargs):
            with counter_lock:
                in_flight[0] += 1
                if in_flight[0] == 8:
                    all_8_entered.set()
            release_8.wait(timeout=10.0)
            return _sample_jobs("acme", ["1", "2"], set(), False)

        try:
            with patch("src.mcp_server.extract_company_jobs", side_effect=slow_extract):
                responses: list[tuple[int, dict[str, str], dict | None]] = []
                threads: list[threading.Thread] = []

                def run_slot(idx: int) -> None:
                    responses.append(
                        self._post_mcp(
                            h.port,
                            {
                                "jsonrpc": "2.0",
                                "id": idx,
                                "method": "tools/call",
                                "params": {
                                    "name": "extract_ats_hiring_signals",
                                    "arguments": {"companies": ["acme"]},
                                },
                            },
                            headers={"X-Actor-Request-ID": f"slot-{idx}"},
                        )
                    )

                for i in range(8):
                    t = threading.Thread(target=run_slot, args=(i,))
                    t.start()
                    threads.append(t)

                self.assertTrue(all_8_entered.wait(timeout=5.0), "8 concurrent tools/call slots should enter simultaneously")

                charges_before = len(actor.calls)
                c_503, hdr_503, _ = self._post_mcp(
                    h.port,
                    {
                        "jsonrpc": "2.0",
                        "id": 99,
                        "method": "tools/call",
                        "params": {
                            "name": "extract_ats_hiring_signals",
                            "arguments": {"companies": ["acme"]},
                        },
                    },
                    headers={"X-Actor-Request-ID": "slot-99"},
                )
                self.assertEqual(c_503, 503)
                self.assertEqual(hdr_503.get("retry-after"), "2")
                self.assertEqual(len(actor.calls), charges_before)

                # Control plane (/health, initialize, ping, tools/list) stays O(1) while all 8 slots are occupied.
                t0 = time.monotonic()
                hs, _ = h.get_json("/health")
                self.assertEqual(hs, 200)
                for mid, method in ((10, "initialize"), (11, "ping"), (12, "tools/list")):
                    mc, _, mr = self._post_mcp(h.port, {"jsonrpc": "2.0", "id": mid, "method": method, "params": {}})
                    self.assertEqual(mc, 200)
                    assert mr is not None
                    self.assertIn("result", mr)
                self.assertLess(time.monotonic() - t0, 2.0)

                release_8.set()
                for t in threads:
                    t.join(timeout=5.0)

                self.assertEqual(len(responses), 8)
                self.assertTrue(all(st == 200 for st, _, _ in responses))
        finally:
            release_8.set()
            h.close()


class TenancyProbeTests(unittest.TestCase):
    def test_normalize_tenancy(self) -> None:
        self.assertEqual(_normalize_tenancy("MULTI_TENANT_abc123"), "MULTI_TENANT")
        self.assertEqual(_normalize_tenancy("multi_tenant"), "MULTI_TENANT")
        self.assertEqual(_normalize_tenancy("SINGLE_TENANT"), "SINGLE_TENANT")
        for bad in (None, "", "weird", 7):
            self.assertEqual(_normalize_tenancy(bad), "UNKNOWN")

    def test_probe_caches_first_success_and_stops_calling(self) -> None:
        calls: list[int] = []

        def fetch() -> str:
            calls.append(1)
            return "MULTI_TENANT_x"

        probe = _TenancyProbe(fetch, retry_secs=0.0)
        probe.get()
        self.assertTrue(_wait_for(lambda: probe.get() == "MULTI_TENANT"))
        n = len(calls)
        for _ in range(5):
            self.assertEqual(probe.get(), "MULTI_TENANT")
        self.assertEqual(len(calls), n)

    def test_probe_retry_is_throttled_and_survives_fetcher_exception(self) -> None:
        calls: list[int] = []

        def fetch() -> str:
            calls.append(1)
            raise RuntimeError("boom")

        probe = _TenancyProbe(fetch, retry_secs=3600.0)
        for _ in range(10):
            self.assertEqual(probe.get(), "UNKNOWN")
        self.assertTrue(_wait_for(lambda: len(calls) == 1))
        time.sleep(0.05)
        self.assertEqual(len(calls), 1, "retry_secs must throttle upstream lookups")

    def test_fetch_run_tenancy_without_env_is_unknown(self) -> None:
        with patch.dict("os.environ", {}, clear=True):
            self.assertEqual(_fetch_run_tenancy(), "UNKNOWN")

    def test_fetch_run_tenancy_reads_standby_deployment(self) -> None:
        class _Resp:
            def __init__(self, doc: dict) -> None:
                self._raw = json.dumps(doc).encode("utf-8")

            def read(self) -> bytes:
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *exc) -> bool:
                return False

        env = {"ACTOR_RUN_ID": "run123", "APIFY_TOKEN": "tok"}
        with patch.dict("os.environ", env, clear=True):
            with patch.object(
                main_mod.urllib.request, "urlopen", return_value=_Resp({"data": {"standby": {"deployment": "MULTI_TENANT_9"}}})
            ) as uo:
                self.assertEqual(_fetch_run_tenancy(), "MULTI_TENANT")
                req = uo.call_args.args[0]
                self.assertTrue(req.full_url.endswith("/v2/actor-runs/run123"))
            with patch.object(main_mod.urllib.request, "urlopen", return_value=_Resp({"data": {}})):
                self.assertEqual(_fetch_run_tenancy(), "UNKNOWN")
            with patch.object(main_mod.urllib.request, "urlopen", side_effect=OSError("down")):
                self.assertEqual(_fetch_run_tenancy(), "UNKNOWN")


class StandbyPolicyFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = json.loads((ROOT / ".actor" / "standby_policy.json").read_text(encoding="utf-8"))

    def test_policy_fields_match_publisher_contract(self) -> None:
        p = self.policy
        self.assertEqual(p["tenancy"], "MULTI_TENANT")
        actor_json = json.loads((ROOT / ".actor" / "actor.json").read_text(encoding="utf-8"))
        self.assertEqual(p["memoryMbytes"], actor_json["defaultRunOptions"]["memoryMbytes"])
        self.assertEqual(p["memoryMbytes"], 512)
        self.assertEqual(p["idleTimeoutSecs"], 30)
        self.assertLessEqual(p["desiredRequestsPerActorRun"], p["maxRequestsPerActorRun"])
        self.assertIs(p["disableStandbyFieldsOverride"], True)
        self.assertIs(p["shouldPassActorInput"], False)

    def test_policy_file_is_bundled_in_actor_source(self) -> None:
        from scripts.publish_apify_ppe import collect_actor_source_files

        names = {f["name"] for f in collect_actor_source_files(ROOT)}
        self.assertIn(".actor/standby_policy.json", names)

    def test_smoke_call_is_greenhouse_tool_that_returns_up_to_10_jobs(self) -> None:
        smoke = self.policy["smoke_call"]
        client = _mock_greenhouse_client("datadog", count=12)
        listed = handle_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}, client=client)
        assert listed is not None
        names = [t["name"] for t in listed["result"]["tools"]]
        self.assertIn(smoke["tool"], names)
        self.assertEqual(smoke["arguments"]["companies"], ["https://boards.greenhouse.io/datadog"])
        self.assertLessEqual(smoke["arguments"]["maxJobsPerCompany"], 10)

        resp = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": smoke["tool"], "arguments": smoke["arguments"]},
            },
            client=client,
        )
        assert resp is not None
        self.assertNotIn("error", resp)
        self.assertIs(resp["result"].get("isError"), False)
        payload = json.loads(resp["result"]["content"][0]["text"])
        jobs = payload["companies"][0]["jobs"]
        self.assertEqual(len(jobs), 10)
        self.assertEqual(payload["companies"][0]["ats_provider"], "greenhouse")


if __name__ == "__main__":
    unittest.main()
