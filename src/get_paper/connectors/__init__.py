"""Source connector plugin architecture and OpenAlex implementation."""

from get_paper.connectors.base import (
    RawRecordBatch,
    SourceConnector,
    evaluate_entitlement,
)
from get_paper.connectors.elsevier import (
    ELSEVIER_BASE_URL,
    ElsevierConnector,
    FullTextFetchResult,
)
from get_paper.connectors.fulltext import EuropePMCConnector, NCBIPMCConnector
from get_paper.connectors.openalex import (
    OpenAlexConnector,
    normalize_doi,
    normalize_pmcid,
    reconstruct_abstract,
    strip_openalex_prefix,
)
from get_paper.connectors.pubmed import PUBMED_BASE_URL, PubMedConnector, normalize_pmid
from get_paper.connectors.springer import SPRINGER_BASE_URL, SpringerNatureConnector
from get_paper.connectors.wiley import WILEY_TDM_BASE_URL, WileyTDMConnector

__all__ = [
    "ELSEVIER_BASE_URL",
    "ElsevierConnector",
    "EuropePMCConnector",
    "FullTextFetchResult",
    "NCBIPMCConnector",
    "OpenAlexConnector",
    "PUBMED_BASE_URL",
    "PubMedConnector",
    "RawRecordBatch",
    "SPRINGER_BASE_URL",
    "SourceConnector",
    "SpringerNatureConnector",
    "WILEY_TDM_BASE_URL",
    "WileyTDMConnector",
    "evaluate_entitlement",
    "normalize_doi",
    "normalize_pmcid",
    "normalize_pmid",
    "reconstruct_abstract",
    "strip_openalex_prefix",
]
