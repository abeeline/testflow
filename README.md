# TestFlow

基于 PocketFlow 的 **LLM 系统测试 Agent Web 平台**，面向通信/模组测试场景，覆盖从需求分析、测试设计到可执行用例的全流程。

## 项目定位

TestFlow 不是通用 Demo，而是一个可落地的测试生产系统，流程按 3GPP 蜂窝通信软件的测试设计过程组织：

- 输入需求（需求描述、需求文档/RAG 资料、Bugzilla 研发需求/Bug）
- 测试需求分析：需求解析 → 三方评审（规范 / 运营商 / 体验）→ 综合定稿，问题大多由 AI / 知识库自行确认
- 测试设计：测试目标 → 按测试技术（正常 / 异常 / 边界 / 定时器 / 冲突 / 移动性 / 互操作 / 能力组合 / 性能 / 长稳）导出测试点，每个测试点写 3GPP 测试目的（with / when / then）
- 测试用例：按 TS 38.523-1 / 36.523-1 的写法生成 3GPP 风格测试用例描述（TCD）：初始条件、关键配置、特定消息内容、带方向和判定点的测试步骤
- 可执行用例：由 TCD 直接投影成 Artemis / AT Agent / Amarisoft / 协议仪表四类 JSON 草稿，LLM 做平台适配，并输出追溯矩阵（Bug → 需求 → 测试点 → 用例 → 可执行 case）
- 可分步评审，也可“一键生成全部”

架构说明与本次重构的 review 结论见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

> AT 指令测试建模（ATSpec/EFSM/MBT）与 ADB/串口联机执行已移除，相关能力由独立的 AT agent 项目承担。

---

## 重要功能

### 1) 需求与评审（HITL）

- 三人格并行评审：Spec / Carrier / UX
- `issues` 与 `open_questions` 区分处理
- 支持多轮需求迭代（v1→v2→v3）
- SSE 推送到 Bot：任务状态、异常、待确认事项
- 需求描述框里粘贴整张清单（每条以 `AR-123：` / `REQ-001` 这类编号开头）时，生成前会提示“检测到 N 条需求，按条分开处理吗？”，
  不必另做表格导入；只有 `1. 2.` 序号时不自动拆（单条需求的步骤也常这么写）
- 多轮评审等用户回答超过 6 小时（`TESTFLOW_HITL_IDLE_HOURS`）任务自动结束，不再一直占内存
- 批量导入需求清单（xlsx / csv）：表格一行一条需求，列靠表头识别。需求编号沿用表格里的编号（如 `AR-99165`），表格有“SR / 上级需求”列时带出两级分组（上级需求 / 本条需求）；重复的编号会加后缀区分并给出提示
- 需求多时（默认超过 8 条）需求解析、三方评审、综合定稿和测试设计按批调用模型再合并，避免一次输出过长被截断；批大小用环境变量 `TESTFLOW_REQ_BATCH_SIZE` 调整

### 1.5) 需求澄清与 IE 闸门（TS 38.331 ASN.1）

需求稿本身写错的 IE（字段名不存在、放错父结构、取值类型不对），过去会被“保留需求稿取值、标注待确认”一路带到仪表脚本。现在改成先澄清、再放行：

- IE 树：`core/asn1/nr_rrc_asn1_tree.json.gz`，由 `scripts/build_rrc_asn1_tree.py` 从 pycrate 编译的 NR RRC ASN.1（Rel-18，含至 v1860 扩展）静态转换而来；
  想换成严格的 v18.2.0，按脚本说明用 38.331 ASN.1 重新生成即可
- 核对器 `core/asn1_paths.py`：从消息根逐级核对路径（含 nonCriticalExtension 扩展链、CHOICE 分支、SetupRelease、OCTET STRING CONTAINING），
  再核对取值（枚举、整数范围、BIT STRING 长度、RSRP-Range 这类索引不能写 dBm、“…”省略和说明文字不算路径）
- 需求澄清单 `core/clarification.py`（综合定稿后生成）：规范能定的（只差版本后缀、放错位置但规范里唯一）直接按规范写；
  规范里没有的字段、取值类型不对的列为**阻塞**问题，排在问题确认最前面问需求方，AI 建议不能代替需求方回答
- 有阻塞问题的需求：测试点和用例照常起草，但标为 `pending_clarification`（Excel“测试用例”页有“状态”列，另有“需求澄清”页），
  可执行用例同样标待澄清，不作为可执行项输出
- IE 闸门 `core/ie_gate.py`：用例评审和可执行用例出口都会核对每条 IE。只有能唯一确定的才自动改（补中间层、唯一的同名字段、版本后缀），
  改过的 IE 记 `fixed_from`；其余错误不猜，IE 标 `asn1.status = error`，用例转待澄清。Excel“消息内容”页有“ASN.1 核对”和“核对说明”两列
- 提示词同步收紧：路径必须从消息根写全，不准用“…”，不准编字段；规范冲突时不再默认沿用需求稿取值；专家评审把 IE 与规范不符计为严重问题

### 1.6) 需求澄清与定稿（测试设计之前的一步）

页面“3 需求澄清与定稿”，在测试需求评审和测试设计之间。目标是进入设计的需求每一步都清楚、可核对：

| 层 | 查什么 | 代码 |
|---|---|---|
| 1 规范：字段 | 字段在 TS 38.331 ASN.1 里是否存在、版本后缀、枚举值当字段 | `core/clarification.py` |
| 2 规范：位置 / 取值 | 写的消息、父结构对不对，取值能不能编码（RSRP dBm 自动换算索引） | 同上 |
| 3 一致性 | R17 需求引用 -r18 字段；正文取值和显式配置矛盾（阻塞）；同一 SR 下同一参数取值不同；重复需求 | `core/req_checks.py` |
| 4 歧义 | 判据里“明显、及时、左右”等不可判定措辞（阻塞）；综合评审给出的多种读法（`ambiguities`，阻塞） | 同上 |
| 5 理解确认 | 每条需求按“前提 / 触发 / 期望 / 配置 / 判据”复述，需求方逐条确认 | `restatement_cards` |

- 回填：页面逐条填写，或“导出 Excel”给需求方离线填写后“导入回填”，按 CLR 编号对回。处理方式：回答 / 采纳建议 / 豁免 / 重开
- 回答再核对：回答里提到的字段不存在 → 退回；写的位置不对 → 接受但按 ASN.1 位置改正并写明；给的取值不能编码 → 退回；
  行为类回答（38.321 行为、位语义）规范核对不了，标“未核对”按需求方意见执行。AI 给的答案不算澄清
- 写回需求：只做一一对应的改动（唯一的“改为 X”、明确“删除 X”、取值改成规范编码、规范已定的版本后缀），
  显式配置记 `fixed_from` / `value_from`，需求原文 `source_text` 不改；改前改后在页面上列出。需求被改过的，理解确认要重新做
- 定稿：阻塞问题清零且每条需求理解已确认，填写确认人后生成基线（`requirement_spec.baseline`：版本号、确认人、时间、指纹、签名）。
  基线用服务端密钥（数据目录 `config/baseline-secret`）签名：需求稿由前端保存、随请求带回，指纹谁都能算，
  只有真正走过定稿检查的基线签名才对得上；改了确认人 / 版本，或者是旧版本保存的会话，页面提示“签名无效，请重新定稿”。
  也可以二次确认后“带待澄清定稿”，这些需求的设计和用例照旧标待澄清。定稿后需求又改了，指纹对不上，基线过期
- 设计闸门：`POST /api/stage/design/start` 只接受已定稿且未过期的需求，否则返回 409；前端会二次确认“带待澄清继续”
  （传 `allow_pending_clarification: true`）。一键生成全部不受影响，照旧带着待澄清往下走
- 影响分析：澄清改动 → 受影响的需求、设计行、用例、可执行用例，下游条目加 `stale` 标记并给出重做建议。
  目前是整阶段重新生成，没有做只重跑受影响部分
- 再跑一轮需求评审：已答条目沿用，改动重新写回；复述没变的需求沿用理解确认
- 规范核对插件 `core/spec_checkers.py`：38.331 内置；TS 24.501（NAS）、TS 38.321（MAC）等不带数据、不让模型凭记忆核对，
  由用户把取值表整理成 JSON / CSV（`spec, name, values` 或 `min/max`）放到 `config/spec_tables/` 或在页面上传，按表核对需求写明的取值；
  没加载的规范页面上写明“未核对”

### 2) 测试设计与用例（3GPP 对齐）

- 需求到设计的可追踪映射（REQ → Objective → 测试点 ROW → TC → 可执行 case）
- 测试设计一次生成目标 + 整合矩阵；有需求没被覆盖时只为缺口补测试点（`integrated_matrix_designer.txt`），不再整份重做
- 每个测试点带 `technique`（测试技术）、`test_purpose`（with / when / then）、`references`（规范条款）；P0/P1 需求只有正常流程时给出设计提示
- 测试用例是 3GPP 风格测试用例描述（TCD，`core/tcd.py`，提示词 `test_case_tcd.txt`）：
  `test_purpose`、`applicability`、`references`、`initial_conditions`（网络侧 / UE / preamble）、`configuration`（cells / core / ue）、
  `message_contents`（相对默认消息内容的 IE 修改）、`procedure`（St、发起方、UL/DL、层、消息、msg_ref、期望、判定点）、`parameter_variations`、`postamble`、`pass_fail`
  旧字段 `preconditions` / `steps` / `expected` 仍然保留，旧历史记录照常可用
- 质量门（`core/quality.py`）先做确定性修复：需求写明的配置、数值门限没进矩阵或用例时直接按原值补入（用例里标为 `patched`）；
  结构不合格的用例（缺 when/then、没有判定步骤、模拟基站/仪表用例没有小区配置或信令步骤……）只返工对应测试点，不重跑全部
- 需求配置按“参数名 + 取值”核对（`utils/req_configs.py: config_status`），不会把步骤号或别的参数里的数字误当成已落地；
  用例里同名参数取值不同时标为 `conflict`：先让模型改一次，仍不一致就保留原值、把需求值另存为“参数名（需求值）”并写进待确认项；
  需求对同一参数给了多个取值时按扫描处理，补进 `parameter_variations`
  消息里的配置只补进需求原文点名的那条消息；原文没说是哪条消息时不猜，记到 `configuration.other`（标“所属消息待确认”）和待确认项里
- 扫描参数的各个取值如果前置或预期不同，用 `parameter_variations[].variants`（id、value、preconditions、expected）逐个写清，
  这些分支会原样带到 Amarisoft 的 `key_parameters` 和协议仪表的 `parameter_variations`
- 协议仪表用例除 `signaling_flow` 外还带完整的有序 `procedure`（含位置注入、等待、检查等非消息步骤）和 `ue_config`，
  `signaling_flow` / `checkpoints` 里的 `step` 与它对应；Excel 的“测试用例”页有“测试点”列，重跑后用例编号变了也能对上
- 测试类型（`core/scope.py`）：需求页的“测试类型”勾选功能 / 性能 / 稳定性（默认只做功能），随 `product_profile.test_types` 贯穿流程：
  - 需求解析和规范评审：选了性能就把 KPI（指标、目标值、样本量）提出来，没有目标值的列成待确认问题；选了稳定性就问清时长 / 循环次数和恢复判据
  - 测试设计：选中的类型按模块（一级分组）至少各有一个 `performance` / `stability` 测试点，写清指标、样本量或时长、统计口径；没选的类型不主动设计
  - 质量门：选了但某个模块没有对应测试点时写进设计提示；测试架构图里可按测试类型筛选，并把这些模块列为关注点
  需求没有给目标值时，用例里的数值标为“建议值”并写进待确认项，不当成已批准的验收门限
- 测试架构图（`core/design_map.py`，模板 `static/design_map_template.html`）：测试设计完成后，测试设计页和历史记录里有“查看测试架构图”，
  地址是 `/api/design-history/{record_id}/map`（加 `?download=1` 下载）。一份可离线打开的 HTML，三个视图：
  - 脑图：模块 → 需求 → 测试点，测试点按测试技术着色，带执行平台和用例编号；可按技术 / 优先级 / 平台筛选、搜索，点测试点看测试目的和通过条件
  - 覆盖矩阵：需求 × 测试技术的测试点数，空格就是没覆盖的地方
  - 概览与关注点：没有测试点的需求、高优先级需求只有正常流程或只有 1 个测试点、测试点还没有用例、用例没挂到测试点
  用例和可执行用例生成后重新打开，同一张图上会带出用例编号。页面里可以导出 FreeMind `.mm`（XMind 等可导入）和 Markdown 大纲
- 专家评审（提示词 `test_case_reviewer.txt`，测试设计页可关）：用例写完后另起一次调用，让模型以评审者身份检查协议正确性
  （消息名、方向、顺序、定时器和原因值语义）、测试目的能否判定、是否与需求和测试点一致、实网用例是否依赖了网络侧控制；
  严重问题并入返工反馈，一般意见留在用例的 `review_notes` 里（页面和 Excel 可见）
- 用例分批并行生成，编号按矩阵行顺序统一（不同批次不再撞号）；输出被截断时自动把这一批对半拆开重试
- 设计规则（`core/design_rules.py`、`core/precondition_rules.py`，不调大模型）：核对小区频点（SSB / 载波子载波对齐、SSB 是否落在载波内、同步栅格）、
  消息内部的矛盾（setup 与 release 并存、同一路径重复、运行顺序）、特性前置条件（5 bit HARQ 进程号、TAR 触发 SR、epochTime 不能是过去时刻、测量间隙与 SMTC 冲突等）、
  measId 引用的测量对象 / 上报配置是否真的配了，以及 NTN 常见误写（空闲态写 T430 运行、NTN 小区 MIB.cellBarred 写 notBarred、1 / 2 / 5 ms 间隙不带 ncsgInd、
  RACH-less 切换缺 targetNTA）、
  扫描项每个取值有没有自己的判据（开 / 关对照两侧都要写）。错误会带着改法返工。前置条件规则可以在数据目录 `domain_rules/*.json` 里追加
- 判定资格（`core/verdict.py`）：每条用例和可执行用例带 `verdict_mode`：正式判定 / 仅统计（门限未批准）/ 冲突隔离（有未修正的设计错误，不自动判 PASS/FAIL）/ 待澄清，
  并写明 `verdict_reasons`；射频频点问题和标了 `rf_status=candidate` 的候选频点进 `preflight`（执行前向仪表回读实际值），不拦用例。页面、Excel 和各路线 JSON 都带
- 澄清落地核对（`core/clarify_sync.py`）：结论把字段 A 换成字段 B 后，用例里还留着 A、或没有一条用例用到 B，都会报出来；追溯矩阵不再把这类配置算成已覆盖。
  字段归到其他需求的用例里测时不算缺口，列出是哪条。用例可写 `depends_on_clarifications: ["CLR-…"]`，只在这条问题没回答时挂起这一条用例，不拦整条需求
- 只重写部分用例：生成用例的接口和 MCP `run_stage` 支持 `only_req_ids` / `only_row_ids`，其他用例和编号保持不动；澄清后页面上有“只重写这些用例”按钮
- 离线审计：`python scripts/audit_design.py <设计记录> [--bundle 协议或Amarisoft.json] [--xlsx testcases.xlsx] [--out report.json]`，
  一次查完以上各项和跨文件一致性，有未解释差异时退出码为 1
- 需人工复核标记：质量门收尾时把机器没把握的用例逐条标出 `needs_review` / `review_flags`（规则兜底生成、返工次数用完后质量门仍未通过、
  首轮评审问题返工后新稿未复审、需求配置冲突、待澄清），`test_case_spec.quality_summary` 给出总数。页面用例列表有“需人工复核”标签和汇总提示，
  Excel“测试用例”页的待确认列写明原因，测试设计文档新增“评审留痕与可信度”一节（需求是否经人工定稿、谁定稿、需复核用例数、终稿评审人）
- 测试设计完成后自动归档到“测试设计历史”
- 自动生成标准测试设计文档（HTML），支持固定 URL 查看与分享
- 可从历史记录重新载入当前会话，或继续生成测试用例

### 2.5) 评审修订终稿（只改最终生成物）

用例稿生成后，“测试用例”页底部有“评审修订终稿”：评审人把意见逐行写进去（行首写 `[TC-003]` / `ROW-002：` 指定对象，或在用例详情里点“对这条用例提意见”），系统修订并重新生成终稿。
只作用于最终测试设计稿（测试点 + 用例），不回头改需求和中间阶段。代码在 `core/final_revision.py`，提示词 `final_review_plan.txt` / `final_review_revise.txt`。

- 理解意见：每条意见判定为 修改 / 新增 / 删除 / 不采纳（给依据）/ 需改需求（终稿不改需求取值，提示去“需求澄清与定稿”）/ 无需修改，并复述 AI 的理解
- 只改受影响的用例：其他用例不动；改写结果过与生成用例时同一套闸门：
  - 追溯（req_ids / source_refs）、测试技术、测试环境锁定，改了就恢复并说明
  - 需求写明的配置、数值门限补回；改写动了需求取值的标出，默认不采纳
  - IE 按 TS 38.331 ASN.1 核对，有错先带错误让模型再改一次，仍不对的标“未通过核对”，采纳后用例标待澄清
  - 新增字段溯源：修订后多出来的 IE / 配置项 / 参数，在评审意见、需求、测试点和终稿其他用例里都找不到出处的，列出来，默认不勾选
  - 意见推翻测试点原来的目的或判据时，修订结果里带 `matrix_rows`，测试点与用例一起改（编号、需求、测试技术不动），改动列在差异里
  - 删除用例不能让需求失去覆盖
- 逐条看改前 / 改后（字段级差异，插一步不会让后面每步都算改了），勾选采纳 → 终稿 v2、v3…；改前整份终稿另存快照，可撤销最近一版
- 采纳必须有评审人；选中的修改里有未通过核对或带无出处新增字段的，接口要求显式 `confirm_risky=true`（页面弹窗确认后自动带上），任何调用方都绕不过去
- 测试设计文档多一节“评审修订记录”：每版的意见、处理结论、理由、采纳 / 未采纳的修改。采纳后可执行用例提示过期
- 接口：`POST /api/stage/revise/start`（`history_record_id`、`review_comments`、`reviewer`）→ 修订提案（存在记录目录，前端只回传采纳哪些）；
  `POST /api/final-review/accept`、`POST /api/final-review/revert`。用例稿整份重新生成后，之前的修订记录归档，版本从 v1 重新计

### 3) Bugzilla 需求接入

- “系统设置 → Bugzilla”填写地址和 API Key（兼容 Bugzilla 5.x，带 key 时走 JSON-RPC，不把 key 放进 URL），需求准备页填 Bug 编号读取
- 按 Bug 编号读取标题、状态、描述和评论，可排除机器人等评论作者，内容追加到需求描述，Bug 编号进入追溯矩阵
- 接口：`GET/POST /api/bugzilla/settings`、`POST /api/bugzilla/fetch`

### 4) 可执行用例（按验收方案分流）

每条测试用例按测试环境自动分流（`/api/stage/exec_cases/start`）：

| 验收方案 | 判定 | 导出格式 | 去向 |
| --- | --- | --- | --- |
| 实网手机 | 实网环境 + 手机类产品 | `artemis-case-library` v1，`profile=flash` | Artemis 用例库导入 |
| 实网模组 / AT 指令 | 实网环境 + 模组类产品，或用例含 AT 指令 | `artemis-case-library` v1，`profile=at` | AT Agent 用例库导入 |
| 模拟基站 | Amarisoft 环境 | `testflow-amarisoft-case` v2：关键 PHY/小区/核心网参数、需定制的消息 IE、步骤、期望信令、通过标准、需求配置落地情况 | Amarisoft Agent 生成配置并执行 |
| 协议流程 | 协议分析仪环境 | `testflow-protocol-test-requirement` v3：消息模板 + IE 覆盖值、信令流程、参数组合、检查点、规范条款、需求配置落地情况 | PRTest 后续编写 XML + Python |

**需求写明的配置不丢**（`utils/req_configs.py`）：

- 需求解析时把原文写明的配置（频段、频点、带宽、SCS、定时器、DRX/PSM、测量门限、IE 取值、拒绝原因、APN 等）原样记到 `explicit_configs`（name / value / source_text），综合评审丢掉时按 req_id 自动补回；测试设计和用例生成要求这些值原样进 `key_configuration` 和步骤参数
- 生成 Amarisoft / 协议仪表 case 时，把关联需求的 `explicit_configs` 和需求原文中的配置行一起交给 LLM，要求一字不改地落到 `cell_config` / `core_config` / `message_configs` 等字段
- 生成后逐项核对：每个 case 的 `requirement_configs` 标明每项需求配置 `applied`（已落地）/ `patched`（模型漏了，已按需求原值补入，`applied_to` 写明补到哪）/ `not_applicable` / `conflict`；bundle 的 `source_requirement.config_lines` 保留需求原文配置行并标出取值是否出现在 case 中（`other_route` 表示落在了其他平台的用例里，只有所有平台都没有才告警）
- 实网用例（Artemis / AT Agent）的 `expected_result` 会保留用例通过标准里的数值门限，模型改写时丢了就按原文补回；TCD 里写明的消息 IE 被模型漏掉时也按草稿补回
- bundle 顶部 `field_guide` 说明每个字段的含义，下游 Agent 无需额外文档；Excel 导出新增“需求配置落地”页

**由 TCD 投影，LLM 只做平台适配**：每条用例先由 `core/tcd.py: project()` 确定性映射出该平台的草稿（配置、消息内容、信令流程、判定点一个不少），
草稿作为 `{draft_json}` 交给路线 LLM 补平台细节；LLM 输出缺的字段、小区/核心网配置里漏掉的键会用草稿补回。LLM 不可用或失败时直接导出草稿，内容同样完整。
Amarisoft case 升到 v3、协议测试需求升到 v4（新增 `test_purpose`、`technique`、`references`、`procedure[].verdict`、协议路线的 `core_config`，都是新增字段，旧字段不变）。

各路线提示词在 `prompts/exec_case_*.txt`，可在“系统设置 → Prompt 模板”中调整（下拉框按流水线顺序列出，并标明每个模板用在哪个环节）。自定义过旧模板的，如果模板里没有 `{draft_json}` 会给出告警，建议恢复默认模板。

### 4.5) 逐轮执行计划、语义校验与规则库

导出 Amarisoft（v5）/ 协议仪表（v8）用例时，每条用例都由工具实例化成逐轮执行计划 `script_plan.runs[]`，
不再让下游 Agent 自己从模板和说明里推。流程（`core/run_plan.py`）：

1. 组合：参数扫描轴的笛卡尔积（`plan_combinations` / `applies_when` / `only_with` 收窄），每轮有稳定的 `run_key`（轴名=变体号），变体顺序变了也不会张冠李戴。
2. 变体推断：分支步骤（“仅 V1：”）、判据分支标签、兄弟取值替换命令参数、“步骤 N 不执行”、`IE 名 × 取值` 落到消息绑定、条件切换只引用变体点名的事件、正负边界拆样本。
3. 设计指令：人工评审确认过、工具推不出来的逐轮决定（TCD 的 `plan_directives`，由 `scripts/import_reviewed_plan.py` 从评审稿导入）。
4. 一致性修复：互斥参数只留选中项、判据只引用本轮分支、负向分支删除依赖接入的观察、取证在清理之前、REPEAT 展开、按需 SI 改为事件处理器、相对小区（“目标小区”）落到具体小区、“V1：…；V2：…”按本轮取值、期望 Complete 时 Accept 写明触发 IE。
5. 派生：`resolved_sequence`（每个动作有 `instance_id`）、`binding_trace`（选值 → 生效位置 → 回读方式）、占位符分类与守卫、`criterion_policy`（判据的模式 / 来源 / 批准状态 / 适用分支）。

门限未经产品批准的正式判据不降级，轮次带 `provisional_criteria` 和“结论记为 PROVISIONAL”守卫；期望建立在未确认假设上的轮次改为仅统计。

导出前 `core/semantic_check.py` 对最终动作序列做语义校验（SEM-* 通用规则 + 规则包里的协议规则），ERROR 只阻塞受影响的轮次（`status=blocked`、`blocked_by`），结果在每条用例的 `plan_check`。

规则库在 `core/rules/`：`generic.json`（词表、互斥参数组、占位符分类、通用语义规则）、`nr_ntn.json`（FR1 NTN n255/n256 频段、5GMM/EMM 原因值域、Registration/TAU Complete 触发条件、按需 SI、CHO 执行条件等，均注明 TS / Release / 条款），
`routes/amarisoft.json`（Amarisoft 步骤执行通道 `procedure[].via`）。新特性加一个 JSON 规则包（`applies_to.rat` / `min_release`）即可启用，不需要改代码；规则一律按字段和文字特征判断，不按用例编号。

离线工具：

```bash
python scripts/regenerate.py <pipeline_result.json> <输出目录> --revision V12 --checker <外部检查程序>   # 从设计记录重新导出
python scripts/import_reviewed_plan.py <pipeline_result.json> <评审稿目录> <输出记录> --label V11          # 导入人工评审决定
python scripts/plan_diff.py <旧目录> <新目录> <输出目录> --old-label V11 --new-label V12 --checker <外部检查程序>  # 逐项差异
python scripts/apply_scope_decision.py <记录> <输出记录> --tc TC-219 --clarification CLR-118 --reason "..." --decided-by 产品 --date 2026-12-26  # 产品确认不在测试范围：保留编号和追溯，零调度
```

### 5) 数据导出

- Excel 一次导出全流程：
  - 需求输入
  - 测试需求稿
  - 三人评审
  - 测试设计目标/矩阵（含测试技术、测试目的）
  - 测试用例（测试目的、参考条款、初始条件、关键配置、步骤）
  - 测试步骤（每步一行：发起方、方向、层、消息、期望、判定点）
  - 消息内容（每个 IE 一行：消息、IE 路径、取值、扫描参数）
  - 追溯矩阵（生成可执行用例后）
  - 用例分组（一级模块 / 二级模块及各自的用例数）
- 用例分组：每条用例带 `suite`（`level1` / `level2`），跟随它追溯到的需求。分组来自需求的 `group`（导入需求清单时由表格带出），没有时一级取需求的 feature、二级取需求本身。Excel 的“测试用例”“追溯矩阵”页带分组列，Amarisoft / 协议仪表 bundle 顶部有 `suites` 树、每条 case 有 `suite`，页面上的用例列表按分组折叠展示
  - RawJSON

### 6) 项目 / Product

- 每个测试设计都归属一个项目（Product），左侧边栏顶部切换“当前项目”，新生成的测试设计归档到当前项目
- “项目 / Product”页：新建、编辑、删除项目；可把“需求准备”页的产品特性和测试环境勾选保存为项目默认值，切换项目时自动勾选
- 项目资料：每个项目有自己的资料库，生成测试需求时自动检索“当前项目资料 + 公共资料”，命中片段标明来源
- 测试设计历史默认只显示当前项目，可勾选“显示全部项目”，也可以把记录移到其他项目
- 升级前的历史记录自动归到“默认项目”；默认项目不能删除，有测试设计的项目需先移走记录再删除
- 知识库（MCP）：“系统设置 → 知识库”只需填公共知识库的 MCP 地址（如 `http://aifoundry.example.com:8099/mcp/server/<id>/mcp`）；每个项目可在项目页另填自己知识库的 MCP 地址。调用方式为 JSON-RPC：先 `tools/list` 取工具清单，再 `tools/call`：有 `search_clauses` 的 3GPP 规范库（如 `https://3gpp.beeline.work/mcp`）按条款检索并整理成带 “TS 编号 版本 §条款” 引用的片段；其他知识库选带 `query` 参数的工具，传入带“引用来源”提示词的问题（`utils/mcp_kb.py`）。需要鉴权的知识库在“鉴权头 Authorization”里填 `Bearer <token>`，也可以把 `mcpServers` 配置 JSON 整段粘进地址框；鉴权头按地址存在数据目录 `config/kb-credentials.json`，接口只回显“已配置”。生成测试需求时同时检索项目知识库、公共知识库和本地资料，某个知识库连不上不影响其他来源（接口：`GET/POST /api/settings/kb`、`POST /api/settings/kb/test`）
- 默认知识库：出厂即配置 3GPP 规范库 `3gpp-kb`（`https://3gpp.beeline.work/mcp`，作公共知识库）和 Amarisoft 知识库 `amarisoft-kb`（`https://3gpp.beeline.work/amarisoft-mcp`），两者共用一个 MCP API Key：在“系统设置 → 知识库”填一次（同一主机的另一个地址自动沿用），或设环境变量 `TESTFLOW_KB_API_KEY`；也可以把两段 `mcpServers` 配置整段粘进第一个地址框，两个地址一起保存。没配 Key 时默认地址不发请求。把某个地址清空保存表示不用它
- Amarisoft 知识库（`core/amarisoft_kb.py`）：生成“Amarisoft 模拟基站用例”时，按制式 / 场景取配置模板（`get_amarisoft_template`），负向 NAS / 核心网用例取拒绝原因注入参数和免重启 Remote API（`lookup_cn_nas_abnormal`），放进提示词；生成后把 `cell_config` / `core_config` / `key_parameters` 的参数名逐个查官方参数库（`lookup_amarisoft_param`），小区频点跑 `calc_arfcn_ssb`，结果写进每条 case 的 `amarisoft_kb`，计算器报错的写进 `open_points`。Amarisoft 用例稿升到 v6，顶层带 `agent_rules`（4 条 MCP 作业规范，见 `CLAUDE.md`）和 `knowledge_bases`（地址，不含 Key）。测试设计阶段每条需求（前 4 条）也查一次 Amarisoft 文档（`search_amarisoft_docs`），助手问到 .cfg / Remote API / 模拟基站时同样会查。上机前预校验和排障：`python scripts/amarisoft_kb_check.py cfg|diag|arfcn|param ...`
- 各环节按需查知识库（`core/kb_tools.py`）：需求解析、三方评审、综合定稿、测试设计、补缺口、测试用例、用例评审、可执行用例、终稿评审修订（所有走 `core/llm.generate_json` 的调用）和助手，请求上都挂了 3gpp-kb / amarisoft-kb 的查询工具（OpenAI 兼容 function calling，24 个：`3gpp__lookup_asn1` / `lookup_cause` / `lookup_timer` / `lookup_procedure` / `decode_nas`…、`amarisoft__lookup_amarisoft_param` / `calc_arfcn_ssb` / `validate_amarisoft_config`…），模型拿不准时自己查，每次生成最多 6 次（`TESTFLOW_KB_TOOL_CALLS`）。查询次数和明细记在 `llm_usage.kb_lookups` / `kb_lookup_log`，随阶段结果和设计历史保存。模型接口不支持工具调用时自动退回预检索；“系统设置 → 知识库”可关闭（或 `TESTFLOW_KB_TOOLS=0`）。预检索仍然保留：测试用例阶段单独运行时也会检索一次。外部 Agent 可通过 TestFlow MCP 的 `kb_tools` / `kb_query` 直接查这两个知识库
- 开发时的 Agent 规则：`CLAUDE.md`、`.cursor/rules/mcp-kb.mdc`；`.mcp.json`（Claude Code）和 `.cursor/mcp.json`（Cursor）已配好两个知识库，Key 取环境变量 `TESTFLOW_KB_API_KEY`
- 资料检索规则（`utils/knowledge.py`）：
  - 可信度：用户粘贴 > 项目知识库 > 项目本地资料 > 公共知识库 > 公共本地资料，冲突时以项目资料为准；每个来源有条数上限，总字数不超过 6000，片段编号 `[K-n]`
  - 查询词：项目来源用需求原文；公共知识库用从需求里提取的协议关键词（流程、消息、定时器、条款号、频段）
  - 测试需求评审：三人评审后，最多 8 个问题先查知识库（产品行为类查项目知识库，协议类查公共知识库），有明确依据的由 AI 改答案并标出处，资料矛盾的留给用户确认
  - 测试设计：每条需求单独查项目和公共知识库，用于参数取值、定时器、信令流程和条款引用
  - 用到的资料写进设计历史和测试设计文档的“参考资料”
  - 配置了公共知识库后，需求准备页不再提供“存入公共资料”
  - 公共知识库是 3GPP 规范库（有 `lookup_asn1`）时，IE 闸门报错的 IE 会再问一次规范库（`core/spec_kb.py`）：离线 ASN.1 树（Rel-18）没收录、规范库最新版里有的字段降为 warning；规范库里也没有的，结论写上规范库版本作为依据；取值类型不对的附上 TS 38.523-1 的标准取值示例
- NAS / MAC CE 核对（`core/l3_ies.py`）：NAS 消息 IE 名按 TS 24.501 §8.2 消息表核对（中文 IE 名报错，已知写法按 38.523-1 标准消息内容改成标准 IE 和取值，IE 类型名改成 IE 名）；MAC CE 子头 LCID / eLCID 按 TS 38.321 §6.2.1 表核对（`core/asn1/mac_lcid_table.json`，`scripts/build_mac_lcid_table.py` 从规范库生成）
- 协议仪表导出闸门（`core/export_gate.py`，协议用例稿 v7）：`cell_config` 统一为 `{cells: [...]}`，中文键挪进 `notes`，TDD 小区 ul_arfcn 按 dl_arfcn 补、缺 dl_arfcn 的写待确认；`ies[].vary` 必须等于扫描项名（能确定的自动改，取值列表自动建扫描项）；空 `message_configs` 写待确认；NTN 小区带 `orbit_profile` / `channel_profile` 场景描述（轨道类型、高度、波束、上行同步参考点；信道模型、强弱场、多普勒时延按星历自动），完整轨道根数和衰落参数用仪表 3GPP 预置，判定依赖的数值才写 `explicit` 并要 `explicit_reason`，没写的从 satellite 说明提取或按仪表典型配置补；顶层带 `tester_actions`、`spec_baseline`、`content_sha256`（内容变了摘要就变）。已有的稿可以用 `python scripts/regate_protocol_bundle.py in.json out.json [--spec-kb <地址> --auth "Bearer <token>"]` 重过闸门升级到 v7
- 接口：`GET/POST /api/projects`、`GET/PUT/DELETE /api/projects/{id}`、`GET/POST /api/projects/{id}/docs`、`DELETE /api/projects/{id}/docs/{doc_id}`、`POST /api/design-history/{id}/project`

### 7) 测试设计历史目录

- 左侧菜单提供“测试设计历史”
- 每次完成“测试设计稿”都会自动生成一条历史记录
- 历史记录包含：
  - 原始需求输入
  - 产品通信背景与支持特性
  - 测试需求稿
  - 三人评审
  - 测试设计稿
  - 已生成的测试用例（如果后续执行过）
- 支持固定 URL 文档：
  - `/api/design-history/{record_id}/document`
- 支持从历史记录继续生成测试用例，无需重新跑前置设计

### 8) MCP 接口（给外部 agent 直接调用）

TestFlow 自带一个 MCP 服务（`testflow_mcp.py`），外部 agent（Claude Code、Cursor、自研 agent…）可以直接调用同一套流水线、设计记录和闸门，不用模拟网页操作。

**接入**

- HTTP（推荐，TestFlow 启动后就有）：`POST http://127.0.0.1:8010/mcp`（Streamable HTTP，JSON 应答）
  ```bash
  claude mcp add --transport http testflow http://127.0.0.1:8010/mcp
  ```
  只允许本机访问；用 `--host 0.0.0.0` 共享到局域网时必须设置环境变量 `TESTFLOW_MCP_TOKEN`，客户端带 `Authorization: Bearer <token>`。带非本机 `Origin` 的请求会被拒绝（防 DNS rebinding）。
- stdio（不开网页，进程内运行）：`python testflow_mcp.py`，链接里的地址取 `TESTFLOW_PUBLIC_URL`（默认 `http://127.0.0.1:8010`）。
- 协议：支持 2026-07-28（无状态：`server/discover`、请求 `_meta` 带版本）和 2025-11-25 / 2025-06-18 / 2025-03-26 / 2024-11-05（`initialize` 握手）。

**工具**

| 工具 | 作用 |
| --- | --- |
| `testflow_status` / `list_projects` | 大模型是否已配置、项目及其默认产品形态 / 测试环境 |
| `check_submission` / `get_submission_guide` | 需求材料预检（accept / reject / hold，带错误码和可直接回信的文字）；需求提交规范和 Excel 模板 |
| `parse_requirements` | 需求文本或需求文件（xlsx / csv / docx / pdf / txt，base64）→ 逐条需求，不调模型 |
| `start_generation` | 从需求开始跑（一键模式），`stop_after` 可停在 requirements / design / testcases / exec_cases；返回 `job_id`。需求可用 `attachments` 直接传 Word / PDF / Excel 附件；`source`（如邮件 Message-ID、需求方）写进记录并按 `external_ref` 去重；`callback_url` 任务结束时回调 |
| `run_stage` | 在已归档记录上继续跑 design（要求需求已定稿）/ testcases / exec_cases |
| `get_job` | 进度与结果摘要；`wait_seconds` 长轮询（≤55 秒） |
| `list_jobs` | 运行中 / 最近结束的任务，可按 `external_ref` / `requester` 过滤 |
| `cancel_job` | 取消任务 |
| `list_designs` / `get_design` | 记录列表（可按 `external_ref` / `thread_ref` / `requester` 过滤）；按 section（summary / requirements / clarifications / design / testcases / exec_cases / review）分页读取，`needs_review_only` 只看需人工复核的用例 |
| `answer_clarifications` | 回填需求方对 CLR 澄清问题的回答，并可用 `confirm_understanding` 确认需求理解（必须写 `answered_by`，回答照样按 38.331 核对） |
| `freeze_requirements` | 需求定稿（必须写确认人；阻塞问题清零、理解全部确认才行，或 `allow_pending`） |
| `propose_revision` | 终稿评审修订：按意见生成逐条改前改后的修订提案 |
| `accept_revision` | 采纳修订提案里的修改，生成终稿新版本（必须写评审人；未通过核对 / 无出处字段的修改要 `confirm_risky=true`） |
| `export_outputs` | 产出物：全流程 Excel、测试设计文档、测试架构图、各路线可执行用例 JSON；返回下载地址；`inline=true` 直接带文件内容（base64，远程 agent 可直接作邮件附件）；或 `save_to_dir` 直接存到本机目录 |

**全流程都能由 agent 完成**，包括需求定稿和采纳终稿修订。这两步以确认人 / 评审人名义记录，基线、修订记录和设计文档“评审留痕与可信度”里都标“经 MCP 提交”，
事后能分清哪些是网页上人点的、哪些是 agent 提交的。只想让人在网页上做这两步时设 `TESTFLOW_MCP_HUMAN_GATES=0`，这两个工具就不再出现。

典型流程：`start_generation(stop_after="requirements")` → `get_job` → `get_design(section="clarifications")` 把阻塞问题和理解卡片交给需求方 →
`answer_clarifications`（回答 + 确认理解）→ `freeze_requirements` → `run_stage("design")` → `run_stage("testcases")` →
`get_design(section="testcases", needs_review_only=true)` → （可选）`propose_revision` + `accept_revision` → `run_stage("exec_cases")` → `export_outputs`。

邮件等外部渠道接入（附件直传、去重、回调、澄清邮件往返、参考代码）见 [docs/EMAIL_AGENT_INTEGRATION.md](docs/EMAIL_AGENT_INTEGRATION.md)。同时运行的任务数可用 `TESTFLOW_MAX_CONCURRENT_JOBS` 限制（默认不限，超出的排队）。内网大模型不稳定时的重试、熔断（`TESTFLOW_LLM_RETRIES` / `TESTFLOW_LLM_BREAKER_FAILS` / `TESTFLOW_LLM_BREAKER_COOLDOWN`）、任务时间预算（`deadline_minutes` / `TESTFLOW_JOB_DEADLINE_MINUTES`）和降级交付见同一文档第 3 节。

产出物也可以直接下载：`GET /api/design-history/{record_id}/testcases.xlsx`、`/document`、`/map`、`/exec-cases/{route}.json`。

---

## 运行方式

### Windows 发布包（推荐）

1. 下载 `TestFlow-<版本>-win64.zip`，完整解压到任意目录
2. 双击 `start.bat`，浏览器会自动打开 `http://127.0.0.1:8010/`（端口被占用会自动顺延）
3. 首次使用在左下角“系统设置 → 大模型”里填写 OpenAI 兼容接口地址、API Key、模型名称，点“测试连接”后保存

发布包内置 Python，不需要另外安装。可选参数：`start.bat --port 9000`、`start.bat --host 0.0.0.0`（局域网访问）、`start.bat --no-browser`。

配置、项目、设计历史、RAG 文档和网页上改过的 Prompt 都在发布包的 `data\` 目录；升级时把旧版本的 `data\` 复制到新版本即可。

### 从源码运行

```bash
python -m venv .venv
. .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python run.py                 # 等价于 start.bat；数据默认写在源码目录
```

Windows 上也可以直接双击源码根目录的 `start.bat`：没有内置 Python 时，它会用系统 Python 创建 `.venv` 并安装依赖。

### 打 Windows 发布包

```bash
python scripts/build_windows_release.py --version 0.1.0
# 产物：release/TestFlow-0.1.0-win64.zip
```

脚本可以在 macOS / Linux / Windows 上运行，会从 nuget.org 下载官方 Windows Python（3.12）并从 PyPI 预装 win_amd64 依赖。

---

## 目录结构

```
main.py            FastAPI 接口
flow.py / nodes.py PocketFlow 流水线与各节点（只做编排）
core/              领域层：llm.py（LLM 运行时）、tcd.py（3GPP 测试用例描述与投影）、quality.py（质量门）、environments.py（测试环境能力）、events.py（任务事件流）、
                   run_plan.py（逐轮执行计划）、semantic_check.py（语义校验）、rulebook.py + rules/（规则库）、review_import.py（评审稿导入）
exec_cases.py      可执行用例（按验收方案分流）
tests/             离线测试（假 LLM）
schemas.py         JSON Schema
prompts/           各 agent 的默认 Prompt 模板
static/            Web 前端
utils/             LLM 客户端与配置、Bugzilla、RAG、路径
pocketflow/        PocketFlow 核心（约 100 行）
run.py             启动入口
start.bat          Windows 启动脚本
scripts/           打包脚本
packaging/windows/ 发布包附带的使用说明
```

## 大模型配置

只支持 OpenAI 兼容接口（`POST {base}/chat/completions`），在网页“系统设置 → 大模型”里配置，保存在数据目录的 `config/llm-settings.json`。接口只返回“是否已配置 key”，不回显 key 本身；修改接口地址时不会沿用旧 key。

LLM 运行时（`core/llm.py`）：

- 提示词模板的 `[System]` / `[User]` 两段分别作为 system / user 消息发送
- 输出不是合法 JSON 或不符合 schema 时，把上次输出和具体错误回灌给模型修正（自修复），不再原样重发
- `finish_reason=length`（输出被截断）时，批量任务自动对半拆批重试；单条任务要求模型精简后重写
- 顶层是对象的输出自动请求 JSON 模式（`response_format=json_object`），接口不支持时自动退回
- 参数兼容：接口不接受自定义 `temperature`，或要求用 `max_completion_tokens` 代替 `max_tokens`（部分推理模型）时，自动去掉 / 换用后重发，并记住这个接口的习惯
- “单次输出上限”可在大模型设置里填（默认 0 = 用接口默认值）；用例经常被截断时调大
- 同时在途的请求数全局限制为 4（环境变量 `TESTFLOW_LLM_CONCURRENCY` 可调）；限流 / 5xx / 网络错误退避重试，key 错、模型名错这类错误立即报出
- LLM 请求都在线程池里执行，生成过程中页面其他操作（助手、设置、历史）不受影响
- 每个阶段统计 LLM 调用、自修复、失败次数和 token 用量，显示在运行状态里（结果字段 `llm_usage`）

## 一键生成与助手

- 需求准备页“⚡ 一键生成全部”：需求评审 → 测试设计 → 测试用例 → 可执行用例一次跑完（`POST /api/stage/auto/start`），评审问题全部采用 AI / 知识库答案，各页面边跑边刷新；之后仍可回到任一页面改答案、分步重跑
- 进度通过 SSE 推送（`/api/stage/{job_id}/stream`），事件带序号；连接中断后浏览器自动重连并从断点续收，长任务不会因为网络抖动而“失败”
- 没配大模型时一键生成也能跑通：按规则给出每条需求一个正常流程测试点的骨架，方便先联调流程和导出格式
- 右下角助手能看到当前会话的需求、测试点、用例和告警摘要，可以直接问“TC-003 为什么用协议仪表”“REQ-002 还缺哪些异常场景”

## 测试

```bash
pip install -r requirements.txt pytest httpx
python -m pytest -q        # 用假 LLM 离线跑完整流水线
```

相关接口：`GET/POST /api/settings/llm`、`POST /api/settings/llm/test`。

## 关键接口

```
GET  /api/projects                           项目 / Product 列表
GET  /api/design-history?project_id=         历史测试设计列表（可按项目筛选）
GET  /api/design-history/{record_id}         历史测试设计详情
GET  /api/design-history/{record_id}/document 固定 URL 测试设计文档
POST /api/requirements/import                导入需求清单（xlsx / csv），返回需求文本和对应的编号、分组
POST /api/requirements/parse-text            粘贴的需求文本按行首需求编号拆成多条（mode=auto / numbered / none）
POST /api/stage/{stage}/start                启动阶段任务（design / testcases / exec_cases / auto / revise）；design 要求需求已定稿；
                                             auto 可带 stop_after；同一记录同一阶段已有任务在跑时返回 409
POST /api/stage/{job_id}/cancel              取消阶段任务（不写设计记录）
GET  /api/design-history/{record_id}/testcases.xlsx      按记录导出全流程 Excel
GET  /api/design-history/{record_id}/exec-cases/{route}.json  按路线下载可执行用例
POST /mcp                                    MCP 服务（见“MCP 接口”）
POST /api/clarify/view                       需求澄清页数据：澄清单、定稿状态、理解确认卡片、规范核对范围
POST /api/clarify/apply                      回填回答 / 采纳 / 豁免 / 重开、理解确认 → 核对回答 → 写回需求 → 影响分析
POST /api/clarify/freeze                     定稿（confirmer，allow_pending 时带待澄清定稿）
POST /api/clarify/export.xlsx                导出澄清单给需求方填写
POST /api/clarify/import                     读回填的澄清单，返回按 CLR 编号的回答
POST /api/clarify/spec-table                 上传规范取值表（JSON / CSV）
POST /api/export/testcases.xlsx              导出 Excel
```
