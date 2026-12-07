# 04. 数据源、API 限额与调度缓存

[← 上一篇：数据模型与核心流水线](./03-data-model-and-pipelines.md) | [返回总览](./README.md) | [下一篇：权限、合规与审计边界 →](./05-compliance-entitlement-and-audit.md)

---

## 1. 数据源分层选型视角

在 Literature as Code 架构中，商业出版商 API（以 Elsevier 为代表）与开放学术基础设施（以 OpenAlex、PubMed、Semantic Scholar、Crossref 为代表）各具定位：

| 数据源类型 | 代表平台 | 优势 | 局限与注意点 |
| :--- | :--- | :--- | :--- |
| **开放学术基础设施** | OpenAlex、Semantic Scholar、Crossref、PubMed、arXiv / bioRxiv | 元数据与引用关系开放、无需机构 IP 绑定、易于增量同步与建图 | 非 OA 论文缺少商业出版商全文 |
| **商业摘要与引文库** | Elsevier **Scopus** | 期刊覆盖规范、作者/机构消歧成熟、提供 SJR/SNIP/CiteScore 期刊指标 | 依赖机构订阅与配额；完整 cited-by 列表受权限限制 |
| **商业全文与对象库** | Elsevier **ScienceDirect** | 同行评审 STM 全文、图表/补充对象、官方 Entitlement 与托管权限查询 | 全文获取严格受限于机构订阅、IP/Token 与非商业文本挖掘政策 |
| **科研绩效与垂直库** | **SciVal**、Engineering Village、Embase、PharmaPendium、SUSHI COP5 | 适合学院/机构绩效看板或工程、生物医学、药物安全等垂直领域 | 不适合作为通用个人文献阅读系统的第一优先级 |

---

## 2. Elsevier Developer Portal API 能力拆解

### 2.1 Scopus：元数据、作者、机构与引用分析
Scopus 是摘要与引用数据库（非全文库），最适合承担元数据补全、作者/机构画像与引用统计任务：
- **Scopus Search API**：按查询式检索摘要记录。
- **Abstract Retrieval API**：按标识符（DOI/EID/Scopus ID/PubMed ID）获取摘要记录详情。
- **Author Search / Retrieval API**：作者检索与作者画像（含 ORCID、Scopus Author ID）。
- **Affiliation Search / Retrieval API**：机构检索与机构画像。
- **Serial Title API**：期刊与连续出版物元数据（含 SJR、SNIP、CiteScore 指标）。
- **Citations Count Metadata API**：获取被引次数相关信息。
- **Citation Overview API**：获取按年份拆分的引用计数汇总。

> **关键误区提醒：引用次数 ≠ 引用网络**
> - **Citation Overview API** 仅返回按年份汇总的引用数值，**不会返回“哪些文章引用了这篇文章”的列表（cited-by list）**。
> - 如需获取完整 cited-by list，通常需要通过 **Scopus Search API** 查询，且仅面向订阅用户和特定 Use Case 开放。
> - 系统设计上必须区分“引用次数（廉价标量）”与“引用边（昂贵且受权限限制的图数据）”。

### 2.2 ScienceDirect：全文、关联对象与权限查询
ScienceDirect 面向同行评审的 STM 全文内容，核心 API 包括：
- **ScienceDirect Search V2 API**：搜索 ScienceDirect 内容。
- **Article Retrieval API**：按 DOI/PII 返回摘要或全文（具体返回级别取决于 Entitlement）。
- **Object Retrieval API**：获取全文关联的图、表、图片与补充对象。
- **Article Entitlement API**：查询当前用户上下文对指定文章的访问权限。
- **Article Metadata API**：面向机构知识库等场景的字段受限元数据检索。
- **Article Hosting Permission API**：查询某篇文章的托管权限。
- **Serial / Nonserial Title API**：期刊与图书等出版物元数据查询。

### 2.3 SciVal 与垂直领域数据库
- **SciVal**：侧重作者、机构、国家/地区、学科领域与主题簇的科研绩效指标（Lookup / Metrics API），更适合作为大学或研究院的“科研表现仪表盘”数据源，而非个人文献笔记系统的首选。
- **垂直领域 API**：
  - **Engineering Village**：工程学科专业索引与检索；
  - **Embase**：生物医学、药物与生命科学索引；
  - **PharmaPendium**：药物安全、药效与药代动力学数据；
  - **SUSHI COP5**：图书馆与机构资源使用统计报告。

---

## 3. Elsevier 默认 API 配额与限流速查表

> 以下数值整理自 Elsevier Developer Portal 的 *Default API Key Settings* 文档；策略可能随官方更新调整，生产上线前应以官方文档为准。

| 产品 / 类别 | API 名称 | 默认周配额（7 天重置） | 每秒限流（RPS） | 单次返回条数 / 总结果上限 / 备注 |
| :--- | :--- | :--- | :--- | :--- |
| **Scopus** | Scopus Search API | 20,000 | 9 req/s | STANDARD view 最多 200 条/次；COMPLETE/COMPONENT 最多 25 条/次；不用 cursor 分页总上限 5,000 |
| **Scopus** | Abstract Retrieval API | 10,000 | 9 req/s | 默认 FULL view |
| **Scopus** | Citations Count Metadata API | 50,000 | 10 req/s | 默认 25 条/次，最多 200 条/次 |
| **Scopus** | Author Search API | 5,000 | 2 req/s | 默认 25 条/次，最多 200 条/次；总上限 5,000 |
| **Scopus** | Author Retrieval API | 5,000 | 3 req/s | — |
| **Scopus** | Affiliation Search API | 5,000 | 6 req/s | 默认 25 条/次，最多 200 条/次；总上限 5,000 |
| **Scopus** | Affiliation Retrieval API | 5,000 | 9 req/s | — |
| **Scopus** | Serial Title API | 20,000 | 6 req/s | 默认 25 条/次，最多 200 条/次 |
| **ScienceDirect** | ScienceDirect Search V2 API | 20,000 | 2 req/s | STANDARD view 最多 200 条/次；总上限 6,000 |
| **ScienceDirect** | Article Retrieval API | 50,000 | 10 req/s | Text Mining API Key 标注为 unlimited |
| **ScienceDirect** | Article Metadata API | — | 6 req/s | 字段受限搜索；总上限 6,000 |
| **SciVal** | 各类 Lookup / Metrics API | 常见 5,000 | 6 req/s | Author Lookup 默认 100 / 最多 500；Metrics 常见最多 100 |
| **Access-Controlled** | Scopus Citation Overview API | 20,000 | 4 req/s | 默认 25 条/次，最多 200 条/次 |
| **Access-Controlled** | ScienceDirect Full-Text Entitlement | — | 6 req/s | 访问受控 |
| **Access-Controlled** | ScienceDirect Article Hosting Permissions | — | 6 req/s | 访问受控 |
| **Access-Controlled** | ScienceDirect Holdings Report | — | 2 req/s | 访问受控 |

### 限额对系统架构的直接约束
- **不能当高并发实时接口打**：如 ScienceDirect Search V2、Author Search 仅 2 req/s，前端或 Agent 绝不能在打开页面时并发查询数百个作者。
- **分页与总量约束**：如 Scopus Search 不使用 Cursor Pagination 上限为 5,000 条，不能假设单次宽泛 Query 即可抓全整个领域。
- **按 API 独立计配额**：配额每 7 天重置，且**按各个 API 分别计算**，并非整个 API Key 共用一个全局池。

---

## 4. Quota-Aware Scheduler：不是爬虫，而是调度系统

写客户端代码时，第一优先级不是并发提速，而是构建**配额感知调度器（Quota-Aware Scheduler）**。

```mermaid
flowchart TD
    REQ["发起 API 请求"] --> RESP{"HTTP 状态码"}
    RESP -->|"200 OK"| LOG["读取 X-RateLimit-* 头<br/>写入 api_usage 与可观测日志"]
    LOG --> CHECK{"剩余配额是否低于阈值?"}
    CHECK -->|"否"| DONE["返回结构化结果"]
    CHECK -->|"是"| DEGRADE["触发自动降级策略<br/>暂停图谱扩展/降级 STANDARD view/延迟全文"]
    RESP -->|"429 Too Many Requests"| TYPE{"检查 X-ELS-Status"}
    TYPE -->|"含 QUOTA_EXCEEDED"| STOP["立即停止该 API 调度<br/>记录 X-RateLimit-Reset 恢复时间"]
    TYPE -->|"瞬时限流 (Throttling)"| BACKOFF["指数退避等待 (Exponential Backoff)<br/>重试直至达到上限"]
```

### 4.1 关键响应头与 429 双重语义

正常响应头会返回当前 API 的实时配额水位：
```http
X-RateLimit-Limit: 20000
X-RateLimit-Remaining: 1227
X-RateLimit-Reset: 1692342443
```

遇到 `HTTP 429` 时绝不能盲目死循环重试，必须区分两种截然不同的原因：
1. **配额耗尽（Quota Exhaustion）**：响应头包含 `X-ELS-Status: QUOTA_EXCEEDED - Quota Exceeded` 与 `X-RateLimit-Reset`，此时重试无效，必须暂停该 API 任务并等待重置。
2. **瞬时限流（Throttling）**：每秒请求速率过快触发，应采用指数退避（Exponential Backoff）重试。

### 4.2 自动降级策略（Graceful Degradation）

当监控到某个 API 剩余配额低于安全阈值时，调度器应自动切换为节流模式：
- 暂停高消耗的 cited-by 引用图扩展；
- 仅执行基于时间游标的增量同步；
- 将视图降级为 `STANDARD` view；
- 延迟非核心论文的全文 Retrieval；
- 优先处理高相关性/高优先级队列，低优先级任务延后至下一周期。

### 4.3 参考客户端实现（Python）

```python
import time
import requests
from datetime import datetime


class ElsevierClient:
    def __init__(self, api_key: str):
        self.session = requests.Session()
        self.session.headers.update({
            "X-ELS-APIKey": api_key,
            "Accept": "application/json",
            "User-Agent": "literature-as-code/0.1",
        })

    def request(self, method: str, url: str, **kwargs):
        for attempt in range(5):
            response = self.session.request(method, url, **kwargs)

            if response.status_code == 429:
                status = response.headers.get("X-ELS-Status", "")
                reset = response.headers.get("X-RateLimit-Reset")

                if "QUOTA_EXCEEDED" in status:
                    reset_at = datetime.fromtimestamp(int(reset)) if reset else None
                    raise RuntimeError(f"API quota exceeded, reset_at={reset_at}")

                sleep_seconds = min(2 ** attempt, 30)
                time.sleep(sleep_seconds)
                continue

            response.raise_for_status()
            self.record_quota(response)
            return response.json()

        raise RuntimeError("Request failed after retries")

    def record_quota(self, response: requests.Response):
        usage = {
            "limit": response.headers.get("X-RateLimit-Limit"),
            "remaining": response.headers.get("X-RateLimit-Remaining"),
            "reset": response.headers.get("X-RateLimit-Reset"),
        }
        # 持久化写入 SQLite 的 api_usage 表及运行审计日志
        print(usage)
```

---

## 5. 分层且具备政策意识的缓存策略

没有缓存的 Agent 文献系统会迅速浪费 Quota；但**没有政策意识的缓存会引发合规风险**。不同类型数据应采用差异化的缓存周期与落盘策略：

| 缓存层级 | 适用数据 | 建议 TTL / 策略 | 合规注意事项 |
| :--- | :--- | :--- | :--- |
| **短期响应缓存** | 相同 Query 的原始搜索响应 | 数小时（如 6–24h） | 避免反复调试检索式消耗配额 |
| **文献元数据缓存** | DOI、标题、作者、年份、期刊 | 长期保存（定期校验） | 需遵守对应数据源的 Use Case 留存政策 |
| **引用计数缓存** | 被引次数、期刊指标 | 7 天或 30 天 TTL | 随时间动态增长，需周期性刷新 |
| **全文权限缓存** | Entitlement 检查结果 | 极短 TTL 或随会话刷新 | 权限依赖用户、网络环境与机构订阅，不可长期复用 |
| **全文内容缓存** | 商业出版商受保护全文 | **最敏感**，严格按授权处理 | 仅在允许范围内临时/归档处理，禁止私自二次分发 |
| **Agent 抽取缓存** | `extractions` 结构化结果 | 持久化保存 | 必须记录模型版本、Prompt 版本、输入来源、时间与人工审核状态 |

### 缓存元数据信封示例

每条缓存记录至少应附带来源、哈希、TTL、合规策略档和配额快照：

```json
{
  "source": "scopus",
  "api": "Scopus Search",
  "query_hash": "sha256:...",
  "response_hash": "sha256:...",
  "retrieved_at": "2026-06-13T10:00:00Z",
  "ttl_seconds": 604800,
  "policy_profile": "academic_research",
  "quota_remaining": 1227
}
```
