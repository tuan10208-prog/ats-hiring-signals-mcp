#!/usr/bin/env python3
"""Unit tests for Pay-Per-Event billing honesty, onlyNewJobs named KV diffing, and signal synthesis guards."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from decimal import Decimal
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from apify import Configuration  # noqa: E402
from apify._charging import ChargingManagerImplementation  # noqa: E402
from src.adapters import CompanyExtractionResult  # noqa: E402
from src.http_client import ATSHttpClient, PerHostRateLimiter  # noqa: E402
from src.main import (  # noqa: E402
    SNAPSHOT_KV_STORE_NAME,
    _canonical_snapshot_key,
    _company_snapshot_key,
    run_apify_actor,
)
from src.signals import synthesize_company_signal  # noqa: E402


@dataclass(frozen=True)
class _FakeChargeResult:
    charged_count: int
    event_charge_limit_reached: bool = False


@dataclass
class _FakePricingInfo:
    pricing_model: str | None
    is_pay_per_event: bool
    per_event_prices: dict[str, Decimal]


class _FakeChargingManager:
    def __init__(self, pricing_info: _FakePricingInfo) -> None:
        self._pricing_info = pricing_info

    def get_pricing_info(self) -> _FakePricingInfo:
        return self._pricing_info


class _FakeKVS:
    def __init__(self) -> None:
        self.store: dict[str, object] = {}

    async def get_value(self, key: str) -> object | None:
        return self.store.get(key)

    async def set_value(self, key: str, value: object, content_type: str | None = None) -> None:
        self.store[key] = value


class _FakeActor:
    def __init__(
        self,
        actor_input: dict[str, object],
        *,
        pricing_info: _FakePricingInfo | None = None,
        shared_stores: dict[str, _FakeKVS] | None = None,
    ) -> None:
        self._input = actor_input
        self._pricing_info = pricing_info
        self.stores = shared_stores if shared_stores is not None else {}
        self.charges: list[tuple[str, int]] = []
        self.pushed: list[dict[str, object]] = []
        self.timeline: list[tuple[str, str]] = []
        self.log = MagicMock()

    async def __aenter__(self) -> _FakeActor:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None

    async def get_input(self) -> dict[str, object]:
        return self._input

    async def open_key_value_store(self, name: str = "default") -> _FakeKVS:
        if name not in self.stores:
            self.stores[name] = _FakeKVS()
        return self.stores[name]

    def get_charging_manager(self) -> _FakeChargingManager:
        if self._pricing_info is None:
            raise RuntimeError("No pricing configured")
        return _FakeChargingManager(self._pricing_info)

    async def charge(self, event_name: str, count: int = 1) -> object:
        self.charges.append((event_name, count))
        self.timeline.append(("charge", event_name))
        return _FakeChargeResult(charged_count=count, event_charge_limit_reached=False)

    async def push_data(self, item: dict[str, object]) -> None:
        self.pushed.append(item)
        self.timeline.append(("push_data", str(item.get("record_type", ""))))


class _RealChargingActor(_FakeActor):
    def __init__(
        self,
        actor_input: dict[str, object],
        *,
        max_total_charge_usd: Decimal,
        events: dict[str, float],
        shared_stores: dict[str, _FakeKVS] | None = None,
    ) -> None:
        super().__init__(actor_input, shared_stores=shared_stores)
        pricing = {
            "pricingModel": "PAY_PER_EVENT",
            "apifyMarginPercentage": 0.2,
            "createdAt": "2026-01-01T00:00:00Z",
            "startedAt": "2026-01-01T00:00:00Z",
            "pricingPerEvent": {
                "actorChargeEvents": {
                    name: {"eventTitle": name, "eventDescription": name, "eventPriceUsd": price}
                    for name, price in events.items()
                }
            },
        }
        config = Configuration(actor_pricing_info=pricing, max_total_charge_usd=max_total_charge_usd)
        config.charged_event_counts = {}
        self.manager = ChargingManagerImplementation(config, MagicMock())

    async def __aenter__(self) -> _RealChargingActor:
        await self.manager.__aenter__()
        return self

    def get_charging_manager(self) -> ChargingManagerImplementation:
        return self.manager

    async def charge(self, event_name: str, count: int = 1) -> object:
        self.charges.append((event_name, count))
        self.timeline.append(("charge", event_name))
        return await self.manager.charge(event_name, count=count)


def _sample_jobs(slug: str, ids: list[str], seen_ids: set[str], only_new: bool) -> CompanyExtractionResult:
    all_uids = [f"greenhouse:{slug}:{jid}" for jid in ids]
    out_jobs = []
    for jid, uid in zip(ids, all_uids):
        is_new = uid not in seen_ids
        if only_new and not is_new:
            continue
        out_jobs.append(
            {
                "record_type": "job",
                "job_uid": uid,
                "id": jid,
                "ats_provider": "greenhouse",
                "board_slug": slug,
                "company": slug.capitalize(),
                "title": f"Senior Python Engineer {jid}",
                "department": "Engineering",
                "team": "Core",
                "location": "Remote",
                "workplace_type": "remote",
                "employment_type": "Full-time",
                "seniority": "senior",
                "published_at": "2026-12-10T00:00:00Z",
                "updated_at": "2026-12-10T00:00:00Z",
                "tech_stack": ["Python", "Kubernetes"],
                "compensation": {},
                "source_url": f"https://boards.greenhouse.io/{slug}/jobs/{jid}",
                "apply_url": f"https://boards.greenhouse.io/{slug}/jobs/{jid}",
                "description_text": "Python and Kubernetes",
                "is_new": is_new,
            }
        )
    return CompanyExtractionResult(
        input_raw=slug,
        status="extracted" if out_jobs else "no_matching_jobs",
        ats_provider="greenhouse",
        board_slug=slug,
        board_name=slug.capitalize(),
        board_url=f"https://boards.greenhouse.io/{slug}",
        total_open_roles=len(all_uids),
        matched_jobs_total=len(out_jobs),
        jobs=out_jobs,
        all_board_job_ids=all_uids,
        board_department_counts={"Engineering": len(all_uids)},
        board_workplace_counts={"remote": len(all_uids)},
    )


class BillingAndDiffTests(unittest.TestCase):
    def test_charge_before_push_and_real_budget_limit_stops_cleanly(self) -> None:
        # Budget $0.03 with job_extracted=$0.01 and company_signal_synthesized=$0.01:
        # Allows 3 jobs (charged $0.03) and then stops cleanly before 4th job AND before unbilled signal!
        actor = _RealChargingActor(
            {"companies": ["acme", "beta"], "includeHiringSignals": True},
            max_total_charge_usd=Decimal("0.03"),
            events={"job_extracted": 0.01, "company_signal_synthesized": 0.01},
        )

        def fake_extract(client, raw_comp, **kwargs):
            return _sample_jobs(raw_comp, ["1", "2", "3", "4"], set(), False)

        asyncio.run(run_apify_actor(actor=actor, extract_fn=fake_extract))

        pushed_jobs = [x for x in actor.pushed if x.get("record_type") == "job"]
        pushed_sigs = [x for x in actor.pushed if x.get("record_type") == "company_signal"]
        self.assertEqual(len(pushed_jobs), 3)
        self.assertEqual(len(pushed_sigs), 0)
        # Timeline must strictly pair charge -> push_data and stop cleanly once limit_reached=True!
        self.assertEqual(
            actor.timeline,
            [
                ("charge", "job_extracted"),
                ("push_data", "job"),
                ("charge", "job_extracted"),
                ("push_data", "job"),
                ("charge", "job_extracted"),
                ("push_data", "job"),
            ],
        )

        # Also test explicit charged_count=0 guard when charge() declines mid-stream without prior warning.
        actor_zero = _FakeActor(
            {"companies": ["acme"], "includeHiringSignals": True},
            pricing_info=_FakePricingInfo("PAY_PER_EVENT", True, {"job_extracted": Decimal("0.01")}),
        )
        call_n = [0]

        async def decline_on_third(event_name: str, count: int = 1):
            actor_zero.charges.append((event_name, count))
            actor_zero.timeline.append(("charge", event_name))
            call_n[0] += 1
            if call_n[0] >= 3:
                return _FakeChargeResult(charged_count=0, event_charge_limit_reached=True)
            return _FakeChargeResult(charged_count=1, event_charge_limit_reached=False)

        actor_zero.charge = decline_on_third  # type: ignore[method-assign]
        asyncio.run(run_apify_actor(actor=actor_zero, extract_fn=fake_extract))
        self.assertEqual(len([x for x in actor_zero.pushed if x.get("record_type") == "job"]), 2)
        self.assertEqual(
            actor_zero.timeline,
            [
                ("charge", "job_extracted"),
                ("push_data", "job"),
                ("charge", "job_extracted"),
                ("push_data", "job"),
                ("charge", "job_extracted"),
            ],
        )

        # Verify partial KV snapshot ONLY marks the 3 pushed jobs as seen, not job "4"!
        snap_store = actor.stores[SNAPSHOT_KV_STORE_NAME].store
        snap = list(snap_store.values())[0]
        assert isinstance(snap, dict)
        self.assertEqual(snap["seen_job_ids"], ["greenhouse:acme:1", "greenhouse:acme:2", "greenhouse:acme:3"])

    def test_only_new_jobs_diff_via_named_kv_store_and_signal_gate(self) -> None:
        stores: dict[str, _FakeKVS] = {}
        pricing = _FakePricingInfo("PAY_PER_EVENT", True, {"job_extracted": Decimal("0.01"), "company_signal_synthesized": Decimal("0.01")})

        # Run 1: 2 jobs -> 2 job_extracted + 1 company_signal_synthesized
        actor1 = _FakeActor({"companies": ["acme"], "onlyNewJobs": True, "includeHiringSignals": True}, pricing_info=pricing, shared_stores=stores)
        asyncio.run(run_apify_actor(actor=actor1, extract_fn=lambda c, rc, **kw: _sample_jobs(rc, ["1", "2"], kw["seen_job_ids"], kw["only_new_jobs"])))
        self.assertEqual(actor1.charges, [("job_extracted", 1), ("job_extracted", 1), ("company_signal_synthesized", 1)])
        self.assertEqual(len(actor1.pushed), 3)

        # Run 2: same 2 jobs -> 0 new jobs -> ZERO charges, ZERO pushes!
        actor2 = _FakeActor({"companies": ["acme"], "onlyNewJobs": True, "includeHiringSignals": True}, pricing_info=pricing, shared_stores=stores)
        asyncio.run(run_apify_actor(actor=actor2, extract_fn=lambda c, rc, **kw: _sample_jobs(rc, ["1", "2"], kw["seen_job_ids"], kw["only_new_jobs"])))
        self.assertEqual(actor2.charges, [])
        self.assertEqual(actor2.pushed, [])

        # Run 3: 1 brand-new job ("3") added -> 1 job_extracted + 1 company_signal_synthesized
        actor3 = _FakeActor({"companies": ["acme"], "onlyNewJobs": True, "includeHiringSignals": True}, pricing_info=pricing, shared_stores=stores)
        asyncio.run(run_apify_actor(actor=actor3, extract_fn=lambda c, rc, **kw: _sample_jobs(rc, ["1", "2", "3"], kw["seen_job_ids"], kw["only_new_jobs"])))
        self.assertEqual(actor3.charges, [("job_extracted", 1), ("company_signal_synthesized", 1)])
        self.assertEqual([x["id"] for x in actor3.pushed if x["record_type"] == "job"], ["3"])

        # Default KV artifacts persisted cleanly
        default_store = stores["default"].store
        self.assertIn("COMPANY_SIGNALS.json", default_store)
        self.assertIn("HIRING_SIGNALS_REPORT.md", default_store)
        parsed_kv = json.loads(str(default_store["COMPANY_SIGNALS.json"]))
        self.assertEqual(parsed_kv["companies_count"], 1)

    def test_include_hiring_signals_false_skips_signal_charge(self) -> None:
        pricing = _FakePricingInfo("PAY_PER_EVENT", True, {"job_extracted": Decimal("0.01"), "company_signal_synthesized": Decimal("0.01")})
        actor = _FakeActor({"companies": ["acme"], "includeHiringSignals": False}, pricing_info=pricing)
        asyncio.run(run_apify_actor(actor=actor, extract_fn=lambda c, rc, **kw: _sample_jobs(rc, ["1", "2"], set(), False)))
        self.assertEqual(actor.charges, [("job_extracted", 1), ("job_extracted", 1)])
        self.assertTrue(all(item["record_type"] == "job" for item in actor.pushed))

        # Empty extraction returns None signal
        empty_res = CompanyExtractionResult(input_raw="acme", status="no_matching_jobs", jobs=[])
        self.assertIsNone(synthesize_company_signal(empty_res))

    def test_final_ppe_rates_and_synthetic_start_never_manually_charged(self) -> None:
        actor = _RealChargingActor(
            {"companies": ["acme"], "includeHiringSignals": True},
            max_total_charge_usd=Decimal("0.05"),
            events={
                "apify-actor-start": 0.00005,
                "job_extracted": 0.002,
                "company_signal_synthesized": 0.01,
            },
        )
        asyncio.run(
            run_apify_actor(
                actor=actor,
                extract_fn=lambda c, rc, **kw: _sample_jobs(rc, ["1", "2", "3"], set(), False),
            )
        )
        self.assertEqual(
            actor.charges,
            [
                ("job_extracted", 1),
                ("job_extracted", 1),
                ("job_extracted", 1),
                ("company_signal_synthesized", 1),
            ],
        )
        self.assertNotIn("apify-actor-start", [ev for ev, _ in actor.charges])

    @staticmethod
    def _mock_ashby_linear_client(job_ids: list[str]) -> ATSHttpClient:
        jobs_payload = [
            {
                "id": jid,
                "title": f"Product Engineer {jid}",
                "department": "Engineering",
                "team": "Core",
                "employmentType": "FullTime",
                "location": "Remote",
                "isListed": True,
                "isRemote": True,
                "workplaceType": "Remote",
                "publishedAt": "2026-12-09T00:00:00Z",
                "jobUrl": f"https://jobs.ashbyhq.com/linear/{jid}",
                "applyUrl": f"https://jobs.ashbyhq.com/linear/{jid}/apply",
                "descriptionPlain": "TypeScript, React, GraphQL",
            }
            for jid in job_ids
        ]
        ashby_url = "https://api.ashbyhq.com/posting-api/job-board/linear?includeCompensation=true"

        def transport(url: str, headers: dict[str, str], timeout: float):
            if url != ashby_url:
                return 404, {}, lambda n: b"", lambda: None
            body = json.dumps({"jobs": jobs_payload}).encode("utf-8")
            pos = [0]

            def read_fn(n: int) -> bytes:
                out = body[pos[0] : pos[0] + n]
                pos[0] += len(out)
                return out

            return 200, {"content-type": "application/json"}, read_fn, lambda: None

        return ATSHttpClient(rate_limiter=PerHostRateLimiter(max_rps=1000.0), transport=transport)

    def test_alias_dedupe_charges_once_per_unique_job_uid_paid_and_free(self) -> None:
        aliases = ["linear", "linear.app", "https://jobs.ashbyhq.com/linear"]
        client = self._mock_ashby_linear_client(["j1", "j2", "j3"])

        # Paid sequential branch
        actor_paid = _RealChargingActor(
            {"companies": aliases, "includeHiringSignals": True},
            max_total_charge_usd=Decimal("0.50"),
            events={"job_extracted": 0.002, "company_signal_synthesized": 0.01},
        )
        asyncio.run(run_apify_actor(actor=actor_paid, client=client))

        pushed_jobs = [x for x in actor_paid.pushed if x.get("record_type") == "job"]
        pushed_sigs = [x for x in actor_paid.pushed if x.get("record_type") == "company_signal"]
        unique_uids = {str(j["job_uid"]) for j in pushed_jobs}
        self.assertEqual(len(unique_uids), 3)
        self.assertEqual(len(pushed_jobs), 3)
        self.assertEqual(len(pushed_sigs), 1)
        self.assertEqual(sum(1 for ev, _ in actor_paid.charges if ev == "job_extracted"), len(unique_uids))
        self.assertEqual(sum(1 for ev, _ in actor_paid.charges if ev == "company_signal_synthesized"), 1)

        snap_store = actor_paid.stores[SNAPSHOT_KV_STORE_NAME].store
        leg_key = _company_snapshot_key("default-hiring-monitor", "linear")
        can_key = _canonical_snapshot_key("default-hiring-monitor", "ashby", "linear")
        self.assertIn(leg_key, snap_store)
        self.assertIn(can_key, snap_store)
        self.assertEqual(len(snap_store[can_key]["seen_job_ids"]), 3)  # type: ignore[index]

        # Free parallel branch must also dedupe boards & job_uids
        actor_free = _FakeActor(
            {"companies": aliases, "includeHiringSignals": True},
            pricing_info=_FakePricingInfo("FREE", False, {}),
        )
        asyncio.run(run_apify_actor(actor=actor_free, client=client))
        self.assertEqual(actor_free.charges, [])
        self.assertEqual(len([x for x in actor_free.pushed if x.get("record_type") == "job"]), 3)
        self.assertEqual(len([x for x in actor_free.pushed if x.get("record_type") == "company_signal"]), 1)

        # Duplicate job_uid across distinct board slugs must still be suppressed before charge
        actor_dup_uid = _RealChargingActor(
            {"companies": ["acme", "beta"], "includeHiringSignals": True},
            max_total_charge_usd=Decimal("0.50"),
            events={"job_extracted": 0.002, "company_signal_synthesized": 0.01},
        )

        def dup_uid_extract(_client, raw_comp, **_kwargs):
            res = _sample_jobs("acme", ["1", "2"], set(), False)
            res.input_raw = raw_comp
            res.board_slug = raw_comp
            return res

        asyncio.run(run_apify_actor(actor=actor_dup_uid, extract_fn=dup_uid_extract))
        self.assertEqual(sum(1 for ev, _ in actor_dup_uid.charges if ev == "job_extracted"), 2)
        self.assertEqual(sum(1 for ev, _ in actor_dup_uid.charges if ev == "company_signal_synthesized"), 1)

        # Case-insensitive (ats_provider.lower(), board_slug.lower()) dedupe across aliases
        actor_case = _RealChargingActor(
            {"companies": ["MegaCorp", "megacorp.com"], "includeHiringSignals": False},
            max_total_charge_usd=Decimal("0.50"),
            events={"job_extracted": 0.002, "company_signal_synthesized": 0.01},
        )

        def case_extract(_client, raw_comp, **_kwargs):
            slug = "MegaCorp" if raw_comp == "MegaCorp" else "megacorp"
            return CompanyExtractionResult(
                input_raw=raw_comp,
                status="extracted",
                ats_provider="SmartRecruiters" if raw_comp == "MegaCorp" else "smartrecruiters",
                board_slug=slug,
                board_name="MegaCorp",
                jobs=[{"record_type": "job", "job_uid": f"smartrecruiters:{slug}:1", "id": "1", "title": "SWE"}],
                all_board_job_ids=[f"smartrecruiters:{slug}:1"],
            )

        asyncio.run(run_apify_actor(actor=actor_case, extract_fn=case_extract))
        self.assertEqual(actor_case.charges, [("job_extracted", 1)])
        self.assertEqual(len(actor_case.pushed), 1)

    def test_two_runs_switching_aliases_no_duplicate_charges_and_kv_merge(self) -> None:
        stores: dict[str, _FakeKVS] = {}
        pricing = _FakePricingInfo(
            "PAY_PER_EVENT",
            True,
            {"job_extracted": Decimal("0.002"), "company_signal_synthesized": Decimal("0.01")},
        )

        # Run 1: slug 'linear' extracts 3 jobs
        client_r1 = self._mock_ashby_linear_client(["j1", "j2", "j3"])
        actor1 = _FakeActor(
            {"companies": ["linear"], "onlyNewJobs": True, "includeHiringSignals": True},
            pricing_info=pricing,
            shared_stores=stores,
        )
        asyncio.run(run_apify_actor(actor=actor1, client=client_r1))
        self.assertEqual(
            actor1.charges,
            [("job_extracted", 1), ("job_extracted", 1), ("job_extracted", 1), ("company_signal_synthesized", 1)],
        )

        # Run 2: switch to domain + Tier-0 URL aliases -> ZERO duplicate charges or pushes
        actor2 = _FakeActor(
            {
                "companies": ["https://jobs.ashbyhq.com/linear", "linear.app"],
                "onlyNewJobs": True,
                "includeHiringSignals": True,
            },
            pricing_info=pricing,
            shared_stores=stores,
        )
        asyncio.run(run_apify_actor(actor=actor2, client=client_r1))
        self.assertEqual(actor2.charges, [])
        self.assertEqual(actor2.pushed, [])

        # Run 3: 1 brand-new job j4 appears under alias 'linear.app' -> charges only 1 job + 1 signal
        client_r3 = self._mock_ashby_linear_client(["j1", "j2", "j3", "j4"])
        actor3 = _FakeActor(
            {"companies": ["linear.app"], "onlyNewJobs": True, "includeHiringSignals": True},
            pricing_info=pricing,
            shared_stores=stores,
        )
        asyncio.run(run_apify_actor(actor=actor3, client=client_r3))
        self.assertEqual(actor3.charges, [("job_extracted", 1), ("company_signal_synthesized", 1)])
        self.assertEqual([x["id"] for x in actor3.pushed if x["record_type"] == "job"], ["j4"])

        # Run 4: completely different legacy stem resolving to the same canonical (greenhouse, acme) board
        stores_canon: dict[str, _FakeKVS] = {}
        actor_a = _FakeActor(
            {"companies": ["acme"], "onlyNewJobs": True, "includeHiringSignals": True},
            pricing_info=pricing,
            shared_stores=stores_canon,
        )
        asyncio.run(
            run_apify_actor(
                actor=actor_a,
                extract_fn=lambda c, rc, **kw: _sample_jobs("acme", ["1", "2"], kw["seen_job_ids"], kw["only_new_jobs"]),
            )
        )
        self.assertEqual(len(actor_a.charges), 3)

        # Alias 'acme-careers.com' has a different legacy key ('...__acmecareers'), so pre-extract only sees empty legacy;
        # post-extract must merge canonical '...__greenhouse__acme' before charging!
        actor_b = _FakeActor(
            {"companies": ["acme-careers.com"], "onlyNewJobs": True, "includeHiringSignals": True},
            pricing_info=pricing,
            shared_stores=stores_canon,
        )
        asyncio.run(
            run_apify_actor(
                actor=actor_b,
                extract_fn=lambda c, rc, **kw: _sample_jobs("acme", ["1", "2"], kw["seen_job_ids"], kw["only_new_jobs"]),
            )
        )
        self.assertEqual(actor_b.charges, [])
        self.assertEqual(actor_b.pushed, [])
        diff_legacy_key = _company_snapshot_key("default-hiring-monitor", "acme-careers.com")
        self.assertIn(diff_legacy_key, stores_canon[SNAPSHOT_KV_STORE_NAME].store)
        self.assertEqual(
            stores_canon[SNAPSHOT_KV_STORE_NAME].store[diff_legacy_key]["seen_job_ids"],  # type: ignore[index]
            ["greenhouse:acme:1", "greenhouse:acme:2"],
        )

    def test_workday_baseline_only_new_and_alias_dedupe(self) -> None:
        stores: dict[str, _FakeKVS] = {}
        pricing = _FakePricingInfo(
            "PAY_PER_EVENT",
            True,
            {"job_extracted": Decimal("0.002"), "company_signal_synthesized": Decimal("0.01")},
        )
        postings = [
            {"title": "Role 1", "externalPath": "/job/Role-1_JR1", "locationsText": "Austin", "postedOn": "Posted Today"},
            {"title": "Role 2", "externalPath": "/job/Role-2_JR2", "locationsText": "Austin", "postedOn": "Posted Today"},
        ]

        def wd_transport(url: str, headers: dict[str, str], timeout: float, method: str = "GET", body=None):
            if url == "https://mastercard.wd1.myworkdayjobs.com/wday/cxs/mastercard/CorporateCareers/jobs" and method == "POST":
                payload: object = {"total": len(postings), "jobPostings": list(postings)}
            elif "/job/Role-" in url:
                req_id = url.rsplit("_", 1)[-1]
                payload = {
                    "jobPostingInfo": {
                        "title": f"Role {req_id}",
                        "jobReqId": req_id,
                        "location": "Austin, TX",
                        "postedOn": "Posted Today",
                        "jobDescription": "<p>Python and PostgreSQL</p>",
                    }
                }
            else:
                return 404, {}, lambda n: b"", lambda: None
            raw = json.dumps(payload).encode("utf-8")
            pos = [0]

            def read_fn(n: int) -> bytes:
                out = raw[pos[0] : pos[0] + n]
                pos[0] += len(out)
                return out

            return 200, {"content-type": "application/json"}, read_fn, lambda: None

        client = ATSHttpClient(rate_limiter=PerHostRateLimiter(max_rps=1000.0), sleeper=lambda _: None, transport=wd_transport)

        # 1. Baseline skips detail GETs and bills nothing, storing all 2 Workday job_uids
        actor_base = _FakeActor(
            {"companies": ["mastercard"], "baselineOnly": True},
            pricing_info=pricing,
            shared_stores=stores,
        )
        asyncio.run(run_apify_actor(actor=actor_base, client=client))
        self.assertEqual(actor_base.charges, [])
        self.assertEqual(actor_base.pushed, [])

        # 2. New job JR3 arrives; run with both mapped tenant and Tier-0 URL aliases -> bills ONLY 1 job + 1 signal!
        postings.append(
            {"title": "Role 3", "externalPath": "/job/Role-3_JR3", "locationsText": "New York", "postedOn": "Posted Today"}
        )
        actor_delta = _FakeActor(
            {
                "companies": ["mastercard", "https://mastercard.wd1.myworkdayjobs.com/CorporateCareers"],
                "onlyNewJobs": True,
                "includeHiringSignals": True,
            },
            pricing_info=pricing,
            shared_stores=stores,
        )
        asyncio.run(run_apify_actor(actor=actor_delta, client=client))
        self.assertEqual(actor_delta.charges, [("job_extracted", 1), ("company_signal_synthesized", 1)])
        jobs_pushed = [x for x in actor_delta.pushed if x.get("record_type") == "job"]
        self.assertEqual(len(jobs_pushed), 1)
        self.assertEqual(jobs_pushed[0]["id"], "JR3")


if __name__ == "__main__":
    unittest.main()
