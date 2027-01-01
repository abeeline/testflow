"""上机前用 Amarisoft 知识库（amarisoft-kb MCP）预校验 .cfg，或给基站报错日志定性。

    python scripts/amarisoft_kb_check.py cfg  enb.cfg gnb.cfg ...      # validate_amarisoft_config，有 Error 时退出码 1
    python scripts/amarisoft_kb_check.py diag enb.log                    # diagnose_amarisoft_error
    python scripts/amarisoft_kb_check.py arfcn --band n78 --arfcn 632628 [--ssb 632544] [--bw 100] [--scs 30]
    python scripts/amarisoft_kb_check.py param nr_cell_list.ntn          # lookup_amarisoft_param

地址默认取“系统设置 → 知识库”里的 Amarisoft 知识库（默认 https://3gpp.beeline.work/amarisoft-mcp），可用 --url 覆盖；
API Key 默认用已保存的（与 3gpp-kb 共用），或环境变量 TESTFLOW_KB_API_KEY，或 --auth "Bearer <key>"（只用于本次，不保存）。
对应团队规则第 3、4 条（见 CLAUDE.md）：生成完整 .cfg 后先预校验，有 Error 先修再上机；用例失败先定性。
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from core import amarisoft_kb  # noqa: E402
from utils import mcp_kb  # noqa: E402


def _print(res) -> None:
    print(res if isinstance(res, str) else json.dumps(res, ensure_ascii=False, indent=2))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("mode", choices=["cfg", "diag", "arfcn", "param"])
    ap.add_argument("targets", nargs="*")
    ap.add_argument("--url", default="")
    ap.add_argument("--auth", default=None)
    ap.add_argument("--band")
    ap.add_argument("--arfcn")
    ap.add_argument("--ssb")
    ap.add_argument("--bw")
    ap.add_argument("--scs")
    ap.add_argument("--rat", default="NR", help="NR / LTE / NRNTN / NBNTN")
    args = ap.parse_args()
    url = args.url or mcp_kb.KBSettings().read()["amarisoft_mcp_url"]
    auth = mcp_kb.normalize_auth(args.auth) if args.auth else None
    kb = amarisoft_kb.AmarisoftKB(url, auth=auth)
    if not kb.enabled:
        print(f"Amarisoft 知识库不可用：{url or '未配置地址'}（没配 API Key、连不上或没有 {amarisoft_kb.SIGNATURE_TOOL} 工具）", file=sys.stderr)
        return 2
    bad = 0
    if args.mode == "cfg":
        for path in args.targets:
            with open(path, encoding="utf-8") as f:
                res = kb.validate_config(f.read())
            problems = amarisoft_kb._problems(res) if res is not None else ["调用失败"]
            print(f"== {path}：{'有问题 ' + str(len(problems)) + ' 项' if problems else '通过'}")
            _print(res)
            bad += bool(problems)
    elif args.mode == "diag":
        for path in args.targets:
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
            print(f"== {path}")
            _print(kb.diagnose(text[-4000:]))
    elif args.mode == "arfcn":
        cell = {"band": args.band, "dl_arfcn": args.arfcn, "ssb_nr_arfcn": args.ssb, "bandwidth_mhz": args.bw, "scs_khz": args.scs}
        r = kb.arfcn({k: v for k, v in cell.items() if v}, args.rat)
        if r is None:
            print("需要 --band 和 --arfcn / --ssb", file=sys.stderr)
            return 2
        _print(r)
        bad += bool(r["problems"])
    else:
        for name in args.targets:
            print(f"== {name}")
            _print(kb.param(name) or "官方参数库里没有查到")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
