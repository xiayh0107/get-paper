# 05. 权限、合规与审计边界

[← 上一篇：数据源、API 限额与调度缓存](./04-data-sources-and-elsevier-api.md) | [返回总览](./README.md) | [下一篇：CLI 规范与声明式工作流 →](./06-cli-and-workflow-spec.md)

---

## 1. 认证与权限：API Key 不是万能钥匙

在商业学术 API（特别是 Elsevier 体系）中，最常见的认知误区是把“拿到 API Key”等同于“拥有全部数据访问权限”。

实际上，**API Key 仅仅打开了程序化访问的大门，门后能进入哪些房间由机构订阅、网络上下文与授权协议共同决定**：
- **机构网络绑定**：根据 Elsevier FAQ，API 数据可用性取决于机构订阅；通常只有从机构认证网络发起调用时，才会被识别为订阅用户。
- **环境漂移问题**：同一个 API Key 在高校/机构内网运行和在家中公网运行，返回的字段完整度与全文权限可能完全不同。
- **代理限制**：如果机构依赖 Web 代理访问 Scopus/SciVal/ScienceDirect，API 层面的代理穿透不一定受支持。
- **远程访问方案**：跨网络远程访问通常需要正式申请 **Institutional Token**。

---

## 2. 内置 Entitlement Layer（权限决策层）

为了让 Agent 不至于做出越权或无效假设（如“有 DOI 就能抓全文”、“返回过一次就能永久存库和公开展示”），系统必须在 Connector 与 Pipeline 之间加入 **Entitlement Layer**，在执行敏感动作前显式回答八个问题：

1. 当前网络环境是否已被正确识别为授权机构网络（或持有有效 Institutional Token）？
2. 当前用户对目标文章是否具备全文访问权限？
3. 该文章是否属于 Open Access？
4. 当前场景是否仅允许展示受限 Metadata？
5. 是否允许下载全文内容？
6. 是否允许在本地持久化保存全文？
7. 是否允许对该文章执行自动化 Text Mining？
8. 是否允许将结果展示在公开网页或第三方产品中？

任何一步权限不满足时，系统应**优雅降级（如回退为仅基于摘要分析）并在 `Run` 日志中明确标记权限缺失**，而不是静默失败或绕过限制。

---

## 3. 文本挖掘（Text Mining）的合规边界

批量全文文本挖掘（抽取实验条件、药物-疾病关系、材料性能、构建知识图谱、检测结论冲突）最具吸引力，也是合规敏感度最高的环节。

以 Elsevier 的 *ScienceDirect Text Mining Use Case* 为例，其授权包含五个核心限定条件：
1. **主体限定**：订阅学术机构的研究者；
2. **范围限定**：仅限机构已订阅的 ScienceDirect 全文内容；
3. **通道限定**：必须通过官方 API 访问（而非网页爬虫）；
4. **目的限定**：非商业目的（Non-commercial）；
5. **用途限定**：学术研究用途（Research）。

### 合规的全文挖掘流水线

```mermaid
flowchart LR
    S1["1. Metadata Search<br/>仅拉取元数据与摘要"] --> S2["2. Entitlement Check<br/>逐篇校验全文与挖掘权限"]
    S2 -->|"无权限"| S2A["标记 entitlement_denied<br/>仅做摘要级分析"]
    S2 -->|"有权限"| S3["3. Article Retrieval<br/>经官方 API 拉取授权全文"]
    S3 --> S4["4. Structured Extraction<br/>按 Schema 抽取结构化证据"]
    S4 --> S5["5. Policy-Aware Persistence<br/>仅落盘合规衍生结果与审计日志"]
```

> **商业化边界提醒**：若未来需要将文献系统用于商业产品或对外收费服务，绝不能直接沿用学术非商业 API 的授权假设，必须重新评估数据源许可协议。

---

## 4. 公开展示与 Policy Profile（策略档案）

通过 API 获取到的数据**不能默认公开展示在网页上**。不同 Use Case 对字段展示、数据留存、再分发和归因（Attribution）有严格区别：
- **学术研究场景（`academic_research`）**：强调支撑学术研究分析，通常不允许把 Scopus 原始数据直接铺到公开网站，且对研究范围、数据留存和引用归因有要求。
- **机构知识库 / 成果页场景（`institutional_repository` / CRIS / VIVO）**：可能允许展示选定的元数据子集，但必须遵守特定的链接回溯、字段白名单、托管权限检查和归因标注。

因此，系统配置中必须内嵌机器可执行的 **`policy_profile`**，作为 Agent 的安全护栏：

### 示例 A：个人 / 课题组学术研究模式

```yaml
policy_profile:
  use_case: "academic_research"
  public_display: false
  retain_original_dataset: archival_only
  allow_full_text_mining: entitlement_required
  commercial_use: false
  attribution_required: true
```

### 示例 B：机构知识库模式

```yaml
policy_profile:
  use_case: "institutional_repository"
  public_display: selected_metadata
  retain_metadata: allowed_by_policy
  full_text_hosting: requires_permission_check
  attribution_required: true
```

Agent 自动化程度越高，内置 Policy Guardrails 的价值就越关键。

---

## 5. 全链路可审计与人工兜底规范

为避免“生成物看起来非常完整，实则隐藏检索偏差或模型幻觉”的风险，系统应在工程层面落实以下审计清单：

| 审计维度 | 必须记录的证据字段 | 落盘位置 |
| :--- | :--- | :--- |
| **检索可复现** | 精确 Query、数据源、过滤条件、执行时间、游标/页数 | `sync_runs` + `runs/*.json` |
| **配额与故障透明** | 请求数、限额水位、重置时间、失败条目与错误原因 | `api_usage` + `runs/*.json` |
| **排除理由留痕** | 被过滤论文 ID、命中的排除规则或 Agent 排序理由 | `outputs/changes.md` + `runs/*.json` |
| **权限边界留痕** | 哪些论文仅基于摘要抽取、哪些具备全文授权、哪些被拒 | `extractions` + `runs/*.json` |
| **抽取溯源** | 模型名称、Prompt/Schema 版本、来源章节（如 `abstract`）、置信度 | `extractions` + `outputs/claims.json` |
| **人工审核状态** | `reviewed_by_human` 布尔标记及人工修正记录 | `extractions` + Git Commit 历史 |
