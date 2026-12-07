# get-paper — Literature as Code (OpenAlex CLI + Agent Skill)

[![CI](https://github.com/xiayh0107/get-paper/actions/workflows/ci.yml/badge.svg)](https://github.com/xiayh0107/get-paper/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](./LICENSE)

**`get-paper`** (short alias: `litp`) implements the **Literature as Code** architecture: turn a declarative `literature.yml` research intent into an executable, auditable, Git-versioned literature repository powered by **OpenAlex**, **SQLite**, a **zero-LLM-key deterministic CLI**, and a **cross-agent Skill**.

> Design & architecture docs: see [docs/README.md](./docs/README.md) (`01`–`07`).

---

## Why Deterministic CLI + Lightweight Skill?

- **Deterministic Python CLI**: Owns OpenAlex cursor pagination, inverted-index abstract reconstruction, Polite Pool rate limiting, policy-aware SHA-256 disk caching, 5-tier cross-source deduplication, SQLite `Run` audit trails, multi-signal BM25 reading queues, 50-ID batch citation graph expansion (`.graphml`), BibTeX export, JSON Schema validation, and citation-grounding verification — with **zero LLM API keys required**.
- **Publishable Agent Skill (`skills/get-paper/`)**: Guides Antigravity, Claude Code, Codex, or Cursor through **Plan → Execute → Interpret → Calibrate**, using the host Agent's own intelligence for semantic extraction while the CLI enforces schema validation, anti-hallucination guardrails, and `reviewed_by_human` persistence.

---

## Installation

### 1. Install the CLI

```bash
# Recommended (uv)
uv tool install get-paper

# Or pipx / pip
pipx install get-paper
# pip install get-paper
```

Set your email once for OpenAlex's faster **Polite Pool**:

```bash
export OPENALEX_MAILTO="you@university.edu"
```

### 2. Install the Companion Agent Skill

**Option A — Built-in version-locked installer (works offline, no Node required):**

```bash
# Global cross-agent path (~/.agents/skills/get-paper)
get-paper skill install --global

# Or target Claude Code / Antigravity / current workspace
get-paper skill install --target claude --global
get-paper skill install --target agents --workspace
```

**Option B — Community `npx skills` CLI:**

```bash
npx skills add xiayh0107/get-paper -g
```

---

## 7-Step Quickstart

```bash
# 1. Initialize a Git-versioned research workspace
get-paper init llm-lit-review \
  --question "How do LLM agents assist systematic literature review?" \
  --query '"LLM agent" "literature review"' \
  --since 2022

cd llm-lit-review

# 2. Calibrate query recall before syncing
get-paper search '"LLM agent" "literature review"' --since 2022 --dry-run
get-paper search '"LLM agent" "literature review"' --since 2022 --limit 10

# 3. Sync from OpenAlex, deduplicate (P1-P5), export BibTeX + audit Run JSON
get-paper sync

# 4. Generate tiered reading queue (must_read / skim / check_entitlement / skip)
get-paper queue --top 30

# 5. Prepare schema-annotated batch for Agent extraction, validate & apply results
get-paper extract prepare --tier must_read --batch-size 10 --json
get-paper extract apply --input extracted.json --model my-agent-model
# After human edits to outputs/review_matrix.csv, sync reviewed_by_human=1 back:
get-paper extract import-csv

# 6. Expand bounded seed-based citation graph -> graphs/citation_graph.graphml
get-paper graph --depth 2 --max-nodes 500

# 7. Audit uncertainty, verify draft citations, and run weekly incremental digests
get-paper audit
get-paper review verify outputs/related_work_draft.md
get-paper watch --weekly
```

Every command supports `--json` for machine-readable Agent orchestration and semantic exit codes:
`0` (ok), `2` (config/schema/verification failure), `3` (quota exceeded), `4` (network/source failure).

---

## Workspace Artifacts Generated

```text
<your-research-project>/
├── literature.yml                 # Declarative research intent & policy_profile
├── data/
│   ├── papers.sqlite              # Normalized papers, authors, citations, extractions, runs
│   └── cache/                     # Policy-aware SHA-256 API response cache (.gitignored)
├── outputs/
│   ├── reading_queue.md           # Tiered priority reading list with rationale
│   ├── review_matrix.csv          # Structured cross-paper comparison matrix (human-editable)
│   ├── claims.json                # Section-grounded claims with confidence & review status
│   ├── changes.md                 # Per-run diff summary (added, updated, missing abstracts)
│   └── weekly_digest.md           # Incremental monitoring digest
├── bibtex/
│   └── references.bib             # Cleaned, deterministic BibTeX
├── graphs/
│   └── citation_graph.graphml     # Gephi/Cytoscape graph with in-degree & Brandes centrality
└── runs/
    └── YYYY-MM-DD-sync-<id>.json  # Complete per-run audit & API usage trail
```

---

## Development

```bash
uv sync --all-groups
uv run ruff check src tests
uv run pytest
uv build
```
