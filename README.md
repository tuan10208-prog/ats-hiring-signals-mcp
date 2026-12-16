<p align="center">
  <img src="https://raw.githubusercontent.com/tuan10208-prog/ats-hiring-signals-mcp/main/assets/icon.png" alt="ATS Jobs Scraper: Greenhouse, Lever, Ashby & Workday MCP icon" width="96" height="96" />
</p>

# ATS Jobs Scraper: Greenhouse, Lever, Ashby & Workday MCP (`aurelia-labs/ats-hiring-signals-mcp`)

Turn any **company watchlist** (domains, ATS URLs, or slugs) into **newly posted jobs (`onlyNewJobs` KV diff) + structured company hiring signals & tech stack radar** — zero browser overhead.
Pure-HTTP across **Greenhouse**, **Lever (US & EU)**, **Ashby**, **SmartRecruiters**, **Workable**, and **Workday CXS (Fortune 500)** (`<= 512MB` RAM, `certifi`-pinned TLS), built for GTM/RevOps pipelines, recruiting workflows, and **stdio + Multi-Tenant Apify Standby MCP** clients.

[![Indexed on TensorBlock MCP Index](https://mcp-index.tensorblock.co/v1/servers/github-tuan10208-prog-ats-hiring-signals-mcp-f3c3e3aa/badge.svg)](https://www.tensorblock.co/mcp/servers/github-tuan10208-prog-ats-hiring-signals-mcp-f3c3e3aa)

---

## Core Architecture & Engineering Guarantees

- **6 Official Public ATS Adapters:**
  - **Greenhouse** (`boards-api.greenhouse.io`): fetches `?content=true` and decodes entities via `html.unescape`.
  - **Lever US & EU** (`api.lever.co` & `api.eu.lever.co`): combines `descriptionPlain + lists[] + additionalPlain`.
  - **Ashby** (`api.ashbyhq.com`): fetches `?includeCompensation=true` and extracts structured salary bands & equity flags.
  - **SmartRecruiters** (`api.smartrecruiters.com`): paginates `limit=100` summaries, applies stage-1 filters (`departmentFilter`, `onlyNewJobs`, metadata keywords) first, and fetches details concurrently with `ThreadPoolExecutor(6)`.
  - **Workable** (`apply.workable.com`): v1 widget API with `?details=true` gated behind the `includeWorkableDetails` feature flag.
  - **Workday CXS (Fortune 500)** (`*.wdN.myworkdayjobs.com`): strict regex host allowlist (`^[a-z0-9-]+\.wd\d+\.myworkdayjobs\.com$`), static curated tenant map (`nvidia`, `salesforce`, `mastercard`, `adobe`; zero shard/site brute-forcing) or full Tier-0 Workday URLs, `POST /wday/cxs/{tenant}/{site}/jobs` (`limit <= 20`) via `_PinnedHTTPSConnection`, polite sequential delays, deadline guard, and `GET` job details.
- **Strict Tier-0 + Tier-2 Discovery (`SlugOwnershipVerifier`):**
  - Never fetches customer marketing domains (zero Tier-1 HTML crawling).
  - Restricts outbound HTTP strictly to allowlisted ATS API hosts with **redirects disabled** and DNS public-IP pinning.
  - Verifies board ownership via `SlugOwnershipVerifier` (`absolute_url` host check, normalized board name match, and stripped slug `>= 4` chars after removing `hq/app/ai/io` suffixes).
- **Streaming Memory & Decompression Safety:**
  - Streams `gzip`/`deflate` responses via `zlib.decompressobj` with a hard **35 MB** post-decompression ceiling.
  - Enforces `board-concurrency=1` whenever payload size exceeds **3 MB**, and deletes raw payloads immediately after filtering (`del raw`).
- **Single-Pass Tech Stack Radar:**
  - Extracts normalized technologies via **one pre-compiled lookaround regex** (`TECH_STACK_REGEX`) engineered for linear-time execution (`< 0.5s` on adversarial 1 MB payloads).
- **Politeness, Privacy & Provenance:**
  - Identifiable `User-Agent`, strict `<= 2 req/s/host` rate limiting, `429` + `Retry-After` backoff propagation, **recruiter PII stripping** (drops `creator`/contact objects and redacts emails/phones/personal LinkedIn profiles), and canonical `source_url` preservation.
- **Honest Pay-Per-Event Billing & `onlyNewJobs` KV Diff:**
  - Persists seen job IDs in the named Key-Value Store (`ats-hiring-snapshots`) for incremental runs (`onlyNewJobs: true`).
  - **Snapshot invariant:** a job ID is stored as "seen" only if that job was actually delivered (pushed and billed). Jobs cut by `maxJobsPerCompany`, filtered out, whose SmartRecruiters detail fetch failed, or not billed because the budget ran out stay "new" and are returned by the next run. To skip the existing backlog, run once with `baselineOnly: true` (CLI: `--baseline --snapshot-dir DIR`), which records the whole board and returns/bills nothing.
  - **Time budget:** SmartRecruiters detail fetches are rate-limited (<= 2 req/s/host, so 500 details ≈ 250 s). Detail fetching runs in bounded batches and stops cleanly at the Actor deadline (`ACTOR_TIMEOUT_AT` minus 45 s; default timeout 900 s) or at the 55 s MCP call budget, returning partial results flagged `deadline_reached`; the rest arrives on the next `onlyNewJobs` run.
  - Charges `job_extracted` right before pushing each job (stopping immediately at budget limit without unbilled pushes) and charges `company_signal_synthesized` **only when `>= 1` job was extracted and non-empty hiring signals were synthesized**.
  - Exports `COMPANY_SIGNALS.json` and `HIRING_SIGNALS_REPORT.md` to the default Key-Value Store.

---

## Open Benchmark (Real 0-Credit CLI Evidence)

Reproducible 0-credit CLI run (`python scripts/smoke_live.py`, recorded `2026-12-10T18:40:30Z` — raw output in [`evidence/smoke_live.json`](https://github.com/tuan10208-prog/ats-hiring-signals-mcp/blob/main/evidence/smoke_live.json)): **10/10** public ATS boards extracted across **5 providers** (`greenhouse`, `lever`, `ashby`, `smartrecruiters`, `workable`), **0 email leaks**, **50.45s** total (including `onlyNewJobs` loss check: `linear` 31/31 roles delivered across incremental runs), peak RSS **44.2 MB**. Concurrent Standby MCP load fixture ([`LOAD_TEST_RSS.json`](https://github.com/tuan10208-prog/ats-hiring-signals-mcp/blob/main/LOAD_TEST_RSS.json)): **8 concurrent calls** (`400` jobs) in **4.913s**, peak RSS **67.71 MB** (post-GC `41.72 MB`).

| Company | ATS Provider | Open Roles | Returned (`max=50`) | With Tech Stack | Elapsed | RSS | Email Leaks |
|---|---|---:|---:|---:|---:|---:|---:|
| `stripe` | `greenhouse` | 729 | 50 | 8 | 3.36s | 40.2 MB | 0 |
| `anthropic` | `greenhouse` | 702 | 50 | 50 | 4.14s | 42.9 MB | 0 |
| `linear` | `ashby` | 31 | 31 | 31 | 0.87s | 40.9 MB | 0 |
| `palantir` | `lever` | 309 | 50 | 36 | 3.03s | 40.0 MB | 0 |
| `huggingface` | `workable` | 9 | 9 | 9 | 1.59s | 38.7 MB | 0 |
| `openai` | `ashby` | 895 | 50 | 50 | 4.78s | 44.2 MB | 0 |
| `BoschGroup` | `smartrecruiters` | 5075 | 50 | 5 | 26.64s | 41.1 MB | 0 |

---

## Pay-Per-Event (PPE) Pricing — Optional Cloud Hosting

> **Free MIT Local Edition vs. Optional Cloud:** The local **stdio MCP server** (`python -m src.mcp_server`) and **local CLI** (`python -m src.main`) are **100% free and open-source under the [MIT License](https://github.com/tuan10208-prog/ats-hiring-signals-mcp/blob/main/LICENSE)** (zero credits, zero charges). Hosted **Apify Store** execution ([`apify.com/aurelia-labs/ats-hiring-signals-mcp`](https://apify.com/aurelia-labs/ats-hiring-signals-mcp) / [`mcp.apify.com`](https://mcp.apify.com?tools=aurelia-labs/ats-hiring-signals-mcp)) is an **optional managed cloud** deployment billed per event:

| Event | Price (USD) | Role | Description |
|---|---:|---|---|
| `apify-actor-start` | `$0.00005` | Synthetic (platform) | Charged automatically on run start by Apify (never manually charged in code). |
| `job_extracted` | `$0.002` | **Primary Event** | Charged per normalized, PII-scrubbed job pushed to dataset (`onlyNewJobs` delivers deltas only, deduplicated across board aliases). |
| `company_signal_synthesized` | `$0.01` | Secondary Event | Charged per company hiring signal synthesized when `>= 1` matched job is extracted. |

---

## 1-Click MCP Setup

**Zero-Token Quick Try (1-Line Local MCP via `uvx` — no API token required):**

```bash
uvx --from git+https://github.com/tuan10208-prog/ats-hiring-signals-mcp ats-hiring-signals-mcp
```

One-click MCP Bundle: [`ats-hiring-signals-mcp.mcpb`](https://github.com/tuan10208-prog/ats-hiring-signals-mcp/releases/download/v1.1.0/ats-hiring-signals-mcp.mcpb) (SHA-256 verified in [`server.json`](https://github.com/tuan10208-prog/ats-hiring-signals-mcp/blob/main/server.json)).

### Local JSON-RPC 2.0 Stdio MCP (`src/mcp_server.py`) — Free (MIT)

```json
{
  "mcpServers": {
    "ats-hiring-signals": {
      "command": "python",
      "args": ["-m", "src.mcp_server"]
    }
  }
}
```

### Local CLI — Free (MIT, 0 credits)

```bash
python -m src.main stripe linear.app https://jobs.lever.co/palantir --max-jobs 25 --snapshot-dir ./snapshots
```

### Remote Streamable HTTP MCP (`mcp.apify.com` / Multi-Tenant Standby `/mcp`) — Optional Hosted Cloud

> **Stateless Standby MCP:** In hosted Standby mode (`/mcp`, `MULTI_TENANT`), tools are strictly stateless (they never read/write KV snapshots and do not accept `onlyNewJobs`, `monitorKey`, or `baselineOnly`). Every billable job/signal is charged per `X-Actor-Request-ID` BEFORE delivery (`$0.002/job`, `$0.01/signal`). For stateful `onlyNewJobs` KV diffing, run the batch Actor or local CLI (`--snapshot-dir`).

```json
{
  "mcpServers": {
    "apify-ats-hiring-signals": {
      "url": "https://mcp.apify.com?tools=aurelia-labs/ats-hiring-signals-mcp"
    }
  }
}
```

### ⚡ Ready-to-Import n8n Automation Template

Turn your competitor watchlist into a daily Slack or Discord hiring digest in 60 seconds with [`n8n_workflows/ats_hiring_signals_slack_digest.json`](https://github.com/tuan10208-prog/ats-hiring-signals-mcp/blob/main/n8n_workflows/ats_hiring_signals_slack_digest.json):

1. Open [ATS Jobs Scraper: Greenhouse, Lever, Ashby & Workday MCP on Apify Store](https://apify.com/aurelia-labs/ats-hiring-signals-mcp) and copy your API token (**Apify includes `$5/mo` in free platform credits** — enough for up to 2,500 incremental `onlyNewJobs` role alerts at `$0.002`/job + `$0.01`/company hiring signal).
2. In **n8n**, click **Workflows -> Import from File** and upload [`ats_hiring_signals_slack_digest.json`](https://github.com/tuan10208-prog/ats-hiring-signals-mcp/blob/main/n8n_workflows/ats_hiring_signals_slack_digest.json).
3. Set `APIFY_API_TOKEN` and `SLACK_WEBHOOK_URL` (or enable the optional Discord node with `DISCORD_WEBHOOK_URL`), customize `companies` and `monitorKey`, and run daily (`onlyNewJobs: true`) for incremental role, salary-band, and tech-stack alerts across Greenhouse, Lever, Ashby, SmartRecruiters, Workable, and Workday CXS.

---

## CI / Official MCP Registry Publishing (Optional)

The GitHub Actions OIDC workflow template is stored at [`templates/github-workflows/publish-mcp.yml`](https://github.com/tuan10208-prog/ats-hiring-signals-mcp/blob/main/templates/github-workflows/publish-mcp.yml). To enable automated CI publishing to the Official MCP Registry, refresh your GitHub CLI token with workflow permissions and copy the template into `.github/workflows/`:

```bash
gh auth refresh -s workflow
mkdir -p .github/workflows
cp templates/github-workflows/publish-mcp.yml .github/workflows/publish-mcp.yml
```

