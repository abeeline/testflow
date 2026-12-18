"""3GPP 规范库适配（鉴权、按工具名调用）、NAS / MAC CE 核对、协议仪表导出闸门的回归用例。

用例来自仪表开发方对 NR-NTN 协议设计稿（v6）的反馈：NAS IE 写成中文、vary 指向取值而不是扫描项、
单小区 / 多小区 cell_config 两种写法、TDD 小区缺频点、改过的稿版本号不变。"""
import json

from core import export_gate, ie_gate, l3_ies, spec_kb
from exec_cases import PROTOCOL_BUNDLE_VERSION, stamp_protocol_bundle
from utils import mcp_kb


# ---------- 鉴权与 MCP 配置 ----------

def test_normalize_auth_and_mcp_config():
    assert mcp_kb.normalize_auth("Bearer <abc123>") == "Bearer abc123"
    assert mcp_kb.normalize_auth("abc123") == "Bearer abc123"
    assert mcp_kb.normalize_auth("Authorization: Bearer x") == "Bearer x"
    assert mcp_kb.normalize_auth("") == ""
    cfg = mcp_kb.parse_mcp_config(json.dumps({"mcpServers": {"3gpp-kb": {
        "url": "https://kb.example.com/mcp", "headers": {"Authorization": "Bearer <t0k>"}}}}))
    assert cfg == {"url": "https://kb.example.com/mcp", "authorization": "Bearer t0k"}
    assert mcp_kb.parse_mcp_config("https://kb.example.com/mcp") is None
    # 地址框粘整段配置：拆出地址和鉴权头；单独填的鉴权头优先
    assert mcp_kb.split_url_and_auth(json.dumps({"url": "https://a.b/mcp", "headers": {"authorization": "k"}}), None) \
        == ("https://a.b/mcp", "Bearer k")
    assert mcp_kb.split_url_and_auth("https://a.b/mcp", None) == ("https://a.b/mcp", None)
    assert mcp_kb.split_url_and_auth("https://a.b/mcp", "") == ("https://a.b/mcp", "")


class _Resp:
    def __init__(self, payload):
        self._raw = ("event: message\ndata: " + json.dumps(payload) + "\n").encode()
        self.headers = {"Content-Type": "text/event-stream"}

    def read(self):
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _fake_spec_server(monkeypatch, seen):
    tools = [{"name": "list_specs", "inputSchema": {"properties": {"release": {}}}},
             {"name": "search_clauses", "inputSchema": {"properties": {"query": {}, "top_k": {}}}},
             {"name": "lookup_asn1", "inputSchema": {"properties": {"ie_name": {}}}}]

    def urlopen(req, timeout=0):
        body = json.loads(req.data)
        seen.append((req.get_header("Authorization"), body["method"], body.get("params", {})))
        if body["method"] == "tools/list":
            return _Resp({"jsonrpc": "2.0", "id": 1, "result": {"tools": tools}})
        args = body["params"]["arguments"]
        if body["params"]["name"] == "search_clauses":
            data = {"results": [{"spec_id": "38.331", "version": "v19.4.0", "clause": "5.2.2.4.21",
                                 "title": "Actions upon reception of SIB19", "snippet": "The UE shall ..."}],
                    "query": args["query"]}
        else:
            data = {"definitions": []}
        return _Resp({"jsonrpc": "2.0", "id": 1, "result": {"content": [{"type": "text", "text": json.dumps(data)}]}})

    monkeypatch.setattr(mcp_kb.urllib.request, "urlopen", urlopen)


def test_query_kb_uses_saved_auth_and_spec_search_tool(monkeypatch, tmp_path):
    monkeypatch.setattr(mcp_kb, "CREDENTIALS_PATH", tmp_path / "cred.json")
    mcp_kb._tool_cache.clear()
    seen = []
    _fake_spec_server(monkeypatch, seen)
    url = "https://kb.example.com/mcp"
    mcp_kb.KBCredentials().set(url, "Bearer s3cret")
    res = mcp_kb.query_kb(url, "SIB19 接收")
    # 第一个工具是 list_specs，但检索要用 search_clauses，参数是原问题而不是带引用提示词的长问题
    assert seen[-1][1] == "tools/call" and seen[-1][2]["name"] == "search_clauses"
    assert seen[-1][2]["arguments"] == {"query": "SIB19 接收", "top_k": 6}
    assert all(h == "Bearer s3cret" for h, _, _ in seen), "每个请求都要带已保存的鉴权头"
    assert res["citations"] == ["TS 38.331 v19.4.0 §5.2.2.4.21 Actions upon reception of SIB19"]
    assert "📚 引用来源" in res["answer"]
    # 测试未保存的表单：传入的鉴权头优先
    mcp_kb.query_kb(url, "x", auth="Bearer other")
    assert seen[-1][0] == "Bearer other"


def test_generic_kb_still_gets_citation_prompt():
    tools = [{"name": "3GPP调用", "inputSchema": {"properties": {"query": {}}}}]
    assert mcp_kb.pick_search_tool(tools)["name"] == "3GPP调用"
    assert mcp_kb.pick_search_tool([{"name": "a"}, {"name": "b", "inputSchema": {"properties": {"query": {}}}}])["name"] == "b"


# ---------- NAS / MAC CE ----------

def test_nas_chinese_ie_mapped_to_standard_ie():
    ie = {"path": "卫星 NG-RAN 不允许指示", "value": "置位"}
    v = ie_gate.check_ie("REGISTRATION REJECT", ie)
    assert v["status"] == "fixed"
    assert ie["path"] == "Extended 5GMM cause" and ie["value"] == "'00000001'B"
    assert ie["fixed_from"] == "卫星 NG-RAN 不允许指示" and ie["value_from"] == "置位"


def test_nas_type_name_and_unknown_ie():
    ie = {"path": "5GS tracking area identity list", "value": "{TAC 1}"}
    assert ie_gate.check_ie("RegistrationAccept", ie)["status"] == "fixed" and ie["path"] == "TAI list"
    v = ie_gate.check_ie("SERVICE REJECT", {"path": "T3446 value", "value": "2min"})
    assert v["status"] == "error" and "T3346 value" in v["suggestions"]
    v = ie_gate.check_ie("REGISTRATION REJECT", {"path": "注册拒绝原因", "value": "#15"})
    assert v["status"] == "error" and "中文" in v["issues"][0]


def test_mac_ce_lcid_against_38321_table():
    assert l3_ies.mac_ce("Differential Koffset MAC CE")["elcid"] == 230
    assert ie_gate.check_ie("Differential Koffset MAC CE", {"path": "MAC subheader.LCID", "value": 34})["status"] == "ok"
    ie = {"path": "MAC subheader.LCID", "value": 54}
    v = ie_gate.check_ie("Timing Advance Report MAC CE", ie)
    assert v["status"] == "fixed" and ie["value"] == 44 and ie["value_from"] == 54
    assert ie_gate.check_ie("Timing Advance Report MAC CE", {"path": "eLCID", "value": 1})["status"] == "error"


# ---------- 规范库补充核对 ----------

class _FakeKB(spec_kb.SpecKB):
    def __init__(self, defs, examples=None):
        self.url, self.timeout, self.enabled = "fake", 1, True
        self._defs = defs
        self._examples = examples or {}


def test_crosscheck_newer_release_field_and_confirmed_missing():
    base = "servingCellConfigCommon.uplinkConfigCommon.initialUplinkBWP.rach-ConfigCommon.setup."
    kb = _FakeKB({"RACH-ConfigCommon": {"spec_id": "38.331", "version": "v19.4.0",
                                        "definition": "RACH-ConfigCommon ::= SEQUENCE { ... rach-ConfigAdapt-r19 RA-AdaptConfig-r19 }"}})
    cross = lambda m, ie: spec_kb.crosscheck_ie(kb, m, ie)  # noqa: E731
    msgs = [{"msg_id": "M1", "message": "SIB1", "ies": [
        {"path": base + "rach-ConfigAdapt-r19", "value": "x"},
        {"path": base + "ra-ContentionResolutionTimerExt-r18", "value": "sf256"}]}]
    rep = ie_gate.check_messages(msgs, crosscheck=cross)
    new, fake = (ie["asn1"] for ie in msgs[0]["ies"])
    assert new["status"] == "warning" and new["spec_kb"]["found"]
    assert fake["status"] == "error" and fake["spec_kb"] == {"found": False, "type": "RACH-ConfigCommon", "version": "TS 38.331 v19.4.0"}
    assert len(rep["errors"]) == 1, "规范库确认存在的新字段不再算错误"


def test_crosscheck_attaches_conformance_examples_for_bad_values():
    kb = _FakeKB({}, {"numberOfMsg4HARQ-ACK-Repetitions-r18": ["TS 38.523-1 v19.6.0 §7.1.1.1.31.3.3：'1100'B"]})
    ie = {"path": "ntn-CovEnh-r18.numberOfMsg4HARQ-ACK-Repetitions-r18", "value": "{n2, n4, n8}"}
    ie["asn1"] = ie_gate.check_ie("SIB19", ie)
    assert spec_kb.crosscheck_ie(kb, "SIB19", ie)
    assert ie["asn1"]["status"] == "error" and ie["asn1"]["spec_kb"]["examples"]


# ---------- 导出闸门 ----------

def test_cell_config_unified_and_ascii_keys():
    item = {"cell_config": {"band": "n256", "duplex": "FDD", "dl_arfcn": 1, "ul_arfcn": 2, "扫描组合": "A/B"},
            "message_configs": [{"msg_id": "M1", "ies": []}]}
    export_gate.gate_protocol_item(item)
    cells = item["cell_config"]["cells"]
    assert len(cells) == 1 and cells[0]["band"] == "n256"
    assert "扫描组合" not in cells[0] and cells[0]["notes"] == [{"label": "扫描组合", "value": "A/B"}]

    item = {"cell_config": {"cells": [{"cell_id": "C1", "duplex": "TDD", "dl_arfcn": 630000},
                                      {"cell_id": "C2", "duplex": "TDD", "ssb_arfcn": 632628}]},
            "message_configs": [{"msg_id": "M1"}]}
    ex = export_gate.gate_protocol_item(item)
    assert item["cell_config"]["cells"][0]["ul_arfcn"] == 630000
    assert any("C2" in o and "dl_arfcn" in o for o in ex["open_points"])


def test_vary_points_at_parameter_variation_name():
    item = {"message_configs": [{"msg_id": "M1", "ies": [{"path": "a.b.koffset", "value": 10, "vary": "0 / 10 / 63"}]}],
            "parameter_variations": [{"name": "Differential Koffset", "values": [0, 10, 63]},
                                     {"name": "other", "values": ["x"]}]}
    export_gate.gate_protocol_item(item)
    assert item["message_configs"][0]["ies"][0]["vary"] == "Differential Koffset"

    item = {"message_configs": [{"msg_id": "M1", "ies": [{"path": "x.offsetThresholdTA-r17", "value": "ms2",
                                                          "vary": "ms0dot5 / ms2 / ms15"}]}], "parameter_variations": []}
    export_gate.gate_protocol_item(item)
    assert item["parameter_variations"] == [{"name": "offsetThresholdTA-r17", "values": ["ms0dot5", "ms2", "ms15"],
                                             "source": "export_gate: 由 ies[].vary 取值列表生成"}]
    assert item["message_configs"][0]["ies"][0]["vary"] == "offsetThresholdTA-r17"

    item = {"message_configs": [{"msg_id": "M1", "ies": [{"path": "p", "vary": "threshPropDelayDiff"}]}]}
    ex = export_gate.gate_protocol_item(item)
    assert any("threshPropDelayDiff" in o for o in ex["open_points"])


def test_empty_message_configs_flagged():
    ex = export_gate.gate_protocol_item({"message_configs": [], "cell_config": {}})
    assert any("message_configs 为空" in o for o in ex["open_points"])


def test_stamp_changes_digest_when_content_changes():
    b = {"items": [{"case_id": "PRT-001", "procedure": [{"actor": "TESTER", "action": "POWER_ON_UE"}]}]}
    stamp_protocol_bundle(b)
    first = b["content_sha256"]
    assert b["version"] == PROTOCOL_BUNDLE_VERSION == 7
    assert b["tester_actions"] == {"POWER_ON_UE": {"count": 1, "cases": ["PRT-001"]}}
    assert b["spec_baseline"]["mac"].startswith("TS 38.321")
    b["items"][0]["title"] = "改过"
    stamp_protocol_bundle(b)
    assert b["content_sha256"] != first


def test_ntn_cells_get_scenario_profiles():
    item = {"message_configs": [{"msg_id": "M1"}], "cell_config": {"cells": [
        {"cell_id": "Cell1", "rat": "NR_NTN", "band": "n256", "ssb_rsrp_dbm": -85, "satellite": "LEO-600 透明转发，准地面固定波束"},
        {"cell_id": "Cell2", "rat": "NR_NTN", "band": "n256", "ssb_rsrp_dbm": -118, "satellite": "第二颗LEO-600"},
        {"cell_id": "Cell3", "rat": "NR_NTN", "band": "n256", "satellite": "时延差 3 ms"},
        {"cell_id": "Cell9", "rat": "NR", "band": "n78", "duplex": "TDD", "dl_arfcn": 630000},
        {"cell_id": "Cell4", "rat": "NR_NTN", "band": "n256",
         "orbit_profile": {"orbit": "GEO", "explicit": {"ta_common_drift_us_per_s": -0.2}},
         "channel_profile": {"model": "NTN-TDL-C", "level": "weak"}}]}}
    ex = export_gate.gate_protocol_item(item)
    c1, c2, c3, tn, c4 = item["cell_config"]["cells"]
    assert c1["orbit_profile"]["orbit"] == "LEO" and c1["orbit_profile"]["altitude_km"] == 600
    assert c1["orbit_profile"]["beam"] == "quasi_earth_fixed"
    assert c1["channel_profile"]["model"] == "AWGN" and c1["channel_profile"]["level"] == "nominal"
    assert c2["orbit_profile"]["orbit"] == "LEO" and c2["channel_profile"]["level"] == "weak"
    assert "orbit_profile" not in tn and "channel_profile" not in tn, "地面小区不加星历 / 信道描述"
    assert c4["channel_profile"] == {"model": "NTN-TDL-C", "level": "weak"}, "已写的场景描述不覆盖"
    assert any("Cell3" in o and "轨道类型" in o for o in ex["open_points"])
    assert any("Cell4" in o and "explicit_reason" in o for o in ex["open_points"])
