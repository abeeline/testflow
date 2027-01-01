"""TestFlow MCP 服务：让外部 agent（Claude Code、Cursor、自研 agent 等）直接调用 TestFlow。

两种接法，工具完全相同，和网页共用同一套流水线、任务、设计记录和闸门：

1) HTTP（推荐）：TestFlow 启动后就有 ``POST http://127.0.0.1:8010/mcp``（Streamable HTTP，JSON 应答）。
       claude mcp add --transport http testflow http://127.0.0.1:8010/mcp
   设了环境变量 ``TESTFLOW_MCP_TOKEN`` 时要带 ``Authorization: Bearer <token>``；监听 0.0.0.0（局域网）时必须设。
2) stdio：``python testflow_mcp.py``（不开网页，进程内直接跑），适合只认 stdio 的客户端。

协议：同时支持 2026-07-28（无状态：server/discover + 每个请求带 _meta）和 2025-11-25 及更早（initialize 握手）。
本服务本来就是无状态的，跨调用的状态都用显式句柄（job_id、record_id、proposal_id）作为工具参数传递。

设计原则：
- 长任务异步：start_generation / run_stage / propose_revision 立即返回 job_id，用 get_job（可长轮询）取进度和结果；
- 结果给摘要，细节按需取：get_design 按 section 分页取需求、测试点、用例、可执行用例，避免一次塞爆上下文；
- 全流程可由 agent 走完：需求定稿（freeze_requirements）和采纳终稿修订（accept_revision）默认开放，
  但必须写明确认人 / 评审人，记录、基线和设计文档里都标“经 MCP 提交”，事后能分清哪些是网页上人点的、哪些是 agent 提交的；
  高风险修订仍要显式 confirm_risky。只想让人在网页上做这两步时设 ``TESTFLOW_MCP_HUMAN_GATES=0`` 关掉；
- 产出物：export_outputs 给出 Excel、设计文档、测试架构图、可执行用例 JSON 的下载地址，或直接存到本机目录。
"""
import asyncio
import base64
import json
import os
import sys
from typing import Any, Awaitable, Callable, Dict, List, Optional

SERVER_NAME = "testflow"
SERVER_VERSION = "0.12.0"
SUPPORTED_VERSIONS = ["2026-07-28", "2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]
LEGACY_DEFAULT = "2025-11-25"  # initialize 握手的版本；2026-07-28 起没有 initialize
META_VERSION = "io.modelcontextprotocol/protocolVersion"
MAX_WAIT_SECONDS = 55
PAGE_LIMIT = 50
DEFAULT_INLINE_BYTES = 15 * 1024 * 1024
MAX_INLINE_BYTES = 40 * 1024 * 1024
MAX_ATTACHMENTS_TOTAL_BYTES = 50 * 1024 * 1024
MAX_REFERENCE_CHARS = 60000
STAGES = ["requirements", "design", "testcases", "exec_cases"]

INSTRUCTIONS = (
    "TestFlow 把蜂窝通信（3GPP）需求做成测试设计：需求评审 → 需求澄清与定稿 → 测试设计（测试点）→ 3GPP 风格测试用例（TCD）→ 可执行用例。\n"
    "典型用法：start_generation 传需求 → get_job(wait_seconds=50) 轮询到 completed → get_design 按 section 取结果。\n"
    "要人把关的做法：start_generation(stop_after='requirements') → get_design(section='clarifications') 把阻塞问题交给需求方 → "
    "answer_clarifications 回填需求方的回答并确认需求理解 → freeze_requirements 定稿 → run_stage(stage='design'/'testcases'/'exec_cases') → "
    "（可选）propose_revision + accept_revision 按评审意见修订终稿 → export_outputs 取 Excel / 设计文档 / 可执行用例。\n"
    "定稿和采纳修订以确认人 / 评审人名义记录，只在对方认可后调用，记录会标“经 MCP 提交”。\n"
    "结果里 needs_review=true 的用例是机器没把握的（规则兜底、质量门未通过、返工后未复审、配置冲突、待澄清），应提醒人优先复核；"
    "review.requirements.state 不是 frozen 时，说明需求没经过人工定稿。不要替需求方编造澄清答案。\n"
    "外部渠道（如邮件）：附件用 start_generation(attachments=[{filename, content_base64}]) 直接传（docx / pdf / xlsx / csv / txt），"
    "source 里写 external_ref（如 Message-ID）和 requester，重复投递会自动去重；export_outputs(inline=true) 直接拿到文件内容作附件回发。"
)


def _tf():
    import main  # 延迟导入：main 末尾会挂载本模块的 HTTP 路由

    return main


def human_gates_enabled() -> bool:
    return os.getenv("TESTFLOW_MCP_HUMAN_GATES", "1").strip().lower() not in ("0", "false", "no", "off")


class ToolError(Exception):
    """工具执行失败：作为 isError 结果返回给 agent（而不是 JSON-RPC 协议错误），让模型能看到原因并调整。"""


# ---------------------------------------------------------------- 工具定义

def _obj(props: Dict[str, Any], required: Optional[List[str]] = None) -> Dict[str, Any]:
    out = {"type": "object", "properties": props, "additionalProperties": False}
    if required:
        out["required"] = required
    return out


_STR = {"type": "string"}
_REQ_INPUT = {
    "description": "需求。字符串：整段文本（行首带 AR-123 / REQ-001 这类编号的多条需求会自动拆开）；数组：每项一条需求。",
    "anyOf": [{"type": "string"}, {"type": "array", "items": {"type": "string"}}],
}
_PROFILE = {"type": "object", "description": "产品形态与支持特性，如 {\"network_core_protocols\": [\"5G NR\", \"NTN\"], \"form_factor\": [\"模组\"]}。"
                                             "不传时用项目里保存的默认值。",
            "additionalProperties": {"type": "array", "items": {"type": "string"}}}
_ATTACHMENTS = {
    "type": "array", "maxItems": 20,
    "description": "需求附件（邮件附件等），每项 {filename, content_base64, role}。支持 .docx / .pdf / .xlsx / .csv / .txt / .md。"
                   "role：requirements（作为需求拆分）、reference（作为参考资料并入 rag_context）、auto（默认：表格当需求；"
                   "没有 requirements 文本和表格时第一个 Word / PDF 当需求，其余当参考资料）。Word 里带“编号 + 描述”表头的需求表会按表逐行导入。",
    "items": _obj({
        "filename": {"type": "string", "description": "文件名，靠扩展名识别类型"},
        "content_base64": {"type": "string"},
        "role": {"type": "string", "enum": ["auto", "requirements", "reference"], "default": "auto"},
    }, ["filename", "content_base64"]),
}
_SOURCE = {
    "type": "object", "additionalProperties": False,
    "description": "需求来源（外部渠道提交时填写），原样写进设计记录，list_designs / list_jobs 可按 external_ref、requester 查回。"
                   "带 external_ref 时同一来源不会重复生成（见 force_new）。",
    "properties": {
        "channel": {"type": "string", "description": "渠道，如 email"},
        "external_ref": {"type": "string", "description": "外部唯一编号，如邮件 Message-ID"},
        "requester": {"type": "string", "description": "需求方标识，如邮箱地址"},
        "requester_name": {"type": "string"},
        "subject": {"type": "string", "description": "邮件主题等，便于人辨认"},
        "thread_ref": {"type": "string", "description": "会话编号，如邮件 In-Reply-To / References 的首个 Message-ID"},
    },
}
_CALLBACK = {"type": "string", "description": "可选：任务结束（completed / failed / cancelled）时 POST 一次 JSON 到这个 http(s) 地址，"
                                              "内容与 get_job 相同并带 source。设了 TESTFLOW_MCP_TOKEN 时带 X-TestFlow-Signature: sha256=<HMAC>。"}
_DEADLINE = {"type": "number", "minimum": 0, "maximum": 1440,
             "description": "大模型时间预算（分钟，从开始运行算起）：到点后剩下的步骤按规则生成并标降级，任务照常完成，保证能交付。"
                            "不传用 TESTFLOW_JOB_DEADLINE_MINUTES（默认不限）"}
_ENVS = {"type": "array", "items": {"type": "string", "enum": ["REAL_NETWORK", "AMARISOFT", "PROTOCOL_ANALYZER"]},
         "description": "可用测试环境。不传时用项目默认值。"}

TOOLS: List[Dict[str, Any]] = [
    {"name": "testflow_status", "title": "TestFlow 状态",
     "description": "查看 TestFlow 是否可用：大模型是否已配置、有哪些项目、人工闸门是否对 agent 开放。第一次使用先调它。",
     "inputSchema": _obj({}), "annotations": {"readOnlyHint": True}},
    {"name": "kb_tools", "title": "知识库工具清单",
     "description": "列出 TestFlow 接入的知识库（3gpp-kb 3GPP 规范库、amarisoft-kb Amarisoft 知识库）可查询的工具及参数表。"
                    "设计、评审、写 Amarisoft 配置或脚本前需要核对协议定义 / Amarisoft 字段时，先看这里再用 kb_query 查。",
     "inputSchema": _obj({}), "annotations": {"readOnlyHint": True}},
    {"name": "kb_query", "title": "查询知识库",
     "description": "通过 TestFlow 查询知识库（用 TestFlow 已保存的 API Key）。tool 取 kb_tools 列出的名字（如 3gpp__lookup_asn1、"
                    "3gpp__lookup_cause、amarisoft__lookup_amarisoft_param、amarisoft__calc_arfcn_ssb、amarisoft__validate_amarisoft_config），"
                    "arguments 按该工具的参数表填。",
     "inputSchema": _obj({"tool": _STR, "arguments": {"type": "object"}}, ["tool"]), "annotations": {"readOnlyHint": True}},
    {"name": "list_projects", "title": "项目列表",
     "description": "列出项目（每个项目有自己的知识库和默认产品形态 / 测试环境）。",
     "inputSchema": _obj({}), "annotations": {"readOnlyHint": True}},
    {"name": "parse_requirements", "title": "解析需求输入",
     "description": "把需求文本或需求文件（xlsx / csv / docx / pdf / txt，base64）解析成逐条需求（带编号和分组），不调用大模型。"
                    "用来在正式生成前确认拆分是否正确。",
     "inputSchema": _obj({
         "text": {"type": "string", "description": "需求文本"},
         "mode": {"type": "string", "enum": ["auto", "numbered", "none"], "default": "auto",
                  "description": "auto：按行首需求编号拆；numbered：按 1. 2. 序号拆；none：整段一条"},
         "filename": {"type": "string", "description": "需求文件名（.xlsx / .csv / .docx / .pdf / .txt / .md）"},
         "content_base64": {"type": "string", "description": "需求文件内容（base64）"},
     }), "annotations": {"readOnlyHint": True}},
    {"name": "check_submission", "title": "需求材料预检",
     "description": "外部渠道（邮件等）提交前先预检需求材料，不调用大模型、不生成任何东西。参数和 start_generation 的需求部分相同。"
                    "返回 decision：accept（可以提交，warn 级问题写进回执）/ reject（退回需求方修改，reply_text 可直接作回信正文）/ "
                    "hold（TestFlow 自身问题，如大模型未配置，暂缓并通知管理员）。issues 每项带错误码、级别、说明和修改建议。",
     "inputSchema": _obj({
         "requirements": _REQ_INPUT,
         "attachments": _ATTACHMENTS,
         "split_mode": {"type": "string", "enum": ["auto", "numbered", "none"], "default": "auto"},
         "rag_context": {"type": "string"},
     }), "annotations": {"readOnlyHint": True}},
    {"name": "get_submission_guide", "title": "需求提交规范",
     "description": "给需求方看的《测试需求提交规范》（Markdown）、全部预检规则，以及 Excel 需求清单模板（base64）。退回需求方时附上。",
     "inputSchema": _obj({"include_template": {"type": "boolean", "default": True}}), "annotations": {"readOnlyHint": True}},
    {"name": "start_generation", "title": "开始生成测试设计",
     "description": "从需求开始跑流水线（一键模式：评审问题采用 AI / 知识库答案，阻塞的澄清问题保留并把相关用例标待澄清）。"
                    "立即返回 job_id，用 get_job 取进度和结果。stop_after='requirements' 时只做需求评审并归档记录，便于先让人澄清、定稿。"
                    "需求可以是 requirements 文本，也可以是 attachments 附件（Word / PDF / Excel），两者至少给一个。",
     "inputSchema": _obj({
         "requirements": _REQ_INPUT,
         "attachments": _ATTACHMENTS,
         "source": _SOURCE,
         "force_new": {"type": "boolean", "default": False,
                       "description": "source.external_ref 已有运行中的任务或设计记录时，默认直接返回已有的（deduplicated=true）；true 时仍新建"},
         "callback_url": _CALLBACK,
         "deadline_minutes": _DEADLINE,
         "split_mode": {"type": "string", "enum": ["auto", "numbered", "none"], "default": "auto"},
         "project_id": {"type": "string", "description": "项目编号（list_projects），决定用哪个知识库和默认配置"},
         "product_profile": _PROFILE,
         "test_environments": _ENVS,
         "test_types": {"type": "array", "items": {"type": "string", "enum": ["functional", "performance", "stability"]},
                        "description": "测试类型，默认只做功能"},
         "stop_after": {"type": "string", "enum": STAGES, "default": "exec_cases"},
         "expert_review": {"type": "boolean", "default": True, "description": "用例写完后是否再做一轮 LLM 专家评审"},
         "rag_context": {"type": "string", "description": "额外参考资料（3GPP 条款、运营商口径等）"},
     })},
    {"name": "run_stage", "title": "继续生成某一阶段",
     "description": "在已归档的设计记录上继续跑一个阶段：design（要求需求已定稿，或 allow_pending_clarification=true 带待澄清继续）、"
                    "testcases、exec_cases。立即返回 job_id。",
     "inputSchema": _obj({
         "record_id": _STR,
         "stage": {"type": "string", "enum": ["design", "testcases", "exec_cases"]},
         "only_req_ids": {"type": "array", "items": _STR, "description": "只用于 testcases：只重写这些需求的用例，其余用例和编号不变"},
         "only_row_ids": {"type": "array", "items": _STR, "description": "只用于 testcases：只重写这些测试点（ROW-…）的用例"},
         "allow_pending_clarification": {"type": "boolean", "default": False},
         "expert_review": {"type": "boolean", "default": True},
         "callback_url": _CALLBACK,
         "deadline_minutes": _DEADLINE,
     }, ["record_id", "stage"])},
    {"name": "get_job", "title": "查看任务",
     "description": "查看任务进度；wait_seconds>0 时等到任务结束或超时（最多 55 秒）再返回。完成后给出结果摘要、record_id 和文档链接。",
     "inputSchema": _obj({"job_id": _STR, "wait_seconds": {"type": "integer", "minimum": 0, "maximum": MAX_WAIT_SECONDS, "default": 0}},
                         ["job_id"]), "annotations": {"readOnlyHint": True}},
    {"name": "list_jobs", "title": "任务列表",
     "description": "列出内存里的任务（运行中的和最近结束的，服务重启后清空），可按 source.external_ref / requester 过滤。"
                    "外部 agent 丢了 job_id 时用它找回；重启后已归档的结果用 list_designs 找。",
     "inputSchema": _obj({"external_ref": _STR, "requester": _STR,
                          "status": {"type": "string", "enum": ["running", "completed", "failed", "cancelled"]}}),
     "annotations": {"readOnlyHint": True}},
    {"name": "cancel_job", "title": "取消任务", "description": "取消正在运行的任务，不写设计记录。",
     "inputSchema": _obj({"job_id": _STR}, ["job_id"]), "annotations": {"destructiveHint": False}},
    {"name": "list_designs", "title": "设计记录列表",
     "description": "列出已归档的测试设计记录（新的在前），可按项目、source.external_ref、source.thread_ref、requester 过滤。",
     "inputSchema": _obj({"project_id": _STR, "external_ref": _STR, "thread_ref": _STR, "requester": _STR,
                          "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20}}),
     "annotations": {"readOnlyHint": True}},
    {"name": "get_design", "title": "读取设计记录",
     "description": "按 section 读取设计记录：summary（概况 + 评审留痕）、requirements、clarifications（待需求方回答的澄清问题与定稿状态）、"
                    "design（测试点）、testcases（用例，可只看 needs_review）、exec_cases（可执行用例概况）、review（终稿修订记录）。列表按 offset/limit 分页。",
     "inputSchema": _obj({
         "record_id": _STR,
         "section": {"type": "string", "enum": ["summary", "requirements", "clarifications", "design", "testcases", "exec_cases", "review"],
                     "default": "summary"},
         "offset": {"type": "integer", "minimum": 0, "default": 0},
         "limit": {"type": "integer", "minimum": 1, "maximum": PAGE_LIMIT, "default": 20},
         "needs_review_only": {"type": "boolean", "default": False},
         "ids": {"type": "array", "items": {"type": "string"}, "description": "只取这些编号（req_id / row_id / tc_id）"},
     }, ["record_id"]), "annotations": {"readOnlyHint": True}},
    {"name": "answer_clarifications", "title": "回填澄清回答",
     "description": "把需求方对澄清问题（CLR 编号）的回答写回设计记录：answer 回答 / accept 采纳建议 / waive 豁免 / reopen 重开。"
                    "回答会按 TS 38.331 再核对，不合规的会被退回。只转达需求方本人的结论，不要自己编答案；answered_by 写需求方姓名。",
     "inputSchema": _obj({
         "record_id": _STR,
         "answers": {"type": "array", "items": _obj({
             "id": {"type": "string", "description": "澄清条目编号，如 CLR-003"},
             "action": {"type": "string", "enum": ["answer", "accept", "waive", "reopen"]},
             "answer": {"type": "string"},
         }, ["id", "action"])},
         "answered_by": {"type": "string", "description": "给出这些回答的需求方"},
         "confirm_understanding": {"type": "array", "items": {"type": "string"},
                                   "description": "需求方确认“AI 对需求的理解”无误的需求编号（get_design section=clarifications 的 cards）；[\"all\"] 表示全部。定稿前每条都要确认"},
     }, ["record_id", "answered_by"])},
    {"name": "export_outputs", "title": "导出产出物",
     "description": "导出设计记录的产出物：xlsx（全流程 Excel）、document（测试设计文档 HTML）、map（测试架构图 HTML）、exec_cases（各路线可执行用例 JSON）。"
                    "默认返回下载地址；inline=true 时直接在结果里带文件内容（base64，适合远程 agent 直接作邮件附件）；"
                    "save_to_dir 给一个 TestFlow 所在机器上的目录时直接把文件写进去并返回路径。结果里的 design 是交付摘要（数量、人工把关状态、待复核用例数）。",
     "inputSchema": _obj({
         "record_id": _STR,
         "formats": {"type": "array", "items": {"type": "string", "enum": ["xlsx", "document", "map", "exec_cases"]},
                     "description": "默认全部"},
         "inline": {"type": "boolean", "default": False, "description": "在结果里带文件内容（files[].content_base64）"},
         "max_inline_bytes": {"type": "integer", "minimum": 1, "maximum": MAX_INLINE_BYTES, "default": DEFAULT_INLINE_BYTES,
                              "description": "inline 时所有文件合计上限，超出的文件只给下载地址"},
         "save_to_dir": {"type": "string", "description": "可选：保存目录（绝对路径，不存在会创建）"},
     }, ["record_id"]), "annotations": {"readOnlyHint": False}},
    {"name": "propose_revision", "title": "终稿评审修订（生成提案）",
     "description": "按评审意见修订最终测试设计稿（只改用例稿，不改需求）。每行一条意见，行首可写 [TC-003] / ROW-002： 指定对象。"
                    "返回 job_id；完成后得到逐条改前改后差异的修订提案（proposal_id），需人在网页上逐条采纳。",
     "inputSchema": _obj({"record_id": _STR, "comments": {"type": "string"}, "reviewer": _STR},
                         ["record_id", "comments", "reviewer"])},
]

GATE_TOOLS: List[Dict[str, Any]] = [
    {"name": "freeze_requirements", "title": "需求定稿（人工闸门）",
     "description": "以确认人名义定稿需求，生成签名基线。只有在确认人本人已认可时才调用。",
     "inputSchema": _obj({"record_id": _STR, "confirmer": _STR, "note": _STR,
                          "allow_pending": {"type": "boolean", "default": False}}, ["record_id", "confirmer"])},
    {"name": "accept_revision", "title": "采纳终稿修订（人工闸门）",
     "description": "以评审人名义采纳修订提案中的修改，生成终稿新版本。未通过核对或带无出处字段的修改需要 confirm_risky=true。",
     "inputSchema": _obj({"record_id": _STR, "proposal_id": _STR, "accepted": {"type": "array", "items": {"type": "string"}},
                          "reviewer": _STR, "confirm_risky": {"type": "boolean", "default": False}, "note": _STR},
                         ["record_id", "proposal_id", "accepted", "reviewer"])},
]


def list_tools() -> List[Dict[str, Any]]:
    return TOOLS + (GATE_TOOLS if human_gates_enabled() else [])


# ---------------------------------------------------------------- 辅助

def _http_detail(exc: Exception) -> str:
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict):
        return str(detail.get("error") or json.dumps(detail, ensure_ascii=False))
    return str(detail or exc)


def _abs(ctx: Dict[str, Any], path: str) -> str:
    return (ctx.get("base_url") or "").rstrip("/") + path if path else ""


def _page(items: List[Any], offset: int, limit: int) -> Dict[str, Any]:
    offset, limit = max(0, int(offset or 0)), max(1, min(int(limit or 20), PAGE_LIMIT))
    chunk = items[offset:offset + limit]
    nxt = offset + len(chunk)
    return {"total": len(items), "offset": offset, "items": chunk, **({"next_offset": nxt} if nxt < len(items) else {})}


def _profile(selected: Optional[Dict[str, Any]], test_types: Optional[List[str]]) -> Dict[str, Any]:
    sel = {str(k): [str(v) for v in (vals or [])] for k, vals in (selected or {}).items() if vals}
    flat = [v for vals in sel.values() for v in vals]
    out: Dict[str, Any] = {"selected": sel, "selected_flat": flat, "selected_count": len(flat), "selected_groups": len(sel)}
    if test_types:
        out["test_types"] = list(test_types)
    return out


def _environments(ids: Optional[List[str]]) -> Dict[str, Any]:
    from core import environments as envs

    return envs.normalize_available({"selected_ids": list(ids or [])})


def _requirements(args: Dict[str, Any]) -> Dict[str, Any]:
    from utils.req_import import split_requirement_text

    raw = args.get("requirements")
    if isinstance(raw, list):
        reqs = [str(x).strip() for x in raw if str(x or "").strip()]
        return {"requirements": reqs, "meta": [], "warnings": [], "split_by": "list"}
    parsed = split_requirement_text(str(raw or ""), args.get("split_mode") or "auto")
    return parsed


def _b64(text: Any, label: str) -> bytes:
    import binascii

    try:
        return base64.b64decode(str(text or ""), validate=False)
    except (binascii.Error, ValueError) as exc:
        raise ToolError(f"{label} 的 content_base64 不是合法的 base64") from exc


def _collect_inputs(args: Dict[str, Any], strict: bool = True) -> Dict[str, Any]:
    """合并 requirements 文本和 attachments 附件：需求逐条拼起来（编号冲突时改名并提示），参考资料拼成 rag_context。

    strict=True（start_generation）：材料不能处理时直接报错；strict=False（check_submission）：把所有问题收集到 issues 里继续检查。
    返回里的 issues 是带错误码的问题清单（规则见 utils/intake.py）。"""
    from utils import doc_extract, intake
    from utils.req_import import MAX_REQUIREMENTS, parse_requirement_document

    issues: List[Dict[str, Any]] = []

    def fail(item: Dict[str, Any]) -> None:
        if strict:
            raise ToolError(f"{item['file']}：{item['message']}" if item.get("file") and item["file"] not in item["message"]
                            else item["message"])
        issues.append(item)

    def warn(code: str, message: str, **extra: Any) -> None:
        warnings.append(message)
        issues.append(intake.issue(code, message, **extra))

    sources: List[Dict[str, Any]] = []  # 每个需求来源：{"requirements", "meta", "label"}
    warnings: List[str] = []
    references: List[str] = []
    report: List[Dict[str, Any]] = []
    split_by: List[str] = []

    def note_split(parsed: Dict[str, Any], label: str) -> None:
        for w in parsed.get("warnings") or []:
            code = "NUMBERED_NOT_SPLIT" if "序号" in w else "DUPLICATE_IDS" if "重复" in w else "SHEET_ROW_WARNING"
            warn(code, f"{label}：{w}" if label != "requirements" else w, file="" if label == "requirements" else label)
        reqs = parsed.get("requirements") or []
        if parsed.get("split_by") == "none" and reqs and len(reqs[0]) > 300:
            warn("NO_REQ_IDS", intake.RULES["NO_REQ_IDS"][1], file="" if label == "requirements" else label)

    if args.get("requirements") not in (None, "", []):
        parsed = _requirements(args)
        if parsed["requirements"]:
            sources.append({**parsed, "label": "requirements"})
            note_split(parsed, "requirements")
            split_by.append(str(parsed.get("split_by") or ""))
    atts = [a for a in args.get("attachments") or [] if isinstance(a, dict)]
    if len(atts) > 20:
        fail(intake.issue("TOO_MANY_ATTACHMENTS", f"附件有 {len(atts)} 个，最多 20 个"))
        atts = atts[:20]
    decoded, total = [], 0
    for a in atts:
        name = str(a.get("filename") or "").strip() or "attachment"
        try:
            data = _b64(a.get("content_base64"), name)
        except ToolError as exc:
            fail(intake.issue("BAD_FILE", str(exc), file=name))
            continue
        total += len(data)
        if total > MAX_ATTACHMENTS_TOTAL_BYTES:
            fail(intake.issue("TOTAL_TOO_LARGE", f"附件合计超过 {MAX_ATTACHMENTS_TOTAL_BYTES // 1024 // 1024} MB"))
            break
        ext = doc_extract.ext_of(name)
        if ext not in doc_extract.SUPPORTED_EXTS:
            fail(intake.issue("LEGACY_DOC" if ext == ".doc" else "UNSUPPORTED_TYPE",
                              f"{name}：不支持的附件类型 {ext or '（无扩展名）'}，支持 {' / '.join(doc_extract.SUPPORTED_EXTS)}"
                              + ("（旧版 .doc 请另存为 .docx）" if ext == ".doc" else ""), file=name))
            continue
        decoded.append((name, data, ext, str(a.get("role") or "auto")))
    has_primary = bool(sources) or any(r == "requirements" or (r == "auto" and e in doc_extract.SHEET_EXTS)
                                       for _, _, e, r in decoded)
    guessed = not has_primary and sum(1 for _, _, e, r in decoded if r == "auto" and e not in doc_extract.SHEET_EXTS) > 1
    for name, data, ext, role in decoded:
        if role == "auto":
            # 没有别的需求来源时，第一个文档当需求，其余当参考资料；要别的分法请显式给 role
            role = "requirements" if ext in doc_extract.SHEET_EXTS or not has_primary else "reference"
            has_primary = True
        entry: Dict[str, Any] = {"filename": name, "bytes": len(data), "used_as": role}
        try:
            if role == "requirements":
                parsed = parse_requirement_document(name, data, args.get("split_mode") or "auto")
                sources.append({**parsed, "label": name})
                entry.update(kind=parsed["source"]["kind"], split_by=parsed["split_by"], requirements=len(parsed["requirements"]))
                split_by.append(f"{name}:{parsed['split_by']}")
                note_split(parsed, name)
                if parsed.get("context"):
                    references.append(f"【{name} 中需求表以外的说明】\n{parsed['context']}")
                    entry["context_chars"] = len(parsed["context"])
            else:
                doc = doc_extract.extract_document(name, data) if ext not in doc_extract.SHEET_EXTS else None
                if doc is None:  # 表格当参考资料：按行展开成文本
                    from utils.req_import import _read_rows

                    text = "\n".join(" | ".join(r) for r in _read_rows(name, data) if any(r))
                    kind = "sheet"
                else:
                    text, kind = doc["text"], doc["kind"]
                references.append(f"【参考资料：{name}】\n{text}")
                entry.update(kind=kind, chars=len(text))
        except ValueError as exc:
            entry["error"] = str(exc)
            report.append(entry)
            fail(intake.from_exception(exc, name))
            continue
        report.append(entry)
    if guessed:
        used = "、".join(f"{e['filename']}（{'需求' if e['used_as'] == 'requirements' else '参考资料'}）" for e in report)
        warn("ROLE_GUESSED", f"{intake.RULES['ROLE_GUESSED'][1]}本次：{used}")

    reqs: List[str] = []
    meta: List[Dict[str, Any]] = []
    any_meta = any(src.get("meta") for src in sources)
    seen: Dict[str, str] = {}
    for src in sources:
        src_meta = src.get("meta") or []
        for i, text in enumerate(src["requirements"]):
            reqs.append(text)
            if not any_meta:
                continue
            m = dict(src_meta[i]) if i < len(src_meta) else {"req_id": f"REQ-{len(reqs):03d}", "group": [src["label"]]}
            rid, n = m["req_id"], 2
            while m["req_id"] in seen:
                m["req_id"], n = f"{rid}-{n}", n + 1
            if m["req_id"] != rid:
                warn("DUPLICATE_IDS", f"{src['label']} 的需求编号 {rid} 与 {seen[rid]} 重复，本次按 {m['req_id']} 处理")
            seen[m["req_id"]] = src["label"]
            meta.append(m)
    if len(reqs) > MAX_REQUIREMENTS:
        fail(intake.issue("TOO_MANY_REQUIREMENTS", f"需求共 {len(reqs)} 条，超过上限 {MAX_REQUIREMENTS} 条，请分批提交"))
    rag = str(args.get("rag_context") or "")
    extra = "\n\n".join(references)
    if extra:
        room = max(0, MAX_REFERENCE_CHARS - len(rag))
        if len(extra) > room:
            warn("REFERENCE_TRUNCATED", f"参考资料共 {len(extra)} 字，超过 {MAX_REFERENCE_CHARS} 字上限，只用了前 {room} 字")
            extra = extra[:room]
        rag = (rag + "\n\n" + extra).strip() if extra else rag
    return {"requirements": reqs, "meta": meta, "warnings": warnings, "split_by": "; ".join(x for x in split_by if x) or "none",
            "rag_context": rag, "attachments": report, "issues": issues}


def _job_view(job: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    tf = _tf()
    events = job["events"].events
    progress: Dict[str, Any] = {}
    for ev in reversed(events):
        if ev["type"] == "node_running" and "step" not in progress:
            p = ev["payload"]
            progress["step"] = " · ".join(x for x in (p.get("label"), p.get("detail")) if x)
        if ev["type"] == "stage_progress" and "stage" not in progress:
            p = ev["payload"]
            progress["stage"] = f"{p.get('index')}/{p.get('total')} {p.get('label')}"
        if len(progress) == 2:
            break
    out: Dict[str, Any] = {"job_id": job["job_id"], "kind": job.get("stage"), "status": job.get("status"),
                           "created_at": job.get("created_at"), "progress": progress}
    if job.get("queued"):
        out["queued"] = True
    if job.get("source"):
        out["source"] = job["source"]
    if job.get("status") in ("failed", "cancelled"):
        err = job.get("error") or {}
        out["error"] = err.get("error") if isinstance(err, dict) else str(err)
        partial = (err.get("record_id") if isinstance(err, dict) else "") or job.get("history_record_id") or ""
        if job.get("status") == "failed" and partial and tf._valid_history_record_id(partial):
            try:
                out["partial"] = _record_summary(tf._load_design_history_record(partial), ctx)
                out["next"] = "前面阶段已归档：可以先 export_outputs 交付已完成的部分，或 run_stage 从失败的阶段重试"
            except Exception:  # noqa: BLE001
                pass
        if isinstance(err, dict) and err.get("failed_node"):
            out["failed_node"] = err["failed_node"]
    if job.get("status") == "completed":
        res = job.get("result") or {}
        summary: Dict[str, Any] = {"llm_usage": res.get("llm_usage_text") or ""}
        hist = res.get("design_history") or {}
        record_id = hist.get("record_id") or job.get("history_record_id") or ""
        if record_id and tf._valid_history_record_id(record_id):
            try:
                record = tf._load_design_history_record(record_id)
                summary.update(_record_summary(record, ctx))
            except Exception:  # noqa: BLE001 - 记录读不到时只给任务结果
                summary["record_id"] = record_id
        if res.get("revision_proposal"):
            summary["revision_proposal"] = _proposal_view(res["revision_proposal"])
        if res.get("pending_clarifications"):
            summary["pending_clarifications"] = len(res["pending_clarifications"])
        warnings = res.get("warnings") or []
        summary["warnings"] = warnings[:20] + ([f"…另有 {len(warnings) - 20} 条"] if len(warnings) > 20 else [])
        out["result"] = summary
    return out


def _record_summary(record: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    tf = _tf()
    s = tf._history_summary(record)
    rid = s["record_id"]
    exec_cases = record.get("executable_cases") if isinstance(record.get("executable_cases"), dict) else {}
    bundles = exec_cases.get("bundles") or {}
    return {
        "record_id": rid, "title": s["title"], "status": s["status"], "project_id": s["project_id"], "updated_at": s["updated_at"],
        "counts": {"requirements": s["requirement_count"], "test_points": s["matrix_row_count"], "testcases": s["testcase_count"],
                   "exec_cases": {k: len((b or {}).get("cases") or (b or {}).get("items") or []) for k, b in bundles.items()} if isinstance(bundles, dict) else {}},
        "review": tf.review_provenance(record),
        "quality_summary": ((record.get("test_case_spec") or {}).get("quality_summary")) or {},
        "document_url": _abs(ctx, s["document_url"]), "map_url": _abs(ctx, s["map_url"]),
        "web_url": _abs(ctx, "/"),
        **({"source": s["source"]} if s.get("source") else {}),
        "degraded": _degraded(record),
    }


def _degraded(record: Dict[str, Any]) -> Dict[str, Any]:
    """大模型失败（超时、断连、熔断、时间预算用完）后按规则兜底的部分：交付时要告诉需求方这些内容需人工复核。"""
    meta = ((record.get("test_design_spec") or {}).get("generation_meta")) or {}
    qs = ((record.get("test_case_spec") or {}).get("quality_summary")) or {}
    out = {"design_batches": list(meta.get("degraded_batches") or []), "fallback_testcases": int(qs.get("fallback") or 0)}
    out["any"] = bool(out["design_batches"] or out["fallback_testcases"])
    return out


def _proposal_view(p: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "record_id": p.get("record_id"), "proposal_id": p.get("proposal_id"), "version": p.get("version"),
        "comments": [{k: c.get(k) for k in ("comment_id", "text", "target", "understanding", "decision", "reason", "change_ids")}
                     for c in p.get("comments") or []],
        "changes": [{"change_id": c.get("change_id"), "op": c.get("op"), "tc_id": c.get("tc_id"), "title": c.get("title"),
                     "status": c.get("status"), "comment_ids": c.get("comment_ids"),
                     "unbacked_fields": (c.get("gate") or {}).get("unbacked") or [],
                     "diff": (c.get("diff") or [])[:12]} for c in p.get("changes") or []],
        "next": "请人在网页“测试用例 → 评审修订终稿”里逐条查看并采纳" if not human_gates_enabled()
                else "把改动给评审人看，认可后用 accept_revision 采纳（写明评审人；status=blocked 或有 unbacked_fields 的需 confirm_risky=true）",
    }


def _load(record_id: str) -> Dict[str, Any]:
    tf = _tf()
    if not tf._valid_history_record_id(record_id or ""):
        raise ToolError("record_id 不合法")
    try:
        return tf._load_design_history_record(record_id)
    except Exception as exc:  # noqa: BLE001
        raise ToolError(_http_detail(exc)) from exc


async def _start_job(stage: str, payload: Any, ctx: Optional[Dict[str, Any]] = None, callback_url: Any = None) -> Dict[str, Any]:
    tf = _tf()
    url = str(callback_url or "").strip()
    if url and not url.lower().startswith(("http://", "https://")):
        raise ToolError("callback_url 必须是 http(s) 地址")
    try:
        started = await tf.stage_start(stage, payload)
    except Exception as exc:  # noqa: BLE001
        raise ToolError(_http_detail(exc)) from exc
    if url:
        task = asyncio.create_task(_notify_when_done(started["job_id"], url, dict(ctx or {})))
        _CALLBACK_TASKS.add(task)
        task.add_done_callback(_CALLBACK_TASKS.discard)
        started["callback_url"] = url
    return {**started, "next": "调用 get_job(job_id, wait_seconds=50) 等待结果" + ("，或等 callback_url 收到通知" if url else "")}


_CALLBACK_TASKS: set = set()


def _post_json(url: str, body: bytes, headers: Dict[str, str]) -> int:
    import urllib.request

    req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/json", **headers})
    with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310 - 地址由已鉴权的调用方给出
        return resp.status


async def _notify_when_done(job_id: str, url: str, ctx: Dict[str, Any]) -> None:
    """任务结束后 POST 一次通知；失败按 2、8、30 秒重试三次，仍失败只记日志（调用方还可以用 get_job 轮询）。"""
    import hashlib
    import hmac

    tf = _tf()
    job = tf.stage_jobs.get(job_id) or {}
    task = job.get("task")
    if task is not None:
        await asyncio.wait({task})
    while job.get("status") == "running":  # 测试替身或没有 task 的情况
        await asyncio.sleep(0.5)
    body_obj = {"event": "job.finished", **_job_view(job, ctx), "source": job.get("source") or {}}
    body = json.dumps(body_obj, ensure_ascii=False, default=str).encode("utf-8")
    headers = {"X-TestFlow-Event": "job.finished", "X-TestFlow-Job": job_id}
    token = os.getenv("TESTFLOW_MCP_TOKEN", "").strip()
    if token:
        headers["X-TestFlow-Signature"] = "sha256=" + hmac.new(token.encode(), body, hashlib.sha256).hexdigest()
    for delay in (0, 2, 8, 30):
        if delay:
            await asyncio.sleep(delay)
        try:
            status = await asyncio.to_thread(_post_json, url, body, headers)
            if 200 <= status < 300:
                job["callback"] = {"url": url, "status": status}
                return
        except Exception as exc:  # noqa: BLE001
            job["callback"] = {"url": url, "error": str(exc)}
    print(f"[testflow-mcp] callback 失败：{url} job={job_id} {job.get('callback')}", file=sys.stderr)


# ---------------------------------------------------------------- 工具实现

async def t_status(args, ctx):
    tf = _tf()
    from utils.llm_client import LLMSettings

    llm = LLMSettings().public()
    return {
        "server": {"name": SERVER_NAME, "version": SERVER_VERSION},
        "llm": {"enabled": llm["enabled"], "model": llm["model"],
                "note": "" if llm["enabled"] else "大模型未配置：流水线仍可跑通，但只产出规则骨架（用例会标为规则兜底、需人工复核）。请在网页“系统设置 → 大模型”配置。"},
        "projects": [{"project_id": p["project_id"], "name": p.get("name")} for p in tf.project_store.list()],
        "human_gates_for_agents": human_gates_enabled(),
        "llm_health": _llm_health(),
        "max_concurrent_jobs": tf.max_concurrent_jobs(),
        "running_jobs": sum(1 for j in tf.stage_jobs.values() if j.get("status") == "running"),
        "web_url": _abs(ctx, "/"),
    }


def _llm_health() -> Dict[str, Any]:
    from core import llm

    st = llm.breaker.status()
    return {"open_breakers": [k.split("|")[-1] for k, v in st.items() if v["open"]],
            "endpoints": {k.split("|")[-1] or "default": v for k, v in st.items()},
            "retries": llm.TRANSPORT_RETRIES, "breaker_fails": llm.BREAKER_FAILS, "breaker_cooldown_s": llm.BREAKER_COOLDOWN}


async def t_projects(args, ctx):
    tf = _tf()
    return {"projects": [{"project_id": p["project_id"], "name": p.get("name"), "code": p.get("code"), "description": p.get("description"),
                          "default_product_profile": p.get("product_profile_selected") or {},
                          "default_test_environments": p.get("test_environment_ids") or []}
                         for p in tf.project_store.list()]}


async def t_parse(args, ctx):
    from utils.req_import import parse_requirement_document, split_requirement_text

    if args.get("content_base64"):
        name = args.get("filename") or "requirements.xlsx"
        content = _b64(args["content_base64"], name)
        try:
            return await asyncio.to_thread(parse_requirement_document, name, content, args.get("mode") or "auto")
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
    if not str(args.get("text") or "").strip():
        raise ToolError("请传 text 或 content_base64")
    return split_requirement_text(args["text"], args.get("mode") or "auto")


def _source_arg(args: Dict[str, Any]) -> Dict[str, str]:
    raw = args.get("source") if isinstance(args.get("source"), dict) else {}
    return {k: str(v).strip()[:500] for k, v in raw.items() if str(v or "").strip()}


def _matches(src: Any, external_ref: str = "", requester: str = "", thread_ref: str = "") -> bool:
    src = src if isinstance(src, dict) else {}
    return ((not external_ref or src.get("external_ref") == external_ref)
            and (not requester or str(src.get("requester") or "").lower() == requester.lower())
            and (not thread_ref or src.get("thread_ref") == thread_ref or src.get("external_ref") == thread_ref))


async def t_check(args, ctx):
    from utils import intake
    from utils.llm_client import LLMSettings

    parsed = await asyncio.to_thread(_collect_inputs, args, False)
    issues: List[Dict[str, Any]] = parsed["issues"]
    reqs, meta = parsed["requirements"], parsed["meta"]
    if not reqs and not any(i["level"] == "reject" for i in issues):
        issues.append(intake.issue("NO_REQUIREMENTS", "没有找到需求：没有可用的附件，正文里也没有需求。" + intake.RULES["NO_REQUIREMENTS"][1]))
    issues += intake.requirement_quality(reqs, meta)
    if not LLMSettings().public().get("enabled"):
        issues.append(intake.issue("LLM_NOT_CONFIGURED"))
    elif _llm_health()["open_breakers"]:
        issues.append(intake.issue("LLM_UNSTABLE"))
    order = {"reject": 0, "service": 1, "warn": 2}
    issues.sort(key=lambda i: order.get(i["level"], 3))
    decision = intake.decision(issues)
    ids = [m.get("req_id") for m in meta] or [f"第 {i + 1} 条" for i in range(len(reqs))]
    return {
        "decision": decision, "ok": decision == "accept",
        "counts": {lv: sum(1 for i in issues if i["level"] == lv) for lv in ("reject", "warn", "service")},
        "issues": issues,
        "reply_text": intake.reply_text([i for i in issues if i["audience"] == "requester"], len(reqs)),
        "requirements": {"count": len(reqs), "split_by": parsed["split_by"],
                         "preview": [{"req_id": rid, "text": t[:200]} for rid, t in list(zip(ids, reqs))[:50]]},
        "attachments": parsed["attachments"],
        "next": {"accept": "可以 start_generation（同样的参数）；warn 级问题写进回执",
                 "reject": "把 reply_text 回信给需求方，附上 get_submission_guide 的规范和模板",
                 "hold": "TestFlow 自身有问题（见 audience=operator 的条目），先通知管理员，需求方的邮件暂缓处理"}[decision],
    }


async def t_guide(args, ctx):
    from utils import intake

    return await asyncio.to_thread(intake.guide_payload, bool(args.get("include_template", True)))


async def t_start(args, ctx):
    tf = _tf()
    source = _source_arg(args)
    ref = source.get("external_ref", "")
    if ref and not args.get("force_new"):
        dup = next((j for j in tf.stage_jobs.values() if j.get("status") == "running" and _matches(j.get("source"), ref)), None)
        if dup:
            return {"deduplicated": True, "job_id": dup["job_id"], "status": "running",
                    "next": "这个来源已有运行中的任务，调用 get_job(job_id, wait_seconds=50) 等结果；要重新生成传 force_new=true"}
        items = await asyncio.to_thread(tf._list_design_history_records, "")
        hit = next((it for it in items if _matches(it.get("source"), ref)), None)
        if hit:
            return {"deduplicated": True, "record_id": hit["record_id"], "design": _record_summary(_load(hit["record_id"]), ctx),
                    "next": "这个来源已有设计记录，直接用 get_design / export_outputs；要重新生成传 force_new=true"}
    parsed = await asyncio.to_thread(_collect_inputs, args)
    reqs = parsed["requirements"]
    if not reqs:
        raise ToolError("没有需求：requirements 和 attachments 至少给一个，且附件里要能读到需求")
    project_id = tf.project_store.resolve_id(str(args.get("project_id") or ""))
    project = tf.project_store.get(project_id) or {}
    selected = args.get("product_profile") if args.get("product_profile") is not None else project.get("product_profile_selected")
    env_ids = args.get("test_environments") if args.get("test_environments") is not None else project.get("test_environment_ids")
    payload = tf.StageGenerateRequest(
        requirement_input=reqs, requirement_meta=parsed.get("meta") or None, rag_context=parsed["rag_context"],
        product_profile=_profile(selected, args.get("test_types")), test_environments=_environments(env_ids),
        project_id=project_id, expert_review=bool(args.get("expert_review", True)),
        stop_after=str(args.get("stop_after") or "exec_cases"), source=source or None,
        deadline_minutes=float(args.get("deadline_minutes") or 0))
    out = await _start_job("auto", payload, ctx, args.get("callback_url"))
    out["requirements"] = {"count": len(reqs), "split_by": parsed.get("split_by"),
                           "ids": [m.get("req_id") for m in parsed.get("meta") or []], "warnings": parsed.get("warnings") or []}
    if parsed["attachments"]:
        out["attachments"] = parsed["attachments"]
    if parsed["issues"]:
        out["issues"] = parsed["issues"]
    return out


async def t_run_stage(args, ctx):
    tf = _tf()
    record = _load(args.get("record_id", ""))
    stage = args.get("stage")
    if stage not in ("design", "testcases", "exec_cases"):
        raise ToolError("stage 必须是 design / testcases / exec_cases")
    payload = tf.StageGenerateRequest(
        requirement_input=record.get("requirement_input") or [], requirement_meta=record.get("requirement_meta") or None,
        requirement_spec=record.get("requirement_spec") or {}, persona_reviews=record.get("persona_reviews") or {},
        requirement_review_history=record.get("requirement_review_history") or {},
        test_design_spec=record.get("test_design_spec") or None, test_case_spec=record.get("test_case_spec") or None,
        product_profile=record.get("product_profile") or {}, test_environments=record.get("test_environments") or {},
        history_record_id=record["record_id"], project_id=record.get("project_id") or "",
        expert_review=bool(args.get("expert_review", True)),
        only_req_ids=args.get("only_req_ids") or None, only_row_ids=args.get("only_row_ids") or None,
        allow_pending_clarification=bool(args.get("allow_pending_clarification", False)),
        deadline_minutes=float(args.get("deadline_minutes") or 0))
    if stage == "testcases" and not (payload.test_design_spec or {}).get("integrated_matrix"):
        raise ToolError("这条记录还没有测试设计，先 run_stage(stage='design')")
    if stage == "exec_cases" and not (payload.test_case_spec or {}).get("testcases"):
        raise ToolError("这条记录还没有测试用例，先 run_stage(stage='testcases')")
    return await _start_job(stage, payload, ctx, args.get("callback_url"))


async def t_get_job(args, ctx):
    tf = _tf()
    job = tf.stage_jobs.get(str(args.get("job_id") or ""))
    if not job:
        raise ToolError("job 不存在（服务重启后任务会丢失，已归档的结果用 list_designs 找）")
    wait = max(0, min(int(args.get("wait_seconds") or 0), MAX_WAIT_SECONDS))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait
    cursor = len(job["events"].events)
    while job.get("status") == "running":
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        _, cursor = await job["events"].read(cursor, remaining)
    return _job_view(job, ctx)


async def t_list_jobs(args, ctx):
    tf = _tf()
    ref, who, status = str(args.get("external_ref") or ""), str(args.get("requester") or ""), str(args.get("status") or "")
    jobs = [j for j in tf.stage_jobs.values() if _matches(j.get("source"), ref, who) and (not status or j.get("status") == status)]
    jobs.sort(key=lambda j: j.get("created_at") or "", reverse=True)
    items = []
    for j in jobs[:50]:
        v = {k: j.get(k) for k in ("job_id", "stage", "status", "created_at", "history_record_id")}
        v["source"] = j.get("source") or {}
        if j.get("queued"):
            v["queued"] = True
        items.append(v)
    return {"total": len(jobs), "items": items}


async def t_cancel(args, ctx):
    tf = _tf()
    try:
        return await tf.stage_cancel(str(args.get("job_id") or ""))
    except Exception as exc:  # noqa: BLE001
        raise ToolError(_http_detail(exc)) from exc


async def t_list_designs(args, ctx):
    tf = _tf()
    items = await asyncio.to_thread(tf._list_design_history_records, str(args.get("project_id") or "").strip())
    ref, thread, who = (str(args.get(k) or "").strip() for k in ("external_ref", "thread_ref", "requester"))
    if ref or thread or who:
        items = [it for it in items if _matches(it.get("source"), ref, who, thread)]
    limit = max(1, min(int(args.get("limit") or 20), 100))
    keys = ("record_id", "title", "status", "project_id", "updated_at", "requirement_count", "matrix_row_count",
            "testcase_count", "final_version", "review_state", "needs_review_count", "source")
    return {"total": len(items), "items": [{k: it.get(k) for k in keys} for it in items[:limit]]}


def _tc_view(tc: Dict[str, Any]) -> Dict[str, Any]:
    keys = ("tc_id", "title", "technique", "priority", "status", "needs_review", "review_flags", "test_purpose", "references",
            "test_environment", "initial_conditions", "configuration", "message_contents", "procedure", "parameter_variations",
            "pass_fail", "requirement_configs", "open_points", "review_notes", "blocked_by", "trace", "suite")
    return {k: tc[k] for k in keys if tc.get(k) not in (None, "", [], {})}


async def t_get_design(args, ctx):
    tf = _tf()
    record = _load(args.get("record_id", ""))
    section = args.get("section") or "summary"
    offset, limit = args.get("offset") or 0, args.get("limit") or 20
    ids = {str(x) for x in args.get("ids") or []}
    if section == "summary":
        return _record_summary(record, ctx)
    spec = record.get("requirement_spec") or {}
    if section == "requirements":
        reqs = [r for r in spec.get("final_requirements") or [] if not ids or str(r.get("req_id")) in ids]
        return _page([tf._requirement_view(r) | {"req_id": r.get("req_id")} for r in reqs], offset, limit)
    if section == "clarifications":
        from core import clarify_stage

        view = clarify_stage.view(json.loads(json.dumps(spec, ensure_ascii=False)))
        items = (view["requirement_spec"].get("clarifications") or {}).get("items") or []
        items = [it for it in items if not ids or str(it.get("id")) in ids or str(it.get("req_id")) in ids]
        items.sort(key=lambda it: (it.get("status") != "open", not it.get("blocking")))
        keys = ("id", "req_id", "kind", "blocking", "status", "question", "suggestion", "field", "resolution")
        gate = view["gate"]
        unconfirmed = set(gate.get("unconfirmed") or [])
        cards = [c for c in view.get("cards") or [] if isinstance(c, dict) and str(c.get("req_id")) in unconfirmed][:20]
        return {"gate": {k: gate.get(k) for k in ("frozen", "stale", "unsigned", "ready_to_freeze", "blocking_open", "unconfirmed", "baseline")},
                "understanding_cards": cards,
                "next": "把 blocking=true 且 status=open 的问题和 understanding_cards（AI 对每条需求的理解）交给需求方；"
                        "回答和确认用 answer_clarifications 回填，然后 freeze_requirements 定稿",
                **_page([{k: it.get(k) for k in keys if it.get(k) not in (None, "")} for it in items], offset, limit)}
    if section == "design":
        design = record.get("test_design_spec") or {}
        rows = [r for r in design.get("integrated_matrix") or [] if not ids or str(r.get("row_id")) in ids or str(r.get("req_id")) in ids]
        return {"objectives": len(design.get("objectives") or []), "design_advice": (design.get("design_advice") or [])[:10],
                **_page(rows, offset, limit)}
    if section == "testcases":
        tcs = [tc for tc in (record.get("test_case_spec") or {}).get("testcases") or [] if isinstance(tc, dict)]
        if args.get("needs_review_only"):
            tcs = [tc for tc in tcs if tc.get("needs_review")]
        if ids:
            tcs = [tc for tc in tcs if str(tc.get("tc_id")) in ids or ids & {str(x) for x in (tc.get("trace") or {}).get("req_ids") or []}]
        return {"quality_summary": ((record.get("test_case_spec") or {}).get("quality_summary")) or {},
                **_page([_tc_view(tc) for tc in tcs], offset, min(int(limit), 10))}
    if section == "exec_cases":
        ex = record.get("executable_cases") or {}
        bundles = ex.get("bundles") or {}
        out = {"stale_reason": ex.get("stale_reason") or "",
               "routes": {k: {"format": (b or {}).get("format"), "cases": len((b or {}).get("cases") or (b or {}).get("items") or [])}
                          for k, b in bundles.items()} if isinstance(bundles, dict) else {},
               "note": "完整 JSON 很大，请在网页“可执行用例”页导出；这里只给概况和前几条"}
        first = []
        for route, b in (bundles.items() if isinstance(bundles, dict) else []):
            for c in ((b or {}).get("cases") or (b or {}).get("items") or [])[:2]:
                first.append({"route": route, **{k: c.get(k) for k in ("case_id", "tc_id", "title", "status") if c.get(k)}})
        out["sample"] = first
        return out
    if section == "review":
        revs = record.get("final_revisions") or []
        return {"version": tf._final_version(record), "revisions": revs[-10:], "review": tf.review_provenance(record)}
    raise ToolError(f"未知 section: {section}")


async def t_answer(args, ctx):
    tf = _tf()
    from core import clarify_stage
    from utils.fsio import record_lock

    by = str(args.get("answered_by") or "").strip()
    if not by:
        raise ToolError("answered_by 必填：写给出回答的需求方")
    answers = [{"id": a.get("id"), "action": a.get("action"), "answer": a.get("answer") or "", "by": by, "source": "mcp"}
               for a in args.get("answers") or [] if isinstance(a, dict)]
    confirm = [str(x) for x in args.get("confirm_understanding") or []]
    if not answers and not confirm:
        raise ToolError("answers 和 confirm_understanding 至少给一个")
    rid = str(args.get("record_id") or "")
    with record_lock(rid):
        record = _load(rid)
        spec = record.get("requirement_spec") or {}
        if not spec.get("final_requirements"):
            raise ToolError("这条记录没有需求稿")
        ids = [str(r.get("req_id")) for r in spec.get("final_requirements") or []]
        targets = ids if "all" in confirm else [x for x in confirm if x in ids]
        unknown = [x for x in confirm if x != "all" and x not in ids]
        confirmations = {rid: {"confirmed": True, "by": f"{by}（经 MCP 提交）"} for rid in targets}
        res = clarify_stage.apply_answers(spec, answers, by=f"{by}（经 MCP 提交）", confirmations=confirmations or None,
                                          apply_spec=True)
        view = clarify_stage.view(spec)
        record["requirement_spec"] = view["requirement_spec"]
        stale = []
        if res.get("changes") and (record.get("test_design_spec") or {}).get("integrated_matrix"):
            stale.append("需求被澄清改动，已有的测试设计 / 用例需要重新生成（run_stage）")
        # 在持锁的同一线程里写：放到别的线程去写会拿不到这把（按线程计的）锁而互等
        tf._write_design_history_record(record)
    gate = view["gate"]
    return {"applied": [x.get("id") for x in res.get("applied") or []],
            "rejected": res.get("rejected") or [], "skipped": res.get("skipped") or [],
            "understanding_confirmed": targets, **({"unknown_req_ids": unknown} if unknown else {}),
            "requirement_changes": res.get("changes") or [], "notes": stale,
            "gate": {k: gate.get(k) for k in ("frozen", "ready_to_freeze", "blocking_open", "unconfirmed")},
            "next": ("可以 freeze_requirements 定稿（写明确认人），然后 run_stage(stage='design')" if gate.get("ready_to_freeze")
                     else "还有阻塞问题或未确认理解的需求（见 gate），处理完再定稿；需求被澄清改动过的，理解要重新确认")}


_EXPORT_FORMATS = ("xlsx", "document", "map", "exec_cases")


def _safe_name(text: str) -> str:
    import re

    return re.sub(r'[\\/:*?"<>|\s]+', "_", str(text or "")).strip("_")[:60] or "testflow"


async def t_export(args, ctx):
    tf = _tf()
    record = _load(args.get("record_id", ""))
    rid = record["record_id"]
    formats = [f for f in (args.get("formats") or _EXPORT_FORMATS) if f in _EXPORT_FORMATS]
    if not formats:
        raise ToolError("formats 只能是 xlsx / document / map / exec_cases")
    has_cases = bool((record.get("test_case_spec") or {}).get("testcases"))
    bundles = ((record.get("executable_cases") or {}).get("bundles")) or {}
    base = f"/api/design-history/{rid}"
    files: List[Dict[str, Any]] = []
    notes: List[str] = []
    for f in formats:
        if f == "xlsx":
            if not has_cases:
                notes.append("还没有测试用例，Excel 只含需求和设计部分")
            files.append({"format": "xlsx", "name": "测试用例.xlsx", "url": _abs(ctx, f"{base}/testcases.xlsx"), "mime": tf.XLSX_MIME,
                          "_bytes": lambda r=record: tf.testcases_xlsx_bytes(tf.record_export_request(r))})
        elif f == "document":
            files.append({"format": "document", "name": "测试设计文档.html", "url": _abs(ctx, f"{base}/document"),
                          "mime": "text/html; charset=utf-8",
                          "_bytes": lambda r=record: tf._render_design_document_html(r).encode("utf-8")})
        elif f == "map":
            files.append({"format": "map", "name": "测试架构图.html", "url": _abs(ctx, f"{base}/map"), "mime": "text/html; charset=utf-8",
                          "_bytes": lambda r=record: tf.render_design_map_html(r).encode("utf-8")})
        elif f == "exec_cases":
            if not bundles:
                notes.append("还没有可执行用例，先 run_stage(stage='exec_cases')")
            stale = (record.get("executable_cases") or {}).get("stale_reason")
            if stale:
                notes.append(f"可执行用例已过期：{stale}")
            for route, b in bundles.items():
                files.append({"format": "exec_cases", "route": route, "name": f"可执行用例-{route}.json",
                              "url": _abs(ctx, f"{base}/exec-cases/{route}.json"), "mime": "application/json",
                              "_bytes": lambda b=b: tf._safe_json_text(b).encode("utf-8")})
    target = str(args.get("save_to_dir") or "").strip()
    inline = bool(args.get("inline"))
    budget = max(1, min(int(args.get("max_inline_bytes") or DEFAULT_INLINE_BYTES), MAX_INLINE_BYTES))
    prefix = _safe_name(record.get("title") or rid)
    d = None
    if target:
        from pathlib import Path

        d = Path(target).expanduser()
        if not d.is_absolute():
            raise ToolError("save_to_dir 必须是绝对路径")
        d.mkdir(parents=True, exist_ok=True)
    used = 0
    for item in files:
        item["filename"] = f"{prefix}-{item['name']}"
        if not (inline or d):
            continue
        data = await asyncio.to_thread(item["_bytes"])
        item["bytes"] = len(data)
        if d:
            path = d / item["filename"]
            path.write_bytes(data)
            item["path"] = str(path)
        if inline:
            if used + len(data) > budget:
                notes.append(f"{item['filename']}（{len(data)} 字节）超出 inline 上限 {budget} 字节，只给下载地址")
            else:
                import hashlib

                used += len(data)
                item["content_base64"] = base64.b64encode(data).decode("ascii")
                item["sha256"] = hashlib.sha256(data).hexdigest()
    for item in files:
        item.pop("_bytes", None)
    return {"record_id": rid, "review": tf.review_provenance(record), "design": _record_summary(record, ctx),
            "files": files, "notes": notes}


async def t_propose(args, ctx):
    tf = _tf()
    payload = tf.StageGenerateRequest(history_record_id=str(args.get("record_id") or ""),
                                      review_comments=str(args.get("comments") or ""), reviewer=str(args.get("reviewer") or ""))
    if not payload.reviewer.strip():
        raise ToolError("reviewer 必填")
    return await _start_job("revise", payload)


async def t_freeze(args, ctx):
    tf = _tf()
    from core import clarify_stage
    from utils.fsio import record_lock

    rid = str(args.get("record_id") or "")
    confirmer = str(args.get("confirmer") or "").strip()
    with record_lock(rid):
        record = _load(rid)
        spec = record.get("requirement_spec") or {}
        ok, info = clarify_stage.freeze(spec, confirmer=f"{confirmer}（经 MCP 提交）" if confirmer else "",
                                        note=str(args.get("note") or ""), allow_pending=bool(args.get("allow_pending")))
        if not ok:
            raise ToolError(info.get("reason") or "不能定稿")
        record["requirement_spec"] = spec
        # 在持锁的同一线程里写：放到别的线程去写会拿不到这把（按线程计的）锁而互等
        tf._write_design_history_record(record)
    return {"gate": info, "next": "run_stage(stage='design')"}


async def t_accept(args, ctx):
    tf = _tf()
    reviewer = str(args.get("reviewer") or "").strip()
    if not reviewer:
        raise ToolError("reviewer 必填")
    req = tf.FinalReviewAcceptRequest(record_id=str(args.get("record_id") or ""), proposal_id=str(args.get("proposal_id") or ""),
                                      accepted=list(args.get("accepted") or []), reviewer=f"{reviewer}（经 MCP 提交）",
                                      note=str(args.get("note") or ""), confirm_risky=bool(args.get("confirm_risky")))
    try:
        out = await asyncio.to_thread(tf.final_review_accept, req)
    except Exception as exc:  # noqa: BLE001
        raise ToolError(_http_detail(exc)) from exc
    return {"version": out["version"], "revision": out["revision"], "design": _record_summary(_load(req.record_id), ctx)}


async def t_kb_tools(args, ctx):
    from core import kb_tools

    tools, _ = await asyncio.to_thread(kb_tools.catalog)
    if not tools:
        return {"tools": [], "note": "知识库未接入（没配地址 / API Key、连不上，或在系统设置里关闭了按需查询）"}
    return {"tools": [{"name": t["function"]["name"], "description": t["function"]["description"],
                       "inputSchema": t["function"]["parameters"]} for t in tools]}


async def t_kb_query(args, ctx):
    from core import kb_tools

    name = str(args.get("tool") or "")
    _, route = await asyncio.to_thread(kb_tools.catalog)
    if name not in route:
        raise ToolError(f"没有这个知识库工具：{name}（先调 kb_tools 看清单）")
    text, ok = await asyncio.to_thread(kb_tools.execute, name, args.get("arguments") or {}, route)
    if not ok:
        raise ToolError(text)
    try:
        return json.loads(text)
    except ValueError:
        return {"text": text}


HANDLERS: Dict[str, Callable[[Dict[str, Any], Dict[str, Any]], Awaitable[Any]]] = {
    "kb_tools": t_kb_tools, "kb_query": t_kb_query,
    "testflow_status": t_status, "list_projects": t_projects, "parse_requirements": t_parse,
    "check_submission": t_check, "get_submission_guide": t_guide,
    "start_generation": t_start, "run_stage": t_run_stage, "get_job": t_get_job, "list_jobs": t_list_jobs, "cancel_job": t_cancel,
    "list_designs": t_list_designs, "get_design": t_get_design, "answer_clarifications": t_answer,
    "propose_revision": t_propose, "export_outputs": t_export, "freeze_requirements": t_freeze, "accept_revision": t_accept,
}
GATED = {t["name"] for t in GATE_TOOLS}


async def call_tool(name: str, args: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    if name in GATED and not human_gates_enabled():
        return _tool_result({"error": "管理员已关闭 agent 提交定稿 / 采纳修订（TESTFLOW_MCP_HUMAN_GATES=0），请让负责人在 TestFlow 网页上完成"
                                      f"（{_abs(ctx, '/')}）。"}, is_error=True)
    handler = HANDLERS.get(name)
    if handler is None:
        raise KeyError(name)
    try:
        data = await handler(args or {}, ctx)
    except ToolError as exc:
        return _tool_result({"error": str(exc)}, is_error=True)
    except Exception as exc:  # noqa: BLE001 - 工具内部错误也作为结果返回，agent 能看到原因
        return _tool_result({"error": f"{type(exc).__name__}: {exc}"}, is_error=True)
    return _tool_result(data)


def _tool_result(data: Any, is_error: bool = False) -> Dict[str, Any]:
    resources: List[Dict[str, Any]] = []
    text_data = data
    files = data.get("files") if isinstance(data, dict) else None
    if isinstance(data, dict) and isinstance(data.get("template"), dict) and data["template"].get("content_base64"):
        t = data["template"]
        resources.append({"type": "resource", "resource": {"uri": f"testflow:///{t['filename']}", "mimeType": t["mime"],
                                                           "blob": t["content_base64"], "_meta": {"filename": t["filename"]}}})
        text_data = {**data, "template": {**t, "content_base64": f"（{t['bytes']} 字节，见 structuredContent 或 resource 内容块）"}}
        files = None
    if isinstance(files, list) and any(isinstance(f, dict) and f.get("content_base64") for f in files):
        # 文件内容不重复塞进文本：文本里只留摘要，内容在 structuredContent.files[].content_base64 和 resource 块里
        slim = []
        for f in files:
            if isinstance(f, dict) and f.get("content_base64"):
                resources.append({"type": "resource", "resource": {
                    "uri": f.get("url") or f"testflow:///{f.get('filename')}", "mimeType": f.get("mime") or "application/octet-stream",
                    "blob": f["content_base64"], "_meta": {"filename": f.get("filename")}}})
                f = {**f, "content_base64": f"（{f.get('bytes')} 字节，见 structuredContent 或 resource 内容块）"}
            slim.append(f)
        text_data = {**data, "files": slim}
    text = json.dumps(text_data, ensure_ascii=False, default=str)
    out: Dict[str, Any] = {"content": [{"type": "text", "text": text}, *resources], "isError": is_error}
    if isinstance(data, dict):
        out["structuredContent"] = data
    return out


# ---------------------------------------------------------------- JSON-RPC

class RPCError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code, self.message, self.data = code, message, data


def _server_meta() -> Dict[str, Any]:
    return {"io.modelcontextprotocol/serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION}}


async def handle_message(msg: Any, ctx: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """处理一条 JSON-RPC 消息；通知（没有 id）返回 None。"""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return {"jsonrpc": "2.0", "id": msg.get("id") if isinstance(msg, dict) else None,
                "error": {"code": -32600, "message": "Invalid Request"}}
    is_notification = "id" not in msg
    try:
        result = await _dispatch(msg["method"], msg.get("params") or {}, ctx)
    except RPCError as exc:
        if is_notification:
            return None
        err = {"code": exc.code, "message": exc.message}
        if exc.data is not None:
            err["data"] = exc.data
        return {"jsonrpc": "2.0", "id": msg["id"], "error": err}
    except Exception as exc:  # noqa: BLE001
        if is_notification:
            return None
        return {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32603, "message": f"Internal error: {exc}"}}
    if is_notification:
        return None
    return {"jsonrpc": "2.0", "id": msg["id"], "result": result}


async def _dispatch(method: str, params: Dict[str, Any], ctx: Dict[str, Any]) -> Any:
    meta = params.get("_meta") if isinstance(params, dict) else None
    requested = (meta or {}).get(META_VERSION) if isinstance(meta, dict) else None
    if requested and requested not in SUPPORTED_VERSIONS:
        raise RPCError(-32022, "Unsupported protocol version", {"supported": SUPPORTED_VERSIONS, "requested": requested})
    if method.startswith("notifications/"):
        return None
    if method == "initialize":
        want = str(params.get("protocolVersion") or "")
        version = want if want in SUPPORTED_VERSIONS and want != "2026-07-28" else LEGACY_DEFAULT
        return {"protocolVersion": version, "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "title": "TestFlow 测试设计", "version": SERVER_VERSION},
                "instructions": INSTRUCTIONS}
    if method == "server/discover":
        return {"resultType": "complete", "supportedVersions": SUPPORTED_VERSIONS,
                "capabilities": {"tools": {"listChanged": False}}, "instructions": INSTRUCTIONS,
                "_meta": _server_meta(), "ttlMs": 300000, "cacheScope": "private"}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"resultType": "complete", "tools": list_tools(), "ttlMs": 60000, "cacheScope": "private", "_meta": _server_meta()}
    if method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str):
            raise RPCError(-32602, "tools/call 需要 name")
        if name not in {t["name"] for t in TOOLS + GATE_TOOLS}:
            raise RPCError(-32602, f"Unknown tool: {name}")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            raise RPCError(-32602, "arguments 必须是对象")
        res = await call_tool(name, args, ctx)
        return {"resultType": "complete", **res, "_meta": _server_meta()}
    if method in ("resources/list", "prompts/list"):
        key = method.split("/")[0]
        return {"resultType": "complete", key: [], "ttlMs": 60000, "cacheScope": "private"}
    raise RPCError(-32601, f"Method not found: {method}")


# ---------------------------------------------------------------- HTTP（挂到 FastAPI）

def _local_origin(origin: str, host: str) -> bool:
    from urllib.parse import urlsplit

    try:
        o = urlsplit(origin).hostname or ""
    except ValueError:
        return False
    h = (host or "").split(":")[0]
    return o in ("127.0.0.1", "localhost", "::1") or (bool(h) and o == h)


def install(app) -> None:
    from fastapi import Request
    from fastapi.responses import JSONResponse, Response

    @app.post("/mcp")
    async def mcp_endpoint(request: Request):
        token = os.getenv("TESTFLOW_MCP_TOKEN", "").strip()
        if token:
            import hmac

            if not hmac.compare_digest(request.headers.get("authorization", ""), f"Bearer {token}"):
                return JSONResponse({"error": "unauthorized"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
        else:
            client = (request.client.host if request.client else "") or ""
            if client not in ("127.0.0.1", "::1", "localhost", "testclient"):
                return JSONResponse({"error": "局域网访问 MCP 需要先设置 TESTFLOW_MCP_TOKEN"}, status_code=403)
        origin = request.headers.get("origin")
        if origin and not _local_origin(origin, request.headers.get("host", "")):
            return JSONResponse({"error": "origin not allowed"}, status_code=403)  # 防 DNS rebinding
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, status_code=400)
        ctx = {"base_url": str(request.base_url).rstrip("/"), "transport": "http"}
        if isinstance(body, list):  # 2025-03-26 的批量请求
            replies = [r for r in [await handle_message(m, ctx) for m in body] if r is not None]
            return JSONResponse(replies) if replies else Response(status_code=202)
        reply = await handle_message(body, ctx)
        if reply is None:
            return Response(status_code=202)
        return JSONResponse(reply)

    @app.get("/mcp")
    async def mcp_get():
        # 不提供服务端主动推送的 SSE 流（规范允许返回 405）
        return Response(status_code=405, headers={"Allow": "POST"})


# ---------------------------------------------------------------- stdio

async def _stdio_main() -> None:
    _tf()  # 导入应用（加载配置、项目、记录）
    base = os.getenv("TESTFLOW_PUBLIC_URL", "http://127.0.0.1:8010")
    ctx = {"base_url": base, "transport": "stdio"}
    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader()
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    out = sys.stdout

    async def respond(line: bytes):
        try:
            msg = json.loads(line)
        except ValueError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            reply = await handle_message(msg, ctx)
        if reply is not None:
            out.write(json.dumps(reply, ensure_ascii=False) + "\n")
            out.flush()

    pending = set()
    while True:
        line = await reader.readline()
        if not line:
            break
        if not line.strip():
            continue
        # 每条请求单独起任务：get_job 长轮询时不挡住其他请求
        t = asyncio.create_task(respond(line))
        pending.add(t)
        t.add_done_callback(pending.discard)
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


if __name__ == "__main__":
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    # stdout 只能输出协议消息；把库的打印都赶到 stderr
    _real_stdout = sys.stdout
    sys.stdout = sys.stderr
    try:
        import main  # noqa: F401
    finally:
        sys.stdout = _real_stdout
    asyncio.run(_stdio_main())
