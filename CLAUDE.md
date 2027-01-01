# TestFlow 开发与测试设计规则

## 知识库 MCP

项目根目录的 `.mcp.json` 已配置两个知识库（Claude Code 打开本仓库即可用；Cursor 见 `.cursor/mcp.json`）：

| 名称 | 地址 | 内容 |
| --- | --- | --- |
| `3gpp-kb` | https://3gpp.beeline.work/mcp | Rel-17/18/19 共 152 份 3GPP 规范：条款、ASN.1、NAS 消息 / IE / Cause、定时器、TTCN-3 |
| `amarisoft-kb` | https://3gpp.beeline.work/amarisoft-mcp | Amarisoft 官网手册、6,653 条配置参数、315 条 Remote API、配置模板、频点计算、.cfg 预校验、排障规则 |

两者共用一个 API Key，放在环境变量 `TESTFLOW_KB_API_KEY`（不要写进仓库）。TestFlow 服务本身也默认接这两个地址，
Key 在“系统设置 → 知识库”里填一次即可（同一主机共用），或同样用 `TESTFLOW_KB_API_KEY`。

## 使用 3GPP + Amarisoft MCP 的强制规范

1. **先查标准再设计**：涉及协议流程、SIB/RRC IE、NAS Cause 或 Timer 时，优先调 3gpp-kb（`lookup_asn1` / `lookup_cause` / `lookup_timer` / `lookup_procedure`）确认标准定义，不要凭记忆写协议行为。
2. **严禁凭记忆编造 Amarisoft 字段与 API**：修改 .j2/.cfg 或 Remote API 脚本前，必须先用 amarisoft-kb 的 `get_amarisoft_template`、`lookup_amarisoft_param`、`lookup_amarisoft_api` 或 `lookup_cn_nas_abnormal` 核对准确字段名与层级；遇到实战技巧优先查 `search_amarisoft_docs(..., doc_type="wiki")`。
3. **配置生成后必须预校验**：凡涉及新频点/带宽/邻区切换，先调用 `calc_arfcn_ssb` 核验频段边界与 `ssb_nr_arfcn`；生成完整 .cfg 后调用 `validate_amarisoft_config`，有 Error 必须先修复再上机（命令行：`python scripts/amarisoft_kb_check.py cfg <文件>`）。
4. **失败排障先定性**：遇到基站报错或用例失败，先用 `diagnose_amarisoft_error` 区分是配置写法、API 传参、平台状态机还是 UE 流程问题；涉及 NAS 原始十六进制码流时，用 3gpp-kb 的 `decode_nas` 联合分析。

这 4 条同时写在 `core/amarisoft_kb.py` 的 `AGENT_RULES` 里，随 Amarisoft 用例导出（bundle 顶层 `agent_rules`），下游 Amarisoft Agent 照此执行。
改规则时三处（本文件、`.cursor/rules/mcp-kb.mdc`、`AGENT_RULES`）一起改。

## 代码约定

- 测试：`python -m pytest -q`（离线，不访问知识库；知识库调用用 monkeypatch 模拟 `utils.mcp_kb.mcp_rpc` / `call_tool`）。
- 知识库接入代码：`utils/mcp_kb.py`（地址、鉴权、JSON-RPC）、`core/spec_kb.py`（3GPP 规范库核对 IE）、`core/amarisoft_kb.py`（Amarisoft 用例核对）、
  `core/kb_tools.py`（各环节大模型按需查询知识库的 function calling）。新增调用大模型的环节请走 `core/llm.generate_json`，自动带上知识库工具。
  知识库没配 / 没 Key / 连不上时必须照常出结果，只少了核对信息。
