"""Zero-LLM-key structured extraction gatekeeper and human review CSV round-trip."""

from __future__ import annotations

import csv
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from get_paper.config import LiteratureConfig
from get_paper.connectors.base import evaluate_entitlement
from get_paper.db.repository import Repository
from get_paper.exporters.matrix_csv import export_claims_json, export_review_matrix_csv
from get_paper.models import ExtractionClaim, ExtractionRecord, PaperRecord, utc_now_iso


class ExtractionValidationError(ValueError):
    """Raised when an Agent or user supplies an extraction violating schema or grounding rules."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("Extraction validation failed:\n- " + "\n- ".join(errors))


def build_extraction_json_schema(schema_fields: list[str]) -> dict[str, Any]:
    """Generate a strict JSON Schema dynamically from literature.yml extraction_schema."""
    properties: dict[str, Any] = {
        "paper_id": {
            "type": "string",
            "description": "Canonical paper_id, citekey, or DOI present in papers.sqlite.",
        },
        "source_basis": {
            "type": "string",
            "enum": [
                "abstract",
                "oa_full_text",
                "institutional_full_text",
                "local_pdf",
                "metadata_only",
            ],
            "description": "What text was actually inspected during extraction.",
        },
        "confidence": {
            "type": "number",
            "minimum": 0.0,
            "maximum": 1.0,
            "description": "Overall extraction confidence (0.0-1.0).",
        },
        "claims": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["claim", "evidence", "section", "confidence"],
                "properties": {
                    "claim": {"type": "string", "minLength": 1},
                    "evidence": {"type": "string", "minLength": 1},
                    "section": {"type": "string", "minLength": 1},
                    "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                },
                "additionalProperties": False,
            },
        },
    }
    for field_name in schema_fields:
        properties[field_name] = {
            "type": "string",
            "minLength": 1,
            "description": (
                f"Structured value for '{field_name}'. Use 'not_reported_in_abstract' "
                "if the inspected text does not state it."
            ),
        }

    return {
        "type": "object",
        "required": ["paper_id", *schema_fields],
        "properties": properties,
    }


def prepare_extraction_batch(
    repo: Repository,
    config: LiteratureConfig,
    *,
    project_dir: Path | None = None,
    tier: str = "must_read",
    batch_size: int = 10,
    include_extracted: bool = False,
    include_full_text: bool = False,
    max_full_text_chars: int = 24000,
    schema_name: str = "default",
) -> dict[str, Any]:
    """Prepare a bounded, policy-annotated batch of papers for host-Agent extraction."""
    decisions = repo.list_decisions(tier=None if tier == "all" else tier)
    existing_ids = {e.paper_id for e in repo.list_latest_extractions(schema_name=schema_name)}

    candidates: list[PaperRecord] = []
    if decisions:
        for dec in decisions:
            if not include_extracted and dec.paper_id in existing_ids:
                continue
            paper = repo.get_paper(dec.paper_id)
            if paper and not paper.is_stub:
                candidates.append(paper)
            if len(candidates) >= batch_size:
                break
    else:
        # Fallback if queue hasn't been run yet
        for paper in repo.list_papers(include_stubs=False):
            if not include_extracted and paper.id in existing_ids:
                continue
            candidates.append(paper)
            if len(candidates) >= batch_size:
                break

    items: list[dict[str, Any]] = []
    for p in candidates:
        ent = evaluate_entitlement(p, config.policy_profile)
        ft = repo.get_fulltext(p.id)
        ft_available = bool(
            ft is not None
            and ft.status == "fetched"
            and ft.local_path
            and (project_dir is None or (project_dir / ft.local_path).is_file())
        )
        if ft_available and ft is not None:
            ent = ent.model_copy(
                update={
                    "can_read_full_text": True,
                    "can_mine_text": True,
                    "reason": ft.entitlement_note or ent.reason,
                }
            )

        warnings: list[str] = []
        if not p.abstract and not ent.can_mine_text:
            warnings.append(
                "ABSTRACT_UNAVAILABLE: OpenAlex returned no abstract and paper is non-OA; "
                "do NOT fabricate methods/findings from title alone."
            )
        elif not p.abstract and not ft_available:
            warnings.append("ABSTRACT_MISSING_IN_OPENALEX: Use oa_url only if inspected directly.")

        item_dict: dict[str, Any] = {
            "paper_id": p.id,
            "citekey": p.citekey,
            "doi": p.get_identifier("doi"),
            "title": p.title,
            "publication_year": p.publication_year,
            "source_title": p.source_title,
            "document_type": p.document_type,
            "citation_count": p.citation_count,
            "authors": [a.display_name for a in p.authors[:8]],
            "abstract": p.abstract,
            "abstract_source": p.abstract_source,
            "entitlement": ent.model_dump(mode="json"),
            "full_text_status": (
                {
                    "status": ft.status,
                    "source": ft.source,
                    "access_type": ft.access_type,
                    "char_count": ft.char_count,
                    "local_path": ft.local_path,
                    "entitlement_note": ft.entitlement_note,
                }
                if ft is not None
                else None
            ),
            "warnings": warnings,
        }

        if include_full_text and ft_available and ft is not None and ft.local_path and project_dir:
            raw_ft = (project_dir / ft.local_path).read_text(encoding="utf-8")
            truncated = len(raw_ft) > max_full_text_chars
            item_dict["full_text"] = raw_ft[:max_full_text_chars]
            item_dict["full_text_truncated"] = truncated

        items.append(item_dict)

    return {
        "project": config.project,
        "question": config.question,
        "schema_name": schema_name,
        "tier": tier,
        "batch_count": len(items),
        "schema_fields": config.extraction_schema,
        "json_schema": build_extraction_json_schema(config.extraction_schema),
        "grounding_rules": [
            "Never fabricate details not present in the abstract or inspected OA full text.",
            "Set missing fields explicitly to 'not_reported_in_abstract' and reduce confidence.",
            "Every claim must include verbatim/specific evidence, source section (e.g. 'abstract'), and confidence in [0.0, 1.0].",
            "Submit output back via `get-paper extract apply --input <file-or-stdin> --model <model-name>`.",
        ],
        "papers": items,
    }


@dataclass
class ApplyOutcome:
    saved_count: int
    extraction_ids: list[str] = field(default_factory=list)
    matrix_csv_path: Path | None = None
    claims_json_path: Path | None = None
    run_artifact_path: Path | None = None
    warnings: list[str] = field(default_factory=list)


def apply_extractions(
    repo: Repository,
    config: LiteratureConfig,
    project_dir: Path,
    payload: Any,
    *,
    model_name: str,
    schema_name: str = "default",
    reviewed_by_human: bool = False,
) -> ApplyOutcome:
    """Validate structured extraction JSON against config schema + SQLite grounding and persist."""
    if isinstance(payload, dict) and "items" in payload and isinstance(payload["items"], list):
        raw_items = payload["items"]
    elif isinstance(payload, dict):
        raw_items = [payload]
    elif isinstance(payload, list):
        raw_items = payload
    else:
        raise ExtractionValidationError(
            ["Payload must be a JSON object, a JSON array of objects, or {'items': [...]}."]
        )

    if not raw_items:
        raise ExtractionValidationError(["Payload contains zero extraction items."])

    errors: list[str] = []
    warnings: list[str] = []
    validated_records: list[ExtractionRecord] = []

    for idx, item in enumerate(raw_items):
        prefix = f"item[{idx}]"
        if not isinstance(item, dict):
            errors.append(f"{prefix}: expected JSON object.")
            continue

        raw_ref = item.get("paper_id") or item.get("citekey") or item.get("doi")
        if not raw_ref or not isinstance(raw_ref, str):
            errors.append(f"{prefix}: missing required 'paper_id' (or 'citekey'/'doi').")
            continue

        paper = repo.resolve_paper_ref(raw_ref)
        if paper is None:
            errors.append(
                f"{prefix}: paper reference '{raw_ref}' does not exist in data/papers.sqlite."
            )
            continue

        # Validate required extraction_schema fields
        content: dict[str, Any] = {}
        for field_name in config.extraction_schema:
            val = item.get(field_name)
            if val is None or (isinstance(val, str) and not val.strip()):
                errors.append(
                    f"{prefix} ({paper.citekey or paper.id}): missing required field '{field_name}'."
                )
            else:
                content[field_name] = val.strip() if isinstance(val, str) else val

        # Preserve optional metadata fields
        for opt_key in ("task", "future_work", "source_basis", "notes"):
            if opt_key in item and item[opt_key] is not None:
                content[opt_key] = item[opt_key]

        # Validate grounded claims
        raw_claims = item.get("claims", [])
        if raw_claims is None:
            raw_claims = []
        if not isinstance(raw_claims, list):
            errors.append(f"{prefix} ({paper.id}): 'claims' must be a list.")
            continue

        validated_claims: list[dict[str, Any]] = []
        for c_idx, c_raw in enumerate(raw_claims):
            try:
                claim_obj = ExtractionClaim.model_validate(c_raw)
            except ValidationError as exc:
                errors.append(f"{prefix}.claims[{c_idx}] ({paper.id}): {exc.errors()[0]['msg']}")
                continue

            # Anti-hallucination guardrail: reject abstract-grounded claims when abstract is absent
            if claim_obj.section.strip().lower() == "abstract" and not paper.abstract:
                errors.append(
                    f"{prefix}.claims[{c_idx}] ({paper.citekey or paper.id}): claims section='abstract' "
                    "but this paper has NO abstract in SQLite."
                )
                continue
            validated_claims.append(claim_obj.model_dump(mode="json"))

        content["claims"] = validated_claims

        # Validate overall confidence
        raw_conf = item.get("confidence")
        if raw_conf is None:
            if validated_claims:
                conf = round(
                    sum(float(c["confidence"]) for c in validated_claims) / len(validated_claims), 3
                )
            else:
                conf = 0.5
        else:
            try:
                conf = float(raw_conf)
            except (TypeError, ValueError):
                errors.append(f"{prefix} ({paper.id}): confidence must be a number in [0.0, 1.0].")
                continue
            if not (0.0 <= conf <= 1.0):
                errors.append(f"{prefix} ({paper.id}): confidence={conf} out of range [0.0, 1.0].")
                continue

        if conf < 0.7:
            warnings.append(
                f"Low confidence ({conf:.2f}) on {paper.citekey or paper.id}; flagged for human review."
            )
        if not paper.abstract and content.get("source_basis") not in {
            "oa_full_text",
            "institutional_full_text",
            "local_pdf",
        }:
            warnings.append(
                f"{paper.citekey or paper.id} has no abstract in SQLite; ensure extraction reflects metadata only."
            )

        now = utc_now_iso()
        validated_records.append(
            ExtractionRecord(
                id=f"ext_{uuid.uuid4().hex[:12]}",
                paper_id=paper.id,
                schema_name=schema_name,
                model=model_name,
                content=content,
                confidence=conf,
                reviewed_by_human=reviewed_by_human,
                created_at=now,
                updated_at=now,
            )
        )

    if errors:
        raise ExtractionValidationError(errors)

    run = repo.start_run(
        project_id=config.project,
        run_type="extract",
        source=f"agent:{model_name}",
        query=f"schema={schema_name}",
        config_hash=config.config_hash(),
    )
    saved_ids: list[str] = []
    for rec in validated_records:
        repo.upsert_extraction(rec)
        saved_ids.append(rec.id)

    run.status = "succeeded"
    run.warnings.extend(warnings)
    run.metrics = {
        "saved_extractions": len(saved_ids),
        "model": model_name,
        "schema_name": schema_name,
        "reviewed_by_human": reviewed_by_human,
    }
    run_path = repo.finish_run(run, project_dir)

    # Regenerate deterministic matrix CSV and claims JSON
    papers_by_id = {p.id: p for p in repo.list_papers(include_stubs=True)}
    latest_all = repo.list_latest_extractions(schema_name=schema_name)
    matrix_path = export_review_matrix_csv(
        papers_by_id,
        latest_all,
        config.extraction_schema,
        project_dir / "outputs" / "review_matrix.csv",
    )
    claims_path = export_claims_json(
        papers_by_id,
        latest_all,
        project_dir / "outputs" / "claims.json",
    )

    return ApplyOutcome(
        saved_count=len(saved_ids),
        extraction_ids=saved_ids,
        matrix_csv_path=matrix_path,
        claims_json_path=claims_path,
        run_artifact_path=run_path,
        warnings=warnings,
    )


def _is_truthy_review_flag(val: str | None) -> bool:
    if not val:
        return False
    return val.strip().lower() in {"1", "yes", "true", "y", "reviewed"}


@dataclass
class CsvImportOutcome:
    updated_count: int
    marked_reviewed_count: int
    unchanged_count: int
    matrix_csv_path: Path
    claims_json_path: Path


def import_review_matrix_csv(
    repo: Repository,
    config: LiteratureConfig,
    project_dir: Path,
    csv_path: Path,
    *,
    schema_name: str = "default",
) -> CsvImportOutcome:
    """Sync human edits in outputs/review_matrix.csv back into SQLite (reviewed_by_human=1)."""
    if not csv_path.exists():
        raise FileNotFoundError(f"Review matrix CSV not found: {csv_path}")

    updated_count = 0
    marked_reviewed = 0
    unchanged_count = 0

    with csv_path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        for row in reader:
            ref = (row.get("paper_id") or row.get("citekey") or "").strip()
            if not ref:
                continue
            paper = repo.resolve_paper_ref(ref)
            if paper is None:
                continue

            existing = repo.get_latest_extraction(paper.id, schema_name=schema_name)
            if existing is None:
                continue

            new_content = dict(existing.content)
            changed = False
            for field_name in config.extraction_schema:
                if field_name not in row:
                    continue
                csv_val = (row.get(field_name) or "").strip()
                old_val = str(existing.content.get(field_name, "")).strip()
                if csv_val != old_val:
                    new_content[field_name] = csv_val
                    changed = True

            csv_reviewed = _is_truthy_review_flag(row.get("reviewed_by_human"))
            now_reviewed = existing.reviewed_by_human or csv_reviewed or changed

            if changed or (now_reviewed and not existing.reviewed_by_human):
                updated_ext = existing.model_copy(
                    update={
                        "content": new_content,
                        "reviewed_by_human": now_reviewed,
                        "updated_at": utc_now_iso(),
                    }
                )
                repo.upsert_extraction(updated_ext)
                updated_count += 1
                if now_reviewed:
                    marked_reviewed += 1
            else:
                unchanged_count += 1

    papers_by_id = {p.id: p for p in repo.list_papers(include_stubs=True)}
    latest_all = repo.list_latest_extractions(schema_name=schema_name)
    matrix_path = export_review_matrix_csv(
        papers_by_id,
        latest_all,
        config.extraction_schema,
        project_dir / "outputs" / "review_matrix.csv",
    )
    claims_path = export_claims_json(
        papers_by_id,
        latest_all,
        project_dir / "outputs" / "claims.json",
    )

    return CsvImportOutcome(
        updated_count=updated_count,
        marked_reviewed_count=marked_reviewed,
        unchanged_count=unchanged_count,
        matrix_csv_path=matrix_path,
        claims_json_path=claims_path,
    )
