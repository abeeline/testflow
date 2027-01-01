import os
import asyncio
import copy
import contextlib
import json
import base64
import uuid
import time
import re
import html
from urllib.parse import quote
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, PrivateAttr

from flow import (
    create_requirement_analysis_flow,
    create_exec_case_flow,
    create_test_case_flow,
    create_test_design_flow,
)
from core.clarification import owner_questions
from nodes import _requirement_view
from core import clarify_stage, final_revision, kb_tools, spec_checkers
from core.events import EventLog
from core.design_map import THEME_SYNC_SCRIPT, render_design_map_html, report_theme_css
from core.grouping import ensure_suite, requirement_group, suite_tree
from core.llm import JobCancelled, call_llm, check_cancelled, summarize_usage
from core.tcd import TECHNIQUE_LABELS, purpose_text
from utils.bugzilla import BugzillaSettings, bugs_to_requirement_text, fetch_bugs
from utils.mcp_kb import (KBCredentials, KBSettings, kb_ready, normalize_auth, normalize_mcp_url, parse_mcp_servers, query_kb,
                          retrieve as kb_retrieve, split_url_and_auth)
from utils.knowledge import (
    SCOPE_LABELS,
    extract_protocol_terms,
    format_context,
    is_product_question,
    protocol_query,
    ref_summary,
    resolve_question,
)
from utils.llm_client import LLMClient, LLMSettings
from utils.paths import CONFIG_DIR, HISTORY_DIR, PROJECTS_DIR, PROMPT_OVERRIDE_DIR, RAG_DIR, STATIC_DIR, prompt_path
from utils.project_store import DEFAULT_PROJECT_ID, ProjectStore, valid_project_id
from utils.rag_store import SimpleRAGStore
from utils.req_import import parse_requirement_sheet, split_requirement_text
from utils.fsio import atomic_write_text, record_lock


class PromptSettingsRequest(BaseModel):
    prompts: Dict[str, str]


class ExportTestCasesRequest(BaseModel):
    requirement_input: Optional[List[str]] = None
    requirement_spec: Optional[Dict[str, Any]] = None
    persona_reviews: Optional[Dict[str, Any]] = None
    requirement_review_history: Optional[Dict[str, Any]] = None
    test_design_spec: Optional[Dict[str, Any]] = None
    test_case_spec: Dict[str, Any]
    executable_cases: Optional[Dict[str, Any]] = None


class DesignDocumentPreviewRequest(BaseModel):
    """还没归档的设计结果，按归档文档同一个模板生成预览。"""
    requirement_input: Optional[List[str]] = None
    requirement_spec: Optional[Dict[str, Any]] = None
    persona_reviews: Optional[Dict[str, Any]] = None
    requirement_review_history: Optional[Dict[str, Any]] = None
    test_design_spec: Optional[Dict[str, Any]] = None
    test_case_spec: Optional[Dict[str, Any]] = None
    product_profile: Optional[Dict[str, Any]] = None
    test_environments: Optional[Dict[str, Any]] = None
    project_id: str = ""


class RAGUploadBase64Request(BaseModel):
    filename: str
    content_base64: str


class ProjectRequest(BaseModel):
    name: Optional[str] = None
    code: Optional[str] = None
    description: Optional[str] = None
    product_profile_selected: Optional[Dict[str, List[str]]] = None
    test_environment_ids: Optional[List[str]] = None
    kb_mcp_url: Optional[str] = None
    kb_authorization: Optional[str] = None  # 项目知识库的 Authorization 头；None 不改，空串清除


class KBSettingsRequest(BaseModel):
    mcp_url: str = ""  # 也可以整段粘贴 mcpServers 配置 JSON；里面同时有 amarisoft-kb 时一并保存
    timeout: Optional[int] = None
    max_query_chars: Optional[int] = None
    authorization: Optional[str] = None  # 公共知识库的 Authorization 头；None 不改，空串清除
    amarisoft_mcp_url: Optional[str] = None  # Amarisoft 知识库 MCP 地址；None 不改，空串表示不用
    amarisoft_authorization: Optional[str] = None  # 不填时沿用同一主机已保存的鉴权头（与 3gpp-kb 共用 API Key）
    agent_tools: Optional[bool] = None  # 各环节大模型按需查知识库（function calling）；None 不改


class KBTestRequest(KBSettingsRequest):
    query: str = "测试连接"
    target: str = "public"  # public / amarisoft：测哪个知识库（project_id 非空时测项目知识库）
    project_id: str = ""
    project_mcp_url: str = ""
    project_authorization: Optional[str] = None


class MoveHistoryRequest(BaseModel):
    project_id: str = Field(..., min_length=1)


class ChatTurn(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    message: str
    history: List[ChatTurn] = Field(default_factory=list)
    context: Optional[Dict[str, Any]] = None  # 当前会话摘要（需求、设计、用例、告警），让助手能回答“为什么这样设计”
    project_id: str = ""  # 需求准备页选了项目时传入：回答前先查该项目的知识库和项目资料
    use_kb: bool = True  # 助手输入框的“查资料”开关；关掉时只用会话上下文和模型自身知识回答


class RequirementImportRequest(BaseModel):
    filename: str
    content_base64: str


class RequirementTextRequest(BaseModel):
    text: str
    mode: str = "auto"  # auto：按行首需求编号拆；numbered：按序号拆；none：不拆


class RequirementHITLStartRequest(BaseModel):
    requirements: List[str] = Field(..., min_length=1)
    requirement_meta: Optional[List[Dict[str, Any]]] = None  # 需求清单导入时带来的编号和分组，与 requirements 一一对应
    rag_context: str = ""
    product_profile: Optional[Dict[str, Any]] = None
    test_environments: Optional[Dict[str, Any]] = None
    project_id: str = ""


class RequirementHITLNextRequest(BaseModel):
    open_question_answers: Optional[Dict[str, str]] = None


class StageGenerateRequest(BaseModel):
    requirement_input: Optional[List[str]] = None
    requirement_meta: Optional[List[Dict[str, Any]]] = None  # 与 requirement_input 一一对应：{"req_id", "group"}
    requirement_spec: Optional[Dict[str, Any]] = None
    rag_context: str = ""  # 一键全流程（auto）用
    persona_reviews: Optional[Dict[str, Any]] = None
    requirement_review_history: Optional[Dict[str, Any]] = None
    test_design_spec: Optional[Dict[str, Any]] = None
    test_case_spec: Optional[Dict[str, Any]] = None
    product_profile: Optional[Dict[str, Any]] = None
    test_environments: Optional[Dict[str, Any]] = None
    history_record_id: str = ""
    project_id: str = ""
    bug_ids: Optional[List[str]] = None
    route_overrides: Optional[Dict[str, str]] = None
    # 前端算出的输入指纹（测试用例 / 需求 / 产品形态 / Bug 各一段），随可执行用例保存，用来判断结果是否已过期
    input_fingerprint: Optional[Dict[str, str]] = None
    expert_review: bool = True  # 用例质量门里是否再让 LLM 以评审者身份检查一遍
    # 需求没定稿时生成测试设计：前端二次确认“带待澄清继续”后才传 true
    allow_pending_clarification: bool = False
    # 终稿评审修订（stage=revise）：评审意见（多行文本或 [{text, target}]）和评审人
    review_comments: Optional[Any] = None
    reviewer: str = ""
    # 只重新生成这些需求 / 测试点的用例（stage=testcases）：其余用例原样保留，编号不变
    only_req_ids: Optional[List[str]] = None
    only_row_ids: Optional[List[str]] = None
    # 一键生成（auto）跑到哪一步为止：requirements / design / testcases / exec_cases（默认全部）
    stop_after: str = "exec_cases"
    # 需求来源（外部渠道提交时带上，如邮件 agent）：{"channel", "external_ref", "requester", "requester_name", "subject"}，写进设计记录
    source: Optional[Dict[str, Any]] = None
    # 大模型时间预算（分钟）：到点后剩下的步骤按规则生成并标降级，任务照常完成。0 = 用 TESTFLOW_JOB_DEADLINE_MINUTES（默认不限）
    deadline_minutes: float = 0
    _last_shared: Any = PrivateAttr(default=None)  # 失败时用于报告出错节点


class ClarifyRequest(BaseModel):
    requirement_spec: Dict[str, Any]
    answers: Optional[List[Dict[str, Any]]] = None  # [{id, action: answer|accept|waive|reopen, answer, by}]
    confirmations: Optional[Dict[str, Any]] = None  # {req_id: {confirmed, note}}
    by: str = ""
    apply_spec_fixes: bool = True
    # 影响分析用：已经生成的下游产物（可选），返回时带 stale 标记
    test_design_spec: Optional[Dict[str, Any]] = None
    test_case_spec: Optional[Dict[str, Any]] = None
    exec_cases: Optional[Any] = None


class ClarifyFreezeRequest(BaseModel):
    requirement_spec: Dict[str, Any]
    confirmer: str = ""
    note: str = ""
    allow_pending: bool = False


class ClarifyImportRequest(BaseModel):
    filename: str = ""
    content_base64: str


class BugzillaSettingsRequest(BaseModel):
    url: str = Field(..., min_length=1)
    api_key: str = ""
    clear_key: bool = False


class LLMSettingsRequest(BaseModel):
    api_base: str = ""
    model: str = ""
    api_key: str = ""
    clear_key: bool = False
    timeout: Optional[int] = None
    max_tokens: Optional[int] = None  # 单次输出上限；0 = 用接口默认值


class BugzillaFetchRequest(BaseModel):
    ids: str = Field(..., min_length=1)
    excluded_authors: str = ""


app = FastAPI(title="TestFlow")
static_dir = str(STATIC_DIR)
design_history_dir = HISTORY_DIR
rag_store = SimpleRAGStore(RAG_DIR)  # 公共资料：所有项目共享
project_store = ProjectStore(PROJECTS_DIR)
bugzilla_settings = BugzillaSettings(CONFIG_DIR / "bugzilla-settings.json")
requirement_hitl_jobs: Dict[str, Dict[str, Any]] = {}
stage_jobs: Dict[str, Dict[str, Any]] = {}
# 网页上可修改的提示词模板，按流水线顺序排列；值是“哪个环节用它”，在系统设置的模板下拉框里显示
PROMPT_LABELS = {
    "req_parse.txt": "需求评审 · 需求解析",
    "review_spec_lawyer.txt": "需求评审 · 规范评审",
    "review_carrier.txt": "需求评审 · 运营商评审",
    "review_ux_advocate.txt": "需求评审 · 体验评审",
    "synthesis_arbiter.txt": "需求评审 · 综合定稿",
    "test_designer.txt": "测试设计 · 目标与测试点",
    "integrated_matrix_designer.txt": "测试设计 · 补齐未覆盖需求",
    "test_case_tcd.txt": "测试用例 · 编写 3GPP 用例",
    "test_case_reviewer.txt": "测试用例 · 专家评审",
    "exec_case_artemis.txt": "可执行用例 · Artemis（实网手机）",
    "exec_case_at_agent.txt": "可执行用例 · AT Agent（实网模组）",
    "exec_case_amarisoft.txt": "可执行用例 · Amarisoft 模拟基站",
    "exec_case_protocol.txt": "可执行用例 · 协议仪表",
    "final_review_plan.txt": "终稿评审修订 · 理解评审意见",
    "final_review_revise.txt": "终稿评审修订 · 按意见改写用例",
}
ALLOWED_PROMPT_FILES = set(PROMPT_LABELS)
app.mount("/static", StaticFiles(directory=static_dir), name="static")


design_history_dir.mkdir(parents=True, exist_ok=True)


def _valid_history_record_id(record_id: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9_-]{6,64}", record_id or ""))


def _history_record_dir(record_id: str) -> Path:
    if not _valid_history_record_id(record_id):
        raise HTTPException(status_code=404, detail="history记录不存在")
    return design_history_dir / record_id


def _history_record_json_path(record_id: str) -> Path:
    return _history_record_dir(record_id) / "record.json"


def _history_document_path(record_id: str) -> Path:
    return _history_record_dir(record_id) / "design_document.html"


def _history_document_url(record_id: str) -> str:
    return f"/api/design-history/{record_id}/document"


def _history_map_url(record_id: str) -> str:
    return f"/api/design-history/{record_id}/map"


def _safe_json_text(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, indent=2)
    except Exception:
        return str(value)


def _history_title(requirement_input: List[str], requirement_spec: Dict[str, Any]) -> str:
    reqs = requirement_spec.get("final_requirements", []) if isinstance(requirement_spec, dict) else []
    if isinstance(reqs, list):
        for item in reqs:
            if isinstance(item, dict) and str(item.get("title", "")).strip():
                return str(item.get("title")).strip()
    for raw in requirement_input or []:
        text = str(raw or "").strip()
        if text:
            return text[:80]
    return "未命名测试设计"


def _history_meta_counts(record: Dict[str, Any]) -> Dict[str, int]:
    requirement_spec = record.get("requirement_spec", {}) if isinstance(record, dict) else {}
    test_design_spec = record.get("test_design_spec", {}) if isinstance(record, dict) else {}
    test_case_spec = record.get("test_case_spec", {}) if isinstance(record, dict) else {}
    return {
        "requirements": len(requirement_spec.get("final_requirements", []) if isinstance(requirement_spec, dict) else []),
        "objectives": len(test_design_spec.get("objectives", []) if isinstance(test_design_spec, dict) else []),
        "matrix_rows": len(test_design_spec.get("integrated_matrix", []) if isinstance(test_design_spec, dict) else []),
        "testcases": len(test_case_spec.get("testcases", []) if isinstance(test_case_spec, dict) else []),
    }


def _record_project_id(record: Dict[str, Any]) -> str:
    """升级前的历史记录没有 project_id，统一视为默认项目。"""
    return project_store.resolve_id(str(record.get("project_id", "") or ""))


def review_provenance(record: Dict[str, Any]) -> Dict[str, Any]:
    """这份设计经过了哪些人工把关、哪些还是机器草稿。文档、历史列表和 MCP 都用它，评审人一眼能看出可信度。"""
    spec = record.get("requirement_spec") if isinstance(record.get("requirement_spec"), dict) else {}
    gate = clarify_stage.gate_status(spec) if (spec or {}).get("final_requirements") else {}
    base = (gate or {}).get("baseline") or {}
    if gate.get("frozen"):
        req_state = "frozen_with_pending" if base.get("allow_pending") else "frozen"
    elif gate.get("unsigned") and not gate.get("stale_by_content"):
        req_state = "unsigned"
    elif gate.get("stale"):
        req_state = "stale"
    else:
        req_state = "not_frozen"
    qs = ((record.get("test_case_spec") or {}).get("quality_summary")) or {}
    revs = record.get("final_revisions") if isinstance(record.get("final_revisions"), list) else []
    exec_cases = record.get("executable_cases") if isinstance(record.get("executable_cases"), dict) else {}
    return {
        "requirements": {"state": req_state, "label": REQ_STATE_LABELS[req_state],
                         **{k: base.get(k) for k in ("version", "confirmer", "frozen_at", "pending_req_ids") if base.get(k)},
                         "blocking_open": len(gate.get("blocking_open") or []), "unconfirmed": len(gate.get("unconfirmed") or [])},
        "testcases": {k: qs.get(k) for k in ("total", "needs_review", "fallback", "unresolved", "reworked_unreviewed",
                                             "config_conflict", "pending_clarification") if k in qs}
                     | ({"expert_review": qs.get("expert_review")} if qs.get("expert_review") else {}),
        "final_review": {"version": _final_version(record), "revisions": len(revs),
                         "reviewers": sorted({str(r.get("reviewer")) for r in revs if r.get("reviewer")})},
        "exec_cases_stale": str(exec_cases.get("stale_reason") or ""),
    }


REQ_STATE_LABELS = {
    "frozen": "需求已定稿",
    "frozen_with_pending": "需求带待澄清定稿",
    "unsigned": "需求基线签名无效（需重新定稿）",
    "stale": "需求定稿后又改过（基线过期）",
    "not_frozen": "需求未经人工定稿（一键模式或带待澄清继续）",
}


def _render_provenance_html(record: Dict[str, Any]) -> str:
    p = review_provenance(record)
    r, t, f = p["requirements"], p["testcases"], p["final_review"]
    req_line = r["label"] + (f"：基线 v{r.get('version')}，{r.get('confirmer', '')} 于 {r.get('frozen_at', '')} 确认" if r.get("version") and r["state"].startswith("frozen") else "")
    if r.get("blocking_open") or r.get("unconfirmed"):
        req_line += f"（阻塞问题 {r.get('blocking_open', 0)} 条待回答、理解未确认 {r.get('unconfirmed', 0)} 条）"
    rows = [["需求", req_line]]
    if t:
        ex = t.get("expert_review") or {}
        rows.append(["测试用例", f"共 {t.get('total', 0)} 条，需人工重点复核 {t.get('needs_review', 0)} 条（规则兜底 {t.get('fallback', 0)}、"
                                 f"质量门仍未通过 {t.get('unresolved', 0)}、返工后未复审 {t.get('reworked_unreviewed', 0)}、"
                                 f"配置冲突 {t.get('config_conflict', 0)}），待澄清 {t.get('pending_clarification', 0)} 条"])
        rows.append(["专家评审（LLM）", f"已评审：严重 {ex.get('major', 0)}、一般 {ex.get('minor', 0)}" if ex.get("reviewed") else "未进行"])
    rows.append(["终稿人工评审", f"v{f['version']}，已采纳 {f['revisions']} 次修订" + (f"，评审人：{'、'.join(f['reviewers'])}" if f["reviewers"] else "")
                 if f["revisions"] else "尚未进行（当前是机器生成稿）"])
    if p["exec_cases_stale"]:
        rows.append(["可执行用例", p["exec_cases_stale"]])
    return ("<p>下表说明这份设计经过了哪些人工把关。标为“需人工重点复核”的用例在 Excel“测试用例”页的待确认列里写明了原因。</p>"
            + _render_html_kv_table(rows))


def _history_summary(record: Dict[str, Any]) -> Dict[str, Any]:
    counts = _history_meta_counts(record)
    record_id = str(record.get("record_id", ""))
    return {
        "record_id": record_id,
        "project_id": _record_project_id(record),
        "project_name": project_store.name_of(_record_project_id(record)),
        "title": record.get("title", "未命名测试设计"),
        "status": record.get("status", "design_completed"),
        "created_at": record.get("created_at", ""),
        "updated_at": record.get("updated_at", ""),
        "requirement_count": counts["requirements"],
        "objective_count": counts["objectives"],
        "matrix_row_count": counts["matrix_rows"],
        "testcase_count": counts["testcases"],
        "has_testcases": counts["testcases"] > 0,
        "final_version": _final_version(record),
        "review_state": review_provenance(record)["requirements"]["state"],
        "needs_review_count": int((((record.get("test_case_spec") or {}).get("quality_summary")) or {}).get("needs_review") or 0),
        "document_url": _history_document_url(record_id),
        "map_url": _history_map_url(record_id),
        "source": record.get("source") if isinstance(record.get("source"), dict) else {},
    }


def _render_html_list(items: Any) -> str:
    arr = [str(x).strip() for x in (items or []) if str(x).strip()]
    if not arr:
        return "<p>无</p>"
    return "<ul>" + "".join(f"<li>{html.escape(x)}</li>" for x in arr) + "</ul>"


def _render_html_kv_table(rows: List[List[str]]) -> str:
    if not rows:
        return "<p>无</p>"
    body = "".join(
        f"<tr><th>{html.escape(str(k))}</th><td>{html.escape(str(v))}</td></tr>"
        for k, v in rows
    )
    return f"<table><tbody>{body}</tbody></table>"


def _render_test_environment_lines(test_environments: Dict[str, Any]) -> List[str]:
    if not isinstance(test_environments, dict):
        return []
    display = test_environments.get("display")
    if isinstance(display, list):
        lines = [str(x).strip() for x in display if str(x).strip()]
        if lines:
            return lines
    details = test_environments.get("selected_details")
    if isinstance(details, list):
        lines = []
        for item in details:
            if not isinstance(item, dict):
                continue
            label = str(item.get("label", "")).strip()
            desc = str(item.get("description", "")).strip()
            priority = str(item.get("priority", "")).strip()
            prefix = f"{priority}. " if priority else ""
            if label and desc:
                lines.append(f"{prefix}{label}: {desc}")
            elif label:
                lines.append(f"{prefix}{label}")
        if lines:
            return lines
    return []


def _format_test_environment_cell(env: Any) -> tuple[str, str]:
    if not isinstance(env, dict):
        return ("未指定", "")
    primary = str(env.get("primary_label") or env.get("primary") or "未指定").strip() or "未指定"
    alternatives = env.get("alternative_labels")
    if not isinstance(alternatives, list) or not alternatives:
        alternatives = env.get("alternatives") if isinstance(env.get("alternatives"), list) else []
    alt_text = "、".join(str(x).strip() for x in alternatives if str(x).strip())
    rationale = str(env.get("rationale", "")).strip()
    risk = str(env.get("availability_risk", "")).strip()

    parts = [primary]
    if alt_text:
        parts.append(f"备选: {alt_text}")
    if rationale:
        parts.append(f"依据: {rationale}")
    return ("；".join(parts), risk)


def _parse_answer_map(answer_map: Dict[str, Any], source_round: int) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if not isinstance(answer_map, dict):
        return out
    for raw_key, raw_answer in answer_map.items():
        answer = str(raw_answer or "").strip()
        if not answer:
            continue
        key = str(raw_key or "")
        req_id, question = "", key
        if "::" in key:
            req_id, question = key.split("::", 1)
        out.append(
            {
                "source_round": source_round,
                "req_id": req_id.strip(),
                "question": question.strip(),
                "answer": answer,
            }
        )
    return out


def _merge_answered_questions(existing: Any, additions: Any) -> List[Dict[str, Any]]:
    merged: Dict[tuple[str, str], Dict[str, Any]] = {}
    for item in list(existing or []) + list(additions or []):
        if not isinstance(item, dict):
            continue
        req_id = str(item.get("req_id", "")).strip()
        question = str(item.get("question", "")).strip()
        answer = str(item.get("answer", "")).strip()
        if not question or not answer:
            continue
        merged[(req_id, question)] = {
            "source_round": int(item.get("source_round", 0) or 0),
            "req_id": req_id,
            "question": question,
            "answer": answer,
            "source": str(item.get("source") or "用户"),
        }
        if str(item.get("basis") or "").strip():
            merged[(req_id, question)]["basis"] = str(item["basis"]).strip()
    return list(merged.values())


def _build_requirement_review_history(rounds: Any, answered_questions: Any) -> Dict[str, Any]:
    round_list = [item for item in (rounds or []) if isinstance(item, dict)]
    answered_list = [item for item in (answered_questions or []) if isinstance(item, dict)]
    return {
        "rounds": round_list,
        "answered_questions": answered_list,
        "answered_count": len(answered_list),
    }


def _render_history_review_table(items: List[Dict[str, Any]]) -> str:
    if not items:
        return "<p>无</p>"
    rows = []
    for it in items:
        rows.append(
            "<tr>"
            f"<td>{html.escape(str(it.get('req_id', '')))}</td>"
            f"<td>{html.escape('；'.join(str(x) for x in it.get('issues', []) or []))}</td>"
            f"<td>{html.escape('；'.join(str(x) for x in it.get('open_questions', []) or []))}</td>"
            f"<td>{html.escape(str(it.get('rewrite_suggestion', '')))}</td>"
            "</tr>"
        )
    return (
        "<table><thead><tr><th>需求ID</th><th>问题项</th><th>待确认问题</th><th>改写建议</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
    )


def _render_answered_question_table(items: Any) -> str:
    rows = [it for it in (items or []) if isinstance(it, dict)]
    if not rows:
        return "<p>无</p>"
    body = []
    for item in rows:
        body.append(
            "<tr>"
            f"<td>{html.escape(str(item.get('source_round', '')))}</td>"
            f"<td>{html.escape(str(item.get('req_id', '')))}</td>"
            f"<td>{html.escape(str(item.get('question', '')))}</td>"
            f"<td>{html.escape(str(item.get('answer', '')))}</td>"
            f"<td>{html.escape(str(item.get('source', '用户')))}</td>"
            f"<td>{html.escape(str(item.get('basis', '')))}</td>"
            "</tr>"
        )
    return (
        "<table><thead><tr><th>来源轮次</th><th>需求ID</th><th>已确认问题</th><th>确认结果</th><th>确认方</th><th>依据</th></tr></thead>"
        f"<tbody>{''.join(body)}</tbody></table>"
    )


def _render_knowledge_refs_table(record: Dict[str, Any]) -> str:
    """参考资料：测试需求分析（最后一轮）和测试设计阶段用到的资料片段。"""
    rows: List[tuple] = []
    rounds = ((record.get("requirement_review_history") or {}).get("rounds") or []) if isinstance(record.get("requirement_review_history"), dict) else []
    last_round = rounds[-1] if rounds and isinstance(rounds[-1], dict) else {}
    for item in last_round.get("knowledge_refs", []) or []:
        rows.append(("测试需求分析", item))
    for item in ((record.get("knowledge_refs") or {}).get("design") or []) if isinstance(record.get("knowledge_refs"), dict) else []:
        rows.append(("测试设计", item))
    if not rows:
        return "<p>无</p>"
    body = "".join(
        "<tr>"
        f"<td>{html.escape(stage)}</td>"
        f"<td>{html.escape(str(it.get('ref', '')))}</td>"
        f"<td>{html.escape(str(it.get('scope_label', '')))}</td>"
        f"<td>{html.escape(str(it.get('filename', '')))}</td>"
        "</tr>"
        for stage, it in rows if isinstance(it, dict)
    )
    return f"<table><thead><tr><th>阶段</th><th>编号</th><th>来源</th><th>文档</th></tr></thead><tbody>{body}</tbody></table>"


def _render_design_document_html(record: Dict[str, Any]) -> str:
    requirement_input = record.get("requirement_input", []) or []
    product_profile = record.get("product_profile", {}) if isinstance(record.get("product_profile"), dict) else {}
    test_environments = record.get("test_environments", {}) if isinstance(record.get("test_environments"), dict) else {}
    requirement_spec = record.get("requirement_spec", {}) if isinstance(record.get("requirement_spec"), dict) else {}
    persona_reviews = record.get("persona_reviews", {}) if isinstance(record.get("persona_reviews"), dict) else {}
    requirement_review_history = record.get("requirement_review_history", {}) if isinstance(record.get("requirement_review_history"), dict) else {}
    test_design_spec = record.get("test_design_spec", {}) if isinstance(record.get("test_design_spec"), dict) else {}
    reqs = requirement_spec.get("final_requirements", []) if isinstance(requirement_spec.get("final_requirements"), list) else []
    objectives = test_design_spec.get("objectives", []) if isinstance(test_design_spec.get("objectives"), list) else []
    matrices = test_design_spec.get("coverage_matrices", []) if isinstance(test_design_spec.get("coverage_matrices"), list) else []
    integrated = test_design_spec.get("integrated_matrix", []) if isinstance(test_design_spec.get("integrated_matrix"), list) else []
    title = record.get("title") or _history_title(requirement_input, requirement_spec)
    updated_at = record.get("updated_at", "")
    project_name = project_store.name_of(_record_project_id(record))

    req_rows = []
    for item in reqs:
        req_rows.append(
            "<tr>"
            f"<td>{html.escape(str(item.get('req_id', '')))}</td>"
            f"<td>{html.escape(str(item.get('title', '')))}</td>"
            f"<td>{html.escape(str(item.get('priority', '')))}</td>"
            f"<td>{html.escape('、'.join(str(x) for x in item.get('rat_scope', []) or []))}</td>"
            f"<td>{html.escape(' / '.join(str(x) for x in ((item.get('acceptance') or {}).get('pass_fail', []) or [])))}</td>"
            "</tr>"
        )
    req_table = (
        "<table><thead><tr><th>需求ID</th><th>标题</th><th>优先级</th><th>RAT范围</th><th>通过标准</th></tr></thead>"
        f"<tbody>{''.join(req_rows)}</tbody></table>"
        if req_rows
        else "<p>无</p>"
    )

    # 分组：一级模块 / 二级模块，各有多少测试点和用例
    req_by_id = {str(r.get("req_id")): r for r in reqs if isinstance(r, dict) and r.get("req_id")}
    tcs = [t for t in (record.get("test_case_spec") or {}).get("testcases", []) or [] if isinstance(t, dict)]
    tc_tree = {(g["name"], c["name"]): c["count"] for g in suite_tree([{"case_id": t.get("tc_id"), "suite": ensure_suite(t, req_by_id)} for t in tcs])
               for c in g["children"]}
    point_tree = suite_tree([{"case_id": r.get("row_id"), "suite": ensure_suite({"trace": {"req_ids": [r.get("req_id")]}}, req_by_id)}
                             for r in test_design_spec.get("integrated_matrix", []) or [] if isinstance(r, dict)])
    group_rows = []
    for g in point_tree:
        for i, c in enumerate(g["children"]):
            first = f"<td rowspan=\"{len(g['children'])}\">{html.escape(g['name'])}<br/><small>{g['count']} 个测试点</small></td>" if i == 0 else ""
            group_rows.append(f"<tr>{first}<td>{html.escape(c['name'])}</td><td>{c['count']}</td>"
                              f"<td>{tc_tree.get((g['name'], c['name']), '') if tcs else '未生成'}</td></tr>")
    group_table = (
        "<table><thead><tr><th>一级模块</th><th>二级模块</th><th>测试点</th><th>测试用例</th></tr></thead>"
        f"<tbody>{''.join(group_rows)}</tbody></table>"
        if group_rows
        else "<p>无</p>"
    )

    review_sections = []
    for label, key in [("规范评审", "spec"), ("运营商评审", "carrier"), ("现网体验评审", "ux")]:
        reviews = (persona_reviews.get(key) or {}).get("reviews", []) if isinstance(persona_reviews.get(key), dict) else []
        review_sections.append(f"<section><h3>{html.escape(label)}</h3>{_render_history_review_table(reviews)}</section>")

    obj_rows = []
    for item in objectives:
        obj_rows.append(
            "<tr>"
            f"<td>{html.escape(str(item.get('objective_id', '')))}</td>"
            f"<td>{html.escape('、'.join(str(x) for x in item.get('linked_reqs', []) or []))}</td>"
            f"<td>{html.escape(str(item.get('goal', '')))}</td>"
            f"<td>{html.escape(' / '.join(str(x) for x in item.get('success_criteria', []) or []))}</td>"
            f"<td>{html.escape(' / '.join(str(x) for x in item.get('evidence', []) or []))}</td>"
            f"<td>{html.escape(str(item.get('priority', '')))}</td>"
            "</tr>"
        )
    objective_table = (
        "<table><thead><tr><th>目标ID</th><th>关联需求</th><th>目标</th><th>成功标准</th><th>证据</th><th>优先级</th></tr></thead>"
        f"<tbody>{''.join(obj_rows)}</tbody></table>"
        if obj_rows
        else "<p>无</p>"
    )

    matrix_cards = []
    for matrix in matrices:
        dims = matrix.get("dimensions", []) if isinstance(matrix, dict) else []
        dim_html = "<br/>".join(
            f"{html.escape(str(d.get('name', '')))}: {html.escape('、'.join(str(x) for x in (d.get('values', []) or [])))}"
            for d in dims if isinstance(d, dict)
        )
        sampling = matrix.get("sampling_strategy", {}) if isinstance(matrix, dict) else {}
        matrix_cards.append(
            "<article class='matrix-card'>"
            f"<h4>{html.escape(str(matrix.get('matrix_id', '覆盖矩阵')))}</h4>"
            f"<div>{dim_html or '无'}</div>"
            f"<p><strong>采样策略：</strong>{html.escape(str(sampling.get('type', '')))}</p>"
            f"<p><strong>必选组合：</strong>{html.escape(_safe_json_text(sampling.get('must_include', [])))}</p>"
            f"<p><strong>排除组合：</strong>{html.escape(_safe_json_text(sampling.get('exclude', [])))}</p>"
            "</article>"
        )
    matrix_html = "".join(matrix_cards) if matrix_cards else "<p>无</p>"

    integrated_rows = []
    for idx, row in enumerate(integrated, start=1):
        cfg = row.get("key_configuration", {}) if isinstance(row, dict) and isinstance(row.get("key_configuration"), dict) else {}
        cfg_text = " / ".join(f"{k}: {v}" for k, v in cfg.items())
        env_text, risk_text = _format_test_environment_cell(row.get("test_environment"))
        integrated_rows.append(
            "<tr>"
            f"<td>{html.escape(str(row.get('row_id', f'ROW-{idx:03d}')))}</td>"
            f"<td>{html.escape(str(row.get('req_id', '')))}</td>"
            f"<td>{html.escape(str(row.get('objective_id', '')))}</td>"
            f"<td>{html.escape(TECHNIQUE_LABELS.get(str(row.get('technique') or ''), str(row.get('technique') or '')))}</td>"
            f"<td>{html.escape(str(row.get('scenario', '')))}"
            + (f"<br/><small>{html.escape(purpose_text(row))}</small>" if purpose_text(row) else "") + "</td>"
            f"<td>{html.escape(cfg_text)}</td>"
            f"<td>{html.escape(' / '.join(str(x) for x in row.get('pass_criteria', []) or []))}</td>"
            f"<td>{html.escape(env_text)}</td>"
            f"<td>{html.escape(risk_text)}</td>"
            "</tr>"
        )
    integrated_table = (
        "<table><thead><tr><th>行ID</th><th>需求ID</th><th>关联目标</th><th>测试技术</th><th>测试场景 / 测试目的</th><th>配置选取</th><th>通过标准</th><th>推荐测试环境</th><th>资源风险</th></tr></thead>"
        f"<tbody>{''.join(integrated_rows)}</tbody></table>"
        if integrated_rows
        else "<p>无</p>"
    )

    profile_lines = []
    for item in product_profile.get("profile_display", []) if isinstance(product_profile.get("profile_display"), list) else []:
        if isinstance(item, dict):
            group = str(item.get("group", "")).strip()
            values = item.get("values", []) or []
            if group and values:
                profile_lines.append(f"{group}: {'、'.join(str(x) for x in values)}")
    test_environment_lines = _render_test_environment_lines(test_environments)
    answered_question_table = _render_answered_question_table(requirement_review_history.get("answered_questions", []))
    knowledge_table = _render_knowledge_refs_table(record)

    questions_to_ask = requirement_spec.get("questions_to_ask", []) or []
    stats = [(len(reqs), "条需求", False), (len(objectives), "个测试目标", False), (len(integrated), "个测试点", False)]
    if tcs:
        stats.append((len(tcs), "条用例", False))
    stats.append((len(questions_to_ask), "个待确认问题", bool(questions_to_ask)))
    stats_html = "".join(
        f"<div class=\"stat{' warn' if warn else ''}\"><b>{n}</b><span>{html.escape(label)}</span></div>" for n, label, warn in stats
    )
    sections = [
        ("doc-info", "一、文档信息", _render_html_kv_table([["项目/Product", project_name], ["记录ID", record.get("record_id", "")], ["最近更新时间", updated_at], ["当前状态", record.get("status", "")]])),
        ("doc-provenance", "一（续）、评审留痕与可信度", _render_provenance_html(record)),
        ("doc-input", "二、需求输入与产品背景",
         "<div class=\"grid\">"
         f"<div><h3>原始需求输入</h3>{_render_html_list(requirement_input)}</div>"
         f"<div><h3>产品通信背景与支持特性</h3>{_render_html_list(profile_lines)}</div>"
         f"<div><h3>测试团队可用测试环境</h3>{_render_html_list(test_environment_lines)}</div>"
         "</div>"),
        ("doc-reqs", "三、测试需求解读稿", req_table),
        ("doc-review", "四、三人评审记录",
         "".join(review_sections)
         + f"<section><h3>用户已确认问题</h3>{answered_question_table}</section><section><h3>参考资料</h3>{knowledge_table}</section>"),
        ("doc-clarify", "四（续）、需求澄清", _render_clarification_html(requirement_spec)),
        ("doc-objectives", "五、测试目标", objective_table),
        ("doc-matrices", "六、覆盖矩阵", matrix_html),
        ("doc-integrated", "七、整合覆盖矩阵", integrated_table),
        ("doc-notes", "八、设计说明", _render_html_list(test_design_spec.get("design_notes", []))),
        ("doc-scope", "九、范围裁剪与待跟进项",
         "<div class=\"grid\">"
         f"<div><h3>去范围项</h3>{_render_html_list(test_design_spec.get('de_scoped', []))}</div>"
         f"<div><h3>待确认问题</h3>{_render_html_list(questions_to_ask)}</div>"
         "</div>"),
        ("doc-groups", "十、用例分组", f"<p>用例按“一级模块 / 二级模块”分组，导出的 Excel 和可执行用例里带同样的分组。</p>{group_table}"),
    ]
    if record.get("final_revisions"):
        sections.append(("doc-revisions", f"十一、评审修订记录（当前 v{_final_version(record)}）", _render_final_revisions_html(record)))
    toc_html = "".join(f"<a href=\"#{sid}\">{html.escape(heading)}</a>" for sid, heading, _ in sections)
    body_html = "\n      ".join(f"<section class=\"card\" id=\"{sid}\"><h2>{html.escape(heading)}</h2>{content}</section>"
                                for sid, heading, content in sections)
    sub = " · ".join(x for x in [f"项目：{project_name}" if project_name else "", f"更新于 {updated_at}" if updated_at else ""] if x)

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <title>{html.escape(str(title))} - 测试设计文档</title>
    {THEME_SYNC_SCRIPT}
    <style>
{report_theme_css()}
html {{ scroll-behavior: smooth; }}
.toc {{ position: sticky; top: 0; z-index: 5; display: flex; flex-wrap: wrap; gap: 6px; padding: 8px 20px; background: var(--panel); border-bottom: 1px solid var(--border); }}
.toc a {{ border: 1px solid var(--border); border-radius: 999px; padding: 2px 10px; font-size: 12.5px; color: var(--ink); text-decoration: none; white-space: nowrap; }}
.toc a:hover {{ background: var(--accent-soft); border-color: var(--accent); }}
.toc .grow {{ flex: 1 1 auto; }}
.toc .btn {{ font-size: 12.5px; padding: 2px 10px; white-space: nowrap; }}
main.doc {{ max-width: 1280px; margin: 0 auto; padding: 20px; display: flex; flex-direction: column; gap: 16px; }}
main.doc > .card {{ overflow-x: auto; scroll-margin-top: 56px; box-shadow: var(--shadow); }}
.card h2 {{ margin: 0 0 12px; padding-left: 10px; border-left: 4px solid var(--accent); font-size: 15px; font-weight: 650; line-height: 1.3; }}
.card section {{ margin-top: 14px; }}
.card h2 + section {{ margin-top: 0; }}
h4 {{ margin: 0 0 6px; font-size: 13px; font-weight: 600; }}
p {{ margin: 6px 0; }}
ul {{ margin: 4px 0 0; padding-left: 18px; }}
small {{ color: var(--muted); }}
table {{ width: 100%; border-collapse: collapse; background: var(--panel); font-size: 13px; }}
th, td {{ border: 1px solid var(--border); padding: 5px 8px; text-align: left; vertical-align: top; }}
thead th {{ background: var(--subtle); font-weight: 600; white-space: nowrap; }}
tbody th {{ background: var(--subtle); color: var(--muted); font-weight: 600; width: 180px; }}
td[rowspan] {{ background: var(--accent-soft); font-weight: 600; }}
tbody tr:hover td:not([rowspan]) {{ background: var(--accent-soft); }}
.grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(300px, 1fr)); gap: 16px; }}
.grid h3 {{ color: var(--muted); font-size: 12.5px; font-weight: 600; margin: 0 0 4px; }}
.matrix-card {{ border: 1px solid var(--border); border-left: 4px solid var(--accent); border-radius: 10px; padding: 10px 12px; background: var(--panel); margin-bottom: 10px; }}
.matrix-card div, .matrix-card p {{ font-size: 13px; }}
@media (max-width: 700px) {{ main.doc {{ padding: 12px; }} .toc {{ padding: 8px 12px; flex-wrap: nowrap; overflow-x: auto; }} }}
@media print {{ .toc {{ display: none; }} body {{ background: var(--panel); }} main.doc > .card {{ box-shadow: none; }} }}
    </style>
  </head>
  <body>
    <header class="top">
      <h1>{html.escape(str(title))} · 标准测试设计文档</h1>
      <div class="sub">{html.escape(sub)}</div>
      <div class="stats">{stats_html}</div>
    </header>
    <nav class="toc">{toc_html}<span class="grow"></span><button class="btn" type="button" onclick="window.print()">打印 / 存为 PDF</button></nav>
    <main class="doc">
      {body_html}
    </main>
  </body>
</html>"""


_DECISION_LABELS = final_revision.DECISIONS
_OP_LABELS = {"update": "修改", "add": "新增", "remove": "删除"}


def _diff_line(d: Dict[str, Any]) -> str:
    return f"{d.get('field')}：{d.get('before') or '（无）'} → {d.get('after') or '（删除）'}"


def _render_final_revisions_html(record: Dict[str, Any]) -> str:
    """终稿每一版的评审意见、处理结论和采纳的修改（新版本在前）。"""
    e = lambda v: html.escape(str(v or ""))  # noqa: E731
    parts = []
    for rev in reversed(record.get("final_revisions") or []):
        rows = "".join(
            f"<tr><td>{e(c.get('comment_id'))}</td><td>{e((('[' + c['target'] + '] ') if c.get('target') else '') + str(c.get('text') or ''))}</td>"
            f"<td>{e(_DECISION_LABELS.get(c.get('decision'), c.get('decision')))}</td>"
            f"<td>{e(c.get('reason') or c.get('understanding'))}</td><td>{e('、'.join(c.get('applied') or []) or '—')}</td></tr>"
            for c in rev.get("comments") or [])
        ch_rows = "".join(
            f"<tr><td>{e(c.get('change_id'))}</td><td>{e(_OP_LABELS.get(c.get('op'), c.get('op')))}</td><td>{e(c.get('tc_id'))}</td>"
            f"<td>{e(c.get('title'))}</td><td>{e('、'.join(c.get('comment_ids') or []))}</td>"
            f"<td>{e('；'.join(_diff_line(d) for d in (c.get('diff') or [])[:6]))}"
            f"{' …' if len(c.get('diff') or []) > 6 else ''}"
            f"{('<br/><small>评审人确认的新增字段：' + e('、'.join(c['unbacked'])) + '</small>') if c.get('unbacked') else ''}"
            f"{('<br/><small>IE 待澄清：' + e('；'.join(c['ie_errors'])) + '</small>') if c.get('ie_errors') else ''}</td></tr>"
            for c in rev.get("changes") or [])
        head = f"v{e(rev.get('version'))} · {e(rev.get('at'))}" + (f" · 评审人 {e(rev.get('reviewer'))}" if rev.get("reviewer") else "")
        parts.append(
            f"<section><h3>{head}</h3>{('<p>' + e(rev.get('note')) + '</p>') if rev.get('note') else ''}"
            "<table><thead><tr><th>意见</th><th>内容</th><th>处理</th><th>理由 / 理解</th><th>采纳的修改</th></tr></thead>"
            f"<tbody>{rows}</tbody></table>"
            "<table style=\"margin-top:8px\"><thead><tr><th>修改</th><th>类型</th><th>用例</th><th>标题</th><th>对应意见</th><th>改前 → 改后</th></tr></thead>"
            f"<tbody>{ch_rows or '<tr><td colspan=6>—</td></tr>'}</tbody></table>"
            f"{('<p><small>未采纳的修改：' + e('、'.join(rev['skipped'])) + '</small></p>') if rev.get('skipped') else ''}</section>")
    return "".join(parts)


def _write_design_history_record(record: Dict[str, Any]) -> Dict[str, Any]:
    record_id = str(record.get("record_id") or uuid.uuid4().hex[:12])
    now = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    record["record_id"] = record_id
    record["title"] = _history_title(record.get("requirement_input", []) or [], record.get("requirement_spec", {}) or {})
    record["created_at"] = record.get("created_at") or now
    record["updated_at"] = now
    record.setdefault("status", "design_completed")
    with record_lock(record_id):
        atomic_write_text(_history_record_json_path(record_id), _safe_json_text(record))
        atomic_write_text(_history_document_path(record_id), _render_design_document_html(record))
    return record


def _load_design_history_record(record_id: str) -> Dict[str, Any]:
    path = _history_record_json_path(record_id)
    if not path.exists():
        raise HTTPException(status_code=404, detail="history记录不存在")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"history记录损坏: {exc}")


def _upsert_design_history_record(
    *,
    record_id: str = "",
    requirement_input: Optional[List[str]] = None,
    requirement_meta: Optional[List[Dict[str, Any]]] = None,
    requirement_spec: Optional[Dict[str, Any]] = None,
    persona_reviews: Optional[Dict[str, Any]] = None,
    requirement_review_history: Optional[Dict[str, Any]] = None,
    test_design_spec: Optional[Dict[str, Any]] = None,
    product_profile: Optional[Dict[str, Any]] = None,
    test_environments: Optional[Dict[str, Any]] = None,
    test_case_spec: Optional[Dict[str, Any]] = None,
    warnings: Optional[Dict[str, Any]] = None,
    trace: Optional[Dict[str, Any]] = None,
    status: Optional[str] = None,
    project_id: str = "",
    knowledge_refs: Optional[Dict[str, Any]] = None,
    source: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    if record_id and not _valid_history_record_id(record_id):
        record_id = ""
    record_id = record_id or uuid.uuid4().hex[:12]
    with record_lock(record_id):
        return _upsert_design_history_record_locked(
            record_id=record_id, requirement_input=requirement_input, requirement_meta=requirement_meta,
            requirement_spec=requirement_spec, persona_reviews=persona_reviews,
            requirement_review_history=requirement_review_history, test_design_spec=test_design_spec,
            product_profile=product_profile, test_environments=test_environments, test_case_spec=test_case_spec,
            warnings=warnings, trace=trace, status=status, project_id=project_id, knowledge_refs=knowledge_refs,
            source=source)


def _upsert_design_history_record_locked(*, record_id: str, requirement_input, requirement_meta, requirement_spec,
                                         persona_reviews, requirement_review_history, test_design_spec,
                                         product_profile, test_environments, test_case_spec, warnings, trace,
                                         status, project_id, knowledge_refs, source=None) -> Dict[str, Any]:
    record: Dict[str, Any] = {}
    if record_id:
        try:
            record = _load_design_history_record(record_id)
        except HTTPException:
            record = {"record_id": record_id}
    # 已归档的记录保持原项目；新记录归到请求里的项目（未指定时为默认项目）
    record["project_id"] = project_store.resolve_id(record.get("project_id") or project_id)
    # 导入的需求清单：编号和分组与 requirement_input 一一对应，载入历史记录时要原样恢复
    if requirement_input:
        meta = list(requirement_meta or [])
        if len(meta) == len(requirement_input):
            record["requirement_meta"] = meta
        elif requirement_input != record.get("requirement_input"):
            record["requirement_meta"] = []
    record["requirement_input"] = requirement_input or record.get("requirement_input", []) or []
    record["requirement_spec"] = requirement_spec or record.get("requirement_spec", {}) or {}
    record["persona_reviews"] = persona_reviews or record.get("persona_reviews", {}) or {}
    record["requirement_review_history"] = requirement_review_history or record.get("requirement_review_history", {}) or {}
    record["test_design_spec"] = test_design_spec or record.get("test_design_spec", {}) or {}
    record["product_profile"] = product_profile or record.get("product_profile", {}) or {}
    record["test_environments"] = test_environments or record.get("test_environments", {}) or {}
    if test_case_spec is not None:
        record["test_case_spec"] = test_case_spec
        # 用例稿整份重新生成：之前的终稿评审修订不再对应当前用例，归档起来，版本从 v1 重新计
        if record.get("final_revisions"):
            record.setdefault("superseded_revisions", []).extend(record.pop("final_revisions"))
    else:
        record.setdefault("test_case_spec", {})
    if warnings:
        merged = record.get("warnings", {}) if isinstance(record.get("warnings"), dict) else {}
        merged.update(warnings)
        record["warnings"] = merged
    else:
        record.setdefault("warnings", {})
    if trace:
        merged = record.get("trace", {}) if isinstance(record.get("trace"), dict) else {}
        merged.update(trace)
        record["trace"] = merged
    else:
        record.setdefault("trace", {})
    if knowledge_refs:
        merged_refs = record.get("knowledge_refs", {}) if isinstance(record.get("knowledge_refs"), dict) else {}
        merged_refs.update(knowledge_refs)
        record["knowledge_refs"] = merged_refs
    if status:
        record["status"] = status
    if source:
        record["source"] = {**(record.get("source") if isinstance(record.get("source"), dict) else {}), **source}
    return _write_design_history_record(record)


def _list_design_history_records(project_id: str = "") -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    for path in sorted(design_history_dir.glob("*/record.json"), reverse=True):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            summary = _history_summary(record)
        except Exception:
            continue
        if project_id and summary["project_id"] != project_id:
            continue
        items.append(summary)
    items.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
    return items


@app.get("/")
def index():
    return FileResponse(os.path.join(static_dir, "index.html"))


@app.get("/api/design-history")
def list_design_history(project_id: str = ""):
    return {"items": _list_design_history_records(project_id.strip())}


@app.post("/api/design-history/{record_id}/project")
def move_design_history(record_id: str, payload: MoveHistoryRequest):
    if not project_store.get(payload.project_id):
        raise HTTPException(status_code=404, detail="项目不存在")
    with record_lock(record_id):
        record = _load_design_history_record(record_id)
        record["project_id"] = payload.project_id
        return {"summary": _history_summary(_write_design_history_record(record))}


# ---------- 项目 / Product ----------

def _project_payload(project: Dict[str, Any], counts: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
    pid = project["project_id"]
    public = {k: v for k, v in project.items() if k != "kb_api_key"}  # 旧版 Dify App Key 不再使用，也不回显
    return {
        **public,
        "kb_mcp_url": project.get("kb_mcp_url", ""),
        "kb_has_auth": KBCredentials().has(project.get("kb_mcp_url", "")),
        "design_count": (counts or {}).get(pid, 0),
        "doc_count": len(project_store.rag_store(pid).list_docs()),
    }


def _design_counts_by_project() -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for item in _list_design_history_records():
        counts[item["project_id"]] = counts.get(item["project_id"], 0) + 1
    return counts


def _require_project(project_id: str) -> Dict[str, Any]:
    project = project_store.get(project_id) if valid_project_id(project_id) else None
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    return project


@app.get("/api/projects")
def list_projects():
    counts = _design_counts_by_project()
    return {"items": [_project_payload(p, counts) for p in project_store.list()], "default_project_id": DEFAULT_PROJECT_ID}


def _project_fields(payload: ProjectRequest) -> tuple[Dict[str, Any], Optional[str]]:
    """拆出项目知识库的鉴权头（单独存，不进项目文件）；地址框里粘的 MCP 配置 JSON 拆成地址 + 鉴权头。"""
    fields = payload.model_dump(exclude_none=True)
    auth = fields.pop("kb_authorization", None)
    if fields.get("kb_mcp_url"):
        fields["kb_mcp_url"], auth = split_url_and_auth(fields["kb_mcp_url"], auth)
    return fields, auth


def _save_project_auth(project: Dict[str, Any], auth: Optional[str]) -> None:
    if auth is not None and project.get("kb_mcp_url"):
        KBCredentials().set(project["kb_mcp_url"], auth)


@app.post("/api/projects")
def create_project(payload: ProjectRequest):
    try:
        fields, auth = _project_fields(payload)
        project = project_store.create(fields)
        _save_project_auth(project, auth)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"project": _project_payload(project)}


@app.get("/api/projects/{project_id}")
def get_project(project_id: str):
    project = _require_project(project_id)
    return {"project": _project_payload(project, _design_counts_by_project())}


@app.put("/api/projects/{project_id}")
def update_project(project_id: str, payload: ProjectRequest):
    _require_project(project_id)
    try:
        fields, auth = _project_fields(payload)
        project = project_store.update(project_id, fields)
        _save_project_auth(project, auth)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"project": _project_payload(project, _design_counts_by_project())}


@app.delete("/api/projects/{project_id}")
def delete_project(project_id: str):
    _require_project(project_id)
    count = _design_counts_by_project().get(project_id, 0)
    if count:
        raise HTTPException(status_code=409, detail=f"该项目下还有 {count} 条测试设计，请先移到其他项目再删除")
    try:
        project_store.delete(project_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"deleted": project_id}


@app.get("/api/projects/{project_id}/docs")
def list_project_docs(project_id: str):
    _require_project(project_id)
    return {"docs": project_store.rag_store(project_id).list_docs()}


@app.post("/api/projects/{project_id}/docs")
async def upload_project_doc(project_id: str, payload: RAGUploadBase64Request):
    _require_project(project_id)
    return {"uploaded": _ingest_upload(project_store.rag_store(project_id), payload)}


@app.delete("/api/projects/{project_id}/docs/{doc_id}")
def delete_project_doc(project_id: str, doc_id: str):
    _require_project(project_id)
    if not project_store.rag_store(project_id).delete_doc(doc_id):
        raise HTTPException(status_code=404, detail="文档不存在")
    return {"deleted": doc_id}


@app.get("/api/design-history/{record_id}")
def get_design_history(record_id: str):
    record = _load_design_history_record(record_id)
    return {
        **record,
        "summary": _history_summary(record),
        "document_url": _history_document_url(record_id),
        "map_url": _history_map_url(record_id),
    }


@app.get("/api/design-history/{record_id}/map")
def get_design_history_map(record_id: str, download: int = 0):
    """测试架构图：模块 → 需求 → 测试点 → 用例的脑图、覆盖矩阵和评审关注点。按当前记录现算，用例生成后自动带上用例编号。"""
    record = _load_design_history_record(record_id)
    headers = {}
    if download:
        name = quote(f"{record.get('title', record_id)}-测试架构图.html")
        headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{name}"
    return HTMLResponse(render_design_map_html(record), headers=headers)


@app.get("/api/design-history/{record_id}/document")
def get_design_history_document(record_id: str, download: int = 0):
    """测试设计文档：和测试架构图一样按当前模板现算（旧记录也用新样式），同时刷新归档目录里的 HTML。"""
    record = _load_design_history_record(record_id)
    content = _render_design_document_html(record)
    try:
        atomic_write_text(_history_document_path(record_id), content)
    except OSError:
        pass
    headers = {}
    if download:
        name = quote(f"{record.get('title', record_id)}-测试设计文档.html")
        headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{name}"
    return HTMLResponse(content, headers=headers)


def _ready_url(url: str) -> str:
    return url if kb_ready(url) else ""


def _kb_sources(project_id: str) -> Dict[str, str]:
    """各知识库的 MCP 地址（为空表示未配置；默认地址还没配 API Key 也算未配置）。"""
    cfg = KBSettings().read()
    return {"kb_project": _ready_url(project_store.kb_mcp_url(project_id)),
            "kb_public": _ready_url(cfg["mcp_url"]), "kb_amarisoft": _ready_url(cfg["amarisoft_mcp_url"])}


def _query_kb(scope: str, mcp_url: str, query: str, cfg: Dict[str, Any]) -> tuple[List[Dict[str, Any]], List[str]]:
    return kb_retrieve(query, [{"scope": scope, "label": SCOPE_LABELS[scope], "mcp_url": mcp_url}], cfg=cfg)


def _gather_knowledge(text: str, project_id: str, top_k: int = 4) -> tuple[List[Dict[str, Any]], List[str]]:
    """查全部来源：本地项目/公共资料用原文；项目知识库用原文；公共知识库用协议关键词。"""
    hits: List[Dict[str, Any]] = []
    errors: List[str] = []
    for scope, store in (("project", project_store.rag_store(project_id)), ("public", rag_store)):
        for h in store.retrieve(text, top_k=top_k):
            hits.append({**h, "scope": scope})
    cfg = KBSettings().read()
    keys = _kb_sources(project_id)
    jobs = [("kb_project", text), ("kb_public", protocol_query(text))]
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(_query_kb, scope, keys[scope], q, cfg) for scope, q in jobs]
        for f in futures:
            h, e = f.result()
            hits.extend(h)
            errors.extend(e)
    return hits, errors


def _build_effective_rag_context(
    requirements: List[str], manual_rag_context: str, project_id: str = ""
) -> tuple[str, List[Dict[str, Any]], List[str]]:
    """测试需求分析的资料上下文：用户粘贴 + 按优先级排好的各来源检索结果。返回 (上下文, 用到的片段, 错误)。"""
    query = "\n".join(requirements).strip()
    hits, errors = _gather_knowledge(query, project_id)
    for err in errors:
        print(f"[kb] {err}")
    context, used = format_context(manual_rag_context or "", hits)
    return context, used, errors


def _requirement_text(req: Dict[str, Any]) -> str:
    parts = [str(req.get(k) or "") for k in ("title", "description", "statement", "scenario", "detail")]
    parts.append(" ".join(str(x) for x in (req.get("rat_scope") or []) if x))
    return " ".join(p for p in parts if p).strip()


def _build_design_knowledge(requirement_spec: Dict[str, Any], project_id: str) -> tuple[str, List[Dict[str, Any]]]:
    """测试设计阶段：每条需求单独查知识库（公共知识库用协议关键词补参数、定时器、流程和条款；项目知识库查产品行为），
    同时检索上传的本地资料（当前项目资料 + 公共资料）。"""
    reqs = [r for r in (requirement_spec or {}).get("final_requirements", []) or [] if isinstance(r, dict)][:8]
    if not reqs:
        return "", []
    cfg = KBSettings().read()
    keys = _kb_sources(project_id)
    local_stores = (("project", project_store.rag_store(project_id)), ("public", rag_store))
    hits: List[Dict[str, Any]] = []
    jobs = []
    for r in reqs:
        text = _requirement_text(r)
        if not text:
            continue
        rid = r.get("req_id", "")
        for scope, store in local_stores:
            hits.extend({**h, "scope": scope, "req_id": rid, "filename": f"{h.get('filename', '')}（{rid}）" if rid else h.get("filename", "")}
                        for h in store.retrieve(text, top_k=2))
        jobs.append((r.get("req_id", ""), "kb_public", protocol_query(text)))
        jobs.append((r.get("req_id", ""), "kb_project", str(r.get("title") or text)))
        if len([j for j in jobs if j[1] == "kb_amarisoft"]) < 4:  # 模拟基站能做什么、怎么配：前 4 条需求各查一次
            jobs.append((r.get("req_id", ""), "kb_amarisoft", protocol_query(text)))
    if not hits and not any(keys.values()):
        return "", []
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [(rid, pool.submit(_query_kb, scope, keys[scope], q, cfg)) for rid, scope, q in jobs if keys.get(scope)]
        for rid, f in futures:
            h, errs = f.result()
            hits.extend({**x, "req_id": rid, "filename": f"{x['filename']}（{rid}）" if rid else x["filename"]} for x in h)
            for err in errs:
                print(f"[kb] {err}")
    return format_context("", hits, max_hits={"kb_project": 8, "project": 6, "kb_public": 10, "kb_amarisoft": 4, "public": 4},
                          max_total=9000)


def _kb_resolve_questions(user_qs: List[Dict[str, Any]], auto_qs: List[Dict[str, Any]], project_id: str,
                          llm: Any, limit: int = 8) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """评审问题先查知识库：有明确依据的由 AI 改答案并不再问用户；资料矛盾的留给用户；查不到的保持原样。"""
    cfg = KBSettings().read()
    keys = _kb_sources(project_id)
    if not any(keys.values()) or not getattr(llm, "enabled", False):
        return user_qs, auto_qs
    # 先查要问用户的，再查没有依据的 AI 默认答案
    candidates = (user_qs + [q for q in auto_qs if not q.get("basis")])[:limit]

    def work(q: Dict[str, Any]):
        scope = "kb_project" if is_product_question(q["question"]) else "kb_public"
        if not keys[scope]:
            scope = "kb_public" if scope == "kb_project" else "kb_project"
        query = q["question"] if scope == "kb_project" else protocol_query(q["question"], q["question"])
        try:
            res = query_kb(keys[scope], query[: cfg["max_query_chars"]], timeout=cfg["timeout"])
        except Exception as exc:
            print(f"[kb] 评审问题检索失败: {exc}")
            return q, scope, None, []
        docs = res["citations"]
        evidence = ("引用来源：" + "；".join(docs)) if docs else ""
        return q, scope, resolve_question(llm, q["question"], q.get("ai_answer", ""), scope, evidence, res["answer"]), docs

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(work, candidates))

    user_out = list(user_qs)
    auto_out = list(auto_qs)
    for q, scope, verdict, docs in results:
        if not verdict or verdict["status"] == "not_found":
            continue
        basis = f"{SCOPE_LABELS[scope]}：{verdict['basis'] or '、'.join(docs) or '知识库'}"
        if verdict["status"] == "resolved" and verdict["answer"]:
            q.update(ai_answer=verdict["answer"], basis=basis, kb_status="resolved")
            if q in user_out:
                user_out.remove(q)
                auto_out.insert(0, q)
        elif verdict["status"] == "conflict":
            q.update(basis=f"{basis}（资料与默认答案不一致，需确认）", kb_status="conflict")
            if verdict["answer"]:
                q["ai_answer"] = verdict["answer"]
            if q in auto_out and len(user_out) < MAX_USER_QUESTIONS:
                auto_out.remove(q)
                user_out.append(q)
    return user_out, auto_out


@app.get("/api/bugzilla/settings")
def bugzilla_get_settings():
    return bugzilla_settings.public()


@app.post("/api/bugzilla/settings")
def bugzilla_save_settings(payload: BugzillaSettingsRequest):
    try:
        return bugzilla_settings.save(payload.url, payload.api_key, payload.clear_key)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/bugzilla/fetch")
async def bugzilla_fetch(payload: BugzillaFetchRequest):
    cfg = bugzilla_settings.read()
    try:
        bugs = await asyncio.to_thread(fetch_bugs, payload.ids, cfg, payload.excluded_authors)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "bugs": bugs,
        "bug_ids": [b["id"] for b in bugs if b.get("status") == "ok"],
        "requirement_text": bugs_to_requirement_text(bugs),
    }


@app.get("/api/settings/llm")
def llm_get_settings():
    return LLMSettings().public()


@app.post("/api/settings/llm")
def llm_save_settings(payload: LLMSettingsRequest):
    store = LLMSettings()
    try:
        cfg = store.merged(payload.api_base, payload.model, payload.api_key, payload.clear_key, payload.timeout,
                           payload.max_tokens)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return store.save(cfg)


@app.post("/api/settings/llm/test")
def llm_test_settings(payload: LLMSettingsRequest):
    """用表单里的值（未保存也可以）发一次最小请求，验证地址、key 和模型是否可用。"""
    try:
        cfg = LLMSettings().merged(payload.api_base, payload.model, payload.api_key, payload.clear_key, payload.timeout,
                                   payload.max_tokens)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    client = LLMClient(cfg)
    if not client.enabled:
        raise HTTPException(status_code=400, detail="请填写接口地址、API Key 和模型名称。")
    started = time.time()
    try:
        reply = client.generate("You are a connectivity check.", "Reply with the single word: OK", temperature=0, max_tokens=64)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"ok": True, "reply": reply[:80], "latency_ms": int((time.time() - started) * 1000)}


@app.get("/api/settings/kb")
def kb_get_settings():
    return KBSettings().public()


def _kb_form(payload: KBSettingsRequest) -> tuple[Dict[str, Any], Optional[str], Optional[str]]:
    """表单 → (设置, 公共知识库鉴权头, Amarisoft 知识库鉴权头)；鉴权头 None 表示不改。

    地址框可以是地址，也可以是整段 mcpServers 配置：同时有 3gpp-kb 和 amarisoft-kb 时两个一起填上。"""
    old = KBSettings().read()
    servers = parse_mcp_servers(payload.mcp_url) or {}
    if servers and "spec" not in servers:  # 只粘了 amarisoft-kb：公共知识库不变
        url, auth = old["mcp_url"], (None if payload.authorization is None else normalize_auth(payload.authorization))
    elif payload.mcp_url.strip():
        url, auth = split_url_and_auth(payload.mcp_url, payload.authorization)
    else:
        url, auth = "", None
    ama_url: Optional[str] = None
    ama_auth = None if payload.amarisoft_authorization is None else normalize_auth(payload.amarisoft_authorization)
    if "amarisoft" in servers:
        ama_url = servers["amarisoft"]["url"]
        if not (payload.amarisoft_authorization or "").strip() and servers["amarisoft"]["authorization"]:
            ama_auth = servers["amarisoft"]["authorization"]
    elif payload.amarisoft_mcp_url is not None:
        ama_url, parsed_auth = (split_url_and_auth(payload.amarisoft_mcp_url, payload.amarisoft_authorization)
                                if payload.amarisoft_mcp_url.strip() else ("", None))
        ama_auth = parsed_auth if parsed_auth is not None else ama_auth
    cfg = KBSettings().merged(url, payload.timeout, payload.max_query_chars, amarisoft_mcp_url=ama_url,
                              agent_tools=payload.agent_tools)
    return cfg, auth, ama_auth


@app.post("/api/settings/kb")
def kb_save_settings(payload: KBSettingsRequest):
    settings = KBSettings()
    try:
        cfg, auth, ama_auth = _kb_form(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if auth is not None and cfg["mcp_url"]:
        KBCredentials().set(cfg["mcp_url"], auth)
    if ama_auth is not None and cfg["amarisoft_mcp_url"]:
        KBCredentials().set(cfg["amarisoft_mcp_url"], ama_auth)
    kb_tools.reset()  # 地址 / Key / 开关变了，工具清单重新取
    return settings.save(cfg)


@app.post("/api/settings/kb/test")
def kb_test_settings(payload: KBTestRequest):
    """用表单里的值（未保存也可以）查一次；指定项目时查该项目的知识库，否则查公共知识库。"""
    try:
        cfg, auth, ama_auth = _kb_form(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    url = cfg["mcp_url"]
    if payload.target == "amarisoft":
        url, auth = cfg["amarisoft_mcp_url"], ama_auth
    if payload.project_id:
        # 项目页可以传入还没保存的地址和鉴权头；没传就用项目里已保存的
        try:
            if payload.project_mcp_url:
                url, auth = split_url_and_auth(payload.project_mcp_url, payload.project_authorization)
            else:
                url, auth = project_store.kb_mcp_url(payload.project_id), None
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
    if not url:
        raise HTTPException(status_code=400, detail="请先填写知识库的 MCP 地址。")
    started = time.time()
    try:
        # 鉴权头为空（没填）时用该地址已保存的；填了就用表单里的，便于保存前测试
        res = query_kb(url, (payload.query or "测试连接")[: cfg["max_query_chars"]], timeout=cfg["timeout"],
                       auth=auth or None)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {
        "ok": True,
        "latency_ms": int((time.time() - started) * 1000),
        "answer": res["answer"][:300],
        "documents": res["citations"],
    }


@app.get("/api/rag/docs")
def rag_docs():
    return {"docs": rag_store.list_docs()}


def _ingest_upload(store: SimpleRAGStore, payload: RAGUploadBase64Request) -> Dict[str, Any]:
    filename = (payload.filename or "").strip()
    if not filename:
        raise HTTPException(status_code=400, detail="filename不能为空")
    try:
        content = base64.b64decode(payload.content_base64)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"base64解析失败: {exc}")
    if not content:
        raise HTTPException(status_code=400, detail="文件内容为空")
    try:
        return store.ingest_file(filename, content)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"文档入库失败: {exc}")


@app.post("/api/rag/upload")
async def rag_upload(payload: RAGUploadBase64Request):
    return {"uploaded": _ingest_upload(rag_store, payload)}


@app.delete("/api/rag/docs/{doc_id}")
def rag_delete(doc_id: str):
    if not rag_store.delete_doc(doc_id):
        raise HTTPException(status_code=404, detail="文档不存在")
    return {"deleted": doc_id}


CHAT_SYSTEM_PROMPT = (
    "你是 TestFlow 的测试设计助手，精通 3GPP LTE/NR/IMS/IoT/NTN 协议（TS 24.301/24.501/36.331/38.331/36.523/38.523/38.508 等）"
    "和蜂窝终端/模组系统测试。用户正在用 TestFlow 做需求驱动的测试设计，流程是：需求准备 → 测试需求评审 → 测试设计（测试目标 + 按测试技术导出的整合矩阵）"
    "→ 3GPP 风格测试用例描述（TCD）→ Artemis / AT Agent / Amarisoft / 协议仪表可执行用例。\n"
    "你的能力边界：你只能阅读下面给出的会话上下文和资料检索结果，不能修改需求、矩阵或用例，不能替用户点击生成，"
    "不能执行测试、连接仪表或读取其他项目的资料。用户要你“改”或“生成”时，说明在哪个页面、点哪个按钮、改什么"
    "（例如在评审问题里补充答案后再生成，或在系统设置的提示词里调整）。\n"
    "回答规则：结合会话上下文回答，引用具体的需求、矩阵行、用例编号；涉及规范时给出条款号，没把握就说明不确定；"
    "资料检索结果里没有、上下文里也没有的产品行为，不要编造，直接说明需要在项目知识库或项目资料里补充。用简体中文，简洁、可执行。"
)
_CHAT_CONTEXT_CHARS = 14000


def _is_real_project(project_id: str) -> bool:
    pid = str(project_id or "").strip()
    return bool(pid) and pid != DEFAULT_PROJECT_ID and bool(project_store.get(pid))


def _knowledge_status(project_id: str) -> Dict[str, Any]:
    """助手面板要展示的资料来源配置情况（不发起查询）。"""
    kb_cfg = KBSettings().read()
    has_project = _is_real_project(project_id)
    project = project_store.get(project_id) if has_project else None
    return {
        "project": {
            "selected": has_project,
            "project_id": project_id if has_project else "",
            "name": project_store.name_of(project_id) if has_project else "",
            "kb_configured": bool(has_project and project_store.kb_mcp_url(project_id)),
            "doc_count": len(project_store.rag_store(project_id).list_docs()) if has_project else 0,
            "code": (project or {}).get("code", ""),
        },
        "public": {
            "kb_configured": kb_ready(kb_cfg["mcp_url"]),
            "doc_count": len(rag_store.list_docs()),
        },
        "amarisoft": {"kb_configured": kb_ready(kb_cfg["amarisoft_mcp_url"])},
    }


_AMARI_QUESTION = re.compile(r"amari|callbox|\.cfg|\bcfg\b|remote ?api|websocket|ltemme|lteims|ltesim|enb\.|gnb\.|mme\.|"
                             r"config_set|ue_get|sib_set|模拟基站|仿真基站", re.I)


def _gather_chat_knowledge(message: str, project_id: str) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """问答助手的资料检索。返回 (片段, 各来源的查询情况)。

    - 选了项目：查项目资料（本地）+ 项目知识库（MCP），用原问题检索；
    - 问题里有协议关键词（流程、消息、定时器、条款号）：再查公共资料 + 公共知识库，用协议关键词检索；
    - 没选项目、问题里也没有协议关键词：不查资料，只用会话上下文回答。
    某个来源失败只记在它自己的状态里，不影响其他来源。
    """
    text = (message or "").strip()
    sources: List[Dict[str, Any]] = []
    hits: List[Dict[str, Any]] = []
    if not text:
        return hits, sources
    cfg = KBSettings().read()
    has_project = _is_real_project(project_id)
    terms = extract_protocol_terms(text)
    keys = _kb_sources(project_id)
    if not has_project:
        keys["kb_project"] = ""

    def local(scope: str, store: SimpleRAGStore, query: str) -> None:
        found = [{**h, "scope": scope} for h in store.retrieve(query, top_k=4)]
        hits.extend(found)
        sources.append({"scope": scope, "label": SCOPE_LABELS[scope], "status": "ok" if found else "empty", "hits": len(found)})

    remote: List[tuple[str, str]] = []
    if has_project:
        local("project", project_store.rag_store(project_id), text)
        if keys["kb_project"]:
            remote.append(("kb_project", text))
        else:
            sources.append({"scope": "kb_project", "label": SCOPE_LABELS["kb_project"], "status": "not_configured", "hits": 0})
    if terms:
        query = " ".join(terms)
        local("public", rag_store, query)
        if keys["kb_public"]:
            remote.append(("kb_public", query))
        else:
            sources.append({"scope": "kb_public", "label": SCOPE_LABELS["kb_public"], "status": "not_configured", "hits": 0})
    if _AMARI_QUESTION.search(text) and keys.get("kb_amarisoft"):  # 问 Amarisoft 配置 / Remote API / 排障时查 Amarisoft 知识库
        remote.append(("kb_amarisoft", text))
    if remote:
        with ThreadPoolExecutor(max_workers=len(remote)) as pool:
            futures = [(scope, pool.submit(_query_kb, scope, keys[scope], q, cfg)) for scope, q in remote]
            for scope, f in futures:
                try:
                    found, errs = f.result()
                except Exception as exc:  # 防御：_query_kb 本身不应抛出
                    found, errs = [], [str(exc)]
                hits.extend(found)
                item: Dict[str, Any] = {"scope": scope, "label": SCOPE_LABELS[scope], "hits": len(found),
                                        "status": "error" if errs else ("ok" if found else "empty")}
                if errs:
                    item["error"] = "；".join(errs)[:300]
                    print(f"[kb] {item['error']}")
                sources.append(item)
    order = {s: i for i, s in enumerate(("kb_project", "project", "kb_public", "kb_amarisoft", "public"))}
    sources.sort(key=lambda x: order.get(x["scope"], 9))
    return hits, sources


@app.get("/api/assistant/status")
def assistant_status(project_id: str = ""):
    """助手面板顶部和欢迎页用：大模型、当前项目和公共资料的配置情况，以及服务端正在跑的任务。"""
    llm = LLMSettings().public()
    running = []
    for kind, jobs in (("requirements", requirement_hitl_jobs), ("stage", stage_jobs)):
        for job_id, job in list(jobs.items()):
            if job.get("status") in ("running", "starting", "queued"):
                running.append({"job_id": job_id, "kind": kind, "stage": job.get("stage") or "requirements",
                                "status": job.get("status"), "created_at": job.get("created_at", "")})
    return {
        "llm": {"enabled": bool(llm.get("enabled")), "model": llm.get("model", "")},
        **_knowledge_status(project_id),
        "running_jobs": running,
    }


@app.post("/api/chat")
async def chat(payload: ChatRequest):
    message = (payload.message or "").strip()
    if not message:
        raise HTTPException(status_code=400, detail="message不能为空")

    client = LLMClient()
    if not client.enabled:
        return {"reply": "大模型未配置。请先在“系统设置 → 大模型”中填写接口地址、API Key 和模型名称。",
                "references": [], "knowledge": {"queried": False, "sources": []}, "llm_ready": False}

    context_text = ""
    if payload.context:
        context_text = json.dumps(payload.context, ensure_ascii=False)
        if len(context_text) > _CHAT_CONTEXT_CHARS:
            context_text = context_text[:_CHAT_CONTEXT_CHARS] + "…（已截断）"
    has_project = _is_real_project(payload.project_id)
    kb_text, kb_used, sources = "", [], []
    if payload.use_kb:
        hits, sources = await asyncio.to_thread(_gather_chat_knowledge, message, payload.project_id)
        kb_text, kb_used = format_context("", hits, max_total=6000)
    system_content = CHAT_SYSTEM_PROMPT + (f"\n\n【当前会话上下文】\n{context_text}" if context_text else "\n\n（当前还没有生成内容）")
    if has_project:
        status = _knowledge_status(payload.project_id)["project"]
        system_content += (f"\n\n【当前项目】{status['name']}；项目知识库{'已配置' if status['kb_configured'] else '未配置'}，"
                           f"项目资料 {status['doc_count']} 份。")
    else:
        system_content += "\n\n【当前项目】未选择项目，只能查公共资料。"
    if not payload.use_kb:
        system_content += "本轮用户关闭了资料检索，只依据会话上下文和你的协议知识回答。"
    failed = [s["label"] for s in sources if s.get("status") == "error"]
    if failed:
        system_content += f"\n（{'、'.join(failed)}本轮查询失败，回答时提醒用户相关结论未经资料核实。）"
    if kb_text:
        title = f"项目“{project_store.name_of(payload.project_id)}”及公共资料" if has_project else "公共资料"
        system_content += (f"\n\n【{title}的检索结果】"
                           "回答涉及产品行为、项目约定时优先依据这些资料，并注明引用编号（如 [K-1]）。\n" + kb_text)
    messages: List[Dict[str, str]] = [{"role": "system", "content": system_content}]
    for turn in (payload.history or [])[-8:]:
        txt = (turn.content or "").strip()
        if txt and turn.role in ("user", "assistant"):
            messages.append({"role": turn.role, "content": txt})
    if not messages[-1:] or messages[-1].get("content") != message or messages[-1].get("role") != "user":
        messages.append({"role": "user", "content": message})
    try:
        # 助手也能按需查 3gpp-kb / amarisoft-kb（core/kb_tools.py），不只依赖上面的预检索
        lookups: Dict[str, Any] = {}
        if payload.use_kb:
            resp, _ = await asyncio.to_thread(kb_tools.run_with_tools, call_llm, client, messages, shared=lookups,
                                              tag="Assistant", temperature=0.3)
        else:  # 用户关了“查资料”：不预检索，也不按需查
            resp = await asyncio.to_thread(call_llm, client, messages, temperature=0.3)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"chat失败: {exc}")
    sources = sources + [{"scope": "kb_tool", "label": f"按需查询 {x['tool']}", "status": "ok" if x["ok"] else "error", "hits": 1}
                         for x in (lookups.get("llm_usage") or {}).get("kb_lookup_log") or []]
    return {
        "reply": resp.text,
        "references": [{"ref": h.get("ref", ""), "scope": h.get("scope", ""), "scope_label": h.get("scope_label", ""),
                        "filename": h.get("filename", "")} for h in kb_used],
        "knowledge": {"queried": bool(payload.use_kb and sources), "sources": sources},
        "llm_ready": True,
    }


def _collect_review_issues(persona_reviews: Dict[str, Any]) -> List[str]:
    issues: List[str] = []
    for persona in ["spec", "carrier", "ux"]:
        for item in (persona_reviews.get(persona, {}) or {}).get("reviews", []) or []:
            req_id = item.get("req_id", "")
            for issue in item.get("issues", []) or []:
                issues.append(f"[{persona}|{req_id}] {issue}")
    return issues


MAX_USER_QUESTIONS = 5
_PRIORITY_RANK = {"P0": 0, "P1": 1, "P2": 2}
_PERSONA_LABELS = {"spec": "规范", "carrier": "运营商", "ux": "体验"}


def _question_key(text: str) -> str:
    return re.sub(r"[\s，。、,.；;：:？?！!“”\"'（）()]+", "", str(text or "")).lower()


def _triage_open_questions(persona_reviews: Dict[str, Any], answered: Any = None) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """把三位评审提出的问题分成两组：
    - 需要用户确认：needs_user 且优先级最高的少数几条（最多 MAX_USER_QUESTIONS 条）
    - AI 自行确认：其余问题，直接采用评审给出的默认答案
    已经回答过的问题、三位评审重复提出的问题会被去掉。"""
    done = {_question_key(q.get("question")) for q in (answered or []) if isinstance(q, dict)}
    merged: Dict[str, Dict[str, Any]] = {}
    for persona in ["spec", "carrier", "ux"]:
        for item in (persona_reviews.get(persona, {}) or {}).get("reviews", []) or []:
            req_id = str(item.get("req_id", ""))
            details = item.get("question_details")
            if not isinstance(details, list):
                details = [{"question": q, "priority": "P1", "needs_user": True, "ai_answer": "", "basis": ""}
                           for q in item.get("open_questions", []) or [] if isinstance(q, str)]
            for d in details:
                if not isinstance(d, dict) or not str(d.get("question") or "").strip():
                    continue
                key = _question_key(d["question"])
                if not key or key in done:
                    continue
                cur = merged.get(key)
                cand = {
                    "req_id": req_id,
                    "question": str(d["question"]).strip(),
                    "priority": d.get("priority") if d.get("priority") in _PRIORITY_RANK else "P1",
                    "needs_user": bool(d.get("needs_user", True)),
                    "ai_answer": str(d.get("ai_answer") or "").strip(),
                    "basis": str(d.get("basis") or "").strip(),
                    "personas": [_PERSONA_LABELS[persona]],
                }
                if cur is None:
                    merged[key] = cand
                    continue
                # 多位评审都提到的问题：合并来源，取更高优先级，任一评审认为需要用户确认就保留
                cur["personas"] = list(dict.fromkeys(cur["personas"] + cand["personas"]))
                if _PRIORITY_RANK[cand["priority"]] < _PRIORITY_RANK[cur["priority"]]:
                    cur["priority"] = cand["priority"]
                cur["needs_user"] = cur["needs_user"] or cand["needs_user"]
                if not cur["ai_answer"] and cand["ai_answer"]:
                    cur["ai_answer"], cur["basis"] = cand["ai_answer"], cand["basis"]

    ordered = sorted(merged.values(), key=lambda q: (_PRIORITY_RANK[q["priority"]], -len(q["personas"])))
    user_qs: List[Dict[str, Any]] = []
    auto_qs: List[Dict[str, Any]] = []
    for q in ordered:
        must_ask = q["needs_user"] and (q["priority"] in ("P0", "P1") or not q["ai_answer"])
        if must_ask and len(user_qs) < MAX_USER_QUESTIONS:
            user_qs.append(q)
        else:
            if not q["ai_answer"]:
                q["ai_answer"] = "暂按需求原文理解，测试设计中标注为待确认风险"
            auto_qs.append(q)
    return user_qs, auto_qs


def _with_clarification_questions(requirement_spec: Dict[str, Any], user_qs: List[Dict[str, Any]],
                                  auto_qs: List[Dict[str, Any]]):
    """需求澄清单里的阻塞问题（规范里没有的字段、取值类型不对……）排在最前面问需求方，不占每轮问题名额，
    也不会被“AI 自行确认 / 暂按需求原文理解”吞掉。同时写进 requirement_spec.questions_to_ask，设计文档里可见。"""
    clar = owner_questions(requirement_spec)
    if not clar:
        return user_qs, auto_qs
    keys = {f"{q['req_id']}::{q['question']}" for q in clar}
    fields = {(q["req_id"], q["question"]) for q in clar}
    user_rest = [q for q in user_qs if f"{q['req_id']}::{q['question']}" not in keys]
    auto_rest = [q for q in auto_qs if f"{q['req_id']}::{q['question']}" not in keys]
    asks = requirement_spec.setdefault("questions_to_ask", [])
    for rid, question in fields:
        text = f"【待澄清·阻塞】{rid}：{question}"
        if text not in asks:
            asks.append(text)
    return clar + user_rest, auto_rest


def _render_clarification_html(requirement_spec: Dict[str, Any]) -> str:
    """设计文档里的需求澄清：先列阻塞且待回答的，再列按规范已定的（只列条数和前几条）。"""
    clar = (requirement_spec or {}).get("clarifications") or {}
    items = [it for it in clar.get("items") or [] if isinstance(it, dict)]
    if not items:
        return "<p>未生成需求澄清单（旧记录，或未做 ASN.1 核对）。</p>"
    def table(rows):
        head = "<tr><th>编号</th><th>需求</th><th>问题</th><th>规范依据 / 答复</th></tr>"
        body = "".join(
            f"<tr><td>{html.escape(it.get('id', ''))}</td><td>{html.escape(it.get('req_id', ''))}</td>"
            f"<td>{html.escape(it.get('question', ''))}</td><td>{html.escape(it.get('resolution') or it.get('evidence', ''))}</td></tr>"
            for it in rows)
        return f"<table>{head}{body}</table>"
    blocking = [it for it in items if it.get("blocking") and it.get("status") == "open"]
    by_spec = [it for it in items if it.get("status") == "resolved_by_spec"]
    by_owner = [it for it in items if it.get("status") == "resolved_by_owner"]
    out = [f"<p>{html.escape(clar.get('summary', ''))}。规范版本：{html.escape(clar.get('spec_version', ''))}。"
           "阻塞问题未回答的需求，其用例标为待澄清，可执行用例不作为可执行项输出。</p>"]
    if blocking:
        out.append(f"<h3>待需求方回答（阻塞，{len(blocking)} 条）</h3>{table(blocking)}")
    if by_owner:
        out.append(f"<h3>需求方已回答（{len(by_owner)} 条）</h3>{table(by_owner)}")
    if by_spec:
        out.append(f"<h3>按 TS 38.331 ASN.1 已定（{len(by_spec)} 条，设计按规范写法）</h3>{table(by_spec[:40])}")
    return "".join(out)


MAX_FINISHED_JOBS = 30
FINISHED_STATUSES = ("completed", "failed", "cancelled", "expired")


def _hitl_idle_timeout() -> float:
    """多轮需求评审等用户回答的最长时间（小时，默认 6）。超时任务结束，避免没人回来的任务一直占着内存。"""
    try:
        return max(0.0001, float(os.getenv("TESTFLOW_HITL_IDLE_HOURS") or 6)) * 3600
    except ValueError:
        return 6 * 3600


def _prune_jobs(jobs: Dict[str, Dict[str, Any]]) -> None:
    """只保留最近的若干个已结束任务，避免长时间运行后内存里堆满历史结果。"""
    done = [k for k, j in jobs.items() if j.get("status") in FINISHED_STATUSES]
    for k in done[:-MAX_FINISHED_JOBS]:
        jobs.pop(k, None)


def _sse(seq: int, ev: Optional[Dict[str, Any]]) -> str:
    if ev is None:
        return ": keep-alive\n\n"  # 长时间没有事件时的心跳，防止代理或浏览器把连接当成空闲断开
    return f"id: {seq}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"


def _resume_cursor(request: Request, total: int) -> int:
    """浏览器断线重连时会带 Last-Event-ID，从那之后续发；首次连接从头发（任务刚启动时的事件也不会丢）。"""
    try:
        return max(0, min(int(request.headers.get("last-event-id") or 0), total))
    except ValueError:
        return 0


def _event_stream(job: Dict[str, Any], request: Request, first: Dict[str, Any]) -> StreamingResponse:
    events: EventLog = job["events"]
    cursor = _resume_cursor(request, len(events.events))

    async def gen():
        if cursor == 0:
            yield f"data: {json.dumps(first, ensure_ascii=False)}\n\n"
        async for seq, ev in events.stream(cursor):
            yield _sse(seq, ev)

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


async def _run_requirement_hitl_job(job_id: str):
    job = requirement_hitl_jobs[job_id]
    events: EventLog = job["events"]
    reqs: List[str] = job["requirements"]
    rag_context: str = job["rag_context"]
    product_profile: Dict[str, Any] = job.get("product_profile") or {}
    test_environments: Dict[str, Any] = job.get("test_environments") or {}

    try:
        for round_no in range(1, 4):
            effective_rag_context, rag_hits, rag_errors = await asyncio.to_thread(
                _build_effective_rag_context, reqs, rag_context, job.get("project_id", "")
            )
            shared = {
                "input_requirements": reqs,
                "requirement_meta": job.get("requirement_meta") or [],
                "rag_context": effective_rag_context,
                "product_profile": product_profile,
                "test_environments": test_environments,
                "llm_client": LLMClient(),
                "warnings": [],
                "trace": [],
                "review_feedback": job.get("review_feedback", ""),
                "events": events,
                # 需求澄清单要用：用户已答的问题、上一轮的澄清结论
                "answered_questions": job.get("answered_questions", []),
                "requirement_spec": (job.get("last_payload") or {}).get("requirement_spec") or {},
            }
            flow = create_requirement_analysis_flow()
            await flow.run_async(shared)

            requirement_spec = shared.get("requirement_spec", {})
            persona_reviews = shared.get("persona_reviews", {})
            user_questions, auto_confirmed = _triage_open_questions(persona_reviews, job.get("answered_questions", []))
            user_questions, auto_confirmed = await asyncio.to_thread(
                _kb_resolve_questions, user_questions, auto_confirmed, job.get("project_id", ""), shared["llm_client"]
            )
            user_questions, auto_confirmed = _with_clarification_questions(requirement_spec, user_questions, auto_confirmed)
            # AI 自行确认的问题直接记入已确认列表，用户跳过后续轮次直接生成设计时也能带上这些假设
            job["answered_questions"] = _merge_answered_questions(
                job.get("answered_questions", []),
                [{"source_round": round_no, "req_id": q["req_id"], "question": q["question"],
                  "answer": q["ai_answer"],
                  "source": "知识库确认" if q.get("kb_status") == "resolved" else "AI 自行确认",
                  "basis": q.get("basis", "")} for q in auto_confirmed],
            )
            job["pending_questions"] = user_questions
            round_summary = {
                "round": round_no,
                "is_final_round": round_no >= 3,
                "issues": _collect_review_issues(persona_reviews),
                "open_questions": user_questions,
                "auto_confirmed": auto_confirmed,
                "knowledge_refs": ref_summary(rag_hits),
            }
            round_summaries = [item for item in (job.get("round_summaries", []) or []) if item.get("round") != round_no]
            round_summaries.append(round_summary)
            round_summaries.sort(key=lambda item: item.get("round", 0))
            job["round_summaries"] = round_summaries
            review_history = _build_requirement_review_history(job.get("round_summaries", []), job.get("answered_questions", []))
            round_payload = {
                "job_id": job_id,
                "round": round_no,
                "is_final_round": round_no >= 3,
                "requirement_spec": requirement_spec,
                "persona_reviews": persona_reviews,
                "issues": round_summary["issues"],
                "open_questions": round_summary["open_questions"],
                "auto_confirmed": auto_confirmed,
                "requirement_review_history": review_history,
                "warnings": shared.get("warnings", []),
                "trace": shared.get("trace", []),
                "rag": {"hits": rag_hits, "context_used": bool(effective_rag_context), "errors": rag_errors},
            }
            job["last_payload"] = round_payload
            job["round"] = round_no
            job["status"] = "round_ready"
            events.emit("round_ready", round_payload)

            if round_no >= 3:
                job["status"] = "completed"
                events.emit("completed", round_payload)
                return

            job["status"] = "waiting_answers"
            events.emit("waiting_answers", {"job_id": job_id, "round": round_no,
                                            "open_questions": round_payload["open_questions"]})
            try:
                await asyncio.wait_for(job["answer_event"].wait(), _hitl_idle_timeout())
            except asyncio.TimeoutError:
                job["status"] = "expired"
                job["error"] = "等待回答超时，任务已结束。可以从“测试需求评审”页重新开始，或直接用最后一轮结果继续"
                events.emit("error", {"job_id": job_id, "error": job["error"], "expired": True})
                return
            job["answer_event"].clear()
            job["status"] = "running"  # 下一轮跑完前不再接受提交，避免重复提交把旧答案带进再下一轮
            answers = {k: v for k, v in (job.get("pending_answers", {}) or {}).items() if str(v).strip()}
            # 用户没填的问题采用 AI 建议答案
            accepted = []
            for q in job.get("pending_questions", []) or []:
                key = f"{q['req_id']}::{q['question']}"
                if q.get("blocking"):
                    continue  # 需求澄清的阻塞问题必须由需求方回答，留空就继续挂起，不采纳 AI 建议
                if key not in answers and q.get("ai_answer"):
                    accepted.append({"source_round": round_no, "req_id": q["req_id"], "question": q["question"],
                                     "answer": q["ai_answer"], "source": "采纳 AI 建议"})
            job["answered_questions"] = _merge_answered_questions(
                job.get("answered_questions", []),
                _parse_answer_map(answers, round_no) + accepted,
            )

            fb_parts: List[str] = []
            issues = _collect_review_issues(persona_reviews)
            if issues:
                fb_parts.append("【上轮评审issues回灌】" + " | ".join(issues))
            answer_lines = [f"{k}: {v}" for k, v in answers.items() if str(v).strip()]
            if answer_lines:
                fb_parts.append("【用户补充回答】" + " | ".join(answer_lines))
            ai_lines = [f"{q['req_id']}::{q['question']}: {q['answer']}" for q in job.get("answered_questions", [])
                        if q.get("source") != "用户"]
            if ai_lines:
                fb_parts.append("【AI 自行确认 / 采纳的默认假设，可直接写入需求】" + " | ".join(ai_lines))
            job["review_feedback"] = "\n".join(fb_parts).strip()
            job["pending_answers"] = {}

    except Exception as exc:
        job["status"] = "failed"
        job["error"] = str(exc)
        events.emit("error", {"job_id": job_id, "error": str(exc)})


async def _wait_hitl_round(job_id: str, timeout_s: int = 900):
    """等到本轮评审出结果。超时只是这次 HTTP 请求不再等，任务本身继续跑，页面可以从 state / stream 接着拿结果。"""
    job = requirement_hitl_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job不存在")
    events: EventLog = job["events"]
    deadline = time.monotonic() + timeout_s
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise HTTPException(status_code=504, detail="等待HITL结果超时")
        new, job["wait_cursor"] = await events.read(job.get("wait_cursor", 0), remaining)
        for ev in new:
            if ev["type"] in ("round_ready", "completed"):
                return ev["payload"]
            if ev["type"] == "error":
                raise HTTPException(status_code=500, detail=f"HITL执行失败: {ev['payload'].get('error', 'unknown error')}")


@app.post("/api/requirements/import")
def import_requirements(payload: RequirementImportRequest):
    """导入需求清单（xlsx / csv），一行一条需求。返回需求文本和对应的编号、分组，前端随生成请求一起带回。"""
    try:
        content = base64.b64decode(payload.content_base64)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"base64解析失败: {exc}")
    try:
        return parse_requirement_sheet(payload.filename, content)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/requirements/parse-text")
def parse_requirement_text(payload: RequirementTextRequest):
    """粘贴的需求文本 → 多条需求（编号、分组），返回形状与导入需求清单相同。拆不开时原样一条。"""
    if payload.mode not in ("auto", "numbered", "none"):
        raise HTTPException(status_code=400, detail="mode必须是auto/numbered/none")
    return split_requirement_text(payload.text, payload.mode)


@app.post("/api/hitl/requirements/start")
async def hitl_requirements_start(payload: RequirementHITLStartRequest):
    reqs, req_meta = _clean_requirements(payload.requirements, payload.requirement_meta)
    if not reqs:
        raise HTTPException(status_code=400, detail="requirements不能为空")

    job_id = uuid.uuid4().hex[:12]
    answer_event = asyncio.Event()
    _prune_jobs(requirement_hitl_jobs)

    requirement_hitl_jobs[job_id] = {
        "job_id": job_id,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
        "status": "starting",
        "round": 0,
        "requirements": reqs,
        "requirement_meta": req_meta,
        "rag_context": payload.rag_context.strip(),
        "project_id": project_store.resolve_id(payload.project_id),
        "product_profile": payload.product_profile or {},
        "test_environments": payload.test_environments or {},
        "review_feedback": "",
        "round_summaries": [],
        "answered_questions": [],
        "pending_answers": {},
        "answer_event": answer_event,
        "events": EventLog().bind(),
        "wait_cursor": 0,
        "last_payload": None,
        "error": "",
    }
    requirement_hitl_jobs[job_id]["task"] = asyncio.create_task(_run_requirement_hitl_job(job_id))
    first = await _wait_hitl_round(job_id)
    return first


@app.post("/api/hitl/requirements/{job_id}/next")
async def hitl_requirements_next(job_id: str, payload: RequirementHITLNextRequest):
    job = requirement_hitl_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job不存在")
    if job.get("status") not in {"waiting_answers", "round_ready"}:
        if job.get("status") == "completed":
            return job.get("last_payload") or {"job_id": job_id, "is_final_round": True}
        raise HTTPException(status_code=409, detail=f"当前状态不允许next: {job.get('status')}")
    job["pending_answers"] = payload.open_question_answers or {}
    job["wait_cursor"] = len(job["events"].events)  # 只等这次提交之后的新一轮结果
    job["answer_event"].set()
    nxt = await _wait_hitl_round(job_id)
    return nxt


@app.get("/api/hitl/requirements/{job_id}/state")
def hitl_requirements_state(job_id: str):
    job = requirement_hitl_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job不存在")
    return {
        "job_id": job_id,
        "status": job.get("status"),
        "round": job.get("round", 0),
        "last_payload": job.get("last_payload"),
        "error": job.get("error", ""),
    }


@app.get("/api/hitl/requirements/{job_id}/stream")
async def hitl_requirements_stream(job_id: str, request: Request):
    job = requirement_hitl_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job不存在")
    return _event_stream(job, request, {"type": "state", "payload": {
        "job_id": job_id, "status": job.get("status"), "round": job.get("round", 0), "error": job.get("error", "")}})


def _clean_requirements(reqs: Optional[List[str]], meta: Optional[List[Dict[str, Any]]]) -> tuple[List[str], List[Dict[str, Any]]]:
    """去掉空需求，同时保持 meta 与需求一一对应；对不上时丢弃 meta。"""
    reqs = list(reqs or [])
    meta = list(meta or [])
    if len(meta) != len(reqs):
        meta = []
    pairs = [(r.strip(), meta[i] if meta else None) for i, r in enumerate(reqs) if r and r.strip()]
    return [p[0] for p in pairs], [p[1] if isinstance(p[1], dict) else {} for p in pairs] if meta else []


def _base_shared(payload: "StageGenerateRequest", events: EventLog) -> Dict[str, Any]:
    return {
        "input_requirements": payload.requirement_input or [],
        "requirement_meta": payload.requirement_meta or [],
        "requirement_spec": payload.requirement_spec or {},
        "persona_reviews": payload.persona_reviews or {},
        "requirement_review_history": payload.requirement_review_history or {},
        "product_profile": payload.product_profile or {},
        "test_environments": payload.test_environments or {},
        "llm_client": LLMClient(),
        "warnings": [],
        "trace": [],
        "events": events,
        "expert_review": payload.expert_review,
    }


def _merge_usage(*usages: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    out: Dict[str, Any] = {"calls": 0, "repairs": 0, "failures": 0, "prompt_tokens": 0, "completion_tokens": 0, "by_agent": {}}
    for u in usages:
        if not u:
            continue
        for k in ("calls", "repairs", "failures", "prompt_tokens", "completion_tokens"):
            out[k] += int(u.get(k) or 0)
        for agent, per in (u.get("by_agent") or {}).items():
            cur = out["by_agent"].setdefault(agent, {k: 0 for k in ("calls", "repairs", "failures", "prompt_tokens", "completion_tokens")})
            for k in cur:
                cur[k] += int(per.get(k) or 0)
            if per.get("kb_lookups"):
                cur["kb_lookups"] = int(cur.get("kb_lookups") or 0) + int(per["kb_lookups"])
        if u.get("kb_lookups"):  # 大模型按需查知识库的次数和明细（core/kb_tools.py）
            out["kb_lookups"] = int(out.get("kb_lookups") or 0) + int(u["kb_lookups"])
            out.setdefault("kb_lookup_log", []).extend((u.get("kb_lookup_log") or [])[: max(0, 200 - len(out.get("kb_lookup_log") or []))])
    return out


async def _stage_design(payload: "StageGenerateRequest", events: EventLog) -> Dict[str, Any]:
    events.emit("node_running", {"node": "KnowledgeRetrieve", "label": "检索设计资料"})
    knowledge_context, knowledge_hits = await asyncio.to_thread(
        _build_design_knowledge, payload.requirement_spec or {}, payload.project_id
    )
    shared = {**_base_shared(payload, events), "knowledge_context": knowledge_context}
    try:
        await create_test_design_flow().run_async(shared)
    finally:
        payload._last_shared = shared  # type: ignore[attr-defined]
    history_record = _upsert_design_history_record(
        record_id=payload.history_record_id or "",
        requirement_input=payload.requirement_input or [],
        requirement_meta=payload.requirement_meta or [],
        requirement_spec=payload.requirement_spec or {},
        persona_reviews=payload.persona_reviews or {},
        requirement_review_history=payload.requirement_review_history or {},
        test_design_spec=shared.get("test_design_spec", {}),
        product_profile=payload.product_profile or {},
        test_environments=payload.test_environments or {},
        warnings={"design": shared.get("warnings", [])},
        trace={"design": shared.get("trace", [])},
        status="design_completed",
        project_id=payload.project_id,
        knowledge_refs={"design": ref_summary(knowledge_hits)},
        source=payload.source,
    )
    return {
        "test_design_spec": shared.get("test_design_spec", {}),
        "warnings": shared.get("warnings", []),
        "trace": shared.get("trace", []),
        "llm_usage": shared.get("llm_usage", {}),
        "design_history": _history_summary(history_record),
    }


def _partial_scope(payload: "StageGenerateRequest") -> Dict[str, Any]:
    """只重新生成一部分测试点：返回要并进 shared 的字段；没有指定范围时返回空。"""
    reqs, rows = set(payload.only_req_ids or []), set(payload.only_row_ids or [])
    if not reqs and not rows:
        return {}
    previous = (payload.test_case_spec or {}).get("testcases") or []
    if not previous:
        raise HTTPException(status_code=400, detail="只重新生成部分用例时要带上现有的 test_case_spec")
    matrix = (payload.test_design_spec or {}).get("integrated_matrix") or []
    scope = [r["row_id"] for r in matrix if isinstance(r, dict) and r.get("row_id")
             and (str(r.get("req_id")) in reqs or str(r["row_id"]) in rows)]
    unknown = (reqs - {str(r.get("req_id")) for r in matrix}) | (rows - {str(r.get("row_id")) for r in matrix})
    if unknown:
        raise HTTPException(status_code=400, detail=f"测试设计里没有这些需求 / 测试点：{'、'.join(sorted(unknown))}")
    return {"test_case_spec": {"testcases": copy.deepcopy(previous)}, "_retry_rows": list(scope), "_scope_rows": list(scope),
            "testcase_supervisor_feedback": "这些测试点的需求或前提已更新，请按 requirements 里最新的取值和澄清结论重写，不要沿用旧字段。"}


async def _stage_testcases(payload: "StageGenerateRequest", events: EventLog) -> Dict[str, Any]:
    if not payload.test_design_spec:
        raise HTTPException(status_code=400, detail="缺少test_design_spec")
    # 测试用例阶段单独运行（或一键模式分阶段运行）时也检索一次资料，不再只有设计阶段有；大模型另可按需查知识库
    events.emit("node_running", {"node": "KnowledgeRetrieve", "label": "检索用例资料"})
    knowledge_context, _ = await asyncio.to_thread(_build_design_knowledge, payload.requirement_spec or {}, payload.project_id)
    shared = {**_base_shared(payload, events), "test_design_spec": payload.test_design_spec, "knowledge_context": knowledge_context}
    shared.update(_partial_scope(payload))
    try:
        await create_test_case_flow().run_async(shared)
    finally:
        payload._last_shared = shared  # type: ignore[attr-defined]
    history_record = _upsert_design_history_record(
        record_id=payload.history_record_id or "",
        requirement_input=payload.requirement_input or [],
        requirement_meta=payload.requirement_meta or [],
        requirement_spec=payload.requirement_spec or {},
        persona_reviews=payload.persona_reviews or {},
        requirement_review_history=payload.requirement_review_history or {},
        test_design_spec=payload.test_design_spec or {},
        product_profile=payload.product_profile or {},
        test_environments=payload.test_environments or {},
        test_case_spec=shared.get("test_case_spec", {}),
        warnings={"testcases": shared.get("warnings", [])},
        trace={"testcases": shared.get("trace", [])},
        status="testcases_completed",
        project_id=payload.project_id,
        source=payload.source,
    )
    return {
        "test_case_spec": shared.get("test_case_spec", {}),
        "warnings": shared.get("warnings", []),
        "trace": shared.get("trace", []),
        "llm_usage": shared.get("llm_usage", {}),
        "design_history": _history_summary(history_record),
    }


async def _stage_exec_cases(payload: "StageGenerateRequest", events: EventLog) -> Dict[str, Any]:
    if not payload.test_case_spec:
        raise HTTPException(status_code=400, detail="缺少test_case_spec")
    shared = {**_base_shared(payload, events), "test_case_spec": payload.test_case_spec,
              "bug_ids": payload.bug_ids or [], "route_overrides": payload.route_overrides or {}}
    try:
        await create_exec_case_flow().run_async(shared)
    finally:
        payload._last_shared = shared  # type: ignore[attr-defined]
    executable_cases = shared.get("executable_cases", {})
    if payload.input_fingerprint and executable_cases:
        executable_cases["input_fingerprint"] = payload.input_fingerprint
    history = None
    if payload.history_record_id and _valid_history_record_id(payload.history_record_id):
        try:
            with record_lock(payload.history_record_id):
                record = _load_design_history_record(payload.history_record_id)
                record["executable_cases"] = executable_cases
                record["status"] = "exec_cases_completed"
                history = _history_summary(_write_design_history_record(record))
        except HTTPException:
            history = None
    return {
        "executable_cases": executable_cases,
        "warnings": shared.get("warnings", []),
        "trace": shared.get("trace", []),
        "llm_usage": shared.get("llm_usage", {}),
        "design_history": history,
    }


async def _stage_requirements_auto(payload: "StageGenerateRequest", events: EventLog) -> Dict[str, Any]:
    """一键模式的需求评审：跑一轮解析 + 三方评审 + 综合定稿，所有问题采用 AI / 知识库给出的答案。"""
    reqs, req_meta = _clean_requirements(payload.requirement_input, payload.requirement_meta)
    if not reqs:
        raise HTTPException(status_code=400, detail="requirements不能为空")
    project_id = project_store.resolve_id(payload.project_id)
    events.emit("node_running", {"node": "KnowledgeRetrieve", "label": "检索参考资料"})
    rag_context, rag_hits, rag_errors = await asyncio.to_thread(
        _build_effective_rag_context, reqs, payload.rag_context or "", project_id)
    shared = {
        **_base_shared(payload, events),
        "input_requirements": reqs,
        "requirement_meta": req_meta,
        "rag_context": rag_context,
        "review_feedback": "",
    }
    try:
        await create_requirement_analysis_flow().run_async(shared)
    finally:
        payload._last_shared = shared  # type: ignore[attr-defined]
    persona_reviews = shared.get("persona_reviews", {})
    user_qs, auto_qs = _triage_open_questions(persona_reviews)
    events.emit("node_running", {"node": "KnowledgeResolve", "label": "查证评审问题",
                                 "detail": f"{len(user_qs) + len(auto_qs)} 个问题" if (user_qs or auto_qs) else ""})
    user_qs, auto_qs = await asyncio.to_thread(_kb_resolve_questions, user_qs, auto_qs, project_id, shared["llm_client"])
    requirement_spec = shared.get("requirement_spec", {})
    user_qs, auto_qs = _with_clarification_questions(requirement_spec, user_qs, auto_qs)
    # 一键模式没人回答：普通问题采纳 AI 建议，需求澄清的阻塞问题保持挂起（对应需求的用例标为待澄清）
    clar_qs = [q for q in user_qs if q.get("blocking")]
    user_qs = [q for q in user_qs if not q.get("blocking")]
    answered = _merge_answered_questions([], [
        {"source_round": 1, "req_id": q["req_id"], "question": q["question"], "answer": q["ai_answer"],
         "source": "知识库确认" if q.get("kb_status") == "resolved" else "AI 自行确认", "basis": q.get("basis", "")}
        for q in auto_qs
    ] + [
        {"source_round": 1, "req_id": q["req_id"], "question": q["question"],
         "answer": q.get("ai_answer") or "暂按需求原文理解，测试设计中标注为待确认风险",
         "source": "一键模式采纳 AI 建议", "basis": q.get("basis", "")}
        for q in user_qs
    ])
    summary = {"round": 1, "is_final_round": True, "issues": _collect_review_issues(persona_reviews),
               "open_questions": clar_qs, "auto_confirmed": auto_qs + user_qs, "knowledge_refs": ref_summary(rag_hits)}
    return {
        "requirement_spec": requirement_spec,
        "pending_clarifications": clar_qs,
        "persona_reviews": persona_reviews,
        "requirement_review_history": _build_requirement_review_history([summary], answered),
        "auto_answered_user_questions": user_qs,
        "rag": {"hits": rag_hits, "context_used": bool(rag_context), "errors": rag_errors},
        "warnings": shared.get("warnings", []),
        "llm_usage": shared.get("llm_usage", {}),
    }


# ---------- 终稿评审修订 ----------
# 只作用于最后的生成物：用例稿生成后归档的设计历史记录。提案存在记录目录里，采纳时按编号取，
# 前端传回来的只有采纳哪些修改，改写结果不经前端，过了闸门的内容不会被绕开。

def _proposal_path(record_id: str, proposal_id: str) -> Path:
    if not re.fullmatch(r"[0-9A-Za-z_-]{6,40}", proposal_id or ""):
        raise HTTPException(status_code=400, detail="非法修订编号")
    return _history_record_dir(record_id) / "revisions" / f"proposal-{proposal_id}.json"


def _snapshot_path(record_id: str, version: int) -> Path:
    return _history_record_dir(record_id) / "revisions" / f"v{int(version)}.json"


def _final_version(record: Dict[str, Any]) -> int:
    revs = record.get("final_revisions") if isinstance(record.get("final_revisions"), list) else []
    return int(revs[-1].get("version") or 1) if revs else 1


def _require_final_record(record_id: str) -> Dict[str, Any]:
    if not record_id or not _valid_history_record_id(record_id):
        raise HTTPException(status_code=400, detail="终稿评审修订需要已归档的设计记录，请先生成测试用例稿")
    record = _load_design_history_record(record_id)
    if not ((record.get("test_case_spec") or {}).get("testcases")):
        raise HTTPException(status_code=409, detail="这份记录还没有测试用例稿。评审修订只针对最终生成的测试设计稿（含用例），请先生成测试用例")
    return record


async def _stage_revise(payload: "StageGenerateRequest", events: EventLog) -> Dict[str, Any]:
    record = _require_final_record(payload.history_record_id)
    comments = final_revision.parse_comments(payload.review_comments)
    if not comments:
        raise HTTPException(status_code=400, detail="请填写评审意见")
    shared = {"llm_client": LLMClient(), "warnings": [], "trace": [], "events": events}
    payload._last_shared = shared  # type: ignore[attr-defined]
    if not shared["llm_client"].enabled:
        raise HTTPException(status_code=400, detail="大模型未配置，请先在“系统设置 → 大模型”中配置。")
    proposal = await final_revision.build_proposal(shared, record, comments, _requirement_view, events)
    proposal["reviewer"] = payload.reviewer.strip()
    proposal["version"] = _final_version(record)
    path = _proposal_path(record["record_id"], proposal["proposal_id"] + uuid.uuid4().hex[:4])
    proposal["proposal_id"] = path.stem.replace("proposal-", "")
    atomic_write_text(path, _safe_json_text(proposal))
    return {"revision_proposal": proposal, "warnings": shared.get("warnings", []), "llm_usage": shared.get("llm_usage", {})}


class FinalReviewAcceptRequest(BaseModel):
    record_id: str
    proposal_id: str
    accepted: List[str] = Field(default_factory=list)
    reviewer: str = ""
    note: str = ""
    # 选中的修改里有未通过核对（blocked）或带无出处新增字段的，必须显式确认；不只靠前端弹窗，任何调用方都绕不过去
    confirm_risky: bool = False


class FinalReviewRevertRequest(BaseModel):
    record_id: str


@app.post("/api/final-review/accept")
def final_review_accept(payload: FinalReviewAcceptRequest):
    """采纳选中的修改：写回终稿、生成新版本，改前的整份终稿另存快照，可撤销。"""
    if not _valid_history_record_id(payload.record_id):
        raise HTTPException(status_code=400, detail="非法记录编号")
    with record_lock(payload.record_id):
        return _final_review_accept_locked(payload)


def _final_review_accept_locked(payload: FinalReviewAcceptRequest):
    record = _require_final_record(payload.record_id)
    path = _proposal_path(payload.record_id, payload.proposal_id)
    if not path.exists():
        raise HTTPException(status_code=404, detail="修订提案不存在或已处理，请重新生成修订")
    proposal = json.loads(path.read_text(encoding="utf-8"))
    if not payload.accepted:
        raise HTTPException(status_code=400, detail="没有选中任何修改")
    reviewer = payload.reviewer.strip() or str(proposal.get("reviewer") or "").strip()
    if not reviewer:
        raise HTTPException(status_code=400, detail="采纳修订需要填写评审人（修订记录要能追溯到具体的人）")
    risky = final_revision.risky_changes(proposal, payload.accepted)
    if risky and not payload.confirm_risky:
        raise HTTPException(status_code=409, detail={
            "code": "risky_changes_need_confirm", "risky": risky,
            "error": f"选中的修改里有 {len(risky)} 处未通过核对或带无出处的新增字段（{'、'.join(risky)}），"
                     "确认要采纳请带 confirm_risky=true"})
    try:
        design, cases, applied = final_revision.apply_changes(record, proposal, payload.accepted)
    except final_revision.RevisionError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    if not applied:
        raise HTTPException(status_code=400, detail="选中的修改都不能采纳（改写失败或没有变化）")
    version = _final_version(record) + 1
    snap = _snapshot_path(payload.record_id, version - 1)
    atomic_write_text(snap, _safe_json_text({"version": version - 1, "test_design_spec": record.get("test_design_spec") or {},
                                             "test_case_spec": record.get("test_case_spec") or {},
                                             "status": record.get("status")}))
    entry = final_revision.revision_entry(version, proposal, applied, reviewer,
                                          payload.note.strip(), final_revision.fingerprint(design, cases))
    entry["risky_confirmed"] = [c for c in risky if c in {a["change_id"] for a in applied}]
    record["test_design_spec"] = design
    record["test_case_spec"] = cases
    record.setdefault("final_revisions", []).append(entry)
    entry["synced"] = final_revision.sync_frequencies(record)
    entry["result_fingerprint"] = final_revision.fingerprint(record["test_design_spec"], cases)
    record["status"] = "final_revised"
    if isinstance(record.get("executable_cases"), dict) and record["executable_cases"].get("bundles"):
        record["executable_cases"]["stale_reason"] = f"终稿已修订到 v{version}，可执行用例需要重新生成"
    saved = _write_design_history_record(record)
    try:
        path.unlink()
    except OSError:
        pass
    return {"test_design_spec": design, "test_case_spec": cases, "revision": entry, "version": version,
            "design_history": _history_summary(saved)}


@app.post("/api/final-review/revert")
def final_review_revert(payload: FinalReviewRevertRequest):
    """撤销最近一次采纳的修订，终稿回到上一版。"""
    if not _valid_history_record_id(payload.record_id):
        raise HTTPException(status_code=400, detail="非法记录编号")
    with record_lock(payload.record_id):
        return _final_review_revert_locked(payload)


def _final_review_revert_locked(payload: FinalReviewRevertRequest):
    record = _require_final_record(payload.record_id)
    revs = record.get("final_revisions") if isinstance(record.get("final_revisions"), list) else []
    if not revs:
        raise HTTPException(status_code=400, detail="没有可撤销的修订")
    last = revs[-1]
    if final_revision.fingerprint(record.get("test_design_spec"), record.get("test_case_spec")) != last.get("result_fingerprint"):
        raise HTTPException(status_code=409, detail=f"v{last.get('version')} 之后终稿又被改过（例如重新生成了用例），不能直接撤销")
    snap = _snapshot_path(payload.record_id, int(last.get("version") or 2) - 1)
    if not snap.exists():
        raise HTTPException(status_code=404, detail="上一版快照不存在，无法撤销")
    data = json.loads(snap.read_text(encoding="utf-8"))
    record["test_design_spec"] = data.get("test_design_spec") or {}
    record["test_case_spec"] = data.get("test_case_spec") or {}
    record["status"] = data.get("status") or "testcases_completed"
    revs.pop()
    record.setdefault("reverted_revisions", []).append({**{k: last.get(k) for k in ("version", "at", "reviewer")},
                                                        "reverted_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())})
    saved = _write_design_history_record(record)
    try:
        snap.unlink()
    except OSError:
        pass
    return {"test_design_spec": record["test_design_spec"], "test_case_spec": record["test_case_spec"],
            "version": _final_version(record), "design_history": _history_summary(saved)}



AUTO_STAGES = [("requirements", "测试需求评审"), ("design", "测试设计"), ("testcases", "测试用例"), ("exec_cases", "可执行用例")]


async def _stage_auto(payload: "StageGenerateRequest", events: EventLog) -> Dict[str, Any]:
    out: Dict[str, Any] = {"warnings": [], "stage_warnings": {}}
    usages = []
    stages = [s for s, _ in AUTO_STAGES]
    total = stages.index(payload.stop_after) + 1 if payload.stop_after in stages else len(AUTO_STAGES)
    for idx, (stage, label) in enumerate(AUTO_STAGES, start=1):
        check_cancelled({"events": events})
        events.emit("stage_progress", {"stage": stage, "label": label, "index": idx, "total": total})
        if stage == "requirements":
            res = await _stage_requirements_auto(payload, events)
            payload.requirement_spec = res["requirement_spec"]
            payload.persona_reviews = res["persona_reviews"]
            payload.requirement_review_history = res["requirement_review_history"]
            if payload.stop_after == "requirements":
                # 只跑需求评审时也归档一条记录：之后回答澄清、定稿、继续生成设计（页面或 MCP）都从这条记录接着走
                rec = await asyncio.to_thread(
                    _upsert_design_history_record,
                    record_id=payload.history_record_id or "", requirement_input=payload.requirement_input or [],
                    requirement_meta=payload.requirement_meta or [], requirement_spec=payload.requirement_spec,
                    persona_reviews=payload.persona_reviews, requirement_review_history=payload.requirement_review_history,
                    product_profile=payload.product_profile or {}, test_environments=payload.test_environments or {},
                    warnings={"requirements": res.get("warnings", [])}, status="requirements_completed",
                    project_id=payload.project_id, source=payload.source)
                payload.history_record_id = rec["record_id"]
                res["design_history"] = _history_summary(rec)
        elif stage == "design":
            res = await _stage_design(payload, events)
            payload.test_design_spec = res["test_design_spec"]
            payload.history_record_id = (res.get("design_history") or {}).get("record_id") or payload.history_record_id
        elif stage == "testcases":
            res = await _stage_testcases(payload, events)
            payload.test_case_spec = res["test_case_spec"]
        else:
            res = await _stage_exec_cases(payload, events)
        usages.append(res.get("llm_usage"))
        out["stage_warnings"][stage] = res.get("warnings", [])
        out["warnings"].extend(res.get("warnings", []))
        for k, v in res.items():
            if k not in ("warnings", "trace", "llm_usage") and v is not None:
                out[k] = v
        events.emit("stage_result", {"stage": stage, "result": res})
        if stage == payload.stop_after:
            break
    out["llm_usage"] = _merge_usage(*usages)
    out["stopped_after"] = payload.stop_after
    return out


def _job_deadline_minutes(payload: "StageGenerateRequest") -> float:
    try:
        value = float(payload.deadline_minutes or os.getenv("TESTFLOW_JOB_DEADLINE_MINUTES") or 0)
    except ValueError:
        value = 0
    return max(0.0, min(value, 24 * 60))


_job_semaphore: Optional[asyncio.Semaphore] = None
_job_semaphore_size = 0


def max_concurrent_jobs() -> int:
    """同时运行的生成任务上限（TESTFLOW_MAX_CONCURRENT_JOBS，默认 0 = 不限）。邮件等外部渠道批量提交时，多出来的任务排队，避免抢同一个大模型配额。"""
    try:
        return max(0, int(os.getenv("TESTFLOW_MAX_CONCURRENT_JOBS") or 0))
    except ValueError:
        return 0


@contextlib.asynccontextmanager
async def _job_slot(job_id: str, events: EventLog):
    global _job_semaphore, _job_semaphore_size
    limit = max_concurrent_jobs()
    if not limit:
        yield
        return
    if _job_semaphore is None or _job_semaphore_size != limit:
        _job_semaphore, _job_semaphore_size = asyncio.Semaphore(limit), limit
    sem = _job_semaphore
    if sem.locked():
        ahead = sum(1 for j in stage_jobs.values() if j.get("status") == "running" and j.get("queued") and j["job_id"] != job_id)
        stage_jobs[job_id]["queued"] = True
        events.emit("node_running", {"node": "Queue", "label": "排队中", "detail": f"同时最多运行 {limit} 个任务，前面还有 {ahead} 个在排队"})
    try:
        await sem.acquire()
    finally:
        stage_jobs[job_id]["queued"] = False
    try:
        yield
    finally:
        sem.release()


async def _run_stage_job(job_id: str):
    job = stage_jobs[job_id]
    stage = job["stage"]
    payload: StageGenerateRequest = job["payload"]
    events: EventLog = job["events"]
    runners = {"design": _stage_design, "testcases": _stage_testcases, "exec_cases": _stage_exec_cases, "auto": _stage_auto,
               "revise": _stage_revise}

    events.emit("job_started", {"job_id": job_id, "stage": stage})
    try:
        async with _job_slot(job_id, events):
            if job.get("deadline_minutes"):  # 从真正开始跑算起，排队时间不算
                events.llm_deadline = time.time() + float(job["deadline_minutes"]) * 60
            result = await runners[stage](payload, events)
        result["llm_usage_text"] = summarize_usage(result.get("llm_usage"))
        job["status"] = "completed"
        job["result"] = result
        events.emit("completed", {"job_id": job_id, "stage": stage, "result": result})
    except (asyncio.CancelledError, JobCancelled):
        job["status"] = "cancelled"
        job["error"] = {"error": "任务已取消", "cancelled": True}
        events.emit("error", {"job_id": job_id, "stage": stage, "error": "任务已取消", "cancelled": True})
    except Exception as exc:
        job["status"] = "failed"
        shared = getattr(payload, "_last_shared", None) or {}
        detail = {
            "error": getattr(exc, "detail", None) or str(exc),
            # 一键生成后面的阶段失败时，前面阶段已归档在这条记录里，外部渠道可以先把已完成的部分交付出去
            "record_id": getattr(payload, "history_record_id", "") or "",
            "failed_node": shared.get("current_node"),
            "trace": shared.get("trace", []),
            "warnings": shared.get("warnings", []),
        }
        job["error"] = detail
        events.emit("error", {"job_id": job_id, "stage": stage, **detail})
    finally:
        job["payload"] = None  # 请求体里带着整份会话数据，任务结束后不必再留在内存里


@app.post("/api/stage/{stage}/start")
async def stage_start(stage: str, payload: StageGenerateRequest):
    stage_name = (stage or "").strip().lower()
    if stage_name not in {"design", "testcases", "exec_cases", "auto", "revise"}:
        raise HTTPException(status_code=400, detail="stage必须是design/testcases/exec_cases/auto/revise")
    if stage_name == "revise":
        _require_final_record(payload.history_record_id)
        if not final_revision.parse_comments(payload.review_comments):
            raise HTTPException(status_code=400, detail="请填写评审意见")
    if stage_name == "auto" and not [r for r in (payload.requirement_input or []) if r and r.strip()]:
        raise HTTPException(status_code=400, detail="一键生成需要填写需求描述")
    if stage_name == "auto" and payload.stop_after not in [s for s, _ in AUTO_STAGES]:
        raise HTTPException(status_code=400, detail="stop_after必须是requirements/design/testcases/exec_cases")
    # 同一条设计记录同一阶段只能有一个在跑的任务（双击、重复提交、外部 agent 重试都会造成两份结果互相覆盖）
    if payload.history_record_id:
        dup = next((j for j in stage_jobs.values() if j.get("status") == "running" and j.get("stage") == stage_name
                    and j.get("history_record_id") == payload.history_record_id), None)
        if dup:
            raise HTTPException(status_code=409, detail={
                "code": "job_already_running", "job_id": dup["job_id"],
                "error": f"这条设计记录的“{stage_name}”任务正在运行（{dup['job_id']}），请等它结束或先取消"})

    if stage_name == "design" and not payload.requirement_spec:
        raise HTTPException(status_code=400, detail="缺少requirement_spec")
    if stage_name == "design" and not payload.allow_pending_clarification:
        gate = clarify_stage.gate_status(payload.requirement_spec)
        if not gate["design_allowed"]:
            why = ("需求基线签名无效（不是本服务定稿生成的，或定稿后基线被改过），请重新定稿" if gate.get("unsigned")
                   else "需求基线已过期（定稿后又改过）" if gate["stale"] else "需求还没定稿")
            raise HTTPException(status_code=409, detail={
                "code": "requirements_not_frozen", "gate": gate,
                "error": f"{why}：阻塞问题 {len(gate['blocking_open'])} 条、理解未确认 {len(gate['unconfirmed'])} 条。"
                         "请在“需求澄清与定稿”页处理后定稿，或确认“带待澄清继续”"})
    if stage_name == "testcases" and not payload.test_design_spec:
        raise HTTPException(status_code=400, detail="缺少test_design_spec")
    if stage_name == "exec_cases" and not payload.test_case_spec:
        raise HTTPException(status_code=400, detail="缺少test_case_spec")

    _prune_jobs(stage_jobs)
    job_id = uuid.uuid4().hex[:12]
    events = EventLog().bind()
    budget = _job_deadline_minutes(payload)
    stage_jobs[job_id] = {
        "job_id": job_id,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime()),
        "stage": stage_name,
        "status": "running",
        "history_record_id": payload.history_record_id or "",
        "source": dict(payload.source or {}),
        "deadline_minutes": budget,
        "payload": payload,
        "events": events,
        "result": None,
        "error": None,
    }
    stage_jobs[job_id]["task"] = asyncio.create_task(_run_stage_job(job_id))
    return {"job_id": job_id, "stage": stage_name, "status": "running"}


@app.post("/api/stage/{job_id}/cancel")
async def stage_cancel(job_id: str):
    """取消阶段任务：正在等待的步骤立即停下，线程池里正在请求的 LLM 调用返回后不再发新的请求；不写设计记录。"""
    job = stage_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job不存在")
    if job.get("status") != "running":
        return {"job_id": job_id, "status": job.get("status")}
    job["events"].cancelled.set()
    task = job.get("task")
    if task is not None and not task.done():
        task.cancel()
        try:
            await asyncio.wait_for(asyncio.shield(task), 5)
        except BaseException:  # noqa: BLE001 - 取消 / 超时都只是不再等
            pass
    if job.get("status") == "running":  # 任务还没开始跑就被取消：协程里的收尾不会执行，这里补上
        job["status"] = "cancelled"
        job["error"] = {"error": "任务已取消", "cancelled": True}
        job["payload"] = None
        job["events"].emit("error", {"job_id": job_id, "stage": job.get("stage"), "error": "任务已取消", "cancelled": True})
    return {"job_id": job_id, "status": job.get("status")}


@app.get("/api/stage/{job_id}/state")
def stage_state(job_id: str):
    job = stage_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job不存在")
    return {
        "job_id": job_id,
        "stage": job.get("stage"),
        "status": job.get("status"),
        "result": job.get("result"),
        "error": job.get("error"),
    }


@app.get("/api/stage/{job_id}/stream")
async def stage_stream(job_id: str, request: Request):
    job = stage_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job不存在")
    return _event_stream(job, request, {"type": "state", "payload": {
        "job_id": job_id, "stage": job.get("stage"), "status": job.get("status"), "error": job.get("error")}})


@app.get("/api/settings/prompts")
def get_prompts():
    data: Dict[str, str] = {}
    for name in PROMPT_LABELS:
        p = prompt_path(name)
        if p.exists():
            data[name] = p.read_text(encoding="utf-8")
    return {"prompts": data, "labels": {k: v for k, v in PROMPT_LABELS.items() if k in data}}


@app.post("/api/settings/prompts")
def save_prompts(payload: PromptSettingsRequest):
    for name, content in payload.prompts.items():
        if name not in ALLOWED_PROMPT_FILES:
            raise HTTPException(status_code=400, detail=f"非法模板名: {name}")
        PROMPT_OVERRIDE_DIR.mkdir(parents=True, exist_ok=True)
        (PROMPT_OVERRIDE_DIR / name).write_text(content, encoding="utf-8")
    return {"message": "saved", "count": len(payload.prompts)}


# ---------- 需求澄清与定稿 ----------
# 无状态：前端每次带上当前 requirement_spec，返回更新后的 spec，和其它阶段一样由前端保存会话。

spec_checkers.load_tables(str(CONFIG_DIR / "spec_tables"))


@app.post("/api/clarify/view")
def clarify_view(payload: ClarifyRequest):
    spec = json.loads(json.dumps(payload.requirement_spec, ensure_ascii=False))
    return clarify_stage.view(spec)


@app.post("/api/clarify/apply")
def clarify_apply(payload: ClarifyRequest):
    """回填回答 / 采纳 / 豁免 / 理解确认 → 按规范核对回答 → 写回需求 → 影响分析。"""
    spec = json.loads(json.dumps(payload.requirement_spec, ensure_ascii=False))
    res = clarify_stage.apply_answers(spec, payload.answers or [], by=payload.by, confirmations=payload.confirmations,
                                      apply_spec=payload.apply_spec_fixes)
    design, cases, execs = payload.test_design_spec, payload.test_case_spec, payload.exec_cases
    imp = clarify_stage.impact(res["changes"], test_design_spec=design, test_case_spec=cases, exec_cases=execs) \
        if res["changes"] else {"req_ids": [], "hits": [], "by_artifact": {}, "plan": []}
    out = clarify_stage.view(spec)
    out.update({"result": res, "impact": imp, "test_design_spec": design, "test_case_spec": cases, "exec_cases": execs})
    return out


@app.post("/api/clarify/freeze")
def clarify_freeze(payload: ClarifyFreezeRequest):
    spec = json.loads(json.dumps(payload.requirement_spec, ensure_ascii=False))
    ok, info = clarify_stage.freeze(spec, confirmer=payload.confirmer, note=payload.note, allow_pending=payload.allow_pending)
    if not ok:
        raise HTTPException(status_code=409, detail={"code": "freeze_blocked", "error": info.get("reason"), "gate": info.get("gate")})
    return clarify_stage.view(spec)


@app.post("/api/clarify/export.xlsx")
def clarify_export(payload: ClarifyRequest):
    try:
        content = clarify_stage.export_xlsx(payload.requirement_spec)
    except ImportError as exc:
        raise HTTPException(status_code=500, detail=f"缺少openpyxl依赖: {exc}")
    name = quote(f"需求澄清单_{time.strftime('%Y%m%d_%H%M')}.xlsx")
    return StreamingResponse(BytesIO(content), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f"attachment; filename*=UTF-8''{name}"})


@app.post("/api/clarify/import")
def clarify_import(payload: ClarifyImportRequest):
    """读回填好的澄清单 Excel，返回 answers（按 CLR 编号），前端确认后再调 /api/clarify/apply。"""
    try:
        content = base64.b64decode(payload.content_base64)
        return {"answers": clarify_stage.import_xlsx(content)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"读取失败: {exc}")


@app.get("/api/clarify/checkers")
def clarify_checkers():
    return {"coverage": spec_checkers.coverage()}


@app.post("/api/clarify/spec-table")
def clarify_spec_table(payload: ClarifyImportRequest):
    """上传用户整理的规范取值表（JSON / CSV），保存到 config/spec_tables/ 并注册核对器。"""
    name = re.sub(r"[^A-Za-z0-9_.\-]", "_", Path(payload.filename or "").name)
    if not name.lower().endswith((".json", ".csv")):
        raise HTTPException(status_code=400, detail="只支持 .json / .csv 规范表")
    try:
        text = base64.b64decode(payload.content_base64).decode("utf-8-sig")
        table = spec_checkers.parse_table(text, name)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"规范表解析失败: {exc}")
    if not table["entries"]:
        raise HTTPException(status_code=400, detail="规范表里没有可用条目（需要 name，以及 values 或 min/max）")
    d = CONFIG_DIR / "spec_tables"
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(text, encoding="utf-8")
    spec_checkers.load_tables(str(d))
    return {"saved": name, "spec": table["spec"], "entries": len(table["entries"]), "coverage": spec_checkers.coverage()}


@app.post("/api/export/design-document.html")
def export_design_document_preview(payload: DesignDocumentPreviewRequest) -> HTMLResponse:
    record = {k: v for k, v in payload.model_dump().items() if v not in (None, "")}
    record["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    record.setdefault("status", "preview")
    return HTMLResponse(_render_design_document_html(record))


@app.post("/api/export/testcases.xlsx")
def export_testcases_excel(payload: ExportTestCasesRequest):
    data = testcases_xlsx_bytes(payload)
    return StreamingResponse(BytesIO(data), media_type=XLSX_MIME,
                             headers={"Content-Disposition": "attachment; filename=testcases.xlsx"})


XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def record_export_request(record: Dict[str, Any]) -> ExportTestCasesRequest:
    return ExportTestCasesRequest(
        requirement_input=record.get("requirement_input") or [], requirement_spec=record.get("requirement_spec") or {},
        persona_reviews=record.get("persona_reviews") or {}, requirement_review_history=record.get("requirement_review_history") or {},
        test_design_spec=record.get("test_design_spec") or {}, test_case_spec=record.get("test_case_spec") or {},
        executable_cases=record.get("executable_cases") or None)


@app.get("/api/design-history/{record_id}/testcases.xlsx")
def get_design_history_excel(record_id: str):
    """按归档记录导出全流程 Excel（与页面“导出 Excel”同一个模板），外部 agent / 脚本可以直接下载。"""
    record = _load_design_history_record(record_id)
    data = testcases_xlsx_bytes(record_export_request(record))
    name = quote(f"{record.get('title', record_id)}-测试用例.xlsx")
    return StreamingResponse(BytesIO(data), media_type=XLSX_MIME,
                             headers={"Content-Disposition": f"attachment; filename*=UTF-8''{name}"})


@app.get("/api/design-history/{record_id}/exec-cases/{route}.json")
def get_design_history_exec_bundle(record_id: str, route: str):
    """按路线下载可执行用例 JSON（artemis / at_agent / amarisoft / protocol）。"""
    record = _load_design_history_record(record_id)
    bundles = ((record.get("executable_cases") or {}).get("bundles")) or {}
    if route not in bundles:
        raise HTTPException(status_code=404, detail=f"这条记录没有 {route} 路线的可执行用例")
    name = quote(f"{record.get('title', record_id)}-{route}.json")
    return Response(_safe_json_text(bundles[route]), media_type="application/json",
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{name}"})


def testcases_xlsx_bytes(payload: ExportTestCasesRequest) -> bytes:
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"缺少openpyxl依赖: {exc}")

    requirement_input = payload.requirement_input or []
    requirement_spec = payload.requirement_spec or {}
    persona_reviews = payload.persona_reviews or {}
    requirement_review_history = payload.requirement_review_history or {}
    test_design_spec = payload.test_design_spec or {}
    test_case_spec = payload.test_case_spec or {}
    testcases = test_case_spec.get("testcases", [])

    def _list_to_text(v: Any) -> str:
        if isinstance(v, list):
            return "\n".join([str(x) for x in v])
        if v is None:
            return ""
        return str(v)

    def _safe_json(v: Any) -> str:
        try:
            return json.dumps(v, ensure_ascii=False)
        except Exception:
            return str(v)

    def _kv_text(v: Any) -> str:
        if isinstance(v, dict):
            return "\n".join(f"{k}: {_list_to_text(x) if isinstance(x, list) else x}" for k, x in v.items())
        return _list_to_text(v)

    def _numbered(v: Any) -> str:
        items = [str(x) for x in v] if isinstance(v, list) else ([str(v)] if v else [])
        return items[0] if len(items) == 1 else "\n".join(f"{i}. {x}" for i, x in enumerate(items, 1))

    def _verdict_cell(tc: Dict[str, Any]) -> str:
        from core.verdict import MODE_LABELS
        mode = tc.get("verdict_mode")
        if not mode:
            return ""
        lines = [MODE_LABELS.get(mode, mode)] + [f"原因：{x}" for x in (tc.get("verdict_reasons") or [])[:3]]
        if tc.get("preflight"):
            lines += [x if x.startswith("执行前回读") else f"执行前回读：{x}" for x in tc["preflight"]]
        return "\n".join(lines)

    def _sheet(title: str, headers: List[tuple], rows: List[List[Any]], first: bool = False):
        """headers: [(列名, 列宽)]。表头加粗、冻结首行、自动换行。"""
        ws = wb.active if first else wb.create_sheet(title)
        ws.title = title
        ws.append([h for h, _ in headers])
        for r in rows:
            ws.append(r)
        for idx, (_, width) in enumerate(headers, start=1):
            ws.column_dimensions[get_column_letter(idx)].width = width
        for cell in ws[1]:
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = Alignment(vertical="center", wrap_text=True)
        for row in ws.iter_rows(min_row=2):
            for cell in row:
                cell.alignment = Alignment(vertical="top", wrap_text=True)
        ws.freeze_panes = "A2"
        if rows:
            ws.auto_filter.ref = ws.dimensions
        return ws

    wb = Workbook()
    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="2456C9")  # 和 theme.css 的主色一致
    persona_names = {"spec": "规范评审", "carrier": "运营商评审", "ux": "体验评审"}

    def _cfg_text(cfg: Any) -> str:
        if not isinstance(cfg, dict):
            return ""
        lines = []
        for i, cell in enumerate(cfg.get("cells") or [], start=1):
            if isinstance(cell, dict):
                lines.append(f"[{cell.get('cell_id') or f'Cell{i}'}] " + "，".join(f"{k}={v}" for k, v in cell.items() if k != "cell_id"))
        for part, label in (("core", "核心网"), ("ue", "UE"), ("other", "其他")):
            if cfg.get(part):
                lines.append(f"[{label}] " + "，".join(f"{k}={v}" for k, v in cfg[part].items()))
        return "\n".join(lines)

    def _proc_text(proc: Any) -> str:
        out = []
        for p in proc or []:
            if not isinstance(p, dict):
                continue
            head = f"{p.get('step', '')}. [{p.get('actor', '')}] {p.get('action', '')}"
            if p.get("message"):
                head += f" {p.get('direction', '')} {p['message']}" + (f"（{p['msg_ref']}）" if p.get("msg_ref") else "")
            if p.get("expected"):
                head += f" → {p['expected']}" + ("【判定】" if p.get("verdict") else "")
            out.append(head)
        return "\n".join(out)

    def _ic_text(ic: Any) -> str:
        if not isinstance(ic, dict):
            return ""
        parts = [("网络侧", ic.get("system_simulator")), ("UE", ic.get("ue")), ("Preamble", ic.get("preamble"))]
        return "\n".join(f"{k}：{'；'.join(v)}" for k, v in parts if v)

    req_by_id = {str(r.get("req_id")): r for r in (requirement_spec.get("final_requirements", []) if isinstance(requirement_spec, dict) else [])
                 if isinstance(r, dict) and r.get("req_id")}
    case_rows, step_rows, msg_rows, suite_entries = [], [], [], []
    for tc in testcases:
        if not isinstance(tc, dict):
            continue
        env_text, risk_text = _format_test_environment_cell(tc.get("test_environment"))
        tech = str(tc.get("technique") or "")
        suite = ensure_suite(tc, req_by_id)
        suite_entries.append({"case_id": tc.get("tc_id", ""), "suite": suite})
        case_rows.append([
            suite["level1"], suite["level2"], tc.get("tc_id", ""),
            "、".join(str(x) for x in (tc.get("trace") or {}).get("source_refs") or []), tc.get("title", ""), TECHNIQUE_LABELS.get(tech, tech), purpose_text(tc),
            _list_to_text(tc.get("references", [])), tc.get("objective_id", ""),
            _ic_text(tc.get("initial_conditions")) or _numbered(tc.get("preconditions", [])),
            _cfg_text(tc.get("configuration")), _proc_text(tc.get("procedure")) or _numbered(tc.get("expected", [])),
            _numbered(tc.get("pass_fail", [])), env_text, risk_text, "、".join(str(x) for x in tc.get("tags", []) or []),
            "待澄清" if tc.get("status") == "pending_clarification" else "",
            _verdict_cell(tc),
            _numbered([f"人工复核：{x}" for x in tc.get("review_flags") or []] + list(tc.get("open_points") or [])
                      + [f"评审：{x}" for x in tc.get("review_notes") or []]),
        ])
        for p in tc.get("procedure") or []:
            if isinstance(p, dict):
                step_rows.append([tc.get("tc_id", ""), p.get("step", ""), p.get("actor", ""), p.get("direction", ""),
                                  p.get("layer", ""), p.get("message", ""), p.get("msg_ref", ""), p.get("action", ""),
                                  _kv_text(p.get("params") or {}), p.get("expected", ""), "是" if p.get("verdict") else "",
                                  p.get("timing", "")])
        for m in tc.get("message_contents") or []:
            if not isinstance(m, dict):
                continue
            for ie in m.get("ies") or []:
                if isinstance(ie, dict):
                    a = ie.get("asn1") or {}
                    check = {"ok": "通过", "fixed": "已改正", "warning": "提示", "error": "不符合", "unchecked": "非RRC"}.get(a.get("status"), "")
                    detail = "；".join(x for x in [a.get("note", "")] + list(a.get("issues") or [])
                                       + [f"原路径：{ie['fixed_from']}" if ie.get("fixed_from") else ""] if x)
                    msg_rows.append([tc.get("tc_id", ""), m.get("msg_id", ""), m.get("message", ""), m.get("direction", ""),
                                     ie.get("path", ""), _safe_json(ie.get("value")) if isinstance(ie.get("value"), (dict, list)) else str(ie.get("value", "")),
                                     ie.get("vary", ""), ie.get("note", ""), check, detail])
    # “测试点”是设计矩阵的行号：需求清单增删后用例编号会重排，测试点编号不变，适合用来关联历史结果和缺陷
    _sheet("测试用例", [("一级模块", 26), ("二级模块", 30), ("用例编号", 12), ("测试点", 16), ("用例标题", 36), ("测试技术", 12), ("测试目的（TP）", 50), ("参考条款", 22),
                        ("测试目标", 10), ("初始条件", 40), ("关键配置", 40), ("测试步骤", 60), ("通过标准", 45),
                        ("测试环境", 16), ("环境风险", 26), ("标签", 14), ("状态", 8), ("判定资格", 30), ("待确认 / 评审意见", 45)], case_rows, first=True)
    # 用例分组：一级模块 / 二级模块 两级套件，带每级用例数，便于按模块分配和导入用例管理系统
    group_rows = []
    for g in suite_tree(suite_entries):
        for i, child in enumerate(g["children"]):
            group_rows.append([g["name"], g["count"] if i == 0 else "", child["name"], child["count"], "、".join(child["case_ids"])])
    if group_rows:
        _sheet("用例分组", [("一级模块", 40), ("一级用例数", 10), ("二级模块", 50), ("用例数", 8), ("用例编号", 60)], group_rows)
    if step_rows:
        _sheet("测试步骤", [("用例", 10), ("St", 5), ("发起方", 8), ("方向", 6), ("层", 6), ("消息", 26), ("消息内容", 10),
                          ("动作", 18), ("参数", 30), ("期望", 50), ("判定点", 7), ("时序", 18)], step_rows)
    if msg_rows:
        _sheet("消息内容", [("用例", 10), ("消息编号", 9), ("消息", 26), ("方向", 6), ("IE 路径", 60), ("取值", 22),
                          ("扫描参数", 12), ("说明", 36), ("ASN.1 核对", 10), ("核对说明", 50)], msg_rows)

    matrix_rows = []
    for row in test_design_spec.get("integrated_matrix", []) if isinstance(test_design_spec, dict) else []:
        if not isinstance(row, dict):
            continue
        env_text, risk_text = _format_test_environment_cell(row.get("test_environment"))
        tech = str(row.get("technique") or "")
        matrix_rows.append([
            row.get("row_id", ""), row.get("req_id", ""), row.get("objective_id", ""), TECHNIQUE_LABELS.get(tech, tech),
            row.get("scenario", ""), purpose_text(row),
            _kv_text(row.get("key_configuration", {})), _numbered(row.get("pass_criteria", [])), env_text, risk_text,
        ])
    _sheet("测试设计矩阵", [("矩阵行", 12), ("需求", 12), ("测试目标", 12), ("测试技术", 12), ("测试场景", 40), ("测试目的（TP）", 50), ("关键配置", 40),
                          ("通过标准", 45), ("测试环境", 18), ("环境风险", 30)], matrix_rows)

    obj_rows = []
    for o in test_design_spec.get("objectives", []) if isinstance(test_design_spec, dict) else []:
        if isinstance(o, dict):
            obj_rows.append([
                o.get("objective_id", ""), _list_to_text(o.get("linked_reqs", [])), o.get("goal", ""),
                _numbered(o.get("success_criteria", [])), _numbered(o.get("evidence", [])), o.get("priority", ""), o.get("risk_notes", ""),
            ])
    _sheet("测试设计目标", [("测试目标", 12), ("关联需求", 14), ("目标", 45), ("成功标准", 45), ("证据", 35),
                          ("优先级", 8), ("风险说明", 35)], obj_rows)

    req_rows = []
    for r in requirement_spec.get("final_requirements", []) if isinstance(requirement_spec, dict) else []:
        if isinstance(r, dict):
            req_rows.append([
                requirement_group(r)[0], r.get("req_id", ""), r.get("title", ""), r.get("priority", ""), _list_to_text(r.get("rat_scope", [])),
                _numbered((r.get("acceptance") or {}).get("pass_fail", [])), _numbered((r.get("acceptance") or {}).get("kpi", [])),
            ])
    _sheet("测试需求", [("一级模块", 26), ("需求编号", 12), ("需求标题", 45), ("优先级", 8), ("制式范围", 14), ("通过/失败判定", 50),
                      ("KPI", 40)], req_rows)

    clar = (requirement_spec.get("clarifications") or {}) if isinstance(requirement_spec, dict) else {}
    clar_status = {"open": "待需求方回答", "resolved_by_spec": "按规范已定", "resolved_by_owner": "需求方已答", "waived": "已豁免"}
    clar_rows = [[it.get("id", ""), it.get("req_id", ""), "是" if it.get("blocking") else "", clar_status.get(it.get("status"), it.get("status", "")),
                  it.get("kind", ""), it.get("question", ""), it.get("evidence", ""), it.get("suggestion", ""), it.get("resolution", ""),
                  "、".join(it.get("raised_by") or []), it.get("source_text", "")]
                 for it in clar.get("items") or [] if isinstance(it, dict)]
    if clar_rows:
        clar_rows.sort(key=lambda r: (r[3] != "待需求方回答", r[2] != "是", r[1]))
        _sheet("需求澄清", [("编号", 9), ("需求", 12), ("阻塞", 6), ("状态", 12), ("类型", 14), ("问题", 60), ("规范依据", 60),
                          ("建议", 40), ("需求方答复", 30), ("提出方", 16), ("需求原文", 50)], clar_rows)

    answer_rows = [
        [item.get("source_round", ""), item.get("req_id", ""), item.get("question", ""), item.get("answer", ""),
         item.get("source", "用户")]
        for item in (requirement_review_history.get("answered_questions", []) if isinstance(requirement_review_history, dict) else [])
        if isinstance(item, dict)
    ]
    if answer_rows:
        _sheet("问题确认记录", [("轮次", 8), ("需求", 12), ("问题", 50), ("确认结果", 50), ("确认方", 14)], answer_rows)

    review_rows = []
    for persona_key in ["spec", "carrier", "ux"]:
        revs = ((persona_reviews.get(persona_key) or {}).get("reviews", []) if isinstance(persona_reviews, dict) else [])
        for item in revs:
            if isinstance(item, dict):
                review_rows.append([persona_names[persona_key], item.get("req_id", ""), _numbered(item.get("issues", [])),
                                    item.get("rewrite_suggestion", "")])
    if review_rows:
        _sheet("三人评审", [("评审角色", 12), ("需求", 12), ("发现的问题", 60), ("改写建议", 60)], review_rows)

    executable_cases = payload.executable_cases or {}
    trace_rows = executable_cases.get("traceability") or []
    if trace_rows:
        _sheet("追溯矩阵", [("一级模块", 26), ("二级模块", 30), ("Bug ID", 12), ("需求 ID", 12), ("需求标题", 35), ("原表位置", 24), ("测试目标", 12), ("矩阵行", 12),
                          ("用例 ID", 14), ("用例标题", 35), ("测试环境", 16), ("验收方案", 22), ("可执行 case", 16)], [
            [(r.get("suite") or {}).get("level1", ""), (r.get("suite") or {}).get("level2", ""),
             _list_to_text(r.get("bug_ids")), _list_to_text(r.get("req_ids")), _list_to_text(r.get("req_titles")),
             "\n".join(f"第 {o.get('row')} 行，SR {o.get('parent_id') or '-'}，AR {o.get('original_id') or o.get('id')}"
                       + (f"（现用 {o.get('id')}）" if o.get("original_id") and o["original_id"] != o.get("id") else "") for o in r.get("origins") or []),
             r.get("objective_id", ""), _list_to_text(r.get("row_ids")), r.get("tc_id", ""), r.get("tc_title", ""),
             r.get("test_environment", ""), r.get("route_label", ""), _list_to_text(r.get("exec_case_ids"))]
            for r in trace_rows
        ])

    cfg_rows = []
    status_label = {"applied": "已落地", "missing": "未落地", "not_applicable": "不适用", "conflict": "冲突待确认",
                    "patched": "已补入", "pending_clarification": "待澄清（未写入）"}
    for route, label in (("amarisoft", "Amarisoft"), ("protocol", "协议仪表")):
        bundle = (executable_cases.get("bundles") or {}).get(route) or {}
        for c in bundle.get("cases") or bundle.get("items") or []:
            for rc in c.get("requirement_configs") or []:
                if isinstance(rc, dict):
                    cfg_rows.append([label, c.get("case_id", ""), c.get("source_tc_id", ""), rc.get("req_id", ""), rc.get("name", ""),
                                     _list_to_text(rc.get("value")) if isinstance(rc.get("value"), list) else str(rc.get("value", "")),
                                     status_label.get(rc.get("status", ""), rc.get("status", "")), rc.get("applied_to", ""),
                                     rc.get("source_text", ""), rc.get("note", "")])
    if cfg_rows:
        _sheet("需求配置落地", [("路线", 10), ("case", 10), ("用例", 12), ("需求", 12), ("参数", 22), ("取值", 18),
                             ("状态", 10), ("落到字段", 36), ("需求原文", 50), ("说明", 40)], cfg_rows)

    if requirement_input:
        finals = requirement_spec.get("final_requirements", []) if isinstance(requirement_spec, dict) else []
        aligned = finals if len(finals) == len(requirement_input) else []
        origin_rows = []
        for i, txt in enumerate(requirement_input, start=1):
            req = aligned[i - 1] if aligned and isinstance(aligned[i - 1], dict) else {}
            o = req.get("origin") or {}
            origin_rows.append([i, req.get("req_id", ""), o.get("parent_id", ""), o.get("original_id") or o.get("id", ""), o.get("id", ""),
                                o.get("row", ""), txt])
        _sheet("需求原文", [("序号", 8), ("需求 ID", 18), ("原表上级编号", 14), ("原表编号", 14), ("现用编号", 14), ("原表行号", 10), ("需求原文", 120)], origin_rows)

    stream = BytesIO()
    wb.save(stream)
    return stream.getvalue()


# MCP 服务（POST /mcp）：外部 agent 直接调用同一套流水线，见 testflow_mcp.py
import testflow_mcp  # noqa: E402

testflow_mcp.install(app)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8010)
