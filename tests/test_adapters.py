#!/usr/bin/env python3
"""Unit tests for all 6 ATS adapters (Greenhouse, Lever US/EU, Ashby, SmartRecruiters, Workable, Workday CXS)."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.adapters import extract_company_jobs, extract_usd_salary_range  # noqa: E402
from src.http_client import ATSHttpClient, PerHostRateLimiter  # noqa: E402


def _make_mock_client(routes: dict[str, tuple[int, object]], calls_log: list[str] | None = None) -> ATSHttpClient:
    def transport(url: str, headers: dict[str, str], timeout: float):
        if calls_log is not None:
            calls_log.append(url)
        if url not in routes:
            return 404, {}, lambda n: b"", lambda: None
        status, payload = routes[url]
        body = json.dumps(payload).encode("utf-8")
        pos = [0]

        def read_fn(n: int) -> bytes:
            out = body[pos[0] : pos[0] + n]
            pos[0] += len(out)
            return out

        return status, {"content-type": "application/json"}, read_fn, lambda: None

    return ATSHttpClient(rate_limiter=PerHostRateLimiter(max_rps=1000.0), transport=transport)


class AdaptersTests(unittest.TestCase):
    def test_greenhouse_unescapes_html_and_preserves_source_url(self) -> None:
        routes = {
            "https://boards-api.greenhouse.io/v1/boards/acme/jobs?content=true": (
                200,
                {
                    "jobs": [
                        {
                            "id": 101,
                            "title": "Staff Rust Engineer",
                            "company_name": "Acme",
                            "absolute_url": "https://acme.com/careers/101",
                            "location": {"name": "Remote, US"},
                            "departments": [{"name": "Engineering"}],
                            "first_published": "2026-12-01T10:00:00Z",
                            "updated_at": "2026-12-05T10:00:00Z",
                            "content": "&lt;p&gt;Build &lt;strong&gt;Rust&lt;/strong&gt; &amp;amp; PostgreSQL systems.&lt;/p&gt;",
                        }
                    ]
                },
            )
        }
        client = _make_mock_client(routes)
        res = extract_company_jobs(client, "https://boards.greenhouse.io/acme")
        self.assertEqual(res.status, "extracted")
        self.assertEqual(len(res.jobs), 1)
        job = res.jobs[0]
        self.assertEqual(job["source_url"], "https://acme.com/careers/101")
        self.assertIn("Rust & PostgreSQL systems.", job["description_text"])
        self.assertNotIn("&lt;p&gt;", job["description_text"])
        self.assertEqual(job["tech_stack"], ["Rust", "PostgreSQL"])
        self.assertEqual(job["workplace_type"], "remote")

    def test_lever_us_and_eu_combine_description_lists_additional(self) -> None:
        routes = {
            "https://api.eu.lever.co/v0/postings/euorg?mode=json": (
                200,
                [
                    {
                        "id": "lev-1",
                        "text": "ML Platform Engineer",
                        "hostedUrl": "https://jobs.eu.lever.co/euorg/lev-1",
                        "applyUrl": "https://jobs.eu.lever.co/euorg/lev-1/apply",
                        "createdAt": 1765000000000,
                        "workplaceType": "hybrid",
                        "categories": {"team": "AI Infra", "location": "Paris", "commitment": "Full-time"},
                        "descriptionPlain": "Intro summary.",
                        "lists": [{"text": "Requirements", "content": "<li>PyTorch &amp; Kubernetes</li>"}],
                        "additionalPlain": "Equal opportunity statement.",
                    }
                ],
            )
        }
        client = _make_mock_client(routes)
        res = extract_company_jobs(client, "https://jobs.eu.lever.co/euorg")
        self.assertEqual(res.ats_provider, "lever_eu")
        self.assertEqual(len(res.jobs), 1)
        desc = res.jobs[0]["description_text"]
        self.assertIn("Intro summary.", desc)
        self.assertIn("Requirements", desc)
        self.assertIn("PyTorch & Kubernetes", desc)
        self.assertIn("Equal opportunity statement.", desc)
        self.assertIn("PyTorch", res.jobs[0]["tech_stack"])
        self.assertIn("Kubernetes", res.jobs[0]["tech_stack"])

    def test_ashby_include_compensation_parsed(self) -> None:
        calls: list[str] = []
        routes = {
            "https://api.ashbyhq.com/posting-api/job-board/linear?includeCompensation=true": (
                200,
                {
                    "jobs": [
                        {
                            "id": "ash-1",
                            "title": "Senior Backend Engineer",
                            "department": "Engineering",
                            "team": "Sync Engine",
                            "employmentType": "FullTime",
                            "location": "Remote",
                            "isListed": True,
                            "isRemote": True,
                            "workplaceType": "Remote",
                            "publishedAt": "2026-12-08T00:00:00Z",
                            "jobUrl": "https://jobs.ashbyhq.com/linear/ash-1",
                            "applyUrl": "https://jobs.ashbyhq.com/linear/ash-1/apply",
                            "descriptionPlain": "TypeScript, Node.js, PostgreSQL",
                            "compensation": {
                                "compensationTierSummary": "$210K - $270K • Offers Equity",
                                "summaryComponents": [
                                    {
                                        "compensationType": "Salary",
                                        "interval": "1 YEAR",
                                        "currencyCode": "USD",
                                        "minValue": 210000,
                                        "maxValue": 270000,
                                    },
                                    {"compensationType": "EquityPercentage"},
                                ],
                            },
                        }
                    ]
                },
            )
        }
        client = _make_mock_client(routes, calls_log=calls)
        res = extract_company_jobs(client, "linear")
        self.assertEqual(len(res.jobs), 1)
        self.assertTrue(any("?includeCompensation=true" in c for c in calls))
        comp = res.jobs[0]["compensation"]
        self.assertEqual(comp["min_salary"], 210000)
        self.assertEqual(comp["max_salary"], 270000)
        self.assertEqual(comp["currency"], "USD")
        self.assertTrue(comp["has_equity"])

    def test_smartrecruiters_paginates_prefilters_and_strips_creator_pii(self) -> None:
        calls: list[str] = []
        page0 = {
            "offset": 0,
            "limit": 100,
            "totalFound": 102,
            "content": [
                {
                    "id": f"hr-{i}",
                    "name": f"HR Coordinator {i}",
                    "company": {"name": "MegaCorp"},
                    "function": {"label": "Human Resources"},
                    "location": {"city": "Berlin", "country": "de"},
                    "releasedDate": "2026-12-01T10:00:00Z",
                }
                for i in range(100)
            ],
        }
        page1 = {
            "offset": 100,
            "limit": 100,
            "totalFound": 102,
            "content": [
                {
                    "id": "eng-1",
                    "name": "Embedded Rust Developer",
                    "company": {"name": "MegaCorp"},
                    "function": {"label": "Engineering"},
                    "location": {"city": "Stuttgart", "country": "de", "hybrid": True},
                    "releasedDate": "2026-12-09T10:00:00Z",
                },
                {
                    "id": "sales-1",
                    "name": "Account Executive",
                    "company": {"name": "MegaCorp"},
                    "function": {"label": "Sales"},
                    "location": {"city": "Munich", "country": "de"},
                    "releasedDate": "2026-12-09T10:00:00Z",
                },
            ],
        }
        detail_eng = {
            "id": "eng-1",
            "postingUrl": "https://jobs.smartrecruiters.com/MegaCorp/eng-1",
            "applyUrl": "https://jobs.smartrecruiters.com/MegaCorp/eng-1?apply=true",
            "creator": {"name": "Secret Recruiter", "avatarUrl": "https://pic"},
            "jobAd": {
                "sections": {
                    "jobDescription": {"title": "Role", "text": "<p>Develop Rust and Linux firmware.</p>"},
                }
            },
        }
        routes = {
            "https://api.smartrecruiters.com/v1/companies/MegaCorp/postings?limit=100&offset=0": (200, page0),
            "https://api.smartrecruiters.com/v1/companies/MegaCorp/postings?limit=100&offset=100": (200, page1),
            "https://api.smartrecruiters.com/v1/companies/MegaCorp/postings/eng-1": (200, detail_eng),
        }
        client = _make_mock_client(routes, calls_log=calls)
        res = extract_company_jobs(
            client,
            "https://jobs.smartrecruiters.com/MegaCorp",
            department_filter=["Engineering"],
        )
        self.assertEqual(len(res.jobs), 1)
        self.assertEqual(res.jobs[0]["id"], "eng-1")
        self.assertIn("Rust", res.jobs[0]["tech_stack"])
        # Verify stage-1 pre-filter prevented fetching detail for HR or Sales postings!
        detail_calls = [u for u in calls if "/postings/" in u and "?" not in u]
        self.assertEqual(detail_calls, ["https://api.smartrecruiters.com/v1/companies/MegaCorp/postings/eng-1"])
        self.assertNotIn("Secret Recruiter", json.dumps(res.jobs[0]))

    def test_workable_details_feature_flag(self) -> None:
        calls: list[str] = []
        routes = {
            "https://apply.workable.com/api/v1/widget/accounts/hf?details=true": (
                200,
                {
                    "name": "Hugging Face",
                    "jobs": [
                        {
                            "shortcode": "ABC123",
                            "title": "ML Engineer",
                            "department": "Open Source",
                            "telecommuting": True,
                            "url": "https://apply.workable.com/j/ABC123",
                            "published_on": "2026-12-01",
                            "description": "<p>Work on PyTorch and Transformers.</p>",
                        }
                    ],
                },
            ),
            "https://apply.workable.com/api/v1/widget/accounts/hf": (
                200,
                {
                    "name": "Hugging Face",
                    "jobs": [
                        {
                            "shortcode": "ABC123",
                            "title": "ML Engineer",
                            "department": "Open Source",
                            "telecommuting": True,
                            "url": "https://apply.workable.com/j/ABC123",
                            "published_on": "2026-12-01",
                        }
                    ],
                },
            ),
        }
        client = _make_mock_client(routes, calls_log=calls)

        res_on = extract_company_jobs(client, "https://apply.workable.com/hf", include_workable_details=True)
        self.assertEqual(len(res_on.jobs), 1)
        self.assertIn("PyTorch", res_on.jobs[0]["tech_stack"])
        self.assertTrue(any(u.endswith("?details=true") for u in calls))

        calls.clear()
        res_off = extract_company_jobs(client, "https://apply.workable.com/hf", include_workable_details=False)
        self.assertEqual(len(res_off.jobs), 1)
        self.assertEqual(res_off.jobs[0]["description_text"], "")
        self.assertEqual(calls, ["https://apply.workable.com/api/v1/widget/accounts/hf"])

    def test_workday_cxs_tier0_and_mapped_tenant_pagination_detail_and_pii_scrub(self) -> None:
        posted_bodies: list[dict[str, object]] = []
        calls: list[str] = []
        sleeps: list[float] = []

        page0_postings = [
            {
                "title": f"CUDA Systems Engineer {i}",
                "externalPath": f"/job/US-CA-Santa-Clara/CUDA-Systems-Engineer-{i}_JR{100 + i}",
                "locationsText": "US, CA, Santa Clara",
                "postedOn": "Posted 2 Days Ago",
                "bulletFields": [f"JR{100 + i}"],
                "remoteType": "Hybrid",
            }
            for i in range(20)
        ]
        page1_postings = [
            {
                "title": "Staff PyTorch Architect",
                "externalPath": "/job/US-TX-Austin/Staff-PyTorch-Architect_JR120",
                "locationsText": "2 Locations",
                "postedOn": "Posted Today",
                "bulletFields": ["JR120"],
                "remoteType": "Remote",
            }
        ]

        detail_by_path: dict[str, dict[str, object]] = {}
        for i in range(20):
            ext_path = f"/job/US-CA-Santa-Clara/CUDA-Systems-Engineer-{i}_JR{100 + i}"
            detail_by_path[ext_path] = {
                "jobPostingInfo": {
                    "title": f"CUDA Systems Engineer {i}",
                    "jobReqId": f"JR{100 + i}",
                    "location": "US, CA, Santa Clara",
                    "postedOn": "Posted 2 Days Ago",
                    "startDate": "2026-12-09",
                    "timeType": "Full time",
                    "remoteType": "Hybrid",
                    "jobFamilyGroup": {"descriptor": "Engineering"},
                    "jobFamily": {"descriptor": "GPU Architecture"},
                    "externalUrl": f"https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite{ext_path}",
                    "jobDescription": "<p>Build <strong>CUDA</strong> and Python kernels. Contact recruiter@nvidia.com or +1 408-555-0199.</p>",
                },
                "recruiter": {"name": "Hidden Recruiter", "email": "secret@nvidia.com"},
            }
        detail_by_path["/job/US-TX-Austin/Staff-PyTorch-Architect_JR120"] = {
            "jobPostingInfo": {
                "title": "Staff PyTorch Architect",
                "jobReqId": "JR120",
                "location": "US, TX, Austin",
                "additionalLocations": ["Remote, US"],
                "postedOn": "Posted Today",
                "timeType": "Full time",
                "remoteType": "Remote",
                "jobFamilyGroup": {"descriptor": "AI Research"},
                "externalUrl": "https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite/job/US-TX-Austin/Staff-PyTorch-Architect_JR120",
                "jobDescription": "<p>Scale <b>PyTorch</b> &amp; Kubernetes training. Reach https://www.linkedin.com/in/recruiter-hidden/</p>",
            },
            "hiring_manager": "Private Manager",
        }

        list_url = "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/NVIDIAExternalCareerSite/jobs"

        def transport(url: str, headers: dict[str, str], timeout: float, method: str = "GET", body=None):
            calls.append(f"{method} {url}")
            if url == list_url and method == "POST":
                req = json.loads((body or b"{}").decode("utf-8"))
                posted_bodies.append(req)
                self.assertLessEqual(int(req["limit"]), 20)
                offset = int(req.get("offset", 0))
                # Mimic Workday CXS real quirk: total=21 on offset=0, total=0 on offset>0!
                payload = (
                    {"total": 21, "jobPostings": page0_postings}
                    if offset == 0
                    else {"total": 0, "jobPostings": page1_postings}
                )
            elif url.startswith("https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/NVIDIAExternalCareerSite/job/"):
                ext_path = url.split("/NVIDIAExternalCareerSite", 1)[1]
                if ext_path not in detail_by_path:
                    return 404, {}, lambda n: b"", lambda: None
                payload = detail_by_path[ext_path]
            else:
                return 404, {}, lambda n: b"", lambda: None

            raw = json.dumps(payload).encode("utf-8")
            pos = [0]

            def read_fn(n: int) -> bytes:
                out = raw[pos[0] : pos[0] + n]
                pos[0] += len(out)
                return out

            return 200, {"content-type": "application/json"}, read_fn, lambda: None

        client = ATSHttpClient(
            rate_limiter=PerHostRateLimiter(max_rps=1000.0),
            sleeper=lambda dt: sleeps.append(dt),
            transport=transport,
        )

        # 1. Full Tier-0 URL across 2 pages (21 jobs -> triggers offset=0 and offset=20)
        res = extract_company_jobs(
            client,
            "https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite",
            max_jobs_per_company=21,
        )
        self.assertEqual(res.status, "extracted")
        self.assertEqual(res.ats_provider, "workday")
        self.assertEqual(res.board_slug, "nvidia.wd5/NVIDIAExternalCareerSite")
        self.assertEqual(res.total_open_roles, 21)
        self.assertEqual(len(res.jobs), 21)
        self.assertEqual([b["offset"] for b in posted_bodies], [0, 20])
        self.assertTrue(all(int(b["limit"]) <= 20 for b in posted_bodies))
        # Polite inter-request delay applied between requests (2 list + 21 detail = 23 requests -> 22 delays)
        self.assertEqual(len(sleeps), 22)

        last_job = res.jobs[-1]
        self.assertEqual(last_job["id"], "JR120")
        self.assertEqual(last_job["location"], "US, TX, Austin; Remote, US")
        self.assertEqual(last_job["workplace_type"], "remote")
        self.assertEqual(last_job["department"], "AI Research")
        self.assertIn("PyTorch", last_job["tech_stack"])
        self.assertIn("Kubernetes", last_job["tech_stack"])
        self.assertEqual(last_job["metadata"]["job_req_id"], "JR120")
        self.assertEqual(last_job["metadata"]["posted_on"], "Posted Today")
        self.assertNotIn("Private Manager", json.dumps(last_job))
        self.assertNotIn("recruiter-hidden", last_job["description_text"])
        self.assertIn("[REDACTED_PROFILE]", last_job["description_text"])

        first_job = res.jobs[0]
        self.assertEqual(first_job["published_at"], "2026-12-09T00:00:00Z")
        self.assertIn("[REDACTED_EMAIL]", first_job["description_text"])
        self.assertIn("[REDACTED_PHONE]", first_job["description_text"])
        self.assertNotIn("Hidden Recruiter", json.dumps(first_job))

        # 2. Mapped tenant name ("nvidia") resolves via static WORKDAY_TENANT_MAP without brute-force
        sleeps.clear()
        posted_bodies.clear()
        res_mapped = extract_company_jobs(client, "nvidia", max_jobs_per_company=2)
        self.assertEqual(res_mapped.status, "extracted")
        self.assertEqual(res_mapped.ats_provider, "workday")
        self.assertEqual(len(res_mapped.jobs), 2)
        self.assertEqual(len(posted_bodies), 1)
        self.assertEqual(len(sleeps), 2)

    def test_workday_deadline_and_invalid_host_blocked(self) -> None:
        import time as _time

        calls: list[str] = []
        sf_list = "https://salesforce.wd12.myworkdayjobs.com/wday/cxs/salesforce/External_Career_Site/jobs"
        routes: dict[str, tuple[int, object]] = {
            sf_list: (
                200,
                {
                    "total": 4,
                    "jobPostings": [
                        {
                            "title": f"Cloud Engineer {i}",
                            "externalPath": f"/job/SF/Cloud-Engineer-{i}_JR{i}",
                            "locationsText": "San Francisco, CA",
                            "postedOn": "Posted 1 Day Ago",
                        }
                        for i in range(4)
                    ],
                },
            ),
            **{
                f"https://salesforce.wd12.myworkdayjobs.com/wday/cxs/salesforce/External_Career_Site/job/SF/Cloud-Engineer-{i}_JR{i}": (
                    200,
                    {
                        "jobPostingInfo": {
                            "title": f"Cloud Engineer {i}",
                            "jobReqId": f"JR{i}",
                            "location": "San Francisco, CA",
                            "postedOn": "Posted 1 Day Ago",
                            "jobDescription": "<p>Python and AWS</p>",
                        }
                    },
                )
                for i in range(4)
            },
        }
        client = _make_mock_client(routes, calls_log=calls)

        # Already-expired deadline on mapped tenant makes 0 HTTP requests
        res_expired = extract_company_jobs(client, "salesforce", deadline=_time.monotonic() - 1)
        self.assertTrue(res_expired.deadline_reached)
        self.assertEqual(res_expired.jobs, [])
        self.assertFalse(any("myworkdayjobs.com" in u for u in calls))

        # Mid-run deadline stops cleanly after 2 details
        calls.clear()
        clock = {"now": 0.0}
        original_get_json = client.get_json
        det_count = {"n": 0}

        def counting_get_json(url: str, *a, **kw):
            if "/job/" in url:
                det_count["n"] += 1
                if det_count["n"] == 2:
                    clock["now"] = 100.0
            return original_get_json(url, *a, **kw)

        client.get_json = counting_get_json  # type: ignore[method-assign]
        client._sleeper = lambda _dt: None  # type: ignore[attr-defined]
        client._has_custom_sleeper = True  # type: ignore[attr-defined]
        with patch("src.adapters.time.monotonic", side_effect=lambda: clock["now"]):
            res_mid = extract_company_jobs(
                client,
                "https://salesforce.wd12.myworkdayjobs.com/External_Career_Site",
                max_jobs_per_company=4,
                deadline=50.0,
            )
        self.assertTrue(res_mid.deadline_reached)
        self.assertEqual(len(res_mid.jobs), 2)
        self.assertEqual(det_count["n"], 2)

        # Invalid Workday host URL returns status=error and makes 0 HTTP calls
        calls.clear()
        res_bad = extract_company_jobs(client, "https://bad.myworkdayjobs.com/Site")
        self.assertEqual(res_bad.status, "error")
        self.assertEqual(calls, [])

    def test_greenhouse_and_lever_sort_by_recency_descending_before_max_jobs_slice(self) -> None:
        gh_routes = {
            "https://boards-api.greenhouse.io/v1/boards/stripe/jobs?content=true": (
                200,
                {
                    "jobs": [
                        {
                            "id": 10,
                            "title": "Account Executive (Oldest A-Z First)",
                            "company_name": "Stripe",
                            "location": {"name": "Dublin"},
                            "departments": [{"name": "Sales"}],
                            "first_published": "2026-08-01T10:00:00Z",
                            "updated_at": "2026-09-01T10:00:00Z",
                            "content": "<p>Enterprise sales.</p>",
                        },
                        {
                            "id": 25,
                            "title": "Zookeeper Staff Rust Engineer (Newest Z-Last)",
                            "company_name": "Stripe",
                            "location": {"name": "Seattle, WA"},
                            "departments": [{"name": "Engineering"}],
                            "first_published": "2026-12-10T10:00:00Z",
                            "updated_at": "2026-12-11T08:00:00Z",
                            "content": "<p>Build Rust payment engines. Base salary range is $210,000 - $260,000 USD.</p>",
                        },
                        {
                            "id": 20,
                            "title": "Principal Distributed Systems Engineer (Second Newest)",
                            "company_name": "Stripe",
                            "location": {"name": "San Francisco, CA"},
                            "departments": [{"name": "Engineering"}],
                            "first_published": "2026-12-05T10:00:00Z",
                            "updated_at": "2026-12-09T12:00:00Z",
                            "content": "<p>Go and Kafka infrastructure.</p>",
                        },
                    ]
                },
            )
        }
        res_gh = extract_company_jobs(_make_mock_client(gh_routes), "https://boards.greenhouse.io/stripe", max_jobs_per_company=2)
        self.assertEqual([j["id"] for j in res_gh.jobs], ["25", "20"])
        self.assertEqual(res_gh.jobs[0]["compensation"]["min_salary"], 210000)
        self.assertEqual(res_gh.jobs[0]["compensation"]["max_salary"], 260000)

        lever_routes = {
            "https://api.lever.co/v0/postings/palantir?mode=json": (
                200,
                [
                    {
                        "id": "aaa-old",
                        "text": "Administrative Business Partner",
                        "createdAt": 1760000000000,
                        "categories": {"team": "Operations", "location": "Palo Alto, CA"},
                        "descriptionPlain": "Calendar management.",
                    },
                    {
                        "id": "zzz-new",
                        "text": "Forward Deployed Software Engineer",
                        "createdAt": 1765400000000,
                        "categories": {"team": "Engineering", "location": "New York, NY"},
                        "descriptionPlain": (
                            "Build TypeScript and Python data pipelines. The salary range for this position "
                            "is estimated to be $135,000 - $200,000/year. Total compensation may also include Restricted Stock units."
                        ),
                    },
                ],
            )
        }
        res_lev = extract_company_jobs(_make_mock_client(lever_routes), "https://jobs.lever.co/palantir", max_jobs_per_company=1)
        self.assertEqual([j["id"] for j in res_lev.jobs], ["zzz-new"])
        self.assertEqual(res_lev.jobs[0]["compensation"]["min_salary"], 135000)
        self.assertEqual(res_lev.jobs[0]["compensation"]["max_salary"], 200000)
        self.assertTrue(res_lev.jobs[0]["compensation"].get("has_equity"))

    def test_unstructured_usd_salary_extraction_and_false_positive_rejection(self) -> None:
        self.assertEqual(
            extract_usd_salary_range("Estimated base pay: $150,000 - $220,000 per year."),
            {"currency": "USD", "min_salary": 150000, "max_salary": 220000, "interval": "year", "summary": "$150,000 - $220,000 USD"},
        )
        self.assertEqual(
            extract_usd_salary_range("Compensation band: $180K–$240K plus equity RSU grant."),
            {
                "currency": "USD",
                "min_salary": 180000,
                "max_salary": 240000,
                "interval": "year",
                "summary": "$180,000 - $240,000 USD",
                "has_equity": True,
            },
        )
        self.assertEqual(
            extract_usd_salary_range("Annual salary\n$160k - $210k USD"),
            {"currency": "USD", "min_salary": 160000, "max_salary": 210000, "interval": "year", "summary": "$160,000 - $210,000 USD"},
        )
        self.assertEqual(
            extract_usd_salary_range("Annual Salary:\n$190,000—$235,000 USD"),
            {"currency": "USD", "min_salary": 190000, "max_salary": 235000, "interval": "year", "summary": "$190,000 - $235,000 USD"},
        )

        # Reject funding, revenue, market opportunity, deal ACV/quota, hourly/monthly stipends, and non-USD currencies
        for non_salary in (
            "Backed by $50M - $100M in Series C funding and a $1B - $5B valuation.",
            "Attacking a $100B market opportunity with $50M - $200M ARR.",
            "Close enterprise deals with $100K - $500K ACV and carry a $800K - $1.2M quota.",
            "Compensation in Canada is CAD $150,000 - $200,000 per year.",
            "Home office stipend of $100 - $250 per month.",
        ):
            self.assertEqual(extract_usd_salary_range(non_salary), {}, msg=non_salary)

    def test_workday_department_fallbacks_from_fields_description_and_facets(self) -> None:
        sf_list = "https://salesforce.wd12.myworkdayjobs.com/wday/cxs/salesforce/External_Career_Site/jobs"
        routes = {
            sf_list: (
                200,
                {
                    "total": 3,
                    "facets": [
                        {
                            "facetParameter": "jobFamilyGroup",
                            "values": [
                                {"descriptor": "Software Engineering", "count": 153},
                                {"descriptor": "Customer Success", "count": 87},
                            ],
                        }
                    ],
                    "jobPostings": [
                        {"title": "Onboarding Specialist", "externalPath": "/job/Dublin/Onboarding_JR1", "locationsText": "Dublin"},
                        {"title": "Principal Backend Engineer", "externalPath": "/job/SF/Backend_JR2", "locationsText": "SF"},
                        {"title": "Security Architect", "externalPath": "/job/SF/Sec_JR3", "locationsText": "SF"},
                    ],
                },
            ),
            "https://salesforce.wd12.myworkdayjobs.com/wday/cxs/salesforce/External_Career_Site/job/Dublin/Onboarding_JR1": (
                200,
                {
                    "jobPostingInfo": {
                        "title": "Onboarding Specialist",
                        "jobReqId": "JR1",
                        "jobDescription": "<p><span>Job Category</span></p>Customer Success<p>Welcome!</p>",
                    }
                },
            ),
            "https://salesforce.wd12.myworkdayjobs.com/wday/cxs/salesforce/External_Career_Site/job/SF/Backend_JR2": (
                200,
                {
                    "jobPostingInfo": {
                        "title": "Principal Backend Engineer",
                        "jobReqId": "JR2",
                        "jobDescription": "<p>Build Java and Kubernetes services.</p>",
                    }
                },
            ),
            "https://salesforce.wd12.myworkdayjobs.com/wday/cxs/salesforce/External_Career_Site/job/SF/Sec_JR3": (
                200,
                {
                    "jobPostingInfo": {
                        "title": "Security Architect",
                        "jobReqId": "JR3",
                        "supervisoryOrganization": [{"descriptor": "Trust & Security"}],
                        "jobDescription": "<p>Cloud security.</p>",
                    }
                },
            ),
        }
        client = _make_mock_client(routes)
        client._sleeper = lambda _dt: None  # type: ignore[attr-defined]
        client._has_custom_sleeper = True  # type: ignore[attr-defined]
        res = extract_company_jobs(client, "https://salesforce.wd12.myworkdayjobs.com/External_Career_Site", max_jobs_per_company=3)
        self.assertEqual([j["department"] for j in res.jobs], ["Customer Success", "Software Engineering", "Trust & Security"])
        self.assertEqual(res.board_department_counts, {"Software Engineering": 153, "Customer Success": 87})


if __name__ == "__main__":
    unittest.main()
