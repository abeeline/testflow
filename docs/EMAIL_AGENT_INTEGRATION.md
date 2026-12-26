# 邮件 agent 对接 TestFlow MCP

需求方把测试需求（正文或 Word / PDF / Excel 附件）发到中介邮箱，邮件 agent 转交 TestFlow 生成测试设计，
完成后把产出物作为附件回发给需求方。本文是 TestFlow 一侧的接口约定；参考实现见
[`examples/email_agent/testflow_email_bridge.py`](../examples/email_agent/testflow_email_bridge.py)（只用标准库，测试里对真实 HTTP 服务跑过快速 / 澄清两种模式）。

```
需求方 ──邮件──▶ 中介邮箱 ──▶ 邮件 agent ──MCP（HTTP + Bearer token）──▶ TestFlow
   ▲                              │  start_generation(attachments, source)
   │                              │  get_job（长轮询）或 callback_url 通知
   │                              │  [澄清模式] get_design(clarifications) → 邮件问需求方 → answer_clarifications → freeze_requirements → run_stage…
   └──────回邮件 + 附件 ◀──────────┘  export_outputs(inline=true)
```

## 1. 部署

| 项 | 做法 |
| --- | --- |
| 网络 | 邮件 agent 和 TestFlow 不在同一台机器时，TestFlow 用 `start.bat --host 0.0.0.0` 启动，并且**必须**设 `TESTFLOW_MCP_TOKEN`；邮件 agent 每个请求带 `Authorization: Bearer <token>`。 |
| 并发 | 设 `TESTFLOW_MAX_CONCURRENT_JOBS=2`（按大模型配额定）。超出的任务排队，`get_job` / `list_jobs` 里 `queued=true`，进度显示“排队中”。默认 0 = 不限。 |
| 人工闸门 | 默认允许 agent 代需求方定稿（`freeze_requirements`）。只想让人在网页上定稿时设 `TESTFLOW_MCP_HUMAN_GATES=0`。 |
| 安全提醒 | `/mcp` 有 token 保护，但 TestFlow 网页和 `/api/...` 接口本身没有登录，`--host 0.0.0.0` 后局域网内都能访问。邮件 agent 拿产出物请用 `export_outputs(inline=true)`，不要依赖下载链接；需要严格隔离时，把 TestFlow 放在只有邮件 agent 能访问的网段，或前面加带鉴权的反向代理。 |

## 2. 用到的工具

协议是 MCP Streamable HTTP（`POST /mcp`，JSON 应答），支持 2026-07-28（无状态，每个请求在 `params._meta` 带版本）和 2025-11-25 及更早（`initialize` 握手）。
工具结果在 `structuredContent` 里；`isError=true` 时 `structuredContent.error` 是给人看的原因，可以直接写进回信。

### 2.1 `start_generation`：提交需求

```jsonc
{
  "attachments": [
    {"filename": "NTN需求.docx", "content_base64": "UEsDB…", "role": "auto"},
    {"filename": "运营商口径.pdf", "content_base64": "JVBE…", "role": "reference"}
  ],
  "requirements": "AR-001：……",          // 可选：正文里有逐条需求时才传
  "source": {
    "channel": "email",
    "external_ref": "<CAF1234@mail.example.com>",   // 邮件 Message-ID：去重和找回都靠它
    "requester": "zhang@example.com",
    "requester_name": "张工",
    "subject": "NTN 注册测试设计",
    "thread_ref": "<首封邮件 Message-ID>"            // 可选
  },
  "project_id": "ntn",                    // 可选：按收件别名 / 主题标签映射
  "stop_after": "exec_cases",             // 快速模式；澄清模式用 "requirements"
  "callback_url": "https://mail-agent.internal/testflow/hook",   // 可选
  "force_new": false
}
```

**附件规则**

| 类型 | 处理 |
| --- | --- |
| `.xlsx` `.xlsm` `.csv` `.tsv` | 需求清单，一行一条（表头要有“描述 / 需求 / 内容”之类的列，编号列可选） |
| `.docx` | 有“编号 + 描述”表头的表格时按表逐行导入（修订记录这类没有编号列的表格会跳过），表格以外的文字作为参考资料；没有需求表时按行首需求编号（`AR-001：…`）拆分 |
| `.pdf` `.txt` `.md` | 按行首需求编号拆分；拆不开时整篇作为一条需求（超过 3 万字会拒绝，请需求方改用需求清单或给需求加编号）；扫描件 PDF 读不出文字会拒绝 |
| `.doc` 等其他类型 | 拒绝，`error` 里说明原因（`.doc` 提示另存为 `.docx`） |

- `role`：`requirements` 作为需求，`reference` 作为参考资料（并入 rag_context，合计上限 6 万字，超出截断并给 warning），`auto`（默认）的规则是：表格当需求；没有 `requirements` 文本和表格时，**第一个** Word / PDF 当需求，其余当参考资料。邮件里有多份需求文档时请显式写 `role`。
- 上限：最多 20 个附件，单个 20 MB，合计 50 MB，需求合计 500 条。
- 多个来源的需求编号冲突时自动改名（`AR-1-2`），并在 `requirements.warnings` 里说明。

**返回**

```jsonc
{
  "job_id": "3f9c0a1b2c4d", "status": "running",
  "requirements": {"count": 12, "ids": ["AR-2001", "…"], "split_by": "NTN需求.docx:docx_table", "warnings": []},
  "attachments": [
    {"filename": "NTN需求.docx", "used_as": "requirements", "kind": "docx", "split_by": "docx_table", "requirements": 12, "context_chars": 830},
    {"filename": "运营商口径.pdf", "used_as": "reference", "kind": "pdf", "chars": 5120}
  ],
  "callback_url": "https://…"
}
```

建议把 `requirements.count`、`attachments[].used_as` 和 `warnings` 写进“已收到”回执，需求方能马上发现拆错了。

**去重**：带 `source.external_ref` 时，同一封邮件重复投递不会重复生成：
- 任务还在跑 → `{"deduplicated": true, "job_id": …, "status": "running"}`
- 已有设计记录 → `{"deduplicated": true, "record_id": …, "design": {交付摘要}}`
- 确实要重做 → `force_new: true`

### 2.2 等待结果：`get_job` 或回调

- 轮询：`get_job(job_id, wait_seconds=50)`，HTTP 超时设 90 秒以上。`status`：`running` / `completed` / `failed` / `cancelled`。完成后 `result.record_id` 是设计记录编号。
- 回调：`callback_url` 在任务结束时收到一次 `POST`，内容和 `get_job` 一样，外加 `event: "job.finished"` 和 `source`。失败按 2、8、30 秒重试 3 次，之后只能靠轮询。
  设了 `TESTFLOW_MCP_TOKEN` 时带 `X-TestFlow-Signature: sha256=<HMAC-SHA256(token, 原始请求体)>`，邮件 agent 应校验：

```python
import hashlib, hmac
def verify(body: bytes, header: str, token: str) -> bool:
    expected = "sha256=" + hmac.new(token.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header or "")
```

- 找回：任务只存在内存里，TestFlow 重启就没了（`get_job` 报“job 不存在”）。这时用 `list_designs(external_ref=Message-ID)` 找已归档的记录；
  运行中的任务丢了 job_id，用 `list_jobs(external_ref=…)` 找回。

### 2.3 澄清模式（需求方确认后再出用例）

1. `start_generation(stop_after="requirements")`，等完成拿到 `record_id`。
2. `get_design(record_id, section="clarifications", limit=50)`：
   - `items` 里 `blocking=true && status="open"` 的是必须回答的问题（`id` 如 `CLR-003`、`question`、`suggestion`）；
   - `understanding_cards` 是 AI 对每条需求的复述（`req_id`、`title`、`text`），需要需求方确认；
   - `gate.ready_to_freeze=true` 表示可以直接定稿。
3. 邮件发给需求方，约定回信格式，例如：
   ```
   CLR-003: T3346 取 12 分钟
   CLR-004: 采纳        （用 TestFlow 的建议值 → action=accept）
   CLR-005: 豁免        （→ action=waive）
   确认理解: 全部        （或列出需求编号）
   ```
4. 只接受**原需求方**的回信（发件人一致），调用
   `answer_clarifications(record_id, answers=[{id, action, answer}], answered_by=需求方邮箱, confirm_understanding=["all"])`。
   回答会按 TS 38.331 再核对，不合规的在 `rejected` 里，回邮件让需求方改。
5. `gate.ready_to_freeze=true` 后 `freeze_requirements(record_id, confirmer=需求方邮箱, note="邮件确认")`，记录里会标“经 MCP 提交”。
6. 依次 `run_stage(record_id, stage="design")` → `"testcases"` → `"exec_cases"`，每段都等完成（同样可带 `callback_url`）。

**不要替需求方编造澄清答案**。需求方不回信时，可以超时提醒，或者用快速模式出一版带“待澄清”标记的结果。

### 2.4 `export_outputs(inline=true)`：取产出物

```jsonc
// 请求
{"record_id": "a1b2c3d4e5f6", "formats": ["xlsx", "document", "map"], "inline": true, "max_inline_bytes": 15728640}
// 返回
{
  "record_id": "a1b2c3d4e5f6",
  "design": {"title": "…", "counts": {"requirements": 12, "test_points": 40, "testcases": 38, "exec_cases": {…}},
             "review": {…}, "quality_summary": {…}, "source": {…}, "document_url": "…"},
  "review": {"requirements": {"state": "frozen", "label": "需求已定稿", …}, "testcases": {"total": 38, "needs_review": 5, …}, …},
  "files": [
    {"format": "xlsx", "filename": "NTN注册-测试用例.xlsx", "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
     "bytes": 612345, "sha256": "…", "content_base64": "UEsDB…", "url": "http://…/testcases.xlsx"},
    …
  ],
  "notes": []
}
```

- `formats`：`xlsx`（全流程 Excel）、`document`（测试设计文档 HTML，可打印成 PDF）、`map`（测试架构图 HTML）、`exec_cases`（各路线可执行用例 JSON）。给需求方一般发前三个。
- 合计超过 `max_inline_bytes`（默认 15 MB，最大 40 MB）的文件不带内容，只给 `url`，`notes` 里说明。
- 文件内容只在 `structuredContent.files[].content_base64` 和 `resource` 内容块里，文本内容块不重复带，不会撑爆调用方的上下文。
- 回信里建议写上：`review.requirements.label`（需求是否经人定稿）和 `review.testcases.needs_review`（需人工重点复核的用例数）。需求没定稿时要明确告诉需求方“这是未经确认的草稿”。

### 2.5 其他

| 工具 | 用途 |
| --- | --- |
| `testflow_status` | 启动时检查：大模型是否配置（没配只能出规则骨架）、人工闸门是否开放 |
| `list_projects` | 项目及默认产品形态 / 测试环境，用来把收件别名映射到 `project_id` |
| `parse_requirements(filename, content_base64)` | 只解析不生成，可以先给需求方回执“拆成了这些需求”再正式提交 |
| `list_designs(external_ref / thread_ref / requester)` | 按邮件或需求方查记录 |
| `propose_revision` + `accept_revision` | 需求方回信提评审意见时修订终稿（意见每行一条，`[TC-003]` 指定用例） |
| `cancel_job` | 需求方撤回时取消 |

## 3. 邮件 agent 侧必须做的

1. **发件人校验**：白名单域名 + 检查 SPF / DKIM / DMARC（`Authentication-Results` 头）。白名单外的邮件不回信，避免被当成垃圾邮件反射器。
2. **持久化映射**：Message-ID ↔ 需求方 ↔ job_id ↔ record_id ↔ 最近一封发出邮件的 Message-ID（回信用 `In-Reply-To` 对上）。参考实现用 SQLite。
3. **只把原需求方的回信当作回答和定稿确认**；`answered_by` / `confirmer` 写需求方本人。
4. **附件是不可信输入**：只放行支持的类型和大小；正文只有“请见附件”之类说明时不要当需求传。
5. **失败要回信**：工具 `isError` 的 `error`、任务 `failed` 的 `error` 都是人能看懂的中文原因。
6. **大模型未配置**时（`testflow_status.llm.enabled=false`）结果全是规则兜底，应暂停接单或在回信里说明。

## 4. 参考实现

[`examples/email_agent/testflow_email_bridge.py`](../examples/email_agent/testflow_email_bridge.py) 包含：

- `TestFlowClient`：最小 MCP 客户端（`call` / `wait_job`），出错抛 `ToolFailed`；
- `Bridge.on_mail`：校验发件人、去重、取附件、提交、回执；
- `Bridge.on_job_done`：任务结束后分支到澄清 / 继续下一阶段 / 交付，TestFlow 重启后按 `external_ref` 找回；
- `Bridge.ask_clarifications` / `on_answers` / `freeze_and_continue`：澄清邮件往返；
- `Bridge.deliver`：`export_outputs(inline=true)` 后带附件回信；
- `parse_answers`：解析“CLR-003: 回答 / 采纳 / 豁免”和“确认理解: 全部”。

`tests/test_email_bridge_example.py` 用替身邮箱对真实 HTTP 服务跑了快速模式和澄清模式，可以当作对接验收用例。
