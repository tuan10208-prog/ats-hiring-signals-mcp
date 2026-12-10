#!/usr/bin/env python3
"""Regression tests: onlyNewJobs snapshot never loses jobs, SmartRecruiters is bounded, MCP stdio loop never dies."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.adapters import CompanyExtractionResult, coerce_max_jobs, extract_company_jobs  # noqa: E402
from src.http_client import ATSHttpClient, PerHostRateLimiter  # noqa: E402
from src.main import SNAPSHOT_KV_STORE_NAME, _snapshot_payload, run_apify_actor, run_local_cli  # noqa: E402
from src.mcp_server import handle_mcp_request, process_line  # noqa: E402
from tests.test_billing_and_diff import _FakeActor  # noqa: E402

GH_URL = "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true"
GH_BOARD = "https://boards.greenhouse.io/acme"
SR_BOARD = "https://jobs.smartrecruiters.com/MegaCorp"
SR_LIST = "https://api.smartrecruiters.com/v1/companies/MegaCorp/postings?limit=100&offset=0"


def _mock_client(routes: dict[str, object], calls: list[str] | None = None) -> ATSHttpClient:
    def transport(url: str, headers: dict[str, str], timeout: float):
        if calls is not None:
            calls.append(url)
        if url not in routes:
            return 404, {}, lambda n: b"", lambda: None
        body = json.dumps(routes[url]).encode("utf-8")
        pos = [0]

        def read_fn(n: int) -> bytes:
            out = body[pos[0] : pos[0] + n]
            pos[0] += len(out)
            return out

        return 200, {"content-type": "application/json"}, read_fn, lambda: None

    return ATSHttpClient(rate_limiter=PerHostRateLimiter(max_rps=1000.0), transport=transport)


def _greenhouse_board(n: int) -> dict[str, object]:
    return {
        GH_URL: {
            "jobs": [
                {
                    "id": 1000 + i,
                    "title": f"Backend Engineer {i}",
                    "company_name": "Acme",
                    "absolute_url": f"https://boards.greenhouse.io/acme/jobs/{1000 + i}",
                    "location": {"name": "Remote, US"},
                    "departments": [{"name": "Engineering"}],
                    "first_published": "2026-12-01T10:00:00Z",
                    "updated_at": "2026-12-05T10:00:00Z",
                    "content": f"<p>Python and PostgreSQL role {i}</p>",
                }
                for i in range(n)
            ]
        }
    }


def _run_cli(client: ATSHttpClient, argv: list[str]) -> list[dict[str, object]]:
    buf = io.StringIO()
    with patch("src.main.ATSHttpClient", return_value=client), contextlib.redirect_stdout(buf):
        rc = run_local_cli(argv)
    assert rc == 0
    return json.loads(buf.getvalue())


def _sr_postings(n: int) -> dict[str, object]:
    return {
        "offset": 0,
        "limit": 100,
        "totalFound": n,
        "content": [
            {
                "id": f"sr-{i}",
                "name": f"Platform Engineer {i}",
                "company": {"name": "MegaCorp"},
                "function": {"label": "Engineering"},
                "location": {"city": "Berlin", "country": "de"},
                "releasedDate": "2026-12-01T10:00:00Z",
            }
            for i in range(n)
        ],
    }


def _sr_detail(i: int) -> dict[str, object]:
    return {
        "id": f"sr-{i}",
        "postingUrl": f"https://jobs.smartrecruiters.com/MegaCorp/sr-{i}",
        "jobAd": {"sections": {"jobDescription": {"title": "Role", "text": "<p>Rust and Linux</p>"}}},
    }


class SnapshotNeverLosesJobsTests(unittest.TestCase):
    def test_cli_first_run_max_jobs_3_then_second_run_returns_remaining_jobs(self) -> None:
        client = _mock_client(_greenhouse_board(31))
        with tempfile.TemporaryDirectory() as tmp:
            common = [GH_BOARD, "--only-new", "--no-signals", "--snapshot-dir", tmp]
            run1 = _run_cli(client, [*common, "--max-jobs", "3"])
            self.assertEqual(len(run1), 3)
            snap_file = next(Path(tmp).glob("*.json"))
            seen = json.loads(snap_file.read_text(encoding="utf-8"))["seen_job_ids"]
            self.assertEqual(sorted(seen), sorted(j["job_uid"] for j in run1))  # 3 delivered -> 3 seen, NOT 31

            run2 = _run_cli(client, [*common, "--max-jobs", "50"])
            self.assertEqual(len(run2), 28)
            delivered = {j["job_uid"] for j in run1} | {j["job_uid"] for j in run2}
            self.assertEqual(len(delivered), 31)

            run3 = _run_cli(client, [*common, "--max-jobs", "50"])
            self.assertEqual(run3, [])

    def test_actor_path_never_marks_truncated_jobs_as_seen(self) -> None:
        client = _mock_client(_greenhouse_board(31))
        stores: dict = {}

        def run(max_jobs: int) -> _FakeActor:
            actor = _FakeActor(
                {
                    "companies": [GH_BOARD],
                    "onlyNewJobs": True,
                    "maxJobsPerCompany": max_jobs,
                    "includeHiringSignals": False,
                },
                shared_stores=stores,
            )
            asyncio.run(run_apify_actor(actor=actor, client=client))
            return actor

        a1 = run(3)
        self.assertEqual(len(a1.pushed), 3)
        snap = next(iter(stores[SNAPSHOT_KV_STORE_NAME].store.values()))
        self.assertEqual(len(snap["seen_job_ids"]), 3)
        a2 = run(50)
        self.assertEqual(len(a2.pushed), 28)
        a3 = run(50)
        self.assertEqual(a3.pushed, [])

    def test_baseline_marks_whole_board_and_delivers_nothing(self) -> None:
        client = _mock_client(_greenhouse_board(31))
        with tempfile.TemporaryDirectory() as tmp:
            out = _run_cli(client, [GH_BOARD, "--baseline", "--snapshot-dir", tmp])
            self.assertEqual(out, [])
            snap = json.loads(next(Path(tmp).glob("*.json")).read_text(encoding="utf-8"))
            self.assertEqual(len(snap["seen_job_ids"]), 31)
            self.assertEqual(_run_cli(client, [GH_BOARD, "--only-new", "--snapshot-dir", tmp]), [])

    def test_actor_baseline_only_bills_and_pushes_nothing(self) -> None:
        client = _mock_client(_greenhouse_board(5))
        stores: dict = {}
        actor = _FakeActor({"companies": [GH_BOARD], "baselineOnly": True}, shared_stores=stores)
        asyncio.run(run_apify_actor(actor=actor, client=client))
        self.assertEqual(actor.pushed, [])
        self.assertEqual(actor.charges, [])
        snap = next(iter(stores[SNAPSHOT_KV_STORE_NAME].store.values()))
        self.assertEqual(len(snap["seen_job_ids"]), 5)

    def test_filtered_out_jobs_are_not_marked_seen_and_closed_postings_are_pruned(self) -> None:
        res = CompanyExtractionResult(
            input_raw="acme",
            status="extracted",
            ats_provider="greenhouse",
            board_slug="acme",
            all_board_job_ids=["a", "b", "c"],
            jobs=[{"job_uid": "a"}],
        )
        snap = _snapshot_payload(res, prev_seen_ids=["gone", "b"], pushed_jobs=res.jobs)
        self.assertEqual(snap["seen_job_ids"], ["b", "a"])  # "c" untouched (not delivered), "gone" closed

    def test_empty_board_listing_never_wipes_history(self) -> None:
        res = CompanyExtractionResult(input_raw="acme", status="no_matching_jobs", ats_provider="lever", board_slug="acme")
        snap = _snapshot_payload(res, prev_seen_ids=["x", "y"], pushed_jobs=[])
        self.assertEqual(snap["seen_job_ids"], ["x", "y"])

    def test_smartrecruiters_failed_detail_fetch_is_not_marked_seen(self) -> None:
        routes: dict[str, object] = {
            SR_LIST: _sr_postings(3),
            "https://api.smartrecruiters.com/v1/companies/MegaCorp/postings/sr-0": _sr_detail(0),
            # sr-1 detail -> 404 (fetch failed), sr-2 ok
            "https://api.smartrecruiters.com/v1/companies/MegaCorp/postings/sr-2": _sr_detail(2),
        }
        res = extract_company_jobs(_mock_client(routes), SR_BOARD, only_new_jobs=True)
        self.assertEqual(sorted(j["id"] for j in res.jobs), ["sr-0", "sr-2"])
        snap = _snapshot_payload(res, prev_seen_ids=[], pushed_jobs=res.jobs)
        self.assertEqual(sorted(snap["seen_job_ids"]), ["smartrecruiters:MegaCorp:sr-0", "smartrecruiters:MegaCorp:sr-2"])

    def test_cli_dedupes_aliases_and_merges_dual_snapshot_keys(self) -> None:
        client = _mock_client(_greenhouse_board(3))
        with tempfile.TemporaryDirectory() as tmp:
            run1 = _run_cli(client, ["acme", "acme.com", GH_BOARD, "--only-new", "--snapshot-dir", tmp])
            jobs1 = [x for x in run1 if x.get("record_type") == "job"]
            sigs1 = [x for x in run1 if x.get("record_type") == "company_signal"]
            self.assertEqual(len(jobs1), 3)
            self.assertEqual(len(sigs1), 1)
            self.assertTrue((Path(tmp) / "local__acme.json").is_file())
            self.assertTrue((Path(tmp) / "local__greenhouse__acme.json").is_file())

            run2 = _run_cli(client, [GH_BOARD, "--only-new", "--snapshot-dir", tmp])
            self.assertEqual(run2, [])


class SmartRecruitersBoundedFetchTests(unittest.TestCase):
    def test_detail_fetches_are_bounded_by_max_jobs(self) -> None:
        routes: dict[str, object] = {SR_LIST: _sr_postings(40)}
        for i in range(40):
            routes[f"https://api.smartrecruiters.com/v1/companies/MegaCorp/postings/sr-{i}"] = _sr_detail(i)
        calls: list[str] = []
        res = extract_company_jobs(_mock_client(routes, calls), SR_BOARD, max_jobs_per_company=2)
        self.assertEqual(len(res.jobs), 2)
        detail_calls = [u for u in calls if "/postings/" in u and "?" not in u]
        self.assertEqual(len(detail_calls), 2)

    def test_deadline_stops_cleanly_with_partial_flag(self) -> None:
        routes: dict[str, object] = {SR_LIST: _sr_postings(10)}
        for i in range(10):
            routes[f"https://api.smartrecruiters.com/v1/companies/MegaCorp/postings/sr-{i}"] = _sr_detail(i)
        calls: list[str] = []
        res = extract_company_jobs(_mock_client(routes, calls), SR_BOARD, deadline=time.monotonic() - 1)
        self.assertTrue(res.deadline_reached)
        self.assertEqual([u for u in calls if "/postings/" in u and "?" not in u], [])

    def test_deadline_mid_run_returns_jobs_fetched_so_far(self) -> None:
        routes: dict[str, object] = {SR_LIST: _sr_postings(30)}
        for i in range(30):
            routes[f"https://api.smartrecruiters.com/v1/companies/MegaCorp/postings/sr-{i}"] = _sr_detail(i)
        client = _mock_client(routes)
        original_get_json = client.get_json
        clock = {"now": 0.0}
        detail_calls = {"n": 0}

        def counting_get_json(url: str, *a, **kw):
            if "/postings/sr-" in url:
                detail_calls["n"] += 1
                if detail_calls["n"] == 6:  # first batch of 6 is in flight; budget expires right after it
                    clock["now"] = 100.0
            return original_get_json(url, *a, **kw)

        client.get_json = counting_get_json  # type: ignore[method-assign]
        with patch("src.adapters.time.monotonic", side_effect=lambda: clock["now"]):
            res = extract_company_jobs(client, SR_BOARD, max_jobs_per_company=30, deadline=50.0)
        self.assertTrue(res.deadline_reached)
        self.assertEqual(len(res.jobs), 6)
        self.assertEqual(detail_calls["n"], 6)

class McpRobustnessTests(unittest.TestCase):
    def test_invalid_max_jobs_returns_32602_instead_of_crashing(self) -> None:
        resp = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "extract_ats_hiring_signals", "arguments": {"companies": ["acme"], "maxJobsPerCompany": "abc"}},
            }
        )
        assert resp is not None
        self.assertEqual(resp["id"], 7)
        self.assertEqual(resp["error"]["code"], -32602)

    def test_invalid_param_shapes_all_yield_32602(self) -> None:
        bad_calls = [
            {"name": "extract_ats_hiring_signals", "arguments": {"companies": 5}},
            {"name": "extract_ats_hiring_signals", "arguments": {"companies": [1, 2]}},
            {"name": "extract_ats_hiring_signals", "arguments": {"companies": ["a"], "maxJobsPerCompany": True}},
            {"name": "extract_ats_hiring_signals", "arguments": {"companies": ["a"], "maxJobsPerCompany": 2.5}},
            {"name": "extract_ats_hiring_signals", "arguments": {"companies": ["a"], "includeHiringSignals": "yes"}},
            {"name": "extract_ats_hiring_signals", "arguments": {"companies": ["a"], "departmentFilter": {"x": 1}}},
            {"name": "discover_company_ats", "arguments": {"company": 12}},
            {"name": "discover_company_ats", "arguments": "oops"},
            {"name": "nope", "arguments": {}},
            {"arguments": {}},
            "not-an-object",
        ]
        for idx, params in enumerate(bad_calls):
            resp = handle_mcp_request({"jsonrpc": "2.0", "id": idx, "method": "tools/call", "params": params})
            assert resp is not None, params
            self.assertEqual(resp["error"]["code"], -32602, params)

    def test_internal_error_returns_32603(self) -> None:
        class _Boom:
            def get_json(self, *a, **kw):
                raise RuntimeError("kaboom")

        resp = handle_mcp_request(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "discover_company_ats", "arguments": {"company": "acme"}}},
            client=_Boom(),  # type: ignore[arg-type]
        )
        assert resp is not None
        self.assertEqual(resp["error"]["code"], -32603)
        self.assertIn("kaboom", resp["error"]["message"])

    def test_extract_isolates_per_company_failures(self) -> None:
        class _Boom:
            def get_json(self, *a, **kw):
                raise RuntimeError("kaboom")

        resp = handle_mcp_request(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "extract_ats_hiring_signals", "arguments": {"companies": ["acme"]}}},
            client=_Boom(),  # type: ignore[arg-type]
        )
        assert resp is not None
        payload = json.loads(resp["result"]["content"][0]["text"])
        self.assertEqual(payload["companies"][0]["status"], "error")

    def test_notifications_never_get_a_response(self) -> None:
        for method in ("notifications/initialized", "notifications/cancelled", "tools/list", "totally/unknown"):
            self.assertIsNone(handle_mcp_request({"jsonrpc": "2.0", "method": method}), method)
        # ...but the same unknown method WITH an id is a proper -32601 error.
        resp = handle_mcp_request({"jsonrpc": "2.0", "id": 9, "method": "totally/unknown"})
        assert resp is not None
        self.assertEqual(resp["error"]["code"], -32601)
        # id: null is still a request (not a notification).
        resp_null = handle_mcp_request({"jsonrpc": "2.0", "id": None, "method": "ping"})
        assert resp_null is not None
        self.assertEqual(resp_null["result"], {})

    def test_malformed_then_valid_line_over_real_stdio_process(self) -> None:
        lines = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "extract_ats_hiring_signals", "arguments": {"companies": ["acme"], "maxJobsPerCompany": "abc"}}}),
            "this is not json",
            json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {}}),
            json.dumps([1, 2, 3]),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
        ]
        proc = subprocess.run(
            [sys.executable, "-m", "src.mcp_server"],
            input="\n".join(lines) + "\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            cwd=ROOT,
            timeout=60,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        replies = [json.loads(x) for x in proc.stdout.splitlines() if x.strip()]
        self.assertEqual(len(replies), 4)  # notification produced no reply
        self.assertEqual(replies[0]["error"]["code"], -32602)
        self.assertEqual(replies[1]["error"]["code"], -32700)
        self.assertEqual(replies[2]["error"]["code"], -32600)
        self.assertEqual(replies[3]["id"], 2)
        self.assertIn("tools", replies[3]["result"])

    def test_process_line_ignores_notification(self) -> None:
        self.assertIsNone(process_line(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"})))


class CoerceMaxJobsTests(unittest.TestCase):
    def test_valid_and_invalid_values(self) -> None:
        self.assertEqual(coerce_max_jobs(None), 50)
        self.assertEqual(coerce_max_jobs(""), 50)
        self.assertEqual(coerce_max_jobs("25"), 25)
        self.assertEqual(coerce_max_jobs(10.0), 10)
        self.assertEqual(coerce_max_jobs(9999), 500)
        self.assertEqual(coerce_max_jobs(-4), 1)
        for bad in ("abc", True, 2.5, float("nan"), float("inf"), [], {}):
            with self.assertRaises(ValueError, msg=repr(bad)):
                coerce_max_jobs(bad)


if __name__ == "__main__":
    unittest.main()
