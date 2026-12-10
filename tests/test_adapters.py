#!/usr/bin/env python3
"""Unit tests for all 5 ATS adapters (Greenhouse, Lever US/EU, Ashby, SmartRecruiters, Workable)."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.adapters import extract_company_jobs  # noqa: E402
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


if __name__ == "__main__":
    unittest.main()
