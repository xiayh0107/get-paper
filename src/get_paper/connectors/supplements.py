"""Legal public supplementary materials (SI) discovery and verified download.

Strictly compliant: only downloads publicly accessible, zero-login supplementary assets
from official scholarly infrastructure:
  1. Springer Nature / Nature Portfolio ESM (`media.springernature.com`, `static-content.nature.com`)
  2. Elsevier open asset CDN (`ars.els-cdn.com/content/image/1-s2.0-<PII>-mmc<N>.<ext>`)
  3. Europe PMC REST supplementaryFiles archive (`ebi.ac.uk/europepmc/webservices/rest/<PMCID>/supplementaryFiles`)

Validates every file by multi-format magic bytes (rejecting small HTML/interstitial pages),
protects against zip-slip path traversal when unpacking PMC archives, excludes external code
repositories from `suppl/` (reporting them separately as `external_links`), and commits files
atomically.
"""

from __future__ import annotations

import contextlib
import hashlib
import html
import os
import re
import secrets
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

import httpx

from get_paper import __version__
from get_paper.connectors.browser_fetch import format_elsevier_pii, lookup_crossref_pdf_hints
from get_paper.connectors.elsevier import ELSEVIER_DOI_PREFIXES
from get_paper.connectors.oa_cascade import (
    BROWSER_LIKE_USER_AGENT,
    download_stream_to_file,
)
from get_paper.connectors.openalex import normalize_doi, normalize_pmcid
from get_paper.connectors.springer import SPRINGER_DOI_PREFIXES
from get_paper.models import PaperRecord
from get_paper.redact import atomic_write_bytes, redact_url

EUROPE_PMC_REST_BASE = "https://www.ebi.ac.uk/europepmc/webservices/rest"
ELSEVIER_CDN_IMAGE_BASE = "https://ars.els-cdn.com/content/image"

DEFAULT_MAX_SI_FILE_BYTES = 100 * 1024 * 1024  # 100 MB per file
DEFAULT_MAX_SI_TOTAL_BYTES = 250 * 1024 * 1024  # 250 MB per paper
DEFAULT_MAX_SI_FILES = 20
DEFAULT_ELSEVIER_MMC_PROBES = 10

ELSEVIER_MMC_EXTENSIONS: tuple[str, ...] = (".pdf", ".docx", ".xlsx", ".zip")

EXTERNAL_REPO_HOSTS: tuple[str, ...] = (
    "github.com",
    "gitlab.com",
    "zenodo.org",
    "figshare.com",
    "datadryad.org",
    "dryad.org",
    "osf.io",
    "bioconductor.org",
    "codeocean.com",
    "data.mendeley.com",
)

_CONTENT_TYPE_TO_EXT: dict[str, str] = {
    "application/pdf": ".pdf",
    "application/zip": ".zip",
    "application/x-zip-compressed": ".zip",
    "application/gzip": ".gz",
    "application/x-gzip": ".gz",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/msword": ".doc",
    "application/vnd.ms-excel": ".xls",
    "text/csv": ".csv",
    "text/tab-separated-values": ".tsv",
    "text/plain": ".txt",
    "application/json": ".json",
    "application/xml": ".xml",
    "text/xml": ".xml",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
}

_TEXT_DATA_EXTENSIONS: frozenset[str] = frozenset(
    {".csv", ".tsv", ".txt", ".json", ".xml", ".fa", ".fasta", ".bed", ".gmt", ".yaml", ".yml"}
)

_SMALL_HTML_LIMIT = 65536


@dataclass(frozen=True)
class SupplementFile:
    """One verified supplementary material file archived on disk."""

    filename: str
    path: Path
    source: str
    url: str
    kind: str
    size_bytes: int
    sha256: str
    label: str = ""

    def to_manifest_dict(self, *, base_dir: Path | None = None) -> dict[str, Any]:
        rel_path = str(self.path)
        if base_dir is not None:
            try:
                rel_path = str(self.path.relative_to(base_dir))
            except ValueError:
                rel_path = str(self.path)
        return {
            "filename": self.filename,
            "path": rel_path,
            "source": self.source,
            "url": redact_url(self.url),
            "kind": self.kind,
            "bytes": self.size_bytes,
            "sha256": self.sha256,
            "label": self.label,
        }


@dataclass
class SupplementDownloadOutcome:
    """Aggregated outcome of attempting public supplementary material retrieval for one paper."""

    status: str = "not_found"  # downloaded | cached | partial | not_found | dry_run
    files: list[SupplementFile] = field(default_factory=list)
    external_links: list[str] = field(default_factory=list)
    tried_channels: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    note: str = ""


def is_external_repo_url(url: str) -> bool:
    """Return True when a URL points to an external code/data repository rather than publisher SI."""
    try:
        host = urlsplit(url).netloc.lower()
    except Exception:
        return False
    return any(host == dom or host.endswith(f".{dom}") for dom in EXTERNAL_REPO_HOSTS)


def detect_asset_kind(path: Path, *, content_type: str = "") -> str:
    """Identify a downloaded asset by magic bytes, distinguishing HTML interstitials cleanly."""
    try:
        sz = path.stat().st_size
    except OSError:
        return "empty"
    if sz == 0:
        return "empty"
    try:
        with path.open("rb") as fh:
            head = fh.read(512)
    except OSError:
        return "unknown"

    if head.startswith(b"%PDF-"):
        return "pdf"
    if head.startswith(b"PK\x03\x04"):
        return "office_zip"
    if head.startswith(b"\x1f\x8b"):
        return "gzip"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if len(head) >= 8 and head[4:8] == b"ftyp":
        return "mp4"
    if head.startswith(b"\xd0\xcf\x11\xe0"):
        return "office_legacy"

    ctype_low = (content_type or "").lower()
    head_stripped = head.lstrip()
    head_low = head_stripped.lower()
    if (
        "text/html" in ctype_low
        or "application/xhtml" in ctype_low
        or head_low.startswith(
            (
                b"<!doctype html",
                b"<html",
                b"<head",
                b"\xef\xbb\xbf<!doctype html",
                b"\xef\xbb\xbf<html",
            )
        )
        or (
            sz < _SMALL_HTML_LIMIT
            and head_low[:1] == b"<"
            and (b"<html" in head_low or b"<title" in head_low)
        )
    ):
        return "html_interstitial"

    ext = path.suffix.lower()
    if ext in _TEXT_DATA_EXTENSIONS:
        try:
            head.decode("utf-8")
            return "text_data"
        except UnicodeDecodeError:
            pass
    return "binary"


def is_valid_supplement_file(path: Path, *, content_type: str = "") -> tuple[bool, str]:
    """Validate that `path` is a real supplementary file (never empty or an HTML block page)."""
    kind = detect_asset_kind(path, content_type=content_type)
    if kind in ("empty", "html_interstitial", "unknown"):
        return False, kind
    return True, kind


def filename_from_content_disposition(header: str) -> str:
    """Extract filename from HTTP Content-Disposition (supporting RFC 5987 filename*)."""
    raw = (header or "").strip()
    if not raw:
        return ""
    m_utf8 = re.search(r"filename\*\s*=\s*UTF-8''([^;\r\n]+)", raw, flags=re.IGNORECASE)
    if m_utf8:
        try:
            return unquote(m_utf8.group(1).strip().strip('"'))
        except Exception:
            pass
    m_quoted = re.search(r'filename\s*=\s*"([^"]+)"', raw, flags=re.IGNORECASE)
    if m_quoted:
        return m_quoted.group(1).strip()
    m_bare = re.search(r"filename\s*=\s*([^;\r\n]+)", raw, flags=re.IGNORECASE)
    if m_bare:
        return m_bare.group(1).strip().strip('"')
    return ""


def sanitize_supplement_filename(
    raw_name: str,
    *,
    content_type: str = "",
    fallback_stem: str = "supplement",
) -> str:
    """Sanitize an untrusted supplement filename safely (basename only, no traversal)."""
    candidate = Path(raw_name.replace("\\", "/")).name
    candidate = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", candidate).strip().lstrip(".")
    candidate = re.sub(r"\s+", "_", candidate)
    if not candidate:
        candidate = fallback_stem
    if not Path(candidate).suffix:
        ctype_key = (content_type or "").split(";", 1)[0].strip().lower()
        inferred_ext = _CONTENT_TYPE_TO_EXT.get(ctype_key, "")
        if inferred_ext:
            candidate += inferred_ext
    if len(candidate) > 140:
        ext = Path(candidate).suffix
        stem = candidate[: 140 - len(ext)]
        candidate = f"{stem}{ext}"
    return candidate


def _unique_dest_path(dest_dir: Path, filename: str, used_names: set[str]) -> Path:
    cand = filename
    stem = Path(filename).stem
    ext = Path(filename).suffix
    idx = 2
    while cand.lower() in used_names:
        cand = f"{stem}-{idx}{ext}"
        idx += 1
    used_names.add(cand.lower())
    return dest_dir / cand


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Channel 1: Springer Nature / Nature Portfolio ESM
# ---------------------------------------------------------------------------


def extract_springer_nature_esm_links(
    html_text: str,
    *,
    base_url: str,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Extract public ESM supplement links `(url, label)` and external repo URLs from article HTML."""
    esm_links: list[tuple[str, str]] = []
    external_links: list[str] = []
    seen_esm: set[str] = set()
    seen_ext: set[str] = set()

    anchor_re = re.compile(
        r'<a\b[^>]*\bhref=["\']([^"\']+)["\'][^>]*>(.*?)</a>',
        flags=re.IGNORECASE | re.DOTALL,
    )
    for m in anchor_re.finditer(html_text or ""):
        raw_href = html.unescape(m.group(1).strip())
        if not raw_href or raw_href.startswith(("#", "javascript:", "mailto:")):
            continue
        abs_url = urljoin(base_url, raw_href)
        if not abs_url.startswith(("http://", "https://")):
            continue

        label = re.sub(r"<[^>]+>", " ", m.group(2))
        label = re.sub(r"\s+", " ", html.unescape(label)).strip()[:120]

        if is_external_repo_url(abs_url):
            if abs_url not in seen_ext:
                seen_ext.add(abs_url)
                external_links.append(abs_url)
            continue

        low = abs_url.lower()
        is_esm_host = "media.springernature.com" in low or "static-content.nature.com" in low
        is_esm_path = any(
            tok in low for tok in ("moesm", "/esm/", "/mediaobjects/", "supplementary")
        )
        # Skip low-res inline figure thumbnails (/lw685/, /m685/, /full/springer-static/image/)
        if is_esm_host and is_esm_path and "/image/" not in low and abs_url not in seen_esm:
            seen_esm.add(abs_url)
            esm_links.append((abs_url, label))

    return esm_links, external_links


def _discover_springer_nature_esm(
    doi: str,
    *,
    client: httpx.Client,
) -> tuple[list[tuple[str, str]], list[str], str]:
    """Fetch public Nature/Springer article HTML and return `(esm_links, external_links, landing_url)`."""
    if doi.startswith("10.1038/"):
        suffix = doi.split("/", 1)[1]
        landing_url = f"https://www.nature.com/articles/{suffix}"
    else:
        landing_url = f"https://link.springer.com/article/{doi}"
    try:
        resp = client.get(
            landing_url,
            headers={"User-Agent": BROWSER_LIKE_USER_AGENT, "Accept": "text/html,*/*;q=0.8"},
            timeout=20.0,
        )
    except httpx.HTTPError:
        return [], [], landing_url
    if resp.status_code != 200 or not resp.text:
        return [], [], landing_url
    esm, ext = extract_springer_nature_esm_links(resp.text, base_url=str(resp.url))
    return esm, ext, str(resp.url)


# ---------------------------------------------------------------------------
# Channel 2: Elsevier Open Asset CDN (ars.els-cdn.com)
# ---------------------------------------------------------------------------


def _resolve_elsevier_compact_pii(paper: PaperRecord) -> str | None:
    oa_url = (paper.oa_url or "").strip()
    if oa_url:
        m = re.search(
            r"(?:/pii/|/pdf/|/article/|pii=)([SB][0-9A-Za-z\-()]{14,22})",
            oa_url,
            flags=re.IGNORECASE,
        )
        if m:
            compact, _ = format_elsevier_pii(m.group(1))
            return compact
    doi = normalize_doi(paper.get_identifier("doi"))
    if doi:
        pii_raw, _ = lookup_crossref_pdf_hints(doi)
        if pii_raw:
            compact, _ = format_elsevier_pii(pii_raw)
            return compact
    return None


def _probe_elsevier_cdn_supplements(
    compact_pii: str,
    *,
    client: httpx.Client,
    max_probes: int = DEFAULT_ELSEVIER_MMC_PROBES,
) -> list[tuple[str, str]]:
    """Politely probe Elsevier's public `ars.els-cdn.com` asset CDN for `mmc1..N` files."""
    found: list[tuple[str, str]] = []
    headers = {"User-Agent": BROWSER_LIKE_USER_AGENT, "Accept": "*/*"}

    for idx in range(1, max(1, max_probes) + 1):
        hit_for_idx = False
        for ext in ELSEVIER_MMC_EXTENSIONS:
            url = f"{ELSEVIER_CDN_IMAGE_BASE}/1-s2.0-{compact_pii}-mmc{idx}{ext}"
            try:
                resp = client.head(url, headers=headers, timeout=12.0)
            except httpx.HTTPError:
                continue
            if resp.status_code in (405, 501):
                # Rare CDN config rejecting HEAD; fall back to tiny Range GET probe
                try:
                    resp = client.get(
                        url,
                        headers={**headers, "Range": "bytes=0-15"},
                        timeout=12.0,
                    )
                except httpx.HTTPError:
                    continue
            if resp.status_code in (200, 206):
                ctype = (resp.headers.get("content-type") or "").lower()
                if "text/html" in ctype or "application/xhtml" in ctype:
                    continue
                found.append((url, f"Elsevier Supplementary mmc{idx}"))
                hit_for_idx = True
                break
        if not hit_for_idx:
            # Stop immediately once mmc{idx} does not exist across all extensions
            break
    return found


# ---------------------------------------------------------------------------
# Channel 3: Europe PMC Supplementary Files REST Archive
# ---------------------------------------------------------------------------


def _unpack_pmc_zip_safely(
    zip_path: Path,
    dest_dir: Path,
    *,
    source_url: str,
    used_names: set[str],
    seen_hashes: set[str],
    max_files: int,
    max_total_bytes: int,
) -> tuple[list[SupplementFile], list[str]]:
    """Safely unpack a verified Europe PMC supplementary ZIP with strict zip-slip guards."""
    extracted: list[SupplementFile] = []
    warnings: list[str] = []
    unpacked_bytes = 0

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                if len(extracted) >= max_files:
                    warnings.append(
                        f"Capped Europe PMC supplement extraction at {max_files} files."
                    )
                    break
                if info.is_dir():
                    continue
                raw_member = info.filename.replace("\\", "/")
                if raw_member.startswith("/") or ".." in Path(raw_member).parts:
                    warnings.append(f"Skipped unsafe ZIP member path: {raw_member}")
                    continue
                base = Path(raw_member).name
                if not base or base.startswith(".") or "__MACOSX" in Path(raw_member).parts:
                    continue
                if info.file_size <= 0:
                    continue
                if unpacked_bytes + info.file_size > max_total_bytes:
                    warnings.append(
                        f"Skipped {base}: unpacked size would exceed {max_total_bytes // (1024 * 1024)} MB cap."
                    )
                    continue

                data = zf.read(info)
                unpacked_bytes += len(data)
                sha = hashlib.sha256(data).hexdigest()
                if sha in seen_hashes:
                    continue

                safe_name = sanitize_supplement_filename(base)
                target_path = _unique_dest_path(dest_dir, safe_name, used_names)
                atomic_write_bytes(target_path, data)
                ok, kind = is_valid_supplement_file(target_path)
                if not ok:
                    with contextlib.suppress(OSError):
                        target_path.unlink()
                    continue

                seen_hashes.add(sha)
                extracted.append(
                    SupplementFile(
                        filename=target_path.name,
                        path=target_path,
                        source="europe_pmc_si",
                        url=source_url,
                        kind=kind,
                        size_bytes=len(data),
                        sha256=sha,
                        label=base,
                    )
                )
    except zipfile.BadZipFile:
        warnings.append("Europe PMC supplementary archive was not a valid ZIP file.")
    return extracted, warnings


# ---------------------------------------------------------------------------
# Public Orchestrator
# ---------------------------------------------------------------------------


def plan_supplement_channels(paper: PaperRecord) -> list[str]:
    """Return the planned legal public SI channels for `paper` (useful for `--dry-run`)."""
    channels: list[str] = []
    doi = normalize_doi(paper.get_identifier("doi"))
    pmcid = normalize_pmcid(paper.get_identifier("pmcid"))
    if doi and any(doi.startswith(p) for p in SPRINGER_DOI_PREFIXES):
        channels.append("nature_springer_esm")
    if doi and any(doi.startswith(p) for p in ELSEVIER_DOI_PREFIXES):
        channels.append("elsevier_cdn")
    if pmcid:
        channels.append("europe_pmc_si")
    return channels


def download_public_supplements(
    paper: PaperRecord,
    *,
    dest_dir: Path,
    client: httpx.Client | None = None,
    max_files: int = DEFAULT_MAX_SI_FILES,
    max_file_bytes: int = DEFAULT_MAX_SI_FILE_BYTES,
    max_total_bytes: int = DEFAULT_MAX_SI_TOTAL_BYTES,
    force: bool = False,
    dry_run: bool = False,
) -> SupplementDownloadOutcome:
    """Download publicly accessible legal supplementary files into `dest_dir`.

    Creates `dest_dir` only when at least one verified supplement file is downloaded.
    """
    planned = plan_supplement_channels(paper)
    if dry_run:
        return SupplementDownloadOutcome(
            status="dry_run",
            tried_channels=planned,
            note=(
                f"Dry-run: would probe public SI channels [{', '.join(planned)}]."
                if planned
                else "Dry-run: no public SI channels applicable for this paper."
            ),
        )

    # Idempotent cache check if dest_dir already holds verified supplement files
    if not force and dest_dir.is_dir():
        cached_files: list[SupplementFile] = []
        for p in sorted(dest_dir.iterdir()):
            if not p.is_file() or p.name.startswith("."):
                continue
            ok, kind = is_valid_supplement_file(p)
            if ok:
                cached_files.append(
                    SupplementFile(
                        filename=p.name,
                        path=p,
                        source="local_cache",
                        url="",
                        kind=kind,
                        size_bytes=p.stat().st_size,
                        sha256=_sha256_file(p),
                    )
                )
        if cached_files:
            return SupplementDownloadOutcome(
                status="cached",
                files=cached_files,
                tried_channels=["local_cache"],
                note=f"Found {len(cached_files)} cached supplement file(s) in {dest_dir.name}; pass --force to re-download.",
            )

    if not planned:
        return SupplementDownloadOutcome(
            status="not_found",
            tried_channels=[],
            note="No zero-login public SI channels apply to this paper's identifiers.",
        )

    owns_client = client is None
    http_client = client or httpx.Client(
        headers={"User-Agent": f"get-paper/{__version__} (legal academic SI fetcher)"},
        timeout=30.0,
        follow_redirects=True,
    )

    outcome = SupplementDownloadOutcome(tried_channels=[])
    used_names: set[str] = set()
    seen_hashes: set[str] = set()
    total_bytes = 0
    any_failed = False

    def _download_one(
        url: str,
        *,
        source: str,
        label: str = "",
        referer: str | None = None,
    ) -> None:
        nonlocal total_bytes, any_failed
        if len(outcome.files) >= max_files or total_bytes >= max_total_bytes:
            return
        remaining_budget = min(max_file_bytes, max_total_bytes - total_bytes)
        if remaining_budget <= 0:
            return

        url_name = unquote(Path(urlsplit(url).path).name)
        tmp_name = sanitize_supplement_filename(url_name or f"si_{len(outcome.files) + 1}")
        dest_dir.mkdir(parents=True, exist_ok=True)
        temp_dest = dest_dir / f".dl-{os.getpid()}-{secrets.token_hex(3)}-{tmp_name}"
        req_headers = {"User-Agent": BROWSER_LIKE_USER_AGENT, "Accept": "*/*"}
        if referer:
            req_headers["Referer"] = referer

        res = download_stream_to_file(
            url,
            temp_dest,
            client=http_client,
            headers=req_headers,
            max_bytes=remaining_budget,
            max_attempts=3,
            allow_range_resume=True,
            require_pdf=False,
            reject_html=True,
        )
        if not res.ok or res.path is None:
            any_failed = True
            outcome.warnings.append(f"{source}: skipped {redact_url(url)} ({res.note})")
            return

        ok, kind = is_valid_supplement_file(res.path, content_type=res.content_type)
        if not ok:
            with contextlib.suppress(OSError):
                res.path.unlink()
            any_failed = True
            outcome.warnings.append(
                f"{source}: rejected invalid payload ({kind}) from {redact_url(url)}"
            )
            return

        if res.sha256 in seen_hashes:
            with contextlib.suppress(OSError):
                res.path.unlink()
            return

        disp_name = filename_from_content_disposition(res.content_disposition)
        final_name = sanitize_supplement_filename(
            disp_name or url_name or f"supplement_{len(outcome.files) + 1}",
            content_type=res.content_type,
        )
        final_path = _unique_dest_path(dest_dir, final_name, used_names)
        os.replace(res.path, final_path)

        seen_hashes.add(res.sha256)
        total_bytes += res.size_bytes
        outcome.files.append(
            SupplementFile(
                filename=final_path.name,
                path=final_path,
                source=source,
                url=res.final_url or redact_url(url),
                kind=kind,
                size_bytes=res.size_bytes,
                sha256=res.sha256,
                label=label,
            )
        )

    doi = normalize_doi(paper.get_identifier("doi"))
    pmcid = normalize_pmcid(paper.get_identifier("pmcid"))

    try:
        # 1. Springer Nature / Nature Portfolio ESM
        if doi and "nature_springer_esm" in planned:
            outcome.tried_channels.append("nature_springer_esm")
            esm_links, ext_links, landing = _discover_springer_nature_esm(doi, client=http_client)
            for ext_u in ext_links:
                if ext_u not in outcome.external_links:
                    outcome.external_links.append(ext_u)
            for esm_url, esm_label in esm_links:
                if len(outcome.files) >= max_files:
                    break
                _download_one(
                    esm_url, source="nature_springer_esm", label=esm_label, referer=landing
                )

        # 2. Elsevier Open Asset CDN (ars.els-cdn.com)
        if doi and "elsevier_cdn" in planned and len(outcome.files) < max_files:
            outcome.tried_channels.append("elsevier_cdn")
            compact_pii = _resolve_elsevier_compact_pii(paper)
            if compact_pii:
                cdn_links = _probe_elsevier_cdn_supplements(compact_pii, client=http_client)
                for cdn_url, cdn_label in cdn_links:
                    if len(outcome.files) >= max_files:
                        break
                    _download_one(cdn_url, source="elsevier_cdn", label=cdn_label)

        # 3. Europe PMC Supplementary Files REST Archive
        if pmcid and "europe_pmc_si" in planned and len(outcome.files) < max_files:
            outcome.tried_channels.append("europe_pmc_si")
            epmc_url = f"{EUROPE_PMC_REST_BASE}/{pmcid}/supplementaryFiles"
            remaining_budget = max_total_bytes - total_bytes
            if remaining_budget > 0:
                tmp_zip = (
                    dest_dir.parent / f".epmc-si-{pmcid}-{os.getpid()}-{secrets.token_hex(3)}.zip"
                )
                try:
                    res = download_stream_to_file(
                        epmc_url,
                        tmp_zip,
                        client=http_client,
                        max_bytes=remaining_budget,
                        max_attempts=2,
                        allow_range_resume=False,
                        require_pdf=False,
                        reject_html=True,
                    )
                    if res.ok and res.path is not None:
                        if (
                            detect_asset_kind(res.path, content_type=res.content_type)
                            == "office_zip"
                        ):
                            dest_dir.mkdir(parents=True, exist_ok=True)
                            unpacked, zip_warns = _unpack_pmc_zip_safely(
                                res.path,
                                dest_dir,
                                source_url=epmc_url,
                                used_names=used_names,
                                seen_hashes=seen_hashes,
                                max_files=max_files - len(outcome.files),
                                max_total_bytes=remaining_budget,
                            )
                            outcome.warnings.extend(zip_warns)
                            for sf in unpacked:
                                total_bytes += sf.size_bytes
                                outcome.files.append(sf)
                    elif res.status != "not_found":
                        outcome.warnings.append(f"europe_pmc_si: {res.note}")
                finally:
                    try:
                        if tmp_zip.exists():
                            tmp_zip.unlink()
                    except OSError:
                        pass
    finally:
        if owns_client:
            http_client.close()
        # Clean up dest_dir if nothing was saved so empty suppl/ folders are never created
        if not outcome.files and dest_dir.is_dir():
            try:
                if not any(dest_dir.iterdir()):
                    dest_dir.rmdir()
                    if dest_dir.parent.name == "suppl" and not any(dest_dir.parent.iterdir()):
                        dest_dir.parent.rmdir()
            except OSError:
                pass

    if outcome.files:
        outcome.status = "partial" if any_failed else "downloaded"
        outcome.note = f"Downloaded {len(outcome.files)} verified supplementary file(s) ({total_bytes // 1024} KB)."
    else:
        outcome.status = "not_found"
        outcome.note = "No publicly accessible supplementary files found across probed channels."

    return outcome
