"""各环节大模型按需查询知识库（core/kb_tools.py + core/llm.generate_json）。"""
import json

import pytest

from core import kb_tools
from core.llm import generate_json
from utils import mcp_kb
from utils.llm_client import LLMHTTPError, LLMResponse

SPEC_TOOLS = [{"name": "list_specs", "inputSchema": {"properties": {}}},
              {"name": "lookup_cause", "description": "Look up a 5GMM/EMM cause", "inputSchema": {"properties": {"cause": {}, "domain": {}}}}]
AMARI_TOOLS = [{"name": "get_kb_overview", "inputSchema": {"properties": {}}},
               {"name": "lookup_amarisoft_param", "inputSchema": {"properties": {"param": {}}, "required": ["param"]}}]


@pytest.fixture
def kb(monkeypatch):
    calls = []

    def rpc(url, method, params, timeout=60, auth=None):
        calls.append((url, method, params))
        if method == "tools/list":
            return {"result": {"tools": AMARI_TOOLS if "amarisoft" in url else SPEC_TOOLS}}
        data = {"cause": 15, "name": "No suitable cells in tracking area"} if params["name"] == "lookup_cause" else {"results": []}
        return {"result": {"content": [{"type": "text", "text": json.dumps(data)}]}}

    monkeypatch.setattr(mcp_kb, "mcp_rpc", rpc)
    mcp_kb.KBCredentials().set(mcp_kb.DEFAULT_SPEC_MCP_URL, "Bearer k")  # 同主机共用，两个知识库都可用
    kb_tools.reset()
    yield calls
    kb_tools.reset()


class ToolLLM:
    """第一次要求查 lookup_cause，拿到结果后输出 JSON。"""
    enabled, api_base, model = True, "http://llm", "m"

    def __init__(self, rounds=1):
        self.seen, self.rounds = [], rounds

    def chat(self, messages, temperature=0.2, max_tokens=None, json_mode=False, tools=None, tool_choice=None):
        self.seen.append({"messages": messages, "tools": tools, "tool_choice": tool_choice})
        asked = sum(1 for m in messages if m.get("role") == "tool")
        if tools and tool_choice != "none" and asked < self.rounds:
            return LLMResponse("", "tool_calls", {}, [{"id": f"c{asked}", "type": "function",
                                                       "function": {"name": "3gpp__lookup_cause", "arguments": json.dumps({"cause": 15})}}])
        tool_text = next((m["content"] for m in messages if m.get("role") == "tool"), "")
        return LLMResponse(json.dumps({"answer": "No suitable cells" in tool_text}), "stop", {})


def _gen(shared):
    return generate_json(shared=shared, template_name="req_parse.txt", variables={}, warn_tag="RequirementParseNode",
                         schema={"type": "object", "required": ["answer"]})


def test_model_queries_kb_on_demand(kb):
    llm = ToolLLM()
    shared = {"llm_client": llm}
    assert _gen(shared) == {"answer": True}
    names = [t["function"]["name"] for t in llm.seen[0]["tools"]]
    assert names == ["3gpp__lookup_cause", "amarisoft__lookup_amarisoft_param"], "只挂白名单里的查询工具，带前缀"
    assert "【知识库工具】" in llm.seen[0]["messages"][0]["content"]
    assert any(c[1] == "tools/call" and c[2] == {"name": "lookup_cause", "arguments": {"cause": 15}} for c in kb)
    usage = shared["llm_usage"]
    assert usage["kb_lookups"] == 1 and usage["by_agent"]["RequirementParseNode"]["kb_lookups"] == 1
    assert usage["kb_lookup_log"][0]["tool"] == "3gpp__lookup_cause" and usage["kb_lookup_log"][0]["ok"]


def test_call_cap(kb, monkeypatch):
    monkeypatch.setattr(kb_tools, "MAX_CALLS", 2)
    llm = ToolLLM(rounds=10)
    shared = {"llm_client": llm}
    assert _gen(shared) == {"answer": True}
    assert shared["llm_usage"]["kb_lookups"] == 2
    assert llm.seen[-1]["tool_choice"] == "none", "到上限后不让再查，要求直接出结果"


def test_fallback_when_api_rejects_tools(kb):
    class NoTools(ToolLLM):
        def chat(self, messages, tools=None, **kw):
            if tools:
                raise LLMHTTPError(400, "tools is not supported by this model")
            return LLMResponse(json.dumps({"answer": False}), "stop", {})

    llm = NoTools()
    assert _gen({"llm_client": llm}) == {"answer": False}
    assert _gen({"llm_client": llm}) == {"answer": False}  # 记住了，不再先失败一次


def test_old_client_without_tools_param(kb):
    class Old:
        enabled, api_base, model = True, "http://old", "m"

        def chat(self, messages, temperature=0.2, max_tokens=None, json_mode=False):
            return LLMResponse(json.dumps({"answer": False}), "stop", {})

    assert _gen({"llm_client": Old()}) == {"answer": False}


def test_disabled_by_setting(kb):
    s = mcp_kb.KBSettings()
    s.save({**s.read(), "agent_tools": False})
    kb_tools.reset()
    llm = ToolLLM()
    _gen({"llm_client": llm})
    assert llm.seen[0]["tools"] is None


def test_no_kb_no_tools(monkeypatch):
    kb_tools.reset()
    monkeypatch.setattr(mcp_kb, "mcp_rpc", lambda *a, **k: pytest.fail("没 Key 不应请求"))
    llm = ToolLLM()
    _gen({"llm_client": llm})
    assert llm.seen[0]["tools"] is None


def test_mcp_kb_tools(kb):
    import asyncio
    import testflow_mcp as m

    listed = asyncio.run(m.call_tool("kb_tools", {}, {}))
    data = json.loads(listed["content"][0]["text"])
    assert {t["name"] for t in data["tools"]} == {"3gpp__lookup_cause", "amarisoft__lookup_amarisoft_param"}
    res = asyncio.run(m.call_tool("kb_query", {"tool": "3gpp__lookup_cause", "arguments": {"cause": 15}}, {}))
    assert "No suitable cells" in res["content"][0]["text"] and not res.get("isError")
    bad = asyncio.run(m.call_tool("kb_query", {"tool": "3gpp__list_specs"}, {}))
    assert bad.get("isError")
