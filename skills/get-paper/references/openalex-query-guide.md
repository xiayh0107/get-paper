# OpenAlex Query & Filter Calibration Guide

Use this reference during **Stage 1 (Plan)** to craft focused, reproducible OpenAlex queries in `literature.yml`.

## 1. How OpenAlex `search` Works

`get-paper search "<query>"` and `sources.openalex.query` map directly to OpenAlex `/works?search=...`,
which searches across `title`, `abstract`, and indexed full-text tokens with stemming and stop-word removal.

- **Phrase matching**: Wrap multi-word concepts in double quotes inside single-quoted YAML strings:
  ```yaml
  query: '"LLM agent" "literature review"'
  ```
- **Boolean operators** (must be UPPERCASE): `AND`, `OR`, `NOT`:
  ```yaml
  query: '("LLM agent" OR "language model agent") AND "literature review"'
  ```
- **Avoid overly broad single keywords** like `AI agent` (often >100,000 hits). Pair domain + method terms
  and confirm hit volume with `--dry-run --json`.

## 2. Recommended Target Recall Band

| `total_remote_hits` | Recommended Action |
| :--- | :--- |
| `< 10` | Likely too narrow. Broaden synonyms with `OR` or relax `since` / `document_types`. |
| `20 – 500` | Ideal high-signal band for focused reviews (`sync.max_new_records_per_run: 200`–`500`). |
| `500 – 2,000` | Acceptable if `since` is tightened or `filters` adds domain/OA constraints. |
| `> 2,000` | Too broad for blind sync. Add mandatory domain phrases with `AND` before syncing. |

## 3. Supported `sources.openalex` Filters in `literature.yml`

```yaml
sources:
  openalex:
    enabled: true
    query: '("large language model" OR "LLM") AND "systematic review"'
    since: 2022
    until: 2026
    document_types:
      - article
      - review
    filters:
      is_oa: true               # Optional: restrict to Open Access works
      cited_by_count: ">5"      # Optional: minimum citation threshold
    mailto: "researcher@uni.edu"
    requests_per_second: 5.0
```

Common OpenAlex `document_types` values: `article`, `review`, `preprint`, `book-chapter`, `dataset`.

## 4. Polite Pool, API Key & Quota Hygiene

- Recommended: store your email and optional OpenAlex API key in the private XDG user config
  (`~/.config/get-paper/config.toml`, created with `chmod 600` via `get-paper config init`) so
  credentials stay outside Git repositories and `~/.zshrc`.
- Precedence: CLI `--mailto` > environment variables (`OPENALEX_MAILTO` / `OPENALEX_API_KEY`) >
  project `literature.yml` (`mailto` only; never store API keys in `literature.yml`) >
  `~/.config/get-paper/config.toml`.
- Keep `requests_per_second: 5.0` as a courteous default (Polite Pool allows up to 10 req/s).
- Repeated `search` calls hit the local policy-aware cache (`data/cache/`) for `sync.cache_ttl_seconds`
  unless `--no-cache` is passed.
