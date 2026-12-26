"""离线审计一份设计：不调大模型，把设计规则、判定资格、澄清落地、跨文件一致性一次查完。

    python scripts/audit_design.py <设计记录或 pipeline_result.json> [--bundle 协议或Amarisoft.json ...] [--xlsx testcases.xlsx] [--out report.json]

- 用例稿：core/design_rules.py 的全部规则 + 判定资格 + 澄清结论有没有落到用例；
- --bundle：可执行用例和用例稿逐个消息实例、逐步比对（core/crosscheck.py）；
- --xlsx：“消息内容”“测试步骤”两页重新读出来和用例稿比对，防止导出环节丢改内容。
有未解释差异或跨文件错误时退出码为 1，可放进自动化回归。只检查设计，不代表任何用例已执行。
"""
import argparse
import collections
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from core import clarify_sync, crosscheck, design_rules, quality, verdict  # noqa: E402


def _cell(v):
    return "" if v is None else str(v).strip()


def audit_xlsx(path, tcs):
    import openpyxl

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    diffs = []
    want = collections.defaultdict(collections.Counter)
    for tc in tcs.values():
        for m in tc.get("message_contents") or []:
            for ie in m.get("ies") or []:
                val = ie.get("value")
                val = json.dumps(val, ensure_ascii=False) if isinstance(val, (dict, list)) else str(val if val is not None else "")
                want[tc["tc_id"]][(m.get("msg_id"), _cell(ie.get("path")), " ".join(val.split()))] += 1
    have = collections.defaultdict(collections.Counter)
    rows = wb["消息内容"].iter_rows(values_only=True)
    head = {h: i for i, h in enumerate(next(rows))}
    cols = [head[k] for k in head if k in ("用例", "消息编号", "IE 路径", "取值")]
    if len(cols) < 4:  # 列名变过时按固定顺序：用例、消息编号、消息、方向、路径、取值
        cols = [0, 1, 4, 5]
    for r in rows:
        if r and r[cols[0]]:
            have[_cell(r[cols[0]])][(_cell(r[cols[1]]), _cell(r[cols[2]]), " ".join(_cell(r[cols[3]]).split()))] += 1
    for tc_id in sorted(set(want) | set(have)):
        for k in (want[tc_id] - have[tc_id]):
            diffs.append(f"{tc_id} Excel 缺 {k[0]} {k[1]} = {k[2][:60]}")
        for k in (have[tc_id] - want[tc_id]):
            diffs.append(f"{tc_id} Excel 多 {k[0]} {k[1]} = {k[2][:60]}")
    n_steps = collections.Counter(_cell(r[0]) for r in list(wb["测试步骤"].iter_rows(values_only=True))[1:] if r and r[0])
    for tc_id, tc in tcs.items():
        if n_steps[tc_id] != len(tc.get("procedure") or []):
            diffs.append(f"{tc_id} Excel 步骤数 {n_steps[tc_id]}，用例稿 {len(tc.get('procedure') or [])}")
    return diffs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("record")
    ap.add_argument("--bundle", action="append", default=[])
    ap.add_argument("--xlsx", default="")
    ap.add_argument("--out", default="")
    args = ap.parse_args()
    with open(args.record, encoding="utf-8") as f:
        rec = json.load(f)
    spec = rec.get("requirement_spec") or {}
    tcs = {tc["tc_id"]: tc for tc in (rec.get("test_case_spec") or {}).get("testcases") or []}

    by_rule = collections.defaultdict(list)
    cases = {}
    for tc_id, tc in tcs.items():
        issues = design_rules.check(tc)
        cases[tc_id] = issues
        for i in issues:
            if tc_id not in by_rule[f"{i['rule']} ({i['severity']})"]:
                by_rule[f"{i['rule']} ({i['severity']})"].append(tc_id)
    verdicts = quality.apply_verdicts(list(tcs.values()), spec.get("final_requirements") or [])
    sync = clarify_sync.check(spec, list(tcs.values()))
    report = {"testcases": len(tcs), "verdicts": verdicts, "rules": dict(sorted(by_rule.items())),
              "clarification_stale": sync["stale"], "clarification_gaps": sync["gaps"], "clarification_covered_elsewhere": sync["covered_elsewhere"], "cross_file": {}, "case_issues": cases}
    bad = 0
    for path in args.bundle:
        with open(path, encoding="utf-8") as f:
            bundle = json.load(f)
        diffs = {}
        for it in bundle.get("items") or bundle.get("cases") or []:
            tc = tcs.get(it.get("source_tc_id"))
            if tc is None:
                diffs[str(it.get("source_tc_id"))] = ["用例稿里没有这条用例"]
                continue
            d = crosscheck.unexplained(crosscheck.compare_messages(tc.get("message_contents") or [], it.get("message_configs") or [])
                                       + crosscheck.compare_steps(tc, it))
            msgs = [x["message"] for x in d]
            if it.get("verdict_mode") and it["verdict_mode"] != tc.get("verdict_mode"):
                msgs.append(f"判定资格不一致：用例稿 {tc.get('verdict_mode')}，导出 {it['verdict_mode']}")
            if msgs:
                diffs[tc["tc_id"]] = msgs
        report["cross_file"][os.path.basename(path)] = diffs
        bad += len(diffs)
    if args.xlsx:
        d = audit_xlsx(args.xlsx, tcs)
        report["cross_file"][os.path.basename(args.xlsx)] = d
        bad += len(d)
    split = [verdict.criteria_split(tc) for tc in tcs.values()]
    live = [s for tc, s in zip(tcs.values(), split) if tc.get("verdict_mode") == "formal"]
    report["criteria"] = {"formal_points": sum(len(f) for f, _ in live), "statistics_points": sum(len(s) for _, s in split)
                          + sum(len(f) for tc, (f, _) in zip(tcs.values(), split) if tc.get("verdict_mode") == "statistics_only"),
                          "pending_points": sum(len(f) for tc, (f, _) in zip(tcs.values(), split) if tc.get("verdict_mode") in ("pending_clarification", "blocked")),
                          "executed": 0}
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
    print(f"用例 {len(tcs)} 条；判定资格：" + "、".join(f"{verdict.MODE_LABELS[m]} {verdicts[m]}" for m in verdict.MODES)
          + f"；执行前回读 {verdicts['with_preflight']}")
    c = report["criteria"]
    print(f"判据：正式判定 {c['formal_points']} 条，统计 {c['statistics_points']} 条，待澄清 {c['pending_points']} 条；已执行 0（只查设计）")
    for k, ids in sorted(by_rule.items()):
        print(f"  {k}: {len(ids)} 条  {'、'.join(ids[:12])}{' …' if len(ids) > 12 else ''}")
    print(f"澄清未落地：旧字段 {len(sync['stale'])} 条用例，缺新字段 {len(sync['gaps'])} 项")
    for g in sync["gaps"]:
        print(f"  {g['message']}")
    for name, d in report["cross_file"].items():
        print(f"{name}：{len(d)} 处未解释差异")
        for x in (d.items() if isinstance(d, dict) else d[:20]):
            print(f"  {x}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
