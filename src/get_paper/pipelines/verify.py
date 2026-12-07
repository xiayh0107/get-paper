"""PubMed & local-corpus citation fabrication audit (`review refs`) and numerical claim verifier (`review claim`).

Fuses the L3 verification engine from `pubmed-research` with `get-paper`'s SQLite &
compliant full-text store so claims can be audited against cached PubMed abstracts OR
local full texts (`data/fulltext/`).
"""

from __future__ import annotations

import json
import re
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from get_paper.connectors.pubmed import PubMedConnector, normalize_pmid
from get_paper.db.repository import Repository
from get_paper.models import utc_now_iso

STOPWORDS = {
    "a",
    "an",
    "and",
    "or",
    "but",
    "the",
    "of",
    "in",
    "on",
    "at",
    "to",
    "for",
    "with",
    "by",
    "from",
    "as",
    "is",
    "are",
    "was",
    "were",
    "be",
    "been",
    "being",
    "have",
    "has",
    "had",
    "do",
    "does",
    "did",
    "this",
    "that",
    "these",
    "those",
    "it",
    "its",
    "they",
    "them",
    "their",
    "we",
    "our",
    "you",
    "your",
    "than",
    "vs",
    "versus",
    "between",
    "after",
    "before",
    "during",
    "while",
    "compared",
    "associated",
    "may",
    "can",
    "could",
    "would",
    "should",
    "also",
    "however",
    "therefore",
    "thus",
    "hence",
    "study",
    "studies",
    "trial",
    "trials",
    "patients",
    "participants",
    "subjects",
    "group",
    "groups",
    "showed",
    "found",
    "reported",
    "observed",
    "demonstrated",
    "results",
    "result",
    "conclusion",
    "conclusions",
    "method",
    "methods",
}

NUMERIC_RE = re.compile(r"(?<![\w.])(\d+(?:[.,]\d+)?)(\s*%)?(?!\w|\.\d)")
WORD_RE = re.compile(r"[A-Za-z][A-Za-z\-]+")
PMID_RE = re.compile(r"\b(\d{7,9})\b")


def _normalize_text(s: str | None) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def extract_keywords(text: str) -> set[str]:
    """Extract content-bearing keywords (lowercased, stopwords removed, len >= 3)."""
    out: set[str] = set()
    for token in WORD_RE.findall(text.lower()):
        cleaned = token.strip("-")
        if len(cleaned) >= 3 and cleaned not in STOPWORDS:
            out.add(cleaned)
    return out


def extract_numbers(text: str) -> list[str]:
    """Extract numeric tokens (preserving optional `%`), canonicalized."""
    nums: list[str] = []
    for match in NUMERIC_RE.finditer(text or ""):
        val = match.group(1).replace(",", "")
        pct = "%" if match.group(2) else ""
        nums.append(val + pct)
    return nums


def text_similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, _normalize_text(a), _normalize_text(b)).ratio()


def parse_bibtex_entries(text: str) -> list[dict[str, str]]:
    """Forgiving BibTeX parser extracting citekey, title, author, year, pmid, doi, journal."""
    entries: list[dict[str, str]] = []
    for chunk in re.split(r"(?=@\w+\s*\{)", text):
        chunk = chunk.strip()
        if not chunk.startswith("@"):
            continue
        head = re.match(r"@\w+\s*\{\s*([^,]+),", chunk)
        citekey = head.group(1).strip() if head else ""
        entry: dict[str, str] = {"citekey": citekey}
        for field in ("title", "author", "year", "pmid", "doi", "journal"):
            pat = re.compile(
                rf"\b{field}\s*=\s*[{{\"]([^{{}}\"]*(?:{{[^{{}}]*}}[^{{}}\"]*)*)[}}\"]",
                re.IGNORECASE | re.DOTALL,
            )
            m = pat.search(chunk)
            if m:
                entry[field] = re.sub(r"\s+", " ", m.group(1)).strip()
        entries.append(entry)
    return entries


def parse_reference_input(path: Path) -> list[dict[str, str]]:
    """Parse `.bib`, `.json`, or arbitrary text containing PMIDs into normalized ref dicts."""
    if not path.exists():
        raise FileNotFoundError(f"Reference file not found: {path}")

    text = path.read_text(encoding="utf-8", errors="replace")
    suffix = path.suffix.lower()

    if suffix == ".bib":
        return parse_bibtex_entries(text)

    if suffix == ".json":
        data = json.loads(text)
        raw_list = data.get("records") if isinstance(data, dict) else data
        if isinstance(raw_list, list):
            out: list[dict[str, str]] = []
            for r in raw_list:
                if not isinstance(r, dict):
                    continue
                pmid = str(r.get("pmid") or "").strip()
                out.append(
                    {
                        "citekey": str(r.get("citekey") or pmid),
                        "title": str(r.get("title") or ""),
                        "author": str(r.get("first_author") or r.get("author") or ""),
                        "year": str(r.get("year") or r.get("publication_year") or ""),
                        "pmid": pmid,
                        "doi": str(r.get("doi") or ""),
                    }
                )
            return out

    pmids = sorted(set(PMID_RE.findall(text)))
    return [{"citekey": p, "pmid": p, "title": "", "author": "", "year": ""} for p in pmids]


def _surname_tokens(author_str: str) -> set[str]:
    """Extract plausible first-author surname tokens from either 'Smith J' or 'Alice Smith' or 'Smith, A.'."""
    first = re.split(r"\band\b|;", author_str, maxsplit=1, flags=re.I)[0].strip()
    if "," in first:
        return {_normalize_text(first.split(",", 1)[0])}
    parts = [p.strip(".,") for p in _normalize_text(first).split() if p.strip(".,")]
    if not parts:
        return set()
    return {parts[0], parts[-1]}


def audit_bibliography_refs(
    entries: list[dict[str, str]],
    pubmed_connector: PubMedConnector,
    *,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Audit bibliography entries against NCBI PubMed for existence and metadata fidelity."""
    pmids_to_fetch: list[str] = []
    for entry in entries:
        norm = normalize_pmid(entry.get("pmid"))
        if norm:
            pmids_to_fetch.append(norm)

    fetched_records: dict[str, dict[str, Any]] = {}
    fetch_error: str | None = None
    if pmids_to_fetch:
        try:
            recs, _, _ = pubmed_connector.fetch_raw_by_pmids(
                pmids_to_fetch, force_refresh=force_refresh
            )
            fetched_records = {str(r["pmid"]): r for r in recs}
        except Exception as exc:
            fetch_error = str(exc)

    audits: list[dict[str, Any]] = []
    for entry in entries:
        audit: dict[str, Any] = {
            "citekey": entry.get("citekey", ""),
            "pmid_input": entry.get("pmid", ""),
            "title_input": entry.get("title", ""),
            "author_input": entry.get("author", ""),
            "year_input": entry.get("year", ""),
        }
        norm_pmid = normalize_pmid(entry.get("pmid"))
        if not norm_pmid:
            audit["status"] = "NO_PMID"
            audit["reason"] = "Entry has no valid numeric PMID; cannot verify against PubMed."
            audits.append(audit)
            continue

        if fetch_error is not None:
            audit["status"] = "FETCH_ERROR"
            audit["reason"] = fetch_error
            audits.append(audit)
            continue

        rec = fetched_records.get(norm_pmid)
        if rec is None:
            audit["status"] = "FABRICATED"
            audit["reason"] = f"PMID {norm_pmid} does not resolve on NCBI PubMed."
            audits.append(audit)
            continue

        audit["pmid_resolved"] = rec.get("pmid", "")
        audit["title_actual"] = rec.get("title", "")
        audit["first_author_actual"] = rec.get("first_author", "")
        audit["year_actual"] = str(rec.get("year") or "")
        audit["doi_actual"] = rec.get("doi") or ""
        audit["journal_actual"] = rec.get("journal") or ""
        audit["from_cache"] = bool(rec.get("_from_cache", False))

        mismatches: list[str] = []
        if entry.get("title"):
            sim = text_similarity(entry["title"], rec.get("title", ""))
            audit["title_similarity"] = round(sim, 3)
            if sim < 0.6:
                mismatches.append(f"title (similarity {sim:.2f})")

        if entry.get("author") and rec.get("first_author"):
            in_surnames = _surname_tokens(entry["author"])
            act_surnames = _surname_tokens(str(rec.get("first_author", "")))
            if in_surnames and act_surnames and not (in_surnames & act_surnames):
                mismatches.append(
                    f"author ({entry['author']!r} vs {rec.get('first_author', '')!r})"
                )

        if (
            entry.get("year")
            and rec.get("year")
            and str(entry["year"]).strip() != str(rec["year"]).strip()
        ):
            mismatches.append(f"year ({entry['year']} vs {rec['year']})")

        if mismatches:
            audit["status"] = "METADATA_MISMATCH"
            audit["mismatches"] = mismatches
        else:
            audit["status"] = "VERIFIED"

        audits.append(audit)

    summary = {
        "audited_at": utc_now_iso(),
        "n_total": len(audits),
        "n_verified": sum(1 for a in audits if a.get("status") == "VERIFIED"),
        "n_mismatch": sum(1 for a in audits if a.get("status") == "METADATA_MISMATCH"),
        "n_fabricated": sum(1 for a in audits if a.get("status") == "FABRICATED"),
        "n_no_pmid": sum(1 for a in audits if a.get("status") == "NO_PMID"),
        "n_error": sum(1 for a in audits if a.get("status") == "FETCH_ERROR"),
    }
    summary["submission_safe"] = (
        summary["n_fabricated"] == 0 and summary["n_mismatch"] == 0 and summary["n_error"] == 0
    )
    return {"summary": summary, "records": audits}


def verify_claim_against_text(
    *,
    ref_label: str,
    claim: str,
    title: str,
    abstract: str | None,
    full_text: str | None = None,
    source_label: str = "pubmed",
) -> dict[str, Any]:
    """Heuristic keyword + numeric overlap verification of a factual claim against paper text."""
    audit: dict[str, Any] = {
        "ref": ref_label,
        "claim": claim,
        "title": title,
        "source": source_label,
        "checked_against": "full_text+abstract" if full_text else "abstract",
        "abstract_chars": len(abstract or ""),
        "full_text_chars": len(full_text or ""),
        "checked_at": utc_now_iso(),
    }

    combined = " ".join(part for part in (title, abstract or "", full_text or "") if part).strip()
    if not (abstract or full_text):
        audit["verdict"] = "NO_ABSTRACT"
        audit["reason"] = "Record has no abstract or fetched full text to check against."
        return audit

    claim_kw = extract_keywords(claim)
    if not claim_kw:
        audit["verdict"] = "EMPTY_CLAIM"
        audit["reason"] = "Claim contains no content-bearing keywords."
        return audit

    corpus_kw = extract_keywords(combined)
    overlap = claim_kw & corpus_kw
    kw_ratio = len(overlap) / len(claim_kw)

    claim_nums = set(extract_numbers(claim))
    corpus_nums = set(extract_numbers(combined))
    if claim_nums:
        num_overlap = claim_nums & corpus_nums
        num_ratio: float | None = len(num_overlap) / len(claim_nums)
    else:
        num_overlap = set()
        num_ratio = None

    audit["keyword_overlap_count"] = len(overlap)
    audit["keyword_total_in_claim"] = len(claim_kw)
    audit["keyword_overlap_ratio"] = round(kw_ratio, 3)
    audit["keywords_matched"] = sorted(overlap)
    audit["keywords_missing"] = sorted(claim_kw - corpus_kw)
    audit["numbers_in_claim"] = sorted(claim_nums)
    audit["numbers_matched"] = sorted(num_overlap)
    audit["numbers_missing"] = sorted(claim_nums - corpus_nums)
    if num_ratio is not None:
        audit["number_overlap_ratio"] = round(num_ratio, 3)

    target_name = "text" if full_text else "abstract"
    if claim_nums and num_ratio == 0:
        audit["verdict"] = "NOT_SUPPORTED"
        audit["reason"] = f"Claim contains specific numbers, none found in {target_name}."
    elif claim_nums and num_ratio is not None and num_ratio < 1.0:
        if kw_ratio >= 0.5:
            audit["verdict"] = "WEAK_SUPPORT"
            audit["reason"] = (
                f"Some numbers in claim are missing from {target_name}; keyword overlap moderate."
            )
        else:
            audit["verdict"] = "NOT_SUPPORTED"
            audit["reason"] = "Numbers and keywords both poorly matched."
    else:
        if kw_ratio >= 0.65:
            audit["verdict"] = "SUPPORTED"
            audit["reason"] = f"Keyword overlap {kw_ratio:.0%}" + (
                f"; all claim numbers found in {target_name}" if claim_nums else ""
            )
        elif kw_ratio >= 0.35:
            audit["verdict"] = "WEAK_SUPPORT"
            audit["reason"] = (
                f"Keyword overlap only {kw_ratio:.0%}; verify by reading the {target_name}."
            )
        else:
            audit["verdict"] = "NOT_SUPPORTED"
            audit["reason"] = (
                f"Keyword overlap {kw_ratio:.0%} too low to consider the claim supported."
            )

    audit["abstract_excerpt"] = (abstract or "")[:600]
    return audit


def verify_claim(
    ref: str,
    claim: str,
    *,
    repo: Repository | None = None,
    project_dir: Path | None = None,
    pubmed_connector: PubMedConnector | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Verify a claim against a local SQLite paper (abstract + fetched full text) or live PubMed PMID."""
    # 1. Try local SQLite project first (zero network call, includes fetched full texts!)
    if repo is not None:
        paper = repo.resolve_paper_ref(ref)
        if paper is not None:
            full_text: str | None = None
            ft = repo.get_fulltext(paper.id)
            if (
                ft is not None
                and ft.status == "fetched"
                and ft.local_path
                and project_dir is not None
                and (project_dir / ft.local_path).is_file()
            ):
                full_text = (project_dir / ft.local_path).read_text(encoding="utf-8")

            if paper.abstract or full_text:
                res = verify_claim_against_text(
                    ref_label=paper.citekey or paper.id,
                    claim=claim,
                    title=paper.title,
                    abstract=paper.abstract,
                    full_text=full_text,
                    source_label="local_sqlite",
                )
                res["paper_id"] = paper.id
                res["pmid"] = paper.get_identifier("pmid")
                return res

    # 2. Fallback to PubMed E-utilities lookup by PMID
    norm_pmid = normalize_pmid(ref)
    if norm_pmid and pubmed_connector is not None:
        try:
            recs, _, _ = pubmed_connector.fetch_raw_by_pmids(
                [norm_pmid], force_refresh=force_refresh
            )
        except Exception as exc:
            return {
                "ref": ref,
                "pmid": norm_pmid,
                "claim": claim,
                "verdict": "FETCH_ERROR",
                "reason": str(exc),
                "checked_at": utc_now_iso(),
            }
        if not recs:
            return {
                "ref": ref,
                "pmid": norm_pmid,
                "claim": claim,
                "verdict": "PMID_NOT_FOUND",
                "reason": f"PMID {norm_pmid} does not resolve on NCBI PubMed.",
                "checked_at": utc_now_iso(),
            }
        rec = recs[0]
        res = verify_claim_against_text(
            ref_label=f"pmid:{norm_pmid}",
            claim=claim,
            title=str(rec.get("title") or ""),
            abstract=rec.get("abstract"),
            source_label="pubmed_cache" if rec.get("_from_cache") else "pubmed_live",
        )
        res["pmid"] = norm_pmid
        return res

    return {
        "ref": ref,
        "claim": claim,
        "verdict": "PMID_NOT_FOUND",
        "reason": f"Could not resolve '{ref}' in local project or as a numeric PubMed PMID.",
        "checked_at": utc_now_iso(),
    }
