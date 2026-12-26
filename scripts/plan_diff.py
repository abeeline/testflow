"""两版导出产物的逐项差异（例如 V11 → V12）。

按 (用例, run_key) 对齐轮次，不依赖 run_id 或变体排列顺序；逐项比较
动作序列、绑定、判据、模式、守卫与配置实例，并把两版的回归检查与语义校验
结果挂到对应轮次上，得到 fixed / remaining / new 三类结论。

用法：
    python scripts/plan_diff.py OLD_DIR NEW_DIR OUT_DIR [--old-label V11] [--new-label V12]
          [--checker path/to/check_testflow.py]

OLD_DIR / NEW_DIR 下需有 amarisoft_cases.json 与 protocol_test_requirements.json。
输出：plan_diff.json、plan_diff.xlsx、plan_diff_summary.md。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections import Counter
from typing import Any, Dict, List, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core import run_plan, semantic_check  # noqa: E402

FILES = {"AMS": "amarisoft_cases.json", "PRT": "protocol_test_requirements.json"}
COMPARED = ("mode", "steps", "bindings", "criterion_ids", "step_overrides", "additional_signaling", "guards", "setup")


def _items(path: str) -> List[Dict[str, Any]]:
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    return list(data.get("cases") or data.get("items") or [])


def _action_sig(a: Dict[str, Any]) -> Tuple:
    p = dict(a.get("params") or {})
    return (str(a.get("actor")), str(a.get("action")), json.dumps(p, ensure_ascii=False, sort_keys=True),
            str(a.get("operation") or ""), str(a.get("sample") or ""))


def _index(items: List[Dict[str, Any]]):
    cases, runs = {}, {}
    for it in items:
        tc = str(it.get("source_tc_id") or it.get("case_id"))
        cases[tc] = it
        for r in (it.get("script_plan") or {}).get("runs") or []:
            key = r.get("run_key") or run_plan.run_key({str(k): str(v) for k, v in (r.get("select") or {}).items()})
            runs[(tc, key)] = r
    return cases, runs


def _seq_diff(a: List[Dict[str, Any]], b: List[Dict[str, Any]]) -> Dict[str, Any]:
    sa, sb = [_action_sig(x) for x in a], [_action_sig(x) for x in b]
    if sa == sb:
        return {}
    ca, cb = Counter(sa), Counter(sb)
    removed = [json.loads(json.dumps(list(k), ensure_ascii=False)) for k in (ca - cb).elements()]
    added = [json.loads(json.dumps(list(k), ensure_ascii=False)) for k in (cb - ca).elements()]
    return {"old_len": len(sa), "new_len": len(sb), "removed": removed[:20], "added": added[:20],
            "reordered_only": not removed and not added}


def _short(v: Any, n: int = 300) -> str:
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False, sort_keys=True)
    return s if len(s) <= n else s[: n - 1] + "…"


def _checker(checker: str, d: str) -> List[Dict[str, Any]]:
    """外部回归检查程序：参数为目录，stdout 输出 {"findings": [{code, severity, target, detail}]}。"""
    if not checker:
        return []
    res = subprocess.run([sys.executable, "-I", checker, d], capture_output=True, text=True)
    try:
        return json.loads(res.stdout).get("findings") or []
    except ValueError:
        return []


def _finding_key(f: Dict[str, Any], runs_by_id: Dict[str, Tuple[str, str]]) -> Tuple[str, str]:
    rid = str(f.get("run") or f.get("run_id") or f.get("target") or "")
    if rid in runs_by_id:
        return runs_by_id[rid]
    return (str(f.get("case") or f.get("tc") or f.get("target") or ""), "")


def diff(old_dir: str, new_dir: str, checker: str = "") -> Dict[str, Any]:
    rows: List[Dict[str, Any]] = []
    summary: Dict[str, Any] = {"routes": {}}
    findings = {"old": [], "new": []}
    for route, fname in FILES.items():
        o_cases, o_runs = _index(_items(os.path.join(old_dir, fname)))
        n_cases, n_runs = _index(_items(os.path.join(new_dir, fname)))
        o_ids = {r.get("run_id"): k for k, r in o_runs.items()}
        n_ids = {r.get("run_id"): k for k, r in n_runs.items()}
        for tag, cases, ids in (("old", o_cases, o_ids), ("new", n_cases, n_ids)):
            for it in cases.values():
                for f in semantic_check.check_item(it):
                    findings[tag].append({**f, "route": route, "source": "semantic",
                                          "key": _finding_key(f, ids)})
        for tag, d, ids in (("old", old_dir, o_ids), ("new", new_dir, n_ids)):
            for f in _checker(checker, d):
                tgt = str(f.get("target") or "")
                if tgt and tgt not in ids and not tgt.startswith("TC-") and not tgt.startswith(route):
                    continue
                if tgt.startswith("TC-") and route != "AMS" and tgt not in {k[0] for k in ids.values()}:
                    continue
                findings[tag].append({**f, "route": route, "source": "checker", "key": _finding_key(f, ids)})
        stat = Counter()
        for key in sorted(set(o_runs) | set(n_runs)):
            o, n = o_runs.get(key), n_runs.get(key)
            row = {"route": route, "case": key[0], "run_key": key[1],
                   "old_run": (o or {}).get("run_id", ""), "new_run": (n or {}).get("run_id", "")}
            if o is None:
                row["status"] = "added"
            elif n is None:
                row["status"] = "removed"
            else:
                changes = {}
                for fld in COMPARED:
                    if json.dumps(o.get(fld), sort_keys=True, ensure_ascii=False) != json.dumps(n.get(fld), sort_keys=True, ensure_ascii=False):
                        changes[fld] = {"old": o.get(fld), "new": n.get(fld)}
                sd = _seq_diff(o.get("resolved_sequence") or [], n.get("resolved_sequence") or [])
                if sd:
                    changes["resolved_sequence"] = sd
                row["status"] = "changed" if changes else "same"
                row["changes"] = changes
                row["repairs"] = n.get("repairs") or []
                row["new_fields"] = sorted(set(n) - set(o))
            stat[row["status"]] += 1
            rows.append(row)
        case_changes = []
        for tc in sorted(set(o_cases) | set(n_cases)):
            oc, nc = o_cases.get(tc) or {}, n_cases.get(tc) or {}
            flds = [k for k in ("cell_config", "message_configs", "pass_criteria", "procedure", "criterion_policy", "preflight", "verdict_mode")
                    if json.dumps(oc.get(k), sort_keys=True, ensure_ascii=False) != json.dumps(nc.get(k), sort_keys=True, ensure_ascii=False)]
            if flds:
                case_changes.append({"case": tc, "fields": flds})
        summary["routes"][route] = {"old_cases": len(o_cases), "new_cases": len(n_cases), "old_runs": len(o_runs),
                                    "new_runs": len(n_runs), "run_status": dict(stat), "case_level_changes": len(case_changes)}
        summary.setdefault("case_changes", {})[route] = case_changes

    def fkey(f):
        return (f["source"], f.get("code") or f.get("id") or "", f["key"][0], f["key"][1], f.get("route"))
    old_keys = {fkey(f): f for f in findings["old"]}
    new_keys = {fkey(f): f for f in findings["new"]}
    verdicts = []
    for k, f in old_keys.items():
        verdicts.append({"status": "remaining" if k in new_keys else "fixed", "source": k[0], "code": k[1], "case": k[2],
                         "run_key": k[3], "severity": f.get("severity"), "title": f.get("title") or f.get("detail") or f.get("message") or ""})
    for k, f in new_keys.items():
        if k not in old_keys:
            verdicts.append({"status": "new", "source": k[0], "code": k[1], "case": k[2], "run_key": k[3],
                             "severity": f.get("severity"), "title": f.get("title") or f.get("detail") or f.get("message") or ""})
    for r in rows:
        r["findings"] = [f"{v['status']}:{v['code']}" for v in verdicts if v["case"] == r["case"] and v["run_key"] == r["run_key"]]
    summary["findings"] = {s: dict(Counter(f"{v['source']}:{v['severity']}" for v in verdicts if v["status"] == s))
                           for s in ("fixed", "remaining", "new")}
    return {"summary": summary, "runs": rows, "findings": verdicts}


def write_xlsx(res: Dict[str, Any], path: str, old_label: str, new_label: str) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    wb = Workbook()
    ws = wb.active
    ws.title = "轮次差异"
    head = ["线路", "用例", "run_key", f"{old_label} run", f"{new_label} run", "状态", "变化字段", "序列变化", "自动修复", "问题结论"]
    ws.append(head)
    for r in res["runs"]:
        ch = r.get("changes") or {}
        seq = ch.get("resolved_sequence") or {}
        seq_txt = ""
        if seq:
            seq_txt = f"{seq['old_len']}→{seq['new_len']} 动作；删 {len(seq['removed'])} / 增 {len(seq['added'])}"
        ws.append([r["route"], r["case"], r["run_key"], r["old_run"], r["new_run"], r["status"],
                   "、".join(k for k in ch if k != "resolved_sequence"), seq_txt, "\n".join(r.get("repairs") or [])[:2000],
                   "、".join(r.get("findings") or [])])
    ws2 = wb.create_sheet("问题结论")
    ws2.append(["结论", "来源", "规则", "严重度", "用例", "run_key", "说明"])
    for v in sorted(res["findings"], key=lambda x: (x["status"], x["case"], x["code"])):
        ws2.append([v["status"], v["source"], v["code"], v["severity"], v["case"], v["run_key"], v["title"]])
    ws3 = wb.create_sheet("字段明细")
    ws3.append(["用例", "run_key", "字段", old_label, new_label])
    for r in res["runs"]:
        for k, v in (r.get("changes") or {}).items():
            if k == "resolved_sequence":
                ws3.append([r["case"], r["run_key"], k, _short(v.get("removed")), _short(v.get("added"))])
            else:
                ws3.append([r["case"], r["run_key"], k, _short(v.get("old")), _short(v.get("new"))])
    for sh in (ws, ws2, ws3):
        for c in sh[1]:
            c.font = Font(bold=True)
            c.fill = PatternFill("solid", fgColor="DDEBF7")
        sh.freeze_panes = "A2"
        for col in sh.columns:
            sh.column_dimensions[col[0].column_letter].width = 22
        for row in sh.iter_rows(min_row=2):
            for c in row:
                c.alignment = Alignment(wrap_text=True, vertical="top")
    wb.save(path)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("old_dir")
    ap.add_argument("new_dir")
    ap.add_argument("out_dir")
    ap.add_argument("--old-label", default="OLD")
    ap.add_argument("--new-label", default="NEW")
    ap.add_argument("--checker", default="")
    a = ap.parse_args(argv)
    os.makedirs(a.out_dir, exist_ok=True)
    res = diff(a.old_dir, a.new_dir, a.checker)
    res["summary"]["labels"] = {"old": a.old_label, "new": a.new_label}
    with open(os.path.join(a.out_dir, "plan_diff.json"), "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    write_xlsx(res, os.path.join(a.out_dir, "plan_diff.xlsx"), a.old_label, a.new_label)
    print(json.dumps(res["summary"]["routes"], ensure_ascii=False, indent=1))
    print(json.dumps(res["summary"]["findings"], ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
