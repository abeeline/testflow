"""Amarisoft 知识库（amarisoft-kb MCP）：默认配置、共用 API Key、整段粘贴、Amarisoft 用例核对、导出 bundle。"""
import json

import pytest

from core import amarisoft_kb
from utils import mcp_kb

AMARI = mcp_kb.DEFAULT_AMARISOFT_MCP_URL
SPEC = mcp_kb.DEFAULT_SPEC_MCP_URL


@pytest.fixture
def kbdir(monkeypatch, tmp_path):
    monkeypatch.setattr(mcp_kb, "SETTINGS_PATH", tmp_path / "kb-settings.json")
    monkeypatch.setattr(mcp_kb, "CREDENTIALS_PATH", tmp_path / "kb-credentials.json")
    monkeypatch.delenv(mcp_kb.ENV_API_KEY, raising=False)
    mcp_kb._tool_cache.clear()
    amarisoft_kb._KBS.clear()
    return tmp_path


TOOLS = [
    {"name": "get_kb_overview", "inputSchema": {"properties": {}}},
    {"name": "get_amarisoft_template", "inputSchema": {"properties": {"rat": {}, "scenario": {}}}},
    {"name": "lookup_amarisoft_param", "inputSchema": {"properties": {"name": {}}}},
    {"name": "lookup_cn_nas_abnormal", "inputSchema": {"properties": {"query": {}}}},
    {"name": "calc_arfcn_ssb", "inputSchema": {"properties": {"band": {}, "arfcn": {}, "ssb_nr_arfcn": {}, "bandwidth": {}, "scs": {}}}},
    {"name": "search_amarisoft_docs", "inputSchema": {"properties": {"query": {}, "doc_type": {}}}},
    {"name": "validate_amarisoft_config", "inputSchema": {"properties": {"config": {}}}},
]


def _fake_server(monkeypatch, calls):
    def rpc(url, method, params, timeout=60, auth=None):
        calls.append((url, method, params, mcp_kb.KBCredentials().get(url) if auth is None else auth))
        if method == "tools/list":
            return {"result": {"tools": TOOLS}}
        name, args = params["name"], params["arguments"]
        data = {
            "get_kb_overview": {"version": "2026-12-29"},
            "get_amarisoft_template": {"results": [{"file": "gnb-sa-ntn-leo.cfg", "tier": 1}]},
            "lookup_cn_nas_abnormal": {"results": [{"param": "attach_reject_filter", "api": "config_set"}]},
            "search_amarisoft_docs": {"results": [{"doc": "ntn.wiki", "section": "NTN", "snippet": "nr_cell_list.ntn ...",
                                                   "url": "https://tech-academy.amarisoft.com/ntn"}]},
        }.get(name)
        if name == "lookup_amarisoft_param":
            data = ({"results": [{"name": args["name"], "path": f"nr_cell_list[].{args['name']}", "type": "integer"}]}
                    if args["name"] in ("ssb_nr_arfcn", "band") else {"results": []})
        if name == "calc_arfcn_ssb":
            data = {"valid": False, "errors": ["ssb_nr_arfcn 630000 不在 n78 SSB 栅格上"]}
        return {"result": {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}]}}

    monkeypatch.setattr(mcp_kb, "mcp_rpc", rpc)


def test_defaults_and_not_ready_without_key(kbdir, monkeypatch):
    cfg = mcp_kb.KBSettings().read()
    assert cfg["mcp_url"] == SPEC and cfg["amarisoft_mcp_url"] == AMARI
    # 默认地址没 Key：不发请求
    assert not mcp_kb.kb_ready(SPEC) and not mcp_kb.kb_ready(AMARI)
    assert amarisoft_kb.default_kb() is None
    monkeypatch.setattr(mcp_kb, "mcp_rpc", lambda *a, **k: pytest.fail("没 Key 时不应请求"))
    assert mcp_kb.retrieve("RRC", [{"scope": "kb_public", "mcp_url": SPEC}]) == ([], [])
    # 保存成空串表示不用，不再回到默认
    s = mcp_kb.KBSettings()
    s.save({**cfg, "amarisoft_mcp_url": ""})
    assert s.read()["amarisoft_mcp_url"] == "" and s.read()["mcp_url"] == SPEC


def test_shared_api_key_same_host_and_env(kbdir, monkeypatch):
    cred = mcp_kb.KBCredentials()
    cred.set(SPEC, "Bearer k1")
    assert cred.get(AMARI) == "Bearer k1", "同一主机共用 API Key"
    assert mcp_kb.kb_ready(AMARI)
    assert cred.get("https://other.example.com/mcp") == ""
    cred.set(SPEC, "")
    monkeypatch.setenv(mcp_kb.ENV_API_KEY, "k2")
    assert cred.get(AMARI) == "Bearer k2"
    assert cred.get("https://other.example.com/mcp") == "", "环境变量只给默认主机"


def test_paste_both_servers():
    text = json.dumps({"mcpServers": {
        "3gpp-kb": {"url": SPEC, "headers": {"Authorization": "Bearer <替换为发放的_MCP_API_KEY>"}},
        "amarisoft-kb": {"url": AMARI, "headers": {"Authorization": "Bearer abc"}}}}, ensure_ascii=False)
    servers = mcp_kb.parse_mcp_servers(text)
    assert servers["spec"] == {"url": SPEC, "authorization": ""}, "占位符当作没填"
    assert servers["amarisoft"] == {"url": AMARI, "authorization": "Bearer abc"}
    assert mcp_kb.parse_mcp_config(text)["url"] == SPEC


def test_settings_api_saves_both_from_paste(kbdir):
    from fastapi.testclient import TestClient
    import main

    client = TestClient(main.app)
    text = json.dumps({"mcpServers": {"3gpp-kb": {"url": SPEC, "headers": {"Authorization": "Bearer K"}},
                                      "amarisoft-kb": {"url": AMARI, "headers": {"Authorization": "Bearer K"}}}})
    r = client.post("/api/settings/kb", json={"mcp_url": text})
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["mcp_url"] == SPEC and data["amarisoft_mcp_url"] == AMARI
    assert data["has_auth"] and data["amarisoft_has_auth"] and data["amarisoft_ready"]
    assert "Bearer K" not in json.dumps(data), "接口不回显 Key"
    # 单独改 Amarisoft 地址，公共知识库不动
    r = client.post("/api/settings/kb", json={"mcp_url": SPEC, "amarisoft_mcp_url": ""})
    assert r.json()["amarisoft_mcp_url"] == "" and r.json()["mcp_url"] == SPEC


def test_annotate_amarisoft_case(kbdir, monkeypatch):
    calls = []
    _fake_server(monkeypatch, calls)
    mcp_kb.KBCredentials().set(SPEC, "Bearer k")  # 只给 3gpp-kb 配了 Key
    kb = amarisoft_kb.default_kb()
    assert kb and kb.enabled
    item = {"source_tc_id": "TC-1", "title": "NTN LEO 注册拒绝", "rat": "NR_NTN",
            "cell_config": {"band": "n78", "dl_arfcn": 632628, "ssb_nr_arfcn": 630000, "bandwidth_mhz": 100, "scs_khz": 30},
            "core_config": {"registration_result": "RegistrationReject", "5gmm_cause": 15},
            "expected_signaling": [{"layer": "NAS", "direction": "DL", "message": "RegistrationReject", "key_ies": {"5GMM cause": 15}}]}
    info = kb.annotate_item(item)
    assert info["template"]["rat"] == "NRNTN" and "gnb-sa-ntn-leo.cfg" in info["template"]["reference"]
    assert "attach_reject_filter" in info["cn_nas_abnormal"]["reference"]
    assert set(info["params"]) == {"band", "ssb_nr_arfcn"} and info["params"]["band"][0]["path"] == "nr_cell_list[].band"
    assert "dl_arfcn" in info["params_not_found"]
    assert info["arfcn_check"][0]["problems"] and any("calc_arfcn_ssb" in o for o in item["open_points"])
    assert info["kb_version"] == "2026-12-29"
    # 参数名按 inputSchema 对应：dl_arfcn → arfcn，bandwidth_mhz → bandwidth
    arfcn_call = next(c for c in calls if c[1] == "tools/call" and c[2]["name"] == "calc_arfcn_ssb")
    assert arfcn_call[2]["arguments"] == {"band": "n78", "arfcn": 632628, "ssb_nr_arfcn": 630000, "bandwidth": 100, "scs": 30}
    assert all(c[3] == "Bearer k" for c in calls), "amarisoft-kb 沿用 3gpp-kb 的 Key"
    # 同样的查询走缓存
    n = len(calls)
    kb.annotate_item(json.loads(json.dumps({k: v for k, v in item.items() if k != "amarisoft_kb"})))
    assert len(calls) == n


def test_kb_failure_does_not_break(kbdir, monkeypatch):
    def rpc(url, method, params, timeout=60, auth=None):
        if method == "tools/list":
            return {"result": {"tools": TOOLS}}
        raise RuntimeError("知识库请求失败: timeout")
    monkeypatch.setattr(mcp_kb, "mcp_rpc", rpc)
    mcp_kb.KBCredentials().set(AMARI, "Bearer k")
    kb = amarisoft_kb.default_kb()
    item = {"rat": "NR_SA", "cell_config": {"band": "n78", "dl_arfcn": 1}}
    assert kb.annotate_item(item) == {} and "amarisoft_kb" not in item
    assert kb._failures >= amarisoft_kb.MAX_FAILURES


def test_query_kb_uses_amarisoft_doc_search(kbdir, monkeypatch):
    calls = []
    _fake_server(monkeypatch, calls)
    mcp_kb.KBCredentials().set(AMARI, "Bearer k")
    res = mcp_kb.query_kb(AMARI, "NTN 小区配置")
    assert calls[-1][2] == {"name": "search_amarisoft_docs", "arguments": {"query": "NTN 小区配置"}}
    assert "ntn.wiki" in res["citations"][0] and "nr_cell_list.ntn" in res["answer"]


def test_bundle_carries_agent_rules(kbdir):
    import exec_cases

    b = exec_cases.build_bundle("amarisoft", [], {}, {}, [], [])
    assert b["version"] == 6 and len(b["agent_rules"]) == 4
    assert b["knowledge_bases"] == {"3gpp-kb": SPEC, "amarisoft-kb": AMARI}
    assert "amarisoft_kb" in b["field_guide"]
    assert "calc_arfcn_ssb" in b["agent_rules"][2]


def test_exec_node_annotates_amarisoft_cases(kbdir, monkeypatch):
    import exec_cases

    calls = []
    _fake_server(monkeypatch, calls)
    mcp_kb.KBCredentials().set(AMARI, "Bearer k")
    tc = {"tc_id": "TC-001", "title": "NR SA 注册", "rat": "NR_SA", "test_environment": {"primary": "AMARISOFT"},
          "test_purpose": {"with": "UE 关机", "when": "开机", "then": "注册成功"},
          "configuration": {"cells": [{"band": "n78", "ssb_nr_arfcn": 630000}]},
          "procedure": [{"step": 1, "actor": "UE", "action": "SEND", "message": "RegistrationRequest", "direction": "UL"}],
          "trace": {"req_ids": []}}
    ex = exec_cases.export_offline({"test_case_spec": {"testcases": [tc]}, "requirement_spec": {}})
    case = ex["bundles"]["amarisoft"]["cases"][0]
    assert "amarisoft_kb" in case and case["amarisoft_kb"]["template"]["rat"] == "NR"
    assert not any("未接入 Amarisoft 知识库" in w for w in ex["warnings"])
