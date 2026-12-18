# Two-Layer Decoupled Browser Entitlement Guide (Configured-Browser-First)

Use this reference **only after** Layer 1 (`get-paper enrich` + `get-paper fetch`) has finished its
compliant API pass (`local_pdf` → official **NCBI PMC E-utilities `db=pmc`** → Europe PMC →
Elsevier ScienceDirect / Wiley TDM / Springer Nature → OpenAlex OA) and a small set of
high-priority `must_read` papers remains in `outputs/entitlement_gaps.md` (typically non-OA Nature
journals without TDM metric, publisher-restricted Oxford Academic / PNAS / ACS articles, or
Cloudflare-gated bioRxiv preprints).

## Architecture: Two-Layer Decoupling

- **Layer 1 — Deterministic CLI (`get-paper`)**: Owns metadata sync, abstract backfill (`enrich`),
  ranking, compliant API full-text retrieval, SQLite persistence, and **content-aware local PDF
  ingestion** (`LocalPDFIndex` matches arbitrary downloaded PDF filenames automatically via
  publisher DOI suffix stem or page-1 header DOI/title with conflicting-DOI protection — zero manual
  renaming required).
- **Layer 2 — Configured User Browser (Edge / Chrome / Arc / Safari / Zotero)**: Used **strictly**
  for the small remainder of curated `must_read` entitlement gaps (typically 2–6 papers), preserving
  the user's existing institutional CARSI / Shibboleth / EZProxy cookies and trusted browser profile.

## Step 0: Preprint Deduplication Check Before Opening Tabs

Before opening a bioRxiv / medRxiv / arXiv preprint listed in `gaps list`, check:

```bash
get-paper dedup list --project-dir <dir> --json
```

Often the published peer-reviewed journal version (e.g., *Advanced Science*, *Bioinformatics*,
*Nature Methods*) is **already fetched** via `ncbi_pmc` or publisher TDM, so you can skip
downloading the preprint manually.

## Step 1: Inspect Gaps & Deterministic Browser Dispatch

```bash
get-paper gaps list --project-dir <dir> --tier must_read --json
```

Read `browser.mode`, `browser.resolved_app`, `browser.downloads_dir`, `browser.opencli_available`,
and `browser.dispatch` from the JSON output.

If the user has not yet saved a preferred browser, configure it once (never hardcode it in project
YAML):

```bash
get-paper config set browser.mode agent             # agent | cdp | opencli | system | zotero
get-paper config set browser.app "Microsoft Edge"   # or Google Chrome, Arc, Safari, Firefox, Brave Browser
get-paper config set browser.downloads_dir "~/Downloads"
# Optional cross-platform CDP endpoint (macOS / Linux / Windows) for in-page same-origin fetch():
get-paper config set browser.cdp_url "http://127.0.0.1:9222"
# Optional opencli profile ID (from `opencli profile list`) when multiple profiles are connected:
get-paper config set browser.opencli_profile "<profile-id>"
# Optional institution-neutral library portal / SSO / EZproxy auto-inference:
get-paper config infer-institution "https://ezproxy.example.edu/login" --save
```

## Step 2: Automatic Configured-Browser-First Dispatch Rules

### Critical Rule: NEVER Override an Explicitly Configured Desktop Browser with an Isolated Webview

When `browser.resolved_app` is set (for example, **`Microsoft Edge`** or **`Google Chrome`**):
- **Do NOT silently launch a fresh, isolated host `browser` subagent webview!** Isolated webviews
  lack the user's institutional CARSI / library proxy cookies (so Nature/ScienceDirect/Wiley show
  paywalls) and frequently trigger Cloudflare Turnstile on Oxford Academic and bioRxiv.
- **Always target the user's configured browser (`browser.resolved_app`, e.g., Microsoft Edge)**
  using the automatic cascade below:

### Dispatch Cascade

| `browser.dispatch.strategy` | Exact Execution Sequence |
| :--- | :--- |
| **`native_browser_fetch`** *(automatic default on macOS when `browser.mode=agent` AND `browser.app` is Microsoft Edge / Chrome / Brave / Arc / Chromium)* | Run `browser.fetch_command` directly — **zero manual clicking and immune to `opencli` extension conflicts**:<br>`get-paper gaps fetch --project-dir <dir> --browser "Microsoft Edge" --limit 5 --json`<br>*(Pass `--missing-pdf` when you also want archival `.pdf` files with original figures for papers previously fetched via XML-only APIs such as `ncbi_pmc` or `springer_openaccess` — existing clean JATS XML text in `data/fulltext/` is preserved alongside `pdfs/<citekey>.pdf`!)*<br>For each paper sequentially (polite delay between tabs), `get-paper` resolves the official publisher PDF URL (Nature `.pdf`, AAAS Science `/doi/pdf/`, Cell Press / Elsevier Crossref PII, Oxford `article-pdf`, bioRxiv `.full.pdf`, Springer/Wiley/ACS/PNAS/arXiv, PMC PDF fallback — automatically rewriting via `institution.proxy_url_template` when configured), opens one temporary tab in the user's running **Microsoft Edge** (reusing institutional access & cookies), saves raw `%PDF-` bytes natively via Chromium AppleScript, verifies `%PDF-` magic bytes, closes only its temporary tab (restoring the user's active tab), and ingests into SQLite. Institutional SSO domains configured under `institution.sso_domains` are detected automatically alongside built-in CARSI/Shibboleth markers. |
| **`cdp_browser_fetch`** *(cross-platform on macOS, Linux, and Windows when `browser.mode=cdp`, `--cdp-url` is passed, or `browser.cdp_url` is set on non-macOS)* | Launch Chrome/Edge/Brave with `--remote-debugging-port=9222` (using your signed-in institutional profile), then run:<br>`get-paper gaps fetch --project-dir <dir> --cdp-url http://127.0.0.1:9222 --limit 5 --json`<br>Pure-Python CDP connects to one temporary tab, waits for passive JS checks (e.g. ScienceDirect signed S3 / Cloudflare), runs in-page same-origin `fetch(..., {credentials: 'include'})` without ever reading or exporting cookies, streams verified `%PDF-` chunks atomically to disk, and closes only its temporary tab. |
| **`opencli_in_configured_browser`** *(Linux/Windows with `opencli`, or when `browser.mode=opencli`)* | 1. Run `opencli doctor` (and `opencli profile list` if multiple profiles are connected; save the profile ID via `get-paper config set browser.opencli_profile <id>`).<br>2. Drive **one paper at a time** via `opencli [--profile <id>] browser get-paper open "<url>"` + `state` + `click <N>` + `wait download` + `close`.<br>3. If `opencli` returns `attach_failed` (caused by another extension injecting `chrome-extension://`), fall back to `get-paper gaps fetch` (`--cdp-url` or macOS native) or `get-paper gaps open` in the **same configured browser** — never switch to an isolated cookie-less webview! |
| **`system_browser_open`** *(fallback when `gaps fetch` reports `login_required` / `bot_check_blocked`, or for Safari/Firefox/`browser.mode=system`)* | Run `browser.open_command` from `gaps list --json` (capped at ≤5 tabs):<br>`get-paper gaps open --project-dir <dir> --browser "Microsoft Edge" --paper <ck1> --paper <ck2>`<br>Launches the exact DOI tabs in **Microsoft Edge** so the user can complete CARSI login or click Download PDF into `~/Downloads`, then immediately proceed to Step 3. |
| **`host_browser_agent`** *(only when `browser.app` is unset/empty, or user explicitly asks for the IDE browser pane)* | Invoke the host's built-in visible Browser Subagent sequentially (≤5 papers). Immediately pause for user hand-off if institutional SSO or Cloudflare/CAPTCHA appears. |
| **`zotero_storage`** *(when `browser.mode=zotero`)* | User saves PDFs via Zotero Connector / institutional proxy; ingest recursively from `~/Zotero/storage` in Step 3. |

## Step 3: Zero-Rename Local PDF Ingestion (Back to Layer 1)

Once the legitimately entitled PDFs are saved into `~/Downloads`, `<project-dir>/pdfs/`, or
`~/Zotero/storage`, ingest them directly — **no manual file renaming needed**:

```bash
# Auto-matches publisher filenames (e.g. s41596-024-01020-z.pdf) or page-1 DOI/title in ~/Downloads
get-paper fetch --project-dir <dir> --source local_pdf --pdfs-dir ~/Downloads --tier all --json

# Or scan Zotero storage recursively
get-paper fetch --project-dir <dir> --source local_pdf --pdfs-dir ~/Zotero/storage --recursive --tier all --json
```

`LocalPDFIndex` matches strictly against:
1. Filename stems (citekey, normalized DOI, publisher DOI suffix like `s41596-024-01020-z`, PMID, OpenAlex ID)
2. Exact normalized DOI on pages 1–2 (`pdf_first_page_doi`)
3. Page-1 header title (first ≤900 chars only, guarded against conflicting page-1 DOIs so cited papers in the body text never cause false matches)

Extracted text is stored strictly in gitignored `data/fulltext/`, audited in SQLite with
`access_type = "local_user_pdf"`, and immediately available to `get-paper extract prepare --include-full-text`
and `get-paper review claim`.

## Step 4: Campus Network & Proxy Diagnostics

When multiple paywalled channels fail simultaneously in the same session, diagnose and inform the
user directly:

| Observed Signal | Root Cause | Actionable Fix for User |
| :--- | :--- | :--- |
| Elsevier `403 AUTHENTICATION_ERROR` + Wiley non-OA `403` + Nature *"Access through your institution"* | Current outbound IP is off-campus or routed through a VPN/proxy instead of university direct IP | On campus: add `nature.com`, `api.elsevier.com`, `api.wiley.com`, `academic.oup.com` to proxy bypass/direct rules (or set `elsevier.insttoken`). Off campus: authenticate via university CARSI / Shibboleth / library proxy inside **Microsoft Edge**. |
| `opencli browser` returns `attach_failed: Cannot access a chrome-extension:// URL of different extension` | Another Chromium/Edge extension (e.g., 1Password, tab suspender) blocks `chrome.debugger` attachment | Automatically fall back to `get-paper gaps open --browser "Microsoft Edge"` for immediate download; optionally disable the interfering extension or update `opencli` to restore hands-free clicks. |
| Cloudflare Turnstile (`正在进行安全验证` / `Just a moment...`) on OUP or bioRxiv | Automated or fresh browser profile flagged by bot protection | `gaps fetch` already reuses your normal **Microsoft Edge** session and auto-clears these walls in-place (most pass with no input). If one persists, raise `--assist-wait`, then run `get-paper gaps resume`; only unresolved cases need a manual click in the browser. |

## Mandatory Compliance & Anti-Blocking Guardrails

1. **Never bulk-crawl publisher web portals**: Cap browser-assisted retrieval strictly to curated
   `must_read` gaps (sequential, low frequency, max 5–10 papers per batch) to comply with university
   library license agreements and prevent campus IP blocks.
2. **Never bypass paywalls, paid login gates, or image-based CAPTCHAs**: Subscription and
   credential barriers must be satisfied by the user's own institutional entitlement — this tool
   never supplies credentials or circumvents a paywall. Verification walls (Cloudflare Turnstile /
   hCaptcha) are handled by *reusing the user's already-trusted browser session*: the tool waits for
   the challenge to clear and may click the verification widget in that same tab. It never solves
   image/audio CAPTCHA puzzles, never spoofs fingerprints, and never rotates IPs. If a wall persists
   after `--assist-wait`, the paper is queued and the tab is left open for the human.
3. **Keep copyrighted PDFs & full texts out of Git**: `pdfs/` and `data/fulltext/` are `.gitignored`
   by default; never commit or redistribute raw publisher full texts.
