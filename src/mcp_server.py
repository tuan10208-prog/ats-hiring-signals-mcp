#!/usr/bin/env python3
"""JSON-RPC 2.0 Stdio MCP Server for ATS Hiring Signals & Tech Stack Radar.

Allows Claude Desktop, Cursor, Windsurf, Antigravity, Glama, and n8n MCP clients to discover
company ATS boards (Greenhouse, Lever US/EU, Ashby, SmartRecruiters, Workable, Workday CXS), extract clean
PII-scrubbed job postings, detect tech stacks, and synthesize hiring signals locally over stdio.
"""

from __future__ import annotations

import json
import sys
import time
from typing import Any

from . import __version__
from .adapters import (
    DEFAULT_MAX_JOBS_PER_COMPANY,
    MAX_JOBS_PER_COMPANY,
    board_web_url,
    coerce_max_jobs,
    discover_ats_board,
    extract_company_jobs,
)
from .http_client import ATSHttpClient
from .signals import is_non_empty_signal, synthesize_company_signal

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "extract_ats_hiring_signals",
        "description": (
            "Discover company ATS boards (Greenhouse, Lever US/EU, Ashby, SmartRecruiters, Workable, Workday CXS) via "
            "Tier-0/Tier-2 allowlisted APIs, extract normalized PII-scrubbed jobs with tech stack detection, "
            "and synthesize company hiring signals (department velocity, seniority, remote ratio, compensation)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "companies": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Company domains, ATS board URLs, or slugs/mapped Workday tenants (e.g. ['stripe', 'linear.app', 'https://jobs.lever.co/palantir', 'nvidia'])",
                },
                "maxJobsPerCompany": {
                    "type": "integer",
                    "default": DEFAULT_MAX_JOBS_PER_COMPANY,
                    "minimum": 1,
                    "maximum": MAX_JOBS_PER_COMPANY,
                },
                "includeHiringSignals": {"type": "boolean", "default": True},
                "departmentFilter": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "keywordFilter": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "includeWorkableDetails": {"type": "boolean", "default": True},
            },
            "required": ["companies"],
        },
    },
    {
        "name": "discover_company_ats",
        "description": (
            "Verify and identify which ATS provider (Greenhouse, Lever US/EU, Ashby, SmartRecruiters, Workable, Workday CXS) "
            "hosts a company's public job board via SlugOwnershipVerifier without fetching the customer domain."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "company": {"type": "string", "description": "Domain, ATS URL, or slug"},
            },
            "required": ["company"],
        },
    },
]
MCP_TIME_BUDGET_SECS = 55.0  # per tools/call; slow boards return a partial result (deadline_reached) instead of hanging


class _RpcError(Exception):
    """Raised inside request handling to produce a JSON-RPC error response."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _error_response(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _ok_response(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _text_result(payload: dict[str, Any]) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}], "isError": False}


def _arg_bool(args: dict[str, Any], name: str, default: bool | None) -> bool | None:
    raw = args.get(name)
    if raw is None:
        return default
    if not isinstance(raw, bool):
        raise _RpcError(-32602, f"Invalid argument {name}: expected boolean")
    return raw


def _arg_str_list(args: dict[str, Any], name: str) -> list[str] | None:
    raw = args.get(name)
    if raw is None:
        return None
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list) and all(isinstance(x, str) for x in raw):
        return list(raw)
    raise _RpcError(-32602, f"Invalid argument {name}: expected array of strings")


def _arg_companies(args: dict[str, Any]) -> list[str]:
    raw = args.get("companies")
    if isinstance(raw, str):
        items: list[Any] = [raw]
    elif isinstance(raw, list):
        if not all(isinstance(x, str) for x in raw):
            raise _RpcError(-32602, "Invalid argument companies: expected array of strings")
        items = raw
    elif raw is None:
        items = []
    else:
        raise _RpcError(-32602, "Invalid argument companies: expected array of strings")
    companies = [x.strip() for x in items if x.strip()]
    if not companies:
        raise _RpcError(-32602, "Missing required argument: companies")
    return companies


def _call_extract(args: dict[str, Any], http_client: ATSHttpClient) -> dict[str, Any]:
    companies = _arg_companies(args)
    try:
        max_jobs = coerce_max_jobs(args.get("maxJobsPerCompany"))
    except ValueError as exc:
        raise _RpcError(-32602, f"Invalid argument maxJobsPerCompany: {exc}") from exc
    inc_signals = _arg_bool(args, "includeHiringSignals", True)
    inc_wk = _arg_bool(args, "includeWorkableDetails", None)
    dept_filter = _arg_str_list(args, "departmentFilter")
    kw_filter = _arg_str_list(args, "keywordFilter")
    deadline = time.monotonic() + MCP_TIME_BUDGET_SECS

    out_companies: list[dict[str, Any]] = []
    for comp in companies:
        try:
            res = extract_company_jobs(
                http_client,
                comp,
                max_jobs_per_company=max_jobs,
                department_filter=dept_filter,
                keyword_filter=kw_filter,
                include_workable_details=inc_wk,
                deadline=deadline,
            )
        except Exception as exc:  # noqa: BLE001 - one bad company must not sink the whole call
            out_companies.append({"company": comp, "status": "error", "error": f"{type(exc).__name__}: {exc}", "jobs": []})
            continue
        entry: dict[str, Any] = {
            "company": res.board_name or comp,
            "status": res.status,
            "ats_provider": res.ats_provider,
            "board_slug": res.board_slug,
            "board_url": res.board_url,
            "total_open_roles": res.total_open_roles,
            "jobs": res.jobs,
        }
        if res.deadline_reached:
            entry["deadline_reached"] = True
        if inc_signals and res.jobs:
            sig = synthesize_company_signal(res)
            if is_non_empty_signal(sig):
                entry["hiring_signal"] = sig
        if res.error:
            entry["error"] = res.error
        out_companies.append(entry)
    return _text_result({"companies": out_companies})


def _call_discover(args: dict[str, Any], http_client: ATSHttpClient) -> dict[str, Any]:
    raw_company = args.get("company")
    if raw_company is not None and not isinstance(raw_company, str):
        raise _RpcError(-32602, "Invalid argument company: expected string")
    company = (raw_company or "").strip()
    if not company:
        raise _RpcError(-32602, "Missing required argument: company")
    try:
        target, winner = discover_ats_board(http_client, company)
    except ValueError as exc:
        payload: dict[str, Any] = {"company": company, "found": False, "error": str(exc)}
    else:
        if winner is None:
            payload = {"company": company, "kind": target.kind, "found": False}
        else:
            payload = {
                "company": company,
                "kind": target.kind,
                "found": True,
                "ats_provider": winner.provider,
                "board_slug": winner.slug,
                "board_name": winner.board_name,
                "board_url": board_web_url(winner.provider, winner.slug),
                "total_open_roles": winner.total_jobs,
                "ownership_verified": winner.ownership.verified,
                "ownership_signals": list(winner.ownership.matched_signals),
            }
    return _text_result(payload)


def _dispatch(method: str, params: Any, client: ATSHttpClient | None) -> dict[str, Any]:
    if method == "initialize":
        return {
            "protocolVersion": "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "ats-hiring-signals-mcp", "version": __version__},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": MCP_TOOLS}
    if method == "tools/call":
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise _RpcError(-32602, "Invalid params: expected object")
        tname = params.get("name")
        if not isinstance(tname, str) or not tname:
            raise _RpcError(-32602, "Invalid params: missing tool name")
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            raise _RpcError(-32602, "Invalid params: arguments must be an object")
        if tname not in ("extract_ats_hiring_signals", "discover_company_ats"):
            raise _RpcError(-32602, f"Unknown tool: {tname}")
        http_client = client or ATSHttpClient()
        if tname == "extract_ats_hiring_signals":
            return _call_extract(args, http_client)
        return _call_discover(args, http_client)
    raise _RpcError(-32601, f"Method not found: {method}")


def handle_mcp_request(
    req: Any,
    *,
    client: ATSHttpClient | None = None,
) -> dict[str, Any] | None:
    """Handle one JSON-RPC message. Never raises; returns None for notifications (messages without ``id``)."""
    if not isinstance(req, dict):
        return _error_response(None, -32600, "Invalid Request")
    if "id" not in req:
        # Notifications never get a reply (JSON-RPC 2.0 section 4.1), even when malformed or unknown.
        return None
    req_id = req.get("id")
    method = req.get("method")

    try:
        if not isinstance(method, str) or not method:
            raise _RpcError(-32600, "Invalid Request: missing method")
        return _ok_response(req_id, _dispatch(method, req.get("params"), client))
    except _RpcError as exc:
        return _error_response(req_id, exc.code, exc.message)
    except Exception as exc:  # noqa: BLE001 - the stdio loop must survive any handler bug
        return _error_response(req_id, -32603, f"Internal error: {type(exc).__name__}: {exc}")


def process_line(line: str, *, client: ATSHttpClient | None = None) -> str | None:
    """Parse one stdio line and return the serialized JSON-RPC reply (or None when no reply is due)."""
    try:
        req = json.loads(line)
    except json.JSONDecodeError:
        return json.dumps(_error_response(None, -32700, "Parse error"))
    if isinstance(req, list):
        return json.dumps(_error_response(None, -32600, "Invalid Request: batches are not supported"))
    resp = handle_mcp_request(req, client=client)
    return None if resp is None else json.dumps(resp, ensure_ascii=False)


def main() -> int:
    # JSON-RPC payloads are UTF-8; never depend on the Windows console code page (cp1252 would crash on non-Latin text).
    for stream in (sys.stdin, sys.stdout):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8")
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        out = process_line(line)
        if out is not None:
            sys.stdout.write(out + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
