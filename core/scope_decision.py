"""测试范围决定：产品确认某些需求 / 用例不在本类测试范围内时，在设计记录里留痕并让导出零调度。

不删除用例、不改编号：用例保留追溯（trace.req_ids），标 scope.status=out_of_scope，导出时
verdict_mode=out_of_scope、procedure 收起到 withheld_procedure、script_plan 零调度、判据模式 out_of_scope。
相关澄清问题标为已答复，答复原文和决定人、日期写进记录。
"""
import copy
from typing import Any, Dict, Iterable, List

OUT_OF_SCOPE = "out_of_scope"


def is_out_of_scope(obj: Dict[str, Any]) -> bool:
    return str(((obj or {}).get("scope") or {}).get("status") or "") == OUT_OF_SCOPE


def apply_scope_decision(record: Dict[str, Any], *, reason: str, decided_by: str, date: str,
                         req_ids: Iterable[str] = (), tc_ids: Iterable[str] = (), clarifications: Iterable[str] = (),
                         answer: str = "") -> Dict[str, Any]:
    """返回 {tcs, reqs, clarifications}：受影响的用例、需求、澄清问题编号。"""
    req_ids, tc_ids, clar_ids = {str(x) for x in req_ids}, {str(x) for x in tc_ids}, {str(x) for x in clarifications}
    decision = {"status": OUT_OF_SCOPE, "reason": reason, "decided_by": decided_by, "date": date}
    if answer:
        decision["answer"] = answer
    if clar_ids:
        decision["clarifications"] = sorted(clar_ids)
    rs = record.get("requirement_spec") or {}
    clar = rs.get("clarifications") or {}
    done_clar: List[str] = []
    clar_reqs: set = set()
    for it in clar.get("items") or []:
        if str(it.get("id")) in clar_ids:
            it["status"] = "answered"
            it["resolution"] = f"{reason}（{decided_by}，{date}）"
            if answer:
                it["answer"] = answer
            clar_reqs.add(str(it.get("req_id") or ""))
            done_clar.append(str(it["id"]))
    clar_reqs.discard("")
    # 需求整条不在范围：需求标 test_scope；只排除其中一项（只给了用例）：需求记 test_scope_exclusions，其余用例不受影响
    if isinstance(clar.get("pending_req_ids"), list):
        still = {str(it.get("req_id")) for it in clar.get("items") or [] if it.get("blocking") and it.get("status") == "open"}
        clar["pending_req_ids"] = [r for r in clar["pending_req_ids"] if str(r) not in (req_ids | clar_reqs) or str(r) in still]
    done_req: List[str] = []
    for r in rs.get("final_requirements") or []:
        rid = str(r.get("req_id") or r.get("id") or "")
        if rid in req_ids:
            r["test_scope"] = copy.deepcopy(decision)
            done_req.append(rid)
        elif rid in clar_reqs or (tc_ids and rid in _req_ids_of(record, tc_ids)):
            excl = r.setdefault("test_scope_exclusions", [])
            excl.append({**copy.deepcopy(decision), "tcs": sorted(tc_ids)})
            done_req.append(rid)
    done_tc: List[str] = []
    for tc in (record.get("test_case_spec") or {}).get("testcases") or []:
        rids = {str(x) for x in (tc.get("trace") or {}).get("req_ids") or []}
        if str(tc.get("tc_id")) not in tc_ids and not (rids & req_ids):
            continue
        tc["scope"] = copy.deepcopy(decision)
        if tc.get("open_points"):
            tc["scope"]["superseded_open_points"] = list(tc["open_points"])
        tc["open_points"] = [f"范围决定：{reason}（{decided_by}，{date}）；用例保留编号和追溯，不调度执行"]
        for k in ("status", "blocked_by"):
            tc.pop(k, None)
        tc["verdict_mode"] = OUT_OF_SCOPE
        tc["verdict_reasons"] = [reason]
        tc["depends_on_clarifications"] = [c for c in tc.get("depends_on_clarifications") or [] if c not in clar_ids]
        done_tc.append(str(tc.get("tc_id")))
    record.setdefault("final_revisions", []).append({
        "kind": "scope_decision", "date": date, "decided_by": decided_by, "reason": reason,
        "tcs": done_tc, "reqs": sorted(set(done_req)), "clarifications": done_clar})
    return {"tcs": done_tc, "reqs": sorted(set(done_req)), "clarifications": done_clar}


def _req_ids_of(record: Dict[str, Any], tc_ids: set) -> set:
    out = set()
    for tc in (record.get("test_case_spec") or {}).get("testcases") or []:
        if str(tc.get("tc_id")) in tc_ids:
            out |= {str(x) for x in (tc.get("trace") or {}).get("req_ids") or []}
    return out
