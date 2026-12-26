"""设计规则、判定资格、消息实例合并、跨文件比对、澄清落地、部分重生成。

样本按评审发现的问题形态构造，用新编号和新取值，确认规则看的是字段和文字，不是用例编号；每条规则都带“改正后不报”的对照。
运行：python -m pytest -q tests/test_design_rules.py
"""
import asyncio
import copy
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("TESTFLOW_DATA_DIR", tempfile.mkdtemp(prefix="testflow-test-"))

import pytest  # noqa: E402

import core.llm as llm_runtime  # noqa: E402
import exec_cases  # noqa: E402
import main  # noqa: E402
from core import clarify_sync, crosscheck, design_rules as R, quality, verdict  # noqa: E402
from core.events import EventLog  # noqa: E402
from core.tcd import normalize_tcd, project  # noqa: E402
from utils.llm_client import LLMResponse  # noqa: E402
from utils.req_import import parse_requirement_sheet  # noqa: E402

llm_runtime._BACKOFF_BASE = 0
RRC = "RRCReconfiguration"
PDD = "otherConfig-v1700.propDelayDiffReportConfig-r17"
N256 = {"cell_id": "C1", "rat": "NR_NTN", "band": "n256", "dl_arfcn": 437000, "ssb_arfcn": 437090, "bandwidth_mhz": 5, "scs_khz": 15}


def _tc(messages=(), steps=(), cells=(), pv=(), pass_fail=("UE 行为符合预期",), **extra):
    return normalize_tcd({
        "tc_id": "TC-901", "title": "样本", "technique": "normal", "test_environment": {"primary": "PROTOCOL_ANALYZER"},
        "test_purpose": {"with": "已注册", "when": "触发", "then": "响应"},
        "configuration": {"cells": list(cells), "core": {}, "ue": {}}, "message_contents": list(messages),
        "procedure": list(steps) or [{"actor": "SS", "action": "CHECK", "expected": "符合", "verdict": True}],
        "parameter_variations": list(pv), "pass_fail": list(pass_fail),
        "trace": {"req_ids": ["REQ-1"], "source_refs": ["ROW-1"]}, **extra})


def _msg(mid, *ies, message=RRC):
    return {"msg_id": mid, "message": message, "direction": "DL", "ies": [{"path": p, "value": v} for p, v in ies]}


def _rules(tc, severity=None):
    return {i["rule"] for i in R.check(tc) if severity in (None, i["severity"])}


# ---------- 射频 ----------

@pytest.mark.parametrize("change, rule", [
    ({"ssb_arfcn": 437070}, "RF-SUBCARRIER-ALIGN"),                     # 350 kHz 不是 15 kHz 的整数倍
    ({"dl_arfcn": 436000, "ssb_arfcn": 435870}, "RF-SSB-BOUNDARY"),      # 偏 650 kHz，5 MHz 只容 450 kHz
    ({"ssb_arfcn": 437060}, "RF-SYNC-RASTER"),                          # 对齐子载波但不在 GSCN 上
])
def test_rf_combination(change, rule):
    assert rule in {i["rule"] for i in R.check_cells([{**N256, **change}])}
    assert R.check_cells([N256]) == []


def test_rf_sync_raster_depends_on_usage():
    cell = {"cell_id": "T1", "rat": "NR", "band": "n78", "dl_arfcn": 632628, "ssb_arfcn": 632628, "bandwidth_mhz": 20, "scs_khz": 30}
    assert [i["rule"] for i in R.check_cells([cell])] == ["RF-SYNC-RASTER"]
    assert R.check_cells([{**cell, "ssb_usage": "dedicated_measurement"}]) == []
    assert R.check_cells([{**cell, "dl_arfcn": 632640, "ssb_arfcn": 632640}]) == []
    assert [i["rule"] for i in R.check_cells([{**cell, "dl_arfcn": None, "ssb_arfcn": 632640}])] == ["RF-CARRIER-MISSING"]


def test_rf_stale_frequency_reference_is_located():
    path = "measConfig.measObjectToAddModList[0].measObject.measObjectNR.ssbFrequency"
    bad = [i for i in R.check(_tc([_msg("M1", (path, 437070))], cells=[N256])) if i["rule"] == "RF-FREQ-REF"]
    assert len(bad) == 1 and "M1" in bad[0]["where"] and path in bad[0]["where"]
    assert "RF-FREQ-REF" not in _rules(_tc([_msg("M1", (path, 437090))], cells=[N256]))


# ---------- 消息实例 ----------

def test_message_conflicts():
    both = _tc([_msg("M1", (f"{PDD}.setup.threshPropDelayDiff-r17", "ms1"), (PDD, "release"))])
    split = _tc([_msg("M1", (f"{PDD}.setup.threshPropDelayDiff-r17", "ms1")), _msg("M2", (PDD, "release"))])
    assert "MSG-SETUP-RELEASE" in _rules(both, R.ERROR)
    assert "MSG-SETUP-RELEASE" not in _rules(split)
    ev = "reportType.eventTriggered.eventId.eventD1-r17"
    clash = _tc([_msg("M1", (ev, "距离门限 5 km，timeToTrigger ms100"), (f"{ev}.timeToTrigger-r17", "ms5120"))])
    same = _tc([_msg("M1", (ev, "距离门限 5 km"), (f"{ev}.timeToTrigger-r17", "ms5120"))])
    assert "MSG-PARENT-CHILD" in _rules(clash, R.ERROR) and "MSG-PARENT-CHILD" not in _rules(same)


def test_runtime_value_needs_an_earlier_report():
    m = _msg("M1", ("measConfig.smtc1", "偏置 = 服务小区定时 + 上报的时延差"))
    send = {"actor": "SS", "action": "SEND", "direction": "DL", "message": RRC, "msg_ref": "M1"}
    report = {"actor": "UE", "action": "SEND", "direction": "UL", "message": "UEAssistanceInformation", "expected": "上报时延差", "verdict": True}
    assert "MSG-RUNTIME-ORDER" in _rules(_tc([m], [send, report]), R.ERROR)
    assert "MSG-RUNTIME-ORDER" not in _rules(_tc([m], [report, send]))


# ---------- 扫描 ----------

def test_sweep_values_need_their_own_criteria():
    m = _msg("M1", ("rlc-Config-v1700.t-ReassemblyExt-r17", "ms1600"))
    steps = [{"actor": "SS", "action": "SEND", "message": RRC, "msg_ref": "M1"},
             {"actor": "UE", "action": "SEND", "message": "RLC STATUS PDU", "expected": "约 1600 ms 收到，P = 0", "verdict": True}]
    pv = {"name": "t-ReassemblyExt-r17", "values": ["ms320", "ms1600"], "purpose": "两端"}
    assert "SWEEP-CRITERIA-SYNC" in _rules(_tc([m], steps, pv=[pv], pass_fail=["1600 ms 后上报"]), R.ERROR)
    branches = {**pv, "variants": [{"id": "V1", "value": "ms320", "expected": "约 320 ms"}, {"id": "V2", "value": "ms1600", "expected": "约 1600 ms"}]}
    assert "SWEEP-CRITERIA-SYNC" not in _rules(_tc([m], steps, pv=[branches], pass_fail=["1600 ms 后上报"]))
    assert "SWEEP-CRITERIA-SYNC" not in _rules(_tc([m], steps, pv=[pv], pass_fail=["320 ms / 1600 ms 到期后上报"]))


def test_sweep_listed_only_in_vary_is_checked_before_export():
    """取值只列在 ies[].vary 里：用例稿阶段就要报，不能等导出展开后才报。"""
    m = {"msg_id": "M1", "message": "MAC CE", "direction": "DL",
         "ies": [{"path": "Differential Koffset", "value": 40, "vary": "5 / 22 / 40"}]}
    steps = [{"actor": "SS", "action": "CHECK", "expected": "PUSCH 时隙后移", "verdict": True}]
    assert "SWEEP-CRITERIA-SYNC" in _rules(_tc([m], steps, pass_fail=["取 40 时偏移 440"]), R.ERROR)
    assert "SWEEP-CRITERIA-SYNC" not in _rules(_tc([m], steps, pass_fail=["取 5、22、40 时偏移分别为 475、458、440"]))


def test_on_off_sweep_needs_both_expectations():
    pv = {"name": "ta-Report-r17", "values": ["enabled", "不携带"], "purpose": "开关对照"}
    m = {"msg_id": "M1", "message": "SIB19", "direction": "DL", "ies": [{"path": "ta-Report-r17", "value": "enabled", "vary": "enabled / 不携带"}]}
    one_side = _tc([m], pv=[pv], pass_fail=["Msg5 不含 TA Report MAC CE"])
    assert "SWEEP-TOGGLE-SYNC" in _rules(one_side, R.ERROR)
    both = _tc([m], pv=[pv], pass_fail=["携带 ta-Report-r17 时 Msg5 含 TA Report MAC CE；不携带时不含"])
    assert "SWEEP-TOGGLE-SYNC" not in _rules(both)
    variants = {**pv, "variants": [{"id": "V1", "value": "enabled", "expected": "含 TA Report"}, {"id": "V2", "value": "不携带", "expected": "不含"}]}
    assert "SWEEP-TOGGLE-SYNC" not in _rules(_tc([m], pv=[variants], pass_fail=["Msg5 不含 TA Report MAC CE"]))


# ---------- 前提 ----------

def _pre(ies, text, **kw):
    return _rules(_tc([_msg("M1", *ies)], [{"actor": "SS", "action": "SCHEDULE", "expected": text, "verdict": True}], pass_fail=[text], **kw), R.ERROR)


@pytest.mark.parametrize("text, rule, base, fix", [
    ("DCI 0_1 调度 HARQ 进程 23，收到 PUSCH", "PRE-HARQ-5BIT", [("x.nrofHARQ-ProcessesForPUSCH-r17", "n32")],
     ("y.pusch-Config.setup.harq-ProcessNumberSizeDCI-0-1-r17", 5)),
    ("DCI 1_1 调度 HARQ 进程 18，收到 PDSCH", "PRE-HARQ-32", [("y.harq-ProcessNumberSizeDCI-1-1-r17", 5)],
     ("x.nrofHARQ-ProcessesForPDSCH-v1700", "n32")),
    ("TAR 触发 SR，SS 收到 SR", "PRE-TAR-SR", [("tar-Config-r17.setup.offsetThresholdTA-r17", "ms2")],
     ("tar-Config-r17.setup.timingAdvanceSR-r17", "enabled")),
    ("SPS 激活后进程禁用反馈，首个 PDSCH 仍有 HARQ-ACK", "PRE-SPS-FIRST-FEEDBACK", [("sps-Config.setup.periodicity", "ms20")],
     ("bwp.harq-FeedbackEnablingforSPSactive-r17", "true")),
])
def test_preconditions(text, rule, base, fix):
    assert rule in _pre(base, text)
    assert rule not in _pre(base + [fix], text)


def test_precondition_scope():
    """只写在说明里不算配置；写明有意不配的负测不报；进程数量和 CG 公式推算的进程号不需要 5 bit 字段。"""
    base = [("x.nrofHARQ-ProcessesForPUSCH-r17", "n32")]
    assert "PRE-HARQ-5BIT" in _pre(base, "DCI 0_1 调度 HARQ 进程 23，harq-ProcessNumberSizeDCI-0-1-r17 应为 5")
    assert "PRE-HARQ-5BIT" not in _pre(base, "不配置 harq-ProcessNumberSizeDCI-0-1-r17，DCI 0_1 不能调度 HARQ 进程 23")
    assert "PRE-HARQ-5BIT" not in _pre(base, "DCI 0_1 调度，共 16 个进程循环")
    assert "PRE-HARQ-5BIT" not in _pre(base, "CG 时机上 HARQ 进程 16~31 循环，收到 PUSCH")


def test_epoch_and_gap():
    past = _tc([_msg("M1", ("ntn-Config-r17.epochTime-r17", "广播时刻 - 4s"), message="SIB19")])
    ok = _tc([_msg("M1", ("ntn-Config-r17.epochTime-r17", "广播时刻对应的 {sfn, subFrameNR}"), message="SIB19")])
    assert "PRE-EPOCH-PAST" in _rules(past, R.ERROR) and "PRE-EPOCH-PAST" not in _rules(ok)

    def gap(offset):
        return _rules(_tc([_msg("M1", ("measObjectNR.smtc1", "sf40: 20, duration sf5"),
                                ("measGapConfig.gapFR1.setup", f"gapOffset {offset}, mgl ms6, mgrp ms40"))]))
    assert "PRE-GAP-SMTC" in gap(0) and "PRE-GAP-SMTC" not in gap(20)


def test_gap_wraps_period():
    """间隙从上一个周期末尾开始、跨到本周期开头，也算覆盖。"""
    r = lambda off: _rules(_tc([_msg("M1", ("measObjectNR.smtc1", "sf20: 0, duration sf5"),
                                     ("measGapConfig.gapFR1.setup", f"gapOffset {off}, mgl ms6, mgrp ms40"))]))
    assert "PRE-GAP-SMTC" not in r(39) and "PRE-GAP-SMTC" in r(30)


def test_ntn_rules():
    def ue(text):
        return _rules(_tc(initial_conditions={"ue": [text], "preamble": []}))
    assert "PRE-T430-IDLE" in ue("UE 处于 RRC_IDLE；T430 运行中") and "PRE-T430-IDLE" in ue("UE 处于 RRC_INACTIVE，T430 运行中")
    assert "PRE-T430-IDLE" not in ue("UE 处于 RRC_CONNECTED；T430 运行中")
    assert "PRE-T430-IDLE" not in ue("按分支处于 RRC_IDLE 或 RRC_CONNECTED；连接态 T430 运行中")

    tn = {"cell_id": "Cell11", "band": "n78", "rat": "NR"}
    ntn = {**N256, "cell_id": "Cell1", "band": "n256"}

    def mib(val, cell):
        return _rules(_tc([_msg("M1", ("cellBarred", val), message="MIB")], cells=[ntn, tn],
                          procedure=[{"step": 1, "actor": "SS", "action": "SEND", "message": "MIB", "msg_ref": "M1", "params": {"cell": cell}}]))
    assert "PRE-NTN-MIB" in mib("notBarred", "Cell1")
    assert "PRE-NTN-MIB" not in mib("barred", "Cell1") and "PRE-NTN-MIB" not in mib("notBarred", "Cell11")

    gap = "measGapConfig.gapToAddModList-r17[0]"
    assert "PRE-GAP-NCSG" in _rules(_tc([_msg("M1", (gap, "gapOffset 0, mgl ms1, mgrp ms40"))]))
    assert "PRE-GAP-NCSG" not in _rules(_tc([_msg("M1", (gap, "gapOffset 0, mgl ms1, mgrp ms40, ncsgInd-r17 true"))]))
    assert "PRE-GAP-NCSG" not in _rules(_tc([_msg("M1", (gap, "gapOffset 0, mgl ms1dot5, mgrp ms40"))]))

    ho = "x.reconfigurationWithSync.rach-LessHO-r18."
    assert "PRE-RACHLESS-NTA" in _rules(_tc([_msg("M1", (ho + "beamIndication-r18.ssb-Index-r18", 0))]))
    assert "PRE-RACHLESS-NTA" not in _rules(_tc([_msg("M1", (ho + "targetNTA-r18", "zero"))]))


def test_meas_id_refs():
    mid = ("measConfig.measIdToAddModList[0]", "measId 1, measObjectId 1, reportConfigId 1")
    rc = ("measConfig.reportConfigToAddModList[0].reportConfigId", 1)
    mo = ("measConfig.measObjectToAddModList[0].measObjectId", 1)
    assert "MSG-MEAS-REF" in _rules(_tc([_msg("M1", rc, mid)]), R.ERROR)
    assert "MSG-MEAS-REF" not in _rules(_tc([_msg("M1", mo, rc, mid)]))
    assert "MSG-MEAS-REF" not in _rules(_tc([_msg("M1", mo, rc), _msg("M2", mid)]))  # 增量配置
    assert "MSG-MEAS-REF" in _rules(_tc([_msg("M1", rc)]), R.ERROR)                  # 只有上报配置，没有 measId


def test_stale_rule_notes_are_cleared():
    tc = _tc(pv=[{"name": "invalid_location", "values": ["纬度 91°", "时间戳过期 1 小时"]}])
    quality.rule_feedback(tc)
    assert any("SWEEP-UNBOUND" in x for x in tc["review_notes"])
    tc["review_notes"].append("专家意见保留")
    tc["parameter_variations"][0]["variants"] = [{"id": "V1", "value": "纬度 91°", "expected": "拒收"}, {"id": "V2", "value": "时间戳过期 1 小时", "expected": "拒收"}]
    quality.rule_feedback(tc)
    assert tc["review_notes"] == ["专家意见保留"]


# ---------- 判定资格 ----------

def test_verdict_modes():
    perf = _tc(technique="performance", pass_fail=["成功率 95%"])
    assert verdict.classify(copy.deepcopy(perf), req_has_metrics=True)["verdict_mode"] == "formal"
    assert verdict.classify(copy.deepcopy(perf), req_has_metrics=False)["verdict_mode"] == "statistics_only"
    assert verdict.classify(_tc(open_points=["目标值未批准，只记录统计，不出 PASS"]))["verdict_mode"] == "statistics_only"
    conflict = _tc([_msg("M1", (f"{PDD}.setup.threshPropDelayDiff-r17", "ms1"), (PDD, "release"))])
    assert verdict.classify(conflict)["verdict_mode"] == "blocked" and conflict["verdict_reasons"]
    assert verdict.classify({**conflict, "status": "pending_clarification"})["verdict_mode"] == "pending_clarification"
    rf = _tc(cells=[{**N256, "ssb_arfcn": 437070}])
    assert verdict.classify(rf)["verdict_mode"] == "formal" and any("回读" in x for x in rf["preflight"])
    assert project("protocol", rf)["preflight"] == rf["preflight"]


def test_candidate_frequency_goes_to_preflight():
    ready = verdict.classify(_tc(cells=[N256]))
    cand = verdict.classify(_tc(cells=[{**N256, "rf_status": "candidate"}]))
    # 所有小区都进入逐小区回读（F06），候选频点在本小区那一行额外标出
    assert ready["preflight"][0].startswith("C1 ") and "候选值" not in ready["preflight"][0] and cand["verdict_mode"] == "formal"
    assert "候选值" in cand["preflight"][0] and any("回读" in x for x in cand["preflight"])


def test_open_non_blocking_clarification_holds_only_dependent_case():
    spec = {"clarifications": {"items": [{"id": "CLR-9", "req_id": "REQ-1", "status": "open", "blocking": False, "question": "间隙最小长度"}]}}
    dep, free = _tc(depends_on_clarifications=["CLR-9"]), _tc()
    quality.finalize_pending([dep, free], spec)
    assert dep["status"] == "pending_clarification" and "CLR-9" in str(dep["blocked_by"]) and not free.get("status")
    spec["clarifications"]["items"][0]["status"] = "resolved_by_owner"
    quality.finalize_pending([dep], spec)
    assert dep.get("status") != "pending_clarification"


def test_quality_gate_reworks_own_conflicts_not_shared_rf():
    conflict = _tc([_msg("M1", (f"{PDD}.setup.threshPropDelayDiff-r17", "ms1"), (PDD, "release"))])
    assert any("MSG-SETUP-RELEASE" in x for x in quality.rule_feedback(conflict))
    rf = _tc(cells=[{**N256, "ssb_arfcn": 437070}])
    assert quality.rule_feedback(rf) == [] and any("RF-SUBCARRIER-ALIGN" in x for x in rf["review_notes"])


# ---------- 导出：消息实例 ----------

def _two_message_tc():
    s = {"actor": "SS", "action": "SEND", "direction": "DL", "message": RRC}
    return _tc([_msg("M1", (f"{PDD}.setup.threshPropDelayDiff-r17", "ms1")), _msg("M2", (PDD, "release"))],
               [{**s, "msg_ref": "M1"}, {"actor": "UE", "action": "SEND", "direction": "UL", "message": "UEAssistanceInformation", "expected": "上报", "verdict": True},
                {**s, "msg_ref": "M2"}])


@pytest.mark.parametrize("drop", [None, "M1", "M2"])
def test_merge_keeps_message_instances(drop):
    """同名消息出现两次：适配结果完整、漏掉第一条、漏掉第二条，三种情况都不能把一条的 IE 并进另一条。"""
    tc = _two_message_tc()
    draft = project("protocol", tc)
    item = copy.deepcopy(draft)
    item["message_configs"] = [m for m in item["message_configs"] if m["msg_id"] != drop]
    exec_cases._merge_with_draft("protocol", item, draft)
    assert crosscheck.unexplained(crosscheck.compare_messages(tc["message_contents"], item["message_configs"])
                                  + crosscheck.compare_steps(tc, item)) == []
    assert {m["msg_id"]: len(m["ies"]) for m in item["message_configs"]} == {"M1": 1, "M2": 1}


def test_merge_fills_missing_ie_and_restores_id():
    tc = _tc([_msg("M1", ("a.b.first-r17", "ms1"), ("a.c.second-r17", "ms1"))],
             [{"actor": "SS", "action": "SEND", "direction": "DL", "message": RRC, "msg_ref": "M1"}, {"action": "CHECK", "expected": "ok", "verdict": True}])
    draft = project("protocol", tc)
    item = copy.deepcopy(draft)
    item["message_configs"][0].update(msg_id="CFG_A", ies=[{"path": "a.b.first-r17", "value": "ms1"}])
    item["signaling_flow"][0]["config_ref"] = "CFG_A"
    exec_cases._merge_with_draft("protocol", item, draft)
    m = item["message_configs"][0]
    assert len(item["message_configs"]) == 1 and m["msg_id"] == "M1" and item["signaling_flow"][0]["config_ref"] == "M1"
    assert [i["path"] for i in m["ies"]] == ["a.b.first-r17", "a.c.second-r17"]


def test_crosscheck_allows_documented_conversions():
    src = [_msg("M1", ("old.path", "-110 dBm"))]
    out = [{"msg_id": "M1", "message": RRC, "ies": [{"path": "new.path", "fixed_from": "old.path", "value": 46, "value_from": "-110 dBm"}]}]
    assert crosscheck.unexplained(crosscheck.compare_messages(src, out)) == []
    out[0]["ies"][0].pop("value_from")
    assert [d["kind"] for d in crosscheck.compare_messages(src, out)][0] == "missing"


def test_exec_gate_isolates_leaked_ie():
    tc = _two_message_tc()
    item = project("protocol", tc)
    item["message_configs"][0]["ies"] = item["message_configs"][0]["ies"] + [{"path": PDD, "value": "release"}]
    exec_cases.apply_rules_and_verdict(item, tc)
    assert item["verdict_mode"] == "blocked" and any("EXPORT-MISPLACED" in x for x in item["open_points"])


# ---------- 澄清落地与覆盖 ----------

SPEC = {"clarifications": {"items": [{
    "id": "CLR-1", "req_id": "REQ-1", "status": "resolved_by_owner", "field": "enhancedMeasurementLEO-r17",
    "resolution": "替换为 enhancedMeasurementNGSO-r17"}]}}


def test_clarification_must_reach_configuration():
    sib1 = "servingCellConfigCommon.enhancedMeasurementNGSO-r17"
    noted = _tc(open_points=["应配置 enhancedMeasurementNGSO-r17"])
    done = _tc([_msg("M1", (sib1, "true"), message="SIB1")])
    old = _tc([_msg("M1", ("servingCellConfigCommon.enhancedMeasurementLEO-r17", "true"), message="SIB1")])
    assert clarify_sync.check(SPEC, [noted])["gaps"][0]["fields"] == ["enhancedMeasurementNGSO-r17"]
    assert clarify_sync.check(SPEC, [done]) == {"stale": {}, "gaps": [], "covered_elsewhere": []}
    other = {**done, "tc_id": "TC-902", "trace": {"req_ids": ["REQ-2"], "source_refs": ["ROW-2"]}}
    moved = clarify_sync.check(SPEC, [noted, other])  # 字段归到别的需求的用例里测：不算缺口，但要写明在哪
    assert not moved["gaps"] and moved["covered_elsewhere"][0]["tc_ids"] == ["TC-902"]
    assert "TC-901" in clarify_sync.check(SPEC, [old])["stale"]

    line = {"line_id": "SRC-1", "req_id": "REQ-1", "text": "配置 enhancedMeasurementLEO-r17", "values": ["enhancedMeasurementLEO-r17"]}
    for tc, status in ((noted, "not_found"), (done, "superseded")):
        item = project("protocol", tc)
        item["signaling_flow"] = [{"note": "enhancedMeasurementLEO-r17"}]  # 只在说明里出现旧名字
        cov = exec_cases.source_lines_coverage([dict(line)], [item], "protocol")
        assert cov[0]["status"] == "not_found"
        bundles = {"protocol": {"items": [item], "source_requirement": {"config_lines": cov}}}
        exec_cases.apply_replacements(bundles, SPEC)
        assert cov[0]["status"] == status and cov[0]["replaced_by"]["clarifications"] == ["CLR-1"]


# ---------- 来源标识 ----------

def test_origin_survives_duplicate_ids_blank_rows_and_reorder():
    head, a, b = "SR,AR,描述\n", "11,500,Msg4 重复\n", "22,500,TN 回落\n"
    one = parse_requirement_sheet("a.csv", (head + a + ",,\n" + b).encode("utf-8"))["meta"]
    two = parse_requirement_sheet("a.csv", (head + b + a).encode("utf-8"))["meta"]
    pick = lambda metas: {(m["origin"]["parent_id"], m["origin"]["id"]): m["origin"]["row"] for m in metas}  # noqa: E731
    assert pick(one) == {("11", "500"): 2, ("22", "500"): 4} and pick(two) == {("22", "500"): 2, ("11", "500"): 3}
    assert len({m["req_id"] for m in one}) == 2 and all(len(m["origin"]["sha256"]) == 64 for m in one)


# ---------- 只重生成受影响的测试点 ----------

class RewriteLLM:
    enabled = True

    def __init__(self):
        self.rows = []

    def chat(self, messages, temperature=0.2, max_tokens=None, json_mode=False):
        user = messages[1]["content"]
        if "同行评审" in messages[0]["content"]:
            return LLMResponse(json.dumps({"reviews": []}), "stop", {})
        rows = json.loads(user.split("integrated_matrix: ", 1)[1].split("\nobjectives: ", 1)[0])
        self.rows += [r["row_id"] for r in rows]
        out = []
        for r in rows:
            tc = _tc(cells=[N256], steps=[{"actor": "SS", "action": "SEND", "message": "Paging", "direction": "DL"},
                                          {"actor": "UE", "action": "SEND", "direction": "UL", "message": "RRCSetupRequest", "expected": "UE 响应", "verdict": True}])
            tc.update(title=f"重写 {r['row_id']}", trace={"req_ids": [r["req_id"]], "source_refs": [r["row_id"]]})
            out.append(tc)
        return LLMResponse(json.dumps({"testcases": out}, ensure_ascii=False), "stop", {})


def test_partial_regeneration_keeps_other_cases(monkeypatch):
    llm = RewriteLLM()
    monkeypatch.setattr(main, "LLMClient", lambda *a, **k: llm)
    rows = [{"row_id": f"ROW-{n}", "req_id": f"REQ-{n}", "objective_id": "TO-1", "technique": "normal", "scenario": "s",
             "test_purpose": {"with": "a", "when": "b", "then": "c"}, "pass_criteria": ["UE 响应"], "test_environment": {"primary": "PROTOCOL_ANALYZER"}}
            for n in (1, 2, 3)]
    prev = []
    for n in (1, 2, 3):
        tc = _tc(cells=[N256])
        tc.update(tc_id=f"TC-{n * 10:03d}", title=f"原 {n}", trace={"req_ids": [f"REQ-{n}"], "source_refs": [f"ROW-{n}"]})
        prev.append(tc)
    payload = main.StageGenerateRequest(
        requirement_input=["x"], requirement_spec={"final_requirements": [{"req_id": f"REQ-{n}", "title": "t"} for n in (1, 2, 3)]},
        test_design_spec={"integrated_matrix": rows, "objectives": []}, test_case_spec={"testcases": prev}, only_req_ids=["REQ-2"])
    res = asyncio.run(main._stage_testcases(payload, EventLog()))
    got = {tc["tc_id"]: tc["title"] for tc in res["test_case_spec"]["testcases"]}
    assert got == {"TC-010": "原 1", "TC-020": "重写 ROW-2", "TC-030": "原 3"}
    assert set(llm.rows) == {"ROW-2"}
    with pytest.raises(main.HTTPException):
        main._partial_scope(payload.model_copy(update={"only_req_ids": ["REQ-9"]}))
