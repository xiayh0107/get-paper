---
name: get-paper
description: >-
  Manage reproducible, auditable academic literature reviews as code and verify biomedical
  citations end-to-end using the `get-paper` CLI backed by OpenAlex, PubMed (NCBI E-utilities),
  institutional TDM full-text APIs, SQLite, and Git. Use when the user asks to search academic or
  biomedical literature (OpenAlex or PubMed MeSH/PICO), look up PMIDs, build or maintain a
  literature review repository, prioritize a reading queue, fetch compliant full texts, extract a
  structured review matrix and claims with provenance, expand a local citation graph, audit a
  bibliography for fabricated or mismatched references, verify whether factual/numerical claims are
  supported by cited abstracts/full texts, or run weekly literature monitoring.
---

# get-paper — Literature as Code Operator Skill

Use the deterministic `get-paper` CLI (alias: `litp`) to run all external API calls, deduplication,
SQLite persistence, schema validation, and file exports. Never scrape scholarly sites directly or
hand-edit `data/papers.sqlite`.

## Preflight

1. Verify the CLI is installed:
   ```bash
   get-paper --version
   ```
   If missing, instruct the user (or install if permitted):
   ```bash
   uv tool install get-paper
   ```
2. Recommend configuring OpenAlex credentials/email in the private XDG user config
   (`~/.config/get-paper/config.toml`, `chmod 600` — outside Git and `~/.zshrc`):
   ```bash
   get-paper config init
   get-paper config show --json
   ```
   Instruct the user to fill `mailto` / `api_key` (and optional `[ncbi]` for 10 req/s PubMed
   E-utilities, or `[elsevier]`, `[wiley]`, `[springer]` credentials for institutional TDM / OA
   JATS access) in `~/.config/get-paper/config.toml` directly (or via
   `get-paper config set openalex.mailto "<email>"` / `get-paper config set openalex.api_key` /
   `get-paper config set ncbi.api_key` / `get-paper config set elsevier.api_key` /
   `get-paper config set wiley.tdm_token` / `get-paper config set springer.api_key`).
   Never pass `--reveal` to `get-paper config show` or write plaintext API keys into `literature.yml`.
3. Always pass `--json` when invoking commands programmatically so you parse structured outputs
   and warnings cleanly.

## Four-Role Operating Workflow (Plan · Execute · Interpret · Calibrate)

### 1. Plan — Research Intent & Query Calibration
1. Clarify the user's research question, time range (`since`), and desired document types.
2. Initialize a workspace if `literature.yml` does not exist yet:
   ```bash
   get-paper init <project-dir> --project <slug> --question "<question>" --query "<query>" --since 2020 --json
   ```
3. Before syncing, probe recall and precision without mutating state:
   ```bash
   get-paper search "<query>" --since 2020 --type article --type review --dry-run --json
   get-paper search "<query>" --since 2020 --type article --type review --limit 10 --json
   ```
   - Inspect `total_remote_hits` and sample titles.
   - If `total_remote_hits` is far larger than `sync.max_new_records_per_run` (default `200`), refine
     the query with tighter terms or date/type filters before writing `literature.yml`.
   - For OpenAlex search and filter rules, read [references/openalex-query-guide.md](./references/openalex-query-guide.md).
   - For biomedical / clinical PubMed queries (MeSH `[MeSH Terms]`, `[tiab]`, `[pt]`, PICO templates),
     probe with `--source pubmed` and consult [references/pubmed-query-syntax.md](./references/pubmed-query-syntax.md),
     [references/pubmed-query-recipes.md](./references/pubmed-query-recipes.md), and
     [references/pubmed-api-reference.md](./references/pubmed-api-reference.md):
     ```bash
     get-paper search '"metformin"[MeSH Terms] AND "randomized controlled trial"[pt]' --source pubmed --since 2020 --dry-run --json
     ```
     Enable `sources.pubmed.enabled: true` in `literature.yml` to cross-source sync PubMed alongside
     OpenAlex through the same 5-tier deduplicator.

### 2. Execute — Deterministic Sync, Queue & Citation Graph
1. Synchronize OpenAlex metadata, deduplicate, and export `bibtex/references.bib`,
   `outputs/changes.md`, and `runs/*.json`:
   ```bash
   get-paper sync --project-dir <dir> --json
   ```
2. Generate the tiered reading queue (`must_read` / `skim` / `check_entitlement` / `skip`):
   ```bash
   get-paper queue --project-dir <dir> --top 30 --json
   ```
3. (Optional) Retrieve compliant full text for top queued papers via local `pdfs/`, Europe PMC JATS
   XML, institutional Elsevier / Wiley / Springer Nature TDM APIs (requires
   `allow_full_text_mining: entitlement_required` in `literature.yml`), and OpenAlex OA URLs:
   ```bash
   get-paper fetch --project-dir <dir> --tier must_read --json
   ```
   Any remaining non-entitled papers are written to `outputs/entitlement_gaps.md`. Inspect gaps and
   the user's preferred browser channel (`agent` / `opencli` / `system` / `zotero`) via:
   ```bash
   get-paper gaps list --project-dir <dir> --tier must_read --json
   ```
   Follow [references/browser-entitlement-guide.md](./references/browser-entitlement-guide.md) to
   resolve those few `must_read` gaps via the user's chosen browser (e.g., built-in Browser Agent,
   `opencli-browser`, `get-paper gaps open --project-dir <dir> --browser "Google Chrome" --limit 5`,
   or Zotero), then auto-ingest downloaded PDFs with **zero manual renaming** (matches by filename
   stem or page 1–2 DOI/title):
   ```bash
   get-paper fetch --project-dir <dir> --source local_pdf --pdfs-dir ~/Downloads --tier all --json
   ```
   *(Pass `--recursive` when scanning nested trees such as `~/Zotero/storage`.)*
4. Expand a bounded seed-based local citation graph (optional, recommended after confirming seeds):
   ```bash
   get-paper graph --project-dir <dir> --seed <doi-or-citekey> --depth 2 --max-nodes 500 --json
   ```
   After `graph`, re-run `get-paper queue --project-dir <dir> --json` so high in-degree foundational
   papers receive a graph bonus in the reading queue.
5. For recurring monitoring cycles:
   ```bash
   get-paper watch --project-dir <dir> --weekly --json
   ```

### 3. Interpret — Schema-Gated Structured Extraction & Verified Synthesis
1. Export a bounded batch of papers together with the exact dynamic JSON Schema (add
   `--include-full-text` if you ran `get-paper fetch`):
   ```bash
   get-paper extract prepare --project-dir <dir> --tier must_read --batch-size 10 --include-full-text --json
   ```
2. For each paper in the batch, read its `abstract` (and `full_text` if present, or `oa_url` **only**
   if `entitlement.can_mine_text` is `true` and you actually inspect it). Produce a JSON array strictly
   matching `json_schema`.
   Read [references/extraction-schema.md](./references/extraction-schema.md) for field & confidence rules.
   - **Strict Anti-Hallucination Guardrails**:
     - If `abstract` is `null` (`ABSTRACT_UNAVAILABLE`), **never** invent methods, datasets, or findings
       from the title. Set unknown fields to `"not_reported_in_abstract"`, set `source_basis` to
       `"metadata_only"`, keep `claims: []`, and set `confidence <= 0.3`.
     - Never pass `--human` to `extract apply` unless the researcher explicitly reviewed and approved
       those exact rows.
3. Submit the JSON through the CLI schema gatekeeper to update SQLite, `outputs/review_matrix.csv`,
   and `outputs/claims.json`:
   ```bash
   get-paper extract apply --project-dir <dir> --input <batch-output.json> --model <your-model-id> --json
   ```
   If exit code `2` is returned, fix every reported validation error and re-apply.
4. If the user asks for `outputs/gaps.md` or `outputs/related_work_draft.md`, cite every paper using
   exact `[@citekey]` markers from `papers.sqlite`, then **mandatory verification**:
   ```bash
   get-paper review verify outputs/related_work_draft.md --project-dir <dir> --json
   ```
   Do not present a draft as verified if `ok` is `false` or `unresolved` is non-empty.

### Standalone PubMed Lookup, Bibliography Audit & Claim Verification (No Workspace Required)

Whenever a response cites a PubMed paper, or when the user asks to check PMIDs, audit an external
`.bib` file, or verify a specific numerical/factual claim — **never recall PMIDs or statistics from
memory**; run these deterministic checks directly:

1. **Fetch & verify PMIDs** (flags unresolved/fabricated PMIDs with exit code `2`; supports
   `--format bibtex` with `verified = {true}` provenance fields, `md`, `csv`, `text`, or `--json`):
   ```bash
   get-paper lookup 37292480 --json
   get-paper lookup 37292480 --format bibtex
   ```
2. **Audit an external bibliography (`.bib` / `.json` / PMID list)** against live NCBI PubMed for
   `VERIFIED` / `METADATA_MISMATCH` / `FABRICATED` entries:
   ```bash
   get-paper review refs references.bib --json
   get-paper review refs --pmids 37292480 --json
   ```
3. **Verify a specific numerical or factual claim** against a cited paper's abstract (or fetched
   full text inside a workspace). Returns `SUPPORTED` / `WEAK_SUPPORT` / `NOT_SUPPORTED` plus the
   abstract excerpt for human judgment:
   ```bash
   get-paper review claim --ref 37292480 --claim "Large language models summarize gene sets" --json
   ```
   Heuristic verification is not a substitute for human reading on high-stakes manuscripts; always
   show the excerpt when status is `WEAK_SUPPORT` or `NOT_SUPPORTED`.

### 4. Calibrate — Surface Uncertainty & Human Review Round-Trip
Always finish a research cycle by running:
```bash
get-paper audit --project-dir <dir> --json
```
Explicitly report to the researcher (see [references/calibration-checklist.md](./references/calibration-checklist.md)):
- **Fuzzy duplicate candidates** (`deduplication.pending_review_count > 0`): inspect via
  `get-paper dedup list --project-dir <dir> --json` and ask before running `dedup merge` / `dedup distinct`.
- **Missing abstracts / entitlement gaps** (`corpus.missing_abstract_papers`) and `check_entitlement` items.
- **Unreviewed or low-confidence extractions** (`confidence < 0.7`): invite the researcher to edit
  `outputs/review_matrix.csv` and persist their corrections back into SQLite via:
  ```bash
  get-paper extract import-csv --project-dir <dir> --json
  ```

## Command Quick Reference

| Action | Command |
| :--- | :--- |
| Manage user credentials | `get-paper config init` / `get-paper config show --json` / `get-paper config path` |
| Initialize workspace | `get-paper init <dir> --project <name> --question "<q>" --query "<q>" --json` |
| Probe OpenAlex / PubMed query | `get-paper search "<query>" --since 2020 --dry-run --json` / `--source pubmed` |
| Lookup & verify PMIDs | `get-paper lookup <pmid> --format bibtex` / `get-paper lookup <pmid> --json` |
| Sync & deduplicate | `get-paper sync --project-dir <dir> --json` |
| Generate reading queue | `get-paper queue --project-dir <dir> --top 30 --json` |
| Fetch compliant full texts | `get-paper fetch --project-dir <dir> --tier must_read --json` |
| List/open entitlement gaps | `get-paper gaps list --project-dir <dir> --json` / `get-paper gaps open --project-dir <dir> --limit 5` |
| Auto-ingest downloaded PDFs | `get-paper fetch --project-dir <dir> --source local_pdf --pdfs-dir ~/Downloads --recursive --json` |
| Prepare extraction batch | `get-paper extract prepare --project-dir <dir> --tier must_read --batch-size 10 --include-full-text --json` |
| Validate & save extractions | `get-paper extract apply --project-dir <dir> --input <file> --model <id> --json` |
| Import human CSV edits | `get-paper extract import-csv --project-dir <dir> --json` |
| Extraction coverage | `get-paper extract status --project-dir <dir> --json` |
| Expand citation graph | `get-paper graph --project-dir <dir> --seed <ref> --depth 2 --max-nodes 500 --json` |
| Verify draft citations | `get-paper review verify <file.md> --project-dir <dir> --json` |
| Audit external `.bib` / PMIDs | `get-paper review refs <file.bib> --json` |
| Verify factual/numeric claim | `get-paper review claim --ref <pmid-or-citekey> --claim "<text>" --json` |
| Inspect/resolve duplicates | `get-paper dedup list --project-dir <dir> --json` / `dedup merge <id>` / `dedup distinct <id>` |
| Full transparency audit | `get-paper audit --project-dir <dir> --json` |
| Weekly incremental digest | `get-paper watch --project-dir <dir> --weekly --json` |
