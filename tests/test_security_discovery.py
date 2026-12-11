#!/usr/bin/env python3
"""Unit tests for Tier-0/Tier-2 discovery, allowlist SSRF guard, SlugOwnershipVerifier, and PII scrubbing."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import socket
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.adapters import discover_ats_board  # noqa: E402
from src.http_client import ATSHttpClient, ATSHttpError, PerHostRateLimiter, RedirectBlockedError  # noqa: E402
from src.security import (  # noqa: E402
    ALLOWED_ATS_HOSTS,
    WORKDAY_HOST_RE,
    WORKDAY_MAX_TENANT_MAP_ENTRIES,
    WORKDAY_TENANT_MAP,
    is_allowed_workday_host,
    parse_company_input,
    sanitize_recruiter_pii_text,
    strip_brand_suffixes,
    strip_recruiter_pii_fields,
    validate_and_resolve_ats_url,
    verify_slug_ownership,
)


class SecurityAndDiscoveryTests(unittest.TestCase):
    def test_allowlist_blocks_customer_domains_and_private_ips(self) -> None:
        self.assertEqual(
            ALLOWED_ATS_HOSTS,
            frozenset(
                {
                    "boards-api.greenhouse.io",
                    "api.lever.co",
                    "api.eu.lever.co",
                    "api.ashbyhq.com",
                    "api.smartrecruiters.com",
                    "apply.workable.com",
                }
            ),
        )
        ok, reason, _ = validate_and_resolve_ats_url("https://stripe.com/careers")
        self.assertFalse(ok)
        self.assertIn("ALLOWED_ATS_HOSTS", reason)

        ok_http, reason_http, _ = validate_and_resolve_ats_url("http://boards-api.greenhouse.io/v1/boards/stripe/jobs")
        self.assertFalse(ok_http)
        self.assertIn("HTTPS", reason_http)

        # Even if DNS for an allowlisted host were poisoned to loopback, SSRF guard blocks it.
        fake_dns = lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
        with patch("src.security.DNS_RESOLVER", fake_dns):
            ok_ip, reason_ip, _ = validate_and_resolve_ats_url("https://boards-api.greenhouse.io/v1/boards/stripe/jobs")
            self.assertFalse(ok_ip)
            self.assertIn("non-public IP", reason_ip)

    def test_tier0_url_and_domain_parsing(self) -> None:
        cases = [
            ("https://boards.greenhouse.io/stripe", "greenhouse", "stripe"),
            ("https://job-boards.greenhouse.io/anthropic/jobs/123", "greenhouse", "anthropic"),
            ("https://boards.greenhouse.io/embed/job_board?for=datadog", "greenhouse", "datadog"),
            ("https://jobs.lever.co/palantir", "lever", "palantir"),
            ("https://jobs.eu.lever.co/mistral", "lever_eu", "mistral"),
            ("https://jobs.ashbyhq.com/linear", "ashby", "linear"),
            ("https://jobs.smartrecruiters.com/BoschGroup", "smartrecruiters", "BoschGroup"),
            ("https://apply.workable.com/huggingface", "workable", "huggingface"),
        ]
        for raw, exp_prov, exp_slug in cases:
            parsed = parse_company_input(raw)
            self.assertEqual(parsed.kind, "tier0_url", msg=raw)
            self.assertEqual(parsed.explicit_provider, exp_prov, msg=raw)
            self.assertEqual(parsed.explicit_slug, exp_slug, msg=raw)

        dom = parse_company_input("https://www.datadoghq.com/careers")
        self.assertEqual(dom.kind, "domain")
        self.assertEqual(dom.requested_domain, "datadoghq.com")
        self.assertEqual(dom.candidate_slugs, ("datadoghq", "datadog"))
        self.assertEqual(dom.canonical_stem, "datadog")

        self.assertEqual(strip_brand_suffixes("linearapp"), "linear")
        self.assertEqual(strip_brand_suffixes("scaleai"), "scale")
        self.assertEqual(strip_brand_suffixes("flyio"), "fly")

    def test_slug_ownership_verifier_rules(self) -> None:
        # 1. Empty 0-job board is rejected (prevents SmartRecruiters/Workable HTTP 200 false positives)
        t_stripe = parse_company_input("stripe.com")
        v_empty = verify_slug_ownership(t_stripe, ats_provider="smartrecruiters", board_slug="stripe", total_jobs=0)
        self.assertFalse(v_empty.verified)

        # 2. Short <4 char stripped slug is rejected without corroboration
        t_xai = parse_company_input("x.ai")
        v_short = verify_slug_ownership(
            t_xai, ats_provider="ashby", board_slug="x", total_jobs=15, sample_job_urls=["https://jobs.ashbyhq.com/x/1"]
        )
        self.assertFalse(v_short.verified)

        # 3. Short <4 char slug IS accepted if corroborated by absolute_url custom host
        v_short_host = verify_slug_ownership(
            t_xai, ats_provider="greenhouse", board_slug="x", total_jobs=15, sample_job_urls=["https://x.ai/careers/1"]
        )
        self.assertTrue(v_short_host.verified)
        self.assertIn("absolute_url_host", v_short_host.matched_signals)

        # 4. Suffix-stripped domain (datadoghq.com -> datadog >=4 chars) passes with absolute_url + board name
        t_dd = parse_company_input("datadoghq.com")
        v_dd = verify_slug_ownership(
            t_dd,
            ats_provider="greenhouse",
            board_slug="datadog",
            total_jobs=385,
            board_name="Datadog",
            sample_job_urls=["https://careers.datadoghq.com/detail/123"],
        )
        self.assertTrue(v_dd.verified)
        self.assertIn("absolute_url_host", v_dd.matched_signals)
        self.assertIn("board_name", v_dd.matched_signals)
        self.assertIn("slug_gte4", v_dd.matched_signals)

        # 5. Conflicting custom host is rejected
        t_apple = parse_company_input("apple.com")
        v_conflict = verify_slug_ownership(
            t_apple,
            ats_provider="greenhouse",
            board_slug="apple",
            total_jobs=10,
            sample_job_urls=["https://appleseed-bakery.com/jobs/1"],
        )
        self.assertFalse(v_conflict.verified)
        self.assertIn("conflicting_custom_domain", v_conflict.reason)

    def test_discovery_never_fetches_customer_domain_and_ranks_active_board(self) -> None:
        fetched_urls: list[str] = []
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)

        def fake_transport(url: str, headers: dict[str, str], timeout: float):
            fetched_urls.append(url)
            if "stripe.com" in url:
                raise AssertionError(f"Customer domain must NEVER be fetched: {url}")
            if "api.smartrecruiters.com/v1/companies/palantir/postings" in url:
                body = b'{"totalFound": 10, "content": [{"company": {"name": "Palantir"}, "releasedDate": "2019-02-01T10:00:00Z"}]}'
            elif "api.lever.co/v0/postings/palantir" in url:
                body = (
                    '[{"id": "j1", "hostedUrl": "https://jobs.lever.co/palantir/j1", "createdAt": '
                    + str(now_ms)
                    + "}]"
                ).encode("utf-8")
            elif "boards-api.greenhouse.io/v1/boards/ramp/jobs" in url:
                body = (
                    '{"jobs": [{"id": 1, "company_name": "RAMP", "updated_at": "'
                    + now_iso
                    + '", "absolute_url": "https://job-boards.greenhouse.io/ramp/jobs/1"}]}'
                ).encode("utf-8")
            elif "api.ashbyhq.com/posting-api/job-board/ramp" in url:
                jobs_json = ",".join(
                    f'{{"id": "a{i}", "title": "Engineer", "jobUrl": "https://jobs.ashbyhq.com/ramp/a{i}", "publishedAt": "{now_iso}", "isListed": true}}'
                    for i in range(25)
                )
                body = ('{"jobs": [' + jobs_json + "]}").encode("utf-8")
            else:
                return 404, {}, lambda n: b"", lambda: None

            pos = [0]

            def read_fn(n: int) -> bytes:
                chunk = body[pos[0] : pos[0] + n]
                pos[0] += len(chunk)
                return chunk

            return 200, {"content-type": "application/json"}, read_fn, lambda: None

        client = ATSHttpClient(transport=fake_transport, sleeper=lambda _: None)

        _, palantir_winner = discover_ats_board(client, "palantir.com")
        self.assertIsNotNone(palantir_winner)
        assert palantir_winner is not None
        self.assertEqual(palantir_winner.provider, "lever")

        _, ramp_winner = discover_ats_board(client, "ramp")
        self.assertIsNotNone(ramp_winner)
        assert ramp_winner is not None
        self.assertEqual(ramp_winner.provider, "ashby")

        self.assertTrue(all(not u.startswith("https://palantir.com") for u in fetched_urls))

    def test_redirects_disabled(self) -> None:
        def redirect_transport(url: str, headers: dict[str, str], timeout: float):
            return 302, {"location": "https://evil.example.com/secret"}, lambda n: b"", lambda: None

        client = ATSHttpClient(transport=redirect_transport)
        with self.assertRaises(RedirectBlockedError):
            client.get_json("https://boards-api.greenhouse.io/v1/boards/stripe/jobs")

    def test_recruiter_pii_stripping_preserves_tech_and_salaries(self) -> None:
        raw_obj = {
            "id": "123",
            "creator": {"name": "Jane Recruiter", "avatarUrl": "https://x/img.png"},
            "hiring_manager": "Bob Smith",
            "title": "Senior Engineer",
        }
        cleaned_obj = strip_recruiter_pii_fields(raw_obj)
        self.assertNotIn("creator", cleaned_obj)
        self.assertNotIn("hiring_manager", cleaned_obj)
        self.assertEqual(cleaned_obj["id"], "123")

        raw_text = (
            "Requirements: @angular/core, Python, salary $211,400 - $290,600. "
            "Contact jane.doe@company.com or +1 (415) 555-0199 or +49 173 6572578 or +49 711 811 35745 "
            "or https://www.linkedin.com/in/janedoe-recruiter/\n"
            "Michael Huber (Fachabteilung)"
        )
        scrubbed = sanitize_recruiter_pii_text(raw_text)
        self.assertIn("@angular/core", scrubbed)
        self.assertIn("$211,400 - $290,600", scrubbed)
        self.assertNotIn("jane.doe@company.com", scrubbed)
        self.assertNotIn("555-0199", scrubbed)
        self.assertNotIn("6572578", scrubbed)
        self.assertNotIn("811 35745", scrubbed)
        self.assertNotIn("Michael Huber", scrubbed)
        self.assertNotIn("linkedin.com/in/janedoe", scrubbed)
        self.assertIn("[REDACTED_EMAIL]", scrubbed)
        self.assertIn("[REDACTED_PHONE]", scrubbed)
        self.assertIn("[REDACTED_CONTACT]", scrubbed)
        self.assertIn("[REDACTED_PROFILE]", scrubbed)

    def test_workday_host_regex_allowlist_static_map_and_tier0_parsing(self) -> None:
        self.assertLessEqual(len(WORKDAY_TENANT_MAP), WORKDAY_MAX_TENANT_MAP_ENTRIES)
        for req_tenant, expected in {
            "nvidia": ("wd5", "NVIDIAExternalCareerSite"),
            "salesforce": ("wd12", "External_Career_Site"),
            "mastercard": ("wd1", "CorporateCareers"),
            "adobe": ("wd5", "external_experienced"),
        }.items():
            self.assertEqual(WORKDAY_TENANT_MAP.get(req_tenant), expected)

        for good_host in (
            "nvidia.wd5.myworkdayjobs.com",
            "salesforce.wd12.myworkdayjobs.com",
            "mastercard.wd1.myworkdayjobs.com",
            "adobe.wd5.myworkdayjobs.com",
            "acme-corp.wd103.myworkdayjobs.com",
        ):
            self.assertTrue(bool(WORKDAY_HOST_RE.fullmatch(good_host)), good_host)
            self.assertTrue(is_allowed_workday_host(good_host), good_host)

        for bad_host in (
            "myworkdayjobs.com",
            "evil.myworkdayjobs.com",
            "nvidia.wd.myworkdayjobs.com",
            "nvidia.wd5x.myworkdayjobs.com",
            "a.b.wd5.myworkdayjobs.com",
            "nvidia.wd5.myworkdayjobs.com.evil.com",
            "nvidia.wd5.myworkdayjobs.org",
        ):
            self.assertFalse(is_allowed_workday_host(bad_host), bad_host)
            ok, reason, _ = validate_and_resolve_ats_url(f"https://{bad_host}/wday/cxs/x/site/jobs")
            self.assertFalse(ok, bad_host)
            self.assertIn("ALLOWED_ATS_HOSTS", reason)

        # Tier-0 Workday URLs (root, locale prefix, job detail, CXS API, unmapped tenant URL, workday: prefix)
        wd_cases = [
            ("https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite", "nvidia.wd5/NVIDIAExternalCareerSite"),
            (
                "https://salesforce.wd12.myworkdayjobs.com/en-US/External_Career_Site/jobs",
                "salesforce.wd12/External_Career_Site",
            ),
            (
                "https://adobe.wd5.myworkdayjobs.com/en-US/external_experienced/job/San-Jose/Engineer_R123",
                "adobe.wd5/external_experienced",
            ),
            (
                "https://mastercard.wd1.myworkdayjobs.com/wday/cxs/mastercard/CorporateCareers/jobs",
                "mastercard.wd1/CorporateCareers",
            ),
            (
                "https://acme-corp.wd3.myworkdayjobs.com/AcmeCareers",
                "acme-corp.wd3/AcmeCareers",
            ),
            ("workday:nvidia", "nvidia.wd5/NVIDIAExternalCareerSite"),
        ]
        for raw, exp_slug in wd_cases:
            parsed = parse_company_input(raw)
            self.assertEqual(parsed.kind, "tier0_url", raw)
            self.assertEqual(parsed.explicit_provider, "workday", raw)
            self.assertEqual(parsed.explicit_slug, exp_slug, raw)

        # Malformed Workday URLs are rejected cleanly instead of falling back to customer domain stem
        for bad_url in (
            "https://evil.myworkdayjobs.com/Site",
            "https://a.b.wd5.myworkdayjobs.com/Site",
            "https://unknown.wd5.myworkdayjobs.com",
            "workday:unknowncompany",
        ):
            with self.assertRaises(ValueError, msg=bad_url):
                parse_company_input(bad_url)

        # Unmapped slug never brute-forces Workday shards/sites
        seen_urls: list[str] = []

        def recording_transport(url: str, headers: dict[str, str], timeout: float, method: str = "GET", body=None):
            seen_urls.append(url)
            return 404, {}, lambda n: b"", lambda: None

        client = ATSHttpClient(rate_limiter=PerHostRateLimiter(max_rps=1000.0), transport=recording_transport)
        _, winner = discover_ats_board(client, "unmappedf500co")
        self.assertIsNone(winner)
        self.assertFalse(any("myworkdayjobs.com" in u for u in seen_urls))


if __name__ == "__main__":
    unittest.main()
