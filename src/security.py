#!/usr/bin/env python3
"""Security, Tier-0/Tier-2 ATS discovery constraints, SlugOwnershipVerifier, SSRF pinning, and PII scrubbing."""

from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import re
import socket
from typing import Any
import urllib.parse

# Strict outbound allowlist: ONLY official public ATS API hosts (5 static ATS API hosts + Workday CXS regex).
# Customer domains are NEVER fetched (Tier-1 crawling is forbidden by War-Room spec).
ALLOWED_ATS_HOSTS: frozenset[str] = frozenset(
    {
        "boards-api.greenhouse.io",
        "api.lever.co",
        "api.eu.lever.co",
        "api.ashbyhq.com",
        "api.smartrecruiters.com",
        "apply.workable.com",
    }
)

WORKDAY_HOST_RE = re.compile(r"^[a-z0-9-]+\.wd\d+\.myworkdayjobs\.com$")
WORKDAY_SITE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_WORKDAY_LOCALE_RE = re.compile(r"^[a-z]{2}(?:-[A-Za-z]{2,4})?$")
WORKDAY_MAX_TENANT_MAP_ENTRIES = 100

# Curated static Fortune 500 tenant -> (shard, site) map (never brute-forced; max 100 entries).
WORKDAY_TENANT_MAP: dict[str, tuple[str, str]] = {
    "nvidia": ("wd5", "NVIDIAExternalCareerSite"),
    "salesforce": ("wd12", "External_Career_Site"),
    "mastercard": ("wd1", "CorporateCareers"),
    "adobe": ("wd5", "external_experienced"),
}

# Shared ATS web/API hosts that do NOT constitute a customer custom domain in SlugOwnershipVerifier.
SHARED_ATS_DOMAINS: frozenset[str] = frozenset(
    {
        "greenhouse.io",
        "lever.co",
        "ashbyhq.com",
        "smartrecruiters.com",
        "workable.com",
        "myworkdayjobs.com",
    }
)

SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
DOMAIN_SUFFIX_STRIP_RE = re.compile(r"(?:hq|app|ai|io)$", re.IGNORECASE)
COMPANY_LEGAL_SUFFIX_RE = re.compile(
    r"\b(?:inc|incorporated|llc|ltd|limited|corp|corporation|gmbh|ag|sa|plc|group|labs|technologies|technology|hq|app|ai|io)\b",
    re.IGNORECASE,
)

_CCTLD_SECOND_LEVEL_LABELS: frozenset[str] = frozenset(
    {
        "ac",
        "biz",
        "co",
        "com",
        "edu",
        "go",
        "gov",
        "gr",
        "id",
        "info",
        "lg",
        "me",
        "mil",
        "ne",
        "net",
        "nic",
        "or",
        "org",
        "sch",
    }
)

# PII scrubbing patterns for job descriptions (recruiter contact info removal).
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_INTL_PHONE_RE = re.compile(r"(?<!\w)\+\d{1,3}(?:[\s.-]?\(?\d{1,5}\)?){2,5}(?!\w)")
_PHONE_RE = re.compile(
    r"(?<!\$)(?<!\d)(?:\(\d{2,4}\)|\d{3})[\s.-]\d{3,4}[\s.-]\d{4}(?!\d)"
)
_CONTACT_NAME_ROLE_RE = re.compile(
    r"(?m)^[A-ZÀ-ÖØ-Þ][A-Za-zÀ-ÖØ-öø-ÿ' .-]{1,50}\s*\((?:Fachabteilung|Fachbereich|Personalabteilung|Recruiting|HR|Talent Acquisition)\)"
)
_LINKEDIN_PERSON_RE = re.compile(
    r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/in/[A-Za-z0-9_%\-]+/?(?:\?[^\s<>)\"']*)?",
    re.IGNORECASE,
)
_RECRUITER_FIELD_KEYS: frozenset[str] = frozenset(
    {
        "creator",
        "recruiter",
        "recruiters",
        "hiringmanager",
        "hiring_manager",
        "owner",
        "contact",
        "contacts",
        "contactemail",
        "contact_email",
        "contactname",
        "contact_name",
        "author",
        "poster",
    }
)

ResolvedTarget = tuple[int, int, int, tuple[Any, ...]]
DNS_RESOLVER: Any = None


@dataclass(frozen=True)
class ParsedCompanyInput:
    """Normalized representation of a user company target (Tier-0 ATS URL, domain, or bare slug)."""

    raw: str
    kind: str  # "tier0_url" | "domain" | "slug"
    explicit_provider: str | None = None  # "greenhouse" | "lever" | "lever_eu" | "ashby" | "smartrecruiters" | "workable" | "workday"
    explicit_slug: str | None = None
    requested_domain: str | None = None
    candidate_slugs: tuple[str, ...] = ()
    canonical_stem: str = ""


@dataclass(frozen=True)
class OwnershipVerification:
    """Result of SlugOwnershipVerifier audit on a candidate ATS board."""

    verified: bool
    reason: str
    matched_signals: tuple[str, ...] = ()


def is_valid_slug(slug: str) -> bool:
    """Validate slug syntax against path traversal and unexpected characters."""
    if not isinstance(slug, str):
        return False
    cleaned = slug.strip()
    if not cleaned or ".." in cleaned or cleaned.startswith("."):
        return False
    return bool(SAFE_SLUG_RE.match(cleaned))


def is_valid_workday_site(site: str) -> bool:
    """Validate Workday career site path segment without path traversal."""
    if not isinstance(site, str):
        return False
    cleaned = site.strip()
    if not cleaned or ".." in cleaned or cleaned.startswith("."):
        return False
    return bool(WORKDAY_SITE_RE.fullmatch(cleaned))


def is_allowed_workday_host(host: str) -> bool:
    """Return True iff host matches strict ^[a-z0-9-]+\\.wd\\d+\\.myworkdayjobs\\.com$."""
    norm = (host or "").strip().lower().rstrip(".")
    if not norm or "\n" in norm or "\r" in norm:
        return False
    return bool(WORKDAY_HOST_RE.fullmatch(norm))


def is_allowed_ats_host(host: str) -> bool:
    """Return True iff host is in ALLOWED_ATS_HOSTS or matches the Workday CXS host regex."""
    norm = (host or "").strip().lower().rstrip(".")
    if not norm or "\n" in norm or "\r" in norm:
        return False
    return norm in ALLOWED_ATS_HOSTS or is_allowed_workday_host(norm)


def format_workday_board_slug(tenant: str, shard: str, site: str) -> str:
    """Format canonical Workday board slug as '{tenant}.{shard}/{site}'."""
    return f"{tenant.strip().lower()}.{shard.strip().lower()}/{site.strip()}"


def parse_workday_board_slug(board_slug: str) -> tuple[str, str, str] | None:
    """Parse '{tenant}.{shard}/{site}' into validated (tenant, shard, site) or None."""
    if not isinstance(board_slug, str) or "/" not in board_slug:
        return None
    host_prefix, site = board_slug.split("/", 1)
    if "." not in host_prefix:
        return None
    tenant, shard = host_prefix.split(".", 1)
    tenant_l = tenant.strip().lower()
    shard_l = shard.strip().lower()
    site_s = site.strip()
    if not is_allowed_workday_host(f"{tenant_l}.{shard_l}.myworkdayjobs.com"):
        return None
    if not is_valid_workday_site(site_s):
        return None
    return tenant_l, shard_l, site_s


def resolve_workday_tenant(tenant: str) -> tuple[str, str, str] | None:
    """Resolve a known Fortune 500 tenant from the bounded static WORKDAY_TENANT_MAP."""
    if len(WORKDAY_TENANT_MAP) > WORKDAY_MAX_TENANT_MAP_ENTRIES:
        raise ValueError(f"WORKDAY_TENANT_MAP exceeds {WORKDAY_MAX_TENANT_MAP_ENTRIES} entry cap")
    key = (tenant or "").strip().lower()
    mapped = WORKDAY_TENANT_MAP.get(key)
    if mapped is None:
        return None
    shard, site = mapped
    shard_l = shard.strip().lower()
    site_s = site.strip()
    if not is_allowed_workday_host(f"{key}.{shard_l}.myworkdayjobs.com") or not is_valid_workday_site(site_s):
        return None
    return key, shard_l, site_s


def extract_registrable_domain(raw_url_or_host: str) -> str:
    """Extract lowercase registrable domain (handling ccTLDs like co.uk, com.vn)."""
    text = (raw_url_or_host or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = f"https://{text}"
    parsed = urllib.parse.urlparse(text)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return ""
    if host.startswith("www.") and len(host) > 4:
        host = host[4:]
    parts = [p for p in host.split(".") if p]
    if len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in _CCTLD_SECOND_LEVEL_LABELS:
        return ".".join(parts[-3:])
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return host


def strip_brand_suffixes(stem: str) -> str:
    """Strip common tech/company domain suffixes (hq, app, ai, io) iteratively if result stays non-empty."""
    cleaned = re.sub(r"[^a-z0-9]", "", (stem or "").lower())
    while len(cleaned) > 2:
        nxt = DOMAIN_SUFFIX_STRIP_RE.sub("", cleaned)
        if nxt == cleaned or not nxt:
            break
        cleaned = nxt
    return cleaned


def _derive_slug_candidates_from_stem(raw_stem: str) -> tuple[str, ...]:
    """Produce ordered unique ATS slug candidates from a domain label or slug."""
    candidates: list[str] = []
    seen: set[str] = set()

    def _add(val: str) -> None:
        v = val.strip()
        if v and is_valid_slug(v) and v.lower() not in seen:
            seen.add(v.lower())
            candidates.append(v)

    _add(raw_stem)
    stripped_alnum = DOMAIN_SUFFIX_STRIP_RE.sub("", raw_stem)
    if stripped_alnum and stripped_alnum != raw_stem:
        _add(stripped_alnum)
    if "-" in raw_stem or "_" in raw_stem:
        compact = re.sub(r"[-_]+", "", raw_stem)
        _add(compact)
        compact_stripped = DOMAIN_SUFFIX_STRIP_RE.sub("", compact)
        if compact_stripped:
            _add(compact_stripped)

    return tuple(candidates)


def _parse_tier0_ats_url(raw: str) -> ParsedCompanyInput | None:
    """Parse known ATS board/API URLs strictly into (provider, slug) without performing network I/O."""
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        return None
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    parts = [urllib.parse.unquote(p) for p in parsed.path.split("/") if p]
    qs = urllib.parse.parse_qs(parsed.query)

    # Greenhouse
    if host in ("boards.greenhouse.io", "job-boards.greenhouse.io", "boards.eu.greenhouse.io", "job-boards.eu.greenhouse.io"):
        slug = ""
        if parts and parts[0] == "embed" and qs.get("for"):
            slug = qs["for"][0]
        elif parts:
            slug = parts[0]
        if is_valid_slug(slug):
            return ParsedCompanyInput(
                raw=raw,
                kind="tier0_url",
                explicit_provider="greenhouse",
                explicit_slug=slug,
                candidate_slugs=(slug,),
                canonical_stem=strip_brand_suffixes(slug),
            )
    if host == "boards-api.greenhouse.io" and len(parts) >= 3 and parts[0] == "v1" and parts[1] == "boards":
        slug = parts[2]
        if is_valid_slug(slug):
            return ParsedCompanyInput(
                raw=raw,
                kind="tier0_url",
                explicit_provider="greenhouse",
                explicit_slug=slug,
                candidate_slugs=(slug,),
                canonical_stem=strip_brand_suffixes(slug),
            )

    # Lever US / EU
    if host in ("jobs.lever.co", "jobs.eu.lever.co") and parts:
        slug = parts[0]
        provider = "lever_eu" if host == "jobs.eu.lever.co" else "lever"
        if is_valid_slug(slug):
            return ParsedCompanyInput(
                raw=raw,
                kind="tier0_url",
                explicit_provider=provider,
                explicit_slug=slug,
                candidate_slugs=(slug,),
                canonical_stem=strip_brand_suffixes(slug),
            )
    if host in ("api.lever.co", "api.eu.lever.co") and len(parts) >= 3 and parts[0] == "v0" and parts[1] == "postings":
        slug = parts[2]
        provider = "lever_eu" if host == "api.eu.lever.co" else "lever"
        if is_valid_slug(slug):
            return ParsedCompanyInput(
                raw=raw,
                kind="tier0_url",
                explicit_provider=provider,
                explicit_slug=slug,
                candidate_slugs=(slug,),
                canonical_stem=strip_brand_suffixes(slug),
            )

    # Ashby
    if host == "jobs.ashbyhq.com" and parts:
        slug = parts[0]
        if is_valid_slug(slug):
            return ParsedCompanyInput(
                raw=raw,
                kind="tier0_url",
                explicit_provider="ashby",
                explicit_slug=slug,
                candidate_slugs=(slug,),
                canonical_stem=strip_brand_suffixes(slug),
            )
    if host == "api.ashbyhq.com" and len(parts) >= 3 and parts[0] == "posting-api" and parts[1] == "job-board":
        slug = parts[2]
        if is_valid_slug(slug):
            return ParsedCompanyInput(
                raw=raw,
                kind="tier0_url",
                explicit_provider="ashby",
                explicit_slug=slug,
                candidate_slugs=(slug,),
                canonical_stem=strip_brand_suffixes(slug),
            )

    # SmartRecruiters
    if host in ("jobs.smartrecruiters.com", "careers.smartrecruiters.com") and parts:
        slug = parts[0]
        if is_valid_slug(slug):
            return ParsedCompanyInput(
                raw=raw,
                kind="tier0_url",
                explicit_provider="smartrecruiters",
                explicit_slug=slug,
                candidate_slugs=(slug,),
                canonical_stem=strip_brand_suffixes(slug),
            )
    if host == "api.smartrecruiters.com" and len(parts) >= 3 and parts[0] == "v1" and parts[1] == "companies":
        slug = parts[2]
        if is_valid_slug(slug):
            return ParsedCompanyInput(
                raw=raw,
                kind="tier0_url",
                explicit_provider="smartrecruiters",
                explicit_slug=slug,
                candidate_slugs=(slug,),
                canonical_stem=strip_brand_suffixes(slug),
            )

    # Workable
    if host == "apply.workable.com":
        slug = ""
        if len(parts) >= 5 and parts[:4] == ["api", "v1", "widget", "accounts"]:
            slug = parts[4]
        elif parts and parts[0] not in ("j", "api"):
            slug = parts[0]
        if is_valid_slug(slug):
            return ParsedCompanyInput(
                raw=raw,
                kind="tier0_url",
                explicit_provider="workable",
                explicit_slug=slug,
                candidate_slugs=(slug,),
                canonical_stem=strip_brand_suffixes(slug),
            )

    # Workday CXS (strict ^[a-z0-9-]+\.wd\d+\.myworkdayjobs\.com$ allowlist)
    if host == "myworkdayjobs.com" or host.endswith(".myworkdayjobs.com"):
        if not is_allowed_workday_host(host):
            raise ValueError(f"Blocked invalid Workday host: {host!r}")
        tenant, shard, _, _ = host.split(".", 3)
        site = ""
        if len(parts) >= 4 and parts[0] == "wday" and parts[1] == "cxs":
            if parts[2].strip().lower() != tenant:
                raise ValueError(f"Workday CXS path tenant {parts[2]!r} does not match host tenant {tenant!r}")
            site = parts[3]
        elif len(parts) >= 2 and _WORKDAY_LOCALE_RE.fullmatch(parts[0]) and parts[1].lower() not in (
            "job",
            "jobs",
            "login",
            "details",
            "search",
        ):
            site = parts[1]
        elif parts and parts[0].lower() not in ("job", "jobs", "login", "details", "search", "wday"):
            site = parts[0]
        else:
            mapped = resolve_workday_tenant(tenant)
            if mapped is not None and mapped[1] == shard:
                site = mapped[2]
        if not is_valid_workday_site(site):
            raise ValueError(f"Workday URL missing valid career site for {host!r}")
        board_slug = format_workday_board_slug(tenant, shard, site)
        return ParsedCompanyInput(
            raw=raw,
            kind="tier0_url",
            explicit_provider="workday",
            explicit_slug=board_slug,
            candidate_slugs=(tenant,),
            canonical_stem=strip_brand_suffixes(tenant),
        )

    return None


def parse_company_input(raw_company: str) -> ParsedCompanyInput:
    """Parse a company entry (`domain | URL ATS | slug`) into normalized Tier-0 or Tier-2 target."""
    cleaned = (raw_company or "").strip()
    if not cleaned:
        raise ValueError("Empty company target")

    # Optional explicit provider:slug syntax (Tier-0)
    if ":" in cleaned and "://" not in cleaned:
        prefix, rest = cleaned.split(":", 1)
        norm_prefix = prefix.strip().lower()
        norm_slug = rest.strip()
        if norm_prefix == "workday":
            parsed_wd = parse_workday_board_slug(norm_slug)
            if parsed_wd is not None:
                tenant, shard, site = parsed_wd
                board_slug = format_workday_board_slug(tenant, shard, site)
                return ParsedCompanyInput(
                    raw=cleaned,
                    kind="tier0_url",
                    explicit_provider="workday",
                    explicit_slug=board_slug,
                    candidate_slugs=(tenant,),
                    canonical_stem=strip_brand_suffixes(tenant),
                )
            mapped = resolve_workday_tenant(norm_slug)
            if mapped is not None:
                tenant, shard, site = mapped
                board_slug = format_workday_board_slug(tenant, shard, site)
                return ParsedCompanyInput(
                    raw=cleaned,
                    kind="tier0_url",
                    explicit_provider="workday",
                    explicit_slug=board_slug,
                    candidate_slugs=(tenant,),
                    canonical_stem=strip_brand_suffixes(tenant),
                )
            raise ValueError(
                f"Workday tenant {norm_slug!r} is not in static WORKDAY_TENANT_MAP; pass full Workday URL"
            )
        if norm_prefix in ("greenhouse", "lever", "lever_eu", "ashby", "smartrecruiters", "workable") and is_valid_slug(norm_slug):
            return ParsedCompanyInput(
                raw=cleaned,
                kind="tier0_url",
                explicit_provider=norm_prefix,
                explicit_slug=norm_slug,
                candidate_slugs=(norm_slug,),
                canonical_stem=strip_brand_suffixes(norm_slug),
            )

    # Tier-0 ATS URL (with or without scheme)
    url_candidate = cleaned if "://" in cleaned else (f"https://{cleaned}" if "/" in cleaned or "." in cleaned else "")
    if url_candidate:
        tier0 = _parse_tier0_ats_url(url_candidate)
        if tier0 is not None:
            return tier0

    # Domain URL or bare domain (never fetched directly; only used to derive ATS slugs + verify ownership)
    if "://" in cleaned or "." in cleaned:
        domain = extract_registrable_domain(cleaned)
        if not domain or "." not in domain:
            raise ValueError(f"Invalid company domain: {raw_company!r}")
        stem = domain.split(".")[0]
        candidates = _derive_slug_candidates_from_stem(stem)
        return ParsedCompanyInput(
            raw=cleaned,
            kind="domain",
            requested_domain=domain,
            candidate_slugs=candidates,
            canonical_stem=strip_brand_suffixes(stem),
        )

    # Bare slug (e.g., "stripe", "BoschGroup", "linear")
    if not is_valid_slug(cleaned):
        raise ValueError(f"Invalid company slug: {raw_company!r}")
    candidates = _derive_slug_candidates_from_stem(cleaned)
    return ParsedCompanyInput(
        raw=cleaned,
        kind="slug",
        candidate_slugs=candidates,
        canonical_stem=strip_brand_suffixes(cleaned),
    )


def _normalize_company_name(name: str) -> str:
    """Normalize board/company display name for SlugOwnershipVerifier comparison."""
    cleaned = COMPANY_LEGAL_SUFFIX_RE.sub(" ", name or "")
    return strip_brand_suffixes(cleaned)


def verify_slug_ownership(
    target: ParsedCompanyInput,
    *,
    ats_provider: str,
    board_slug: str,
    total_jobs: int,
    board_name: str = "",
    sample_job_urls: list[str] | tuple[str, ...] = (),
) -> OwnershipVerification:
    """Verify via SlugOwnershipVerifier that a discovered ATS board truly belongs to the target company.

    Signals evaluated:
    1. `absolute_url` / job URL custom host matches `requested_domain` (and conflicts reject).
    2. Board / company name matches normalized requested stem (stripping hq/app/ai/io & legal suffixes).
    3. Effective slug length >= 4 chars after stripping hq/app/ai/io suffixes to block 1-3 char collisions.
    """
    if total_jobs <= 0:
        return OwnershipVerification(False, "empty_board_zero_jobs")

    if target.kind == "tier0_url":
        if target.explicit_slug and target.explicit_slug.lower() == board_slug.lower():
            return OwnershipVerification(True, "tier0_explicit_ats_url", ("tier0_url",))
        return OwnershipVerification(False, "tier0_slug_mismatch")

    matched_signals: list[str] = []

    # Signal 1: Inspect canonical job URLs (`absolute_url`, `jobUrl`, `hostedUrl`, `postingUrl`, `url`).
    custom_domains_seen: set[str] = set()
    for job_url in sample_job_urls:
        if not isinstance(job_url, str) or not job_url.strip():
            continue
        reg_dom = extract_registrable_domain(job_url)
        if not reg_dom or reg_dom in SHARED_ATS_DOMAINS:
            continue
        custom_domains_seen.add(reg_dom)

    if target.requested_domain:
        if target.requested_domain in custom_domains_seen:
            matched_signals.append("absolute_url_host")
        elif custom_domains_seen:
            return OwnershipVerification(
                False,
                f"conflicting_custom_domain:{sorted(custom_domains_seen)[0]}!={target.requested_domain}",
            )

    # Signal 2: Board / company name match (when ATS provides company/board name).
    effective_board_slug = board_slug
    curated_workday = False
    if ats_provider == "workday":
        parsed_wd = parse_workday_board_slug(board_slug)
        if parsed_wd is not None:
            effective_board_slug = parsed_wd[0]
            curated_workday = resolve_workday_tenant(effective_board_slug) is not None

    norm_board = _normalize_company_name(board_name)
    target_stem = target.canonical_stem or strip_brand_suffixes(effective_board_slug)
    if norm_board and target_stem:
        if norm_board == target_stem or norm_board in target_stem or target_stem in norm_board:
            if len(norm_board) >= 3 and len(target_stem) >= 3:
                matched_signals.append("board_name")
        elif "absolute_url_host" not in matched_signals:
            # Board explicitly claims a clearly unrelated company name and has no custom domain match.
            return OwnershipVerification(False, f"conflicting_board_name:{board_name!r}")

    # Signal 3: Stripped slug >= 4 characters (after removing hq/app/ai/io suffixes).
    effective_slug = strip_brand_suffixes(effective_board_slug)
    raw_slug_norm = re.sub(r"[^a-z0-9]", "", effective_board_slug.lower())
    slug_matches_target = (
        effective_slug == target_stem
        or raw_slug_norm == re.sub(r"[^a-z0-9]", "", (target.raw if target.kind == "slug" else target_stem).lower())
        or effective_board_slug.lower() in {c.lower() for c in target.candidate_slugs}
    )

    if curated_workday and effective_board_slug.lower() in {c.lower() for c in target.candidate_slugs}:
        matched_signals.append("curated_workday_map")

    if len(effective_slug) >= 4 and slug_matches_target:
        matched_signals.append("slug_gte4")

    # Short (<4 chars after hq/app/ai/io stripping) slugs require strong corroboration (custom host, board name, or curated map).
    if (
        len(effective_slug) < 4
        and "absolute_url_host" not in matched_signals
        and "board_name" not in matched_signals
        and "curated_workday_map" not in matched_signals
    ):
        return OwnershipVerification(False, f"short_slug_unverified:{board_slug!r}")

    if matched_signals:
        return OwnershipVerification(True, "verified", tuple(matched_signals))

    return OwnershipVerification(False, "no_ownership_signal_matched")


def _is_global_public_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True iff IP is globally routable public unicast (blocking loopback/private/CGNAT/link-local)."""
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        if not _is_global_public_ip(ip_obj.ipv4_mapped):
            return False
    return bool(
        ip_obj.is_global
        and not ip_obj.is_multicast
        and not ip_obj.is_private
        and not ip_obj.is_loopback
        and not ip_obj.is_link_local
        and not ip_obj.is_reserved
        and not ip_obj.is_unspecified
    )


def validate_and_resolve_ats_url(url: str) -> tuple[bool, str, tuple[ResolvedTarget, ...]]:
    """Enforce HTTPS + strict ATS/Workday host allowlist + DNS public-IP resolution (SSRF-safe)."""
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception as exc:
        return False, f"Invalid URL: {exc}", ()

    if parsed.scheme != "https":
        return False, f"Only HTTPS is permitted for ATS requests, got scheme={parsed.scheme!r}", ()
    if parsed.username is not None or parsed.password is not None:
        return False, "Embedded URL credentials are forbidden", ()

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not is_allowed_ats_host(host):
        return False, f"Host {host!r} is not in ALLOWED_ATS_HOSTS or Workday allowlist", ()

    try:
        explicit_port = parsed.port
    except ValueError as exc:
        return False, f"Invalid port: {exc}", ()
    port = explicit_port if explicit_port is not None else 443
    if port != 443:
        return False, f"Non-443 port {port} blocked for ATS API hosts", ()

    try:
        infos = (DNS_RESOLVER or socket.getaddrinfo)(host, port, 0, socket.SOCK_STREAM)
    except Exception as exc:
        return False, f"DNS resolution failed for {host}: {exc}", ()

    if not infos:
        return False, f"DNS resolution returned no addresses for {host}", ()

    validated: list[ResolvedTarget] = []
    seen: set[tuple[int, str, int]] = set()
    for family, socktype, proto, _, sockaddr in infos:
        ip_str = str(sockaddr[0]).split("%")[0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            return False, f"Invalid resolved IP: {ip_str}", ()
        if not _is_global_public_ip(ip_obj):
            return False, f"Blocked non-public IP {ip_str} for {host}", ()
        dedup_key = (family, ip_str, int(sockaddr[1]) if len(sockaddr) > 1 else port)
        if dedup_key not in seen:
            seen.add(dedup_key)
            validated.append((family, socktype, proto, sockaddr))

    validated.sort(key=lambda item: 0 if item[0] == socket.AF_INET else 1)
    return True, "", tuple(validated)


def sanitize_recruiter_pii_text(text: str) -> str:
    """Redact personal email addresses, phone numbers, recruiter contact lines, and LinkedIn profiles."""
    if not text:
        return ""
    cleaned = _LINKEDIN_PERSON_RE.sub("[REDACTED_PROFILE]", text)
    cleaned = _EMAIL_RE.sub("[REDACTED_EMAIL]", cleaned)
    cleaned = _INTL_PHONE_RE.sub(
        lambda m: "[REDACTED_PHONE]" if 7 <= sum(ch.isdigit() for ch in m.group(0)) <= 15 else m.group(0),
        cleaned,
    )
    cleaned = _PHONE_RE.sub("[REDACTED_PHONE]", cleaned)
    cleaned = _CONTACT_NAME_ROLE_RE.sub("[REDACTED_CONTACT]", cleaned)
    return cleaned


def strip_recruiter_pii_fields(obj: Any) -> Any:
    """Recursively drop known recruiter/creator PII keys from nested ATS metadata."""
    if isinstance(obj, dict):
        return {
            k: strip_recruiter_pii_fields(v)
            for k, v in obj.items()
            if str(k).strip().lower() not in _RECRUITER_FIELD_KEYS
        }
    if isinstance(obj, list):
        return [strip_recruiter_pii_fields(item) for item in obj]
    return obj
