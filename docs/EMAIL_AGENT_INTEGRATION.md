# 邮件 agent 对接 TestFlow MCP

需求方把测试需求（正文或 Word / PDF / Excel 附件）发到中介邮箱，邮件 agent 转交 TestFlow 生成测试设计，
完成后把产出物作为附件回发给需求方。本文是 TestFlow 一侧的接口约定；参考实现见
[`examples/email_agent/testflow_email_bridge.py`](../examples/email_agent/testflow_email_bridge.py)（只用标准库，测试里对真实 HTTP 服务跑过快速 / 澄清两种模式）。

```
需求方 ──邮件──▶ 中介邮箱 ──▶ 邮件 agent ──MCP（HTTP + Bearer token）──▶ TestFlow
   ▲                              │  check_submission → reject：退信 + get_submission_guide 的规范和模板
   │                              │  start_generation(attachments, source, deadline_minutes)
   │                              │  get_job（长轮询）或 callback_url 通知
   │                              │  [澄清模式] get_design(clarifications) → 邮件问需求方 → answer_clarifications → freeze_requirements → run_stage…
   └──────回邮件 + 附件 ◀──────────┘  export_outputs(inline=true)
```

## 1. 部署

| 项 | 做法 |
| --- | --- |
| 网络 | 邮件 agent 和 TestFlow 不在同一台机器时，TestFlow 用 `start.bat --host 0.0.0.0` 启动，并且**必须**设 `TESTFLOW_MCP_TOKEN`；邮件 agent 每个请求带 `Authorization: Bearer <token>`。 |
| 并发 | 设 `TESTFLOW_MAX_CONCURRENT_JOBS=2`（按大模型配额定）。超出的任务排队，`get_job` / `list_jobs` 里 `queued=true`，进度显示“排队中”。默认 0 = 不限。 |
| 稳定性 | 内网大模型的重试、熔断、时间预算见第 3 节。建议 `TESTFLOW_JOB_DEADLINE_MINUTES=90`（或每次调用传 `deadline_minutes`），保证每段任务在预算内交付。 |
| 人工闸门 | 默认允许 agent 代需求方定稿（`freeze_requirements`）。只想让人在网页上定稿时设 `TESTFLOW_MCP_HUMAN_GATES=0`。 |
| 安全提醒 | `/mcp` 有 token 保护，但 TestFlow 网页和 `/api/...` 接口本身没有登录，`--host 0.0.0.0` 后局域网内都能访问。邮件 agent 拿产出物请用 `export_outputs(inline=true)`，不要依赖下载链接；需要严格隔离时，把 TestFlow 放在只有邮件 agent 能访问的网段，或前面加带鉴权的反向代理。 |

## 2. 用到的工具

### 2.0 `check_submission` / `get_submission_guide`：先预检，不合格直接退回

规则只在 TestFlow 里维护（`utils/intake.py`），邮件 agent 不写死规则。每封需求邮件先调 `check_submission`（参数和 `start_generation` 的需求部分相同：`requirements` / `attachments` / `split_mode` / `rag_context`），不调大模型、不生成任何东西：

```jsonc
{
  "decision": "reject",               // accept / reject / hold
  "ok": false,
  "counts": {"reject": 1, "warn": 1, "service": 0},
  "issues": [
    {"code": "REQ_TOO_SHORT", "level": "reject", "audience": "requester",
     "message": "以下需求描述太简略：AR-1（开机注册）。请写清楚：在什么条件下、做什么操作、期望什么结果……", "fix": "…", "req_ids": ["AR-1（开机注册）"]},
    {"code": "NO_REQ_IDS", "level": "warn", "audience": "requester", "message": "…", "file": "需求.pdf"}
  ],
  "reply_text": "你提交的测试需求材料还不能处理，请按下面的说明修改后重新发送：\n1. ……",
  "requirements": {"count": 3, "split_by": "…", "preview": [{"req_id": "AR-1", "text": "…"}]},
  "attachments": [ … ],
  "next": "…"
}
```

| decision | 邮件 agent 怎么做 |
| --- | --- |
| `accept` | 用同样的参数 `start_generation`；`reply_text` 是回执正文（含 warn 级提示） |
| `reject` | 不提交。把 `reply_text` 回信给需求方，附上 `get_submission_guide` 返回的《测试需求提交规范》（`markdown`）和 Excel 模板（`template.content_base64`） |
| `hold` | TestFlow 自身的问题（`audience=operator` 的条目，如大模型未配置、大模型熔断中）。不怪需求方：通知管理员，这封信稍后再处理 |

错误码（完整列表和修改建议见 `get_submission_guide` 的 `rules`）：

| 级别 | 错误码 |
| --- | --- |
| reject | `NO_REQUIREMENTS` 没有需求、`UNSUPPORTED_TYPE` 类型不支持、`LEGACY_DOC` 旧版 .doc、`BAD_FILE` 文件损坏、`SCANNED_PDF` 扫描件、`FILE_TOO_LARGE` / `TOTAL_TOO_LARGE` / `TOO_MANY_ATTACHMENTS` / `TOO_MANY_REQUIREMENTS` 超限、`SHEET_NO_HEADER` / `SHEET_NO_DESC_COLUMN` / `SHEET_EMPTY` 表格不合格、`DOC_EMPTY` 没有文字、`DOC_TOO_LONG_UNSPLIT` 太长又没编号、`REQ_TOO_SHORT` 需求太简略（少于 10 字） |
| warn | `REQ_NO_EXPECTATION` 看不到可验证的期望结果、`NO_REQ_IDS` 没有需求编号、`NUMBERED_NOT_SPLIT` 有序号没拆、`ROLE_GUESSED` 多份文档自动判断了哪份是需求、`DUPLICATE_IDS` 编号重复已改名、`REFERENCE_TRUNCATED` 参考资料被截断、`SHEET_ROW_WARNING` 清单里有要核对的行 |
| service | `LLM_NOT_CONFIGURED` 大模型未配置、`LLM_UNSTABLE` 大模型熔断中 |

需求内容是否完整、参数是否齐全，不在入口拦，交给澄清环节（2.3）。邮件 agent 应忽略签名图片、日历邀请这类附件（参考实现里的 `IGNORED_EXTS`），其余附件都交给预检，类型不对时由 TestFlow 给出退信说明。

`start_generation` 本身只拦“不能处理”的材料（类型、损坏、超限等），不执行 `REQ_TOO_SHORT` 这类质量规则；它返回的 `issues` 里有 warn 级问题。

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

## 3. 稳定性：内网模型超时、断连时保证交付

| 机制 | 行为 | 配置 |
| --- | --- | --- |
| 网络重试 | 超时、断连、5xx、429、网关回了非 JSON：退避（2s、6s、18s；429 限流时 6s、18s、54s）后重试；不占“输出不合格自修复”的次数 | `TESTFLOW_LLM_RETRIES`（默认 3） |
| 自修复 | 输出不是合法 JSON 或不符合 schema：带上错误回灌给模型修正，最多 2 次 | — |
| 熔断 | 同一接口 + 模型连续失败 N 次后暂停请求；期间的调用等冷却结束再试，不直接降级（短暂断连恢复后照常用大模型）；冷却到期放一个试探请求，成功即恢复 | `TESTFLOW_LLM_BREAKER_FAILS`（默认 5）、`TESTFLOW_LLM_BREAKER_COOLDOWN`（秒，默认 60） |
| 时间预算 | 从任务真正开始运行算起（排队不算），到点后剩下的大模型调用立即失败、按规则生成 | `deadline_minutes` 参数，或 `TESTFLOW_JOB_DEADLINE_MINUTES`（默认不限） |
| 按批降级 | 某批测试设计 / 用例的大模型调用最终失败：这一批按规则生成，任务照常完成（之前测试设计这一步失败会让整个任务失败） | — |
| 部分交付 | 一键生成后面的阶段意外失败时，`get_job` 返回 `partial`（已归档的记录摘要）和 `next`：可以先 `export_outputs` 交付已完成的部分，或 `run_stage` 从失败的阶段重试 | — |
| 鉴权错误 | 401 / 403 / 404（key、模型名错）不重试，立即降级并在 warnings 里提示检查配置 | — |

交付时怎么告诉需求方：`get_job.result.degraded` / `export_outputs.design.degraded` 里 `any=true` 表示有规则兜底的部分（`design_batches` 是降级的设计批次，`fallback_testcases` 是规则兜底的用例数），这些用例都标为需人工复核（`review.testcases.needs_review`）。参考实现在回信里加一句说明。

`testflow_status.llm_health` 给出当前熔断状态（`open_breakers`），`check_submission` 在熔断中会返回 `hold`（`LLM_UNSTABLE`），邮件 agent 可以稍后再处理。

重启：任务只在内存里，TestFlow 重启后 `get_job` 报“job 不存在”。参考实现的做法：`list_designs(external_ref=…)` 找回记录，已有用例就直接交付，只有测试设计就 `run_stage("testcases")` 接着跑，什么都没有就请需求方重发。

## 4. 邮件 agent 侧必须做的

1. **发件人校验**：白名单域名 + 检查 SPF / DKIM / DMARC（`Authentication-Results` 头）。白名单外的邮件不回信，避免被当成垃圾邮件反射器。
2. **持久化映射**：Message-ID ↔ 需求方 ↔ job_id ↔ record_id ↔ 最近一封发出邮件的 Message-ID（回信用 `In-Reply-To` 对上）。参考实现用 SQLite。
3. **只把原需求方的回信当作回答和定稿确认**；`answered_by` / `confirmer` 写需求方本人。
4. **附件是不可信输入**：只放行支持的类型和大小；正文只有“请见附件”之类说明时不要当需求传。
5. **失败要回信**：工具 `isError` 的 `error`、任务 `failed` 的 `error` 都是人能看懂的中文原因。
6. **大模型未配置**时（`testflow_status.llm.enabled=false`）结果全是规则兜底，应暂停接单或在回信里说明。

## 5. 参考实现

[`examples/email_agent/testflow_email_bridge.py`](../examples/email_agent/testflow_email_bridge.py) 包含：

- `TestFlowClient`：最小 MCP 客户端（`call` / `wait_job`），出错抛 `ToolFailed`；
- `Bridge.on_mail`：校验发件人、去重、取附件、**预检**（reject 退信附规范和模板，hold 通知管理员）、提交、回执；
- `Bridge.on_job_done`：任务结束后分支到澄清 / 继续下一阶段 / 交付；失败时有已完成部分就先交付；TestFlow 重启后按 `external_ref` 找回并接着跑；
- `Bridge.retry_held`：暂缓的邮件（原信存在 SQLite 里）每轮重新预检，TestFlow 恢复后自动提交，管理员只通知一次；
- `Bridge.ask_clarifications` / `on_answers` / `freeze_and_continue`：澄清邮件往返；
- `Bridge.deliver`：`export_outputs(inline=true)` 后带附件回信；
- `parse_answers`：解析“CLR-003: 回答 / 采纳 / 豁免”和“确认理解: 全部”。

`tests/test_email_bridge_example.py` 用替身邮箱对真实 HTTP 服务跑了：快速模式、澄清模式、材料不合格退信、大模型未配置暂缓、大模型整段不可用仍降级交付，可以当作对接验收用例。

给需求方看的规范全文见 [REQUIREMENT_SUBMISSION_GUIDE.md](REQUIREMENT_SUBMISSION_GUIDE.md)（与 `get_submission_guide` 返回的内容一致）。
