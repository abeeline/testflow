"""把人工评审过的导出稿（如 V11 两路线 JSON）吸收回设计记录，作为下一次生成的输入。

人工评审在导出稿上做的改动分两类，处理方式不同：
- 用例级内容（步骤、判据、小区、核心网、扫描轴、引用、开放点……）：反投影回 TCD 字段，只记录与当前工具输出不同的部分；
  工具自己会生成的派生内容（射频派生量、规则标注、导出闸门整理、设计规则开放点）先剔除，不当作人工改动。
- 逐轮决定（步骤取舍、覆盖、判据归属、绑定、附加信令、组合约束）：与当前工具自动实例化的结果逐项比较，
  只把工具推不出来的部分写进 TCD 的 plan_directives / plan_combinations。

导入后由工具重新生成全部产物：resolved_sequence、占位符清单、guards、样本、事件、循环都重新派生，
通用修复（选值绑定、互斥参数、判据分支、取证先于清理）对导入的指令同样生效，所以评审稿里的同类错误不会被带进新版本。
这里不按用例编号做任何特判。
"""
import copy
import json
from typing import Any, Dict, List, Optional, Tuple

from core import run_plan, tcd, verdict

DERIVED_CELL_KEYS = {"gscn", "ssref_mhz", "ul_earfcn", "dl_mhz", "ul_mhz", "orbit_profile", "channel_profile", "notes"}
RULE_PARAM_PREFIX = ("当本轮需 Complete", "本轮期望 Complete")
AUTO_GUARD_PREFIX = ("以下参数须映射并回读", "本轮仅采集")
IGNORE_CORE_KEYS = {"registration_accept_when_complete_required"}
TCD_STEP_KEYS = ("step", "actor", "action", "direction", "layer", "message", "msg_ref", "params", "expected", "verdict", "timing")


def _clean_params(params: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in (params or {}).items() if not str(v).startswith(RULE_PARAM_PREFIX)}


def _norm_cells(cc: Any) -> List[Dict[str, Any]]:
    return [{k: v for k, v in c.items() if k not in DERIVED_CELL_KEYS} for c in run_plan.cells_of(cc)]


def _norm_proc(p: List[Dict[str, Any]], drop_verdict: bool) -> List[Dict[str, Any]]:
    out = []
    for s in p or []:
        s = {k: v for k, v in s.items() if k not in ("via", "evidence")}
        s["params"] = _clean_params(s.get("params") or {})
        if drop_verdict:
            s["verdict"] = False
        out.append(s)
    return out


def _norm_ops(ops: Any) -> List[str]:
    return [str(o) for o in ops or [] if not str(o).startswith(("设计规则：", "待澄清："))]


def _strip_variants(axes: Any) -> List[Dict[str, Any]]:
    out = []
    for a in axes or []:
        a = {k: v for k, v in a.items() if k != "layer"}
        out.append(a)
    return out


def reverse_step(s: Dict[str, Any], old: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """导出步骤 → TCD 步骤（params 里的 message / direction 拆回独立字段）。"""
    params = _clean_params(dict(s.get("params") or {}))
    message = params.pop("message", "") or ""
    direction = params.pop("direction", "") or ""
    layer = (old or {}).get("layer") if (old or {}).get("message") == message else ""
    return {"step": s.get("step"), "actor": s.get("actor", ""), "action": s.get("action", ""), "direction": direction,
            "layer": layer or (tcd.message_layer(message) if message else ""), "message": message, "msg_ref": s.get("msg_ref", ""),
            "params": params, "expected": s.get("expected", ""), "verdict": bool(s.get("verdict")), "timing": s.get("timing", "")}


def tcd_deltas(tc: Dict[str, Any], reviewed: Dict[str, Any], projected: Dict[str, Any]) -> Dict[str, Any]:
    """评审稿相对当前工具输出的用例级改动，映射到 TCD 字段。返回 {TCD 字段: 新值}。"""
    out: Dict[str, Any] = {}
    stats = reviewed.get("verdict_mode") != "formal"
    rp = reviewed.get("procedure") or reviewed.get("withheld_procedure") or []
    pp = projected.get("procedure") or projected.get("withheld_procedure") or []
    if rp and _norm_proc(rp, stats) != _norm_proc(pp, stats):
        old = {p.get("step"): p for p in tc.get("procedure") or []}
        new = [reverse_step(s, old.get(s.get("step"))) for s in rp]
        if stats:  # 非正式稿的判定标记已被导出抹掉，沿用设计里的取证位置
            for s in new:
                s["verdict"] = bool((old.get(s["step"]) or {}).get("verdict"))
        out["procedure"] = new
    if list(reviewed.get("pass_criteria") or []) != list(projected.get("pass_criteria") or []):
        out["pass_fail"] = list(reviewed.get("pass_criteria") or [])
    if _norm_cells(reviewed.get("cell_config")) != _norm_cells(projected.get("cell_config")):
        cfg = copy.deepcopy(tc.get("configuration") or {})
        cfg["cells"] = _norm_cells(reviewed.get("cell_config"))
        out["configuration"] = cfg
    rc = {k: v for k, v in (reviewed.get("core_config") or {}).items() if k not in IGNORE_CORE_KEYS}
    pc = {k: v for k, v in (projected.get("core_config") or {}).items() if k not in IGNORE_CORE_KEYS}
    if rc != pc:
        cfg = copy.deepcopy(out.get("configuration") or tc.get("configuration") or {})
        cfg["core"] = rc
        out["configuration"] = cfg
    axes_key = "key_parameters" if "key_parameters" in reviewed else "parameter_variations"
    ra = [a for a in reviewed.get(axes_key) or [] if a.get("layer") != "UE" or a.get("variants")]
    pa = [a for a in projected.get(axes_key) or [] if a.get("layer") != "UE" or a.get("variants")]
    if _strip_variants(ra) != _strip_variants(pa):
        out["parameter_variations"] = [{k: v for k, v in a.items() if k != "layer"} | ({"layer": a["layer"]} if a.get("layer") else {})
                                       for a in ra]
    for rk, tk in (("references", "references"), ("test_purpose", "test_purpose"), ("title", "title")):
        if reviewed.get(rk) != projected.get(rk) and reviewed.get(rk) is not None:
            out[tk] = copy.deepcopy(reviewed.get(rk))
    if _norm_ops(reviewed.get("open_points")) != _norm_ops(projected.get("open_points")):
        out["open_points"] = _norm_ops(reviewed.get("open_points"))
    pre_key = "ue_preconditions" if "ue_preconditions" in reviewed else "preconditions"
    if reviewed.get(pre_key) != projected.get(pre_key):
        ic = copy.deepcopy(tc.get("initial_conditions") or {})
        preamble = list(ic.get("preamble") or [])
        ic["ue"] = [x for x in reviewed.get(pre_key) or [] if x not in preamble]
        ic["preamble"] = [x for x in preamble if x in (reviewed.get(pre_key) or [])]
        out["initial_conditions"] = ic
    return out


def plan_directives(reviewed: Dict[str, Any], auto: Dict[str, Any], label: str) -> Tuple[List[Dict[str, Any]], Optional[List[Dict[str, str]]], Dict[str, int]]:
    """逐轮比较评审稿与工具自动实例化结果，只保留工具推不出来的决定。"""
    stats = {"runs": 0, "auto_reproduced": 0}
    rruns = (reviewed.get("script_plan") or {}).get("runs") or []
    aruns = {r["run_key"]: r for r in (auto.get("script_plan") or {}).get("runs") or []}
    out = []
    for r in rruns:
        stats["runs"] += 1
        key = run_plan.run_key({k: str(v) for k, v in (r.get("select") or {}).items()})
        a = aruns.get(key) or {}
        d: Dict[str, Any] = {}
        a_steps = list(a.get("steps") or [])
        if a.get("samples"):
            a_steps = a_steps[:len(a_steps) // max(1, len(a["samples"]))]
        if [s for s in r.get("steps") or []] != a_steps:
            d["steps"] = list(r.get("steps") or [])
        if (r.get("step_overrides") or {}) and r.get("step_overrides") != a.get("step_overrides"):
            d["step_overrides"] = copy.deepcopy(r["step_overrides"])
        if list(r.get("criterion_ids") or []) != list(a.get("criterion_ids") or []):
            d["criterion_ids"] = list(r.get("criterion_ids") or [])
        rb = {k: v for k, v in (r.get("bindings") or {}).items() if k != "selected_values"}
        ab = {k: v for k, v in (a.get("bindings") or {}).items() if k != "selected_values"}
        extra_b = {k: v for k, v in rb.items() if ab.get(k) != v}
        if extra_b:
            d["bindings"] = extra_b
            if set(ab) - set(rb):
                # 评审稿给了完整绑定，自动推断多出的键可能与之重复或冲突：以评审稿为准整体替换
                d["bindings"] = rb
                d["bindings_replace"] = True
        if r.get("additional_signaling") and r.get("additional_signaling") != a.get("additional_signaling"):
            d["additional_signaling"] = copy.deepcopy(r["additional_signaling"])
        extra_setup = [x for x in r.get("setup") or [] if x not in (a.get("setup") or [])]
        if extra_setup:
            d["setup_extra"] = extra_setup
        extra_g = [g for g in r.get("guards") or [] if not str(g).startswith(AUTO_GUARD_PREFIX) and g not in (a.get("guards") or [])]
        if extra_g:
            d["guards"] = extra_g
        if r.get("mode") and r.get("mode") != a.get("mode"):
            d["mode"] = r["mode"]
        if r.get("criteria_text"):
            d["criteria_text"] = copy.deepcopy(r["criteria_text"])
        if d:
            d = {"select": dict(r.get("select") or {}), **d, "provenance": f"{label} 人工评审（{r.get('run_id')}）"}
            out.append(d)
        else:
            stats["auto_reproduced"] += 1
    rkeys = [run_plan.run_key({k: str(v) for k, v in (r.get("select") or {}).items()}) for r in rruns]
    combos = None
    if rruns and sorted(rkeys) != sorted(aruns):
        combos = [dict(r.get("select") or {}) for r in rruns]
    return out, combos, stats


def import_review(record: Dict[str, Any], reviewed: Dict[str, Dict[str, Any]], projected: Dict[str, Dict[str, Any]],
                  label: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """第一步：用例级改动写回 TCD。reviewed / projected：{tc_id: 导出条目}。返回 (新记录, 报告)。"""
    rec = copy.deepcopy(record)
    report: Dict[str, Any] = {"label": label, "cases": {}}
    for tc in (rec.get("test_case_spec") or {}).get("testcases") or []:
        tid = str(tc.get("tc_id") or "")
        if tid not in reviewed or tid not in projected:
            continue
        delta = tcd_deltas(tc, reviewed[tid], projected[tid])
        if delta:
            tc.update(copy.deepcopy(delta))
            tc["preconditions"] = (tc.get("initial_conditions") or {}).get("ue", []) + (tc.get("initial_conditions") or {}).get("preamble", [])
            if "procedure" in delta:
                tc["steps"] = tcd.derive_steps(tc["procedure"])
            report["cases"][tid] = {"fields": sorted(delta)}
    return rec, report


def import_directives(record: Dict[str, Any], reviewed: Dict[str, Dict[str, Any]], projected: Dict[str, Dict[str, Any]],
                      label: str, report: Dict[str, Any]) -> Dict[str, Any]:
    """第二步：在已写回用例级改动的记录上，按工具重新实例化的结果比对逐轮决定。"""
    rec = copy.deepcopy(record)
    totals = {"runs": 0, "auto_reproduced": 0, "directive_runs": 0, "combination_overrides": 0}
    fields: Dict[str, int] = {}
    for tc in (rec.get("test_case_spec") or {}).get("testcases") or []:
        tid = str(tc.get("tc_id") or "")
        if tid not in reviewed or tid not in projected:
            continue
        ds, combos, st = plan_directives(reviewed[tid], projected[tid], label)
        totals["runs"] += st["runs"]
        totals["auto_reproduced"] += st["auto_reproduced"]
        tc.pop("plan_directives", None)
        tc.pop("plan_combinations", None)
        if ds:
            tc["plan_directives"] = ds
            totals["directive_runs"] += len(ds)
            for d in ds:
                for k in d:
                    if k not in ("select", "provenance"):
                        fields[k] = fields.get(k, 0) + 1
        if combos:
            tc["plan_combinations"] = combos
            totals["combination_overrides"] += 1
        if ds or combos:
            report["cases"].setdefault(tid, {"fields": []})["plan"] = {"directive_runs": len(ds), "combinations": bool(combos)}
    report["totals"] = totals
    report["directive_fields"] = fields
    return rec
