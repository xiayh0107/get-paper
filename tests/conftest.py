"""Shared test fixtures with realistic OpenAlex Works API responses."""

from __future__ import annotations

from typing import Any


def make_openalex_work(
    *,
    wid: str = "W1001",
    doi: str | None = "https://doi.org/10.1000/agent-review-1",
    title: str = "LLM Agents for Systematic Literature Review",
    abstract_inverted: dict[str, list[int]] | None = None,
    no_abstract: bool = False,
    year: int = 2024,
    venue: str = "Journal of Research Automation",
    doc_type: str = "article",
    citations: int = 42,
    is_oa: bool = True,
    oa_status: str = "gold",
    oa_url: str | None = "https://example.org/paper1.pdf",
    authors: list[tuple[str, str, str | None, str | None]] | None = None,
    referenced_works: list[str] | None = None,
    pmid: str | None = None,
) -> dict[str, Any]:
    if not no_abstract and abstract_inverted is None:
        abstract_inverted = {
            "Large": [0],
            "language": [1],
            "model": [2],
            "agents": [3],
            "automate": [4],
            "literature": [5],
            "screening": [6],
            "and": [7],
            "structured": [8],
            "evidence": [9],
            "extraction": [10],
            "with": [11],
            "high": [12],
            "recall.": [13],
        }

    author_tuples = authors or [
        ("A101", "Alice Smith", "https://orcid.org/0000-0001-2345-6789", "Westlake University"),
        ("A102", "Bob Zhang", None, "Westlake University"),
    ]
    authorships = []
    for aid, name, orcid, inst_name in author_tuples:
        insts = (
            [
                {
                    "id": f"https://openalex.org/I{aid}",
                    "display_name": inst_name,
                    "country_code": "CN",
                    "ror": "https://ror.org/000000000",
                }
            ]
            if inst_name
            else []
        )
        authorships.append(
            {
                "author": {
                    "id": f"https://openalex.org/{aid}",
                    "display_name": name,
                    "orcid": orcid,
                },
                "institutions": insts,
            }
        )

    ids_dict: dict[str, str] = {"openalex": f"https://openalex.org/{wid}"}
    if doi:
        ids_dict["doi"] = doi
    if pmid:
        ids_dict["pmid"] = f"https://pubmed.ncbi.nlm.nih.gov/{pmid}"

    return {
        "id": f"https://openalex.org/{wid}",
        "doi": doi,
        "ids": ids_dict,
        "display_name": title,
        "title": title,
        "publication_year": year,
        "type": doc_type,
        "cited_by_count": citations,
        "abstract_inverted_index": None if no_abstract else abstract_inverted,
        "primary_location": {
            "source": {"display_name": venue},
            "license": "cc-by" if is_oa else None,
            "pdf_url": oa_url if is_oa else None,
            "landing_page_url": doi or f"https://openalex.org/{wid}",
        },
        "open_access": {
            "is_oa": is_oa,
            "oa_status": oa_status if is_oa else "closed",
            "oa_url": oa_url if is_oa else None,
        },
        "authorships": authorships,
        "referenced_works": referenced_works or [],
    }
