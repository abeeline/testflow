"""对已导出的协议仪表用例稿（testflow-protocol-test-requirement）重新过一遍闸门，升级到当前格式版本。

    python scripts/regate_protocol_bundle.py in.json out.json [--spec-kb <MCP 地址> [--auth "Bearer <token>"]]

做的事（和生成时同一套）：
- IE 闸门：RRC 按离线 ASN.1 树，NAS 按 24.501 IE 表，MAC CE 按 38.321 LCID 表（core/ie_gate.py、core/l3_ies.py）；
- 给了 --spec-kb：离线报错的 IE 再问一次 3GPP 规范库（core/spec_kb.py）；
- 导出闸门：cells[] 归一、vary 指向扫描项、中文键挪进 notes、空 message_configs 等（core/export_gate.py）；
- 设计规则（core/design_rules.py）和判定资格（core/verdict.py）；给了 --record 时再和用例稿逐条消息比对（core/crosscheck.py）；
- 重写 version / tester_actions / spec_baseline / content_sha256 / exported_at。
原有的待澄清状态和 open_points 保留；本次新发现的问题追加在后面。
"""
import argparse
import datetime as dt
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from core import export_gate, ie_gate, spec_kb, verdict  # noqa: E402
from exec_cases import apply_rules_and_verdict, stamp_protocol_bundle  # noqa: E402
from utils import mcp_kb  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("dst")
    ap.add_argument("--spec-kb", default="")
    ap.add_argument("--auth", default=None)
    ap.add_argument("--record", default="", help="设计记录 / pipeline_result.json，用来核对消息有没有串入、遗漏")
    args = ap.parse_args()
    with open(args.src, encoding="utf-8") as f:
        bundle = json.load(f)
    if bundle.get("format") != "testflow-protocol-test-requirement":
        sys.exit(f"不是协议仪表用例稿：{bundle.get('format')}")
    tcs = {}
    if args.record:
        with open(args.record, encoding="utf-8") as f:
            tcs = {tc.get("tc_id"): tc for tc in (json.load(f).get("test_case_spec") or {}).get("testcases") or []}
    kb = None
    if args.spec_kb:
        if args.auth:
            mcp_kb.KBCredentials().set(args.spec_kb, mcp_kb.normalize_auth(args.auth))
        kb = spec_kb.SpecKB(args.spec_kb)
        if not kb.enabled:
            sys.exit("规范库连不上或没有 lookup_asn1 工具")
    cross = (lambda message, ie: spec_kb.crosscheck_ie(kb, message, ie)) if kb else None
    stats = {"ie_fixed": 0, "ie_errors": 0, "export_fixes": 0, "open_points": 0}
    for item in bundle.get("items") or []:
        ies = [ie for m in item.get("message_configs") or [] for ie in (m.get("ies") or []) if isinstance(ie, dict)]
        before = [(ie.get("path"), json.dumps(ie.get("value"), ensure_ascii=False), ie.get("asn1")) for ie in ies]
        ops_before = list(item.get("open_points") or [])
        rep = ie_gate.gate_item(item, "message_configs", autofix=True, crosscheck=cross)
        changed = False
        for ie, (path, value, old) in zip(ies, before):
            same = ie.get("path") == path and json.dumps(ie.get("value"), ensure_ascii=False) == value
            changed |= not same
            # 已经改过并核对过的 IE 这次没动：保留原结论（含“按评审清单改正”等说明），不被 ok 覆盖
            if same and old and (ie.get("asn1") or {}).get("status") in ("ok", "fixed") and old.get("status") in ("ok", "fixed"):
                ie["asn1"] = old
        if not changed:
            item["open_points"] = ops_before + [o for o in item.get("open_points") or []
                                                if o not in ops_before and not o.startswith("IE 路径已按 ASN.1 自动改正")]
            rep["fixed"] = []
        stats["ie_fixed"] += len(rep["fixed"])
        stats["ie_errors"] += len(rep["errors"])
        for o in ie_gate.unreferenced_messages(item, "message_configs"):
            text = f"消息配置 {o} 没有被任何步骤引用，仪表不会下发：请在 procedure 里加发送步骤（msg_ref）或删除"
            if text not in item.setdefault("open_points", []):
                item["open_points"].append(text)
        ex = export_gate.gate_protocol_item(item)
        stats["export_fixes"] += len(ex["fixes"])
        stats["open_points"] += len(ex["open_points"])
        apply_rules_and_verdict(item, tcs.get(item.get("source_tc_id")) or {})
    prev = {k: bundle.get(k) for k in ("version", "exported_at", "content_sha256")}
    stamp_protocol_bundle(bundle, exported_at=dt.datetime.now().isoformat(timespec="seconds"))
    bundle["regated_from"] = prev
    with open(args.dst, "w", encoding="utf-8") as f:
        json.dump(bundle, f, ensure_ascii=False, indent=2)
    pending = sum(1 for i in bundle.get("items") or [] if i.get("status") == ie_gate.PENDING)
    print(json.dumps({**stats, "items": len(bundle.get("items") or []), "pending": pending,
                      "verdicts": verdict.summarize(bundle.get("items") or []), "version": bundle["version"], "content_sha256": bundle["content_sha256"][:12]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
