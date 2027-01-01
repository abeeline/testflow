# TestFlow 架构（v0.8）

## 1. Review 结论（重构前的主要问题）

| # | 问题 | 影响 |
| --- | --- | --- |
| 1 | 测试用例只用 9 个通用动作（`SET_DEVICE_STATE`、`TRIGGER_REGISTRATION`…）描述步骤，没有消息、方向、IE、判定点 | 协议信息在“测试用例”这一环丢失，可执行用例阶段只能让 LLM 从需求重新推一遍，两次推导容易不一致 |
| 2 | 测试设计先让 LLM 输出整合矩阵，随后整份丢弃，再调一次 LLM 重新生成 | 多一次大调用，两次结果互相不一致 |
| 3 | 重试时只有可执行用例模板带 `{last_error}`，其他模板重试是原样重发 | 校验失败基本白重试；也没有截断识别，长输出（协议 IE）被截断后只能降级 |
| 4 | 模板的 `[System]` / `[User]` 整段当作 user 消息发送 | 角色指令没有放进 system，约束力弱 |
| 5 | 用例分批并行生成，每批都从 `TC-001` 编号 | 不同批次撞号，可执行用例按 `tc_id` 分流时会串号 |
| 6 | 质量门不通过就整份重跑；需求配置、数值门限丢失也靠 LLM 重跑 | 成本高且不保证修好 |
| 7 | 测试设计没有测试技术和测试目的（TP）的概念 | 偏向“正常流程 + 维度组合”，异常、边界、定时器、冲突场景容易漏 |
| 8 | 每次可执行用例调用都塞进全部需求；LLM 失败时 Amarisoft / 协议用例几乎是空的 | 提示词浪费；降级结果不能用 |
| 9 | 只能一步步点；助手不知道当前会话内容 | 易用性差，LLM 能力没用上 |

第二轮审核（同一个 PR）又修了这些：

| # | 问题 | 处理 |
| --- | --- | --- |
| 10 | 需求解析、综合定稿、测试设计节点在事件循环里同步调用 LLM，生成期间整个服务卡住（进度推不出来、助手和设置页无响应） | 调用 LLM 的节点统一用 `ThreadedNode` / `asyncio.to_thread` |
| 11 | 阶段任务的 SSE 先回放最近事件再读队列，同一事件会收到两次；连接一断前端就判任务失败 | `core/events.py`：只追加的事件日志 + 游标，事件带序号，断线按 `Last-Event-ID` 续传，空闲发心跳 |
| 12 | 需求配置只按“取值是否出现在文本里”核对，`T3324=12` 会被 `step: 12` 或 `12min` 误判为已落地；同名多值只补第一个；同名异值查不出来 | `config_status`：按参数名 + 取值核对，区分 applied / conflict / missing；多值按扫描补入；冲突先让 LLM 改，改不掉就标记并另存需求值 |
| 13 | 各阶段各自并行，测试用例阶段没有并发上限；接口报 401 也照样重试三次；不兼容只接受默认温度或 `max_completion_tokens` 的模型 | `core/llm.py` 全局并发上限 + 退避 + 致命错误立即报出；客户端按报错自动调整参数 |
| 14 | 质量门只查结构，协议内容对不对没人看 | 加一轮 LLM 专家评审（独立提示词、评审者视角），严重问题定向返工 |
| 15 | LLM 没写对 `row_id` 的用例被当成多余的，同时又给那一行补一条空壳用例 | `bind_tcds_to_rows`：按 req_id、再按顺序归位；环境、测试技术以矩阵行为准 |
| 16 | 需求验收门限被追加到该需求的所有测试点；用例通过标准按整句匹配，稍微改写就报“缺失” | 门限只补到还没带上它的需求的正常流程行；按数值比对，缺了补回 |
| 17 | 实网用例的 `expected_result` 经 LLM 改写后丢数值门限；基站 / 仪表用例漏掉 TCD 里的消息 IE | 导出前确定性补回 |

## 2. 新流水线

```
需求原文 / Bugzilla / RAG / MCP 知识库
   │
   ▼  测试需求分析（HITL 多轮，或一键模式单轮）
需求解析 ─► 三方评审（规范 / 运营商 / 体验）─► 综合定稿   explicit_configs 原样保留，丢了按 req_id 补回
   │
   ▼  测试设计（test_designer.txt，一次生成）
测试目标 + 整合矩阵（测试点）
   每行：technique · test_purpose(with/when/then) · key_configuration · pass_criteria · references · test_environment
   │  设计质量门（确定性）：补入需求配置 / 数值门限；缺覆盖 → 只为缺口调用 integrated_matrix_designer.txt，再不行按规则补行
   ▼  测试用例（test_case_tcd.txt，每批 4 行并行，截断自动对半拆）
3GPP 测试用例描述 TCD（core/tcd.py）
   test_purpose · applicability · references · initial_conditions · configuration(cells/core/ue)
   · message_contents(IE 修改) · procedure(St/发起方/UL-DL/层/消息/msg_ref/期望/判定) · parameter_variations · pass_fail
   │  用例质量门（core/quality.py）：补入需求配置和数值门限（标 patched / conflict）+ LLM 专家评审（test_case_reviewer.txt）
   │                                 结构不合格或评审有严重问题 → 只返工对应测试点，问题逐条回灌
   ▼  可执行用例（exec_cases.py）
TCD ──project()──► 平台草稿 ──LLM 平台适配──► 合并（缺的字段 / 漏的配置键用草稿补）──► 需求配置落地核对
   Artemis（flash）· AT Agent（at）· Amarisoft v3 · 协议测试需求 v4 · 追溯矩阵
```

## 3. 分层

| 层 | 文件 | 职责 |
| --- | --- | --- |
| 接口 / 任务 | `main.py` | FastAPI、HITL 任务、阶段任务（含 `auto` 一键模式）、历史、Excel、助手 |
| 编排 | `flow.py`、`nodes.py`、`exec_cases.py` | PocketFlow 节点，只负责取数、调用 core、写回 shared、发进度事件 |
| 领域 | `core/llm.py` | LLM 运行时：system/user 拆分、自修复、截断识别与拆批、JSON 模式、全局并发上限与退避、用量统计 |
|  | `core/events.py` | 任务事件日志：线程安全的 emit、按游标读取、断线续传 |
|  | `core/tcd.py` | TCD 结构、规范化（兼容旧格式）、需求配置补入、向四类平台的投影 |
|  | `core/quality.py` | 设计 / 用例质量门：确定性修复 + 专家评审合并 + 定向返工 |
|  | `core/environments.py` | 测试环境目录、能力边界（能做 / 不能做）、规则兜底推荐 |
| 基础 | `utils/` | LLM 客户端、提示词加载、知识库（MCP）、RAG、项目、Bugzilla、需求配置抽取 |

## 4. LLM 用法要点

- **结构化中间表示**：TCD 是 LLM 与下游平台之间的“合同”。LLM 在信息最全的时候（有需求、测试点、知识库片段）一次写出协议细节，后面只做投影和适配，不再重新推导。
- **自修复而不是重试**：校验错误原文回灌，模型在原答案上改；截断时拆批而不是重发同样长的请求。
- **确定性兜底**：需求写明的取值、数值门限由代码保证进入矩阵、用例和可执行用例；LLM 漏了也能补上，并在结果里标明（`patched` / `missing`）。
- **定向返工**：质量门只把不合格的测试点送回 LLM，并附上逐条问题。
- **写和审分开**：写用例的调用和评审用例的调用用不同的提示词和视角；评审只做一轮，严重问题触发一次返工，一般意见留给人看，成本可控（可在页面关闭）。
- **设计是合同**：矩阵行定下来的环境、测试技术、追溯关系，用例阶段不能改；用例定下来的配置和消息内容，可执行用例阶段不能丢。每一层都有代码兜底。
- **上下文感知助手**：前端把当前会话摘要（需求、配置、测试点、用例、告警）随问题发给助手。

## 5. 兼容性

- 旧历史记录里的用例（`steps` 格式）在生成可执行用例时会先转成 TCD，页面按旧格式展示。
- 规范化后的用例仍保留 `preconditions` / `steps` / `expected` / `pass_fail` 字段。
- 可执行用例格式只新增字段：Amarisoft v2→v3、协议 v3→v4；Artemis / AT Agent 格式不变。
- `requirement_configs[].status` 新增 `patched`（可执行用例）和 `conflict` / `varied`（测试用例）；可执行用例不再出现 `missing`，漏掉的配置会直接补入。
- 提示词：新增 `test_case_reviewer.txt`；`test_case_generator.txt` 由 `test_case_tcd.txt` 取代；`integrated_matrix_designer.txt` 改为只补缺口；四个 `exec_case_*.txt` 新增 `{draft_json}`。网页上改过这些模板的，建议恢复默认后再按需调整。
- v0.8 清理：去掉“流程可视化”页（它画的是一条实际不会运行的整链流程，节点名是内部类名）和对应接口 `/api/settings/flow-visualization`；
  各模板用在哪个环节改为在“系统设置 → Prompt 模板”的下拉框里标出。去掉早期 9 个通用动作词表（`action_vocabulary` / `assertion_vocabulary` / `capabilities`），
  用例改用 TCD 后它们只会作为 `preferred_actions` 混进用例提示词，和模板里的动作写法冲突；旧客户端还传这些字段时服务端直接忽略。
- 设计历史记录新增 `requirement_meta`（导入需求清单的编号和分组），载入历史记录时整份清单原样恢复。

## 6. 需求澄清与 ASN.1 闸门

```
SynthesisNode ─ attach_clarifications ─▶ requirement_spec.clarifications（规范已定 / 待回答 / 阻塞）
                                         │ 阻塞未答的需求 → pending_req_ids
TestDesignNode ─ mark_pending_rows ─────▶ 测试点标待澄清（照常起草）
TestCaseReview ─ ie_gate.check_messages ▶ 唯一确定的路径自动改；其余作为严重问题返工
TestCaseSupervisor ─ finalize_pending ──▶ 返工后仍有 IE 错误 / 需求待澄清 → 用例 status=pending_clarification
ExecutableCase ─ gate_exec_item ────────▶ 再核对一次 message_configs；源用例或需求待澄清 → 可执行用例待澄清
```

原则：宁可停下来问，也不输出错的信令。需求稿写错的 IE，不再“保留原值、标注待确认”后放行。

### 6.1 需求澄清与定稿

```
SynthesisNode ─ attach_clarifications
   ├ build_clarifications：38.331 核对（层 1、2）+ spec_checkers 注册的核对器
   │    （req_checks 一致性 / 歧义，用户规范表）
   └ clarify_stage.reapply：上一轮已答的改动重新写回，复述没变的沿用理解确认
需求澄清页（/api/clarify/*，无状态，spec 由前端保存）
   apply  ─ verify_answer（字段存在 / 位置 / 取值可编码）→ _apply_item_to_req（一一对应才改）→ impact（下游标 stale）
   freeze ─ 阻塞清零 + 理解全部确认 → baseline{version, confirmer, frozen_at, fingerprint}
stage_start(design) ─ gate_status：baseline 指纹与当前一致才放行，否则 409（allow_pending_clarification 显式放行）
```

状态：`open` / `resolved_by_spec` / `resolved_by_owner` / `waived`。只有 `blocking` 且 `open` 的条目让需求进入 `pending_req_ids`。
指纹覆盖需求内容（不含派生的 `clarification` 字段）、澄清条目的状态和结论、理解确认，任何一项变了基线就过期。

## 7. 第三轮评审（v0.11）：入口、稳定性、准确性、人工评审有效性、MCP

| # | 方面 | 问题 | 处理 |
| --- | --- | --- | --- |
| 18 | 需求入口 | 文本框只当一条需求；整张清单粘进来会被当成一条，几条需求在后面每一步混在一起 | `split_requirement_text`：按行首需求编号（`AR-123：`、`REQ-001`）拆，生成前确认；序号列表不自动拆；`/api/requirements/parse-text` |
| 19 | 需求入口 | 想先让人澄清再设计，只能走多轮 HITL；一键模式不能停在中间 | `auto` 支持 `stop_after`；停在 requirements 时也归档记录，之后从记录继续 |
| 20 | 稳定性 | `record.json` 直接覆盖写，崩溃 / 断电留下半个文件，整条记录读不出来 | `utils/fsio.atomic_write_text`（临时文件 + fsync + `os.replace`） |
| 21 | 稳定性 | 阶段任务、采纳修订、移动项目都对同一条记录“读 → 改 → 写”，没有锁，后写覆盖先写 | `record_lock(record_id)` 串行化所有读改写 |
| 22 | 稳定性 | 任务不能取消；双击 / 外部重试会对同一记录同时跑两份同阶段任务 | `POST /api/stage/{job_id}/cancel`（取消标记 + 协程取消，线程里的下一次 LLM 调用前停下，不写记录）；同记录同阶段在跑时 409 |
| 23 | 稳定性 | 多轮评审等用户回答的任务永不结束，`_prune_jobs` 也不清 | 空闲超时（默认 6 小时）→ `expired` |
| 24 | 准确性 | 返工次数用完后仍不合格的用例、规则兜底的骨架、返工后没人复审的用例，和正常用例一样输出，只在告警里提一句 | `flag_for_human_review`：逐条 `review_flags` / `needs_review`，`quality_summary` 汇总，页面 / Excel / 文档可见 |
| 25 | 人工评审 | 基线只是指纹，需求稿由客户端保存，谁都能算指纹伪造“已定稿” | 基线 HMAC 签名（服务端密钥），签名不对视为未定稿 |
| 26 | 人工评审 | 终稿采纳可以不写评审人；未通过核对 / 无出处字段的修改只靠前端弹窗确认 | 服务端强制评审人；高风险修改必须 `confirm_risky=true`，记入修订日志 |
| 27 | 人工评审 | 文档看不出这份设计经过了哪些人工把关（一键模式出来的稿和定稿后的稿长得一样） | `review_provenance`：文档“评审留痕与可信度”一节、历史列表 `review_state` / `needs_review_count` |
| 28 | 开放能力 | 外部 agent 只能模拟网页调用十几个内部接口 | `testflow_mcp.py`：HTTP `/mcp` + stdio，长任务用 job 句柄，结果按 section 分页；agent 可走完全流程（含定稿、采纳修订、导出产出物），这两步记“经 MCP 提交”，`TESTFLOW_MCP_HUMAN_GATES=0` 可收回 |

仍然保留、需要知道的限制：

- 任务在进程内存里，服务重启后正在跑的任务丢失（已归档的记录不受影响）。要做到重启续跑需要持久化任务队列，目前没有做。
- 专家评审只做一轮；返工后的用例现在会被标“返工后未复审”交给人看，而不是再评一轮（控制成本）。
- 一键模式仍然绕过需求定稿闸门（按设计如此），但结果会明确标“需求未经人工定稿”。

## 8. 设计规则、判定资格与跨文件一致性

```
TestCaseReview ─ design_rules.check ────▶ 错误带改法返工；警告留在用例上
TestCaseSupervisor ─ clarify_sync.check ▶ 澄清结论没落到用例的报出来
                   └ quality.apply_verdicts ─▶ verdict_mode / verdict_reasons / preflight
final_revision ─ 同一套规则 + 判定资格
ExecutableCase ─ _merge_message_configs（按 msg_id 合并）
               └ gate_exec_item ─ design_rules.check + crosscheck.compare_messages ─▶ 重算判定资格
scripts/audit_design.py ─ 对已有记录和导出文件离线跑同一套检查
```

- 消息按实例（`msg_id`）合并。以前按消息名合并，同一用例里两条 `RRCReconfiguration` 会互相串 IE；现在只有名字和方向唯一时才退回按名匹配。
- 规则只看字段和文字，不看用例编号。`view()` 把用例稿和可执行用例归一成同一种结构，两边用同一套规则；只列在 `ies[].vary` 里的取值也按扫描项检查，与导出时的展开口径一致。
- 射频类问题（频点对齐、同步栅格）不隔离用例：仪表可能自动取整，执行前回读即可，因此进 `preflight`。
- 判定资格只降不升：源用例是“仅统计”的，导出后不会变成“正式判定”。
- 需求追溯到原始表格的行（`origin`：原编号、父编号、行号、文件名、sha256），拆分、归并后仍保留。

已知限制：

- 频点规则里的 N_RB、SSB SCS、GSCN 数值按 TS 38.101 / 38.104 整理，没有接规范库逐项核对。
- 扫描规则靠判据里的数字判断，判据没写任何取值的用例查不出来。
- 规则查的是设计稿自身的矛盾，不代表用例在仪表或模组上跑得通。


## 9. 逐轮执行计划与规则库（V12）

**根因**：此前导出只有用例模板（procedure / 变体说明 / 判据），逐轮执行序列由人工或下游 Agent 事后补写。参数变体、执行序列、配置实例和判据各自派生，
互相之间没有约束，于是出现“选了 NTN 优先命令仍是仅 NTN”“互斥参数同时保留”“判据没按分支收敛”“REPEAT 留给 Agent 猜”等问题。

**改法**：在导出阶段加入确定性的运行实例化（`core/run_plan.py`），对最终动作序列做语义校验（`core/semantic_check.py`），协议约束沉淀为声明式规则包（`core/rules/*.json`，`core/rulebook.py` 加载）。

```
TCD / 导出条目 ──► 组合（run_key） ──► 变体推断 ──► 设计指令（人工评审） ──► 一致性修复 ──► resolved_sequence
                                                                                       │
                                     规则库（generic / nr_ntn / routes） ◄── 语义校验 ◄──┘ ──► ERROR 隔离轮次 / REVIEW 提示
```

- 人工评审稿通过 `core/review_import.py` 反投影：用例级改动写回 TCD，轮次级只保留工具推不出来的决定（`plan_directives`），下一轮工具改进后这些指令会自然减少。
- 规则字段：id、severity（ERROR / REVIEW）、fact_type（mandatory / allowed / capability / fixture / product_scope / design）、spec（TS / Release / 版本 / 条款 / 原文）、counter_example。
- 兼容：V11 `script_plan` 字段全部保留，只新增字段；`requires` 声明轮次需要的执行能力（event_handlers / loops / samples）。


## 10. Amarisoft 知识库（amarisoft-kb MCP）

**问题**：Amarisoft 用例的 `cell_config` / `core_config` 由大模型按记忆写字段名，下游 Agent 再按记忆写 .cfg 和 Remote API 脚本，
字段拼写、嵌套层级、频点 / SSB 推导出错要到上机才发现（如 HO-002 类频点推导不一致、`-29` 哨兵值越界）。

**改法**：接入 Amarisoft 官网资料的 MCP（与 3gpp-kb 同一主机、同一 API Key），原则和 3GPP 规范库一样：查到的才写，查不到的不编。

```
ExecutableCaseNode(amarisoft)
   ├ 生成前 references()：get_amarisoft_template（制式 + 场景）、lookup_cn_nas_abnormal（负向 NAS）──► 提示词 amarisoft_kb
   ├ 大模型适配 / 草稿 ──► gate_exec_item（ASN.1 闸门、设计规则）
   └ 生成后 annotate_item()：lookup_amarisoft_param（参数名 → 官方路径 / 类型 / 默认值 / 范围）
                              calc_arfcn_ssb（band + arfcn / ssb_nr_arfcn）──► case.amarisoft_kb，报错进 open_points
build_bundle ──► 顶层 agent_rules（CLAUDE.md 同一份 4 条规范）、knowledge_bases（地址，不含 Key）
```

- 工具参数名按 `tools/list` 的 inputSchema 自动对应（`_args`），服务端改参数名不用改代码。
- 没配地址 / 没 Key / 连不上时不影响生成，只少了核对信息，并给一条告警；同一轮连续失败两次后不再请求；查询结果按参数缓存。
- 参数名没查到（`params_not_found`）不报错：用例里常用描述性名字（如 `bandwidth_mhz`），由下游 Agent 写配置时再用 `lookup_amarisoft_param` 核对。
- `validate_amarisoft_config` / `diagnose_amarisoft_error` 用在上机前和失败后（`scripts/amarisoft_kb_check.py`），TestFlow 本身不生成完整 .cfg。

### 10.1 各环节按需查询（`core/kb_tools.py`）

预检索（程序按固定查询词先查、塞进提示词）只能覆盖想得到的问题；生成中遇到的具体 IE、Cause、定时器、Amarisoft 字段，模型没法回头查。
现在 `generate_json` 和助手的请求都带上知识库工具（function calling）：

```
generate_json ─► run_with_tools ─► LLM ─tool_calls─► MCP tools/call（3gpp-kb / amarisoft-kb）─► tool 消息 ─► LLM … ─► JSON ─► 校验 / 自修复
```

- 工具清单来自 tools/list（白名单内的查询类工具，名字加 `3gpp__` / `amarisoft__` 前缀），缓存 10 分钟，保存知识库设置时刷新；
- 每次生成最多 6 次、4 轮，到上限后 `tool_choice=none` 要求直接出结果；结果截断到 4000 字；自修复时保留查到的工具往来；
- 接口不支持工具调用（4xx 提到 tool / function，或客户端不接受 tools 参数）时按接口记住并退回普通调用；
- 查询记在 `llm_usage`（`kb_lookups`、`by_agent[环节].kb_lookups`、`kb_lookup_log`），`summarize_usage` 显示“按需查知识库 N 次”；
- 对外 MCP 新增 `kb_tools` / `kb_query`，外部 Agent 用 TestFlow 保存的 Key 查同样的知识库。

| 环节 | 预检索 | 按需查询 |
| --- | --- | --- |
| 需求解析 / 三方评审 / 综合定稿 | 项目知识库 + 3gpp-kb + 本地资料 | ✓ |
| 评审问题自动回答 | 按问题查项目知识库或 3gpp-kb | —（单独的问答调用） |
| 测试设计 / 补缺口 | 每条需求查 3gpp-kb、项目知识库，前 4 条查 amarisoft-kb | ✓ |
| 测试用例（TCD）/ 用例评审 | 同测试设计（单独运行时也检索） | ✓ |
| 可执行用例 | Amarisoft 路线：模板、NAS 注入参数；生成后字段和频点核对；IE 报错时查 lookup_asn1 | ✓ |
| 终稿评审修订 | — | ✓ |
| 助手 | 按关键词查 | ✓（关掉“查资料”时不查） |

