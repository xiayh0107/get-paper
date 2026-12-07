"""Markdown asset renderers: changes.md, reading_queue.md, weekly_digest.md."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from get_paper.models import PaperDecision, PaperRecord, RunRecord


def export_changes_md(
    run: RunRecord,
    added: list[PaperRecord],
    updated: list[tuple[PaperRecord, dict[str, Any]]],
    flagged_dedup_count: int,
    missing_abstract_count: int,
    output_path: Path,
) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"# Sync Changes Report (`{run.id}`)",
        "",
        f"- **Project**: `{run.project_id}`",
        f"- **Run Type**: `{run.run_type}`",
        f"- **Source**: `{run.source}`",
        f"- **Query**: `{run.query}`",
        f"- **Config Hash**: `{run.config_hash}`",
        f"- **Status**: `{run.status}`",
        f"- **Started / Finished**: `{run.started_at}` → `{run.finished_at or 'in_progress'}`",
        "",
        "## Summary",
        "",
        "| Metric | Count |",
        "| :--- | ---: |",
        f"| Added papers | {len(added)} |",
        f"| Updated papers | {len(updated)} |",
        f"| Missing abstract (new/synced) | {missing_abstract_count} |",
        f"| Fuzzy dedup candidates (`needs_review`) | {flagged_dedup_count} |",
        "",
    ]

    if run.warnings:
        lines.extend(["## Warnings", ""])
        for w in run.warnings:
            lines.append(f"- {w}")
        lines.append("")

    if run.errors:
        lines.extend(["## Errors", ""])
        for err in run.errors:
            lines.append(f"- {err}")
        lines.append("")

    lines.extend(["## Newly Added Papers", ""])
    if not added:
        lines.append("_No new papers added in this run._")
    else:
        lines.append("| Citekey | Year | Citations | OA | Abstract | Title |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :--- |")
        for p in added:
            oa_badge = p.oa_status or ("yes" if p.is_oa else "no")
            abs_badge = "ok" if p.abstract else "missing"
            title_clean = p.title.replace("|", "\\|")
            lines.append(
                f"| `{p.citekey or p.id}` | {p.publication_year or '-'} | "
                f"{p.citation_count if p.citation_count is not None else '-'} | "
                f"{oa_badge} | {abs_badge} | {title_clean} |"
            )
    lines.append("")

    lines.extend(["## Updated Papers", ""])
    if not updated:
        lines.append("_No existing papers changed in this run._")
    else:
        for p, changes in updated:
            changed_keys = ", ".join(sorted(changes.keys()))
            cit_delta = ""
            if "citation_count" in changes:
                old_c = changes["citation_count"]["old"]
                new_c = changes["citation_count"]["new"]
                cit_delta = f" (citations: {old_c} → {new_c})"
            lines.append(
                f"- `{p.citekey or p.id}` — **{p.title}**: updated `{changed_keys}`{cit_delta}"
            )
    lines.append("")

    output_path.write_text("\n".join(lines), encoding="utf-8")
    return output_path


TIER_META = [
    ("must_read", "Priority Deep Read (优先精读)"),
    ("skim", "Quick Abstract Skim (快速浏览摘要)"),
    ("check_entitlement", "Needs Full-Text / Abstract Verification (待核查全文权限/缺失摘要)"),
    ("skip", "Deferred / Skipped with Reason (暂时跳过)"),
]


def export_reading_queue_md(
    project: str,
    question: str,
    papers_by_id: dict[str, PaperRecord],
    decisions: list[PaperDecision],
    output_path: Path,
) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    grouped: dict[str, list[PaperDecision]] = {k: [] for k, _ in TIER_META}
    for dec in decisions:
        grouped.setdefault(dec.tier, []).append(dec)

    lines = [
        f"# Reading Queue — `{project}`",
        "",
        f"> **Research Question**: {question.strip()}",
        "",
        "## Tier Overview",
        "",
        "| Tier | Count |",
        "| :--- | ---: |",
    ]
    for tier_key, label in TIER_META:
        lines.append(f"| {label} (`{tier_key}`) | {len(grouped.get(tier_key, []))} |")
    lines.append("")

    for tier_key, label in TIER_META:
        items = grouped.get(tier_key, [])
        lines.extend([f"## {label}", ""])
        if not items:
            lines.append("_None._")
            lines.append("")
            continue

        lines.append("| Citekey | Year | Citations | Score | Status | OA | Title & Rationale |")
        lines.append("| :--- | :---: | :---: | :---: | :---: | :---: | :--- |")
        for dec in items:
            p = papers_by_id.get(dec.paper_id)
            if p is None:
                continue
            oa_badge = p.oa_status or ("yes" if p.is_oa else "no")
            title_clean = p.title.replace("|", "\\|")
            reason_clean = dec.decision_reason.replace("|", "\\|")
            lines.append(
                f"| `{p.citekey or p.id}` | {p.publication_year or '-'} | "
                f"{p.citation_count if p.citation_count is not None else '-'} | "
                f"{dec.relevance_score:.3f} | `{dec.read_status}` | {oa_badge} | "
                f"**{title_clean}**<br/>_{reason_clean}_ |"
            )
        lines.append("")

    output_path.write_text("\n".join(lines), encoding="utf-8")
    return output_path


def export_weekly_digest_md(
    project: str,
    run: RunRecord,
    added: list[PaperRecord],
    citation_movers: list[tuple[PaperRecord, int, int]],
    total_papers: int,
    unreviewed_extractions: int,
    pending_dedup: int,
    output_path: Path,
) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        f"# Weekly Literature Digest — `{project}`",
        "",
        f"- **Generated At**: `{run.finished_at or run.started_at}`",
        f"- **Run ID**: `{run.id}` (`{run.status}`)",
        f"- **Total Corpus Size**: {total_papers} papers",
        f"- **New Papers This Cycle**: {len(added)}",
        f"- **Extractions Pending Human Review**: {unreviewed_extractions}",
        f"- **Fuzzy Duplicates Pending Review**: {pending_dedup}",
        "",
        "## New Publications",
        "",
    ]
    if not added:
        lines.append("_No new publications matched your research intent since the last run._")
    else:
        for p in sorted(
            added, key=lambda x: (x.citation_count or 0, x.publication_year or 0), reverse=True
        ):
            doi = p.get_identifier("doi")
            doi_str = f" · DOI: `https://doi.org/{doi}`" if doi else ""
            lines.append(
                f"- **`{p.citekey or p.id}`** ({p.publication_year or 'n.d.'}) — {p.title} "
                f"_(venue: {p.source_title or 'unknown'}, cites: {p.citation_count or 0}{doi_str})_"
            )
    lines.append("")

    lines.extend(["## Notable Citation Growth", ""])
    if not citation_movers:
        lines.append("_No citation count changes observed in this cycle._")
    else:
        lines.append("| Citekey | Previous | Current | Delta | Title |")
        lines.append("| :--- | ---: | ---: | ---: | :--- |")
        for p, old_c, new_c in citation_movers[:15]:
            title_clean = p.title.replace("|", "\\|")
            lines.append(
                f"| `{p.citekey or p.id}` | {old_c} | {new_c} | +{new_c - old_c} | {title_clean} |"
            )
    lines.append("")

    lines.extend(
        [
            "## Calibration Action Items",
            "",
            "- Run `get-paper queue` to refresh reading priorities with newly ingested papers.",
            f"- Review `{pending_dedup}` fuzzy duplicate candidate(s) via `get-paper dedup list`."
            if pending_dedup
            else "- Zero pending fuzzy duplicates.",
            f"- Audit `{unreviewed_extractions}` machine extraction(s) pending `reviewed_by_human=1`."
            if unreviewed_extractions
            else "- All existing extractions have been human-reviewed (or none created yet).",
            "",
        ]
    )

    output_path.write_text("\n".join(lines), encoding="utf-8")
    return output_path
