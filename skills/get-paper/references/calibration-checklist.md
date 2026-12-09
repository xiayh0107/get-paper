# Calibration, Audit & Policy Guardrails Checklist

Use this reference during **Stage 4 (Calibrate)** to prevent the "looks complete" illusion
described in `docs/01-vision-and-paradigm.md` and `docs/05-compliance-entitlement-and-audit.md`.

## 1. Mandatory Uncertainty Disclosure

After running `get-paper audit --project-dir <dir> --json`, explicitly communicate these four figures
to the researcher:

1. **Truncation / Recall Scope**: Check the latest `sync` run's `warnings` and `metrics.remote_total_hits`
   vs `metrics.fetched`. Never imply exhaustive domain coverage if results were truncated at
   `max_new_records_per_run`.
2. **Abstract & Full-Text Coverage Gaps**: Report `corpus.missing_abstract_papers` and the count of
   `check_entitlement` papers in `reading_queue`. If `missing_abstract_papers > 0` and
   `get-paper enrich --fill-ids --requeue` has not been run yet, run it first so PubMed / bioRxiv /
   Crossref / S2 backfill can rescue publisher-omitted abstracts before finalizing the queue.
3. **Human Review Ratio**: Report `extractions.human_reviewed` vs `extractions.total_extracted_papers`,
   and list all items in `extractions.low_confidence_unreviewed` (`confidence < 0.7`).
4. **Fuzzy Duplicate Queue**: Report `deduplication.pending_review_count`. Run
   `get-paper dedup list --json` and ask the researcher before executing `dedup merge <id>` or
   `dedup distinct <id>`.

## 2. Human Review Round-Trip

Instruct the researcher that they can edit `outputs/review_matrix.csv` directly in Excel, Numbers,
or any text editor, correct cells or flip `reviewed_by_human` to `yes`, and run:

```bash
get-paper extract import-csv --project-dir <dir>
```

This persists their edits into `data/papers.sqlite`, marks `reviewed_by_human = 1`, and refreshes
`outputs/review_matrix.csv` and `outputs/claims.json` cleanly for `git diff`.

## 3. Compliance & Policy Guardrails (`policy_profile`)

Respect `literature.yml -> policy_profile` at all times:
- If `public_display: false`, warn the user before publishing raw scraped metadata or tables to a
  public website.
- If `allow_full_text_mining: oa_only`, only inspect full text when `entitlement.can_mine_text` is
  `true` (Open Access with explicit `oa_url`, official NCBI PMC / Europe PMC JATS XML, or
  user-supplied local PDFs).
- If `allow_full_text_mining: entitlement_required`, institutional subscription APIs (e.g. Elsevier
  ScienceDirect, Wiley TDM, Springer Nature TDM via `~/.config/get-paper/config.toml`) and
  low-frequency browser downloads via the user's configured browser (e.g. Microsoft Edge) are
  permitted strictly for academic non-commercial research; store retrieved text only in gitignored
  `data/fulltext/` and never redistribute raw full text.
- Never bypass paywalls or publisher access controls.
- If `attribution_required: true`, preserve DOI links and BibTeX attribution in all derived drafts.
