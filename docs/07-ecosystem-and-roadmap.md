# 07. 开源生态评估与落地路线图

[← 上一篇：CLI 规范与声明式工作流](./06-cli-and-workflow-spec.md) | [返回总览](./README.md)

---

## 1. 现状定位：架构蓝图而非已发布开源项目

需要明确的一点是：**Literature as Code 原文属于概念架构与工程蓝图**，文中的 `lit init / sync / queue` 命令及 YAML 配置均为概念伪代码，**目前并没有与之直接配套的官方/同名 Skill 或 MCP 项目**。

但将整套架构拆解为三层后，开源社区各层的成熟度呈现出明显分化：

| 架构层级 | 开源生态现状 | 代表性工具 / MCP 方向 | 关键短板 |
| :--- | :--- | :--- | :--- |
| **数据源连接层（MCP）** | **较为成熟**，覆盖主流开放库与本地软件 | • **开放学术库**：`openalex-mcp`、`semantic-scholar-mcp`、`crossref-mcp`、`arxiv-mcp-server`<br>• **生物医学**：`pubmed-mcp-server`、`biorxiv-mcp-server`<br>• **本地文献库桥接**：`zotero-mcp`（读写本地 Zotero）<br>• **聚合检索**：`paper-search-mcp`（封装多个学术源） | 大多是**无状态**的单次检索与拉取工具，不维护长期研究状态 |
| **Elsevier / Scopus 专项** | **现成 MCP 较少**，以 Python SDK 为主 | Elsevier 官方未发布 MCP；社区主要使用 **`pybliometrics`**（Python 库）封装 Scopus / ScienceDirect API | 强依赖机构 IP、Institutional Token、配额与授权策略，通用 MCP 难以开箱即用 |
| **状态、去重、调度与审计层** | **基本空白** | 尚无开箱即用的通用 Skill/MCP 打包方案 | 原文最具工程价值的部分——`sync_runs` 审计、跨源 DOI/ID 去重、Quota-aware 调度、`reviewed_by_human` 校验与 Git diff 追踪——需自行实现 |

---

## 2. 务实的工程落地策略

如果要真正把这套工作流落到日常科研或团队工程中，建议采用以下两条更务实的架构决策，避开早期过度复杂化：

### 策略一：数据源优先选择 OpenAlex + PubMed / Semantic Scholar，而非一上来硬磕 Elsevier
- **首选开放数据源**：OpenAlex 的论文元数据、作者/机构实体和完整引用关系完全开放，且没有严格的机构 IP 绑定限制，在构建种子引用图和执行每周增量同步时比 Scopus 顺畅得多；生物医学领域叠加 PubMed，计算机与跨学科叠加 Semantic Scholar / Crossref。
- **按需扩展商业源**：只有在确实需要 Scopus 专属期刊指标或 ScienceDirect 授权全文权限时，再通过 Python 的 `pybliometrics` 或自定义 Connector 接入 Elsevier API。

### 策略二：用“确定性本地 CLI + 轻量级 Agent Skill”代替纯 MCP 编排
- **为何不纯靠 MCP**：MCP 协议非常适合单次无状态工具调用，但不适合承担长期的 SQLite 状态管理、断点续传、复杂跨源去重、指数退避重试和配额水位调度——这些事情交给大模型通过 MCP 反复多轮调用不仅昂贵，还容易出现漏页和状态不一致。
- **推荐分工模式**：
  1. **本地确定性 CLI（Python）**：负责 `init / sync / deduplicate / quota-schedule / export CSV & BibTeX & GraphML / audit runs` 等一切可确定性验证的工程步骤；
  2. **轻量级 Agent Skill**：只负责规范 Agent 在何时调用哪个 CLI 子命令、如何帮研究者优化检索式、如何按固定 JSON Schema 输出结构化抽取结果，以及如何引导研究者完成人工复核（`reviewed_by_human`）。

---

## 3. 四阶段 MVP 演进路线图

**核心原则：绝不在第一天就做“全自动写综述”**，因为那会把项目直接推向最脆弱、幻觉风险最高的区域。应先跑通数据、状态、权限和审计，再逐步叠加智能层。

```mermaid
flowchart LR
    P1["Phase 1<br/>元数据与审计闭环"] --> P2["Phase 2<br/>阅读队列与综述矩阵"]
    P2 --> P3["Phase 3<br/>局部引用图谱"]
    P3 --> P4["Phase 4<br/>持续监控与团队协作"]
```

### Phase 1：元数据同步与审计闭环（核心基座）
- **目标**：不碰全文、不写综述，先稳定可靠地拉取并沉淀结构化元数据。
- **交付能力**：
  - `literature.yml` 配置解析；
  - 首个高可用 Connector（推荐先做 OpenAlex / Crossref / PubMed，再预留 Scopus 接口）；
  - 分页拉取与 Quota/Rate-limit 记录（`sync_runs` + `api_usage`）；
  - 五级规则优先的跨源去重并入库 SQLite；
  - 导出清洗后的 `bibtex/references.bib` 与 `outputs/changes.md`。

### Phase 2：阅读队列与结构化综述矩阵
- **目标**：把论文摘要转化为可排序、可横向对比的结构化研究证据。
- **交付能力**：
  - 基于相关性、年份、被引数、文献类型的多信号排序，生成 `outputs/reading_queue.md`；
  - 接入 Agent Skill 按固定 `extraction_schema` 抽取研究问题、方法、数据集、结论、局限与带置信度的 `claims`；
  - 导出 `outputs/review_matrix.csv` 与 `outputs/claims.json`；
  - 支持人工修正回写，持久化 `reviewed_by_human` 标记。

### Phase 3：种子驱动的局部引用图谱
- **目标**：突破关键词检索局限，借助引用网络发现奠基文献、桥梁文献与隐蔽线索。
- **交付能力**：
  - 从用户确认的 Seed Papers 出发执行有限深度（如 `max_depth: 2`、`max_nodes: 1000`）扩展；
  - 将 `references` 与 `cited_by` 边写入 `citation_edges`；
  - 计算入度、近期增长、跨社区桥接等指标并导出 `graphs/citation_graph.graphml`；
  - 基于图谱结构反哺阅读队列推荐。

### Phase 4：周期监控、合规全文与多人协作
- **目标**：让研究仓库持续自动演化，并支持课题组协同评审。
- **交付能力**：
  - 定时同步（`lit watch --weekly`）与增量周报 `outputs/weekly_digest.md`；
  - 接入 Git 自动化提交与 Diff 审阅流程；
  - 在需要时接入 ScienceDirect / `pybliometrics` 与完整的 Entitlement Layer、`policy_profile` 护栏；
  - 多人协作 Review 与人工审核流。

---

## 4. 参考资料（Elsevier 官方文档）

1. Elsevier Developer Portal — Use Cases: https://dev.elsevier.com/use_cases.html
2. Elsevier Developer Portal — Default API Key Settings: https://dev.elsevier.com/api_key_settings.html
3. Elsevier Developer Portal — Support FAQ: https://dev.elsevier.com/support.html
4. Elsevier Developer Portal — Scopus APIs: https://dev.elsevier.com/sc_apis.html
5. Elsevier Developer Portal — Scopus API Specification: https://dev.elsevier.com/sc_api_spec.html
6. Elsevier Developer Portal — ScienceDirect APIs: https://dev.elsevier.com/sd_apis.html
7. Elsevier Developer Portal — ScienceDirect API Specification: https://dev.elsevier.com/sd_api_spec.html
8. Elsevier Developer Portal — ScienceDirect Text Mining Use Case: https://dev.elsevier.com/text_mining.html
9. Elsevier Developer Portal — Scopus Academic Research Use Case: https://dev.elsevier.com/academic_research_scopus.html
