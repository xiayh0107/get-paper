"""Declarative literature.yml configuration parser and validator."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from get_paper.user_config import (
    UserConfig,
    resolve_effective_ncbi_auth,
    resolve_effective_openalex_auth,
)

CONFIG_FILENAME = "literature.yml"

DEFAULT_EXTRACTION_SCHEMA = [
    "research_question",
    "method",
    "dataset",
    "sample_size",
    "baseline",
    "main_finding",
    "limitation",
    "relevance_to_project",
]

DEFAULT_OUTPUTS = [
    "outputs/reading_queue.md",
    "outputs/review_matrix.csv",
    "graphs/citation_graph.graphml",
    "bibtex/references.bib",
    "outputs/weekly_digest.md",
]


class PolicyProfile(BaseModel):
    use_case: Literal["academic_research", "institutional_repository"] = "academic_research"
    public_display: bool | Literal["selected_metadata"] = False
    retain_original_dataset: str = "archival_only"
    allow_full_text_mining: Literal["entitlement_required", "oa_only", "disabled"] = "oa_only"
    commercial_use: bool = False
    attribution_required: bool = True


class OpenAlexSourceConfig(BaseModel):
    enabled: bool = True
    query: str = ""
    since: int | None = Field(default=None, ge=1800, le=2100)
    until: int | None = Field(default=None, ge=1800, le=2100)
    document_types: list[str] = Field(default_factory=lambda: ["article", "review"])
    mailto: str | None = None
    api_key_env: str = "OPENALEX_API_KEY"
    filters: dict[str, Any] = Field(default_factory=dict)
    requests_per_second: float = Field(default=5.0, gt=0.0, le=10.0)

    def resolved_mailto(self, user_config: UserConfig | None = None) -> str | None:
        return resolve_effective_openalex_auth(
            project_mailto=self.mailto,
            project_api_key_env=self.api_key_env,
            project_rps=self.requests_per_second,
            user_config=user_config,
        ).mailto

    def resolved_api_key(self, user_config: UserConfig | None = None) -> str | None:
        return resolve_effective_openalex_auth(
            project_mailto=self.mailto,
            project_api_key_env=self.api_key_env,
            project_rps=self.requests_per_second,
            user_config=user_config,
        ).api_key


class PubMedSourceConfig(BaseModel):
    enabled: bool = False
    query: str = ""
    since: int | None = Field(default=None, ge=1800, le=2100)
    until: int | None = Field(default=None, ge=1800, le=2100)
    document_types: list[str] = Field(default_factory=list)
    email: str | None = None
    api_key_env: str = "NCBI_API_KEY"
    requests_per_second: float | None = Field(default=None, gt=0.0, le=10.0)

    def resolved_email(self, user_config: UserConfig | None = None) -> str | None:
        return resolve_effective_ncbi_auth(
            project_email=self.email,
            api_key_env=self.api_key_env,
            project_rps=self.requests_per_second,
            user_config=user_config,
        ).email

    def resolved_api_key(self, user_config: UserConfig | None = None) -> str | None:
        return resolve_effective_ncbi_auth(
            project_email=self.email,
            api_key_env=self.api_key_env,
            project_rps=self.requests_per_second,
            user_config=user_config,
        ).api_key


class ArxivSourceConfig(BaseModel):
    enabled: bool = False
    query: str = ""
    categories: list[str] = Field(default_factory=list)
    author: str | None = None
    since: int | None = Field(default=None, ge=1991, le=2100)
    until: int | None = Field(default=None, ge=1991, le=2100)
    since_days: int | None = Field(default=None, ge=1, le=3650)
    sort: Literal["relevance", "submitted", "updated"] = "submitted"
    requests_per_second: float = Field(default=0.34, gt=0.0, le=5.0)


class SemanticScholarSourceConfig(BaseModel):
    enabled: bool = False
    query: str = ""
    since: int | None = Field(default=None, ge=1800, le=2100)
    until: int | None = Field(default=None, ge=1800, le=2100)
    open_access_only: bool = False
    api_key_env: str = "S2_API_KEY"
    requests_per_second: float | None = Field(default=None, gt=0.0, le=10.0)


class SourcesConfig(BaseModel):
    model_config = ConfigDict(extra="allow")

    openalex: OpenAlexSourceConfig = Field(default_factory=OpenAlexSourceConfig)
    pubmed: PubMedSourceConfig = Field(default_factory=PubMedSourceConfig)
    arxiv: ArxivSourceConfig = Field(default_factory=ArxivSourceConfig)
    semantic_scholar: SemanticScholarSourceConfig = Field(
        default_factory=SemanticScholarSourceConfig
    )

    def extra_enabled_sources(self) -> list[str]:
        extra = self.model_extra or {}
        enabled: list[str] = []
        for name, cfg in extra.items():
            if isinstance(cfg, dict) and cfg.get("enabled", False):
                enabled.append(name)
        return enabled


class SyncConfig(BaseModel):
    schedule: str = "weekly"
    max_new_records_per_run: int = Field(default=200, ge=1, le=50000)
    respect_api_quota: bool = True
    cache_ttl_seconds: int = Field(default=21600, ge=0)


class RankingConfig(BaseModel):
    signals: list[str] = Field(
        default_factory=lambda: [
            "citation_count",
            "recency",
            "review_article",
            "semantic_relevance",
        ]
    )
    weights: dict[str, float] = Field(
        default_factory=lambda: {
            "semantic_relevance": 0.45,
            "citation_count": 0.25,
            "recency": 0.20,
            "review_article": 0.10,
        }
    )
    must_read_count: int = Field(default=10, ge=1)
    skim_count: int = Field(default=15, ge=0)


class CitationGraphConfig(BaseModel):
    seeds: list[dict[str, str]] = Field(default_factory=list)
    direction: list[Literal["references", "cited_by"]] = Field(
        default_factory=lambda: ["references", "cited_by"]
    )
    max_depth: int = Field(default=2, ge=1, le=3)
    max_nodes: int = Field(default=500, ge=1, le=5000)
    min_year: int | None = Field(default=None, ge=1800, le=2100)
    stop_rules: list[str] = Field(
        default_factory=lambda: ["out_of_scope_topic", "quota_low", "too_old"]
    )


class LiteratureConfig(BaseModel):
    project: str = Field(min_length=1)
    question: str = Field(min_length=1)
    policy_profile: PolicyProfile = Field(default_factory=PolicyProfile)
    sources: SourcesConfig = Field(default_factory=SourcesConfig)
    sync: SyncConfig = Field(default_factory=SyncConfig)
    ranking: RankingConfig = Field(default_factory=RankingConfig)
    extraction_schema: list[str] = Field(default_factory=lambda: list(DEFAULT_EXTRACTION_SCHEMA))
    citation_graph: CitationGraphConfig = Field(default_factory=CitationGraphConfig)
    outputs: list[str] = Field(default_factory=lambda: list(DEFAULT_OUTPUTS))

    def config_hash(self) -> str:
        payload = json.dumps(self.model_dump(mode="json"), sort_keys=True, ensure_ascii=False)
        return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


class ConfigError(ValueError):
    """Raised when literature.yml is missing or invalid."""


def config_path_for(project_dir: Path) -> Path:
    return project_dir / CONFIG_FILENAME


def load_config(project_dir: Path) -> LiteratureConfig:
    path = config_path_for(project_dir)
    if not path.exists():
        raise ConfigError(f"Configuration file not found: {path}. Run `get-paper init` first.")
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Failed to parse YAML in {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"Invalid literature.yml in {path}: expected a YAML mapping.")

    try:
        return LiteratureConfig.model_validate(raw)
    except ValidationError as exc:
        raise ConfigError(f"Invalid literature.yml schema in {path}:\n{exc}") from exc


def render_default_config(
    project: str,
    question: str | None = None,
    query: str | None = None,
    since: int = 2020,
    mailto: str | None = None,
) -> str:
    """Render an annotated, valid starter literature.yml."""
    resolved_question = question or (
        f"What are the major methods, evidence, and open limitations for {project}?"
    )
    resolved_query = query or project.replace("-", " ")
    mailto_line = (
        f'    mailto: "{mailto}"\n'
        if mailto
        else '    # mailto: "you@university.edu"  # Or set globally via `get-paper config init` (~/.config/get-paper/config.toml)\n'
    )

    return f"""project: "{project}"

question: >
  {resolved_question}

policy_profile:
  use_case: "academic_research"
  public_display: false
  retain_original_dataset: archival_only
  allow_full_text_mining: oa_only
  commercial_use: false
  attribution_required: true

sources:
  openalex:
    enabled: true
    query: '{resolved_query}'
    since: {since}
    document_types:
      - article
      - review
{mailto_line}    requests_per_second: 5.0

sync:
  schedule: weekly
  max_new_records_per_run: 200
  respect_api_quota: true
  cache_ttl_seconds: 21600

ranking:
  signals:
    - citation_count
    - recency
    - review_article
    - semantic_relevance
  must_read_count: 10
  skim_count: 15

extraction_schema:
  - research_question
  - method
  - dataset
  - sample_size
  - baseline
  - main_finding
  - limitation
  - relevance_to_project

citation_graph:
  seeds: []
  direction:
    - references
    - cited_by
  max_depth: 2
  max_nodes: 500
  stop_rules:
    - out_of_scope_topic
    - quota_low
    - too_old

outputs:
  - outputs/reading_queue.md
  - outputs/review_matrix.csv
  - graphs/citation_graph.graphml
  - bibtex/references.bib
  - outputs/weekly_digest.md
"""
