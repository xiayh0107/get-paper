# 02. 系统架构与仓库组织

[← 上一篇：范式演进与核心理念](./01-vision-and-paradigm.md) | [返回总览](./README.md) | [下一篇：数据模型与核心流水线 →](./03-data-model-and-pipelines.md)

---

## 1. 总体分层架构

Literature as Code 应采用清晰的五层解耦架构，将**声明式配置**、**数据源适配**、**配额调度与缓存**、**本地状态存储**和**Agent 分析输出**分离，避免将具体 API 逻辑与上层研究工作流硬编码在一起。

```mermaid
flowchart TB
    L1["1. 声明式研究配置层<br/>literature.yml / policy_profile"]
    L2["2. 编排与 CLI 控制层<br/>lit CLI / Agent Skill (Plan · Execute · Interpret · Calibrate)"]
    L3["3. Source Connector 与调度层<br/>Unified Connectors + Quota Scheduler + Entitlement Layer + Multi-tier Cache"]
    L4["4. 本地状态与审计存储层<br/>SQLite (papers / authors / citations / extractions / sync_runs / api_usage)"]
    L5["5. 版本化研究资产输出层<br/>reading_queue.md · review_matrix.csv · graphml · references.bib · Git Diff"]

    L1 --> L2
    L2 --> L3
    L3 --> L4
    L4 --> L2
    L4 --> L5
    L5 -.->|"人工修正与配置迭代"| L1
```

### 各层职责边界

1. **声明式研究配置层**：定义研究问题、检索源、查询条件、同步策略、排序权重、抽取 Schema 及合规策略（`policy_profile`）。
2. **编排与 CLI 控制层**：确定性任务（抓取、分页、去重、入库、导出）由本地 CLI/脚本执行；非确定性语义任务（检索词建议、结构化抽取、阅读建议、冲突检测）由 Agent 按固定 Schema 介入。
3. **Source Connector 与调度层**：屏蔽各学术平台 API 差异，统一输出标准化对象，并内置限流、配额追踪、权限校验与多级缓存。
4. **本地状态与审计存储层**：以本地 SQLite 作为事实来源（Single Source of Truth），区分“原始外部数据”、“机器抽取结果”和“人工确认状态”，并完整记录每次运行的审计日志。
5. **版本化研究资产输出层**：生成可供阅读、绘图、引用和写作的多种纯文本/标准格式文件，纳入 Git 管理，通过 Diff 观察研究演进。

---

## 2. Source Connector 插件化架构

不同学科与场景所需的数据源差异极大（如工程领域关注 Engineering Village、生物医学关注 PubMed/Embase、开放科研依赖 OpenAlex/Semantic Scholar、全文挖掘涉及 ScienceDirect）。因此，系统必须采用 **Connector 架构**：

```text
Source Connector
├── OpenAlexConnector            # 开放元数据、作者/机构实体、引用关系（推荐优先接入）
├── PubMedConnector              # 生物医学文献索引与摘要
├── SemanticScholarConnector     # 计算机/跨学科语义检索与引用上下文
├── CrossrefConnector            # DOI 解析与出版元数据权威校验
├── ScopusConnector              # 摘要与引文库、作者/机构画像、期刊指标
├── ScienceDirectConnector       # 全文检索、Article/Object Retrieval、Entitlement 检查
├── EngineeringVillageConnector  # 工程领域专业索引
└── EmbaseConnector              # 生物医学与药学专业索引
```

### Connector 统一契约

每个 Connector 只需对外暴露标准化能力，上层工作流不关心具体厂商的字段命名或分页细节：
- `search(query, filters, cursor/page) -> RawRecordBatch`
- `normalize(raw_record) -> StandardPaper / Author / Affiliation`
- `get_citations(paper_id, direction) -> List[CitationEdge]`（视数据源能力可选）
- `check_entitlement(paper_id, context) -> EntitlementStatus`（视数据源能力可选）
- `fetch_full_text(paper_id, policy_profile) -> FullTextPayload | Denied`（仅在授权合规时启用）

---

## 3. 核心领域对象模型

最小可用系统围绕以下 **10 个核心对象**运转：

| 对象 | 含义与作用 |
| :--- | :--- |
| **`Project`** | 一个独立的研究项目，对应一份 `literature.yml` 和独立状态仓库。 |
| **`Source`** | 外部数据源实例配置（如 `openalex`、`scopus`、`science_direct`）及其鉴权/配额配置。 |
| **`Query`** | 面向特定数据源的结构化检索条件、时间范围与文献类型过滤规则。 |
| **`Paper`** | 跨源去重与标准化后的统一论文实体，可关联多个外部标识符（DOI/EID/PII/PMID 等）。 |
| **`Author`** | 独立作者实体，关联 ORCID、Scopus Author ID 等外部标识。 |
| **`Affiliation`** | 独立机构实体，支持按团队、机构和国家维度聚合分析。 |
| **`CitationEdge`** | 有向引用边（`citing_paper_id -> cited_paper_id`），标注数据来源与观测时间。 |
| **`Extraction`** | Agent 基于指定 Schema 从论文中抽取的结构化信息，包含模型版本、置信度与人工审核标记。 |
| **`Run`** | **最关键对象**——一次同步、抽取或建图任务的完整运行审计记录。 |
| **`Output`** | 由状态库派生出的研究资产（阅读队列、综述矩阵、引用图、BibTeX、周报等）。 |

### 为什么 `Run` 是最重要的对象？

传统文献管理软件只保存“结果快照”，而 Agent 文献系统必须完整记录**“过程（Process）”**。每一次 `Run` 至少应记录：
- 使用了哪个配置版本与哪些原始 Query；
- 调用了哪些 API 接口、发起了多少次请求、消耗及剩余多少 Quota；
- 本次新增了哪些论文、更新了哪些字段、排除了哪些候选条目及理由；
- 哪些网络请求失败或触发了限流/配额降级；
- 哪些论文因权限不足未能获取全文；
- 哪些结构化抽取结果是机器新生成的、哪些判断经过了人工确认。

缺少 `Run` 的审计记录，Agent 产出的任何研究结论都无法复现和追责。

---

## 4. Git 版本化的研究仓库结构

当文献工作流变成“声明式配置 + 确定性输出”，Git 会自然重新成为文献管理的核心基础设施。一个典型的项目目录如下：

```text
agent-literature-review/
├── literature.yml                 # 声明式研究意图与策略配置
├── data/
│   ├── papers.sqlite              # 本地主状态库（元数据、引用边、抽取、运行日志）
│   └── cache/                     # 受政策与 TTL 控制的 API 响应缓存（建议 .gitignore 敏感全文）
├── outputs/
│   ├── reading_queue.md           # 分层阅读队列（精读/速览/跳过/待查权限）
│   ├── review_matrix.csv          # 结构化综述比较矩阵
│   ├── weekly_digest.md           # 每周增量动态摘要
│   ├── related_work_draft.md      # 标注证据出处的 Related Work 草稿
│   ├── claims.json                # 结构化论文核心主张与证据
│   ├── gaps.md                    # 文献空白、争议与潜在研究问题
│   └── changes.md                 # 本次同步相对上次的变更报告
├── bibtex/
│   └── references.bib             # 可直接导入 LaTeX/写作系统的标准引用文件
├── graphs/
│   └── citation_graph.graphml     # 可导入 Gephi/Cytoscape 的引用网络图文件
└── runs/
    ├── 2026-06-01-sync.json       # 每次同步的结构化审计日志
    └── 2026-06-08-sync.json
```

### Git Diff 带来的研究范式升级

每次执行定时同步并提交后，通过 `git diff` 可以清晰看见研究空间的动态演化：
- 新增了哪些论文、移除了哪些不相关条目；
- 关键论文的被引次数发生了怎样的增长；
- 哪些论文从 `unread` 升级为 `must-read`；
- 哪些机器抽取结果被研究者人工修正；
- 检索式（Query）是如何随着理解加深而迭代的；
- 本次运行是否存在 API 失败或权限变化。

文献综述由此从“一次性手工快照”转变为**持续演化的研究仓库**。
