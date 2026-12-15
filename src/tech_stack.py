#!/usr/bin/env python3
"""Single pre-compiled lookaround regex for tech stack extraction (ReDoS-hardened, <0.5s on 1MB)."""

from __future__ import annotations

import re

# Single-character first-letter dispatch keeps worst-case matching strictly linear across 1MB inputs.
_CASE_SENSITIVE_PATTERNS: tuple[str, ...] = (
    r"Go(?=[,/;)|.]|\s(?:and|or)\s[A-Z])",
    r"Spark(?=[,/;)|.]|\s(?:SQL|Streaming|DataFrames?|and|or)\b)",
    r"Swift(?![A-Za-z0-9_+#-])",
    r"AWS",
    r"GCP",
    r"LLMs?",
    r"RAG",
    r"CUDA",
    r"SQL",
    r"NoSQL",
    r"gRPC",
    r"CI/CD",
    r"ETL",
    r"ELT",
    r"MLOps",
    r"LLMOps",
    r"JAX",
    r"ONNX",
    r"S3",
    r"EC2",
    r"EKS",
    r"ECS",
)

_CASE_INSENSITIVE_TERMS: tuple[str, ...] = (
    "github-actions",
    "github actions",
    "gitlab-ci",
    "gitlab ci",
    "hugging-face",
    "hugging face",
    "huggingface",
    "scikit-learn",
    "spring-boot",
    "spring boot",
    "react-native",
    "react native",
    "apache-spark",
    "apache spark",
    "google-cloud",
    "google cloud",
    "vertex-ai",
    "vertex ai",
    "openai",
    "anthropic",
    "langchain",
    "langgraph",
    "llamaindex",
    "tensorflow",
    "pytorch",
    "transformers",
    "vllm",
    "triton",
    "typescript",
    "javascript",
    "python",
    "golang",
    r"rust(?![-])",
    "scala",
    "kotlin",
    "ruby-on-rails",
    "ruby on rails",
    "ruby",
    "elixir",
    "clojure",
    "haskell",
    r"c\+\+(?:11|14|17|20|23)?",
    r"c#",
    "objective-c",
    r"\.net(?: core)?",
    r"next\.js",
    "nextjs",
    r"node\.js",
    "nodejs",
    r"vue\.js",
    "vuejs",
    r"react\.js",
    "reactjs",
    "react",
    "angular",
    "svelte",
    r"tailwind(?: css)?",
    "fastapi",
    "django",
    "flask",
    r"express(?:\.js)?",
    "rails",
    "postgresql",
    "postgres",
    "mysql",
    "sqlite",
    "mongodb",
    "redis",
    "cassandra",
    "dynamodb",
    "cockroachdb",
    "clickhouse",
    "duckdb",
    "snowflake",
    "databricks",
    "bigquery",
    "redshift",
    "airflow",
    "dagster",
    "prefect",
    "dbt",
    "kafka",
    "flink",
    "pyspark",
    "ray",
    "kubernetes",
    "k8s",
    "docker",
    "terraform",
    "pulumi",
    "ansible",
    "helm",
    "istio",
    "envoy",
    "azure",
    "cloudflare",
    "vercel",
    "graphql",
    "rest api",
    "protobuf",
    "grpc",
    "datadog",
    "prometheus",
    "grafana",
    "opentelemetry",
    "sentry",
    "splunk",
    "linux",
    "bash",
    "powershell",
    "java",
)


def _build_tech_stack_regex() -> re.Pattern[str]:
    """Compile ONE single lookaround-guarded regex with first-character trie grouping."""
    by_first: dict[str, list[str]] = {}
    for term in _CASE_INSENSITIVE_TERMS:
        ch = term[1] if term.startswith("\\") else term[0]
        by_first.setdefault(ch.lower(), []).append(term)

    ci_groups: list[str] = []
    for ch, items in sorted(by_first.items()):
        head = f"[{ch.lower()}{ch.upper()}]" if ch.isalpha() else re.escape(ch)
        tails = [it[2:] if it.startswith("\\") else it[1:] for it in items]
        if len(tails) == 1 and not tails[0]:
            ci_groups.append(head)
        else:
            ci_groups.append(f"{head}(?i:{'|'.join(tails)})")

    branches = list(_CASE_SENSITIVE_PATTERNS) + ci_groups
    pattern = (
        r"(?<![A-Za-z0-9_+#.])"
        r"(?:" + "|".join(branches) + r")"
        r"(?![A-Za-z0-9_+#])"
    )
    return re.compile(pattern)


TECH_STACK_REGEX: re.Pattern[str] = _build_tech_stack_regex()

_CANONICAL_NAMES: dict[str, str] = {
    "go": "Go",
    "golang": "Go",
    "python": "Python",
    "typescript": "TypeScript",
    "javascript": "JavaScript",
    "rust": "Rust",
    "java": "Java",
    "c++": "C++",
    "c++11": "C++",
    "c++14": "C++",
    "c++17": "C++",
    "c++20": "C++",
    "c++23": "C++",
    "c#": "C#",
    "objective-c": "Objective-C",
    ".net": ".NET",
    ".net core": ".NET",
    "scala": "Scala",
    "kotlin": "Kotlin",
    "swift": "Swift",
    "ruby": "Ruby",
    "ruby-on-rails": "Ruby on Rails",
    "ruby on rails": "Ruby on Rails",
    "rails": "Ruby on Rails",
    "elixir": "Elixir",
    "clojure": "Clojure",
    "haskell": "Haskell",
    "sql": "SQL",
    "nosql": "NoSQL",
    "bash": "Bash",
    "powershell": "PowerShell",
    "linux": "Linux",
    "react": "React",
    "react.js": "React",
    "reactjs": "React",
    "react-native": "React Native",
    "react native": "React Native",
    "next.js": "Next.js",
    "nextjs": "Next.js",
    "vue.js": "Vue.js",
    "vuejs": "Vue.js",
    "angular": "Angular",
    "svelte": "Svelte",
    "tailwind": "Tailwind CSS",
    "tailwind css": "Tailwind CSS",
    "node.js": "Node.js",
    "nodejs": "Node.js",
    "express": "Express.js",
    "express.js": "Express.js",
    "fastapi": "FastAPI",
    "django": "Django",
    "flask": "Flask",
    "spring-boot": "Spring Boot",
    "spring boot": "Spring Boot",
    "graphql": "GraphQL",
    "rest api": "REST API",
    "grpc": "gRPC",
    "protobuf": "Protobuf",
    "postgresql": "PostgreSQL",
    "postgres": "PostgreSQL",
    "mysql": "MySQL",
    "sqlite": "SQLite",
    "mongodb": "MongoDB",
    "redis": "Redis",
    "cassandra": "Cassandra",
    "dynamodb": "DynamoDB",
    "cockroachdb": "CockroachDB",
    "clickhouse": "ClickHouse",
    "duckdb": "DuckDB",
    "snowflake": "Snowflake",
    "databricks": "Databricks",
    "bigquery": "BigQuery",
    "redshift": "Redshift",
    "airflow": "Airflow",
    "dagster": "Dagster",
    "prefect": "Prefect",
    "dbt": "dbt",
    "kafka": "Kafka",
    "flink": "Flink",
    "spark": "Spark",
    "apache-spark": "Spark",
    "apache spark": "Spark",
    "pyspark": "PySpark",
    "ray": "Ray",
    "etl": "ETL",
    "elt": "ELT",
    "kubernetes": "Kubernetes",
    "k8s": "Kubernetes",
    "docker": "Docker",
    "terraform": "Terraform",
    "pulumi": "Pulumi",
    "ansible": "Ansible",
    "helm": "Helm",
    "istio": "Istio",
    "envoy": "Envoy",
    "ci/cd": "CI/CD",
    "github-actions": "GitHub Actions",
    "github actions": "GitHub Actions",
    "gitlab-ci": "GitLab CI",
    "gitlab ci": "GitLab CI",
    "aws": "AWS",
    "s3": "AWS S3",
    "ec2": "AWS EC2",
    "eks": "AWS EKS",
    "ecs": "AWS ECS",
    "gcp": "GCP",
    "google-cloud": "GCP",
    "google cloud": "GCP",
    "vertex-ai": "Vertex AI",
    "vertex ai": "Vertex AI",
    "azure": "Azure",
    "cloudflare": "Cloudflare",
    "vercel": "Vercel",
    "pytorch": "PyTorch",
    "tensorflow": "TensorFlow",
    "jax": "JAX",
    "cuda": "CUDA",
    "triton": "Triton",
    "onnx": "ONNX",
    "vllm": "vLLM",
    "transformers": "Transformers",
    "huggingface": "Hugging Face",
    "hugging-face": "Hugging Face",
    "hugging face": "Hugging Face",
    "scikit-learn": "scikit-learn",
    "llm": "LLM",
    "llms": "LLM",
    "rag": "RAG",
    "langchain": "LangChain",
    "langgraph": "LangGraph",
    "llamaindex": "LlamaIndex",
    "openai": "OpenAI",
    "anthropic": "Anthropic",
    "mlops": "MLOps",
    "llmops": "LLMOps",
    "datadog": "Datadog",
    "prometheus": "Prometheus",
    "grafana": "Grafana",
    "opentelemetry": "OpenTelemetry",
    "sentry": "Sentry",
    "splunk": "Splunk",
}

TECH_CATEGORIES: dict[str, str] = {
    "Python": "languages",
    "TypeScript": "languages",
    "JavaScript": "languages",
    "Go": "languages",
    "Rust": "languages",
    "Java": "languages",
    "C++": "languages",
    "C#": "languages",
    "Objective-C": "languages",
    ".NET": "languages",
    "Scala": "languages",
    "Kotlin": "languages",
    "Swift": "languages",
    "Ruby": "languages",
    "Elixir": "languages",
    "Clojure": "languages",
    "Haskell": "languages",
    "SQL": "languages",
    "Bash": "languages",
    "PowerShell": "languages",
    "React": "frontend",
    "React Native": "frontend",
    "Next.js": "frontend",
    "Vue.js": "frontend",
    "Angular": "frontend",
    "Svelte": "frontend",
    "Tailwind CSS": "frontend",
    "Node.js": "backend_frameworks",
    "Express.js": "backend_frameworks",
    "FastAPI": "backend_frameworks",
    "Django": "backend_frameworks",
    "Flask": "backend_frameworks",
    "Spring Boot": "backend_frameworks",
    "Ruby on Rails": "backend_frameworks",
    "GraphQL": "backend_frameworks",
    "REST API": "backend_frameworks",
    "gRPC": "backend_frameworks",
    "Protobuf": "backend_frameworks",
    "PostgreSQL": "data_storage",
    "MySQL": "data_storage",
    "SQLite": "data_storage",
    "MongoDB": "data_storage",
    "Redis": "data_storage",
    "Cassandra": "data_storage",
    "DynamoDB": "data_storage",
    "CockroachDB": "data_storage",
    "ClickHouse": "data_storage",
    "DuckDB": "data_storage",
    "NoSQL": "data_storage",
    "Snowflake": "data_pipelines",
    "Databricks": "data_pipelines",
    "BigQuery": "data_pipelines",
    "Redshift": "data_pipelines",
    "Airflow": "data_pipelines",
    "Dagster": "data_pipelines",
    "Prefect": "data_pipelines",
    "dbt": "data_pipelines",
    "Kafka": "data_pipelines",
    "Flink": "data_pipelines",
    "Spark": "data_pipelines",
    "PySpark": "data_pipelines",
    "Ray": "data_pipelines",
    "ETL": "data_pipelines",
    "ELT": "data_pipelines",
    "Kubernetes": "cloud_infra",
    "Docker": "cloud_infra",
    "Terraform": "cloud_infra",
    "Pulumi": "cloud_infra",
    "Ansible": "cloud_infra",
    "Helm": "cloud_infra",
    "Istio": "cloud_infra",
    "Envoy": "cloud_infra",
    "CI/CD": "cloud_infra",
    "GitHub Actions": "cloud_infra",
    "GitLab CI": "cloud_infra",
    "Linux": "cloud_infra",
    "AWS": "cloud_infra",
    "AWS S3": "cloud_infra",
    "AWS EC2": "cloud_infra",
    "AWS EKS": "cloud_infra",
    "AWS ECS": "cloud_infra",
    "GCP": "cloud_infra",
    "Azure": "cloud_infra",
    "Cloudflare": "cloud_infra",
    "Vercel": "cloud_infra",
    "PyTorch": "ai_ml",
    "TensorFlow": "ai_ml",
    "JAX": "ai_ml",
    "CUDA": "ai_ml",
    "Triton": "ai_ml",
    "ONNX": "ai_ml",
    "vLLM": "ai_ml",
    "Transformers": "ai_ml",
    "Hugging Face": "ai_ml",
    "scikit-learn": "ai_ml",
    "LLM": "ai_ml",
    "RAG": "ai_ml",
    "LangChain": "ai_ml",
    "LangGraph": "ai_ml",
    "LlamaIndex": "ai_ml",
    "OpenAI": "ai_ml",
    "Anthropic": "ai_ml",
    "Vertex AI": "ai_ml",
    "MLOps": "ai_ml",
    "LLMOps": "ai_ml",
    "Datadog": "observability",
    "Prometheus": "observability",
    "Grafana": "observability",
    "OpenTelemetry": "observability",
    "Sentry": "observability",
    "Splunk": "observability",
}

# Linear-time social-proof / customer-list / investor-list boilerplate filter so SaaS company intros
# (e.g. "platform of choice for 50,000 companies (including OpenAI, Coinbase, and Ramp)", "trusted by ...",
# "backed by ...", "customers include ...", "companies like OpenAI...") do not contaminate tech_stack.
_SOCIAL_PROOF_RE: re.Pattern[str] = re.compile(
    r"(?i)"
    r"(?:"
    r"\b(?:trusted|loved|chosen|adopted|backed|funded)\s+by\b(?:[^.\n]|\.(?!\s|$)){0,350}"
    r"|\b(?:used|relied\s+on)\s+by\s+(?:more\s+than|over|thousands\s+of|hundreds\s+of|millions\s+of|\d|leading\b|top\b|the\s+world)(?:[^.\n]|\.(?!\s|$)){0,350}"
    r"|\b(?:platform|tool|product|software|infrastructure|solution|system)\s+of\s+choice\s+for\b(?:[^.\n]|\.(?!\s|$)){0,350}"
    r"|\b(?:customers|clients|investors|backers)\s+include\b(?:[^.\n]|\.(?!\s|$)){0,350}"
    r"|\b(?:companies|customers|clients|enterprises|organizations|startups|brands|unicorns|industry\s+leaders|market\s+leaders)"
    r"\s*(?:,\s*|\s+|\(\s*)(?:including|such\s+as|like|ranging\s+from|e\.g\.?,?)\b[^.\n);]{0,260}\)?"
    r")"
)

_SOCIAL_PROOF_TRIGGER_WORDS: tuple[str, ...] = (
    "trusted",
    "loved",
    "chosen",
    "adopted",
    "backed",
    "funded",
    "used",
    "relied",
    "choice",
    "include",
    "companies",
    "customers",
    "clients",
    "enterprises",
    "organizations",
    "startups",
    "brands",
    "unicorns",
    "leaders",
)

_SELF_LEGAL_SUFFIX_RE: re.Pattern[str] = re.compile(
    r"\b(?:inc|incorporated|llc|ltd|limited|corp|corporation|gmbh|ag|sa|plc|pbc|group|holdings|technologies|technology|labs)\b",
    re.IGNORECASE,
)


def strip_social_proof_boilerplate(text: str) -> str:
    """Remove customer-list, investor-list, and social-proof clauses prior to tech stack matching."""
    if not text:
        return ""
    low = text.lower()
    if not any(tok in low for tok in _SOCIAL_PROOF_TRIGGER_WORDS):
        return text
    return _SOCIAL_PROOF_RE.sub(" ", text)


def _norm_alnum(val: str) -> str:
    return re.sub(r"[^a-z0-9]", "", val.lower())


def _build_self_exclusion_norms(exclude_company: str = "", exclude_slug: str = "") -> frozenset[str]:
    """Derive normalized self-brand tokens from company name and board_slug (>=3 chars)."""
    norms: set[str] = set()
    for raw in (exclude_company, exclude_slug):
        cleaned = (raw or "").strip()
        if not cleaned:
            continue
        candidates = [cleaned]
        # Workday board_slug format: "{tenant}.wd{N}/{site}" -> extract tenant
        if "/" in cleaned and ".wd" in cleaned.lower():
            candidates.append(cleaned.split(".", 1)[0])
        elif "." in cleaned:
            candidates.append(cleaned.split(".", 1)[0])

        for cand in candidates:
            full = _norm_alnum(cand)
            if len(full) >= 3:
                norms.add(full)
                hq_stripped = re.sub(r"(?:hq|app)$", "", full)
                if len(hq_stripped) >= 3:
                    norms.add(hq_stripped)
            no_legal = _norm_alnum(_SELF_LEGAL_SUFFIX_RE.sub(" ", cand))
            if len(no_legal) >= 3:
                norms.add(no_legal)
                no_legal_hq = re.sub(r"(?:hq|app)$", "", no_legal)
                if len(no_legal_hq) >= 3:
                    norms.add(no_legal_hq)
    return frozenset(norms)


def extract_tech_stack(
    text: str,
    *,
    exclude_company: str = "",
    exclude_slug: str = "",
    strip_boilerplate: bool = True,
) -> list[str]:
    """Extract unique canonical technologies in first-seen order using ONE pre-compiled lookaround regex."""
    if not text:
        return []
    scan_text = strip_social_proof_boilerplate(text) if strip_boilerplate else text
    excluded_norms = _build_self_exclusion_norms(exclude_company, exclude_slug)
    found: dict[str, None] = {}
    for m in TECH_STACK_REGEX.finditer(scan_text):
        raw = m.group(0).strip()
        canon = _CANONICAL_NAMES.get(raw.lower(), raw)
        if excluded_norms and _norm_alnum(canon) in excluded_norms:
            continue
        found.setdefault(canon, None)
    return list(found.keys())
