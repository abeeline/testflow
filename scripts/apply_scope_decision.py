"""把产品的范围决定写进设计记录（不删用例、不改编号）。

    python scripts/apply_scope_decision.py <记录> <输出记录> --reason "..." --decided-by "产品" --date 2026-12-26
        [--req AR-1 ...] [--tc TC-1 ...] [--clarification CLR-1 ...] [--answer "答复原文"]
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from core.scope_decision import apply_scope_decision  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("record")
    ap.add_argument("out")
    ap.add_argument("--reason", required=True)
    ap.add_argument("--decided-by", required=True)
    ap.add_argument("--date", required=True)
    ap.add_argument("--answer", default="")
    ap.add_argument("--req", nargs="*", default=[])
    ap.add_argument("--tc", nargs="*", default=[])
    ap.add_argument("--clarification", nargs="*", default=[])
    a = ap.parse_args()
    with open(a.record, encoding="utf-8") as f:
        rec = json.load(f)
    res = apply_scope_decision(rec, reason=a.reason, decided_by=a.decided_by, date=a.date, answer=a.answer,
                               req_ids=a.req, tc_ids=a.tc, clarifications=a.clarification)
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(rec, f, ensure_ascii=False, indent=1)
    print(json.dumps(res, ensure_ascii=False))


if __name__ == "__main__":
    main()
