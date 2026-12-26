"""从设计记录（pipeline_result.json）离线重新生成全套交付物，并在导出后再跑一遍语义检查。

    python scripts/regenerate.py <pipeline_result.json> <输出目录> [--revision V12] [--checker <check_testflow.py>]

输出：amarisoft_cases.json、protocol_test_requirements.json、traceability.json、testcases.xlsx、design_document.html、
semantic_audit.json（导出后语义检查）、pipeline_result.json（含 executable_cases 的完整记录）。
两次相同输入的导出，忽略 exported_at 后内容一致（content_sha256 相同）。
"""
import argparse
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from core import semantic_check  # noqa: E402
from exec_cases import export_offline  # noqa: E402

FILES = {"amarisoft": "amarisoft_cases.json", "protocol": "protocol_test_requirements.json"}


def write_json(path: str, data) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("record")
    ap.add_argument("out")
    ap.add_argument("--revision", default="")
    ap.add_argument("--checker", default="", help="外部回归检查程序（如交接包里的 check_testflow.py），导出后运行并保存结果")
    ap.add_argument("--no-docs", action="store_true", help="只出 JSON，不生成 Excel / HTML")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    with open(args.record, encoding="utf-8") as f:
        record = json.load(f)
    ex = export_offline(record, design_revision=args.revision)
    record["executable_cases"] = ex
    for route, name in FILES.items():
        if route in ex["bundles"]:
            write_json(os.path.join(args.out, name), ex["bundles"][route])
    write_json(os.path.join(args.out, "traceability.json"), ex["traceability"])
    findings = []
    for route in FILES:
        findings += semantic_check.check_bundle(ex["bundles"].get(route) or {})
    write_json(os.path.join(args.out, "semantic_audit.json"), {"summary": semantic_check.summarize(findings), "findings": findings})
    write_json(os.path.join(args.out, "pipeline_result.json"), record)
    if not args.no_docs:
        import main as tf  # noqa: E402  页面同一套模板
        with open(os.path.join(args.out, "testcases.xlsx"), "wb") as f:
            f.write(tf.testcases_xlsx_bytes(tf.record_export_request(record)))
        with open(os.path.join(args.out, "design_document.html"), "w", encoding="utf-8") as f:
            f.write(tf._render_design_document_html(record))
    summary = semantic_check.summarize(findings)
    print(json.dumps({"summary": ex["summary"], "semantic": summary, "warnings": ex.get("warnings", [])[:10]}, ensure_ascii=False, indent=1))
    if args.checker:
        res = subprocess.run([sys.executable, "-I", args.checker, args.out], capture_output=True, text=True)
        with open(os.path.join(args.out, "checker_result.json"), "w", encoding="utf-8") as f:
            f.write(res.stdout)
        print(f"checker exit={res.returncode}")


if __name__ == "__main__":
    main()
