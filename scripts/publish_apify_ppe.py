#!/usr/bin/env python3
"""Apify Store Pay-Per-Event (PPE) publisher, bundle validator, and pre-public smoke-run gate.

Default mode is ``--dry-run`` (zero external network calls). Passing ``--execute`` pushes
SOURCE_FILES, builds the Actor, configures PPE pricing (``apify-actor-start`` $0.00005
synthetic, ``job_extracted`` $0.002 primary, ``company_signal_synthesized`` $0.01), runs a
smoke test requiring ``status == "SUCCEEDED"`` and ``dataset > 0``, and only then enables
``isPublic=True`` when ``--make-public`` is specified.
"""

from __future__ import annotations

import argparse
import ast
from datetime import datetime, timedelta, timezone
import fnmatch
import json
import os
from pathlib import Path
import sys
import tomllib
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

DEFAULT_CATEGORIES = ["JOBS", "LEAD_GENERATION", "MCP_SERVERS"]
DEFAULT_SMOKE_INPUT: dict[str, Any] = {
    "companies": ["linear"],
    "maxJobsPerCompany": 5,
    "includeHiringSignals": True,
}
EXPECTED_REMOTE_URL = "https://mcp.apify.com?tools=aurelia-labs/ats-hiring-signals-mcp"
EXPECTED_SERVER_NAME = "io.github.tuan10208-prog/ats-hiring-signals-mcp"
EXPECTED_ICON_URL = "https://raw.githubusercontent.com/tuan10208-prog/ats-hiring-signals-mcp/main/assets/icon.png"

_IGNORED_DIR_NAMES = frozenset(
    {
        ".git",
        ".venv",
        "__pycache__",
        ".pytest_cache",
        "snapshots",
        "storage",
        "apify_storage",
        "evidence",
    }
)
_IGNORED_FILE_NAMES = frozenset(
    {
        ".env",
        "COMMERCIAL_VIABILITY_AUDIT.json",
        "WAR_ROOM_SPEC.md",
        "WAR_ROOM_SPEC_*.md",
        "WAR_ROOM_SPEC_actor2-standby-multitenant-20261212.md",
    }
)


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _first_two_readme_desc_lines(readme_text: str) -> list[str]:
    """Return the first two non-empty lines following the top H1 heading."""
    lines = readme_text.splitlines()
    after_h1 = False
    desc_lines: list[str] = []
    for raw in lines:
        stripped = raw.strip()
        if not after_h1:
            if stripped.startswith("# "):
                after_h1 = True
            continue
        if not stripped or stripped == "---":
            if desc_lines:
                break
            continue
        desc_lines.append(stripped)
        if len(desc_lines) == 2:
            break
    return desc_lines


def _finds_manual_apify_start_charge(src_dir: Path) -> list[str]:
    """Return any source locations that manually pass 'apify-actor-start' to charge()."""
    violations: list[str] = []
    if not src_dir.is_dir():
        return violations
    for py_file in sorted(src_dir.rglob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            func_name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if func_name not in ("charge", "_charge_before_push"):
                continue
            for arg in list(node.args) + [kw.value for kw in node.keywords]:
                if isinstance(arg, ast.Constant) and arg.value == "apify-actor-start":
                    violations.append(f"{py_file.relative_to(src_dir.parent)}:{node.lineno}")
    return violations


def validate_publish_bundle(root: Path) -> list[str]:
    """Validate all Actor, PPE, GitHub OIDC, and MCP Registry manifest invariants."""
    errors: list[str] = []

    actor_path = root / ".actor" / "actor.json"
    input_path = root / ".actor" / "input_schema.json"
    output_path = root / ".actor" / "output_schema.json"
    ppe_path = root / ".actor" / "pay_per_event.json"
    smoke_path = root / ".actor" / "smoke_input.json"
    standby_policy_path = root / ".actor" / "standby_policy.json"
    license_path = root / "LICENSE"
    readme_path = root / "README.md"
    req_path = root / "requirements.txt"
    icon_path = root / "assets" / "icon.png"
    server_path = root / "server.json"
    pyproject_path = root / "pyproject.toml"
    workflow_path = root / "templates" / "github-workflows" / "publish-mcp.yml"

    for required in (
        actor_path,
        input_path,
        output_path,
        ppe_path,
        smoke_path,
        standby_policy_path,
        license_path,
        readme_path,
        req_path,
        icon_path,
        server_path,
        pyproject_path,
        workflow_path,
    ):
        if not required.is_file():
            errors.append(f"Missing required manifest: {required.relative_to(root)}")
    if errors:
        return errors

    actor_cfg = _load_json(actor_path)
    title = str(actor_cfg.get("title") or "")
    if not title or len(title) > 63:
        errors.append(f"actor.json title must be 1..63 chars (got {len(title)})")
    if actor_cfg.get("output") != "./output_schema.json":
        errors.append("actor.json output must be './output_schema.json'")
    if actor_cfg.get("usesStandbyMode") is not True:
        errors.append("actor.json must enable usesStandbyMode=true for Standby MCP")
    if actor_cfg.get("webServerMcpPath") != "/mcp":
        errors.append("actor.json webServerMcpPath must be '/mcp'")
    if actor_cfg.get("categories") != DEFAULT_CATEGORIES:
        errors.append(f"actor.json categories must be {DEFAULT_CATEGORIES!r}")
    mem_mb = (actor_cfg.get("defaultRunOptions") or {}).get("memoryMbytes")
    if mem_mb != 512:
        errors.append(f"actor.json defaultRunOptions.memoryMbytes must be 512 (got {mem_mb!r})")
    raw_actor_desc = str(actor_cfg.get("description") or "").strip()
    if not raw_actor_desc or len(raw_actor_desc) > 270 or raw_actor_desc.endswith(","):
        errors.append(f"actor.json description must be 1..270 chars without trailing comma (got {len(raw_actor_desc)})")
    actor_desc = raw_actor_desc.lower()
    if "onlynewjobs" not in actor_desc or "jobs" not in actor_desc or "hiring signals" not in actor_desc:
        errors.append("actor.json description must highlight onlyNewJobs -> ATS jobs + hiring signals")

    seo_title = str(actor_cfg.get("seoTitle") or "").strip()
    if not seo_title or len(seo_title) > 60:
        errors.append(f"actor.json seoTitle must be 1..60 chars (got {len(seo_title)})")
    seo_desc = str(actor_cfg.get("seoDescription") or "").strip()
    if not seo_desc or len(seo_desc) > 155 or seo_desc.endswith(","):
        errors.append(f"actor.json seoDescription must be 1..155 chars without trailing comma (got {len(seo_desc)})")

    input_cfg = _load_json(input_path)
    if "companies" not in (input_cfg.get("properties") or {}) or "companies" not in (input_cfg.get("required") or []):
        errors.append("input_schema.json must require 'companies'")

    smoke_cfg = _load_json(smoke_path)
    smoke_companies = smoke_cfg.get("companies") if isinstance(smoke_cfg, dict) else None
    if not isinstance(smoke_companies, list) or not smoke_companies:
        errors.append(".actor/smoke_input.json must specify a non-empty 'companies' array")

    sp_cfg = _load_json(standby_policy_path)
    if sp_cfg.get("tenancy") != "MULTI_TENANT":
        errors.append("standby_policy.json tenancy must be 'MULTI_TENANT'")
    if sp_cfg.get("memoryMbytes") != 512:
        errors.append("standby_policy.json memoryMbytes must be 512")
    if sp_cfg.get("idleTimeoutSecs") != 30:
        errors.append("standby_policy.json idleTimeoutSecs must be 30")
    if sp_cfg.get("disableStandbyFieldsOverride") is not True:
        errors.append("standby_policy.json disableStandbyFieldsOverride must be true")
    if sp_cfg.get("shouldPassActorInput") is not False:
        errors.append("standby_policy.json shouldPassActorInput must be false")
    desired_req = sp_cfg.get("desiredRequestsPerActorRun")
    max_req = sp_cfg.get("maxRequestsPerActorRun")
    if not isinstance(desired_req, int) or not isinstance(max_req, int) or desired_req < 1 or max_req < desired_req:
        errors.append("standby_policy.json desiredRequestsPerActorRun/maxRequestsPerActorRun invalid")
    sp_smoke = sp_cfg.get("smoke_call") or {}
    sp_args = sp_smoke.get("arguments") if isinstance(sp_smoke, dict) else {}
    sp_max_jobs = sp_args.get("maxJobsPerCompany") if isinstance(sp_args, dict) else None
    if (
        not isinstance(sp_smoke, dict)
        or sp_smoke.get("tool") != "extract_ats_hiring_signals"
        or not isinstance(sp_args, dict)
        or not sp_args.get("companies")
        or not isinstance(sp_max_jobs, int)
        or not (1 <= sp_max_jobs <= 10)
    ):
        errors.append("standby_policy.json smoke_call must call extract_ats_hiring_signals with maxJobsPerCompany 1..10")

    if "apify>=4.3.0,<5" not in req_path.read_text(encoding="utf-8"):
        errors.append("requirements.txt must pin 'apify>=4.3.0,<5'")
    if not icon_path.read_bytes().startswith(b"\x89PNG"):
        errors.append("assets/icon.png must be a valid PNG image")

    license_text = license_path.read_text(encoding="utf-8")
    if "MIT License" not in license_text or "tuan10208-prog" not in license_text:
        errors.append("LICENSE must be MIT License with Copyright 2026 tuan10208-prog")

    output_cfg = _load_json(output_path)
    if output_cfg.get("actorOutputSchemaVersion") != 1:
        errors.append("output_schema.json must declare actorOutputSchemaVersion=1")
    for prop in ("results", "companySignalsJson", "hiringSignalsReport"):
        if prop not in (output_cfg.get("properties") or {}):
            errors.append(f"output_schema.json missing property {prop!r}")

    ppe_cfg = _load_json(ppe_path)
    start_ev = ppe_cfg.get("apify-actor-start") or {}
    if start_ev.get("eventPriceUsd") != 0.00005 or start_ev.get("isOneTimeEvent") is not True:
        errors.append("pay_per_event.json apify-actor-start must have eventPriceUsd=0.00005 and isOneTimeEvent=true")
    job_ev = ppe_cfg.get("job_extracted") or {}
    if job_ev.get("eventPriceUsd") != 0.002 or job_ev.get("isPrimaryEvent") is not True:
        errors.append("pay_per_event.json job_extracted must have eventPriceUsd=0.002 and isPrimaryEvent=true")
    sig_ev = ppe_cfg.get("company_signal_synthesized") or {}
    if sig_ev.get("eventPriceUsd") != 0.01 or sig_ev.get("isPrimaryEvent") is not False:
        errors.append("pay_per_event.json company_signal_synthesized must have eventPriceUsd=0.01 and isPrimaryEvent=false")

    manual_start = _finds_manual_apify_start_charge(root / "src")
    if manual_start:
        errors.append(f"src must never manually charge apify-actor-start: {manual_start}")

    readme_text = readme_path.read_text(encoding="utf-8")
    if "](LICENSE)" in readme_text or "](./" in readme_text:
        errors.append("README.md must use absolute GitHub URLs (never ](LICENSE) or ](./)")
    h1_idx = next((i for i, ln in enumerate(readme_text.splitlines()) if ln.strip().startswith("# ")), -1)
    icon_idx = next((i for i, ln in enumerate(readme_text.splitlines()) if EXPECTED_ICON_URL in ln), -1)
    if icon_idx < 0 or h1_idx < 0 or icon_idx >= h1_idx:
        errors.append("README.md must place the absolute raw assets/icon.png URL above the '# H1' heading")
    desc_lines = _first_two_readme_desc_lines(readme_text)
    if len(desc_lines) < 2:
        errors.append("README.md must have >=2 description lines immediately below H1")
    else:
        combined_top2 = " ".join(desc_lines).lower()
        if "watchlist" not in combined_top2 or "new" not in combined_top2 or "hiring signals" not in combined_top2:
            errors.append("README.md first 2 lines must highlight company watchlist -> new jobs + hiring signals")

    server_cfg = _load_json(server_path)
    pyproject = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    if server_cfg.get("name") != EXPECTED_SERVER_NAME:
        errors.append(f"server.json name must be {EXPECTED_SERVER_NAME!r}")
    if len(str(server_cfg.get("description") or "")) > 100:
        errors.append("server.json description exceeds 100 chars")
    if server_cfg.get("version") != (pyproject.get("project") or {}).get("version"):
        errors.append("server.json version must match pyproject.toml project.version")
    remotes = server_cfg.get("remotes") or []
    if {"type": "streamable-http", "url": EXPECTED_REMOTE_URL} not in remotes:
        errors.append(f"server.json remotes must include streamable-http URL {EXPECTED_REMOTE_URL!r}")

    wf_text = workflow_path.read_text(encoding="utf-8")
    for snippet in ("id-token: write", "mcp-publisher validate server.json", "mcp-publisher login github-oidc", "mcp-publisher publish server.json"):
        if snippet not in wf_text:
            errors.append(f"publish-mcp.yml missing required step/permission {snippet!r}")

    return errors


def collect_actor_source_files(root: Path) -> list[dict[str, str]]:
    """Collect clean UTF-8 Actor source files for Apify SOURCE_FILES deployment."""
    files: list[dict[str, str]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_DIR_NAMES)
        for fname in sorted(filenames):
            if (
                fname in _IGNORED_FILE_NAMES
                or any(fnmatch.fnmatchcase(fname, pat) for pat in _IGNORED_FILE_NAMES if "*" in pat)
                or fname.endswith(".pyc")
                or (fname.startswith("WAR_ROOM_SPEC") and fname.endswith(".md"))
            ):
                continue
            full = Path(dirpath) / fname
            rel = full.relative_to(root).as_posix()
            try:
                content = full.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            files.append({"name": rel, "format": "TEXT", "content": content})
    files.sort(key=lambda item: item["name"])
    return files


def build_ppe_pricing_info(
    ppe_manifest: dict[str, Any],
    *,
    effective_at: str | None = None,
    include_synthetic_start: bool = True,
) -> dict[str, Any]:
    """Construct and validate an Apify PAY_PER_EVENT pricingInfos entry."""
    ts = effective_at or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    events: dict[str, dict[str, Any]] = {}
    for event_name, raw_cfg in ppe_manifest.items():
        if not include_synthetic_start and event_name.startswith("apify-"):
            continue
        events[event_name] = {
            "eventTitle": str(raw_cfg["eventTitle"]),
            "eventDescription": str(raw_cfg["eventDescription"]),
            "eventPriceUsd": float(raw_cfg["eventPriceUsd"]),
            "isPrimaryEvent": bool(raw_cfg.get("isPrimaryEvent", False)),
            "isOneTimeEvent": bool(raw_cfg.get("isOneTimeEvent", False)),
        }

    record: dict[str, Any] = {
        "pricingModel": "PAY_PER_EVENT",
        "apifyMarginPercentage": 0.2,
        "createdAt": ts,
        "startedAt": ts,
        "minimalMaxTotalChargeUsd": 0,
        "isPPEPlatformUsagePaidByUser": False,
        "pricingPerEvent": {
            "actorChargeEvents": events,
        },
    }

    try:
        from apify_client._models import UpdateActorRequest

        UpdateActorRequest.model_validate({"pricingInfos": [record]})
    except ImportError:
        pass
    return record


def _load_smoke_input(root: Path) -> dict[str, Any]:
    smoke_path = root / ".actor" / "smoke_input.json"
    if smoke_path.is_file():
        data = _load_json(smoke_path)
        if isinstance(data, dict) and data.get("companies"):
            return data
    return dict(DEFAULT_SMOKE_INPUT)


def build_actor_payloads(root: Path, *, categories: list[str] | None = None) -> dict[str, Any]:
    """Assemble validated Apify Actor create/update, PPE, and example run payloads."""
    actor_cfg = _load_json(root / ".actor" / "actor.json")
    ppe_cfg = _load_json(root / ".actor" / "pay_per_event.json")
    smoke_input = _load_smoke_input(root)
    ver_num = str(actor_cfg.get("version") or "1.0")
    build_tag = str(actor_cfg.get("buildTag") or "latest")
    run_opts = actor_cfg.get("defaultRunOptions") or {}
    source_files = collect_actor_source_files(root)

    version_spec = {
        "versionNumber": ver_num,
        "sourceType": "SOURCE_FILES",
        "buildTag": build_tag,
        "sourceFiles": source_files,
    }
    pricing_info = build_ppe_pricing_info(ppe_cfg, include_synthetic_start=True)
    return {
        "name": str(actor_cfg["name"]),
        "title": str(actor_cfg["title"]),
        "description": str(actor_cfg["description"]),
        "seo_title": str(actor_cfg.get("seoTitle") or ""),
        "seo_description": str(actor_cfg.get("seoDescription") or ""),
        "version_number": ver_num,
        "build_tag": build_tag,
        "categories": categories or list(actor_cfg.get("categories") or DEFAULT_CATEGORIES),
        "uses_standby_mode": bool(actor_cfg.get("usesStandbyMode", True)),
        "web_server_mcp_path": str(actor_cfg.get("webServerMcpPath") or "/mcp"),
        "default_run_build": str(run_opts.get("build") or build_tag),
        "default_run_memory_mbytes": int(run_opts.get("memoryMbytes") or 512),
        "default_run_timeout": timedelta(seconds=int(run_opts.get("timeoutSecs") or 900)),
        "example_run_input_body": json.dumps(smoke_input, indent=2),
        "example_run_input_content_type": "application/json; charset=utf-8",
        "smoke_input": smoke_input,
        "versions": [version_spec],
        "pricing_info": pricing_info,
        "ppe_manifest": ppe_cfg,
    }


def _apply_ppe_pricing(actor_client: Any, ppe_manifest: dict[str, Any]) -> list[str]:
    """Apply PPE pricing, gracefully handling platform-managed apify-actor-start constraints."""
    full_pricing = build_ppe_pricing_info(ppe_manifest, include_synthetic_start=True)
    try:
        actor_client.update(pricing_infos=[full_pricing])
        return []
    except Exception as exc:
        msg = str(exc).lower()
        if "cannot-add-apify-events-to-ppe-actor" not in msg and "apify-actor-start" not in msg:
            raise
        custom_only = build_ppe_pricing_info(ppe_manifest, include_synthetic_start=False)
        actor_client.update(pricing_infos=[custom_only])
        return [
            "Platform rejected direct creation of synthetic 'apify-actor-start' via API; "
            "custom events applied cleanly. Confirm 'apify-actor-start' = $0.00005 in Apify Console Monetization if needed."
        ]


def publish_actor(
    root: Path,
    *,
    client: Any,
    namespace: str = "aurelia-labs",
    make_public: bool = False,
    categories: list[str] | None = None,
    smoke_input: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Validate, upload SOURCE_FILES, build, apply PPE pricing, smoke-test, and optionally publish publicly."""
    errors = validate_publish_bundle(root)
    if errors:
        raise ValueError("Publish validation failed:\n- " + "\n- ".join(errors))

    payloads = build_actor_payloads(root, categories=categories)
    actor_slug = f"{namespace}/{payloads['name']}"
    actor_client = client.actor(actor_slug)
    existing = actor_client.get()

    common_meta: dict[str, Any] = {
        "title": payloads["title"],
        "description": payloads["description"],
        "categories": payloads["categories"],
        "versions": payloads["versions"],
        "uses_standby_mode": payloads["uses_standby_mode"],
        "web_server_mcp_path": payloads["web_server_mcp_path"],
        "default_run_build": payloads["default_run_build"],
        "default_run_memory_mbytes": payloads["default_run_memory_mbytes"],
        "default_run_timeout": payloads["default_run_timeout"],
        "example_run_input_body": payloads["example_run_input_body"],
        "example_run_input_content_type": payloads["example_run_input_content_type"],
    }
    if payloads.get("seo_title"):
        common_meta["seo_title"] = payloads["seo_title"]
    if payloads.get("seo_description"):
        common_meta["seo_description"] = payloads["seo_description"]

    if existing is None:
        created = client.actors().create(name=payloads["name"], is_public=False, **common_meta)
        actor_id = created["id"]
        actor_client = client.actor(actor_id)
    else:
        actor_id = existing["id"]
        actor_client.update(is_public=bool(existing.get("isPublic", False)), **common_meta)

    build = actor_client.build(version_number=payloads["version_number"], wait_for_finish=300)
    if not build or build.get("status") != "SUCCEEDED":
        raise RuntimeError(f"Actor build did not succeed: {build}")

    if existing is None:
        warnings = _apply_ppe_pricing(actor_client, payloads["ppe_manifest"])
    else:
        # Never resend pricingInfos when updating an existing Actor (avoids Apify 14-day monetization lock).
        warnings = [
            "Skipped pricingInfos update on existing Actor to preserve active PPE pricing and avoid 14-day lock."
        ]

    run = actor_client.call(
        run_input=smoke_input or payloads["smoke_input"],
        build=payloads["build_tag"],
        memory_mbytes=payloads["default_run_memory_mbytes"],
        max_total_charge_usd=0.05,
    )
    if not run or run.get("status") != "SUCCEEDED":
        raise RuntimeError(f"Pre-public smoke run failed (must SUCCEED before isPublic): {run}")

    dataset_id = run.get("defaultDatasetId")
    if not dataset_id:
        raise RuntimeError(f"Smoke run missing defaultDatasetId: {run}")
    items_page = client.dataset(dataset_id).list_items(limit=10)
    items = getattr(items_page, "items", None)
    if items is None and isinstance(items_page, dict):
        items = items_page.get("items", [])
    item_count = len(items or [])
    if item_count <= 0:
        raise RuntimeError("Pre-public smoke run produced 0 dataset items (must be > 0 before isPublic)")

    is_public = bool((existing or {}).get("isPublic", False))
    if make_public:
        updated = actor_client.update(is_public=True)
        is_public = bool(updated.get("isPublic", True)) if isinstance(updated, dict) else True

    return {
        "actor_id": actor_id,
        "actor_slug": actor_slug,
        "build_id": build.get("id"),
        "build_status": build.get("status"),
        "run_id": run.get("id"),
        "run_status": run.get("status"),
        "dataset_id": dataset_id,
        "dataset_items_checked": item_count,
        "is_public": is_public,
        "warnings": warnings,
    }


def _resolve_token(token_arg: str, auth_json_arg: str) -> str:
    if token_arg.strip():
        return token_arg.strip()
    env_token = (os.environ.get("APIFY_TOKEN") or "").strip()
    if env_token:
        return env_token
    if auth_json_arg.strip():
        auth_data = _load_json(Path(auth_json_arg.strip()))
        tok = str(auth_data.get("token") or "").strip()
        if tok:
            return tok
    raise RuntimeError("Apify API token required via --token, APIFY_TOKEN, or --auth-json")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate and publish ats-hiring-signals-mcp to Apify Store with PPE pricing.")
    parser.add_argument("--root", default=str(ROOT), help="Workspace root directory")
    parser.add_argument("--namespace", default="aurelia-labs", help="Apify Store namespace/username")
    parser.add_argument("--execute", action="store_true", help="Actually execute Apify API upload, build, PPE setup, and smoke run")
    parser.add_argument("--dry-run", action="store_true", help="Validate bundle and print sanitized payloads without network calls (default)")
    parser.add_argument("--make-public", action="store_true", help="Set isPublic=True ONLY after smoke run SUCCEEDED and dataset > 0")
    parser.add_argument("--token", default="", help="Explicit Apify API token (or set APIFY_TOKEN)")
    parser.add_argument("--auth-json", default="", help="Optional explicit path to Apify auth.json for operator runs")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    errors = validate_publish_bundle(root)
    if errors:
        print(json.dumps({"ok": False, "errors": errors}, indent=2, ensure_ascii=False), file=sys.stderr)
        return 1

    if not args.execute or args.dry_run:
        payloads = build_actor_payloads(root)
        summary = {
            "ok": True,
            "mode": "dry_run",
            "actor_slug": f"{args.namespace}/{payloads['name']}",
            "title": payloads["title"],
            "title_length": len(payloads["title"]),
            "categories": payloads["categories"],
            "uses_standby_mode": payloads["uses_standby_mode"],
            "web_server_mcp_path": payloads["web_server_mcp_path"],
            "memory_mbytes": payloads["default_run_memory_mbytes"],
            "source_files_count": len(payloads["versions"][0]["sourceFiles"]),
            "pricing_info": payloads["pricing_info"],
            "smoke_input": payloads["smoke_input"],
            "make_public_requested": bool(args.make_public),
        }
        print(json.dumps(summary, indent=2, ensure_ascii=False))
        return 0

    from apify_client import ApifyClient

    token = _resolve_token(args.token, args.auth_json)
    client = ApifyClient(token=token)
    result = publish_actor(root, client=client, namespace=args.namespace, make_public=args.make_public)
    print(json.dumps({"ok": True, "mode": "executed", **result}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
