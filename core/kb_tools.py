"""知识库查询工具：让每个环节的大模型在生成过程中按需查 3gpp-kb / amarisoft-kb（function calling）。

以前知识库只在固定步骤由程序预先检索、塞进提示词，大模型拿不准时没法回头查。现在所有走 core/llm.generate_json 的环节
（需求解析、三方评审、综合定稿、测试设计、补缺口、测试用例、用例评审、可执行用例、终稿评审修订）和助手，
都会把两个知识库的查询工具挂到请求上（OpenAI 兼容的 tools / tool_calls）：

    模型 ──tool_calls──► run_with_tools ──► MCP tools/call（3gpp-kb 或 amarisoft-kb）──► 结果作为 tool 消息回给模型 ──► … ──► 最终 JSON

- 工具清单来自知识库的 tools/list（名字加前缀 3gpp__ / amarisoft__，说明和参数表原样），服务端新增工具自动可用；
  只挂白名单里的查询类工具（ALLOW），不挂目录 / 总览这类对生成没用的；
- 每次生成最多查 MAX_CALLS 次、MAX_ROUNDS 轮，查完或到上限后不再带工具，要求模型直接出结果；每条结果截断到 MAX_RESULT_CHARS；
- 查询记录写进 shared["llm_usage"]（kb_lookups 次数、kb_lookup_log 明细：环节、工具、参数、是否成功），随阶段结果和设计历史保存；
- 模型接口不支持工具调用（4xx 提到 tools，或客户端不接受 tools 参数）时记住并退回不带工具的调用，预检索照常；
- 知识库没配 / 没 Key / 连不上时不挂工具；“系统设置 → 知识库”可关掉（agent_tools=false），或环境变量 TESTFLOW_KB_TOOLS=0。
"""
import json
import os
import re
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from utils import mcp_kb

PREFIX = {"spec": "3gpp__", "amarisoft": "amarisoft__"}
ALLOW = {
    "spec": {"search_clauses", "get_clause", "get_table", "get_toc", "diff_clause", "lookup_asn1", "lookup_procedure",
             "lookup_timer", "lookup_nas_message", "lookup_nas_ie", "lookup_cause", "decode_nas", "search_ttcn",
             "resolve_abbr", "resolve_reference"},
    "amarisoft": {"get_amarisoft_template", "lookup_amarisoft_param", "lookup_amarisoft_api", "lookup_cn_nas_abnormal",
                  "calc_arfcn_ssb", "validate_amarisoft_config", "search_amarisoft_docs", "get_amarisoft_doc_section",
                  "diagnose_amarisoft_error"},
}
MAX_CALLS = int(os.getenv("TESTFLOW_KB_TOOL_CALLS") or 6)
MAX_ROUNDS = 4
MAX_RESULT_CHARS = 4000
TIMEOUT = 30
CACHE_TTL = 600  # 工具清单缓存秒数

TOOLS_NOTE = ("\n\n【知识库工具】你可以调用工具查询 3GPP 规范库（3gpp__*）和 Amarisoft 知识库（amarisoft__*）。"
              "涉及协议流程、SIB/RRC IE、NAS 消息 / Cause、定时器时，拿不准就先查 3gpp__ 工具确认标准定义，不要凭记忆写；"
              "涉及 Amarisoft 配置字段、Remote API、频点 / SSB、负向 NAS 注入时，用 amarisoft__ 工具核对准确字段名和取值。"
              "只在需要时查，每次生成最多查 {n} 次；查到的依据可写进 references。查完后按原要求输出最终结果。")

_lock = threading.Lock()
_catalog: Dict[str, Any] = {"at": 0.0, "key": "", "tools": [], "route": {}}
_unsupported: set = set()  # 不支持工具调用的 接口|模型


def enabled() -> bool:
    if os.getenv("TESTFLOW_KB_TOOLS", "1").strip() in ("0", "false", "off"):
        return False
    try:
        return bool(mcp_kb.KBSettings().read().get("agent_tools", True))
    except Exception:
        return False


def _sources() -> List[Tuple[str, str]]:
    cfg = mcp_kb.KBSettings().read()
    out = []
    for role, key in (("spec", "mcp_url"), ("amarisoft", "amarisoft_mcp_url")):
        url = cfg.get(key) or ""
        if mcp_kb.kb_ready(url):
            out.append((role, url))
    return out


def _clean_schema(schema: Any) -> Dict[str, Any]:
    s = dict(schema) if isinstance(schema, dict) else {}
    s.setdefault("type", "object")
    s.setdefault("properties", {})
    s.pop("title", None)
    s.pop("$schema", None)
    return s


def catalog() -> Tuple[List[Dict[str, Any]], Dict[str, Tuple[str, str]]]:
    """(OpenAI tools 列表, 函数名 → (MCP 地址, 原工具名))。知识库都不可用时为空。"""
    if not enabled():
        return [], {}
    sources = _sources()
    key = json.dumps(sources)
    with _lock:
        if _catalog["key"] == key and time.time() - _catalog["at"] < CACHE_TTL:
            return _catalog["tools"], _catalog["route"]
    tools: List[Dict[str, Any]] = []
    route: Dict[str, Tuple[str, str]] = {}
    for role, url in sources:
        try:
            listed = mcp_kb.list_tools(url, TIMEOUT)
        except Exception:
            continue
        for t in listed:
            if t["name"] not in ALLOW[role]:
                continue
            fname = PREFIX[role] + t["name"]
            desc = re.sub(r"\s+", " ", str(t.get("description") or t["name"])).strip()[:400]
            tools.append({"type": "function", "function": {"name": fname, "description": desc,
                                                           "parameters": _clean_schema(t.get("inputSchema"))}})
            route[fname] = (url, t["name"])
    with _lock:
        _catalog.update(at=time.time(), key=key, tools=tools, route=route)
    return tools, route


def reset() -> None:
    with _lock:
        _catalog.update(at=0.0, key="", tools=[], route={})
        _unsupported.clear()


def execute(fname: str, arguments: Any, route: Dict[str, Tuple[str, str]]) -> Tuple[str, bool]:
    """执行一次工具调用，返回 (给模型的文本, 是否成功)。出错也返回文本，让模型知道这次没查到。"""
    if fname not in route:
        return f"没有这个工具：{fname}", False
    url, name = route[fname]
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments or "{}")
        except ValueError:
            return "工具参数不是合法 JSON，请重新调用", False
    if not isinstance(arguments, dict):
        arguments = {}
    if name == "get_amarisoft_doc_section":
        arguments.setdefault("max_chars", MAX_RESULT_CHARS)
    try:
        res = mcp_kb.call_tool(url, name, arguments, TIMEOUT)
    except Exception as exc:
        return f"查询失败：{str(exc)[:300]}", False
    text = res if isinstance(res, str) else json.dumps(res, ensure_ascii=False)
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + "…（已截断）"
    return text, True


def _log(shared: Optional[Dict[str, Any]], tag: str, fname: str, args: Any, ok: bool, chars: int) -> None:
    """记进 shared["llm_usage"]：kb_lookups（次数）、by_agent[环节].kb_lookups、kb_lookup_log（明细，最多 200 条）。
    llm_usage 随每个阶段的结果和设计历史保存，页面和文档可见。"""
    if not isinstance(shared, dict):
        return
    agent = str(tag).split("-Batch")[0]
    with _lock:
        usage = shared.setdefault("llm_usage", {"calls": 0, "repairs": 0, "failures": 0, "prompt_tokens": 0,
                                                "completion_tokens": 0, "by_agent": {}})
        usage["kb_lookups"] = int(usage.get("kb_lookups") or 0) + 1
        per = usage.setdefault("by_agent", {}).setdefault(agent, {"calls": 0, "repairs": 0, "failures": 0,
                                                                  "prompt_tokens": 0, "completion_tokens": 0})
        per["kb_lookups"] = int(per.get("kb_lookups") or 0) + 1
        logs = usage.setdefault("kb_lookup_log", [])
        if len(logs) < 200:
            logs.append({"agent": agent, "tool": fname, "arguments": _short(args), "ok": ok, "chars": chars})


def _short(args: Any) -> Any:
    text = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)
    return text if len(text) <= 300 else text[:299] + "…"


def _tools_rejected(exc: Exception) -> bool:
    if isinstance(exc, TypeError) and "tools" in str(exc):
        return True  # 客户端（旧版 / 自定义）不接受 tools 参数
    status = getattr(exc, "status", 0)
    details = str(getattr(exc, "details", "") or exc).lower()
    return status in (400, 404, 415, 422) and ("tool" in details or "function" in details)


def with_note(messages: List[Dict[str, Any]], n: int = MAX_CALLS) -> List[Dict[str, Any]]:
    """在 system 消息末尾加一段工具使用说明（只在挂了工具时加）。"""
    out = [dict(m) for m in messages]
    if out and out[0].get("role") == "system" and "【知识库工具】" not in str(out[0].get("content")):
        out[0]["content"] = str(out[0].get("content") or "") + TOOLS_NOTE.format(n=n)
    return out


def run_with_tools(call, client: Any, messages: List[Dict[str, Any]], *, shared: Optional[Dict[str, Any]] = None,
                   tag: str = "", **kwargs) -> Tuple[Any, List[Dict[str, Any]]]:
    """call(client, messages, **kwargs) 是实际发请求的函数（core.llm.call_llm）。

    返回 (最终回复, 最终的消息列表)：消息列表含工具往来，调用方做自修复时接着它往下加。
    没有可用工具、接口不支持工具调用时，等同于直接 call 一次。"""
    tools, route = catalog()
    ep = f"{getattr(client, 'api_base', '')}|{getattr(client, 'model', '')}"
    if not tools or ep in _unsupported or not hasattr(client, "chat"):
        return call(client, messages, **kwargs), messages
    msgs = with_note(messages)
    used = 0
    for _ in range(MAX_ROUNDS):
        try:
            resp = call(client, msgs, tools=tools, **kwargs)
        except Exception as exc:
            if not _tools_rejected(exc):
                raise
            _unsupported.add(ep)
            return call(client, messages, **kwargs), messages
        calls = getattr(resp, "tool_calls", None) or []
        if not calls:
            return resp, msgs
        msgs = msgs + [{"role": "assistant", "content": getattr(resp, "text", "") or None, "tool_calls": calls}]
        for tc in calls:
            fn = (tc.get("function") or {}) if isinstance(tc, dict) else {}
            fname, args = str(fn.get("name") or ""), fn.get("arguments")
            if used >= MAX_CALLS:
                text, ok = "查询次数已用完，请根据已有信息直接输出最终结果", False
            else:
                text, ok = execute(fname, args, route)
                used += 1
                _log(shared, tag, fname, args, ok, len(text))
            msgs.append({"role": "tool", "tool_call_id": str(tc.get("id") or ""), "content": text})
        if used >= MAX_CALLS:
            break
    msgs = msgs + [{"role": "user", "content": "知识库查询到此为止，请按最初的要求直接输出最终结果。"}]
    # 历史里有工具往来，仍带上工具定义（有的接口要求），但 tool_choice=none 不让再查
    return call(client, msgs, tools=tools, tool_choice="none", **kwargs), msgs
