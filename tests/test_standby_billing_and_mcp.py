#!/usr/bin/env python3
"""Tests for Standby charge-before-deliver billing, protocol negotiation, and stateless MCP enforcement."""

from __future__ import annotations

import asyncio
from decimal import Decimal
import json
from pathlib import Path
import sys
import threading
from typing import Any
import unittest
from unittest.mock import MagicMock, patch
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.adapters import CompanyExtractionResult  # noqa: E402
from src.http_client import ATSHttpClient, PerHostRateLimiter  # noqa: E402
from src.main import build_standby_http_server  # noqa: E402
from src.mcp_server import SUPPORTED_PROTOCOL_VERSIONS, handle_mcp_request  # noqa: E402
from src.standby_billing import BillingError, StandbyBilling  # noqa: E402
from tests.test_billing_and_diff import (  # noqa: E402
    _FakeChargeResult,
    _FakePricingInfo,
    _RealChargingActor,
    _sample_jobs,
)


class _StandbyActor:
    """Fake Actor with async charge() recording (event, count, request_id, idempotency_key)."""

    def __init__(
        self,
        *,
        is_ppe: bool = True,
        is_multi_tenant: bool = False,
        events: dict[str, Decimal] | None = None,
        charge_impl: Any = None,
    ) -> None:
        self.calls: list[tuple[str, int, str | None]] = []
        self.detailed_calls: list[tuple[str, int, str | None, str | None]] = []
        self._is_multi_tenant = is_multi_tenant
        self._pricing = _FakePricingInfo(
            "PAY_PER_EVENT" if is_ppe else "FREE",
            is_ppe,
            events
            if events is not None
            else {"job_extracted": Decimal("0.002"), "company_signal_synthesized": Decimal("0.01")},
        )
        self._charge_impl = charge_impl
        self.log = MagicMock()

    def get_charging_manager(self) -> Any:
        pricing = self._pricing
        is_mt = self._is_multi_tenant

        class _CM:
            is_multi_tenant = is_mt

            def get_pricing_info(self_inner) -> Any:  # noqa: N805
                return pricing

        return _CM()

    async def charge(
        self,
        event_name: str,
        *,
        count: int = 1,
        request_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> Any:
        self.calls.append((event_name, count, request_id))
        self.detailed_calls.append((event_name, count, request_id, idempotency_key))
        if self._charge_impl is not None:
            return self._charge_impl(event_name, count)
        return _FakeChargeResult(charged_count=count)


class _LegacyStandbyActor(_StandbyActor):
    """Fake Actor whose charge() does NOT accept idempotency_key (tests _supports_kwarg guard)."""

    async def charge(self, event_name: str, *, count: int = 1, request_id: str | None = None) -> Any:  # type: ignore[override]
        self.calls.append((event_name, count, request_id))
        self.detailed_calls.append((event_name, count, request_id, None))
        if self._charge_impl is not None:
            return self._charge_impl(event_name, count)
        return _FakeChargeResult(charged_count=count)


class _ServerHarness:
    def __init__(self, actor: Any) -> None:
        self.loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self._loop_thread.start()
        if hasattr(actor, "__aenter__"):
            asyncio.run_coroutine_threadsafe(actor.__aenter__(), self.loop).result(10)
        self.actor = actor
        self.server = build_standby_http_server(actor, host="127.0.0.1", port=0, loop=self.loop)
        self.port = self.server.server_address[1]
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def post_rpc(self, payload: dict[str, Any], *, request_id: str | None = None) -> dict[str, Any]:
        headers = {"Content-Type": "application/json"}
        if request_id is not None:
            headers["X-Actor-Request-ID"] = request_id
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/mcp",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def call_extract(
        self,
        *,
        request_id: str | None,
        include_signals: bool = False,
        max_jobs: int = 50,
        companies: list[str] | None = None,
        extra_args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {
            "companies": companies or ["acme"],
            "maxJobsPerCompany": max_jobs,
            "includeHiringSignals": include_signals,
        }
        if extra_args:
            args.update(extra_args)
        rpc = self.post_rpc(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "extract_ats_hiring_signals", "arguments": args},
            },
            request_id=request_id,
        )
        if "error" in rpc:
            return {"rpc_error": rpc["error"], "raw": json.dumps(rpc)}
        text = rpc["result"]["content"][0]["text"]
        return {"is_error": rpc["result"]["isError"], "payload": json.loads(text), "raw": text}

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=5)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._loop_thread.join(timeout=5)


def _fake_extract(job_ids: list[str] | None = None):
    ids = job_ids or ["1", "2", "3", "4", "5"]
    calls: list[int] = []

    def _fn(client: Any, raw_comp: str, **kwargs: Any) -> CompanyExtractionResult:
        calls.append(1)
        return _sample_jobs(raw_comp.strip().lower().split("/")[-1], ids, set(), False)

    _fn.calls = calls  # type: ignore[attr-defined]
    return _fn


class StandbyMcpProtocolAndStatelessTests(unittest.TestCase):
    def test_protocol_version_negotiation_and_ping(self) -> None:
        self.assertIn("2025-03-26", SUPPORTED_PROTOCOL_VERSIONS)
        self.assertIn("2024-11-05", SUPPORTED_PROTOCOL_VERSIONS)

        for ver, expected in (
            ("2025-03-26", "2025-03-26"),
            ("2024-11-05", "2024-11-05"),
            ("1999-01-01", "2024-11-05"),
            (None, "2024-11-05"),
        ):
            params = {"protocolVersion": ver} if ver is not None else {}
            resp = handle_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": params})
            assert resp is not None
            self.assertEqual(resp["result"]["protocolVersion"], expected)

        ping = handle_mcp_request({"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}})
        assert ping is not None
        self.assertEqual(ping["result"], {})

    def test_standby_tool_schema_and_call_reject_stateful_kv_args(self) -> None:
        listed = handle_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}})
        assert listed is not None
        extract_tool = next(t for t in listed["result"]["tools"] if t["name"] == "extract_ats_hiring_signals")
        props = extract_tool["inputSchema"]["properties"]
        for forbidden in ("onlyNewJobs", "monitorKey", "baselineOnly"):
            self.assertNotIn(forbidden, props)

        actor = _StandbyActor(is_multi_tenant=True)
        harness = _ServerHarness(actor)
        self.addCleanup(harness.close)
        fake = _fake_extract()
        with patch("src.mcp_server.extract_company_jobs", side_effect=fake):
            for bad_arg in (
                {"onlyNewJobs": True},
                {"onlyNewJobs": False},
                {"monitorKey": "tenant-a-monitor"},
                {"baselineOnly": True},
            ):
                out = harness.call_extract(request_id="req-kv", extra_args=bad_arg)
                self.assertIn("rpc_error", out, bad_arg)
                self.assertEqual(out["rpc_error"]["code"], -32602)
        self.assertEqual(fake.calls, [], "forbidden KV args must fail before upstream extraction")
        self.assertEqual(actor.calls, [], "forbidden KV args must never charge")


class StandbyBillingTests(unittest.TestCase):
    def _run(self, actor: Any, fake: Any, **call_kwargs: Any) -> tuple[dict[str, Any], _ServerHarness]:
        harness = _ServerHarness(actor)
        self.addCleanup(harness.close)
        with patch("src.mcp_server.extract_company_jobs", side_effect=fake):
            return harness.call_extract(**call_kwargs), harness

    def test_missing_request_id_is_refused_before_any_fetch_or_delivery(self) -> None:
        actor = _StandbyActor()
        fake = _fake_extract()
        out, _ = self._run(actor, fake, request_id=None)
        self.assertTrue(out["is_error"])
        self.assertEqual(out["payload"]["error"], "missing_request_id")
        self.assertEqual(actor.calls, [])
        self.assertEqual(fake.calls, [], "no upstream extraction may run without a chargeable request id")
        self.assertNotIn("job_uid", out["raw"])

    def test_jobs_and_signal_are_charged_with_request_id_then_delivered(self) -> None:
        actor = _StandbyActor()
        out, _ = self._run(actor, _fake_extract(["1", "2", "3"]), request_id="req-42", include_signals=True)
        self.assertFalse(out["is_error"])
        comp = out["payload"]["companies"][0]
        self.assertEqual(len(comp["jobs"]), 3)
        self.assertIn("hiring_signal", comp)
        self.assertEqual(
            actor.calls,
            [("job_extracted", 3, "req-42"), ("company_signal_synthesized", 1, "req-42")],
        )
        self.assertEqual(
            actor.detailed_calls,
            [
                ("job_extracted", 3, "req-42", "req-42:job_extracted:1"),
                ("company_signal_synthesized", 1, "req-42", "req-42:company_signal_synthesized:2"),
            ],
        )
        self.assertFalse(out["payload"]["billing"]["charge_limit_reached"])

    def test_idempotency_key_increments_across_companies_and_skips_legacy_charge(self) -> None:
        actor = _StandbyActor()
        out, _ = self._run(
            actor,
            _fake_extract(["1", "2"]),
            request_id="req-multi",
            include_signals=True,
            companies=["acme", "beta"],
        )
        self.assertFalse(out["is_error"])
        self.assertEqual(
            actor.detailed_calls,
            [
                ("job_extracted", 2, "req-multi", "req-multi:job_extracted:1"),
                ("company_signal_synthesized", 1, "req-multi", "req-multi:company_signal_synthesized:2"),
                ("job_extracted", 2, "req-multi", "req-multi:job_extracted:3"),
                ("company_signal_synthesized", 1, "req-multi", "req-multi:company_signal_synthesized:4"),
            ],
        )

        legacy = _LegacyStandbyActor()
        out_leg, _ = self._run(legacy, _fake_extract(["1", "2"]), request_id="req-leg", include_signals=False)
        self.assertFalse(out_leg["is_error"])
        self.assertEqual(legacy.detailed_calls, [("job_extracted", 2, "req-leg", None)])

    def test_lock_is_not_held_across_actor_charge_network_call(self) -> None:
        actor = _StandbyActor(is_multi_tenant=True)
        harness = _ServerHarness(actor)
        self.addCleanup(harness.close)

        billing_obj = StandbyBilling(
            actor,
            harness.loop,
            required=True,
            configured_events={"job_extracted", "company_signal_synthesized"},
            event_prices={"job_extracted": Decimal("0.002"), "company_signal_synthesized": Decimal("0.01")},
            max_total_charge_usd=None,
        )

        lock_free_observations: list[bool] = []
        in_flight: list[str] = []
        both_entered = asyncio.Event()

        async def overlapping_charge(
            event_name: str,
            *,
            count: int = 1,
            request_id: str | None = None,
            idempotency_key: str | None = None,
        ) -> Any:
            acquired = billing_obj._lock.acquire(blocking=False)
            if acquired:
                billing_obj._lock.release()
            lock_free_observations.append(acquired)
            in_flight.append(str(request_id))
            if len(in_flight) >= 2:
                both_entered.set()
            await asyncio.wait_for(both_entered.wait(), timeout=3.0)
            return _FakeChargeResult(charged_count=count)

        actor.charge = overlapping_charge  # type: ignore[method-assign]

        results: list[int] = []
        errors: list[BaseException] = []

        def worker(req_id: str) -> None:
            try:
                results.append(billing_obj.charge("job_extracted", 5, req_id))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        t1 = threading.Thread(target=worker, args=("req-c1",))
        t2 = threading.Thread(target=worker, args=("req-c2",))
        t1.start()
        t2.start()
        t1.join(timeout=5.0)
        t2.join(timeout=5.0)

        self.assertEqual(errors, [])
        self.assertEqual(results, [5, 5])
        self.assertEqual(lock_free_observations, [True, True])
        self.assertEqual(len(in_flight), 2)

    def test_single_tenant_reserved_budget_and_refund_on_partial_or_error(self) -> None:
        loop = asyncio.new_event_loop()
        lt = threading.Thread(target=loop.run_forever, daemon=True)
        lt.start()
        self.addCleanup(lambda: (loop.call_soon_threadsafe(loop.stop), lt.join(timeout=5)))

        entered = threading.Event()
        release = threading.Event()
        outcomes: list[Any] = [
            _FakeChargeResult(charged_count=1),  # reserves 4 ($0.008), confirms 1 ($0.002) -> refunds 3!
            _FakeChargeResult(charged_count=1),
            RuntimeError("transient error"),  # refunds full reservation
            _FakeChargeResult(charged_count=4),
        ]

        def charge_impl(event: str, count: int) -> Any:
            if not entered.is_set():
                entered.set()
                release.wait(timeout=3.0)
            nxt = outcomes.pop(0)
            if isinstance(nxt, Exception):
                raise nxt
            return nxt

        actor = _StandbyActor(charge_impl=charge_impl)
        billing = StandbyBilling(
            actor,
            loop,
            required=True,
            configured_events={"job_extracted", "company_signal_synthesized"},
            event_prices={"job_extracted": Decimal("0.002"), "company_signal_synthesized": Decimal("0.01")},
            max_total_charge_usd=Decimal("0.010"),  # max 5 jobs total
        )

        res1: list[int] = []
        t1 = threading.Thread(target=lambda: res1.append(billing.charge("job_extracted", 4, "req-1")))
        t1.start()
        self.assertTrue(entered.wait(timeout=2.0))
        # While t1 has 4 reserved ($0.008), t2 asking for 4 can only reserve 1 ($0.002)!
        res2 = billing.charge("job_extracted", 4, "req-2")
        self.assertEqual(res2, 1)
        release.set()
        t1.join(timeout=3.0)
        self.assertEqual(res1, [1])

        # t1 confirmed 1 and t2 confirmed 1 (spent=$0.004), $0.006 (3 jobs) remains;
        # failed call refunds all reserved -> final call can still charge up to 3.
        with self.assertRaises(BillingError):
            billing.charge("job_extracted", 2, "req-3")
        self.assertEqual(billing.charge("job_extracted", 5, "req-4"), 3)

    def test_multi_tenant_isolates_budget_across_request_ids_and_fails_closed(self) -> None:
        actor = _StandbyActor(is_multi_tenant=True)
        with patch.dict("os.environ", {"ACTOR_MAX_TOTAL_CHARGE_USD": "0.002"}):
            harness = _ServerHarness(actor)
            self.addCleanup(harness.close)
            with patch("src.mcp_server.extract_company_jobs", side_effect=_fake_extract(["1", "2", "3"])):
                out_a = harness.call_extract(request_id="tenant-a")
                out_b = harness.call_extract(request_id="tenant-b")
                out_missing = harness.call_extract(request_id=None)

        self.assertFalse(out_a["is_error"])
        self.assertFalse(out_b["is_error"])
        self.assertEqual(len(out_a["payload"]["companies"][0]["jobs"]), 3)
        self.assertEqual(len(out_b["payload"]["companies"][0]["jobs"]), 3)
        self.assertTrue(out_missing["is_error"])
        self.assertEqual(out_missing["payload"]["error"], "missing_request_id")

        mt_none_actor = _StandbyActor(is_multi_tenant=True, charge_impl=lambda e, c: None)
        mt_billing = StandbyBilling(
            mt_none_actor,
            harness.loop,
            required=True,
            configured_events={"job_extracted", "company_signal_synthesized"},
            event_prices={"job_extracted": Decimal("0.002"), "company_signal_synthesized": Decimal("0.01")},
            max_total_charge_usd=Decimal("0.002"),
        )
        with self.assertRaises(BillingError) as ctx_id:
            mt_billing.charge("job_extracted", 1, "")
        self.assertEqual(ctx_id.exception.code, "missing_request_id")

        with self.assertRaises(BillingError) as ctx_none:
            mt_billing.charge("job_extracted", 1, "tenant-c")
        self.assertEqual(ctx_none.exception.code, "billing_failed")

        with self.assertRaises(BillingError) as ctx_apify:
            mt_billing.charge("apify-actor-start", 1, "tenant-c")
        self.assertEqual(ctx_apify.exception.code, "forbidden_event")
        self.assertEqual([c for c in mt_none_actor.calls if c[0].startswith("apify-")], [])

    def test_partial_charge_truncates_delivery_and_withholds_signal(self) -> None:
        def impl(event: str, count: int) -> Any:
            return _FakeChargeResult(charged_count=min(count, 2), event_charge_limit_reached=True)

        actor = _StandbyActor(charge_impl=impl)
        out, _ = self._run(actor, _fake_extract(["1", "2", "3", "4", "5"]), request_id="req-1", include_signals=True)
        comp = out["payload"]["companies"][0]
        self.assertEqual(len(comp["jobs"]), 2)
        self.assertTrue(comp["charge_limit_reached"])
        self.assertEqual(comp["hiring_signal_status"], "charge_limit_reached")
        self.assertNotIn("hiring_signal", comp)
        self.assertTrue(out["payload"]["billing"]["charge_limit_reached"])
        self.assertEqual([c[0] for c in actor.calls], ["job_extracted"])

    def test_max_total_charge_budget_is_enforced_with_real_charging_manager(self) -> None:
        actor = _RealChargingActor(
            {},
            max_total_charge_usd=Decimal("0.006"),
            events={"job_extracted": 0.002, "company_signal_synthesized": 0.01},
        )

        async def _charge(event_name: str, count: int = 1, request_id: str | None = None) -> Any:
            actor.charges.append((event_name, count))
            return await actor.manager.charge(event_name, count=count, request_id=request_id)

        actor.charge = _charge  # type: ignore[method-assign]
        out, _ = self._run(actor, _fake_extract(["1", "2", "3", "4", "5"]), request_id="req-9", include_signals=True)
        comp = out["payload"]["companies"][0]
        self.assertEqual(len(comp["jobs"]), 3)
        self.assertEqual(actor.charges, [("job_extracted", 3)])
        self.assertEqual(comp["hiring_signal_status"], "charge_limit_reached")

    def test_exhausted_budget_delivers_nothing_and_never_calls_charge(self) -> None:
        actor = _RealChargingActor(
            {},
            max_total_charge_usd=Decimal("0.001"),
            events={"job_extracted": 0.002, "company_signal_synthesized": 0.01},
        )
        out, _ = self._run(actor, _fake_extract(["1", "2"]), request_id="req-0")
        self.assertEqual(out["payload"]["companies"][0]["jobs"], [])
        self.assertEqual(actor.charges, [])

    def test_charge_exception_is_surfaced_and_no_data_is_delivered(self) -> None:
        def boom(event: str, count: int) -> Any:
            raise RuntimeError("Apify API unreachable")

        actor = _StandbyActor(charge_impl=boom)
        out, _ = self._run(actor, _fake_extract(), request_id="req-err", include_signals=True)
        self.assertTrue(out["is_error"])
        self.assertEqual(out["payload"]["error"], "billing_error")
        comp = out["payload"]["companies"][0]
        self.assertEqual(comp["status"], "billing_error")
        self.assertEqual(comp["error"], "billing_failed")
        self.assertEqual(comp["jobs"], [])
        self.assertNotIn("job_uid", out["raw"])

    def test_unreadable_charge_result_fails_closed(self) -> None:
        actor = _StandbyActor(charge_impl=lambda event, count: None)
        out, _ = self._run(actor, _fake_extract(), request_id="req-none")
        self.assertEqual(out["payload"]["companies"][0]["jobs"], [])

    def test_signal_charge_failure_withholds_signal_but_keeps_paid_jobs(self) -> None:
        def impl(event: str, count: int) -> Any:
            if event == "company_signal_synthesized":
                raise RuntimeError("signal charge failed")
            return _FakeChargeResult(charged_count=count)

        actor = _StandbyActor(charge_impl=impl)
        out, _ = self._run(actor, _fake_extract(["1", "2", "3"]), request_id="req-r", include_signals=True)
        comp = out["payload"]["companies"][0]
        self.assertEqual(len(comp["jobs"]), 3)
        self.assertEqual(comp["hiring_signal_status"], "billing_error")
        self.assertNotIn("hiring_signal", comp)
        self.assertTrue(out["is_error"])

    def test_non_ppe_run_is_free_and_needs_no_request_id(self) -> None:
        actor = _StandbyActor(is_ppe=False)
        out, _ = self._run(actor, _fake_extract(["1", "2"]), request_id=None)
        self.assertFalse(out["is_error"])
        self.assertEqual(len(out["payload"]["companies"][0]["jobs"]), 2)
        self.assertEqual(actor.calls, [])

    def test_discover_tool_stays_free_and_needs_no_request_id(self) -> None:
        actor = _StandbyActor(is_multi_tenant=True)
        harness = _ServerHarness(actor)
        self.addCleanup(harness.close)
        with patch("src.mcp_server.discover_ats_board", return_value=(MagicMock(kind="slug"), None)):
            resp = harness.post_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "discover_company_ats", "arguments": {"company": "unknown-co"}},
                }
            )
        self.assertEqual(resp["id"], 5)
        self.assertFalse(resp["result"]["isError"])
        self.assertEqual(actor.calls, [])

    def test_alias_dedupe_in_single_standby_call_charges_once(self) -> None:
        actor = _StandbyActor(is_multi_tenant=True)
        harness = _ServerHarness(actor)
        self.addCleanup(harness.close)

        def same_board(_client: Any, raw_comp: str, **_kwargs: Any) -> CompanyExtractionResult:
            res = _sample_jobs("linear", ["1", "2"], set(), False)
            res.input_raw = raw_comp
            return res

        with patch("src.mcp_server.extract_company_jobs", side_effect=same_board):
            out = harness.call_extract(
                request_id="req-alias",
                companies=["linear", "linear.app"],
                include_signals=True,
            )
        self.assertFalse(out["is_error"])
        self.assertEqual(len(out["payload"]["companies"]), 1)
        self.assertEqual(
            actor.calls,
            [("job_extracted", 2, "req-alias"), ("company_signal_synthesized", 1, "req-alias")],
        )


if __name__ == "__main__":
    unittest.main()
