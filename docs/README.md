# Literature as Code — Agent 时代文献管理系统文档

> **核心命题**：Agent 时代，文献管理将从“手动收藏与整理静态论文条目”演进为“以代码和声明式配置驱动的可执行、可同步、可审计、可复现的研究操作系统”。

本套文档基于关于 **Literature as Code（文献工作流即代码）** 的概念架构与工程落地讨论系统整理而成，旨在将原始蓝图转化为一套结构清晰、可直接指导原型设计与工程实现的参考文档。

---

## 太长不看版（Executive Summary）

过去我们使用 Zotero、EndNote、Notion、Excel 手动收藏、分类、打标签、补 DOI 和写笔记，默认前提是“文献管理 = 存论文”。

在 Agent 时代，研究者的维护对象将发生根本转移——从维护**静态文献条目（Paper Entry）**转向维护**可执行的研究配置（Research Intent）**：

```yaml
topic: "AI agents for literature review"
sources:
  - scopus
  - science_direct
since: 2020
tasks:
  - search_papers
  - deduplicate
  - enrich_metadata
  - build_citation_graph
  - extract_claims
  - generate_review_matrix
  - weekly_update
```

借助学术数据源 API（如 OpenAlex、PubMed、Semantic Scholar、Elsevier Developer Portal 等），论文、作者、机构、引用关系与权限状态不再只是网页信息，而成为程序可读写、可组合、可审计的数据对象。

同时，这套系统**不是无限爬虫**，也不是“一键自动写综述”工具，而是：
- **合规边界内的调度系统**：严格遵循 API 配额、每秒限流、机构订阅权限与数据留存政策；
- **人机协同的研究操作系统**：由机器负责检索同步、跨源去重、结构化抽取与变更追踪，由研究者负责定义问题、审核判断与产出洞察；
- **务实的工程落地路径**：优先采用开放学术数据源 + 确定性本地 CLI（SQLite + Git）+ 轻量级 Agent Skill 的组合，而非单纯依赖无状态 MCP 或直接硬磕受限商业全文接口。

---

## 文档目录与阅读导航

| 文档 | 主题 | 核心内容 |
| :--- | :--- | :--- |
| [01-vision-and-paradigm.md](./01-vision-and-paradigm.md) | **范式演进与核心理念** | 从“存论文”到“研究意图”、API 对象模型变革、Agent 四大职责、为何不是自动写综述、“看起来很完整”的风险 |
| [02-system-architecture.md](./02-system-architecture.md) | **系统架构与仓库组织** | 分层架构设计、Source Connector 抽象、核心领域对象（重点：`Run`）、Git 版本化研究仓库结构 |
| [03-data-model-and-pipelines.md](./03-data-model-and-pipelines.md) | **数据模型与核心流水线** | SQLite 表结构设计、多级身份解析与去重、结构化抽取与综述矩阵、种子驱动引用图、研究资产输出集 |
| [04-data-sources-and-elsevier-api.md](./04-data-sources-and-elsevier-api.md) | **数据源、API 限额与调度缓存** | Elsevier API 体系（Scopus/ScienceDirect/SciVal 等）、默认配额限流速查表、Quota-Aware 调度与 429 处理、分层缓存、开放数据源对比 |
| [05-compliance-entitlement-and-audit.md](./05-compliance-entitlement-and-audit.md) | **权限、合规与审计边界** | API Key 与机构订阅边界、Entitlement Layer、文本挖掘合规要求、公开展示与 `policy_profile`、全链路可审计原则 |
| [06-cli-and-workflow-spec.md](./06-cli-and-workflow-spec.md) | **CLI 规范与声明式工作流** | `lit` 最小可用 CLI 命令集、完整 `literature.yml` 配置规范、从初始化到每周追踪的 7 步端到端流程 |
| [07-ecosystem-and-roadmap.md](./07-ecosystem-and-roadmap.md) | **开源生态评估与落地路线图** | 现有 MCP / Skill / Python SDK 生态盘点、务实技术选型建议（OpenAlex + 本地 CLI + Skill）、四阶段 MVP 演进路线与参考资料 |

---

## 推荐阅读路径

- **如果你关心“为什么要做以及边界在哪”**：优先阅读 [01 范式演进](./01-vision-and-paradigm.md) → [05 权限、合规与审计](./05-compliance-entitlement-and-audit.md)。
- **如果你准备动手设计数据库与代码**：优先阅读 [02 系统架构](./02-system-architecture.md) → [03 数据模型与流水线](./03-data-model-and-pipelines.md) → [06 CLI 规范](./06-cli-and-workflow-spec.md)。
- **如果你要对接外部学术 API 并评估现成工具**：优先阅读 [04 数据源与调度缓存](./04-data-sources-and-elsevier-api.md) → [07 生态评估与路线图](./07-ecosystem-and-roadmap.md)。
