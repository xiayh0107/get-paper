---
name: get-paper
description: >-
  Manage reproducible, auditable academic literature reviews as code and verify biomedical
  citations end-to-end using the `get-paper` CLI backed by OpenAlex, PubMed (NCBI E-utilities),
  NCBI PMC full-text JATS XML, institutional TDM full-text APIs, SQLite, and Git. Use when the user
  asks to search academic or biomedical literature (OpenAlex or PubMed MeSH/PICO), look up PMIDs,
  build or maintain a literature review repository, backfill missing abstracts, prioritize a reading
  queue, fetch compliant full texts (APIs + user's configured browser such as Microsoft Edge),
  extract a structured review matrix and claims with provenance, expand a local citation graph,
  audit a bibliography for fabricated or mismatched references, verify whether factual/numerical
  claims are supported by cited abstracts/full texts, or run weekly literature monitoring.
---

# get-paper — Literature as Code Operator Skill

Use the deterministic `get-paper` CLI (alias: `litp`) to run all external API calls, abstract
backfill, deduplication, SQLite persistence, schema validation, and file exports. Never scrape
scholarly sites directly or hand-edit `data/papers.sqlite`.

## Preflight

1. Verify the CLI is installed:
   ```bash
   get-paper --version
   ```
   If missing, instruct the user (or install if permitted):
   ```bash
   uv tool install get-paper
   ```
2. Check configured credentials and browser preference in `~/.config/get-paper/config.toml`
   (`chmod 600` — outside Git and `~/.zshrc`):
   ```bash
   get-paper config init
   get-paper config show --json
   ```
   Instruct the user to configure `openalex.mailto` / `openalex.api_key`, `[ncbi]` (`api_key` for
   9–10 req/s PubMed & NCBI PMC full-text JATS XML), optional publisher keys (`[elsevier]`,
   `[wiley]`, `[springer]`), and `[browser]` (`mode`, `app`, `downloads_dir` — e.g.
   `get-paper config set browser.app "Microsoft Edge"` and
   `get-paper config set browser.mode agent`). Never pass `--reveal` to `get-paper config show` or
   write plaintext API keys into `literature.yml`.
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
   - **Biomedical / Bioinformatics / Clinical Default**: Always also probe PubMed with
     `--source pubmed` and enable `sources.pubmed.enabled: true` in `literature.yml` so OpenAlex +
     PubMed cross-source sync captures PubMed abstracts, PMIDs, and PMCIDs on the first pass.
     Consult [references/pubmed-query-syntax.md](./references/pubmed-query-syntax.md),
     [references/pubmed-query-recipes.md](./references/pubmed-query-recipes.md), and
     [references/pubmed-api-reference.md](./references/pubmed-api-reference.md):
     ```bash
     get-paper search '"metformin"[MeSH Terms] AND "randomized controlled trial"[pt]' --source pubmed --since 2020 --dry-run --json
     ```

### 2. Execute — Deterministic Sync, Add, Abstract Enrich, Queue, Full-Text & Graph
1. Synchronize OpenAlex (and PubMed when enabled), deduplicate, and export `bibtex/references.bib`,
   `outputs/changes.md`, and `runs/*.json`:
   ```bash
   get-paper sync --project-dir <dir> --json
   ```
   To ingest a specific list of DOIs, PMIDs, PMCIDs, OpenAlex W-IDs, or extract references from a
   saved article/WeChat HTML/Markdown/BibTeX file directly into the workspace (cross-source
   resolved via OpenAlex + PubMed + Crossref):
   ```bash
   get-paper add 10.1038/s41586-026-11362-1 --project-dir <dir> --requeue --json
   get-paper add --file <article-or-refs.html> --project-dir <dir> --requeue --json
   ```
2. **Mandatory Abstract & Identifier Enrichment** (do NOT skip when `missing_abstracts > 0` or
   after `graph` expansion!): OpenAlex frequently omits abstracts for Nature, Springer, and
   Elsevier papers, which causes high-value papers to be demoted into `check_entitlement`. Backfill
   missing abstracts and normalize/discover PMID/PMCID identifiers via official compliant APIs
   (PubMed batch `efetch`, PubMed DOI lookup, bioRxiv/medRxiv, Crossref, Europe PMC, Semantic
   Scholar) and automatically re-rank the queue:
   ```bash
   get-paper enrich --project-dir <dir> --fill-ids --requeue --json
   ```
3. Generate or inspect the tiered reading queue (`must_read` / `skim` / `check_entitlement` / `skip`):
   ```bash
   get-paper queue --project-dir <dir> --top 30 --json
   ```
4. Retrieve compliant full text for top queued papers. `get-paper fetch` automatically executes
   channels in priority order: **local PDFs** (`pdfs/` + `browser.downloads_dir`, zero-rename
   page-1 header & DOI matching) → official **NCBI PMC E-utilities (`db=pmc` JATS XML)** (fast,
   reliable, covers both OA and NIHMS author manuscripts) → Europe PMC JATS XML → institutional
   Elsevier / Wiley TDM / Springer Nature APIs (requires `allow_full_text_mining: entitlement_required`
   in `literature.yml`) → OpenAlex OA URLs (following `<meta name="citation_pdf_url">` when present).
   Any downloaded PDF binary (from `openalex_oa` or `wiley_tdm`) is automatically archived in
   gitignored `pdfs/<citekey>.pdf` alongside extracted text in `data/fulltext/`; pass `--prefer-pdf`
   to try direct OA PDFs before XML-only channels:
   ```bash
   get-paper fetch --project-dir <dir> --tier must_read --prefer-pdf --json
   ```
5. **Resolve Remaining Entitlement / 403 Gaps & Archival PDFs Using the User's Configured Browser (e.g. Microsoft Edge)**:
   Inspect remaining gaps AND the deterministic `browser.dispatch` strategy (add `--missing-pdf`
   when you also want original `.pdf` files with figures for papers that currently only have JATS
   XML `.txt`):
   ```bash
   get-paper gaps list --project-dir <dir> --tier must_read --json
   get-paper gaps list --project-dir <dir> --tier all --missing-pdf --json
   ```
   - **Preprint Dedup Check First**: Before opening bioRxiv/arXiv preprints from `gaps list`, check
     `get-paper dedup list --project-dir <dir> --json` — the published journal version may already
     be fetched via `ncbi_pmc` or publisher TDM.
   - **Honor the User's Configured Browser (`browser.resolved_app`, e.g., `Microsoft Edge`) — Zero-Click First**:
     Follow [references/browser-entitlement-guide.md](./references/browser-entitlement-guide.md)
     strictly:
     - **NEVER silently substitute an isolated cookie-less host webview when `browser.app` is set
       to a desktop browser like `Microsoft Edge` or `Google Chrome`** — isolated webviews lack
       institutional CARSI/Shibboleth/EZProxy cookies and trigger Cloudflare Turnstile on OUP /
       bioRxiv!
     - **Primary Automatic Path on macOS (`browser.dispatch.strategy == "native_browser_fetch"`)**:
       Run `get-paper gaps fetch` directly — it opens one temporary tab at a time inside the user's
       running **Microsoft Edge** (or Chrome/Brave/Arc), reuses existing institutional access,
       verifies `%PDF-` magic bytes, closes only its temporary tab, and auto-ingests extracted text
       into SQLite with **zero manual clicking** (immune to `opencli` extension conflicts!). Add
       `--missing-pdf` to also archive full-figure `.pdf` files for XML-fetched papers while
       preserving their clean JATS XML `.txt`:
       ```bash
       get-paper gaps fetch --project-dir <dir> --browser "Microsoft Edge" --limit 5 --json
       get-paper gaps fetch --project-dir <dir> --browser "Microsoft Edge" --missing-pdf --tier all --limit 5 --json
       ```
     - **Verification Walls Are Cleared In-Place, Not Abandoned**: when a publisher shows
       Cloudflare / hCaptcha, `gaps fetch` keeps that tab alive, waits out the JavaScript challenge,
       optionally clicks the embedded verification widget, and saves the PDF as soon as the wall
       clears (tunable with `--assist-wait <seconds>`, default 45; `--no-click` to only wait).
       Whatever still fails is persisted automatically, so retry it in one call:
       ```bash
       get-paper gaps verify --project-dir <dir> --json          # inspect pending blocks
       get-paper gaps resume --project-dir <dir> --limit 5 --json # auto-clear + ingest
       ```
     - **Interactive Fallback ONLY when a paper still shows `login_required`** (institutional SSO
       needs one real sign-in) or remains `needs_human` after `--assist-wait`: open those specific
       remaining DOIs in Edge:
       ```bash
       get-paper gaps open --project-dir <dir> --browser "Microsoft Edge" --limit 5 --json
       ```
     - **Campus IP / Proxy Diagnostic**: If Elsevier (`403 AUTHENTICATION_ERROR`), Wiley non-OA
       (`403`), and `gaps fetch` (`login_required`) all deny automatic institutional access, inform
       the user their outbound IP is off-campus or proxied (suggest proxy bypass/direct rules for
       publisher domains on campus, or CARSI login in Edge).
   - Once any manually downloaded PDFs land in `~/Downloads` (or `<project-dir>/pdfs/`), auto-ingest
     them with **zero manual renaming** (matches filename stem or page-1 DOI/title):
     ```bash
     get-paper fetch --project-dir <dir> --source local_pdf --pdfs-dir ~/Downloads --tier all --json
     ```
     *(Pass `--recursive` when scanning nested trees such as `~/Zotero/storage`.)*
6. Expand a bounded seed-based local citation graph (optional, recommended after confirming seeds):
   ```bash
   get-paper graph --project-dir <dir> --seed <doi-or-citekey> --depth 2 --max-nodes 500 --json
   ```
   After `graph`, **always** run `get-paper enrich --project-dir <dir> --requeue --json` (because
   OpenAlex graph neighbors frequently lack abstracts!) so foundational papers receive both full
   abstracts and graph in-degree bonuses in the reading queue.
7. For recurring monitoring cycles:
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
| Manage user credentials & browser | `get-paper config init` / `get-paper config show --json` / `get-paper config path` |
| Initialize workspace | `get-paper init <dir> --project <name> --question "<q>" --query "<q>" --json` |
| Probe OpenAlex / PubMed query | `get-paper search "<query>" --since 2020 --dry-run --json` / `--source pubmed` |
| Lookup & verify PMIDs | `get-paper lookup <pmid> --format bibtex` / `get-paper lookup <pmid> --json` |
| Add explicit DOIs/PMIDs/file | `get-paper add <doi-or-pmid> --project-dir <dir> --requeue --json` / `get-paper add --file <path> --project-dir <dir> --json` |
| Sync & deduplicate | `get-paper sync --project-dir <dir> --json` |
| Backfill missing abstracts & IDs | `get-paper enrich --project-dir <dir> --fill-ids --requeue --json` |
| Generate reading queue | `get-paper queue --project-dir <dir> --top 30 --json` |
| Fetch compliant full texts | `get-paper fetch --project-dir <dir> --tier must_read --prefer-pdf --json` |
| List/auto-fetch/open gaps | `get-paper gaps list --project-dir <dir> --missing-pdf --json` / `get-paper gaps fetch --project-dir <dir> --browser "Microsoft Edge" --missing-pdf --limit 5 --json` / `get-paper gaps open --project-dir <dir> --browser "Microsoft Edge" --limit 5` |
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
