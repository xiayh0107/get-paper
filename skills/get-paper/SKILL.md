---
name: get-paper
description: >-
  Manage reproducible, auditable academic literature reviews as code using the `get-paper` CLI
  backed by OpenAlex, SQLite, and Git. Use when the user asks to search academic literature,
  build or maintain a literature review repository, prioritize a reading queue, extract a
  structured review matrix and claims with provenance, expand a local citation graph, verify
  citations in a draft, or run weekly literature monitoring.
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
2. Recommend setting `OPENALEX_MAILTO="you@institution.edu"` (or `sources.openalex.mailto` in
   `literature.yml`) so OpenAlex routes requests to the faster Polite Pool.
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
3. Expand a bounded seed-based local citation graph (optional, recommended after confirming seeds):
   ```bash
   get-paper graph --project-dir <dir> --seed <doi-or-citekey> --depth 2 --max-nodes 500 --json
   ```
   After `graph`, re-run `get-paper queue --project-dir <dir> --json` so high in-degree foundational
   papers receive a graph bonus in the reading queue.
4. For recurring monitoring cycles:
   ```bash
   get-paper watch --project-dir <dir> --weekly --json
   ```

### 3. Interpret — Schema-Gated Structured Extraction & Verified Synthesis
1. Export a bounded batch of papers together with the exact dynamic JSON Schema:
   ```bash
   get-paper extract prepare --project-dir <dir> --tier must_read --batch-size 10 --json
   ```
2. For each paper in the batch, read its `abstract` (and `oa_url` **only** if `entitlement.can_mine_text`
   is `true` and you actually inspect it). Produce a JSON array strictly matching `json_schema`.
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
| Initialize workspace | `get-paper init <dir> --project <name> --question "<q>" --query "<q>" --json` |
| Probe OpenAlex query | `get-paper search "<query>" --since 2020 --dry-run --json` |
| Sync & deduplicate | `get-paper sync --project-dir <dir> --json` |
| Generate reading queue | `get-paper queue --project-dir <dir> --top 30 --json` |
| Prepare extraction batch | `get-paper extract prepare --project-dir <dir> --tier must_read --batch-size 10 --json` |
| Validate & save extractions | `get-paper extract apply --project-dir <dir> --input <file> --model <id> --json` |
| Import human CSV edits | `get-paper extract import-csv --project-dir <dir> --json` |
| Extraction coverage | `get-paper extract status --project-dir <dir> --json` |
| Expand citation graph | `get-paper graph --project-dir <dir> --seed <ref> --depth 2 --max-nodes 500 --json` |
| Verify draft citations | `get-paper review verify <file.md> --project-dir <dir> --json` |
| Inspect/resolve duplicates | `get-paper dedup list --project-dir <dir> --json` / `dedup merge <id>` / `dedup distinct <id>` |
| Full transparency audit | `get-paper audit --project-dir <dir> --json` |
| Weekly incremental digest | `get-paper watch --project-dir <dir> --weekly --json` |
