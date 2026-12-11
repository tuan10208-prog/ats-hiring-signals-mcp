#!/usr/bin/env python3
"""Company-level Hiring Signals synthesis and Markdown/JSON deliverable builders."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
import json
import re
from typing import Any

from .adapters import CompanyExtractionResult, _parse_iso_or_epoch_ts
from .tech_stack import TECH_CATEGORIES

_NON_TECHNICAL_ROLE_TITLE_RE = re.compile(
    r"\b(?:"
    r"account\s+executive|account\s+manager|sales\s+development|business\s+development|"
    r"sales\s+representative|sales\s+manager|sales\s+director|regional\s+sales|enterprise\s+sales|"
    r"sdr|bdr|accountant|accounting|controller|tax\b|payroll|treasury|auditor|bookkeeper|"
    r"recruiter|recruiting|talent\s+acquisition|sourcer|people\s+partner|hrbp|human\s+resources|"
    r"general\s+counsel|legal\s+counsel|counsel|paralegal|attorney|compliance\s+officer|"
    r"executive\s+assistant|administrative|office\s+manager|receptionist|workplace\s+coordinator|"
    r"customer\s+support|customer\s+care|onboarding\s+specialist|renewals?|collections|"
    r"copywriter|social\s+media|public\s+relations|communications\s+manager|events\s+manager|"
    r"field\s+marketing|brand\s+marketing|partner\s+manager|channel\s+sales|alliances"
    r")\b",
    re.IGNORECASE,
)

_TECHNICAL_OR_PRODUCT_TITLE_RE = re.compile(
    r"\b(?:"
    r"engineer|engineering|developer|architect|scientist|research|researcher|"
    r"machine\s+learning|deep\s+learning|computer\s+vision|nlp|mlops|llmops|"
    r"data\s+analyst|analytics\s+engineer|business\s+intelligence|bi\s+analyst|product\s+analyst|"
    r"research\s+analyst|security\s+analyst|quant(?:itative)?|statistician|"
    r"product\s+manager|product\s+management|product\s+lead|head\s+of\s+product|vp\s+(?:of\s+)?product|"
    r"technical\s+program|tpm|devops|sre|site\s+reliability|cybersecurity|infosec|"
    r"security\s+engineer|infrastructure|platform|systems|backend|front[- ]?end|full[- ]?stack|"
    r"software|firmware|embedded|hardware|silicon|kernel|compiler|robotics|autonomy|cto|ciso"
    r")\b",
    re.IGNORECASE,
)

_NON_TECHNICAL_DEPT_RE = re.compile(
    r"\b(?:"
    r"sales|finance|accounting|legal|human\s+resources|hr\b|people|talent|recruiting|"
    r"administrative|facilities|real\s+estate|workplace|communications|public\s+relations|"
    r"marketing|customer\s+success|customer\s+support"
    r")\b",
    re.IGNORECASE,
)

_TECHNICAL_OR_PRODUCT_DEPT_RE = re.compile(
    r"\b(?:"
    r"engineering|r&d|research|data|machine\s+learning|artificial\s+intelligence|"
    r"product|technology|information\s+technology|it\b|security|infosec|infrastructure|"
    r"platform|architecture|science|robotics|hardware|software"
    r")\b",
    re.IGNORECASE,
)

_AI_TITLE_KEYWORD_RE = re.compile(
    r"\b(?:machine\s+learning|ml|artificial\s+intelligence|ai|deep\s+learning|llm|llms|genai|generative\s+ai|computer\s+vision|nlp)\b",
    re.IGNORECASE,
)


def is_technical_or_product_role(job: Mapping[str, Any]) -> bool:
    """Return True iff the job is an engineering, data, research, security, IT, or product role."""
    title = str(job.get("title") or "").strip()
    dept_team = f"{job.get('department') or ''} {job.get('team') or ''}".strip()
    if _NON_TECHNICAL_ROLE_TITLE_RE.search(title):
        return False
    if _TECHNICAL_OR_PRODUCT_TITLE_RE.search(title):
        return True
    if dept_team and _NON_TECHNICAL_DEPT_RE.search(dept_team):
        return False
    if dept_team and _TECHNICAL_OR_PRODUCT_DEPT_RE.search(dept_team):
        return True
    return False


def synthesize_company_signal(
    result: CompanyExtractionResult,
    jobs_override: list[dict[str, Any]] | None = None,
    *,
    previous_job_count: int | None = None,
    only_new_jobs: bool = False,
) -> dict[str, Any] | None:
    """Synthesize structured hiring signals for a company with >=1 extracted jobs.

    Returns `None` if zero jobs were extracted or no meaningful signal attributes exist.
    """
    jobs = jobs_override if jobs_override is not None else result.jobs
    if not jobs:
        return None

    total_extracted = len(jobs)
    now = datetime.now(timezone.utc)

    # Department velocity (prefer full board counts when available, fallback to extracted jobs).
    dept_counter: Counter[str] = Counter()
    if result.board_department_counts and not jobs_override:
        dept_counter.update(result.board_department_counts)
    else:
        for job in jobs:
            dept = str(job.get("department") or "").strip() or "Unspecified"
            dept_counter[dept] += 1

    dept_base = max(1, sum(dept_counter.values()))
    department_velocity = [
        {
            "department": dept,
            "open_roles": count,
            "share_pct": round((count / dept_base) * 100.0, 1),
        }
        for dept, count in dept_counter.most_common(10)
    ]

    # Seniority & location & workplace mix from extracted jobs.
    seniority_counter: Counter[str] = Counter()
    location_counter: Counter[str] = Counter()
    wp_counter: Counter[str] = Counter()
    tech_counter: Counter[str] = Counter()
    cat_counter: Counter[str] = Counter()

    comp_jobs = 0
    equity_jobs = 0
    sample_bands: list[str] = []
    seen_bands: set[str] = set()
    posted_7d = 0
    posted_30d = 0
    latest_dt: datetime | None = None
    new_jobs_count = 0
    tech_role_ai_mentions = 0
    tech_role_ai_jobs = 0

    for job in jobs:
        if job.get("is_new") is True:
            new_jobs_count += 1
        sen = str(job.get("seniority") or "unspecified")
        seniority_counter[sen] += 1

        loc = str(job.get("location") or "").strip()
        if loc:
            location_counter[loc] += 1

        wp = str(job.get("workplace_type") or "unspecified")
        wp_counter[wp] += 1

        is_tech_role = is_technical_or_product_role(job)
        job_ai_hits = 0
        for tech in job.get("tech_stack") or []:
            tech_counter[str(tech)] += 1
            cat = TECH_CATEGORIES.get(str(tech), "other")
            cat_counter[cat] += 1
            if cat == "ai_ml" and is_tech_role:
                job_ai_hits += 1
        if is_tech_role and job_ai_hits == 0 and _AI_TITLE_KEYWORD_RE.search(str(job.get("title") or "")):
            job_ai_hits = 1
        if job_ai_hits > 0:
            tech_role_ai_mentions += job_ai_hits
            tech_role_ai_jobs += 1

        comp = job.get("compensation")
        if isinstance(comp, dict) and comp:
            comp_jobs += 1
            if comp.get("has_equity"):
                equity_jobs += 1
            summary = str(comp.get("summary") or "").strip()
            if not summary and (comp.get("min_salary") or comp.get("max_salary")):
                cur = str(comp.get("currency") or "USD")
                lo = comp.get("min_salary")
                hi = comp.get("max_salary")
                summary = f"{cur} {lo:,}-{hi:,}" if isinstance(lo, (int, float)) and isinstance(hi, (int, float)) else f"{cur} {lo or hi}"
            if summary and summary not in seen_bands and len(sample_bands) < 5:
                seen_bands.add(summary)
                sample_bands.append(summary)

        dt = _parse_iso_or_epoch_ts(job.get("published_at") or job.get("updated_at"))
        if dt is not None:
            if latest_dt is None or dt > latest_dt:
                latest_dt = dt
            age = now - dt
            if age <= timedelta(days=7):
                posted_7d += 1
            if age <= timedelta(days=30):
                posted_30d += 1

    # Prefer full-board workplace distribution when available and unfiltered.
    wp_source = result.board_workplace_counts if (result.board_workplace_counts and not jobs_override) else dict(wp_counter)
    wp_total = max(1, sum(wp_source.values()))
    remote_hybrid_count = int(wp_source.get("remote", 0)) + int(wp_source.get("hybrid", 0))
    workplace_mix = {
        "counts": {k: int(v) for k, v in sorted(wp_source.items())},
        "remote_or_hybrid_pct": round((remote_hybrid_count / wp_total) * 100.0, 1),
    }

    top_tech_stack = [
        {
            "technology": tech,
            "category": TECH_CATEGORIES.get(tech, "other"),
            "mentions": cnt,
            "share_pct": round((cnt / total_extracted) * 100.0, 1),
        }
        for tech, cnt in tech_counter.most_common(20)
    ]

    top_locations = [
        {"location": loc, "count": cnt}
        for loc, cnt in location_counter.most_common(10)
    ]

    seniority_mix = {
        k: {"count": v, "share_pct": round((v / total_extracted) * 100.0, 1)}
        for k, v in seniority_counter.most_common()
    }

    compensation_coverage = {
        "jobs_with_compensation": comp_jobs,
        "coverage_pct": round((comp_jobs / total_extracted) * 100.0, 1),
        "equity_mentions": equity_jobs,
        "sample_bands": sample_bands,
    }

    posting_velocity = {
        "posted_last_7d": posted_7d,
        "posted_last_30d": posted_30d,
        "latest_published_at": latest_dt.isoformat().replace("+00:00", "Z") if latest_dt else "",
    }

    # Build grounded strategic signals strictly from observed counts.
    strategic_signals: list[str] = []
    if department_velocity:
        top_dept = department_velocity[0]
        strategic_signals.append(
            f"Primary hiring focus: {top_dept['department']} ({top_dept['open_roles']} roles, {top_dept['share_pct']}% of board)"
        )
    if top_tech_stack:
        top3 = ", ".join(f"{t['technology']} ({t['mentions']})" for t in top_tech_stack[:4])
        strategic_signals.append(f"Top detected tech stack: {top3}")
    if tech_role_ai_mentions > 0:
        strategic_signals.append(
            f"Active AI/ML engineering demand ({tech_role_ai_mentions} skill mentions across {tech_role_ai_jobs}/{total_extracted} jobs)"
        )
    if remote_hybrid_count > 0:
        strategic_signals.append(
            f"Flexible workplace footprint: {workplace_mix['remote_or_hybrid_pct']}% remote/hybrid"
        )
    if comp_jobs > 0:
        strategic_signals.append(
            f"Pay transparency: {comp_jobs}/{total_extracted} extracted roles ({compensation_coverage['coverage_pct']}%) disclose compensation"
        )
    if posted_7d > 0:
        strategic_signals.append(f"Recent hiring momentum: {posted_7d} extracted roles posted/updated in the last 7 days")
    if previous_job_count is not None:
        delta = result.total_open_roles - previous_job_count
        strategic_signals.append(f"Board headcount delta vs previous snapshot: {delta:+d} open roles")

    net_delta = (result.total_open_roles - previous_job_count) if previous_job_count is not None else None
    return {
        "record_type": "company_signal",
        "company": result.board_name or result.board_slug,
        "input_company": result.input_raw,
        "ats_provider": result.ats_provider,
        "board_slug": result.board_slug,
        "board_url": result.board_url,
        "source_url": result.board_url,
        "synthesized_at": now.isoformat().replace("+00:00", "Z"),
        "total_open_roles": result.total_open_roles,
        "extracted_jobs_count": total_extracted,
        "new_jobs_count": total_extracted if (only_new_jobs and new_jobs_count == 0 and any(j.get("is_new") for j in jobs)) else (new_jobs_count if only_new_jobs or any("is_new" in j for j in jobs) else None),
        "previous_open_roles": previous_job_count,
        "net_open_roles_delta": net_delta,
        "department_velocity": department_velocity,
        "seniority_mix": seniority_mix,
        "workplace_mix": workplace_mix,
        "top_locations": top_locations,
        "top_tech_stack": top_tech_stack,
        "category_stack_counts": dict(cat_counter),
        "compensation_coverage": compensation_coverage,
        "posting_velocity": posting_velocity,
        "strategic_signals": strategic_signals,
    }


def is_non_empty_signal(signal: dict[str, Any] | None) -> bool:
    """Billing guard: company_signal_synthesized is only valid when >=1 job & non-empty signals exist."""
    if not isinstance(signal, dict):
        return False
    if int(signal.get("extracted_jobs_count") or 0) < 1:
        return False
    return bool(
        signal.get("department_velocity")
        or signal.get("top_tech_stack")
        or signal.get("strategic_signals")
        or signal.get("seniority_mix")
    )


def build_kv_company_signals_json(signals: list[dict[str, Any]]) -> str:
    """Serialize billed company hiring signals as clean JSON for KV Store export."""
    return json.dumps(
        {
            "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "companies_count": len(signals),
            "signals": signals,
        },
        ensure_ascii=False,
        indent=2,
    )


def build_kv_hiring_signals_report_md(
    signals: list[dict[str, Any]],
    pushed_jobs: list[dict[str, Any]],
    *,
    monitor_key: str,
) -> str:
    """Generate executive Markdown summary report from billed company signals and jobs."""
    lines: list[str] = [
        "# ATS Hiring Signals & Tech Stack Radar Report",
        "",
        f"- **Monitor Key:** `{monitor_key}`",
        f"- **Companies Analyzed:** {len(signals)}",
        f"- **Jobs Extracted:** {len(pushed_jobs)}",
        "",
    ]
    if not signals:
        lines.append("_No company hiring signals synthesized in this run._")
        return "\n".join(lines) + "\n"

    lines.extend(
        [
            "| Company | ATS | Open Roles | Extracted | Remote/Hybrid | Top Department | Top Tech Stack |",
            "|---|---|---:|---:|---:|---|---|",
        ]
    )
    for sig in signals:
        top_dept = (sig.get("department_velocity") or [{}])[0].get("department", "-")
        top_tech = ", ".join(t.get("technology", "") for t in (sig.get("top_tech_stack") or [])[:4]) or "-"
        rh_pct = (sig.get("workplace_mix") or {}).get("remote_or_hybrid_pct", 0.0)
        lines.append(
            f"| {sig.get('company')} | `{sig.get('ats_provider')}` | {sig.get('total_open_roles', 0)} | "
            f"{sig.get('extracted_jobs_count', 0)} | {rh_pct}% | {top_dept} | {top_tech} |"
        )

    lines.append("")
    for sig in signals:
        lines.append(f"## {sig.get('company')} (`{sig.get('ats_provider')}/{sig.get('board_slug')}`)")
        lines.append(f"- **Board URL:** {sig.get('board_url')}")
        for bullet in sig.get("strategic_signals") or []:
            lines.append(f"- {bullet}")
        comp = sig.get("compensation_coverage") or {}
        if comp.get("sample_bands"):
            lines.append(f"- **Sample Compensation Bands:** {', '.join(comp['sample_bands'])}")
        lines.append("")

    return "\n".join(lines)
