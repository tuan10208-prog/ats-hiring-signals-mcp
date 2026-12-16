#!/usr/bin/env python3
"""Unit tests for JSON-RPC 2.0 MCP server and Apify/MCP Registry manifests."""

from __future__ import annotations

import json
from pathlib import Path
import sys
import tomllib
import unittest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.http_client import ATSHttpClient, PerHostRateLimiter  # noqa: E402
from src.mcp_server import handle_mcp_request  # noqa: E402


class McpAndManifestTests(unittest.TestCase):
    def test_actor_json_title_and_output_schema_invariants(self) -> None:
        actor_json = json.loads((ROOT / ".actor" / "actor.json").read_text(encoding="utf-8"))
        self.assertEqual(actor_json["title"], "ATS Jobs Scraper: Greenhouse, Lever, Ashby & Workday MCP")
        self.assertLessEqual(len(actor_json["title"]), 63, "Apify title must be <= 63 chars")
        self.assertEqual(actor_json["name"], "ats-hiring-signals-mcp")
        self.assertEqual(actor_json["categories"], ["JOBS", "LEAD_GENERATION", "MCP_SERVERS"])
        self.assertIs(actor_json["usesStandbyMode"], True)
        self.assertEqual(actor_json["webServerMcpPath"], "/mcp")
        self.assertEqual(actor_json["version"], "1.1")
        self.assertEqual(actor_json["defaultRunOptions"]["memoryMbytes"], 512)
        self.assertEqual(actor_json["input"], "./input_schema.json")
        self.assertEqual(actor_json["output"], "./output_schema.json")
        self.assertLessEqual(len(actor_json["description"]), 270)
        self.assertFalse(actor_json["description"].rstrip().endswith(","))
        self.assertIn("onlynewjobs", actor_json["description"].lower())
        self.assertIn("hiring signals", actor_json["description"].lower())
        self.assertLessEqual(len(actor_json["seoTitle"]), 60)
        self.assertGreater(len(actor_json["seoTitle"]), 10)
        self.assertLessEqual(len(actor_json["seoDescription"]), 155)
        self.assertFalse(actor_json["seoDescription"].rstrip().endswith(","))

        readme_text = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("](LICENSE)", readme_text)
        self.assertNotIn("](./", readme_text)
        self.assertIn(
            "https://raw.githubusercontent.com/tuan10208-prog/ats-hiring-signals-mcp/main/assets/icon.png",
            readme_text,
        )
        self.assertIn("https://github.com/tuan10208-prog/ats-hiring-signals-mcp/blob/main/LICENSE", readme_text)
        self.assertIn(
            "https://github.com/tuan10208-prog/ats-hiring-signals-mcp/blob/main/templates/github-workflows/publish-mcp.yml",
            readme_text,
        )
        self.assertIn("(https://apify.com/aurelia-labs/ats-hiring-signals-mcp)", readme_text)

        req_txt = (ROOT / "requirements.txt").read_text(encoding="utf-8")
        self.assertIn("apify>=4.3.0,<5", req_txt)
        icon_path = ROOT / "assets" / "icon.png"
        self.assertTrue(icon_path.is_file())
        self.assertTrue(icon_path.read_bytes().startswith(b"\x89PNG"))

        input_schema = json.loads((ROOT / ".actor" / "input_schema.json").read_text(encoding="utf-8"))
        for req_prop in (
            "companies",
            "onlyNewJobs",
            "maxJobsPerCompany",
            "includeHiringSignals",
            "departmentFilter",
            "keywordFilter",
        ):
            self.assertIn(req_prop, input_schema["properties"])

        output_schema = json.loads((ROOT / ".actor" / "output_schema.json").read_text(encoding="utf-8"))
        self.assertEqual(output_schema["actorOutputSchemaVersion"], 1)
        self.assertIn("results", output_schema["properties"])
        self.assertIn("companySignalsJson", output_schema["properties"])
        self.assertIn("hiringSignalsReport", output_schema["properties"])

        ppe = json.loads((ROOT / ".actor" / "pay_per_event.json").read_text(encoding="utf-8"))
        self.assertEqual(ppe["apify-actor-start"]["eventPriceUsd"], 0.00005)
        self.assertTrue(ppe["apify-actor-start"]["isOneTimeEvent"])
        self.assertEqual(ppe["job_extracted"]["eventPriceUsd"], 0.002)
        self.assertTrue(ppe["job_extracted"]["isPrimaryEvent"])
        self.assertEqual(ppe["company_signal_synthesized"]["eventPriceUsd"], 0.01)
        self.assertFalse(ppe["company_signal_synthesized"]["isPrimaryEvent"])

        dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8")
        self.assertIn(".venv/", dockerignore)
        self.assertIn(".git/", dockerignore)
        self.assertIn("evidence/", dockerignore)

        license_text = (ROOT / "LICENSE").read_text(encoding="utf-8")
        self.assertIn("MIT License", license_text)
        self.assertIn("Copyright (c) 2026 tuan10208-prog", license_text)

        smoke_input = json.loads((ROOT / ".actor" / "smoke_input.json").read_text(encoding="utf-8"))
        self.assertEqual(len(smoke_input["companies"]), 1)
        self.assertIn(smoke_input["companies"][0], input_schema["properties"]["companies"]["prefill"])
        self.assertLessEqual(smoke_input["maxJobsPerCompany"], 10)

    def test_server_json_matches_pyproject_and_mcp_server(self) -> None:
        server_json = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
        pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        init_resp = handle_mcp_request({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
        assert init_resp is not None
        self.assertEqual(server_json["version"], pyproject["project"]["version"])
        self.assertEqual(server_json["version"], init_resp["result"]["serverInfo"]["version"])
        self.assertEqual(server_json["version"], "1.1.0")
        self.assertEqual(server_json["name"], "io.github.tuan10208-prog/ats-hiring-signals-mcp")
        self.assertLessEqual(len(server_json["description"]), 100)
        self.assertEqual(
            server_json["remotes"],
            [{"type": "streamable-http", "url": "https://mcp.apify.com?tools=aurelia-labs/ats-hiring-signals-mcp"}],
        )

    def test_mcp_stdio_tools_list_and_call(self) -> None:
        list_resp = handle_mcp_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert list_resp is not None
        tool_names = [t["name"] for t in list_resp["result"]["tools"]]
        self.assertIn("extract_ats_hiring_signals", tool_names)
        self.assertIn("discover_company_ats", tool_names)

        def mock_transport(url: str, headers: dict[str, str], timeout: float):
            if "api.ashbyhq.com/posting-api/job-board/linear" in url:
                body = json.dumps(
                    {
                        "jobs": [
                            {
                                "id": "j1",
                                "title": "Product Engineer",
                                "department": "Product",
                                "team": "Core",
                                "location": "Remote",
                                "isListed": True,
                                "isRemote": True,
                                "publishedAt": "2026-12-09T00:00:00Z",
                                "jobUrl": "https://jobs.ashbyhq.com/linear/j1",
                                "descriptionPlain": "TypeScript, React, GraphQL",
                            }
                        ]
                    }
                ).encode("utf-8")
                pos = [0]

                def read_fn(n: int) -> bytes:
                    out = body[pos[0] : pos[0] + n]
                    pos[0] += len(out)
                    return out

                return 200, {}, read_fn, lambda: None
            return 404, {}, lambda n: b"", lambda: None

        client = ATSHttpClient(rate_limiter=PerHostRateLimiter(max_rps=1000.0), transport=mock_transport)
        call_resp = handle_mcp_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "extract_ats_hiring_signals", "arguments": {"companies": ["linear"]}},
            },
            client=client,
        )
        assert call_resp is not None
        self.assertFalse(call_resp["result"]["isError"])
        payload = json.loads(call_resp["result"]["content"][0]["text"])
        self.assertEqual(payload["companies"][0]["ats_provider"], "ashby")
        self.assertEqual(len(payload["companies"][0]["jobs"]), 1)
        self.assertIn("hiring_signal", payload["companies"][0])

    def test_mcp_discover_and_extract_workday_tenant(self) -> None:
        def wd_transport(url: str, headers: dict[str, str], timeout: float, method: str = "GET", body=None):
            if url == "https://adobe.wd5.myworkdayjobs.com/wday/cxs/adobe/external_experienced/jobs" and method == "POST":
                payload = {
                    "total": 1,
                    "jobPostings": [
                        {
                            "title": "Senior Rust Engineer",
                            "externalPath": "/job/San-Jose/Senior-Rust-Engineer_R999",
                            "locationsText": "San Jose, CA",
                            "postedOn": "Posted Today",
                        }
                    ],
                }
            elif url == "https://adobe.wd5.myworkdayjobs.com/wday/cxs/adobe/external_experienced/job/San-Jose/Senior-Rust-Engineer_R999":
                payload = {
                    "jobPostingInfo": {
                        "title": "Senior Rust Engineer",
                        "jobReqId": "R999",
                        "location": "San Jose, CA",
                        "postedOn": "Posted Today",
                        "jobDescription": "<p>Rust and TypeScript systems</p>",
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
        disc_resp = handle_mcp_request(
            {"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "discover_company_ats", "arguments": {"company": "adobe"}}},
            client=client,
        )
        assert disc_resp is not None
        disc_payload = json.loads(disc_resp["result"]["content"][0]["text"])
        self.assertTrue(disc_payload["found"])
        self.assertEqual(disc_payload["ats_provider"], "workday")
        self.assertEqual(disc_payload["board_slug"], "adobe.wd5/external_experienced")

        ext_resp = handle_mcp_request(
            {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "extract_ats_hiring_signals", "arguments": {"companies": ["adobe"]}}},
            client=client,
        )
        assert ext_resp is not None
        ext_payload = json.loads(ext_resp["result"]["content"][0]["text"])
        self.assertEqual(ext_payload["companies"][0]["ats_provider"], "workday")
        self.assertEqual(ext_payload["companies"][0]["jobs"][0]["id"], "R999")
        self.assertIn("Rust", ext_payload["companies"][0]["jobs"][0]["tech_stack"])

    def test_dataset_schema_overview_matches_real_job_and_signal_keys(self) -> None:
        from src.adapters import CompanyExtractionResult, _build_job_record
        from src.signals import synthesize_company_signal

        actor_json = json.loads((ROOT / ".actor" / "actor.json").read_text(encoding="utf-8"))
        self.assertEqual((actor_json.get("storages") or {}).get("dataset"), "./dataset_schema.json")
        ds_path = ROOT / ".actor" / "dataset_schema.json"
        self.assertTrue(ds_path.is_file())
        ds = json.loads(ds_path.read_text(encoding="utf-8"))
        self.assertEqual(ds.get("actorSpecification"), 1)

        overview = (ds.get("views") or {}).get("overview") or {}
        fields = (overview.get("transformation") or {}).get("fields") or []
        self.assertTrue(6 <= len(fields) <= 8)
        display = overview.get("display") or {}
        self.assertEqual(display.get("component"), "table")
        props = display.get("properties") or {}
        schema_props = (ds.get("fields") or {}).get("properties") or {}

        sample_job = _build_job_record(
            ats_provider="ashby",
            board_slug="linear",
            raw_id="j1",
            company="Linear",
            title="Product Engineer",
            department="Product",
            team="Core",
            location="Remote",
            workplace_type="remote",
            employment_type="FullTime",
            published_at="2026-12-09T00:00:00Z",
            updated_at="2026-12-09T00:00:00Z",
            source_url="https://jobs.ashbyhq.com/linear/j1",
            apply_url="https://jobs.ashbyhq.com/linear/j1/application",
            description_text="Python and TypeScript",
        )
        sample_signal = synthesize_company_signal(
            CompanyExtractionResult(
                input_raw="linear",
                status="extracted",
                ats_provider="ashby",
                board_slug="linear",
                board_name="Linear",
                board_url="https://jobs.ashbyhq.com/linear",
                total_open_roles=1,
                matched_jobs_total=1,
                jobs=[sample_job],
            )
        )
        assert sample_signal is not None
        for col in fields:
            self.assertIn(col, sample_job)
            self.assertIn(col, schema_props)
            self.assertIn(col, props)
            self.assertTrue(props[col].get("label"))
            self.assertIn(props[col].get("format"), {"text", "link", "number", "boolean", "array"})
        for k in sample_signal:
            self.assertIn(k, schema_props)

    def test_deterministic_mcpb_build_allowlist_and_server_json_sha256(self) -> None:
        import io
        import zipfile
        from scripts.build_mcpb import FIXED_TIMESTAMP, build_mcpb_bytes

        bytes_a, files_a, sha_a = build_mcpb_bytes(ROOT)
        bytes_b, files_b, sha_b = build_mcpb_bytes(ROOT)
        self.assertEqual(sha_a, sha_b)
        self.assertEqual(bytes_a, bytes_b)
        self.assertEqual(files_a, files_b)

        with zipfile.ZipFile(io.BytesIO(bytes_a), "r") as zf:
            infos = zf.infolist()
            names = [info.filename for info in infos]
            self.assertTrue(all(info.date_time == FIXED_TIMESTAMP for info in infos))
            for req in ("manifest.json", "LICENSE", "README.md", "pyproject.toml", "requirements.txt", "assets/icon.png", "src/mcp_server.py"):
                self.assertIn(req, names)
            for forbidden in (".env", "server.json", "WAR_ROOM_SPEC", ".git/", ".venv/", "tests/", "dist/"):
                self.assertFalse(any(forbidden in n for n in names), msg=f"Unexpected {forbidden} in .mcpb: {names}")
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            self.assertEqual(manifest["manifest_version"], "0.4")
            self.assertEqual(manifest["version"], "1.1.0")
            self.assertEqual(manifest["server"]["type"], "uv")
            self.assertEqual(manifest["server"]["entry_point"], "src/mcp_server.py")
            tool_names = [t["name"] for t in manifest["tools"]]
            self.assertEqual(tool_names, ["extract_ats_hiring_signals", "discover_company_ats"])

        server_cfg = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
        self.assertEqual(server_cfg["version"], "1.1.0")
        self.assertEqual(server_cfg["packages"][0]["registryType"], "mcpb")
        self.assertEqual(server_cfg["packages"][0]["fileSha256"], sha_a)
        self.assertEqual(server_cfg["icons"][0]["sizes"], ["512x512"])


if __name__ == "__main__":
    unittest.main()
