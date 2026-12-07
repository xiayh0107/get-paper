# 06. CLI 规范与声明式工作流

[← 上一篇：权限、合规与审计边界](./05-compliance-entitlement-and-audit.md) | [返回总览](./README.md) | [下一篇：开源生态评估与落地路线图 →](./07-ecosystem-and-roadmap.md)

---

## 1. 最小可用 CLI 设计（`lit`）

不建议一开始就开发重型 Web 平台。Literature as Code 的最小可用形态应当是一个**确定性的本地 CLI**，既方便研究者手动运行，也方便 AI Agent 通过命令或 Skill 安全调用。

### 核心命令集

| 命令 | 功能说明 | 典型示例 |
| :--- | :--- | :--- |
| `lit init <project>` | 初始化研究仓库、目录结构、空 SQLite 库及 `literature.yml` 模板 | `lit init llm-agents-literature-review` |
| `lit search <query>` | 临时试探性检索（用于调试检索式与估算命中量，记录配额） | `lit search "LLM agents literature review" --source scopus --since 2020` |
| `lit sync` | 按 `literature.yml` 执行多源分页拉取、去重、入库并生成同步审计报告 | `lit sync` |
| `lit queue` | 综合相关性、年份、被引次数与文献类型生成分级阅读队列 | `lit queue --top 30` |
| `lit graph` | 从指定种子论文出发执行有限深度引用图扩展并导出 `.graphml` | `lit graph --seed 10.1016/example --depth 2 --max-nodes 1000` |
| `lit extract` | 按指定 Schema 对队列内论文执行结构化信息抽取并生成综述矩阵 | `lit extract --from outputs/reading_queue.md --schema method,dataset,finding,limitation` |
| `lit review` | 基于已抽取且带引用溯源的结构化证据生成综述草稿或空白分析 | `lit review --output outputs/review.md` |
| `lit watch` | 按周期（如每周）自动复跑同步与变更对比，输出 `weekly_digest.md` | `lit watch --weekly` |

> **备注**：上述 `lit` 命令在原始蓝图文章中属于概念接口规范，实际工程落地时可直接基于 Python（如 `typer` / `click` + `sqlite3` + `pyyaml`）实现，详见 [07-ecosystem-and-roadmap.md](./07-ecosystem-and-roadmap.md)。

---

## 2. 声明式配置文件规范（`literature.yml`）

`literature.yml` 是整个研究项目的“单一配置入口”，完整表达研究问题、数据源查询、同步与配额约束、排序信号、抽取 Schema、引用图边界、合规策略和输出目标：

```yaml
project: "agentic-literature-review"

question: >
  Large language model agents are beginning to assist literature search,
  reading, citation tracking, and review writing. What are the major methods,
  system patterns, and limitations?

policy_profile:
  use_case: "academic_research"
  public_display: false
  retain_original_dataset: archival_only
  allow_full_text_mining: entitlement_required
  commercial_use: false
  attribution_required: true

sources:
  openalex:
    enabled: true
    query: '"LLM agent" "literature review"'
    since: 2020

  scopus:
    enabled: true
    query: 'TITLE-ABS-KEY("LLM agent" AND "literature review")'
    since: 2020
    document_types:
      - article
      - review

  science_direct:
    enabled: true
    query: '"AI agent" AND "literature review"'
    full_text: entitlement_only

sync:
  schedule: weekly
  max_new_records_per_run: 200
  respect_api_quota: true

ranking:
  signals:
    - citation_count
    - recency
    - review_article
    - semantic_relevance

extraction_schema:
  - research_question
  - method
  - dataset
  - sample_size
  - baseline
  - main_finding
  - limitation
  - relevance_to_project

citation_graph:
  seeds:
    - doi: "10.xxxx/example"
  direction:
    - references
    - cited_by
  max_depth: 2
  max_nodes: 1000
  stop_rules:
    - out_of_scope_topic
    - quota_low
    - too_old

outputs:
  - outputs/reading_queue.md
  - outputs/review_matrix.csv
  - graphs/citation_graph.graphml
  - bibtex/references.bib
  - outputs/weekly_digest.md
```

---

## 3. 端到端 7 步标准运行流程

以研究主题 **“LLM agents for literature review”** 为例，一套完整的最小闭环工作流如下：

### Step 1：初始化项目仓库
```bash
lit init llm-agents-literature-review
```
自动创建目录骨架、`data/papers.sqlite` 与初始 `literature.yml`。

### Step 2：编写研究意图配置
在 `literature.yml` 中明确研究问题、时间起点（如 `since: 2020`）、各数据源检索式、排序偏好（如 `review`、`high_citation`、`recent`、`method_paper`）以及待抽取字段。

### Step 3：执行多源同步与去重入库
```bash
lit sync
```
CLI 确定性地完成以下动作：
1. 调用已启用的各 Source Connector（如 OpenAlex / Scopus / ScienceDirect）分页拉取数据；
2. 记录每次请求的 Quota 响应头并写入 `api_usage`；
3. 标准化元数据字段并执行多级身份去重（DOI → 源 ID → 指纹）；
4. 将新增与更新写入 `data/papers.sqlite`，并导出 `runs/<date>-sync.json` 与 `outputs/changes.md`。

### Step 4：生成分级阅读队列
```bash
lit queue --top 30
```
综合语义相关性、出版年份、被引次数与文献类型，将候选集分为明确的操作层级：
- **优先精读（如 10 篇）**；
- **快速浏览摘要（如 15 篇）**；
- **暂时跳过并记录原因（如 40 篇）**；
- **待核查全文权限（如 8 篇）**。

### Step 5：执行结构化抽取与人工复核
```bash
lit extract --from outputs/reading_queue.md
```
对队列内论文基于摘要或合规全文按 `extraction_schema` 抽取结构化 JSON，写入 `extractions` 表并导出 `outputs/review_matrix.csv`。研究者对关键行或低置信度单元格进行人工校正，更新 `reviewed_by_human = 1`。

### Step 6：构建局部引用图谱
```bash
lit graph --depth 2 --max-nodes 1000
```
从选定的 Seed Papers 出发，在节点上限与配额安全阈值内展开局部引用网络，输出 `graphs/citation_graph.graphml` 并标注高入度、近期高增长和跨社区桥梁节点。

### Step 7：开启持续追踪与版本演化
```bash
lit watch --weekly
```
每周按同一套配置定时复跑同步，生成 `outputs/weekly_digest.md` 并通过 Git 提交保留每次变更 Diff，持续维护研究前沿状态。
