"""逐轮执行计划（core/run_plan.py）、语义校验（core/semantic_check.py）与规则库（core/rulebook.py）的回归测试。

fixtures/v11 是 V11 人工评审稿的子集（含任务书列出问题的用例）和交接包里的外部回归检查程序 check_testflow.py。
检查程序只在测试里作为外部验收口径使用；生产代码不按用例编号做任何判断，下面的变形测试（改编号、改小区名、
调换变体顺序）用来证明这一点。
"""
import copy
import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import exec_cases  # noqa: E402
from core import review_import, rulebook, run_plan, semantic_check  # noqa: E402

FIX = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "v11")
CHECKER = os.path.join(FIX, "check_testflow.py")
FILES = (("amarisoft_cases.json", "cases"), ("protocol_test_requirements.json", "items"))


def _load():
    out = {}
    for f, k in FILES:
        with open(os.path.join(FIX, f), encoding="utf-8") as fh:
            d = json.load(fh)
        for c in d[k]:
            out[c["source_tc_id"]] = c
    return out


V11 = _load()


def _strip(item):
    e = copy.deepcopy(item)
    for k in ("script_plan", "criterion_policy", "plan_check", "plan_notes"):
        e.pop(k, None)
    return e


def _regen(item, mutate=None):
    e = _strip(item)
    if mutate:
        mutate(e)
    exec_cases.attach_plan(e, {})
    return e


def _codes(findings, severity=None):
    return {f["code"] for f in findings if severity is None or f["severity"] == severity}


def _run(item, **values):
    for r in item["script_plan"]["runs"]:
        if all(r["values"].get(k) == v for k, v in values.items()):
            return r
    raise AssertionError(f"no run with {values}")


def _acts(run, step):
    return [a for a in run["resolved_sequence"] if a["step"] == step]


def _write_bundle(dst, items_by_file):
    os.makedirs(dst, exist_ok=True)
    for f, k in FILES:
        with open(os.path.join(FIX, f), encoding="utf-8") as fh:
            d = json.load(fh)
        d[k] = items_by_file[f]
        d["content_sha256"] = run_plan.content_digest(d[k])
        with open(os.path.join(dst, f), "w", encoding="utf-8") as fh:
            json.dump(d, fh, ensure_ascii=False)


def _checker(path):
    r = subprocess.run([sys.executable, "-I", CHECKER, str(path)], capture_output=True, text=True)
    return r.returncode, json.loads(r.stdout)


# ---------------------------------------------------------------- 复现：V11 原稿

def test_external_checker_reproduces_v11_findings():
    code, res = _checker(FIX)
    assert code == 0 or res["counts"].get("ERROR")
    got = sorted((f["code"], f["target"]) for f in res["findings"] if f["code"] != "SCOPE")
    assert res["counts"]["ERROR"] == 12
    assert {c for c, _ in got} == {"B01", "B02", "B03", "B04", "B05", "W01", "W02"}


@pytest.mark.parametrize("tc,code", [
    ("TC-111", "SEM-BIND-001"),   # 选 NTN 优先，命令仍是仅 NTN（B01）
    ("TC-121", "SEM-NEG-001"),    # 无卡轮仍无条件观察正向接入（B02）
    ("TC-121", "SEM-CRIT-001"),   # 判据未按驻留类型收敛（B03）
    ("TC-126", "SEM-ORD-001"),    # 先恢复再寻呼（B04）
    ("TC-087", "SEM-EXCL-001"),   # fill 与 hold 同时保留（B05）
    ("TC-126", "SEM-SAMP-001"),   # ± 边界没拆样本（W01）
    ("TC-173", "RRC-SIOD-001"),   # 按需 SI 依赖文字（W02）
])
def test_semantic_check_flags_v11_original(tc, code):
    assert code in _codes(semantic_check.check_item(V11[tc]))


# ---------------------------------------------------------------- 正向：优化后的工具从同一模板重新实例化

@pytest.fixture(scope="module")
def regenerated(tmp_path_factory):
    out = {f: [] for f, _ in FILES}
    items = {}
    for f, k in FILES:
        with open(os.path.join(FIX, f), encoding="utf-8") as fh:
            for c in json.load(fh)[k]:
                e = _regen(c)
                out[f].append(e)
                items[e["source_tc_id"]] = e
    dst = tmp_path_factory.mktemp("v12")
    _write_bundle(str(dst), out)
    return dst, items


def test_external_checker_passes_after_regeneration(regenerated):
    dst, _ = regenerated
    code, res = _checker(dst)
    assert code == 0
    assert res["counts"].get("ERROR", 0) == 0
    assert [f["code"] for f in res["findings"]] == ["SCOPE"]  # 子集样本只剩范围提示


def test_regenerated_items_have_no_semantic_errors(regenerated):
    _, items = regenerated
    for tc, it in items.items():
        assert not _codes(semantic_check.check_item(it), "ERROR"), tc


def test_runs_keep_v11_identity(regenerated):
    _, items = regenerated
    for tc, it in items.items():
        old = {r["run_id"]: run_plan.run_key({k: str(v) for k, v in r["select"].items()}) for r in V11[tc]["script_plan"]["runs"]}
        new = {r["run_id"]: r["run_key"] for r in it["script_plan"]["runs"]}
        assert old == new, tc


def test_pending_case_has_zero_runs(regenerated):
    _, items = regenerated
    it = items["TC-219"]
    assert it["script_plan"]["enabled"] is False and it["script_plan"]["runs"] == [] and it["procedure"] == []


def test_branch_value_reaches_command(regenerated):
    _, items = regenerated
    r = _run(items["TC-111"], 搜网策略="NTN 优先")
    assert "仅 NTN" not in json.dumps(_acts(r, 2), ensure_ascii=False)


def test_exclusive_params_reduced_to_selected(regenerated):
    _, items = regenerated
    for r in items["TC-087"]["script_plan"]["runs"]:
        for a in _acts(r, 5):
            assert not ({"fill", "hold"} <= set(a["params"]))


def test_criteria_follow_selected_branch(regenerated):
    _, items = regenerated
    ids = {r["values"]["驻留类型"]: r["criterion_ids"] for r in items["TC-121"]["script_plan"]["runs"]}
    assert ids == {"正常驻留": [1], "无卡受限服务": [2], "被拒后受限服务": [3]}


def test_cleanup_after_persistence_evidence(regenerated):
    _, items = regenerated
    for r in items["TC-126"]["script_plan"]["runs"]:
        pos = [a["step"] for a in r["resolved_sequence"]]
        if 3 in pos and 5 in pos and r["criterion_ids"] == [2, 3]:
            assert pos.index(3) < pos.index(5)


def test_signed_boundary_split_into_samples(regenerated):
    _, items = regenerated
    for r in items["TC-126"]["script_plan"]["runs"]:
        if "±" in json.dumps(r["values"], ensure_ascii=False):
            assert len(r["samples"]) == 2 and "samples" in r["requires"]


def test_on_demand_si_is_event_handler(regenerated):
    _, items = regenerated
    r = _run(items["TC-173"], **{"SIB25 获取方式": "按需"}) if any(
        "按需" in str(x["values"]) for x in items["TC-173"]["script_plan"]["runs"]) else None
    assert r is not None
    assert r["event_handlers"] and r["resolved_sequence"][0]["action"] in ("ARM_EVENT_HANDLER",) or any(
        a["action"] == "ARM_EVENT_HANDLER" for a in r["resolved_sequence"])
    arm = next(a["seq"] for a in r["resolved_sequence"] if a["action"] == "ARM_EVENT_HANDLER")
    first_power = next((a["seq"] for a in r["resolved_sequence"] if a["action"].startswith(("POWER_ON", "CELL_POWER_ON", "START_CELL"))), 10 ** 6)
    assert arm < first_power


def test_repeat_expanded_and_relative_cell_resolved(regenerated):
    _, items = regenerated
    for r in items["TC-155"]["script_plan"]["runs"]:
        done = _acts(r, 6)
        assert len(done) == 20
        assert not any(a["action"] == "REPEAT" for a in r["resolved_sequence"])
        assert {a["params"]["cell"] for a in done} == {"Cell1", "Cell2"}


def test_negative_branch_waits_instead_of_confirming(regenerated):
    _, items = regenerated
    r = _run(items["TC-033"], ap_decision="30s 不应答")
    a3 = _acts(r, 3)
    assert r["mode"] == "statistics_only" and len(a3) == 1 and a3[0]["action"] == "WAIT" and "cmd" not in a3[0]["params"]


def test_cho_execution_condition_follows_named_event(regenerated):
    _, items = regenerated
    for r in items["TC-216"]["script_plan"]["runs"]:
        d1 = "D1" in str(r["values"])
        assert r["bindings"]["M1.condExecutionCond-r16"] == [1, 3 if d1 else 2]


def test_completion_trigger_written_on_accept(regenerated):
    _, items = regenerated
    for r in items["TC-183"]["script_plan"]["runs"]:
        seq = r["resolved_sequence"]
        for i, a in enumerate(seq):
            if a["params"].get("message") == "TrackingAreaUpdateComplete" and a.get("operation") == "observe":
                acc = next(x for x in reversed(seq[:i]) if x["params"].get("message") == "TrackingAreaUpdateAccept")
                assert "GUTI" in acc["params"]
        assert not any(str(v).startswith("当本轮需 Complete") for a in seq for v in a["params"].values())


def test_every_cell_has_preflight_line(regenerated):
    _, items = regenerated
    for it in items.values():
        if not it["script_plan"]["enabled"]:
            continue
        for c in run_plan.cells_of(it["cell_config"]):
            assert any(t.startswith(c["cell_id"] + " ") for t in it["preflight"])


def test_unique_instance_ids(regenerated):
    _, items = regenerated
    for it in items.values():
        for r in it["script_plan"]["runs"]:
            ids = [a["instance_id"] for a in r["resolved_sequence"]]
            assert len(ids) == len(set(ids)) and all(i.startswith(r["run_id"] + "-A") for i in ids)


# ---------------------------------------------------------------- 变形：不靠编号、名字或顺序

def _renumber(e):
    e["source_tc_id"] = "TC-901"
    e["case_id"] = "AMS-901"


def test_renumbered_case_still_fixed():
    e = _regen(V11["TC-111"], _renumber)
    r = _run(e, 搜网策略="NTN 优先")
    assert "仅 NTN" not in json.dumps(_acts(r, 2), ensure_ascii=False)
    bad = copy.deepcopy(V11["TC-111"])
    bad["source_tc_id"] = "TC-901"
    assert "SEM-BIND-001" in _codes(semantic_check.check_item(bad))


def test_renumbered_exclusive_case_still_fixed():
    e = _regen(V11["TC-087"], lambda x: x.update(source_tc_id="TC-902", case_id="PRT-902"))
    assert not _codes(semantic_check.check_item(e), "ERROR")
    for r in e["script_plan"]["runs"]:
        for a in _acts(r, 5):
            assert not ({"fill", "hold"} <= set(a["params"]))


def test_renamed_cells_follow_through():
    def rename(e):
        s = json.dumps(e, ensure_ascii=False).replace("Cell2", "Cell7").replace("Cell1", "Cell6")
        e.clear()
        e.update(json.loads(s))
    e = _regen(V11["TC-155"], rename)
    for r in e["script_plan"]["runs"]:
        assert {a["params"]["cell"] for a in _acts(r, 6)} == {"Cell6", "Cell7"}
    assert not _codes(semantic_check.check_item(e), "ERROR")


def test_variant_order_does_not_change_run_content():
    base = _regen(V11["TC-121"])

    def swap(e):
        for ax in e.get("key_parameters") or []:
            if ax.get("variants"):
                ax["variants"].reverse()
    e = _regen(V11["TC-121"], swap)
    by_key = lambda it: {r["run_key"]: (r["steps"], r["criterion_ids"]) for r in it["script_plan"]["runs"]}  # noqa: E731
    assert by_key(base) == by_key(e)


def test_export_is_deterministic():
    a = _regen(V11["TC-216"])
    b = _regen(V11["TC-216"])
    assert run_plan.content_digest([a]) == run_plan.content_digest([b])


# ---------------------------------------------------------------- 反向：最终序列被改坏时必须报出

@pytest.fixture()
def good():
    return _regen(V11["TC-183"])


def _mut(item, fn):
    it = copy.deepcopy(item)
    fn(it["script_plan"]["runs"][0])
    return _codes(semantic_check.check_item(it))


def test_detects_repeat_left_in_sequence(good):
    def f(r):
        r["resolved_sequence"].append({"seq": len(r["resolved_sequence"]) + 1, "step": "x", "actor": "SS", "action": "REPEAT",
                                       "params": {"count": 2}, "instance_id": r["run_id"] + "-A999"})
    assert "SEM-LOOP-001" in _mut(good, f)


def test_detects_unknown_cell_and_relative_cell(good):
    def f(r):
        r["resolved_sequence"][-2]["params"]["cell"] = "Cell99"
    assert "SEM-REF-001" in _mut(good, f)

    def g(r):
        r["resolved_sequence"][-2]["params"]["cell"] = "目标小区"
    assert "SEM-REF-002" in _mut(good, g)


def test_detects_bad_msg_ref_and_unobserved_uplink(good):
    def f(r):
        r["resolved_sequence"][0]["msg_ref"] = "M404"
    assert "SEM-REF-001" in _mut(good, f)

    def g(r):
        ul = next(a for a in r["resolved_sequence"] if a["actor"] == "UE" and a["action"] == "SEND")
        ul.pop("operation")
    assert "SEM-UL-001" in _mut(good, g)


def test_detects_exclusive_params(good):
    def f(r):
        r["resolved_sequence"][0]["params"].update(fill=True, hold=True)
    assert "SEM-EXCL-001" in _mut(good, f)


def test_detects_broken_sequence(good):
    def f(r):
        r["resolved_sequence"].pop(1)
    assert "SEM-SEQ-001" in _mut(good, f)


def test_detects_completion_without_trigger(good):
    it = copy.deepcopy(good)
    r = next(x for x in it["script_plan"]["runs"]
             if any(a["params"].get("message") == "RegistrationAccept" for a in x["resolved_sequence"]))

    def f(_):
        seq = r["resolved_sequence"]
        i = next(i for i, a in enumerate(seq) if a["params"].get("message") == "RegistrationAccept")
        seq[i]["params"].pop("5G-GUTI", None)
        seq[i + 1:i + 1] = [{"step": "after-x", "actor": "UE", "action": "SEND", "operation": "observe",
                             "params": {"message": "RegistrationComplete", "direction": "UL"}}]
        for n, a in enumerate(seq, start=1):
            a["seq"] = n
            a["instance_id"] = f"{r['run_id']}-A{n:03d}"
    f(None)
    assert "NAS-COMPLETE-001" in _codes(semantic_check.check_item(it))


def test_detects_out_of_scope_band(good):
    it = copy.deepcopy(good)
    assert not _codes(semantic_check.check_item(it)) & {"NTN-BAND-001"}
    for c in run_plan.cells_of(it["cell_config"]):
        if "NTN" in str(c.get("rat", "")).upper():
            c["band"] = "n78"
    assert "NTN-BAND-001" in _codes(semantic_check.check_item(it))


def test_detects_wrong_nas_cause_domain(good):
    it = copy.deepcopy(good)
    it["message_configs"] = list(it.get("message_configs") or []) + [
        {"msg_id": "MX", "message": "RegistrationReject", "ies": [{"path": "5GMM cause", "value": "#17"}]}]
    assert "NAS-CAUSE-001" in _codes(semantic_check.check_item(it))
    it["message_configs"][-1]["ies"][0]["value"] = "#11"
    assert "NAS-CAUSE-001" not in _codes(semantic_check.check_item(it))


# ---------------------------------------------------------------- 未确认的假设不能当已确认

def test_assumed_expectation_is_statistics_only():
    def f(e):
        ax = next(a for a in e["key_parameters"] if a.get("variants"))
        ax["variants"][0]["expected"] = "按需求假设：默认行为按产品策略执行"
    e = _regen(V11["TC-121"], f)
    first = e["key_parameters"][0]["variants"][0]["id"]
    r = next(x for x in e["script_plan"]["runs"] if first in x["select"].values())
    assert r["mode"] == "statistics_only"
    assert any("假设" in x for x in r.get("repairs") or [])


def test_unmapped_product_command_is_guarded(regenerated):
    _, items = regenerated
    r = _run(items["TC-111"], 搜网策略="NTN 优先")
    assert any(g.startswith("以下参数须映射并回读") for g in r["guards"])
    assert all(c in ("product_command", "runtime_variable", "external_fixture", "manual_operation")
               for c in r.get("substitution_classes", {}).values())


def test_external_fixture_requires_readback(regenerated):
    _, items = regenerated
    traces = [t for r in items["TC-121"]["script_plan"]["runs"] for t in r["binding_trace"]]
    assert any(t.get("status") == "external_required" and "回读" in t["verify"] for t in traces)


# ---------------------------------------------------------------- 规则库

def test_rule_packs_follow_rat_and_release():
    ntn = {p["pack"] for p in rulebook.packs_for("NR_NTN", "R17")}
    lte = {p["pack"] for p in rulebook.packs_for("LTE", "R15")}
    assert {"generic", "nr_ntn"} <= ntn
    assert "nr_ntn" not in lte and "generic" in lte
    assert "nr_ntn" not in {p["pack"] for p in rulebook.packs_for("NR_NTN", "R16")}


def test_every_protocol_rule_cites_spec():
    for p in rulebook.all_packs():
        for r in p.get("rules") or []:
            assert r.get("id") and r.get("severity") in ("ERROR", "REVIEW")
            if p["pack"] != "generic" and r.get("type") != "delegate":
                assert r.get("spec"), r["id"]
            if r.get("type") not in (None, "builtin", "delegate"):
                assert r["type"] in semantic_check.RULE_TYPES, r["id"]


def test_new_pack_is_loaded_without_code_change(tmp_path):
    (tmp_path / "x.json").write_text(json.dumps({"pack": "lte_x", "applies_to": {"rat": ["LTE"]}, "vocab": {"cleanup_words": ["复原"]},
                                                 "rules": []}), encoding="utf-8")
    packs = list(rulebook._load_all(str(tmp_path)))
    assert packs[0]["pack"] == "lte_x" and "复原" in rulebook.vocab(packs)["cleanup_words"]


def test_amarisoft_channel_table():
    assert rulebook.step_via("amarisoft", {"actor": "UE", "action": "SEND", "params": {"message": "RegistrationRequest"}}).startswith("观察 gnb.log")
    assert rulebook.step_via("amarisoft", {"actor": "SS", "action": "SEND", "params": {"message": "SIB19"}}) == "gnb 小区配置（系统消息）"
    assert rulebook.step_via("amarisoft", {"actor": "TESTER", "action": "AT_CFUN", "params": {}}).startswith("终端侧操作")
    assert rulebook.step_via("protocol", {"actor": "UE", "action": "SEND"}) == ""


# ---------------------------------------------------------------- 评审稿导入：只留工具推不出来的决定

def test_review_import_round_trip():
    reviewed = copy.deepcopy(V11["TC-216"])
    auto = _regen(V11["TC-216"])
    directives, combos, stats = review_import.plan_directives(reviewed, auto, "V11")
    assert stats["runs"] == len(reviewed["script_plan"]["runs"])
    assert combos is None
    tc = {"plan_directives": directives}
    e = _strip(V11["TC-216"])
    exec_cases.attach_plan(e, tc)
    for r_old, r_new in zip(reviewed["script_plan"]["runs"], e["script_plan"]["runs"]):
        assert r_old["steps"] == r_new["steps"]
        assert r_old["bindings"].get("M1.condExecutionCond-r16") == r_new["bindings"].get("M1.condExecutionCond-r16")


# ---------------------------------------------------------------- 逐项差异

def test_plan_diff_reports_fixed_findings(regenerated):
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts"))
    import plan_diff
    dst, _ = regenerated
    res = plan_diff.diff(FIX, str(dst), CHECKER)
    for route in res["summary"]["routes"].values():
        assert route["old_runs"] == route["new_runs"]
        assert set(route["run_status"]) <= {"same", "changed"}
    fixed = {v["code"] for v in res["findings"] if v["status"] == "fixed"}
    assert {"B01", "B02", "B03", "B04", "B05", "W01", "W02"} <= fixed
    assert not [v for v in res["findings"] if v["status"] == "new" and v["severity"] == "ERROR"]


def test_branch_keyed_values_picked_per_run():
    assert run_plan.branch_pick("V1：Cell1；V2：Cell11", {"V2"}) == "Cell11"
    assert run_plan.branch_pick("V1：Cell1；V2：Cell11", {"V3"}) is None
    assert run_plan.branch_pick("Cell1", {"V1"}) is None
    seq = [{"seq": 1, "step": 1, "actor": "SS", "action": "SEND", "params": {"message": "RRCReconfiguration"}},
           {"seq": 2, "step": 2, "actor": "UE", "action": "SEND", "operation": "observe",
            "params": {"message": "RRCReconfigurationComplete", "cell": "V1：Cell1；V2：Cell11"}}]
    run_plan._pick_branch_values(seq, {"V2"})
    assert seq[1]["params"]["cell"] == "Cell11"


def test_detects_unpicked_branch_value(good):
    def f(r):
        r["resolved_sequence"][0]["params"]["cell"] = "V1：Cell1；V2：Cell11"
    assert "SEM-BIND-003" in _mut(good, f)


def test_time_expression_is_not_a_conditional_event():
    def f(e):
        for ax in e.get("parameter_variations") or []:
            if ax.get("variants"):
                ax["name"] = "Cell2 抬高时刻"
                for i, v in enumerate(ax["variants"]):
                    v["value"] = f"T1 + {5 + 10 * i}s"
                    v["preconditions"] = ""
                    v["expected"] = ""
    e = _regen(V11["TC-216"], f)
    for r in e["script_plan"]["runs"]:
        assert "M1.omit_measIds" not in r["bindings"]


# ---------------------------------------------------------------- 范围决定

def test_scope_decision_keeps_trace_and_zero_schedules():
    from core import scope_decision, verdict
    rec = {"requirement_spec": {"clarifications": {"items": [
        {"id": "CLR-9", "req_id": "AR-1", "question": "?", "blocking": False, "status": "open"}], "pending_req_ids": []},
        "final_requirements": [{"req_id": "AR-1", "title": "x"}]},
        "test_case_spec": {"testcases": [
            {"tc_id": "TC-1", "trace": {"req_ids": ["AR-1"]}, "status": "pending_clarification", "blocked_by": ["CLR-9 ?"],
             "open_points": ["待确认"], "depends_on_clarifications": ["CLR-9"]},
            {"tc_id": "TC-2", "trace": {"req_ids": ["AR-1"]}}]}}
    res = scope_decision.apply_scope_decision(rec, tc_ids=["TC-1"], clarifications=["CLR-9"], reason="内部实现，不在协议测试范围",
                                              decided_by="产品", date="2026-12-26")
    assert res == {"tcs": ["TC-1"], "reqs": ["AR-1"], "clarifications": ["CLR-9"]}
    tc1, tc2 = rec["test_case_spec"]["testcases"]
    assert tc1["scope"]["status"] == "out_of_scope" and "status" not in tc1 and tc1["trace"]["req_ids"] == ["AR-1"]
    assert tc1["scope"]["superseded_open_points"] == ["待确认"]
    assert "scope" not in tc2  # 同一需求下的其他用例不受影响
    assert rec["requirement_spec"]["clarifications"]["items"][0]["status"] == "answered"
    assert "test_scope" not in rec["requirement_spec"]["final_requirements"][0]
    assert rec["requirement_spec"]["final_requirements"][0]["test_scope_exclusions"][0]["tcs"] == ["TC-1"]
    assert verdict.classify(tc1)["verdict_mode"] == "out_of_scope"


def test_out_of_scope_item_is_zero_scheduled():
    def f(e):
        e["scope"] = {"status": "out_of_scope", "reason": "不在范围"}
        e["verdict_mode"] = "out_of_scope"
    e = _regen(V11["TC-216"], f)
    assert e["script_plan"]["enabled"] is False and e["script_plan"]["runs"] == [] and e["procedure"] == []
    assert e["withheld_procedure"]
    assert {c["mode"] for c in e["criterion_policy"]} == {"out_of_scope"}
    assert not _codes(semantic_check.check_item(e), "ERROR")
