"""把人工评审过的导出稿吸收回设计记录（core/review_import.py），输出下一版的设计输入。

    python scripts/import_reviewed_plan.py <pipeline_result.json> <评审稿目录> <输出记录.json> --label V11 --reviewer "<评审人>"

评审稿目录里需要 amarisoft_cases.json 和 protocol_test_requirements.json（V11 格式）。
步骤：当前工具先导出一次 → 用例级改动写回 TCD → 再导出 → 逐轮决定与自动实例化比较，只保留推不出来的部分。
报告写到 <输出记录>.import_report.json。
"""
import argparse
import datetime as dt
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from core import design_rules, review_import  # noqa: E402
from exec_cases import export_offline  # noqa: E402


def _items(bundle):
    return {str(x.get("source_tc_id")): x for x in bundle.get("cases") or bundle.get("items") or []}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("record")
    ap.add_argument("reviewed_dir")
    ap.add_argument("out")
    ap.add_argument("--label", default="reviewed")
    ap.add_argument("--reviewer", default="人工评审（导入）")
    args = ap.parse_args()
    with open(args.record, encoding="utf-8") as f:
        record = json.load(f)
    reviewed = {}
    for name in ("amarisoft_cases.json", "protocol_test_requirements.json"):
        with open(os.path.join(args.reviewed_dir, name), encoding="utf-8") as f:
            reviewed.update(_items(json.load(f)))
    proj = {}
    for b in export_offline(record)["bundles"].values():
        proj.update(_items(b))
    rec, report = review_import.import_review(record, reviewed, proj, args.label)
    proj2 = {}
    for b in export_offline(rec)["bundles"].values():
        proj2.update(_items(b))
    rec = review_import.import_directives(rec, reviewed, proj2, args.label, report)
    # 写回的用例再过一遍设计规则，结果进报告（不阻止导入，生成时由闸门处理）
    issues = {}
    for tc in rec["test_case_spec"]["testcases"]:
        if tc.get("tc_id") in report["cases"]:
            errs = design_rules.errors(design_rules.check(tc))
            if errs:
                issues[tc["tc_id"]] = errs[:5]
    report["design_rule_errors_after_import"] = issues
    revs = rec.setdefault("final_revisions", [])
    revs.append({"version": (max([r.get("version", 0) for r in revs] or [0]) + 1),
                 "at": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "reviewer": args.reviewer,
                 "note": f"吸收 {args.label} 评审稿：用例级改动 {sum(1 for c in report['cases'].values() if c.get('fields'))} 条，"
                         f"逐轮指令 {report['totals']['directive_runs']} 轮；产物由工具重新生成，未复制评审稿的展开序列",
                 "changes": [{"tc_id": k, **v} for k, v in sorted(report["cases"].items())]})
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False, indent=1)
    with open(args.out + ".import_report.json", "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    print(json.dumps({"cases_changed": len(report["cases"]), **report["totals"], "directive_fields": report["directive_fields"],
                      "design_rule_errors_after_import": len(issues)}, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
