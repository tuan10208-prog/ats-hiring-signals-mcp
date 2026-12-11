#!/usr/bin/env python3
"""Unit & adversarial 1MB performance tests for single pre-compiled lookaround tech stack regex."""

from __future__ import annotations

from pathlib import Path
import re
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.tech_stack import TECH_STACK_REGEX, extract_tech_stack, strip_social_proof_boilerplate  # noqa: E402
from src.adapters import CompanyExtractionResult  # noqa: E402
from src.signals import synthesize_company_signal  # noqa: E402


class TechStackRegexTests(unittest.TestCase):
    def test_single_compiled_regex_with_lookarounds(self) -> None:
        self.assertIsInstance(TECH_STACK_REGEX, re.Pattern)
        self.assertIn("(?<!", TECH_STACK_REGEX.pattern)
        self.assertIn("(?!", TECH_STACK_REGEX.pattern)

    def test_precision_on_punctuation_and_ambiguous_words(self) -> None:
        text = (
            "Build microservices in Python, Go, and Rust with C++20, C#, .NET Core, Node.js, Next.js, "
            "React Native, PostgreSQL, Redis, Kubernetes, Docker, AWS, GCP, CI/CD, PyTorch, CUDA, and gRPC. "
            "Note: avoid Go-to-market buzzwords, SWIFT bank wires, rust-resistant paint, and reactive sales pitches."
        )
        found = extract_tech_stack(text)
        for expected in (
            "Python",
            "Go",
            "Rust",
            "C++",
            "C#",
            ".NET",
            "Node.js",
            "Next.js",
            "React Native",
            "PostgreSQL",
            "Redis",
            "Kubernetes",
            "Docker",
            "AWS",
            "GCP",
            "CI/CD",
            "PyTorch",
            "CUDA",
            "gRPC",
        ):
            self.assertIn(expected, found)

        self.assertNotIn("Swift", found)
        self.assertNotIn("Java", found)

        # Verify JavaScript does not match Java, Go-to-market does not match Go, and spark enthusiasm does not match Spark
        self.assertEqual(extract_tech_stack("JavaScript and Go-to-market strategy over SWIFT that spark enthusiasm"), ["JavaScript"])
        self.assertEqual(extract_tech_stack("Apache Spark, Spark SQL, and Kafka"), ["Spark", "SQL", "Kafka"])
        self.assertEqual(extract_tech_stack("Visit example.net and foo.js for docs"), [])

    def test_adversarial_1mb_payloads_under_half_second(self) -> None:
        adversarial_cases = [
            ("c_plus_storm", ("c++" + "+" * 50 + " ") * 19_000),
            ("dot_net_storm", ".net." * 200_000),
            ("go_space_storm", "Go   " * 200_000),
            ("go_and_storm", "Go and go " * 100_000),
            ("prefix_near_miss", "java_script_react_next_node_py_tor " * 29_000),
            ("html_noise_1mb", "<div><span>python rust kubernetes aws gcp pytorch</span></div>" * 16_500),
            ("all_g_space_1mb", "g " * 524_288),
        ]
        for name, raw in adversarial_cases:
            payload = raw[:1_048_576]
            t0 = time.perf_counter()
            _ = extract_tech_stack(payload)
            elapsed = time.perf_counter() - t0
            self.assertLess(elapsed, 0.5, msg=f"Adversarial 1MB payload {name!r} took {elapsed:.3f}s (>=0.5s)")

    def test_company_self_exclusion_blocks_self_brand_false_positives(self) -> None:
        self.assertEqual(
            extract_tech_stack(
                "Join Anthropic to build scalable Python and Rust distributed systems at Anthropic.",
                exclude_company="Anthropic",
                exclude_slug="anthropic",
            ),
            ["Python", "Rust"],
        )
        self.assertEqual(
            extract_tech_stack(
                "At Datadog, Inc., you will write Go and Kafka pipelines for Datadog customers.",
                exclude_company="Datadog, Inc.",
                exclude_slug="datadoghq",
            ),
            ["Go", "Kafka"],
        )
        self.assertEqual(
            extract_tech_stack(
                "OpenAI is hiring a Kubernetes and PyTorch engineer to scale OpenAI clusters.",
                exclude_company="OpenAI",
                exclude_slug="openai",
            ),
            ["Kubernetes", "PyTorch"],
        )
        self.assertEqual(
            extract_tech_stack(
                "Join Hugging Face to scale PyTorch and Transformers on Hugging Face Hub.",
                exclude_company="Hugging Face",
                exclude_slug="hf",
            ),
            ["PyTorch", "Transformers"],
        )

    def test_social_proof_customer_list_boilerplate_stripping(self) -> None:
        linear_desc = (
            "Founded in 2019, Linear has become the platform of choice for more than 50,000 companies "
            "(including OpenAI, Coinbase, and Ramp) to plan, build, and ship their products.\n"
            "Requirements: TypeScript, React, Node.js, GraphQL, and PostgreSQL."
        )
        found_linear = extract_tech_stack(linear_desc, exclude_company="Linear", exclude_slug="linear")
        self.assertNotIn("OpenAI", found_linear)
        self.assertEqual(found_linear, ["TypeScript", "React", "Node.js", "GraphQL", "PostgreSQL"])

        boilerplate_variants = (
            "Trusted by 10,000+ companies (including OpenAI, Anthropic, and Datadog). Stack: Go, Redis.",
            "Backed by OpenAI Startup Fund and Databricks Ventures. Build services in Rust.",
            "Our customers include OpenAI, Snowflake, Cloudflare, and Vercel. Write Python.",
            "Work with fast-growing companies like OpenAI and Anthropic while coding TypeScript.",
        )
        for sample in boilerplate_variants:
            extracted = extract_tech_stack(sample)
            for noisy in ("OpenAI", "Anthropic", "Datadog", "Databricks", "Snowflake", "Cloudflare", "Vercel"):
                self.assertNotIn(noisy, extracted, msg=f"Leaked {noisy} from: {sample}")

        # Genuine technical LLM API integration requirements must STILL be preserved
        genuine_ai = "Integrate LLM providers (including OpenAI, Anthropic, and Vertex AI) using Python and LangChain."
        self.assertEqual(
            extract_tech_stack(genuine_ai),
            ["LLM", "OpenAI", "Anthropic", "Vertex AI", "Python", "LangChain"],
        )
        self.assertIn("Rust", extract_tech_stack(strip_social_proof_boilerplate("Microservices powered by Rust and Kafka.")))

    def test_ai_ml_signal_only_triggers_on_technical_or_product_roles(self) -> None:
        sales_jobs = [
            {
                "job_uid": "greenhouse:acme:1",
                "title": "Account Executive, Enterprise",
                "department": "Sales",
                "team": "Enterprise",
                "location": "New York, NY",
                "workplace_type": "onsite",
                "seniority": "mid",
                "tech_stack": ["LLM", "RAG"],
                "compensation": {},
                "published_at": "2026-12-10T00:00:00Z",
            },
            {
                "job_uid": "greenhouse:acme:2",
                "title": "3P Revenue Accounting & Reporting",
                "department": "Finance",
                "team": "Accounting",
                "location": "San Francisco, CA",
                "workplace_type": "hybrid",
                "seniority": "senior",
                "tech_stack": ["LLM"],
                "compensation": {},
                "published_at": "2026-12-10T00:00:00Z",
            },
        ]
        res_sales = CompanyExtractionResult(
            input_raw="acme",
            status="extracted",
            ats_provider="greenhouse",
            board_slug="acme",
            board_name="Acme",
            total_open_roles=2,
            matched_jobs_total=2,
            jobs=sales_jobs,
        )
        sig_sales = synthesize_company_signal(res_sales)
        assert sig_sales is not None
        self.assertFalse(
            any("Active AI/ML engineering demand" in s for s in sig_sales["strategic_signals"]),
            sig_sales["strategic_signals"],
        )

        eng_jobs = [
            {
                **sales_jobs[0],
                "job_uid": "greenhouse:acme:3",
                "title": "Staff Machine Learning Engineer",
                "department": "Engineering",
                "tech_stack": ["PyTorch", "CUDA"],
            }
        ]
        res_eng = CompanyExtractionResult(
            input_raw="acme",
            status="extracted",
            ats_provider="greenhouse",
            board_slug="acme",
            board_name="Acme",
            total_open_roles=1,
            matched_jobs_total=1,
            jobs=eng_jobs,
        )
        sig_eng = synthesize_company_signal(res_eng)
        assert sig_eng is not None
        self.assertTrue(any("Active AI/ML engineering demand" in s for s in sig_eng["strategic_signals"]))


if __name__ == "__main__":
    unittest.main()
