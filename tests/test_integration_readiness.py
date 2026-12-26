"""联调前复评发现的问题：两条执行路线共用检查、扫描项名字闭合、统计项不拖累整条用例、引用齐全、编号和频点可追溯。"""
import copy
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from core import design_rules, export_gate, final_revision, tcd, verdict  # noqa: E402
from utils.req_import import link_original  # noqa: E402

NTN = {"cell_id": "Cell1", "rat": "NR_NTN", "band": "n256", "duplex": "FDD", "dl_arfcn": 437000, "ul_arfcn": 399000,
       "ssb_arfcn": 437090, "bandwidth_mhz": 5, "scs_khz": 15, "rf_status": "candidate"}
GAP = "nonCriticalExtension.x.measConfig.measGapConfig"


def rules(obj):
    return {i["rule"] for i in design_rules.check(obj)}


def case(**kw):
    return {"tc_id": "TC-1", "configuration": {"cells": [copy.deepcopy(NTN)]}, "message_contents": [], "procedure": [],
            "pass_fail": ["UE 注册成功"], **kw}


def msg(mid, name, *ies):
    return {"msg_id": mid, "message": name, "direction": "DL", "ies": [{"path": p, "value": v} for p, v in ies]}


def test_flat_and_list_cell_config_get_same_preflight():
    flat = {"case_id": "A", "cell_config": copy.deepcopy(NTN), "pass_criteria": ["注册成功"]}
    listed = {"case_id": "A", "cell_config": {"cells": [copy.deepcopy(NTN)]}, "pass_criteria": ["注册成功"]}
    a, b = verdict.classify(flat), verdict.classify(listed)
    assert a == b and len(a["preflight"]) == 3 and a["preflight"][0].startswith("Cell1 ")
    assert "2185.450 MHz" in a["preflight"][0] and "GSCN 5464" in a["preflight"][0]
    # 核心网类配置没有小区字段，不能硬凑出一个小区
    assert design_rules.view({"cell_config": {"notes": []}})["cells"] == []


def test_single_cell_draft_keeps_cell_id():
    tc = tcd.normalize_tcd({"title": "t", "configuration": {"cells": [{**NTN, "cell_id": "Cell11"}]},
                            "procedure": [{"actor": "SS", "action": "CELL_OFF", "params": {"cell": "Cell11"}}]})
    draft = tcd.to_amarisoft(tc)
    assert draft["cell_config"]["cell_id"] == "Cell11"
    assert "CELL-UNDEFINED" not in rules(draft)


def test_stat_lines_do_not_downgrade_whole_case():
    tc = case(pass_fail=["UE 注册成功", "统计项（门限未批准，不出 PASS/FAIL）：注册时延"])
    assert verdict.classify(tc)["verdict_mode"] == "formal"
    assert [len(x) for x in verdict.criteria_split(tc)] == [1, 1]
    assert verdict.classify(case(pass_fail=["统计项：注册时延"]))["verdict_mode"] == "statistics_only"
    assert verdict.classify(case(pass_fail=["注册时延不超过 5 s，门限未批准，仅统计"]))["verdict_mode"] == "statistics_only"


def test_vary_name_matches_in_case_and_export():
    raw = {"title": "t", "message_contents": [{"msg_id": "M1", "message": "SIB19", "ies": [{"path": "a.b", "value": 1, "vary": "1 / 2"}]}],
           "parameter_variations": [{"name": "Koffset", "values": ["1", "2"]}]}
    assert tcd.normalize_tcd(raw)["message_contents"][0]["ies"][0]["vary"] == "Koffset"
    tc = case(message_contents=[{"msg_id": "M1", "message": "SIB19", "ies": [{"path": "a.b", "value": 1, "vary": "别的"}]}],
              parameter_variations=[{"name": "x", "values": ["1"]}, {"name": "y", "values": ["2"]}])
    assert "SWEEP-VARY-NAME" in rules(tc)
    ams = {"cell_config": NTN, "message_configs": [{"msg_id": "M1", "ies": [{"path": "a.b", "value": 1, "vary": "Koffset"}]}],
           "key_parameters": [{"name": "Koffset", "values": ["1", "2"], "variants": [{"id": "V1"}]}]}
    assert "SWEEP-VARY-NAME" not in rules(ams)
    assert export_gate.fix_vary_case({"message_contents": [], "parameter_variations": []}) == []


def test_ntn_serving_cell_needs_per_ue_gap():
    bad = case(message_contents=[msg("M1", "RRCReconfiguration", (GAP + ".gapFR1", "setup: gapOffset 0"))])
    good = case(message_contents=[msg("M1", "RRCReconfiguration", (GAP + ".gapUE", "setup: gapOffset 0"))])
    assert "PRE-NTN-GAP-UE" in rules(bad) and "PRE-NTN-GAP-UE" not in rules(good)
    tn = copy.deepcopy(bad)
    tn["configuration"]["cells"][0].update({"rat": "NR", "band": "n78"})
    assert "PRE-NTN-GAP-UE" not in rules(tn)


def test_two_gaps_need_capability_precondition():
    two = [(GAP + f".gapToAddModList-r17[{i}].measGapId-r17", i + 1) for i in (0, 1)]
    tc = case(message_contents=[msg("M1", "RRCReconfiguration", *two)])
    assert "PRE-TWO-GAP-CAP" in rules(tc)
    tc["initial_conditions"] = {"ue": ["UE 上报 parallelMeasurementGap-r17 = n2"]}
    assert "PRE-TWO-GAP-CAP" not in rules(tc)
    assert "PRE-TWO-GAP-CAP" not in rules(case(message_contents=[msg("M1", "RRCReconfiguration", *two[:1])]))


def test_early_measurement_is_not_a_failure():
    def tc(text):
        return case(title="distanceThresh 触发邻区测量", pass_fail=[text])
    assert "CRIT-MEAS-OPTIONAL" in rules(tc("距离 9.5 km 时不启动邻区测量"))
    assert "CRIT-MEAS-OPTIONAL" not in rules(tc("统计项：距离 9.5 km 时是否没有启动测量"))
    assert "CRIT-MEAS-OPTIONAL" not in rules(tc("距离 10.5 km 时启动邻区测量"))


def test_unapproved_number_in_formal_criteria():
    assert "CRIT-UNAPPROVED" in rules(case(pass_fail=["成功率不低于 98%（建议值）"]))
    assert "CRIT-UNAPPROVED" not in rules(case(pass_fail=["统计项：成功率不低于 98%（建议值）"]))
    assert "CRIT-UNAPPROVED" not in rules(case(pass_fail=["成功率不低于 98%（建议值）"], technique="performance"))


def test_undefined_cell_and_missing_message_content():
    tc = case(procedure=[{"step": 1, "actor": "SS", "action": "SEND", "message": "RRCReconfiguration", "params": {"cell": "Cell2"}}])
    assert {"CELL-UNDEFINED", "MSG-NO-CONTENT"} <= rules(tc)
    tc["configuration"]["cells"].append({**NTN, "cell_id": "Cell2"})
    tc["message_contents"] = [msg("M1", "RRCReconfiguration", ("a", 1))]
    tc["procedure"][0]["msg_ref"] = "M1"
    assert not {"CELL-UNDEFINED", "MSG-NO-CONTENT"} & rules(tc)


def test_sib25_needs_scheduling():
    sib25 = msg("M2", "SIB25", ("tn-AreaId", 1))
    assert "PRE-SIB25-SCHED" in rules(case(message_contents=[sib25]))
    sib1 = msg("M1", "SIB1", ("nonCriticalExtension.si-SchedulingInfo-v1700.schedulingInfoList2-r17[0].si-Periodicity-r17", "rf16"))
    assert "PRE-SIB25-SCHED" not in rules(case(message_contents=[sib1, sib25]))


def test_frequency_change_reaches_requirements_and_objectives():
    rec = {"test_case_spec": {"testcases": [case()]},
           "requirement_spec": {"final_requirements": [{"req_id": "AR-1", "origin": {"id": "437070"},
                                                        "acceptance": {"pass_fail": ["搜网含频点 437070"]}}]},
           "test_design_spec": {"objectives": [{"success_criteria": ["频点 437070"]}]},
           "final_revisions": [{"changes": [{"diff": [{"field": "配置 小区 Cell1.ssb_arfcn", "before": "437070", "after": "437090"}]}]}]}
    notes = final_revision.sync_frequencies(rec)
    assert len(notes) == 2 and rec["test_design_spec"]["objectives"][0]["success_criteria"] == ["频点 437090"]
    req = rec["requirement_spec"]["final_requirements"][0]
    assert req["acceptance"]["pass_fail"] == ["搜网含频点 437090"] and req["origin"]["id"] == "437070"
    assert rec["final_revisions"][0]["changes"][0]["diff"][0]["before"] == "437070"
    assert final_revision.sync_frequencies(rec) == []


def test_frequency_still_in_use_is_not_rewritten():
    tc = case()
    tc["configuration"]["cells"].append({**NTN, "cell_id": "Cell2", "ssb_arfcn": 437070})
    rec = {"test_case_spec": {"testcases": [tc]}, "test_design_spec": {"objectives": [{"goal": "437070"}]},
           "final_revisions": [{"changes": [{"diff": [{"field": "ssb_arfcn", "before": "437070", "after": "437090"}]}]}]}
    assert final_revision.sync_frequencies(rec) == []


def test_original_requirement_id_is_kept():
    def parsed(rid, text="【AR {}｜SR 9】\n描述：同一条需求"):
        return {"meta": [{"req_id": f"AR-{rid}", "origin": {"id": rid, "parent_id": "9", "row": 49, "sha256": rid}}], "requirements": [text.format(rid)]}
    new = parsed("63046")
    assert link_original(new, parsed("63045")) == ["第 49 行（9）：63045 → 63046"]
    assert new["meta"][0]["origin"]["original_id"] == "63045" and new["meta"][0]["origin"]["id"] == "63046"
    other = parsed("63046")
    assert link_original(other, parsed("63045", "【AR {}】\n描述：另一条")) == [] and "original_id" not in other["meta"][0]["origin"]
