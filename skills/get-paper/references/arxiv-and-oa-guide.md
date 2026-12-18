# arXiv, Semantic Scholar & Legal Multi-Source OA Guide

Use this reference for **Mode A (Quick Grab)**, **Mode C (arXiv / S2 Search)**, **Mode E (Topic Monitoring)**, and understanding the legal Open Access PDF/full-text acquisition cascade.

## 1. Zero-Workspace One-Shot Retrieval (`get-paper grab`)

Use `get-paper grab` whenever the user wants paper PDFs, `meta.json`, and `references.bib` immediately without creating a `literature.yml` review workspace. `grab` verifies `%PDF-` magic bytes and archives original binaries directly (**strictly zero downstream PDF parsing**).

### Recipes

```bash
# Download by arXiv ID, DOI, PMID, PMCID, or OpenAlex ID (single or batch)
get-paper grab 1706.03762 --out ./papers --json
get-paper grab 10.1038/s41586-021-03819-2 arXiv:2301.07041 37292480 --out ./papers --json

# Download arXiv PDF + LaTeX source archive (<citekey>_src.tar.gz)
get-paper grab 1706.03762 --include-latex --out ./papers --json

# Download verified OA PDF + publicly accessible supplementary materials (suppl/<citekey>/)
get-paper grab 10.1038/s41586-021-03819-2 --include-si --out ./papers --json

# Resolve & download by exact/near-exact paper title (similarity >= 0.85 guard)
get-paper grab --title "Attention Is All You Need" --out ./papers --json

# Search & download top N recent arXiv papers by keywords / category / author
get-paper grab --query "quantum machine learning" --source arxiv --category quant-ph --sort submitted --limit 10 --out ./papers --json
get-paper grab --source arxiv --category cs.AI --since-days 7 --sort submitted --limit 10 --out ./papers --json

# Search & download via OpenAlex, PubMed, or Semantic Scholar
get-paper grab --query "single cell foundation model" --source openalex --since 2024 --limit 10 --out ./papers --json
get-paper grab --query "graph neural network drug discovery" --source s2 --since 2023 --limit 10 --out ./papers --json

# Batch extract DOIs / arXiv IDs / PMIDs from a Markdown, BibTeX, or HTML file
get-paper grab --file reading_list.md --out ./papers --json

# Export verified meta.json + references.bib only (skip PDF binaries)
get-paper grab 1706.03762 --no-pdf --out ./papers --json
```

### Output Layout (`--out <dir>`)

- `<citekey>.pdf` — verified `%PDF-` binary (cached idempotently; skipped on re-run unless `--force`)
- `<citekey>_src.tar.gz` — arXiv LaTeX source archive (only with `--include-latex`)
- `suppl/<citekey>/` — verified public supplementary materials (`.pdf`/`.docx`/`.xlsx`/`.zip`/etc., created only with `--include-si` when public SI files exist; external code repos like GitHub/Zenodo are recorded separately in `external_links`)
- `meta.json` — redacted, atomically written manifest (citekey, authors, abstract, all resolved IDs, OA source, SHA-256, local filenames, `supplements`)
- `references.bib` — deterministic BibTeX (with `doi`, `eprint`, `archivePrefix = {arXiv}`, `pmid`, `pmcid`)

If a paper is paywalled and has no legal OA copy (`status: "metadata_only"` or `"blocked"`), `grab` still writes its verified metadata and BibTeX. Escalate to a full workspace (`get-paper init` + `add` + institutional TDM / configured browser `gaps fetch`) when campus access is needed.

---

## 2. Legal Multi-Source OA Acquisition Cascade

`get-paper` is **strictly compliant** (never uses Sci-Hub or unauthorized shadow mirrors).

### In `get-paper grab` (PDF-only, zero PDF parsing)
1. **Local cache** (`<out>/<citekey>.pdf` verified `%PDF-`)
2. **arXiv direct PDF** (`https://arxiv.org/pdf/<id>.pdf` — fast, zero bot checks)
3. **Unpaywall v2** (open repositories — PMC, arXiv, Zenodo, HAL, institutional repos — ranked ahead of publisher landing pages; uses `unpaywall.email` or `openalex.mailto`)
4. **NCBI PMC OA / Europe PMC PDF render** (when `pmcid` is known or discovered)
5. **Semantic Scholar** (`openAccessPdf.url`, also discovers linked `arxiv_id` / `pmcid`)
6. **bioRxiv / medRxiv** (latest versioned `.full.pdf` via official `api.biorxiv.org`; also inspects `published` DOI to auto-upgrade to the peer-reviewed OA version when preprints are Cloudflare-gated)
7. **Nature Portfolio direct OA PDF** (`nature.com/articles/<id>.pdf` with browser-compatible UA + article Referer; triages HTTP 404 as subscription-only non-OA vs HTTP 403 as anti-bot)
8. **OpenAlex / record `oa_url`** (follows `<meta name="citation_pdf_url">` when landing page is HTML)

### Public Supplementary Materials (`--include-si`, zero login)
1. **Springer Nature / Nature Portfolio ESM** (`media.springernature.com`, `static-content.nature.com` links extracted from public article HTML)
2. **Elsevier Open Asset CDN** (`ars.els-cdn.com/content/image/1-s2.0-<PII>-mmc<N>.<ext>` probed via lightweight `HEAD` across `.pdf`/`.docx`/`.xlsx`/`.zip`)
3. **Europe PMC Supplementary Files REST Archive** (`ebi.ac.uk/europepmc/webservices/rest/<PMCID>/supplementaryFiles`, unpacked with zip-slip protection & magic-byte validation)

### In `get-paper fetch` (Workspace full-text & archival PDFs)
1. **Local user PDFs** (`pdfs/` + `browser.downloads_dir`, zero-rename matching)
2. **arXiv** (official arXiv HTML5 when `--prefer-pdf` is not set, or direct arXiv PDF when `--prefer-pdf` is set / HTML unavailable)
3. **NCBI PMC E-utilities (`db=pmc` JATS XML)** → **Europe PMC JATS XML**
4. **Institutional TDM APIs** (`elsevier`, `wiley`, `springer` — requires `allow_full_text_mining: entitlement_required` for non-OA)
5. **Unpaywall** → **Semantic Scholar OA** → **bioRxiv/medRxiv** → **OpenAlex OA**
6. **Layer-2 Configured Browser** (`get-paper gaps fetch` — only for remaining paywalled `must_read` items)

---

## 3. arXiv Search Syntax & Common Categories

`get-paper search "<query>" --source arxiv` accepts either natural keywords/phrases (automatically mapped to `all:`) or native arXiv field prefixes (`ti:`, `au:`, `abs:`, `cat:`, `all:`, Boolean `AND`, `OR`, `ANDNOT`):

```bash
# Dry-run hit count first
get-paper search "protein language model" --source arxiv --category q-bio.BM --since-days 30 --dry-run --json

# Recent papers in multiple categories, newest first
get-paper search "agentic workflow" --source arxiv --category cs.AI --category cs.SE --sort submitted --limit 15 --json

# Filter by author
get-paper search "" --source arxiv --author "Vaswani" --sort submitted --limit 10 --json
```

| Domain | Common arXiv Categories |
| :--- | :--- |
| AI / ML / NLP / CV | `cs.AI`, `cs.LG`, `cs.CL`, `cs.CV`, `stat.ML` |
| Software / Systems | `cs.SE`, `cs.DC`, `cs.CR`, `cs.DB` |
| Quantitative Biology | `q-bio.GN` (Genomics), `q-bio.BM` (Biomolecules), `q-bio.QM` (Quantitative Methods), `q-bio.CB` |
| Quantum / Physics | `quant-ph`, `cond-mat`, `hep-th`, `astro-ph` |
| Math / Statistics | `math.OC`, `math.ST`, `stat.ME`, `stat.AP` |

> **Polite Rate Limit**: arXiv's official Terms of Use require ~1 request per 3 seconds (`0.34 req/s`). `get-paper` enforces this automatically and caches responses under `data/cache/` (or `~/.cache/get-paper/arxiv`).

---

## 4. Semantic Scholar Search & Optional API Key

```bash
get-paper search "single-cell foundation model" --source s2 --since 2023 --oa-only --limit 10 --json
```

- Works out of the box without an API key (`1.0 req/s` polite default; degrades gracefully on HTTP 429).
- Optional free API key raises throughput to `5.0 req/s`:
  ```bash
  get-paper config set s2.api_key
  ```

---

## 5. Continuous arXiv + Multi-Source Topic Monitoring (`watch`)

Enable `sources.arxiv` (and/or `sources.openalex`, `sources.pubmed`, `sources.semantic_scholar`) in `literature.yml`:

```yaml
sources:
  openalex:
    enabled: true
    query: '"single-cell foundation model" OR "spatial transcriptomics LLM"'
    since: 2024
  arxiv:
    enabled: true
    query: '"single-cell" OR "spatial transcriptomics"'
    categories:
      - q-bio.GN
      - q-bio.QM
      - cs.LG
    since_days: 14
    sort: submitted
```

Then run incremental monitoring on demand or via scheduled automation:

```bash
get-paper watch --project-dir <dir> --weekly --since-days 7 --json
```

Outputs `outputs/weekly_digest.md`, `outputs/changes.md`, updated `bibtex/references.bib`, and a per-run audit JSON under `runs/`.
