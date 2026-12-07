"""Zero-dependency GraphML exporter compatible with Gephi and Cytoscape."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

from get_paper.models import CitationEdgeRecord, PaperRecord

GRAPHML_NS = "http://graphml.graphdrawing.org/xmlns"


@dataclass
class GraphNodeMetrics:
    paper: PaperRecord
    is_seed: bool
    depth: int
    in_degree: int
    out_degree: int
    betweenness: float
    recent_citation_rate: float
    role: str


NODE_KEYS = [
    ("d_citekey", "citekey", "string"),
    ("d_title", "title", "string"),
    ("d_year", "year", "int"),
    ("d_citations", "citation_count", "int"),
    ("d_doi", "doi", "string"),
    ("d_openalex_id", "openalex_id", "string"),
    ("d_is_seed", "is_seed", "boolean"),
    ("d_depth", "depth", "int"),
    ("d_in_degree", "in_degree", "int"),
    ("d_out_degree", "out_degree", "int"),
    ("d_betweenness", "betweenness", "double"),
    ("d_recent_rate", "recent_citation_rate", "double"),
    ("d_role", "role", "string"),
]

EDGE_KEYS = [
    ("e_source", "source", "string"),
    ("e_observed_at", "observed_at", "string"),
]


def _add_data(parent: ET.Element, key_id: str, value: str | int | float | bool | None) -> None:
    if value is None:
        return
    el = ET.SubElement(parent, "data", {"key": key_id})
    if isinstance(value, bool):
        el.text = "true" if value else "false"
    elif isinstance(value, float):
        el.text = f"{value:.6f}"
    else:
        el.text = str(value)


def export_graphml(
    nodes: list[GraphNodeMetrics],
    edges: list[CitationEdgeRecord],
    output_path: Path,
) -> Path:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    ET.register_namespace("", GRAPHML_NS)

    root = ET.Element(f"{{{GRAPHML_NS}}}graphml")
    for kid, name, attr_type in NODE_KEYS:
        ET.SubElement(
            root,
            "key",
            {"id": kid, "for": "node", "attr.name": name, "attr.type": attr_type},
        )
    for kid, name, attr_type in EDGE_KEYS:
        ET.SubElement(
            root,
            "key",
            {"id": kid, "for": "edge", "attr.name": name, "attr.type": attr_type},
        )

    graph_el = ET.SubElement(root, "graph", {"id": "citation_graph", "edgedefault": "directed"})

    node_ids = set()
    for nm in sorted(nodes, key=lambda n: n.paper.id):
        p = nm.paper
        node_ids.add(p.id)
        n_el = ET.SubElement(graph_el, "node", {"id": p.id})
        _add_data(n_el, "d_citekey", p.citekey or p.id)
        _add_data(n_el, "d_title", p.title)
        _add_data(n_el, "d_year", p.publication_year or 0)
        _add_data(n_el, "d_citations", p.citation_count or 0)
        _add_data(n_el, "d_doi", p.get_identifier("doi") or "")
        _add_data(n_el, "d_openalex_id", p.get_identifier("openalex_id") or "")
        _add_data(n_el, "d_is_seed", nm.is_seed)
        _add_data(n_el, "d_depth", nm.depth)
        _add_data(n_el, "d_in_degree", nm.in_degree)
        _add_data(n_el, "d_out_degree", nm.out_degree)
        _add_data(n_el, "d_betweenness", nm.betweenness)
        _add_data(n_el, "d_recent_rate", nm.recent_citation_rate)
        _add_data(n_el, "d_role", nm.role)

    for idx, edge in enumerate(sorted(edges, key=lambda e: (e.citing_paper_id, e.cited_paper_id))):
        if edge.citing_paper_id not in node_ids or edge.cited_paper_id not in node_ids:
            continue
        e_el = ET.SubElement(
            graph_el,
            "edge",
            {
                "id": f"e{idx}",
                "source": edge.citing_paper_id,
                "target": edge.cited_paper_id,
            },
        )
        _add_data(e_el, "e_source", edge.source)
        _add_data(e_el, "e_observed_at", edge.observed_at)

    tree = ET.ElementTree(root)
    ET.indent(tree, space="  ")
    tree.write(output_path, encoding="utf-8", xml_declaration=True)
    return output_path
