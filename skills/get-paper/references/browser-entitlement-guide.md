# Two-Layer Decoupled Browser Entitlement Guide

Use this reference when `get-paper fetch` finishes its compliant API pass (OpenAlex OA, Europe PMC,
Elsevier ScienceDirect, Wiley TDM, Springer Nature) and a small set of high-priority `must_read`
papers remains in `outputs/entitlement_gaps.md` (typically publishers without personal TDM REST
APIs such as Oxford Academic, AAAS, ACS, or non-OA Nature journals where the user holds legitimate
institutional browser access).

## Architecture: Two-Layer Decoupling

- **Layer 1 — Deterministic CLI (`get-paper`)**: Owns metadata sync, ranking, compliant API full-text
  retrieval, SQLite persistence, and **content-aware local PDF ingestion** (`LocalPDFIndex` matches
  arbitrary downloaded PDF filenames automatically via first-2-page DOI or title — no manual
  renaming required).
- **Layer 2 — Selectable Browser Channel (Human-in-the-Loop)**: Used **strictly** for the small
  remainder of `must_read` entitlement gaps (typically 3–10 papers), respecting the user's chosen
  browser and institutional license terms.

## Step 1: Inspect Gaps & User Browser Preference

```bash
get-paper gaps list --project-dir <dir> --tier must_read --json
```

Read `browser.mode`, `browser.app`, and `browser.downloads_dir` from the JSON output. If the user
has not yet configured a preferred channel, ask which browser channel they want to use and let them
save it once via:

```bash
get-paper config set browser.mode agent          # agent | opencli | system | zotero
get-paper config set browser.app "Google Chrome" # or Arc, Safari, Firefox, Microsoft Edge, Brave Browser
get-paper config set browser.downloads_dir "~/Downloads"
```

## Step 2: Selectable Browser Channels

| `browser.mode` | When to Choose | Workflow |
| :--- | :--- | :--- |
| **`agent`** *(default)* | On campus network / VPN where institutional IP auto-authenticates, or when visible browser hand-off is preferred | Invoke the host's built-in visible **Browser Subagent** sequentially for at most 5–8 gap DOIs from `gaps list`. Click the publisher's legitimate PDF download link. **Immediately pause and hand off to the user** if institutional SSO (CARSI / Shibboleth / EZProxy) or any anti-bot / CAPTCHA check appears. |
| **`opencli`** | Off-campus when the user already has active CARSI / EZProxy cookies in their daily Chrome browser | Use `opencli-browser` sequentially (one tab at a time, low frequency) for the few gap DOIs to download legitimately entitled PDFs into `downloads_dir`, pausing for user completion on any login or anti-bot screen. |
| **`system`** | User prefers clicking download in their own chosen browser (Chrome, Arc, Safari, Firefox, Edge, Brave) | Run `get-paper gaps open --project-dir <dir> --browser "<app>" --limit 5` to open the gap DOIs in the chosen desktop browser. The user clicks Download PDF into `~/Downloads` or `pdfs/`. |
| **`zotero`** | User manages PDFs via Zotero institutional proxy / Zotero Connector | Import `bibtex/references.bib` into Zotero (or save via Zotero Connector), then ingest recursively from `~/Zotero/storage`. |

## Step 3: Zero-Rename Local PDF Ingestion (Back to Layer 1)

Once the user (or browser channel) has saved the legitimately entitled PDFs into `~/Downloads`,
`<project-dir>/pdfs/`, or `~/Zotero/storage`, ingest them directly — **no file renaming needed**:

```bash
# Scan ~/Downloads (auto-matches publisher filenames like s41592-024-02525-x.pdf or page-1 DOI/title)
get-paper fetch --project-dir <dir> --source local_pdf --pdfs-dir ~/Downloads --tier all --json

# Or scan Zotero storage recursively
get-paper fetch --project-dir <dir> --source local_pdf --pdfs-dir ~/Zotero/storage --recursive --tier all --json
```

`get-paper` extracts text locally (`pypdf` / `pdftotext`), writes it strictly into gitignored
`data/fulltext/`, records `access_type = "local_user_pdf"` and the exact match method in SQLite,
and unlocks `--include-full-text` for `get-paper extract prepare`.

## Mandatory Compliance & Anti-Blocking Guardrails

1. **Never bulk-crawl publisher web portals**: Cap browser-assisted retrieval strictly to curated
   `must_read` gaps (sequential, low frequency, max 5–10 papers per batch) to comply with university
   library license agreements and prevent campus IP blocks.
2. **Never bypass paywalls, login gates, or CAPTCHAs / anti-bot challenges**: If Cloudflare
   Turnstile, reCAPTCHA, or institutional SSO appears, stop automated interaction and ask the user
   to complete it directly in the visible browser.
3. **Keep copyrighted PDFs & full texts out of Git**: `pdfs/` and `data/fulltext/` are `.gitignored`
   by default; never commit or redistribute raw publisher full texts.
