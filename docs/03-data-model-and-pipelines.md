# 03. 数据模型与核心流水线

[← 上一篇：系统架构与仓库组织](./02-system-architecture.md) | [返回总览](./README.md) | [下一篇：数据源、API 限额与调度缓存 →](./04-data-sources-and-elsevier-api.md)

---

## 1. 本地状态库设计（SQLite Schema）

本地原型阶段推荐使用 **SQLite**（单文件、零运维、支持完整关系查询与事务）。以下 Schema 明确表达了七项核心设计原则：
1. 一篇 `paper` 可关联多个来自不同数据源的 `identifier`；
2. 作者与机构作为独立实体管理，便于消歧与合作网络分析；
3. 引用关系建模为带来源与时间戳的有向边；
4. `sync_runs` 与 `api_usage` 完整记录同步过程与配额消耗；
5. `extractions` 与 `papers` 解耦，允许针对同一篇论文运行多个 Schema 或多代模型；
6. 显式保留 `confidence` 与 `reviewed_by_human`，隔离机器推断与人工定论。

```sql
CREATE TABLE papers (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  abstract TEXT,
  publication_year INTEGER,
  source_title TEXT,
  document_type TEXT,
  citation_count INTEGER,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

CREATE TABLE paper_identifiers (
  paper_id TEXT NOT NULL,
  id_type TEXT NOT NULL,          -- doi, scopus_id, eid, pii, pubmed_id, openalex_id...
  id_value TEXT NOT NULL,
  source TEXT NOT NULL,
  PRIMARY KEY (id_type, id_value),
  FOREIGN KEY (paper_id) REFERENCES papers(id)
);

CREATE TABLE authors (
  id TEXT PRIMARY KEY,
  display_name TEXT NOT NULL,
  orcid TEXT,
  scopus_author_id TEXT
);

CREATE TABLE affiliations (
  id TEXT PRIMARY KEY,
  display_name TEXT NOT NULL,
  country TEXT,
  scopus_affiliation_id TEXT
);

CREATE TABLE paper_authors (
  paper_id TEXT NOT NULL,
  author_id TEXT NOT NULL,
  affiliation_id TEXT,
  author_order INTEGER,
  PRIMARY KEY (paper_id, author_id),
  FOREIGN KEY (paper_id) REFERENCES papers(id),
  FOREIGN KEY (author_id) REFERENCES authors(id),
  FOREIGN KEY (affiliation_id) REFERENCES affiliations(id)
);

CREATE TABLE citation_edges (
  citing_paper_id TEXT NOT NULL,
  cited_paper_id TEXT NOT NULL,
  source TEXT NOT NULL,
  observed_at TEXT NOT NULL,
  PRIMARY KEY (citing_paper_id, cited_paper_id, source),
  FOREIGN KEY (citing_paper_id) REFERENCES papers(id),
  FOREIGN KEY (cited_paper_id) REFERENCES papers(id)
);

CREATE TABLE sync_runs (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  source TEXT NOT NULL,
  query TEXT NOT NULL,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  status TEXT NOT NULL            -- running, succeeded, partial, failed
);

CREATE TABLE api_usage (
  run_id TEXT NOT NULL,
  api_name TEXT NOT NULL,
  request_count INTEGER NOT NULL,
  quota_limit INTEGER,
  quota_remaining INTEGER,
  quota_reset_epoch INTEGER,
  FOREIGN KEY (run_id) REFERENCES sync_runs(id)
);

CREATE TABLE extractions (
  id TEXT PRIMARY KEY,
  paper_id TEXT NOT NULL,
  schema_name TEXT NOT NULL,
  model TEXT NOT NULL,
  content_json TEXT NOT NULL,
  confidence REAL,
  reviewed_by_human INTEGER DEFAULT 0,
  created_at TEXT NOT NULL,
  FOREIGN KEY (paper_id) REFERENCES papers(id)
);
```

---

## 2. 第一道硬问题：跨源身份解析与去重（Deduplication）

检索本身相对容易，真正容易把文献库污染的环节是**跨源去重**。同一篇论文在不同平台可能拥有完全不同的标识与表现形式：
- **多标识符**：DOI、Scopus ID、EID、PubMed ID、PII、OpenAlex ID、arXiv ID、出版商 URL、预印本 URL、机构知识库 URL；
- **元数据漂移**：标题大小写/标点差异、作者姓名缩写形式不同、Online First 与正式刊出年份相差 1 年。

一旦身份解析（Identity Resolution）出错，后续的引用图、阅读队列、综述矩阵都会出现重复节点和统计失真。

### 务实的五级去重策略（规则优先，模型辅助，人工兜底）

| 优先级 | 匹配依据 | 处理说明 |
| :--- | :--- | :--- |
| **P1** | **标准 DOI** | 统一小写、去除 `https://doi.org/` 等 URL 前缀和首尾空白，作为首选主键。 |
| **P2** | **源数据库稳定 ID** | 依次匹配 `scopus_id`、`eid`、`pubmed_id`、`pii`、`openalex_id` 等强标识。 |
| **P3** | **归一化指纹** | 归一化标题（去标点/转小写/去多余空格） + 出版年份（可允许 ±1 年容错检查） + 第一作者姓氏。 |
| **P4** | **语义与集合相似度** | 标题向量相似度 + 作者集合 Jaccard 相似度（用于捕获预印本与正式版、轻微改名论文）。 |
| **P5** | **人工确认队列** | 对落在模糊阈值区间的候选重复项，标记为 `needs_review`，交由研究者确认合并。 |

### 参考实现逻辑

```python
def resolve_paper_identity(record: dict) -> str:
    doi = normalize_doi(record.get("doi"))
    if doi:
        return f"doi:{doi}"

    for key in ["scopus_id", "eid", "pubmed_id", "pii", "openalex_id"]:
        value = record.get(key)
        if value:
            return f"{key}:{value}"

    fingerprint = make_title_author_year_fingerprint(record)
    return f"fingerprint:{fingerprint}"
```

> **工程提示**：合并重复条目时不要丢弃次要来源的 ID，应将所有来源的 ID 统一写入 `paper_identifiers` 表，并按数据源可信度优先级合并摘要、被引数等字段。

---

## 3. 结构化抽取与综述矩阵（Structured Extraction）

不要让 Agent 仅仅输出“每篇论文一段自由文本总结”。自由总结虽然看起来有用，但难以横向比较、归类和进入下游工程流程。

**真正有价值的是按固定 Schema 进行结构化抽取**，将非结构化论文转化为可比较的证据对象：

```json
{
  "research_question": "How can LLM agents automate literature screening and synthesis?",
  "method": "Multi-agent retrieval and structured extraction pipeline",
  "dataset": "PubMed & Scopus biomedical review benchmark",
  "sample_size": "1,240 papers across 12 review topics",
  "task": "Literature screening and claim extraction",
  "baseline": "Single-prompt GPT-4 and BM25 ranking",
  "main_finding": "Improves recall by 14% while reducing screening time",
  "limitation": "Weak evaluation on non-English papers; relies on abstracts only",
  "future_work": "Integrate full-text entitlement checks and citation graphs",
  "relevance_to_project": "High",
  "claims": [
    {
      "claim": "Structured schema extraction outperforms free-form summaries in inter-rater consistency.",
      "evidence": "Table 3 reports Cohen's kappa 0.81 vs 0.59 on 200 sampled papers.",
      "section": "abstract",
      "confidence": 0.73
    }
  ]
}
```

抽取结果写入 `extractions` 表后，系统即可自动派生**综述矩阵（`review_matrix.csv`）**：

| Paper | Method | Dataset | Main Finding | Limitation | Relevance | Reviewed |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| Paper A | Retrieval agent | Literature corpus | Improves recall | Weak evaluation | High | No |
| Paper B | Multi-agent reading | Biomedical papers | Better extraction | Small sample | Medium | Yes |

研究者只需在矩阵中核查低置信度单元格并人工修正，系统即可将人工校验结果回写并保留在版本历史中。

---

## 4. 种子驱动的引用图构建（Seed-Based Citation Graph）

不应试图把整个学科的完整引用网络全量抓取下来，原因有三：
1. **配额受限**：全量展开呈指数级爆炸，迅速耗尽 API 配额；
2. **合规风险**：学术 API 使用政策通常要求聚焦具体研究范围，禁止无边界镜像数据库；
3. **信噪比低**：过大的全局图谱反而稀释了当前研究问题的关键脉络。

### 推荐策略：有限深度种子扩展

先由研究者或初筛规则选定一批 **Seed Papers**（高相关、高被引、领域综述或奠基性论文），再按严格边界展开局部引用网络：

```yaml
citation_graph:
  seeds:
    - doi: "10.xxxx/example"
    - scopus_id: "123456789"
  direction:
    - references
    - cited_by
  max_depth: 2
  max_nodes: 1000
  stop_rules:
    - out_of_scope_topic
    - quota_low
    - too_old
```

### 图谱分析与阅读决策转化

构建局部图谱并导出 `.graphml` 后，可通过图指标直接指导阅读策略：

| 图谱特征 | 潜在研究含义 | Agent 输出建议 |
| :--- | :--- | :--- |
| **高入度节点** | 领域奠基或经典工作 | 标为 `must-read` / 背景必引 |
| **近期高增长节点** | 新兴热点或突破方法 | 纳入本周优先精读队列 |
| **高介数中心性 / 跨社区桥接节点** | 连接不同子方向的桥梁文献 | 重点阅读，梳理技术脉络交汇点 |
| **小众高语义相关节点** | 被少数论文引用但切中问题核心的技术线索 | 防止被“高被引偏置”埋没，单独高亮 |
| **高密度作者/机构聚落** | 领域核心研究团队 | 追踪该团队后续产出与合作网络 |

最终由 Agent 将图结构转化为可执行的阅读分层：**先读哪些、哪些只需扫摘要、哪些必须核查全文权限、哪些适合放进 Related Work、哪些仅作背景引用**。

---

## 5. 多维研究资产输出体系

文献 Agent 的输出绝不应止步于一份“综述草稿”，而应是一套面向不同研究环节的**派生资产集合**：

| 输出文件 | 用途与价值 |
| :--- | :--- |
| `outputs/reading_queue.md` | 综合相关性、年份、被引数、文献类型生成的分级阅读清单，附带推荐理由。 |
| `outputs/review_matrix.csv` | 按方法、数据、结论、局限、相关性对齐的结构化对比表，支持 Excel/Pandas 分析。 |
| `graphs/citation_graph.graphml` | 标准图格式，可直接导入 Gephi / Cytoscape 进行可视化与社区发现。 |
| `bibtex/references.bib` | 清洗与去重后的标准 BibTeX，可直接接入 LaTeX / Typst / 写作系统。 |
| `outputs/weekly_digest.md` | 定时同步生成的每周新增文献速递与热点变化。 |
| `outputs/claims.json` | 带来源章节与置信度的结构化核心主张库，供后续证据核查。 |
| `outputs/gaps.md` | 自动梳理当前文献集中的研究空白、结论冲突与可探索问题。 |
| `outputs/related_work_draft.md` | 逐句绑定引用来源（Citation-grounded）的 Related Work 初稿。 |
| `outputs/changes.md` | 本次同步相较上次的新增、更新、排除与失败明细。 |
