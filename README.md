# get-paper — Literature as Code (OpenAlex · PubMed · arXiv · Semantic Scholar CLI & Agent Skill)

[![CI](https://github.com/xiayh0107/get-paper/actions/workflows/ci.yml/badge.svg)](https://github.com/xiayh0107/get-paper/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](./LICENSE)

**`get-paper`** (short alias: `litp`) implements **Literature as Code** plus **zero-workspace one-shot paper retrieval**: search across **OpenAlex**, **PubMed**, **arXiv**, and **Semantic Scholar**, download verified legal OA PDFs (via **arXiv → Unpaywall → PMC OA → Semantic Scholar → bioRxiv/medRxiv → OpenAlex OA**) + `meta.json` + BibTeX, or turn a declarative `literature.yml` into an auditable, Git-versioned systematic review repository backed by **SQLite**, a **zero-LLM-key deterministic CLI**, and a **cross-agent Skill**.

> Design & architecture docs: see [docs/README.md](./docs/README.md) (`01`–`07`).

---

## Why Deterministic CLI + Lightweight Skill?

- **Deterministic Python CLI**: Owns multi-source retrieval (**OpenAlex**, **NCBI PubMed** MeSH/PICO, **arXiv** Atom API with categories/authors/date windows, **Semantic Scholar**), zero-workspace one-shot download (`get-paper grab`: legal OA PDF + optional arXiv LaTeX source + `meta.json` + BibTeX, zero downstream PDF parsing), universal identifier/title lookup (`lookup` / `add`), polite rate limiting, policy-aware SHA-256 disk caching, 5-tier cross-source deduplication, SQLite `Run` audit trails, multi-signal BM25 reading queues, compliant full-text retrieval (Local PDFs, arXiv HTML/PDF, NCBI/Europe PMC JATS, Elsevier/Wiley/Springer TDM, Unpaywall, S2, bioRxiv, OA), 50-ID batch citation graph expansion (`.graphml`), BibTeX export, JSON Schema validation, external bibliography fabrication audits (`review refs`), numerical claim verification (`review claim`), and multi-source incremental monitoring (`watch`) — with **zero LLM API keys required**.
- **Publishable Agent Skill (`skills/get-paper/`)**: Guides Antigravity, Claude Code, Codex, or Cursor with an upfront **Intent Router** (Quick Grab · Lookup/Verify · Multi-Source Search · Full Review Workspace · Topic Monitor) while the CLI enforces schema validation, anti-hallucination guardrails, and `reviewed_by_human` persistence.

---

## Installation

### 1. Install the CLI

```bash
# Recommended (uv)
uv tool install get-paper-cli

# Or pipx / pip
pipx install get-paper-cli
# pip install get-paper-cli
```

Set your OpenAlex credentials and email once in the private XDG user config (`~/.config/get-paper/config.toml`, `chmod 600` — kept strictly outside Git and `~/.zshrc`):

```bash
# Create ~/.config/get-paper/config.toml (chmod 600)
get-paper config init

# Set values interactively or via CLI (secret keys prompt securely without shell history)
get-paper config set openalex.mailto "you@university.edu"
get-paper config set openalex.api_key
# Optional: PubMed E-utilities free key (raises NCBI limit from 3 to 10 req/s)
get-paper config set ncbi.api_key
# Optional: Semantic Scholar API key (raises limit from 1 to 5 req/s) & Unpaywall email (defaults to openalex.mailto)
get-paper config set s2.api_key
get-paper config set unpaywall.email "you@university.edu"
# Optional: institutional full-text TDM credentials (campus IP or insttoken)
get-paper config set elsevier.api_key
# get-paper config set elsevier.insttoken   # only needed off-campus
get-paper config set wiley.tdm_token
get-paper config set springer.api_key       # free /openaccess/jats (add springer.api_metric for TDM /xmldata/jats)

# Optional: selectable browser channel & cross-platform CDP for remaining institutional PDF gaps
get-paper config set browser.mode agent            # agent | cdp | opencli | system | zotero
get-paper config set browser.app "Google Chrome"   # Arc | Safari | Firefox | Microsoft Edge | Brave Browser
get-paper config set browser.downloads_dir "~/Downloads"
# Optional: cross-platform Chromium CDP endpoint (macOS / Linux / Windows) for same-origin PDF fetch
get-paper config set browser.cdp_url "http://127.0.0.1:9222"
# Optional: infer institutional SSO domains / EZproxy template from your library portal URL (zero hardcoded presets)
get-paper config infer-institution "https://ezproxy.university.edu/login" --save
# Inspect effective auth sources, browser prefs & institution config (secrets masked by default)
get-paper config show
```

> Environment variables (`OPENALEX_API_KEY`, `OPENALEX_MAILTO`) and `GET_PAPER_CONFIG` / `XDG_CONFIG_HOME` are also supported for CI or per-session overrides. Precedence: CLI flag > env var > project `literature.yml` (non-secret fields) > `~/.config/get-paper/config.toml`.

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

## Quick Grab (Zero Workspace Required)

Download verified legal OA PDFs + optional public supplementary materials (`--include-si` → `suppl/<citekey>/`) + redacted `meta.json` + `references.bib` immediately without initializing a project (strictly legal OA cascade: arXiv → Unpaywall → PMC OA → Semantic Scholar → bioRxiv/medRxiv with published-DOI auto-upgrade → Nature OA direct → OpenAlex OA; zero downstream PDF parsing):

```bash
# By arXiv ID, DOI, PMID, PMCID, or OpenAlex ID (optional --include-latex or --include-si)
get-paper grab 1706.03762 10.1038/s41586-021-03819-2 --out ./papers
get-paper grab 1706.03762 --include-latex --out ./papers
get-paper grab 10.1038/s41586-021-03819-2 --include-si --out ./papers

# By exact/near-exact paper title
get-paper grab --title "Attention Is All You Need" --out ./papers

# Search & batch download recent arXiv / OpenAlex / PubMed / Semantic Scholar papers
get-paper grab --query "quantum machine learning" --source arxiv --category quant-ph --sort submitted --limit 10 --out ./papers

# Universal verified lookup (PMID, DOI, arXiv ID, PMCID, OpenAlex ID, or --title)
get-paper lookup 1706.03762 37292480 --format bibtex
```

---

## 7-Step Review Workspace Quickstart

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

# 4b. (Optional) Fetch compliant full texts via local pdfs/, Europe PMC, Elsevier, Wiley, Springer Nature, & OA
#     Note: set `policy_profile.allow_full_text_mining: entitlement_required` in literature.yml
#     to enable institutional ScienceDirect / Wiley / Springer TDM retrieval for subscribed non-OA articles.
get-paper fetch --tier must_read
# Optional: inspect remaining non-API gaps, open in your chosen browser, and auto-ingest downloaded/Zotero PDFs (zero renaming!)
get-paper gaps list --tier must_read
get-paper gaps open --browser "Google Chrome" --limit 5
get-paper fetch --source local_pdf --pdfs-dir ~/Downloads --tier all
# Or recursively ingest from Zotero storage:
# get-paper fetch --source local_pdf --pdfs-dir ~/Zotero/storage --recursive --tier all

# 5. Prepare schema-annotated batch for Agent extraction, validate & apply results
get-paper extract prepare --tier must_read --batch-size 10 --include-full-text --json
get-paper extract apply --input extracted.json --model my-agent-model
# After human edits to outputs/review_matrix.csv, sync reviewed_by_human=1 back:
get-paper extract import-csv

# 6. Expand bounded seed-based citation graph -> graphs/citation_graph.graphml
get-paper graph --depth 2 --max-nodes 500

# 7. Audit uncertainty, verify draft citations/claims, audit external .bib files, and watch weekly
get-paper audit
get-paper review verify outputs/related_work_draft.md
get-paper review refs references.bib
get-paper review claim --ref 37292480 --claim "LLMs summarize gene sets"
get-paper lookup 37292480 --format bibtex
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
│   ├── papers.sqlite              # Normalized papers, authors, citations, fulltext metadata, extractions
│   ├── cache/                     # Policy-aware SHA-256 API response cache (.gitignored)
│   └── fulltext/                  # Extracted compliant full texts (.gitignored, never pushed to Git)
├── pdfs/                          # Optional user-downloaded institutional PDFs (.gitignored)
├── outputs/
│   ├── reading_queue.md           # Tiered priority reading list with rationale
│   ├── entitlement_gaps.md        # Remaining paywalled DOIs & expected pdfs/<citekey>.pdf paths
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
