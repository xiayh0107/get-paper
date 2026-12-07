# Structured Extraction Schema & Provenance Contract

Use this reference during **Stage 3 (Interpret)** when converting `get-paper extract prepare` batches
into validated payloads for `get-paper extract apply`.

## 1. Required Payload Shape

`extract apply --input <file-or-stdin> --model <model-id>` accepts a JSON array of objects (or `{"items": [...]}`):

```json
[
  {
    "paper_id": "doi:10.1000/example",
    "source_basis": "abstract",
    "research_question": "How can LLM agents automate biomedical literature screening?",
    "method": "Two-stage retrieval and schema-constrained claim extraction pipeline",
    "dataset": "PubMed systematic review benchmark (12 topics)",
    "sample_size": "1,240 papers",
    "baseline": "Single-prompt GPT-4 and BM25",
    "main_finding": "Improves recall by 14% while reducing screening time",
    "limitation": "Evaluated on English abstracts only; no full-text entitlement integration",
    "relevance_to_project": "High — directly addresses schema-driven agent screening",
    "confidence": 0.78,
    "claims": [
      {
        "claim": "Schema-constrained extraction improves inter-rater consistency over free-form summaries.",
        "evidence": "Reports Cohen's kappa 0.81 vs 0.59 across 200 sampled papers.",
        "section": "abstract",
        "confidence": 0.78
      }
    ]
  }
]
```

## 2. Grounding & Missing-Field Rules

1. **Every field in `literature.yml -> extraction_schema` is mandatory** and must be a non-empty string.
2. **Never extrapolate beyond the provided text**:
   - If the abstract does not state sample size or baseline, write `"not_reported_in_abstract"`.
   - If `abstract` is `null` and you did not inspect OA full text, set `source_basis: "metadata_only"`,
     fill unobservable fields with `"not_reported_in_abstract"`, set `claims: []`, and set `confidence`
     between `0.1` and `0.3`.
3. **CLI Hard Rejections (Exit Code 2)**:
   - Unknown `paper_id` / `citekey` / `doi` not present in `data/papers.sqlite`.
   - Any missing or blank required field from `extraction_schema`.
   - Any claim specifying `section: "abstract"` on a paper whose `abstract` is `null` in SQLite.
   - Any `confidence` outside `[0.0, 1.0]`.

## 3. Confidence Calibration Rubric

| Range | Meaning |
| :--- | :--- |
| `0.85 – 1.00` | Full text inspected directly (`source_basis`: `"oa_full_text"`, `"institutional_full_text"`, or `"local_pdf"`) with explicit quantitative evidence. |
| `0.65 – 0.84` | Clear, unambiguous abstract reporting (`source_basis: "abstract"`), minor details omitted. |
| `0.40 – 0.64` | Partial or high-level abstract; several schema fields are `"not_reported_in_abstract"`. |
| `0.00 – 0.39` | Metadata-only or noisy/truncated text; must be prioritized for human verification. |
