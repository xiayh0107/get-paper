---
name: get-paper
description: >-
  Search, download, verify, monitor, and systematically review academic papers using the
  deterministic `get-paper` CLI (OpenAlex, PubMed/NCBI E-utilities, arXiv, Semantic Scholar,
  Unpaywall, NCBI/Europe PMC, bioRxiv/medRxiv, institutional TDM APIs, SQLite, and Git). Use when
  the user asks to download papers/PDFs/BibTeX/meta.json (including arXiv LaTeX source) by DOI,
  arXiv ID, PMID, PMCID, paper title, or topic query (e.g. "下载论文", "下载 1706.03762",
  "下载最新 arXiv 论文", "按标题找 PDF"), search literature across OpenAlex/PubMed/arXiv/Semantic
  Scholar, verify PMIDs or audit a bibliography for fabricated references, verify factual/numerical
  claims against cited abstracts/full texts, build or maintain a reproducible Literature as Code
  review workspace (sync, enrich, queue, legal OA + browser full-text fetch, citation graph,
  schema-gated extraction), or monitor new arXiv/OpenAlex/PubMed papers on a schedule. Stops
  cleanly at verified acquisition (metadata, BibTeX, legal PDFs, native JATS/arXiv HTML); does not
  replace downstream OCR/PDF-to-Markdown parsers.
---

# get-paper — Deterministic Academic Paper & Literature-as-Code Skill

Use the deterministic `get-paper` CLI (alias: `litp`) for all scholarly API calls, legal OA PDF
acquisition, abstract backfill, deduplication, SQLite persistence, schema validation, and exports.
Never fabricate PMIDs/DOIs/statistics from memory, never scrape scholarly sites directly, never
use unauthorized shadow libraries (no Sci-Hub), and never hand-edit `data/papers.sqlite`.

> **Scope Boundary**: `get-paper` owns reliable upstream discovery, deduplication, citation
> verification, and compliant acquisition (metadata, BibTeX, verified `%PDF-` files, optional arXiv
> LaTeX sources, and native JATS XML / arXiv HTML). Leave downstream OCR or layout-heavy
> PDF-to-Markdown conversion to dedicated downstream tools.

## Intent Router — Pick the Lightest Mode First

Choose the right workflow immediately instead of forcing a full review workspace for simple tasks:

| User Request Pattern | Mode | Primary Command(s) | Workspace Needed? |
| :--- | :--- | :--- | :---: |
| Download specific paper(s) or top-N search results (PDF + `meta.json` + BibTeX, optional arXiv LaTeX) by DOI / arXiv ID / PMID / title / query / file | **Mode A: Quick Grab** | `get-paper grab` | No |
| Look up verified metadata/BibTeX for a DOI, arXiv ID, PMID, PMCID, or title; audit a `.bib`; verify a claim | **Mode B: Lookup & Verify** | `get-paper lookup`, `get-paper review refs`, `get-paper review claim` | No |
| Explore a topic or calibrate query hit counts across OpenAlex, PubMed, arXiv, or Semantic Scholar | **Mode C: Multi-Source Search** | `get-paper search` | No |
| Build a reproducible, auditable systematic literature review (dedup, queue, TDM/browser gaps, citation graph, review matrix) | **Mode D: Review Workspace** | `init` → `sync`/`add` → `enrich` → `queue` → `fetch`/`gaps` → `graph` → `extract` → `audit` | Yes |
| Monitor new papers weekly/daily (arXiv categories, OpenAlex, PubMed, Semantic Scholar) and emit a digest | **Mode E: Topic Monitor** | `get-paper watch` | Yes |

## Preflight

1. Verify the CLI is installed:
   ```bash
   get-paper --version
   ```
   If missing, install via `uv tool install get-paper-cli` (or run from repo via `uv run get-paper`).
2. Check configured credentials and browser preference in `~/.config/get-paper/config.toml`
   (`chmod 600` — strictly outside Git and `~/.zshrc`):
   ```bash
   get-paper config init
   get-paper config show --json
   ```
   Helpful optional keys: `openalex.mailto` (also feeds Unpaywall & NCBI fallback),
   `openalex.api_key`, `ncbi.api_key` (10 req/s PubMed & PMC), `s2.api_key` (5 req/s Semantic
   Scholar), `unpaywall.email`, institutional publisher keys (`[elsevier]`, `[wiley]`,
   `[springer]`), `[browser]` (`mode`, `app`, `downloads_dir`, `cdp_url`, `opencli_profile`), and
   optional `[institution]` (`get-paper config infer-institution <library-url> --save`).
   Never pass `--reveal` to `get-paper config show` or write plaintext API keys into `literature.yml`.
3. Always pass `--json` when invoking commands programmatically so you parse structured outputs
   and warnings cleanly.

---

## Mode A: Quick Grab — Zero-Workspace One-Shot Download

Resolves papers and downloads verified `%PDF-` binaries via the legal OA cascade (**arXiv →
Unpaywall → NCBI/Europe PMC OA → Semantic Scholar → bioRxiv/medRxiv (+ published DOI auto-upgrade)
→ Nature OA direct → OpenAlex OA**) alongside `meta.json` and `references.bib` — with **zero PDF
parsing**, atomic writes, and idempotent caching. Pass `--include-si` to also archive publicly
accessible supplementary materials (`suppl/<citekey>/`) from Nature/Springer ESM, Elsevier's open
CDN, and Europe PMC. See [references/arxiv-and-oa-guide.md](./references/arxiv-and-oa-guide.md) for
full recipes.

```bash
# By DOI, arXiv ID (new or legacy), PMID, PMCID, OpenAlex ID, or URL
get-paper grab 1706.03762 10.1038/s41586-021-03819-2 --out ./papers --json

# Include arXiv LaTeX source archive (<citekey>_src.tar.gz) or public supplementary materials (suppl/)
get-paper grab 1706.03762 --include-latex --out ./papers --json
get-paper grab 10.1038/s41586-021-03819-2 --include-si --out ./papers --json

# By exact/near-exact paper title (similarity >= 0.85 guard)
get-paper grab --title "Attention Is All You Need" --out ./papers --json

# Natural search + batch download (arXiv / OpenAlex / PubMed / Semantic Scholar)
get-paper grab --query "quantum machine learning" --source arxiv --category quant-ph --sort submitted --limit 10 --out ./papers --json
get-paper grab --query "single cell foundation model" --source openalex --since 2024 --limit 10 --out ./papers --json

# Batch extract DOIs / arXiv IDs / PMIDs from a Markdown, HTML, or BibTeX file
get-paper grab --file reading_list.md --out ./papers --json

# Metadata + BibTeX only (skip PDF download) or preview first
get-paper grab 1706.03762 --no-pdf --out ./papers --json
get-paper grab --query "LLM agent" --source arxiv --category cs.AI --since-days 7 --dry-run --json
```

If a paper has no legal OA PDF (`status: "metadata_only"` or `"blocked"`), report the saved
metadata/BibTeX and DOI link clearly; if the user has institutional access, offer to ingest it into
a workspace and run TDM APIs or `get-paper gaps fetch`.

---

## Mode B: Standalone Lookup, Bibliography Audit & Claim Verification

Zero workspace required. Never recall PMIDs, DOIs, or paper statistics from memory:

1. **Universal lookup & verified citation export** (accepts PMIDs, DOIs, arXiv IDs, PMCIDs,
   OpenAlex W-IDs, or `--title`; flags unresolved/fabricated IDs with exit code `2`):
   ```bash
   get-paper lookup 37292480 --json
   get-paper lookup 1706.03762 10.1038/s41592-025-02748-6 --format bibtex
   get-paper lookup --title "Attention Is All You Need" --json
   ```
2. **Audit an external bibliography (`.bib` / `.json` / PMID list)** against live NCBI PubMed for
   `VERIFIED` / `METADATA_MISMATCH` / `FABRICATED` entries:
   ```bash
   get-paper review refs references.bib --json
   get-paper review refs --pmids 37292480 --json
   ```
3. **Verify a specific numerical or factual claim** against a cited paper's abstract (or fetched
   full text inside a workspace). Returns `SUPPORTED` / `WEAK_SUPPORT` / `NOT_SUPPORTED` plus the
   excerpt for human judgment (always show the excerpt when `WEAK_SUPPORT` or `NOT_SUPPORTED`):
   ```bash
   get-paper review claim --ref 37292480 --claim "Large language models summarize gene sets" --json
   ```

---

## Mode C: Exploratory Multi-Source Search

Probe recall and sample titles without mutating workspace state across **OpenAlex**, **PubMed**,
**arXiv**, and **Semantic Scholar** (`s2`):

```bash
# OpenAlex (default) — broad cross-disciplinary & citation counts
get-paper search '"LLM agent" AND "literature review"' --since 2022 --type article --type review --dry-run --json
get-paper search '"LLM agent" AND "literature review"' --since 2022 --oa-only --limit 10 --json

# PubMed — biomedical MeSH/PICO & clinical precision
get-paper search '"metformin"[MeSH Terms] AND "randomized controlled trial"[pt]' --source pubmed --since 2020 --dry-run --json

# arXiv — preprints by keywords, category, author, and recent window
get-paper search "single-cell foundation model" --source arxiv --category q-bio.GN --category cs.LG --since-days 30 --sort submitted --limit 15 --json

# Semantic Scholar — CS/AI/interdisciplinary metadata & OA PDF links
get-paper search "retrieval augmented generation biomedical" --source s2 --since 2023 --oa-only --limit 10 --json
```

Read the query guides when crafting complex queries:
- OpenAlex: [references/openalex-query-guide.md](./references/openalex-query-guide.md)
- PubMed MeSH/PICO: [references/pubmed-query-syntax.md](./references/pubmed-query-syntax.md), [references/pubmed-query-recipes.md](./references/pubmed-query-recipes.md), [references/pubmed-api-reference.md](./references/pubmed-api-reference.md)
- arXiv & OA cascade: [references/arxiv-and-oa-guide.md](./references/arxiv-and-oa-guide.md)

---

## Mode D: Reproducible Literature Review Workspace (Plan · Execute · Interpret · Calibrate)

### 1. Plan — Research Intent & Query Calibration
1. Clarify the research question, time range (`since`), document types, and target sources
   (`openalex` default; enable `pubmed` for biomedical/clinical reviews; enable `arxiv` for
   CS/AI/ML/computational-bio preprints; enable `semantic_scholar` as needed).
2. Initialize a workspace if `literature.yml` does not exist yet:
   ```bash
   get-paper init <project-dir> --project <slug> --question "<question>" --query "<query>" --since 2020 --json
   ```
3. Probe recall with `get-paper search ... --dry-run --json` before syncing; refine queries if
   `total_remote_hits` far exceeds `sync.max_new_records_per_run` (default `200`).

### 2. Execute — Sync, Add, Enrich, Queue, Compliant Full-Text & Citation Graph
1. **Sync enabled sources** (OpenAlex + optional PubMed / arXiv / Semantic Scholar), deduplicate
   across all 5 tiers (DOI → PMID/arXiv/OpenAlex/S2/PMCID → Title+Author+Year → fuzzy review), and
   export `bibtex/references.bib`, `outputs/changes.md`, and `runs/*.json`:
   ```bash
   get-paper sync --project-dir <dir> --json
   ```
   Or ingest explicit DOIs, arXiv IDs, PMIDs, PMCIDs, OpenAlex W-IDs, titles, or reference files:
   ```bash
   get-paper add 10.1038/s41586-026-11362-1 1706.03762 --project-dir <dir> --requeue --json
   get-paper add --title "Attention Is All You Need" --project-dir <dir> --requeue --json
   get-paper add --file <article-or-refs.html> --project-dir <dir> --requeue --json
   ```
2. **Mandatory Abstract & Identifier Enrichment** (never skip when `missing_abstracts > 0` or
   after `graph` expansion): backfills missing abstracts & PMID/PMCID/arXiv IDs via PubMed,
   bioRxiv/medRxiv, arXiv, Crossref, Europe PMC, and Semantic Scholar, then re-ranks the queue:
   ```bash
   get-paper enrich --project-dir <dir> --fill-ids --requeue --json
   ```
3. **Generate tiered reading queue** (`must_read` / `skim` / `check_entitlement` / `skip`):
   ```bash
   get-paper queue --project-dir <dir> --top 30 --json
   ```
4. **Retrieve compliant full text & archive PDFs**: `get-paper fetch` executes channels in priority
   order: **local PDFs** (`pdfs/` + `browser.downloads_dir`) → **arXiv** (native HTML5 or PDF) →
   **NCBI PMC JATS XML** → **Europe PMC JATS XML** → **institutional Elsevier / Wiley / Springer
   TDM** (requires `allow_full_text_mining: entitlement_required`) → **Unpaywall** → **Semantic
   Scholar OA** → **bioRxiv/medRxiv** → **OpenAlex OA**. Pass `--prefer-pdf` to prioritize archival
   PDFs (saved in gitignored `pdfs/<citekey>.pdf`) before XML-only channels:
   ```bash
   get-paper fetch --project-dir <dir> --tier must_read --prefer-pdf --json
   ```
5. **Resolve Remaining Paywalled Gaps Using the User's Configured Browser (e.g. Microsoft Edge)**:
   Follow [references/browser-entitlement-guide.md](./references/browser-entitlement-guide.md)
   strictly (check `get-paper dedup list` first so published versions are not re-fetched as
   preprints; never silently replace a configured desktop browser with an isolated cookie-less
   webview):
   ```bash
   get-paper gaps list --project-dir <dir> --tier must_read --json
   get-paper gaps list --project-dir <dir> --tier all --missing-pdf --json
   get-paper gaps fetch --project-dir <dir> --browser "Microsoft Edge" --limit 5 --json
   get-paper gaps fetch --project-dir <dir> --cdp-url http://127.0.0.1:9222 --limit 5 --json
   get-paper gaps fetch --project-dir <dir> --browser "Microsoft Edge" --missing-pdf --tier all --limit 5 --json
   get-paper gaps verify --project-dir <dir> --json
   get-paper gaps resume --project-dir <dir> --limit 5 --json
   ```
   Interactive fallback only when a publisher still requires SSO sign-in (`login_required`) or
   remains `needs_human`:
   ```bash
   get-paper gaps open --project-dir <dir> --browser "Microsoft Edge" --limit 5 --json
   get-paper fetch --project-dir <dir> --source local_pdf --pdfs-dir ~/Downloads --tier all --json
   ```
6. **Expand bounded seed-based local citation graph** (always follow with `enrich --requeue`):
   ```bash
   get-paper graph --project-dir <dir> --seed <doi-or-citekey> --depth 2 --max-nodes 500 --json
   get-paper enrich --project-dir <dir> --requeue --json
   ```

### 3. Interpret — Schema-Gated Structured Extraction & Verified Synthesis
1. Export a bounded batch with the dynamic JSON Schema:
   ```bash
   get-paper extract prepare --project-dir <dir> --tier must_read --batch-size 10 --include-full-text --json
   ```
2. Read each paper's `abstract` / `full_text` and emit a JSON array matching `json_schema` (see
   [references/extraction-schema.md](./references/extraction-schema.md)).
   - **Anti-Hallucination Guardrails**: When `abstract` is `null` (`ABSTRACT_UNAVAILABLE`), never
     invent methods or findings from the title — set unknown fields to `"not_reported_in_abstract"`,
     `source_basis` to `"metadata_only"`, `claims: []`, and `confidence <= 0.3`. Never pass
     `--human` unless the researcher explicitly reviewed and approved those rows.
3. Validate and persist via the CLI gatekeeper (fix any exit code `2` schema errors and re-apply):
   ```bash
   get-paper extract apply --project-dir <dir> --input <batch-output.json> --model <your-model-id> --json
   ```
4. Cite papers with exact `[@citekey]` markers in drafts, then run mandatory verification:
   ```bash
   get-paper review verify outputs/related_work_draft.md --project-dir <dir> --json
   ```

### 4. Calibrate — Surface Uncertainty & Human Review Round-Trip
Always finish a review cycle by running:
```bash
get-paper audit --project-dir <dir> --json
```
Disclose fuzzy duplicates (`get-paper dedup list --project-dir <dir> --json`), missing abstracts /
entitlement gaps, and unreviewed/low-confidence extractions (see
[references/calibration-checklist.md](./references/calibration-checklist.md)). After human edits to
`outputs/review_matrix.csv`, sync corrections back into SQLite:
```bash
get-paper extract import-csv --project-dir <dir> --json
```

---

## Mode E: Continuous Literature & arXiv Monitoring (`watch`)

Run incremental multi-source checks across all enabled sources in `literature.yml` (OpenAlex,
PubMed, arXiv, Semantic Scholar) to generate `outputs/weekly_digest.md`, `outputs/changes.md`, and
updated `bibtex/references.bib`:

```bash
get-paper watch --project-dir <dir> --weekly --json
get-paper watch --project-dir <dir> --weekly --since-days 7 --json
```

---

## Command Quick Reference

| Action | Command |
| :--- | :--- |
| Manage user credentials, browser & institution | `get-paper config init` / `get-paper config show --json` / `get-paper config infer-institution <url> --save` |
| One-shot download (PDF + SI + meta + BibTeX) | `get-paper grab <id-or-doi> --include-si --out ./papers --json` / `get-paper grab --query "<q>" --source arxiv --limit 10 --json` |
| Universal lookup (PMID/DOI/arXiv/title) | `get-paper lookup <id> --format bibtex` / `get-paper lookup --title "<title>" --json` |
| Multi-source exploratory search | `get-paper search "<query>" --source openalex --dry-run --json` (`--source pubmed` / `arxiv` / `s2`) |
| Initialize review workspace | `get-paper init <dir> --project <name> --question "<q>" --query "<q>" --json` |
| Add explicit DOIs/arXiv/PMIDs/titles/file | `get-paper add <id> --project-dir <dir> --requeue --json` / `get-paper add --title "<t>" --project-dir <dir> --json` |
| Sync & deduplicate all enabled sources | `get-paper sync --project-dir <dir> --json` |
| Backfill missing abstracts & IDs | `get-paper enrich --project-dir <dir> --fill-ids --requeue --json` |
| Generate reading queue | `get-paper queue --project-dir <dir> --top 30 --json` |
| Fetch compliant full texts & PDFs | `get-paper fetch --project-dir <dir> --tier must_read --prefer-pdf --json` |
| List/auto-fetch/resume/open browser gaps | `get-paper gaps list --project-dir <dir> --missing-pdf --json` / `get-paper gaps fetch --project-dir <dir> --browser "Microsoft Edge" --limit 5 --json` / `get-paper gaps resume --project-dir <dir> --limit 5 --json` |
| Auto-ingest downloaded/Zotero PDFs | `get-paper fetch --project-dir <dir> --source local_pdf --pdfs-dir ~/Downloads --recursive --json` |
| Prepare / apply / import extractions | `get-paper extract prepare --project-dir <dir> --tier must_read --include-full-text --json` / `get-paper extract apply --project-dir <dir> --input <file> --model <id> --json` / `get-paper extract import-csv --project-dir <dir> --json` |
| Expand citation graph | `get-paper graph --project-dir <dir> --seed <ref> --depth 2 --max-nodes 500 --json` |
| Verify drafts / audit `.bib` / check claims | `get-paper review verify <file.md> --project-dir <dir> --json` / `get-paper review refs <file.bib> --json` / `get-paper review claim --ref <id> --claim "<text>" --json` |
| Inspect/resolve fuzzy duplicates | `get-paper dedup list --project-dir <dir> --json` / `get-paper dedup merge <id>` / `get-paper dedup distinct <id>` |
| Transparency audit & weekly monitor | `get-paper audit --project-dir <dir> --json` / `get-paper watch --project-dir <dir> --weekly --since-days 7 --json` |
