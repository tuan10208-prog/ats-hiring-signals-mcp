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

from src.tech_stack import TECH_STACK_REGEX, extract_tech_stack  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
