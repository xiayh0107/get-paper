"""Source connector plugin architecture and OpenAlex implementation."""

from get_paper.connectors.base import (
    RawRecordBatch,
    SourceConnector,
    evaluate_entitlement,
)
from get_paper.connectors.openalex import (
    OpenAlexConnector,
    normalize_doi,
    reconstruct_abstract,
    strip_openalex_prefix,
)

__all__ = [
    "OpenAlexConnector",
    "RawRecordBatch",
    "SourceConnector",
    "evaluate_entitlement",
    "normalize_doi",
    "reconstruct_abstract",
    "strip_openalex_prefix",
]
