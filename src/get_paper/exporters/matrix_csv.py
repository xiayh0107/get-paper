"""Exporters for outputs/review_matrix.csv and outputs/claims.json."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any

from get_paper.models import ExtractionRecord, PaperRecord


def export_review_matrix_csv(
    papers_by_id: dict[str, PaperRecord],
    extractions: list[ExtractionRecord],
    schema_fields: list[str],
    output_path: Path,
) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    headers = [
        "paper_id",
        "citekey",
        "title",
        "year",
        "doi",
        *schema_fields,
        "confidence",
        "reviewed_by_human",
        "model",
        "extraction_id",
    ]

    sorted_ext = sorted(
        extractions,
        key=lambda e: (
            -(papers_by_id[e.paper_id].publication_year or 0) if e.paper_id in papers_by_id else 0,
            (papers_by_id[e.paper_id].citekey or "") if e.paper_id in papers_by_id else e.paper_id,
        ),
    )

    with output_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=headers)
        writer.writeheader()
        for ext in sorted_ext:
            p = papers_by_id.get(ext.paper_id)
            row: dict[str, Any] = {
                "paper_id": ext.paper_id,
                "citekey": p.citekey if p else "",
                "title": p.title if p else "",
                "year": p.publication_year if (p and p.publication_year) else "",
                "doi": (p.get_identifier("doi") or "") if p else "",
                "confidence": f"{ext.confidence:.2f}" if ext.confidence is not None else "",
                "reviewed_by_human": "yes" if ext.reviewed_by_human else "no",
                "model": ext.model,
                "extraction_id": ext.id,
            }
            for field_name in schema_fields:
                val = ext.content.get(field_name, "")
                if isinstance(val, (list, dict)):
                    row[field_name] = json.dumps(val, ensure_ascii=False)
                else:
                    row[field_name] = "" if val is None else str(val)
            writer.writerow(row)

    return output_path


def export_claims_json(
    papers_by_id: dict[str, PaperRecord],
    extractions: list[ExtractionRecord],
    output_path: Path,
) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    claims_out: list[dict[str, Any]] = []
    for ext in sorted(extractions, key=lambda e: e.paper_id):
        p = papers_by_id.get(ext.paper_id)
        raw_claims = ext.content.get("claims") or []
        if not isinstance(raw_claims, list):
            continue
        for c in raw_claims:
            if not isinstance(c, dict):
                continue
            claims_out.append(
                {
                    "paper_id": ext.paper_id,
                    "citekey": p.citekey if p else None,
                    "doi": p.get_identifier("doi") if p else None,
                    "title": p.title if p else None,
                    "extraction_id": ext.id,
                    "model": ext.model,
                    "reviewed_by_human": ext.reviewed_by_human,
                    "claim": c.get("claim", ""),
                    "evidence": c.get("evidence", ""),
                    "section": c.get("section", ""),
                    "confidence": c.get("confidence"),
                }
            )

    payload = {
        "total_claims": len(claims_out),
        "human_reviewed_claims": sum(1 for c in claims_out if c["reviewed_by_human"]),
        "claims": claims_out,
    }
    output_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return output_path
