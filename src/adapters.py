#!/usr/bin/env python3
"""6 ATS Adapters (Greenhouse, Lever US/EU, Ashby, SmartRecruiters, Workable, Workday CXS) & Discovery."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import gc
import html
from html.parser import HTMLParser
import os
import re
import time
from typing import Any
import urllib.parse

from .http_client import ATSHttpClient, ATSHttpError, LARGE_PAYLOAD_BYTES
from .security import (
    ParsedCompanyInput,
    OwnershipVerification,
    format_workday_board_slug,
    is_allowed_workday_host,
    parse_company_input,
    parse_workday_board_slug,
    resolve_workday_tenant,
    sanitize_recruiter_pii_text,
    strip_recruiter_pii_fields,
    verify_slug_ownership,
)
from .tech_stack import extract_tech_stack

MAX_JOBS_PER_COMPANY = 500
DEFAULT_MAX_JOBS_PER_COMPANY = 50
SMARTRECRUITERS_PAGE_SIZE = 100
SMARTRECRUITERS_MAX_LIST_PAGES = 20
SMARTRECRUITERS_DETAIL_WORKERS = 6
WORKDAY_PAGE_SIZE = 20
WORKDAY_MAX_LIST_PAGES = 50
WORKDAY_MAX_OFFSET = 2000
WORKDAY_REQUEST_DELAY_SECS = 0.5
DESCRIPTION_TEXT_CAP_CHARS = 8000


def coerce_max_jobs(raw: Any, *, default: int = DEFAULT_MAX_JOBS_PER_COMPANY) -> int:
    """Validate and clamp a user-supplied maxJobsPerCompany value into [1, MAX_JOBS_PER_COMPANY].

    ``None``/empty -> ``default``. Integral floats and numeric strings are accepted. Booleans, fractions,
    NaN/inf and non-numeric strings raise ``ValueError`` so callers can report invalid params.
    """
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return max(1, min(default, MAX_JOBS_PER_COMPANY))
    if isinstance(raw, bool):
        raise ValueError("maxJobsPerCompany must be an integer, not a boolean")
    value: int
    if isinstance(raw, int):
        value = raw
    elif isinstance(raw, float):
        if raw != raw or raw in (float("inf"), float("-inf")) or raw != int(raw):
            raise ValueError("maxJobsPerCompany must be a whole number")
        value = int(raw)
    elif isinstance(raw, str):
        try:
            value = int(raw.strip())
        except ValueError as exc:
            raise ValueError(f"maxJobsPerCompany must be an integer, got {raw!r}") from exc
    else:
        raise ValueError(f"maxJobsPerCompany must be an integer, got {type(raw).__name__}")
    return max(1, min(value, MAX_JOBS_PER_COMPANY))

_TIER2_PROVIDER_ORDER: tuple[str, ...] = (
    "greenhouse",
    "ashby",
    "lever",
    "lever_eu",
    "smartrecruiters",
    "workable",
    "workday",
)


class _TextExtractorHTMLParser(HTMLParser):
    """Lightweight streaming HTML-to-text converter preserving logical paragraph/list breaks."""

    _BLOCK_TAGS = frozenset({"p", "div", "li", "br", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low in ("script", "style", "noscript"):
            self._skip_depth += 1
            return
        if self._skip_depth == 0 and low in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low in ("script", "style", "noscript"):
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if self._skip_depth == 0 and low in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0 and data:
            self._parts.append(data)

    def get_text(self) -> str:
        joined = "".join(self._parts)
        joined = joined.replace("\xa0", " ")
        joined = re.sub(r"[ \t\r\f\v]+", " ", joined)
        joined = re.sub(r"\n[ \t]*\n+", "\n", joined)
        return joined.strip()


def html_to_clean_text(raw_html: str, *, unescape_first: bool = False) -> str:
    """Convert raw or entity-escaped HTML into clean, PII-scrubbed text."""
    if not raw_html or not isinstance(raw_html, str):
        return ""
    text = html.unescape(raw_html) if unescape_first else raw_html
    parser = _TextExtractorHTMLParser()
    try:
        parser.feed(text)
        parser.close()
        out = parser.get_text()
    except Exception:
        out = re.sub(r"<[^>]+>", " ", text)
        out = html.unescape(out)
        out = re.sub(r"\s+", " ", out).strip()
    out = sanitize_recruiter_pii_text(out)
    if len(out) > DESCRIPTION_TEXT_CAP_CHARS:
        out = out[:DESCRIPTION_TEXT_CAP_CHARS].rstrip() + "..."
    return out


def normalize_filter_terms(raw_filter: Any) -> tuple[str, ...]:
    """Normalize departmentFilter or keywordFilter from list[str] or comma-separated str."""
    if not raw_filter:
        return ()
    if isinstance(raw_filter, str):
        items = [seg.strip().lower() for seg in re.split(r"[,;]+", raw_filter)]
        return tuple(x for x in items if x)
    if isinstance(raw_filter, (list, tuple, set)):
        items = [str(x).strip().lower() for x in raw_filter if isinstance(x, (str, int, float)) and str(x).strip()]
        return tuple(dict.fromkeys(items))
    return ()


def resolve_workable_details_flag(explicit_flag: bool | None) -> bool:
    """Resolve Workable ?details=true feature flag (input overrides env ATS_WORKABLE_INCLUDE_DETAILS)."""
    if explicit_flag is not None:
        return bool(explicit_flag)
    env_val = (os.environ.get("ATS_WORKABLE_INCLUDE_DETAILS") or "").strip().lower()
    if env_val in ("0", "false", "no", "off"):
        return False
    return True


def _parse_iso_or_epoch_ts(raw_val: Any) -> datetime | None:
    if raw_val is None or raw_val == "":
        return None
    if isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
        ts = float(raw_val)
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except Exception:
            return None
    if isinstance(raw_val, str):
        s = raw_val.strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            pass
        if len(s) == 10 and re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
            try:
                return datetime.fromisoformat(s + "T00:00:00+00:00")
            except ValueError:
                return None
    return None


def _to_iso_utc(raw_val: Any) -> str:
    dt = _parse_iso_or_epoch_ts(raw_val)
    return dt.isoformat().replace("+00:00", "Z") if dt is not None else ""


def _job_recency_sort_key(
    updated_raw: Any,
    published_raw: Any,
    raw_id: str,
    title: str,
) -> tuple[int, float, float, int, str, str]:
    """Deterministic descending-recency sort key (most recent first, deterministic ID/title tie-breaker)."""
    up_dt = _parse_iso_or_epoch_ts(updated_raw)
    pub_dt = _parse_iso_or_epoch_ts(published_raw)
    primary_dt = up_dt or pub_dt
    secondary_dt = pub_dt or up_dt
    missing_ts = 0 if primary_dt is not None else 1
    neg_primary = -primary_dt.timestamp() if primary_dt is not None else 0.0
    neg_secondary = -secondary_dt.timestamp() if secondary_dt is not None else 0.0
    neg_numeric_id = -int(raw_id) if raw_id.isdigit() else 0
    return (missing_ts, neg_primary, neg_secondary, neg_numeric_id, raw_id, title.strip().lower())


_NON_USD_CURRENCY_PREFIX_RE = re.compile(
    r"(?:(?i:\b(?:CAD|AUD|NZD|SGD|HKD|MXN|BRL|ARS|CLP|COP|TWD)\s*)|(?:\b(?:CA|AU|NZ|SG|HK|NT|R|C|A|S)))\Z"
)
_USD_SALARY_RANGE_RE = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?:\$\s*|(?i:USD)\s*\$?\s*)"
    r"(?P<lo>\d{2,3}(?:,\d{3})+(?:\.\d{1,2})?|\d{2,3}(?:\.\d+)?\s*[kK]|\d{5,7}(?:\.\d{1,2})?)"
    r"(?![0-9,.\w]|[MmBbTt])"
    r"(?:[ \t]*(?:USD|usd))?"
    r"(?:[ \t]*\n?[ \t]*(?:[-–—~]|(?i:\bto\b)|(?i:\band\b))[ \t]*\n?[ \t]*)"
    r"(?:\$\s*|(?i:USD)\s*\$?\s*)?"
    r"(?P<hi>\d{2,3}(?:,\d{3})+(?:\.\d{1,2})?|\d{2,3}(?:\.\d+)?\s*[kK]|\d{5,7}(?:\.\d{1,2})?)"
    r"(?![0-9,.\w]|[MmBbTt])"
    r"(?:[ \t]*(?P<trailing_usd>(?i:USD)))?"
)
_SALARY_INVALID_UNIT_AFTER_RE = re.compile(
    r"^\s*(?:million|billion|trillion|m\b|b\b|/\s*(?:hr|hour|mo|month|wk|week|day)|per\s+(?:hour|month|week|day))\b",
    re.IGNORECASE,
)
_SALARY_POSITIVE_CTX_RE = re.compile(
    r"\b(?:salary|base\s+pay|pay\s+range|pay\s+band|compensation|annual|per\s+year|/\s*year|/\s*yr|remuneration|wage|usd)\b",
    re.IGNORECASE,
)
_SALARY_NEGATIVE_CTX_RE = re.compile(
    r"\b(?:acv|arr|mrr|quota|deal\s+sizes?|contract\s+value|pipeline|revenue|funding|raised|valuation|"
    r"market\s+opportunity|stipend|reimbursement|allowance|tuition|relocation|sign[- ]?on)\b",
    re.IGNORECASE,
)
_EQUITY_NEAR_COMP_RE = re.compile(
    r"(?<!no\s)(?<!without\s)\b(?:equity|restricted\s+stock|rsus?|stock\s+options)\b",
    re.IGNORECASE,
)


def _parse_usd_amount(raw_token: str) -> int | None:
    s = raw_token.strip().replace(",", "")
    if not s:
        return None
    mult = 1.0
    if s[-1] in ("k", "K"):
        mult = 1000.0
        s = s[:-1].strip()
    try:
        val = int(round(float(s) * mult))
    except ValueError:
        return None
    return val


def extract_usd_salary_range(text: str) -> dict[str, Any]:
    """Extract a validated annual USD salary range from unstructured job text (rejecting $50M/$1B/non-USD/ACV)."""
    if not text or ("$" not in text and "usd" not in text.lower()):
        return {}

    best: tuple[int, int, int, bool] | None = None  # (priority, lo, hi, has_equity)
    for m in _USD_SALARY_RANGE_RE.finditer(text):
        before = text[max(0, m.start() - 90) : m.start()]
        if _NON_USD_CURRENCY_PREFIX_RE.search(before):
            continue
        after = text[m.end() : min(len(text), m.end() + 70)]
        if _SALARY_INVALID_UNIT_AFTER_RE.search(after):
            continue

        lo = _parse_usd_amount(m.group("lo"))
        hi = _parse_usd_amount(m.group("hi"))
        if lo is None or hi is None:
            continue
        if lo < 30_000 or hi < lo or hi > 1_500_000 or hi > lo * 4:
            continue

        near_ctx = f"{before[-55:]} {m.group(0)} {after[:45]}"
        wide_ctx = f"{before} {after}"
        has_pos = bool(_SALARY_POSITIVE_CTX_RE.search(wide_ctx) or m.group("trailing_usd"))
        has_neg = bool(_SALARY_NEGATIVE_CTX_RE.search(near_ctx))
        if has_neg and not _SALARY_POSITIVE_CTX_RE.search(near_ctx):
            continue

        eq_window = text[max(0, m.start() - 100) : min(len(text), m.end() + 240)]
        has_equity = bool(_EQUITY_NEAR_COMP_RE.search(eq_window))
        priority = 2 if has_pos else 1
        cand = (priority, lo, hi, has_equity)
        if best is None or cand[0] > best[0]:
            best = cand
            if priority == 2:
                break

    if best is None:
        return {}
    _, min_sal, max_sal, has_eq = best
    out: dict[str, Any] = {
        "currency": "USD",
        "min_salary": min_sal,
        "max_salary": max_sal,
        "interval": "year",
        "summary": f"${min_sal:,} - ${max_sal:,} USD",
    }
    if has_eq:
        out["has_equity"] = True
    return out


def infer_seniority(title: str, explicit: str = "") -> str:
    """Classify seniority deterministically from job title and explicit ATS level."""
    combined = f"{explicit} {title}".lower()
    if re.search(r"\b(?:vp|vice president|chief|cxo|ceo|cto|cfo|coo|ciso|head of|svp|evp|director)\b", combined):
        return "executive"
    if re.search(r"\b(?:staff|principal|distinguished|fellow|architect)\b", combined):
        return "staff_principal"
    if re.search(r"\b(?:engineering manager|manager|lead|tech lead|team lead)\b", combined):
        return "lead_manager"
    if re.search(r"\b(?:senior|sr\.?|iii|iv|v)\b", combined):
        return "senior"
    if re.search(r"\b(?:intern|internship|co-op|working student|werkstudent|apprentice|fellowship)\b", combined):
        return "intern"
    if re.search(r"\b(?:junior|jr\.?|entry[- ]level|associate|new grad|graduate)\b", combined):
        return "junior_entry"
    if title.strip():
        return "mid"
    return "unspecified"


def infer_workplace_type(
    explicit: str = "",
    location: str = "",
    title: str = "",
    is_remote: bool | None = None,
) -> str:
    """Normalize workplace mode to remote | hybrid | onsite | unspecified."""
    exp = (explicit or "").strip().lower()
    if exp in ("remote", "telecommuting"):
        return "remote"
    if exp in ("hybrid",):
        return "hybrid"
    if exp in ("onsite", "on-site", "in-office", "office"):
        return "onsite"
    if is_remote is True:
        return "remote"
    text = f"{location} {title}".lower()
    if "hybrid" in text:
        return "hybrid"
    if "remote" in text or "telecommut" in text or "anywhere" in text:
        return "remote"
    if location.strip():
        return "onsite"
    return "unspecified"


def matches_department(dept: str, team: str, dept_filters: tuple[str, ...]) -> bool:
    if not dept_filters:
        return True
    haystack = f"{dept} {team}".lower()
    return any(term in haystack for term in dept_filters)


def matches_keywords(parts: list[str] | tuple[str, ...], kw_filters: tuple[str, ...]) -> bool:
    if not kw_filters:
        return True
    haystack = " ".join(p for p in parts if p).lower()
    return any(term in haystack for term in kw_filters)


def board_web_url(provider: str, slug: str) -> str:
    quoted = urllib.parse.quote(slug, safe="-_.")
    if provider == "greenhouse":
        return f"https://boards.greenhouse.io/{quoted}"
    if provider == "lever":
        return f"https://jobs.lever.co/{quoted}"
    if provider == "lever_eu":
        return f"https://jobs.eu.lever.co/{quoted}"
    if provider == "ashby":
        return f"https://jobs.ashbyhq.com/{quoted}"
    if provider == "smartrecruiters":
        return f"https://jobs.smartrecruiters.com/{quoted}"
    if provider == "workable":
        return f"https://apply.workable.com/{quoted}"
    if provider == "workday":
        parsed_wd = parse_workday_board_slug(slug)
        if parsed_wd is None:
            return ""
        tenant, shard, site = parsed_wd
        return f"https://{tenant}.{shard}.myworkdayjobs.com/{urllib.parse.quote(site, safe='-_')}"
    return ""


@dataclass
class CompanyExtractionResult:
    """Normalized outcome of extracting one company from its verified ATS board."""

    input_raw: str
    status: str  # "extracted" | "no_matching_jobs" | "not_found" | "error"
    ats_provider: str = ""
    board_slug: str = ""
    board_name: str = ""
    board_url: str = ""
    ownership: OwnershipVerification | None = None
    total_open_roles: int = 0
    matched_jobs_total: int = 0
    jobs: list[dict[str, Any]] = field(default_factory=list)
    all_board_job_ids: list[str] = field(default_factory=list)
    board_department_counts: dict[str, int] = field(default_factory=dict)
    board_workplace_counts: dict[str, int] = field(default_factory=dict)
    large_board_gated: bool = False
    deadline_reached: bool = False  # True when the run time budget cut extraction short (partial result)
    error: str = ""


def _build_job_record(
    *,
    ats_provider: str,
    board_slug: str,
    raw_id: str,
    company: str,
    title: str,
    department: str,
    team: str,
    location: str,
    workplace_type: str,
    employment_type: str,
    published_at: str,
    updated_at: str,
    source_url: str,
    apply_url: str,
    description_text: str,
    compensation: dict[str, Any] | None = None,
    extra_meta: dict[str, Any] | None = None,
    is_new: bool | None = None,
    display_id: str | None = None,
) -> dict[str, Any]:
    job_uid = f"{ats_provider}:{board_slug}:{raw_id}"
    resolved_company = company or board_slug
    tech_stack = extract_tech_stack(
        f"{title}\n{department}\n{description_text}",
        exclude_company=resolved_company,
        exclude_slug=board_slug,
    )
    resolved_comp: dict[str, Any] = dict(compensation) if isinstance(compensation, dict) and compensation else {}
    if not resolved_comp and description_text:
        resolved_comp = extract_usd_salary_range(description_text)
    elif resolved_comp and "min_salary" not in resolved_comp and "max_salary" not in resolved_comp:
        parsed_from_summary = extract_usd_salary_range(str(resolved_comp.get("summary") or "")) or extract_usd_salary_range(description_text)
        if parsed_from_summary:
            orig_summary = str(resolved_comp.get("summary") or "").strip()
            resolved_comp = {**parsed_from_summary, **resolved_comp}
            if orig_summary:
                resolved_comp["summary"] = orig_summary

    rec: dict[str, Any] = {
        "record_type": "job",
        "job_uid": job_uid,
        "id": str(display_id or raw_id),
        "ats_provider": ats_provider,
        "board_slug": board_slug,
        "company": resolved_company,
        "title": title.strip(),
        "department": department.strip(),
        "team": team.strip(),
        "location": location.strip(),
        "workplace_type": workplace_type,
        "employment_type": employment_type.strip(),
        "seniority": infer_seniority(title, str((extra_meta or {}).get("experience_level", ""))),
        "published_at": published_at,
        "updated_at": updated_at or published_at,
        "tech_stack": tech_stack,
        "compensation": resolved_comp,
        "source_url": source_url.strip(),
        "apply_url": apply_url.strip() or source_url.strip(),
        "description_text": description_text,
    }
    if is_new is not None:
        rec["is_new"] = bool(is_new)
    if extra_meta:
        clean_meta = strip_recruiter_pii_fields(extra_meta)
        rec["metadata"] = clean_meta
    return rec


# ---------------------------------------------------------------------------
# 6 ATS Adapters
# ---------------------------------------------------------------------------


def _extract_greenhouse(
    client: ATSHttpClient,
    slug: str,
    *,
    max_jobs: int,
    dept_filters: tuple[str, ...],
    kw_filters: tuple[str, ...],
    only_new_jobs: bool,
    seen_job_ids: set[str],
    ownership: OwnershipVerification | None = None,
) -> CompanyExtractionResult:
    quoted = urllib.parse.quote(slug, safe="-_.")
    url = f"https://boards-api.greenhouse.io/v1/boards/{quoted}/jobs?content=true"
    stats: dict[str, Any] = {}

    def _process(payload: Any) -> dict[str, Any]:
        raw_jobs = payload.get("jobs", []) if isinstance(payload, dict) else []
        valid_jobs = [
            item for item in raw_jobs if isinstance(item, dict) and str(item.get("id") or "")
        ]
        del raw_jobs
        # Sort descending by updated_at / first_published before slicing maxJobsPerCompany to eliminate A-Z bias.
        valid_jobs.sort(
            key=lambda it: _job_recency_sort_key(
                it.get("updated_at"),
                it.get("first_published"),
                str(it.get("id") or ""),
                str(it.get("title") or ""),
            )
        )
        total_open = len(valid_jobs)
        board_name = ""
        dept_counts: dict[str, int] = {}
        wp_counts: dict[str, int] = {}
        all_ids: list[str] = []
        matched: list[dict[str, Any]] = []
        matched_total = 0

        for item in valid_jobs:
            raw_id = str(item.get("id") or "")
            job_uid = f"greenhouse:{slug}:{raw_id}"
            all_ids.append(job_uid)

            if not board_name and item.get("company_name"):
                board_name = str(item["company_name"]).strip()

            depts = [str(d.get("name") or "").strip() for d in (item.get("departments") or []) if isinstance(d, dict) and d.get("name")]
            dept = depts[0] if depts else ""
            team = ", ".join(depts[1:]) if len(depts) > 1 else ""
            loc = str(((item.get("location") or {}).get("name")) or "").strip()
            title = str(item.get("title") or "").strip()
            wp = infer_workplace_type(location=loc, title=title)

            if dept:
                dept_counts[dept] = dept_counts.get(dept, 0) + 1
            wp_counts[wp] = wp_counts.get(wp, 0) + 1

            is_new = job_uid not in seen_job_ids
            if only_new_jobs and not is_new:
                continue
            if not matches_department(dept, team, dept_filters):
                continue

            raw_content = str(item.get("content") or "")
            clean_desc = html_to_clean_text(raw_content, unescape_first=True) if raw_content else ""
            if not matches_keywords((title, dept, team, loc, clean_desc), kw_filters):
                continue

            matched_total += 1
            if len(matched) < max_jobs:
                matched.append(
                    _build_job_record(
                        ats_provider="greenhouse",
                        board_slug=slug,
                        raw_id=raw_id,
                        company=board_name or slug,
                        title=title,
                        department=dept,
                        team=team,
                        location=loc,
                        workplace_type=wp,
                        employment_type=str(item.get("employment") or ""),
                        published_at=_to_iso_utc(item.get("first_published") or item.get("updated_at")),
                        updated_at=_to_iso_utc(item.get("updated_at")),
                        source_url=str(item.get("absolute_url") or board_web_url("greenhouse", slug)),
                        apply_url=str(item.get("absolute_url") or ""),
                        description_text=clean_desc,
                        is_new=is_new if only_new_jobs or seen_job_ids else None,
                    )
                )

        del valid_jobs
        return {
            "total_open": total_open,
            "board_name": board_name or slug,
            "dept_counts": dept_counts,
            "wp_counts": wp_counts,
            "all_ids": all_ids,
            "matched": matched,
            "matched_total": matched_total,
        }

    resp = client.get_json(url, accept_404=True, process_fn=_process)
    if resp.status == 404 or not isinstance(resp.data, dict):
        return CompanyExtractionResult(input_raw=slug, status="not_found", ats_provider="greenhouse", board_slug=slug)

    stats = resp.data
    if resp.large_board_gated:
        gc.collect()

    jobs = stats["matched"]
    status = "extracted" if jobs else "no_matching_jobs"
    return CompanyExtractionResult(
        input_raw=slug,
        status=status,
        ats_provider="greenhouse",
        board_slug=slug,
        board_name=stats["board_name"],
        board_url=board_web_url("greenhouse", slug),
        ownership=ownership,
        total_open_roles=stats["total_open"],
        matched_jobs_total=stats["matched_total"],
        jobs=jobs,
        all_board_job_ids=stats["all_ids"],
        board_department_counts=stats["dept_counts"],
        board_workplace_counts=stats["wp_counts"],
        large_board_gated=resp.large_board_gated,
    )


def _extract_lever(
    client: ATSHttpClient,
    slug: str,
    *,
    region: str = "us",
    max_jobs: int,
    dept_filters: tuple[str, ...],
    kw_filters: tuple[str, ...],
    only_new_jobs: bool,
    seen_job_ids: set[str],
    ownership: OwnershipVerification | None = None,
) -> CompanyExtractionResult:
    provider = "lever_eu" if region == "eu" else "lever"
    host = "api.eu.lever.co" if region == "eu" else "api.lever.co"
    quoted = urllib.parse.quote(slug, safe="-_.")
    url = f"https://{host}/v0/postings/{quoted}?mode=json"

    def _process(payload: Any) -> dict[str, Any]:
        raw_jobs = payload if isinstance(payload, list) else []
        valid_jobs = [
            item for item in raw_jobs if isinstance(item, dict) and str(item.get("id") or "")
        ]
        del raw_jobs
        # Sort descending by updatedAt / createdAt before slicing maxJobsPerCompany to eliminate A-Z bias.
        valid_jobs.sort(
            key=lambda it: _job_recency_sort_key(
                it.get("updatedAt") or it.get("createdAt"),
                it.get("createdAt"),
                str(it.get("id") or ""),
                str(it.get("text") or ""),
            )
        )
        total_open = len(valid_jobs)
        dept_counts: dict[str, int] = {}
        wp_counts: dict[str, int] = {}
        all_ids: list[str] = []
        matched: list[dict[str, Any]] = []
        matched_total = 0

        for item in valid_jobs:
            raw_id = str(item.get("id") or "")
            job_uid = f"{provider}:{slug}:{raw_id}"
            all_ids.append(job_uid)

            cats = item.get("categories") or {}
            dept = str(cats.get("department") or cats.get("team") or "").strip()
            team = str(cats.get("team") or "").strip()
            loc = str(cats.get("location") or "").strip()
            if not loc and isinstance(cats.get("allLocations"), list):
                loc = ", ".join(str(x) for x in cats["allLocations"] if x)
            title = str(item.get("text") or "").strip()
            wp = infer_workplace_type(explicit=str(item.get("workplaceType") or ""), location=loc, title=title)

            if dept:
                dept_counts[dept] = dept_counts.get(dept, 0) + 1
            wp_counts[wp] = wp_counts.get(wp, 0) + 1

            is_new = job_uid not in seen_job_ids
            if only_new_jobs and not is_new:
                continue
            if not matches_department(dept, team, dept_filters):
                continue

            # Spec: combine descriptionPlain + lists[] + additionalPlain
            parts: list[str] = []
            desc_plain = str(item.get("descriptionPlain") or "").strip()
            if not desc_plain:
                desc_plain = " ".join(
                    p for p in (str(item.get("openingPlain") or "").strip(), str(item.get("descriptionBodyPlain") or "").strip()) if p
                )
            if desc_plain:
                parts.append(desc_plain)

            for lst in item.get("lists") or []:
                if not isinstance(lst, dict):
                    continue
                heading = str(lst.get("text") or "").strip()
                body_html = str(lst.get("content") or "").strip()
                body_clean = html_to_clean_text(body_html, unescape_first=False) if body_html else ""
                block = "\n".join(x for x in (heading, body_clean) if x)
                if block:
                    parts.append(block)

            add_plain = str(item.get("additionalPlain") or "").strip()
            if add_plain:
                parts.append(add_plain)

            combined_text = sanitize_recruiter_pii_text("\n\n".join(parts).strip())
            if len(combined_text) > DESCRIPTION_TEXT_CAP_CHARS:
                combined_text = combined_text[:DESCRIPTION_TEXT_CAP_CHARS].rstrip() + "..."

            if not matches_keywords((title, dept, team, loc, combined_text), kw_filters):
                continue

            comp: dict[str, Any] = {}
            sal_range = item.get("salaryRange")
            if isinstance(sal_range, dict) and (sal_range.get("min") or sal_range.get("max")):
                comp = {
                    "currency": sal_range.get("currency"),
                    "min_salary": sal_range.get("min"),
                    "max_salary": sal_range.get("max"),
                    "interval": sal_range.get("interval"),
                    "summary": str(item.get("salaryDescriptionPlain") or ""),
                }
            elif item.get("salaryDescriptionPlain"):
                comp = {"summary": str(item.get("salaryDescriptionPlain")).strip()}

            matched_total += 1
            if len(matched) < max_jobs:
                matched.append(
                    _build_job_record(
                        ats_provider=provider,
                        board_slug=slug,
                        raw_id=raw_id,
                        company=slug,
                        title=title,
                        department=dept,
                        team=team,
                        location=loc,
                        workplace_type=wp,
                        employment_type=str(cats.get("commitment") or ""),
                        published_at=_to_iso_utc(item.get("createdAt")),
                        updated_at=_to_iso_utc(item.get("createdAt")),
                        source_url=str(item.get("hostedUrl") or board_web_url(provider, slug)),
                        apply_url=str(item.get("applyUrl") or item.get("hostedUrl") or ""),
                        description_text=combined_text,
                        compensation=comp,
                        is_new=is_new if only_new_jobs or seen_job_ids else None,
                    )
                )

        del valid_jobs
        return {
            "total_open": total_open,
            "dept_counts": dept_counts,
            "wp_counts": wp_counts,
            "all_ids": all_ids,
            "matched": matched,
            "matched_total": matched_total,
        }

    resp = client.get_json(url, accept_404=True, process_fn=_process)
    if resp.status == 404 or not isinstance(resp.data, dict):
        return CompanyExtractionResult(input_raw=slug, status="not_found", ats_provider=provider, board_slug=slug)

    stats = resp.data
    if resp.large_board_gated:
        gc.collect()

    return CompanyExtractionResult(
        input_raw=slug,
        status="extracted" if stats["matched"] else "no_matching_jobs",
        ats_provider=provider,
        board_slug=slug,
        board_name=slug,
        board_url=board_web_url(provider, slug),
        ownership=ownership,
        total_open_roles=stats["total_open"],
        matched_jobs_total=stats["matched_total"],
        jobs=stats["matched"],
        all_board_job_ids=stats["all_ids"],
        board_department_counts=stats["dept_counts"],
        board_workplace_counts=stats["wp_counts"],
        large_board_gated=resp.large_board_gated,
    )


def _parse_ashby_compensation(comp: Any) -> dict[str, Any]:
    if not isinstance(comp, dict):
        return {}
    summary = str(comp.get("compensationTierSummary") or comp.get("scrapeableCompensationSalarySummary") or "").strip()
    components = comp.get("summaryComponents") or []
    salary_comp: dict[str, Any] | None = None
    has_equity = False
    for c in components:
        if not isinstance(c, dict):
            continue
        ctype = str(c.get("compensationType") or "").lower()
        if "equity" in ctype:
            has_equity = True
        elif ctype == "salary" and salary_comp is None:
            salary_comp = c
    out: dict[str, Any] = {}
    if summary:
        out["summary"] = summary
    if salary_comp:
        if salary_comp.get("currencyCode"):
            out["currency"] = salary_comp["currencyCode"]
        if salary_comp.get("minValue") is not None:
            out["min_salary"] = salary_comp["minValue"]
        if salary_comp.get("maxValue") is not None:
            out["max_salary"] = salary_comp["maxValue"]
        if salary_comp.get("interval"):
            out["interval"] = salary_comp["interval"]
    if has_equity:
        out["has_equity"] = True
    return out


def _process_ashby_payload(
    payload: Any,
    slug: str,
    *,
    max_jobs: int,
    dept_filters: tuple[str, ...],
    kw_filters: tuple[str, ...],
    only_new_jobs: bool,
    seen_job_ids: set[str],
) -> dict[str, Any]:
    raw_jobs = payload.get("jobs", []) if isinstance(payload, dict) else []
    valid_jobs = [
        item
        for item in raw_jobs
        if isinstance(item, dict) and item.get("isListed") is not False and str(item.get("id") or "")
    ]
    del raw_jobs
    valid_jobs.sort(
        key=lambda it: _job_recency_sort_key(
            it.get("updatedAt") or it.get("publishedAt"),
            it.get("publishedAt"),
            str(it.get("id") or ""),
            str(it.get("title") or ""),
        )
    )
    dept_counts: dict[str, int] = {}
    wp_counts: dict[str, int] = {}
    all_ids: list[str] = []
    matched: list[dict[str, Any]] = []
    matched_total = 0
    total_open = 0
    sample_urls: list[str] = []
    latest_ts: datetime | None = None

    for item in valid_jobs:
        raw_id = str(item.get("id") or "")
        total_open += 1
        job_uid = f"ashby:{slug}:{raw_id}"
        all_ids.append(job_uid)

        jurl = str(item.get("jobUrl") or "")
        if jurl and len(sample_urls) < 10:
            sample_urls.append(jurl)

        pub_dt = _parse_iso_or_epoch_ts(item.get("publishedAt"))
        if pub_dt is not None and (latest_ts is None or pub_dt > latest_ts):
            latest_ts = pub_dt

        dept = str(item.get("department") or "").strip()
        team = str(item.get("team") or "").strip()
        loc = str(item.get("location") or "").strip()
        title = str(item.get("title") or "").strip()
        wp = infer_workplace_type(
            explicit=str(item.get("workplaceType") or ""),
            location=loc,
            title=title,
            is_remote=item.get("isRemote") if isinstance(item.get("isRemote"), bool) else None,
        )

        if dept:
            dept_counts[dept] = dept_counts.get(dept, 0) + 1
        wp_counts[wp] = wp_counts.get(wp, 0) + 1

        is_new = job_uid not in seen_job_ids
        if only_new_jobs and not is_new:
            continue
        if not matches_department(dept, team, dept_filters):
            continue

        desc_plain = str(item.get("descriptionPlain") or "").strip()
        if not desc_plain and item.get("descriptionHtml"):
            desc_plain = html_to_clean_text(str(item["descriptionHtml"]), unescape_first=False)
        else:
            desc_plain = sanitize_recruiter_pii_text(desc_plain)
            if len(desc_plain) > DESCRIPTION_TEXT_CAP_CHARS:
                desc_plain = desc_plain[:DESCRIPTION_TEXT_CAP_CHARS].rstrip() + "..."

        if not matches_keywords((title, dept, team, loc, desc_plain), kw_filters):
            continue

        matched_total += 1
        if len(matched) < max_jobs:
            matched.append(
                _build_job_record(
                    ats_provider="ashby",
                    board_slug=slug,
                    raw_id=raw_id,
                    company=slug,
                    title=title,
                    department=dept,
                    team=team,
                    location=loc,
                    workplace_type=wp,
                    employment_type=str(item.get("employmentType") or ""),
                    published_at=_to_iso_utc(item.get("publishedAt")),
                    updated_at=_to_iso_utc(item.get("publishedAt")),
                    source_url=jurl or board_web_url("ashby", slug),
                    apply_url=str(item.get("applyUrl") or jurl),
                    description_text=desc_plain,
                    compensation=_parse_ashby_compensation(item.get("compensation")),
                    is_new=is_new if only_new_jobs or seen_job_ids else None,
                )
            )

    del valid_jobs
    return {
        "total_open": total_open,
        "dept_counts": dept_counts,
        "wp_counts": wp_counts,
        "all_ids": all_ids,
        "matched": matched,
        "matched_total": matched_total,
        "sample_urls": sample_urls,
        "latest_ts": latest_ts,
    }


def _extract_ashby(
    client: ATSHttpClient,
    slug: str,
    *,
    max_jobs: int,
    dept_filters: tuple[str, ...],
    kw_filters: tuple[str, ...],
    only_new_jobs: bool,
    seen_job_ids: set[str],
    ownership: OwnershipVerification | None = None,
) -> CompanyExtractionResult:
    quoted = urllib.parse.quote(slug, safe="-_.")
    url = f"https://api.ashbyhq.com/posting-api/job-board/{quoted}?includeCompensation=true"

    resp = client.get_json(
        url,
        accept_404=True,
        process_fn=lambda payload: _process_ashby_payload(
            payload,
            slug,
            max_jobs=max_jobs,
            dept_filters=dept_filters,
            kw_filters=kw_filters,
            only_new_jobs=only_new_jobs,
            seen_job_ids=seen_job_ids,
        ),
    )
    if resp.status == 404 or not isinstance(resp.data, dict):
        return CompanyExtractionResult(input_raw=slug, status="not_found", ats_provider="ashby", board_slug=slug)

    stats = resp.data
    if resp.large_board_gated:
        gc.collect()

    return CompanyExtractionResult(
        input_raw=slug,
        status="extracted" if stats["matched"] else "no_matching_jobs",
        ats_provider="ashby",
        board_slug=slug,
        board_name=slug,
        board_url=board_web_url("ashby", slug),
        ownership=ownership,
        total_open_roles=stats["total_open"],
        matched_jobs_total=stats["matched_total"],
        jobs=stats["matched"],
        all_board_job_ids=stats["all_ids"],
        board_department_counts=stats["dept_counts"],
        board_workplace_counts=stats["wp_counts"],
        large_board_gated=resp.large_board_gated,
    )


def _extract_smartrecruiters(
    client: ATSHttpClient,
    slug: str,
    *,
    max_jobs: int,
    dept_filters: tuple[str, ...],
    kw_filters: tuple[str, ...],
    only_new_jobs: bool,
    seen_job_ids: set[str],
    ownership: OwnershipVerification | None = None,
    deadline: float | None = None,
    baseline: bool = False,
) -> CompanyExtractionResult:
    """Paginate postings, pre-filter before detail calls, then fetch details via ThreadPoolExecutor(6).

    ``deadline`` is a ``time.monotonic()`` timestamp; when reached, pagination / detail fetching stops cleanly and
    the partial result is returned with ``deadline_reached=True``. ``baseline`` lists every page and skips detail
    fetching so the caller can snapshot the whole board.
    """
    quoted = urllib.parse.quote(slug, safe="-_.")
    offset = 0
    total_found = 0
    board_name = slug
    dept_counts: dict[str, int] = {}
    wp_counts: dict[str, int] = {}
    all_ids: list[str] = []
    meta_hits: list[dict[str, Any]] = []
    body_fallback_candidates: list[dict[str, Any]] = []
    deadline_reached = False

    for _page in range(SMARTRECRUITERS_MAX_LIST_PAGES):
        if deadline is not None and time.monotonic() >= deadline:
            deadline_reached = True
            break
        list_url = f"https://api.smartrecruiters.com/v1/companies/{quoted}/postings?limit={SMARTRECRUITERS_PAGE_SIZE}&offset={offset}"
        resp = client.get_json(list_url, accept_404=True)
        if resp.status == 404 or not isinstance(resp.data, dict):
            if offset == 0:
                return CompanyExtractionResult(
                    input_raw=slug, status="not_found", ats_provider="smartrecruiters", board_slug=slug
                )
            break

        page_data = resp.data
        total_found = int(page_data.get("totalFound") or 0)
        items = page_data.get("content") or []
        if not items:
            break

        for item in items:
            if not isinstance(item, dict):
                continue
            raw_id = str(item.get("id") or "")
            if not raw_id:
                continue
            job_uid = f"smartrecruiters:{slug}:{raw_id}"
            all_ids.append(job_uid)

            comp_obj = item.get("company") or {}
            if comp_obj.get("name"):
                board_name = str(comp_obj["name"]).strip()

            dept = str(((item.get("department") or {}).get("label")) or ((item.get("function") or {}).get("label")) or "").strip()
            team = str(((item.get("function") or {}).get("label")) or ((item.get("industry") or {}).get("label")) or "").strip()
            if team == dept:
                team = str(((item.get("industry") or {}).get("label")) or "").strip()

            loc_obj = item.get("location") or {}
            loc = str(loc_obj.get("fullLocation") or ", ".join(x for x in (loc_obj.get("city"), loc_obj.get("region"), loc_obj.get("country")) if x) or "").strip()
            title = str(item.get("name") or "").strip()
            wp_exp = "remote" if loc_obj.get("remote") else ("hybrid" if loc_obj.get("hybrid") else "")
            wp = infer_workplace_type(explicit=wp_exp, location=loc, title=title)

            if dept:
                dept_counts[dept] = dept_counts.get(dept, 0) + 1
            wp_counts[wp] = wp_counts.get(wp, 0) + 1

            is_new = job_uid not in seen_job_ids
            if only_new_jobs and not is_new:
                continue
            if not matches_department(dept, team, dept_filters):
                continue

            cf_vals = " ".join(
                str(cf.get("valueLabel") or "")
                for cf in (item.get("customField") or [])
                if isinstance(cf, dict)
            )
            summary_entry = {
                "raw_id": raw_id,
                "job_uid": job_uid,
                "title": title,
                "dept": dept,
                "team": team,
                "loc": loc,
                "wp": wp,
                "employment_type": str(((item.get("typeOfEmployment") or {}).get("label")) or "").strip(),
                "experience_level": str(((item.get("experienceLevel") or {}).get("label")) or "").strip(),
                "released_at": _to_iso_utc(item.get("releasedDate")),
                "is_new": is_new,
            }
            if matches_keywords((title, dept, team, loc, cf_vals), kw_filters):
                meta_hits.append(summary_entry)
            elif kw_filters:
                body_fallback_candidates.append(summary_entry)

        del items
        del page_data
        offset += SMARTRECRUITERS_PAGE_SIZE

        if offset >= total_found:
            break
        if baseline:
            continue
        # Stop early once Stage-1 pre-filtering has collected enough candidates for max_jobs.
        if len(meta_hits) >= max_jobs and not kw_filters:
            break
        if kw_filters and len(meta_hits) >= max_jobs:
            break
        if kw_filters and not only_new_jobs and (len(meta_hits) + len(body_fallback_candidates)) >= max(max_jobs * 3, 150):
            break

    # Stage 2: Fetch full posting details concurrently with ThreadPoolExecutor(6).
    if baseline:
        to_fetch = []
    elif not kw_filters:
        to_fetch = meta_hits[:max_jobs]
    else:
        need_more = max(0, max_jobs - len(meta_hits))
        fallback_cap = min(len(body_fallback_candidates), max(need_more * 2, 30), 60)
        to_fetch = meta_hits[:max_jobs] + body_fallback_candidates[:fallback_cap]

    del meta_hits
    del body_fallback_candidates

    def _fetch_detail(summary: dict[str, Any]) -> dict[str, Any] | None:
        raw_id = summary["raw_id"]
        det_url = f"https://api.smartrecruiters.com/v1/companies/{quoted}/postings/{urllib.parse.quote(raw_id, safe='-_')}"
        try:
            det_resp = client.get_json(det_url, accept_404=True)
        except ATSHttpError:
            return None
        if det_resp.status == 404 or not isinstance(det_resp.data, dict):
            return None

        # Strip recruiter/creator PII immediately before touching any section text.
        detail = strip_recruiter_pii_fields(det_resp.data)
        job_ad = detail.get("jobAd") or {}
        sections = job_ad.get("sections") or {}
        section_texts: list[str] = []
        for sec_key in ("companyDescription", "jobDescription", "qualifications", "additionalInformation"):
            sec = sections.get(sec_key)
            if isinstance(sec, dict):
                stitle = str(sec.get("title") or "").strip()
                stext = html_to_clean_text(str(sec.get("text") or ""), unescape_first=False)
                if stext:
                    section_texts.append(f"{stitle}\n{stext}" if stitle else stext)
        full_desc = "\n\n".join(section_texts).strip()
        if len(full_desc) > DESCRIPTION_TEXT_CAP_CHARS:
            full_desc = full_desc[:DESCRIPTION_TEXT_CAP_CHARS].rstrip() + "..."

        posting_url = str(detail.get("postingUrl") or board_web_url("smartrecruiters", slug))
        apply_url = str(detail.get("applyUrl") or posting_url)
        del detail
        if kw_filters and not matches_keywords(
            (summary["title"], summary["dept"], summary["team"], summary["loc"], full_desc), kw_filters
        ):
            return None
        return _build_job_record(
            ats_provider="smartrecruiters",
            board_slug=slug,
            raw_id=raw_id,
            company=board_name or slug,
            title=summary["title"],
            department=summary["dept"],
            team=summary["team"],
            location=summary["loc"],
            workplace_type=summary["wp"],
            employment_type=summary["employment_type"],
            published_at=summary["released_at"],
            updated_at=summary["released_at"],
            source_url=posting_url,
            apply_url=apply_url,
            description_text=full_desc,
            extra_meta={"experience_level": summary["experience_level"]},
            is_new=summary["is_new"] if only_new_jobs or seen_job_ids else None,
        )

    jobs: list[dict[str, Any]] = []
    if to_fetch:
        with ThreadPoolExecutor(max_workers=SMARTRECRUITERS_DETAIL_WORKERS) as pool:
            cursor = 0
            while cursor < len(to_fetch) and len(jobs) < max_jobs:
                if deadline is not None and time.monotonic() >= deadline:
                    deadline_reached = True
                    break
                # Bounded batches: never submit more detail requests than still needed to reach max_jobs.
                batch_size = min(SMARTRECRUITERS_DETAIL_WORKERS, max_jobs - len(jobs))
                batch = to_fetch[cursor : cursor + batch_size]
                cursor += len(batch)
                for rec in pool.map(_fetch_detail, batch):
                    if rec is not None and len(jobs) < max_jobs:
                        jobs.append(rec)

    return CompanyExtractionResult(
        input_raw=slug,
        status="extracted" if jobs else ("no_matching_jobs" if total_found > 0 else "not_found"),
        ats_provider="smartrecruiters",
        board_slug=slug,
        board_name=board_name,
        board_url=board_web_url("smartrecruiters", slug),
        ownership=ownership,
        total_open_roles=total_found,
        matched_jobs_total=len(jobs),
        jobs=jobs,
        all_board_job_ids=all_ids,
        board_department_counts=dept_counts,
        board_workplace_counts=wp_counts,
        deadline_reached=deadline_reached,
    )


def _extract_workable(
    client: ATSHttpClient,
    slug: str,
    *,
    max_jobs: int,
    dept_filters: tuple[str, ...],
    kw_filters: tuple[str, ...],
    only_new_jobs: bool,
    seen_job_ids: set[str],
    include_workable_details: bool | None = None,
    ownership: OwnershipVerification | None = None,
) -> CompanyExtractionResult:
    quoted = urllib.parse.quote(slug, safe="-_.")
    details_enabled = resolve_workable_details_flag(include_workable_details)
    suffix = "?details=true" if details_enabled else ""
    url = f"https://apply.workable.com/api/v1/widget/accounts/{quoted}{suffix}"

    def _process(payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            return {"total_open": 0, "board_name": slug, "dept_counts": {}, "wp_counts": {}, "all_ids": [], "matched": [], "matched_total": 0}
        board_name = str(payload.get("name") or slug).strip()
        raw_jobs = payload.get("jobs") or []
        valid_jobs = [
            item
            for item in raw_jobs
            if isinstance(item, dict) and str(item.get("shortcode") or item.get("code") or item.get("url") or "")
        ]
        del raw_jobs
        valid_jobs.sort(
            key=lambda it: _job_recency_sort_key(
                it.get("created_at") or it.get("published_on"),
                it.get("published_on") or it.get("created_at"),
                str(it.get("shortcode") or it.get("code") or it.get("url") or ""),
                str(it.get("title") or ""),
            )
        )
        total_open = len(valid_jobs)
        dept_counts: dict[str, int] = {}
        wp_counts: dict[str, int] = {}
        all_ids: list[str] = []
        matched: list[dict[str, Any]] = []
        matched_total = 0

        for item in valid_jobs:
            raw_id = str(item.get("shortcode") or item.get("code") or item.get("url") or "")
            job_uid = f"workable:{slug}:{raw_id}"
            all_ids.append(job_uid)

            dept = str(item.get("department") or item.get("function") or "").strip()
            team = str(item.get("function") or "").strip()
            if team == dept:
                team = ""
            loc = ", ".join(str(x).strip() for x in (item.get("city"), item.get("state"), item.get("country")) if x and str(x).strip())
            title = str(item.get("title") or "").strip()
            is_tele = item.get("telecommuting") if isinstance(item.get("telecommuting"), bool) else None
            wp = infer_workplace_type(location=loc, title=title, is_remote=is_tele)

            if dept:
                dept_counts[dept] = dept_counts.get(dept, 0) + 1
            wp_counts[wp] = wp_counts.get(wp, 0) + 1

            is_new = job_uid not in seen_job_ids
            if only_new_jobs and not is_new:
                continue
            if not matches_department(dept, team, dept_filters):
                continue

            raw_desc = str(item.get("description") or "") if details_enabled else ""
            clean_desc = html_to_clean_text(raw_desc, unescape_first=False) if raw_desc else ""
            if not matches_keywords((title, dept, team, loc, clean_desc), kw_filters):
                continue

            matched_total += 1
            if len(matched) < max_jobs:
                matched.append(
                    _build_job_record(
                        ats_provider="workable",
                        board_slug=slug,
                        raw_id=raw_id,
                        company=board_name or slug,
                        title=title,
                        department=dept,
                        team=team,
                        location=loc,
                        workplace_type=wp,
                        employment_type=str(item.get("employment_type") or ""),
                        published_at=_to_iso_utc(item.get("published_on") or item.get("created_at")),
                        updated_at=_to_iso_utc(item.get("created_at") or item.get("published_on")),
                        source_url=str(item.get("url") or item.get("shortlink") or board_web_url("workable", slug)),
                        apply_url=str(item.get("application_url") or item.get("url") or ""),
                        description_text=clean_desc,
                        extra_meta={
                            "experience_level": str(item.get("experience") or ""),
                            "workable_details_enabled": details_enabled,
                        },
                        is_new=is_new if only_new_jobs or seen_job_ids else None,
                    )
                )

        del valid_jobs
        return {
            "total_open": total_open,
            "board_name": board_name,
            "dept_counts": dept_counts,
            "wp_counts": wp_counts,
            "all_ids": all_ids,
            "matched": matched,
            "matched_total": matched_total,
        }

    resp = client.get_json(url, accept_404=True, process_fn=_process)
    if resp.status == 404 or not isinstance(resp.data, dict):
        return CompanyExtractionResult(input_raw=slug, status="not_found", ats_provider="workable", board_slug=slug)

    stats = resp.data
    return CompanyExtractionResult(
        input_raw=slug,
        status="extracted" if stats["matched"] else ("no_matching_jobs" if stats["total_open"] > 0 else "not_found"),
        ats_provider="workable",
        board_slug=slug,
        board_name=stats["board_name"],
        board_url=board_web_url("workable", slug),
        ownership=ownership,
        total_open_roles=stats["total_open"],
        matched_jobs_total=stats["matched_total"],
        jobs=stats["matched"],
        all_board_job_ids=stats["all_ids"],
        board_department_counts=stats["dept_counts"],
        board_workplace_counts=stats["wp_counts"],
        large_board_gated=resp.large_board_gated,
    )


_WORKDAY_DAYS_AGO_RE = re.compile(r"(\d+)\+?\s*days?\s*ago", re.IGNORECASE)


def _workday_cxs_base_url(tenant: str, shard: str, site: str) -> str:
    host = f"{tenant}.{shard}.myworkdayjobs.com"
    if not is_allowed_workday_host(host):
        raise ValueError(f"Blocked invalid Workday host: {host!r}")
    return f"https://{host}/wday/cxs/{urllib.parse.quote(tenant, safe='-')}/{urllib.parse.quote(site, safe='-_.')}"


def _sanitize_workday_external_path(external_path: str) -> str:
    cleaned = (external_path or "").strip()
    if not cleaned or "://" in cleaned or cleaned.startswith("//"):
        return ""
    cleaned = cleaned.split("#", 1)[0].split("?", 1)[0]
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    segments = [seg for seg in cleaned.split("/") if seg]
    if not segments or any(seg in (".", "..") for seg in segments):
        return ""
    return "/" + "/".join(urllib.parse.quote(seg, safe="-_.~") for seg in segments)


def _parse_workday_posted_on(
    posted_on: Any,
    start_date: Any = None,
    *,
    now: datetime | None = None,
) -> tuple[datetime | None, str]:
    dt = _parse_iso_or_epoch_ts(start_date)
    if dt is None:
        dt = _parse_iso_or_epoch_ts(posted_on)
    if dt is None and isinstance(posted_on, str):
        text = posted_on.strip().lower()
        ref_now = now or datetime.now(timezone.utc)
        if "today" in text:
            dt = ref_now
        elif "yesterday" in text:
            dt = ref_now - timedelta(days=1)
        else:
            m = _WORKDAY_DAYS_AGO_RE.search(text)
            if m:
                dt = ref_now - timedelta(days=int(m.group(1)))
    if dt is None:
        return None, ""
    return dt, dt.isoformat().replace("+00:00", "Z")


def _extract_workday_descriptor(raw_val: Any) -> str:
    if isinstance(raw_val, str):
        return raw_val.strip()
    if isinstance(raw_val, dict):
        for key in ("descriptor", "label", "name", "title", "value"):
            val = raw_val.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    if isinstance(raw_val, (list, tuple)):
        for item in raw_val:
            desc = _extract_workday_descriptor(item)
            if desc:
                return desc
    return ""


_WORKDAY_DESC_DEPT_HINT_RE = re.compile(
    r"(?im)^[ \t]*(?:job\s+category|job\s+family(?:\s+group)?|department|supervisory\s+organization|business\s+unit|function)"
    r"[ \t]*(?::[ \t]*|\n[ \t]*)([A-Za-z][A-Za-z0-9 &/,_-]{1,55})[ \t]*$"
)


def _extract_workday_desc_department_hint(clean_desc: str) -> str:
    """Extract structured department/category labels embedded in Workday jobDescription HTML (e.g. Salesforce)."""
    if not clean_desc:
        return ""
    for m in _WORKDAY_DESC_DEPT_HINT_RE.finditer(clean_desc[:2500]):
        candidate = m.group(1).strip().strip(":-–—")
        if candidate and len(candidate.split()) <= 6 and not candidate.endswith("."):
            return candidate
    return ""


_WORKDAY_FACET_TITLE_RULES: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (
        re.compile(r"\b(?:intern|internship|co-op|new\s+college\s+grad|university\s+grad|working\s+student)\b", re.I),
        ("univ", "student", "early career", "campus"),
    ),
    (
        re.compile(r"\b(?:program\s+manager|project\s+manager|tpm)\b", re.I),
        ("program manage", "project manage"),
    ),
    (
        re.compile(r"\b(?:product\s+manager|product\s+management)\b", re.I),
        ("product",),
    ),
    (
        re.compile(
            r"\b(?:engineer|engineering|developer|architect|scientist|researcher|research|software|verification|networking|embedded|systems|infrastructure|platform|machine\s+learning|deep\s+learning|cuda|pytorch|silicon|firmware|hardware|gpu|asic|vlsi|kernel|compiler|devops|sre|robotics)\b",
            re.I,
        ),
        ("software engineering", "engineering", "research", "r&d", "technology"),
    ),
    (
        re.compile(r"\b(?:customer\s+success|onboarding|technical\s+support|support\s+engineer)\b", re.I),
        ("customer success", "customer support", "support", "services"),
    ),
    (
        re.compile(r"\b(?:account\s+executive|sales|business\s+development|sdr|bdr|account\s+manager)\b", re.I),
        ("sales",),
    ),
    (
        re.compile(r"\b(?:marketing|communications|brand|public\s+relations|demand\s+gen)\b", re.I),
        ("marketing", "communications"),
    ),
    (
        re.compile(r"\b(?:accountant|accounting|finance|financial|tax|treasury|payroll|audit|controller)\b", re.I),
        ("finance", "accounting"),
    ),
    (
        re.compile(r"\b(?:counsel|legal|attorney|paralegal|compliance|patent)\b", re.I),
        ("legal",),
    ),
    (
        re.compile(r"\b(?:recruiter|recruiting|talent|human\s+resources|people\s+partner|hrbp)\b", re.I),
        ("human resources", "people", "talent"),
    ),
    (
        re.compile(r"\b(?:operations|supply\s+chain|logistics|procurement|planner)\b", re.I),
        ("operations",),
    ),
)


def _match_workday_facet_department(title: str, facet_departments: list[str]) -> str:
    """Map a Workday posting title onto one of the tenant's observed CXS jobFamilyGroup facet descriptors."""
    if not title or not facet_departments:
        return ""
    title_l = title.lower()
    for desc in sorted(facet_departments, key=len, reverse=True):
        dl = desc.lower()
        if len(dl) >= 4 and re.search(rf"\b{re.escape(dl)}\b", title_l):
            return desc
    for title_re, needles in _WORKDAY_FACET_TITLE_RULES:
        if title_re.search(title):
            for needle in needles:
                for desc in facet_departments:
                    if needle in desc.lower():
                        return desc
    return ""


def _parse_workday_dept_facets(page_data: dict[str, Any]) -> tuple[dict[str, int], list[str]]:
    """Extract board-level department counts and descriptors from Workday CXS POST /jobs facets."""
    facets = page_data.get("facets")
    if not isinstance(facets, list):
        return {}, []
    preferred_params = ("jobFamilyGroup", "department", "jobCategory", "category", "jobFamily")
    by_param: dict[str, list[dict[str, Any]]] = {}
    for f in facets:
        if isinstance(f, dict):
            param = str(f.get("facetParameter") or "").strip()
            vals = f.get("values")
            if param in preferred_params and isinstance(vals, list) and vals:
                by_param[param] = vals
    for param in preferred_params:
        vals = by_param.get(param)
        if not vals:
            continue
        counts: dict[str, int] = {}
        descriptors: list[str] = []
        for entry in vals:
            if not isinstance(entry, dict):
                continue
            desc = str(entry.get("descriptor") or entry.get("label") or "").strip()
            if not desc:
                continue
            descriptors.append(desc)
            cnt = entry.get("count")
            if isinstance(cnt, (int, float)) and not isinstance(cnt, bool) and int(cnt) > 0:
                counts[desc] = counts.get(desc, 0) + int(cnt)
        if descriptors:
            return counts, descriptors
    return {}, []


def _resolve_workday_department_and_team(
    info: dict[str, Any],
    detail: dict[str, Any],
    *,
    clean_desc: str,
    title: str,
    facet_departments: list[str],
) -> tuple[str, str]:
    """Resolve Workday department and team across structured detail fields, description hints, and CXS facets."""
    dept = ""
    for src in (info, detail):
        for key in (
            "jobFamilyGroup",
            "department",
            "category",
            "jobCategory",
            "categories",
            "jobFamily",
            "supervisoryOrganization",
            "function",
            "businessUnit",
            "division",
        ):
            dept = _extract_workday_descriptor(src.get(key))
            if dept:
                break
        if dept:
            break

    team = _extract_workday_descriptor(
        info.get("jobFamily")
        or info.get("team")
        or info.get("supervisoryOrganization")
        or detail.get("jobFamily")
        or detail.get("supervisoryOrganization")
    )
    if not dept:
        dept = _extract_workday_desc_department_hint(clean_desc)
    if not dept and facet_departments:
        dept = _match_workday_facet_department(title, facet_departments)
    if team == dept:
        team = ""
    return dept, team


def _sleep_workday_delay(
    client: ATSHttpClient,
    delay_secs: float,
    *,
    deadline: float | None,
) -> bool:
    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or delay_secs > remaining:
            return False
    if delay_secs > 0:
        if getattr(client, "_has_custom_sleeper", False):
            client._sleeper(delay_secs)
        else:
            time.sleep(delay_secs)
    if deadline is not None and time.monotonic() >= deadline:
        return False
    return True


def _extract_workday(
    client: ATSHttpClient,
    slug: str,
    *,
    max_jobs: int,
    dept_filters: tuple[str, ...],
    kw_filters: tuple[str, ...],
    only_new_jobs: bool,
    seen_job_ids: set[str],
    ownership: OwnershipVerification | None = None,
    deadline: float | None = None,
    baseline: bool = False,
    prefetched_first_page: dict[str, Any] | None = None,
    request_delay: float = WORKDAY_REQUEST_DELAY_SECS,
) -> CompanyExtractionResult:
    """Paginate Workday CXS POST /jobs (limit<=20) and sequentially GET details with delay & deadline checks."""
    parsed_wd = parse_workday_board_slug(slug)
    if parsed_wd is None:
        return CompanyExtractionResult(
            input_raw=slug,
            status="error",
            ats_provider="workday",
            board_slug=slug,
            error=f"Invalid Workday board slug: {slug!r}",
        )
    tenant, shard, site = parsed_wd
    base_cxs = _workday_cxs_base_url(tenant, shard, site)
    list_url = f"{base_cxs}/jobs"
    web_board_url = board_web_url("workday", slug)

    offset = 0
    total_open = 0
    board_name = tenant
    dept_counts: dict[str, int] = {}
    facet_dept_counts: dict[str, int] = {}
    facet_departments: list[str] = []
    wp_counts: dict[str, int] = {}
    all_ids: list[str] = []
    meta_hits: list[dict[str, Any]] = []
    body_fallback_candidates: list[dict[str, Any]] = []
    deadline_reached = False
    made_http_request = prefetched_first_page is not None
    page_limit = min(WORKDAY_PAGE_SIZE, 20)

    for _page in range(WORKDAY_MAX_LIST_PAGES):
        if offset == 0 and isinstance(prefetched_first_page, dict):
            page_data = prefetched_first_page
        else:
            if deadline is not None and time.monotonic() >= deadline:
                deadline_reached = True
                break
            if made_http_request:
                if not _sleep_workday_delay(client, request_delay, deadline=deadline):
                    deadline_reached = True
                    break
            resp = client.post_json(
                list_url,
                {
                    "appliedFacets": {},
                    "limit": page_limit,
                    "offset": offset,
                    "searchText": "",
                },
                accept_404=True,
            )
            made_http_request = True
            if resp.status == 404 or not isinstance(resp.data, dict):
                if offset == 0:
                    return CompanyExtractionResult(
                        input_raw=slug,
                        status="not_found",
                        ats_provider="workday",
                        board_slug=slug,
                        board_url=web_board_url,
                    )
                break
            page_data = resp.data

        # Workday CXS typically populates `total` and `facets` only on offset=0 and returns 0 on subsequent pages.
        if offset == 0 and not facet_departments:
            facet_dept_counts, facet_departments = _parse_workday_dept_facets(page_data)
        raw_total = int(page_data.get("total") or 0)
        if offset == 0 and raw_total > 0:
            total_open = raw_total
        elif raw_total > total_open:
            total_open = raw_total

        postings = page_data.get("jobPostings") or []
        if not postings:
            break

        for item in postings:
            if not isinstance(item, dict):
                continue
            ext_path = _sanitize_workday_external_path(str(item.get("externalPath") or ""))
            if not ext_path:
                continue
            raw_id = ext_path.lstrip("/")
            job_uid = f"workday:{slug}:{raw_id}"
            all_ids.append(job_uid)

            title = str(item.get("title") or "").strip()
            loc_text = str(item.get("locationsText") or "").strip()
            posted_on_raw = str(item.get("postedOn") or "").strip()
            remote_raw = str(item.get("remoteType") or "").strip()
            bullets = [str(b).strip() for b in (item.get("bulletFields") or []) if b is not None and str(b).strip()]
            wp = infer_workplace_type(explicit=remote_raw, location=loc_text, title=title)
            wp_counts[wp] = wp_counts.get(wp, 0) + 1

            is_new = job_uid not in seen_job_ids
            if only_new_jobs and not is_new:
                continue

            summary_entry = {
                "raw_id": raw_id,
                "job_uid": job_uid,
                "external_path": ext_path,
                "title": title,
                "locations_text": loc_text,
                "posted_on": posted_on_raw,
                "remote_type": remote_raw,
                "bullet_fields": bullets,
                "is_new": is_new,
            }
            if matches_keywords((title, loc_text, " ".join(bullets)), kw_filters):
                meta_hits.append(summary_entry)
            elif kw_filters:
                body_fallback_candidates.append(summary_entry)

        page_count = len(postings)
        del postings
        del page_data
        offset += page_count

        if total_open > 0 and offset >= total_open:
            break
        if offset >= WORKDAY_MAX_OFFSET or page_count < page_limit:
            break
        if baseline:
            continue
        if not dept_filters and not kw_filters and len(meta_hits) >= max_jobs:
            break
        if not dept_filters and kw_filters and len(meta_hits) >= max_jobs:
            break
        if (dept_filters or kw_filters) and not only_new_jobs and (
            len(meta_hits) + len(body_fallback_candidates)
        ) >= max(max_jobs * 3, 60):
            break

    if total_open == 0 and all_ids:
        total_open = len(all_ids)

    if baseline:
        to_fetch: list[dict[str, Any]] = []
    elif dept_filters:
        cap = max(max_jobs * 3, 60)
        if kw_filters:
            need_more = max(0, cap - len(meta_hits))
            fallback_cap = min(len(body_fallback_candidates), max(need_more, 30), 60)
            to_fetch = meta_hits[:cap] + body_fallback_candidates[:fallback_cap]
        else:
            to_fetch = meta_hits[:cap]
    elif kw_filters:
        need_more = max(0, max_jobs - len(meta_hits))
        fallback_cap = min(len(body_fallback_candidates), max(need_more * 2, 30), 60)
        to_fetch = meta_hits[:max_jobs] + body_fallback_candidates[:fallback_cap]
    else:
        to_fetch = meta_hits[:max_jobs]

    del meta_hits
    del body_fallback_candidates

    jobs: list[dict[str, Any]] = []
    for summary in to_fetch:
        if len(jobs) >= max_jobs:
            break
        if deadline is not None and time.monotonic() >= deadline:
            deadline_reached = True
            break
        if made_http_request or jobs:
            if not _sleep_workday_delay(client, request_delay, deadline=deadline):
                deadline_reached = True
                break

        det_url = f"{base_cxs}{summary['external_path']}"
        try:
            det_resp = client.get_json(det_url, accept_404=True)
            made_http_request = True
        except ATSHttpError:
            made_http_request = True
            continue
        if det_resp.status == 404 or not isinstance(det_resp.data, dict):
            continue

        detail = strip_recruiter_pii_fields(det_resp.data)
        info = detail.get("jobPostingInfo")
        if not isinstance(info, dict):
            info = detail

        title = str(info.get("title") or summary["title"]).strip()
        job_req_id = str(
            info.get("jobReqId") or (summary["bullet_fields"][0] if summary["bullet_fields"] else "")
        ).strip()

        primary_loc = str(info.get("location") or summary["locations_text"]).strip()
        add_locs = [
            str(x).strip()
            for x in (info.get("additionalLocations") or [])
            if x and str(x).strip()
        ]
        all_locs = list(dict.fromkeys(x for x in [primary_loc, *add_locs] if x))
        loc = "; ".join(all_locs)

        posted_on_raw = str(info.get("postedOn") or summary["posted_on"]).strip()
        _, published_at = _parse_workday_posted_on(posted_on_raw, info.get("startDate"))

        raw_desc = str(info.get("jobDescription") or "")
        unescape_needed = bool(raw_desc and "<" not in raw_desc and "&lt;" in raw_desc)
        clean_desc = html_to_clean_text(raw_desc, unescape_first=unescape_needed) if raw_desc else ""

        dept, team = _resolve_workday_department_and_team(
            info,
            detail,
            clean_desc=clean_desc,
            title=title,
            facet_departments=facet_departments,
        )
        if dept:
            dept_counts[dept] = dept_counts.get(dept, 0) + 1

        if not matches_department(dept, team, dept_filters):
            del detail
            continue

        if not matches_keywords((title, dept, team, loc, clean_desc, job_req_id), kw_filters):
            del detail
            continue

        wp = infer_workplace_type(
            explicit=str(info.get("remoteType") or summary["remote_type"] or ""),
            location=loc,
            title=title,
        )
        ext_url = str(info.get("externalUrl") or "").strip()
        canonical_job_url = f"{web_board_url}{summary['external_path']}"
        source_url = ext_url or canonical_job_url
        apply_url = ext_url or canonical_job_url

        comp_name = str(info.get("companyName") or detail.get("companyName") or "").strip()
        if comp_name and board_name == tenant:
            board_name = comp_name

        extra_meta: dict[str, Any] = {"external_path": summary["external_path"]}
        if job_req_id:
            extra_meta["job_req_id"] = job_req_id
        if posted_on_raw:
            extra_meta["posted_on"] = posted_on_raw

        del detail
        jobs.append(
            _build_job_record(
                ats_provider="workday",
                board_slug=slug,
                raw_id=summary["raw_id"],
                display_id=job_req_id or summary["raw_id"],
                company=board_name or tenant,
                title=title,
                department=dept,
                team=team,
                location=loc,
                workplace_type=wp,
                employment_type=str(info.get("timeType") or ""),
                published_at=published_at,
                updated_at=published_at,
                source_url=source_url,
                apply_url=apply_url,
                description_text=clean_desc,
                extra_meta=extra_meta,
                is_new=summary["is_new"] if only_new_jobs or seen_job_ids else None,
            )
        )

    return CompanyExtractionResult(
        input_raw=slug,
        status="extracted" if jobs else ("no_matching_jobs" if total_open > 0 else "not_found"),
        ats_provider="workday",
        board_slug=slug,
        board_name=board_name,
        board_url=web_board_url,
        ownership=ownership,
        total_open_roles=total_open,
        matched_jobs_total=len(jobs),
        jobs=jobs,
        all_board_job_ids=all_ids,
        board_department_counts=facet_dept_counts or dept_counts,
        board_workplace_counts=wp_counts,
        deadline_reached=deadline_reached,
    )


# ---------------------------------------------------------------------------
# Tier-0 + Tier-2 Discovery (Strictly allowlisted ATS/Workday hosts, NO redirects, NO customer domain fetch)
# ---------------------------------------------------------------------------


@dataclass
class _ProbeCandidate:
    provider: str
    slug: str
    total_jobs: int
    board_name: str
    sample_urls: list[str]
    latest_ts: datetime | None
    ownership: OwnershipVerification
    prefetched_ashby: CompanyExtractionResult | None = None
    prefetched_workday_page: dict[str, Any] | None = None
    deadline_reached: bool = False

    def rank_key(self) -> tuple[int, int, int]:
        domain_bonus = 1 if "absolute_url_host" in self.ownership.matched_signals else 0
        recency_bucket = 0
        if self.latest_ts is not None:
            age = datetime.now(timezone.utc) - self.latest_ts
            if age <= timedelta(days=180):
                recency_bucket = 2
            elif age <= timedelta(days=365):
                recency_bucket = 1
        return (domain_bonus, recency_bucket, self.total_jobs)


def _probe_single_ats(
    client: ATSHttpClient,
    target: ParsedCompanyInput,
    provider: str,
    slug: str,
    *,
    max_jobs: int,
    dept_filters: tuple[str, ...],
    kw_filters: tuple[str, ...],
    only_new_jobs: bool,
    seen_job_ids: set[str],
    deadline: float | None = None,
) -> _ProbeCandidate | None:
    quoted = urllib.parse.quote(slug, safe="-_.")
    try:
        if provider == "greenhouse":
            url = f"https://boards-api.greenhouse.io/v1/boards/{quoted}/jobs"
            resp = client.get_json(url, accept_404=True)
            if resp.status == 404 or not isinstance(resp.data, dict):
                return None
            jobs = resp.data.get("jobs") or []
            total = len(jobs)
            board_name = ""
            sample_urls: list[str] = []
            latest_ts: datetime | None = None
            for j in jobs[:25]:
                if isinstance(j, dict):
                    if not board_name and j.get("company_name"):
                        board_name = str(j["company_name"]).strip()
                    if j.get("absolute_url"):
                        sample_urls.append(str(j["absolute_url"]))
                    dt = _parse_iso_or_epoch_ts(j.get("updated_at") or j.get("first_published"))
                    if dt is not None and (latest_ts is None or dt > latest_ts):
                        latest_ts = dt
            del jobs
            ownership = verify_slug_ownership(
                target, ats_provider="greenhouse", board_slug=slug, total_jobs=total, board_name=board_name, sample_job_urls=sample_urls
            )
            if not ownership.verified:
                return None
            return _ProbeCandidate("greenhouse", slug, total, board_name or slug, sample_urls, latest_ts, ownership)

        if provider in ("lever", "lever_eu"):
            host = "api.eu.lever.co" if provider == "lever_eu" else "api.lever.co"
            url = f"https://{host}/v0/postings/{quoted}?mode=json&limit=5"
            resp = client.get_json(url, accept_404=True)
            if resp.status == 404 or not isinstance(resp.data, list):
                return None
            jobs = resp.data
            total_sample = len(jobs)
            sample_urls = [str(j.get("hostedUrl")) for j in jobs if isinstance(j, dict) and j.get("hostedUrl")]
            latest_ts = None
            for j in jobs:
                if isinstance(j, dict):
                    dt = _parse_iso_or_epoch_ts(j.get("createdAt"))
                    if dt is not None and (latest_ts is None or dt > latest_ts):
                        latest_ts = dt
            ownership = verify_slug_ownership(
                target, ats_provider=provider, board_slug=slug, total_jobs=total_sample, board_name="", sample_job_urls=sample_urls
            )
            if not ownership.verified:
                return None
            # Lever probe uses limit=5, so give non-trivial baseline score (>=5) if full count unknown yet.
            return _ProbeCandidate(provider, slug, 50 if total_sample == 5 else total_sample, slug, sample_urls, latest_ts, ownership)

        if provider == "ashby":
            url = f"https://api.ashbyhq.com/posting-api/job-board/{quoted}?includeCompensation=true"
            resp = client.get_json(
                url,
                accept_404=True,
                process_fn=lambda payload: _process_ashby_payload(
                    payload,
                    slug,
                    max_jobs=max_jobs,
                    dept_filters=dept_filters,
                    kw_filters=kw_filters,
                    only_new_jobs=only_new_jobs,
                    seen_job_ids=seen_job_ids,
                ),
            )
            if resp.status == 404 or not isinstance(resp.data, dict):
                return None
            stats = resp.data
            if resp.large_board_gated:
                gc.collect()
            ownership = verify_slug_ownership(
                target,
                ats_provider="ashby",
                board_slug=slug,
                total_jobs=stats["total_open"],
                board_name="",
                sample_job_urls=stats["sample_urls"],
            )
            if not ownership.verified:
                return None
            prefetched = CompanyExtractionResult(
                input_raw=target.raw,
                status="extracted" if stats["matched"] else "no_matching_jobs",
                ats_provider="ashby",
                board_slug=slug,
                board_name=slug,
                board_url=board_web_url("ashby", slug),
                ownership=ownership,
                total_open_roles=stats["total_open"],
                matched_jobs_total=stats["matched_total"],
                jobs=stats["matched"],
                all_board_job_ids=stats["all_ids"],
                board_department_counts=stats["dept_counts"],
                board_workplace_counts=stats["wp_counts"],
                large_board_gated=resp.large_board_gated,
            )
            return _ProbeCandidate(
                "ashby", slug, stats["total_open"], slug, stats["sample_urls"], stats["latest_ts"], ownership, prefetched_ashby=prefetched
            )

        if provider == "smartrecruiters":
            url = f"https://api.smartrecruiters.com/v1/companies/{quoted}/postings?limit=5&offset=0"
            resp = client.get_json(url, accept_404=True)
            if resp.status == 404 or not isinstance(resp.data, dict):
                return None
            total = int(resp.data.get("totalFound") or 0)
            content = resp.data.get("content") or []
            board_name = ""
            latest_ts = None
            for item in content:
                if isinstance(item, dict):
                    if not board_name and isinstance(item.get("company"), dict):
                        board_name = str(item["company"].get("name") or "").strip()
                    dt = _parse_iso_or_epoch_ts(item.get("releasedDate"))
                    if dt is not None and (latest_ts is None or dt > latest_ts):
                        latest_ts = dt
            ownership = verify_slug_ownership(
                target, ats_provider="smartrecruiters", board_slug=slug, total_jobs=total, board_name=board_name, sample_job_urls=()
            )
            if not ownership.verified:
                return None
            return _ProbeCandidate("smartrecruiters", slug, total, board_name or slug, [], latest_ts, ownership)

        if provider == "workable":
            url = f"https://apply.workable.com/api/v1/widget/accounts/{quoted}"
            resp = client.get_json(url, accept_404=True)
            if resp.status == 404 or not isinstance(resp.data, dict):
                return None
            board_name = str(resp.data.get("name") or "").strip()
            jobs = resp.data.get("jobs") or []
            total = len(jobs)
            sample_urls = [str(j.get("url")) for j in jobs[:10] if isinstance(j, dict) and j.get("url")]
            latest_ts = None
            for j in jobs[:15]:
                if isinstance(j, dict):
                    dt = _parse_iso_or_epoch_ts(j.get("published_on") or j.get("created_at"))
                    if dt is not None and (latest_ts is None or dt > latest_ts):
                        latest_ts = dt
            ownership = verify_slug_ownership(
                target, ats_provider="workable", board_slug=slug, total_jobs=total, board_name=board_name, sample_job_urls=sample_urls
            )
            if not ownership.verified:
                return None
            return _ProbeCandidate("workable", slug, total, board_name or slug, sample_urls, latest_ts, ownership)

        if provider == "workday":
            mapped = resolve_workday_tenant(slug)
            if mapped is None:
                return None
            tenant, shard, site = mapped
            board_slug = format_workday_board_slug(tenant, shard, site)
            if deadline is not None and time.monotonic() >= deadline:
                return _ProbeCandidate(
                    "workday",
                    board_slug,
                    0,
                    tenant,
                    [],
                    None,
                    OwnershipVerification(True, "curated_workday_map_deadline", ("curated_workday_map",)),
                    deadline_reached=True,
                )
            list_url = f"{_workday_cxs_base_url(tenant, shard, site)}/jobs"
            resp = client.post_json(
                list_url,
                {
                    "appliedFacets": {},
                    "limit": min(WORKDAY_PAGE_SIZE, 20),
                    "offset": 0,
                    "searchText": "",
                },
                accept_404=True,
            )
            if resp.status == 404 or not isinstance(resp.data, dict):
                return None
            postings = resp.data.get("jobPostings") or []
            total = int(resp.data.get("total") or 0)
            if total <= 0 and isinstance(postings, list):
                total = len(postings)
            web_base = board_web_url("workday", board_slug)
            sample_urls = [
                f"{web_base}{_sanitize_workday_external_path(str(p.get('externalPath') or ''))}"
                for p in postings[:10]
                if isinstance(p, dict) and p.get("externalPath")
            ]
            latest_ts = None
            for p in postings[:15]:
                if isinstance(p, dict):
                    dt, _ = _parse_workday_posted_on(p.get("postedOn"))
                    if dt is not None and (latest_ts is None or dt > latest_ts):
                        latest_ts = dt
            ownership = verify_slug_ownership(
                target,
                ats_provider="workday",
                board_slug=board_slug,
                total_jobs=total,
                board_name=tenant,
                sample_job_urls=sample_urls,
            )
            if not ownership.verified:
                return None
            return _ProbeCandidate(
                "workday",
                board_slug,
                total,
                tenant,
                sample_urls,
                latest_ts,
                ownership,
                prefetched_workday_page=resp.data,
            )
    except ATSHttpError:
        return None
    return None


def discover_ats_board(
    client: ATSHttpClient,
    raw_company: str,
    *,
    max_jobs: int = DEFAULT_MAX_JOBS_PER_COMPANY,
    dept_filters: tuple[str, ...] = (),
    kw_filters: tuple[str, ...] = (),
    only_new_jobs: bool = False,
    seen_job_ids: set[str] | None = None,
    deadline: float | None = None,
) -> tuple[ParsedCompanyInput, _ProbeCandidate | None]:
    """Resolve company target using ONLY Tier-0 explicit ATS URL parsing and Tier-2 5-host ATS probes."""
    target = parse_company_input(raw_company)
    seen = seen_job_ids or set()

    if target.kind == "tier0_url" and target.explicit_provider and target.explicit_slug:
        cand = _ProbeCandidate(
            provider=target.explicit_provider,
            slug=target.explicit_slug,
            total_jobs=1,
            board_name=target.explicit_slug,
            sample_urls=[],
            latest_ts=datetime.now(timezone.utc),
            ownership=OwnershipVerification(True, "tier0_explicit_ats_url", ("tier0_url",)),
        )
        return target, cand

    # Tier-2 discovery: probe distinct ATS hosts concurrently (1 req/host) for each candidate slug.
    best_candidates: list[_ProbeCandidate] = []
    for slug in target.candidate_slugs:
        with ThreadPoolExecutor(max_workers=len(_TIER2_PROVIDER_ORDER)) as pool:
            futures = [
                pool.submit(
                    _probe_single_ats,
                    client,
                    target,
                    provider,
                    slug,
                    max_jobs=max_jobs,
                    dept_filters=dept_filters,
                    kw_filters=kw_filters,
                    only_new_jobs=only_new_jobs,
                    seen_job_ids=seen,
                    deadline=deadline,
                )
                for provider in _TIER2_PROVIDER_ORDER
            ]
            for fut in futures:
                res = fut.result()
                if res is not None:
                    best_candidates.append(res)
        if best_candidates:
            # Once a candidate slug yields verified active ATS board(s), pick the highest-ranked active one.
            break

    if not best_candidates:
        return target, None

    best_candidates.sort(key=lambda c: c.rank_key(), reverse=True)
    return target, best_candidates[0]


def extract_company_jobs(
    client: ATSHttpClient,
    raw_company: str,
    *,
    max_jobs_per_company: int = DEFAULT_MAX_JOBS_PER_COMPANY,
    department_filter: Any = None,
    keyword_filter: Any = None,
    only_new_jobs: bool = False,
    seen_job_ids: set[str] | None = None,
    include_workable_details: bool | None = None,
    deadline: float | None = None,
    baseline: bool = False,
) -> CompanyExtractionResult:
    """Discover and extract normalized, PII-scrubbed job postings for one company.

    ``deadline`` (``time.monotonic()`` timestamp) lets slow multi-request boards (SmartRecruiters) stop cleanly
    and return partial results. ``baseline`` makes the result carry the complete board ID list for snapshotting.
    """
    clamped_max = coerce_max_jobs(max_jobs_per_company)
    dept_filters = normalize_filter_terms(department_filter)
    kw_filters = normalize_filter_terms(keyword_filter)
    seen = seen_job_ids or set()

    try:
        target, winner = discover_ats_board(
            client,
            raw_company,
            max_jobs=clamped_max,
            dept_filters=dept_filters,
            kw_filters=kw_filters,
            only_new_jobs=only_new_jobs,
            seen_job_ids=seen,
            deadline=deadline,
        )
    except ValueError as exc:
        return CompanyExtractionResult(input_raw=raw_company, status="error", error=str(exc))
    except ATSHttpError as exc:
        return CompanyExtractionResult(input_raw=raw_company, status="error", error=str(exc))

    if winner is None:
        return CompanyExtractionResult(
            input_raw=raw_company,
            status="not_found",
            error="No ownership-verified active ATS board found via Tier-0/Tier-2 discovery",
        )

    if winner.deadline_reached:
        return CompanyExtractionResult(
            input_raw=raw_company,
            status="no_matching_jobs",
            ats_provider=winner.provider,
            board_slug=winner.slug,
            board_name=winner.board_name,
            board_url=board_web_url(winner.provider, winner.slug),
            ownership=winner.ownership,
            deadline_reached=True,
        )

    try:
        if winner.prefetched_ashby is not None:
            result = winner.prefetched_ashby
            result.input_raw = raw_company
            return result

        if winner.provider == "greenhouse":
            result = _extract_greenhouse(
                client,
                winner.slug,
                max_jobs=clamped_max,
                dept_filters=dept_filters,
                kw_filters=kw_filters,
                only_new_jobs=only_new_jobs,
                seen_job_ids=seen,
                ownership=winner.ownership,
            )
        elif winner.provider in ("lever", "lever_eu"):
            region = "eu" if winner.provider == "lever_eu" else "us"
            result = _extract_lever(
                client,
                winner.slug,
                region=region,
                max_jobs=clamped_max,
                dept_filters=dept_filters,
                kw_filters=kw_filters,
                only_new_jobs=only_new_jobs,
                seen_job_ids=seen,
                ownership=winner.ownership,
            )
        elif winner.provider == "ashby":
            result = _extract_ashby(
                client,
                winner.slug,
                max_jobs=clamped_max,
                dept_filters=dept_filters,
                kw_filters=kw_filters,
                only_new_jobs=only_new_jobs,
                seen_job_ids=seen,
                ownership=winner.ownership,
            )
        elif winner.provider == "smartrecruiters":
            result = _extract_smartrecruiters(
                client,
                winner.slug,
                max_jobs=clamped_max,
                dept_filters=dept_filters,
                kw_filters=kw_filters,
                only_new_jobs=only_new_jobs,
                seen_job_ids=seen,
                ownership=winner.ownership,
                deadline=deadline,
                baseline=baseline,
            )
        elif winner.provider == "workable":
            result = _extract_workable(
                client,
                winner.slug,
                max_jobs=clamped_max,
                dept_filters=dept_filters,
                kw_filters=kw_filters,
                only_new_jobs=only_new_jobs,
                seen_job_ids=seen,
                include_workable_details=include_workable_details,
                ownership=winner.ownership,
            )
        elif winner.provider == "workday":
            result = _extract_workday(
                client,
                winner.slug,
                max_jobs=clamped_max,
                dept_filters=dept_filters,
                kw_filters=kw_filters,
                only_new_jobs=only_new_jobs,
                seen_job_ids=seen,
                ownership=winner.ownership,
                deadline=deadline,
                baseline=baseline,
                prefetched_first_page=winner.prefetched_workday_page,
            )
        else:
            return CompanyExtractionResult(input_raw=raw_company, status="error", error=f"Unsupported provider {winner.provider}")

        result.input_raw = raw_company
        return result
    except ATSHttpError as exc:
        return CompanyExtractionResult(
            input_raw=raw_company,
            status="error",
            ats_provider=winner.provider,
            board_slug=winner.slug,
            board_url=board_web_url(winner.provider, winner.slug),
            error=str(exc),
        )
