#!/usr/bin/env python3
"""Live smoke test against real public ATS boards. Writes a JSON evidence artifact (counts, timing, RSS, gates).

Usage:  python scripts/smoke_live.py [--out evidence/smoke_live.json] [companies ...]
Performs only the same public GET requests as the product itself (allowlisted ATS hosts, <= 2 req/s/host).
"""

from __future__ import annotations

import argparse
import ctypes
from ctypes import wintypes
import json
from pathlib import Path
import re
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.adapters import extract_company_jobs  # noqa: E402
from src.http_client import ATSHttpClient  # noqa: E402
from src.main import _snapshot_payload  # noqa: E402
from src.signals import is_non_empty_signal, synthesize_company_signal  # noqa: E402

DEFAULT_COMPANIES = [
    "stripe", "anthropic", "linear", "palantir", "huggingface",
    "datadog", "openai", "notion", "ramp", "BoschGroup",
]
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def _rss_mb() -> float:
    """Current working set in MB (Windows via psapi; falls back to resource on POSIX)."""
    if sys.platform == "win32":
        class PMC(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                (n, ctypes.c_size_t)
                for n in (
                    "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage",
                    "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage",
                )
            ]

        pmc = PMC()
        pmc.cb = ctypes.sizeof(PMC)
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
        psapi.GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb)
        return pmc.WorkingSetSize / (1024 * 1024)
    import resource

    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def _snapshot_loss_check(client: ATSHttpClient, company: str) -> dict[str, object]:
    """Live proof of the onlyNewJobs invariant: run 1 (max 3) then run 2 (max 500) must cover the whole board."""
    seen: list[str] = []
    delivered: set[str] = set()
    runs = []
    for max_jobs in (3, 500):
        res = extract_company_jobs(client, company, max_jobs_per_company=max_jobs, only_new_jobs=True, seen_job_ids=set(seen))
        uids = [j["job_uid"] for j in res.jobs]
        delivered.update(uids)
        seen = _snapshot_payload(res, prev_seen_ids=seen, pushed_jobs=res.jobs)["seen_job_ids"]
        runs.append({"max_jobs": max_jobs, "returned": len(uids), "seen_after": len(seen), "board_total": res.total_open_roles})
    return {"company": company, "runs": runs, "delivered_distinct": len(delivered), "board_total": runs[-1]["board_total"]}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("companies", nargs="*", default=DEFAULT_COMPANIES)
    ap.add_argument("--out", default=str(ROOT / "evidence" / "smoke_live.json"))
    ap.add_argument("--max-jobs", type=int, default=50)
    args = ap.parse_args()

    client = ATSHttpClient()
    rss_start = _rss_mb()
    peak = rss_start
    t_all = time.monotonic()
    rows = []
    for comp in args.companies:
        t0 = time.monotonic()
        res = extract_company_jobs(client, comp, max_jobs_per_company=args.max_jobs)
        elapsed = time.monotonic() - t0
        sig = synthesize_company_signal(res) if res.jobs else None
        blob = json.dumps(res.jobs, ensure_ascii=False)
        rss = _rss_mb()
        peak = max(peak, rss)
        rows.append(
            {
                "company": comp,
                "status": res.status,
                "ats_provider": res.ats_provider,
                "board_slug": res.board_slug,
                "total_open_roles": res.total_open_roles,
                "jobs_returned": len(res.jobs),
                "all_have_source_url": all(bool(j.get("source_url")) for j in res.jobs),
                "jobs_with_tech_stack": sum(1 for j in res.jobs if j.get("tech_stack")),
                "email_leaks": len(EMAIL_RE.findall(blob)),
                "signal_non_empty": bool(is_non_empty_signal(sig)),
                "large_board_gated": res.large_board_gated,
                "deadline_reached": res.deadline_reached,
                "error": res.error,
                "elapsed_s": round(elapsed, 2),
                "rss_mb_after": round(rss, 1),
            }
        )
        print(f"{comp:14s} {res.status:16s} {res.ats_provider or '-':16s} jobs={len(res.jobs):3d}/{res.total_open_roles:<5d} {elapsed:6.2f}s rss={rss:6.1f}MB", flush=True)

    loss_check = _snapshot_loss_check(client, "linear")
    ok_rows = [r for r in rows if r["status"] == "extracted"]
    report = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "companies_tested": len(rows),
        "companies_extracted": len(ok_rows),
        "providers_seen": sorted({r["ats_provider"] for r in ok_rows}),
        "total_elapsed_s_incl_snapshot_check": round(time.monotonic() - t_all, 2),
        "rss_mb_start": round(rss_start, 1),
        "rss_mb_peak": round(peak, 1),
        "large_boards_gated": sum(1 for r in rows if r["large_board_gated"]),
        "total_email_leaks": sum(r["email_leaks"] for r in rows),
        "rows": rows,
        "onlynewjobs_loss_check_live": loss_check,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "rows"}, indent=2))
    return 0 if len(ok_rows) >= 10 and not report["total_email_leaks"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
