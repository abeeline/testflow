"""判定资格：把“能不能跑”“跑了能不能出正式 PASS/FAIL”分开表达。

ready（没有待澄清标记）只说明设计可以执行，不代表可以据此判定 UE 通过。每条用例 / 可执行用例带：

- verdict_mode：
  - formal：前提、判据和证据齐备，执行后按实际结果判定；
  - statistics_only：可以采集数据，但验收门限未经批准（性能类建议值等），只出统计，不出正式 PASS/FAIL；
  - blocked：必要配置或流程有冲突（设计规则 error 未消除），隔离，不进入自动判定队列；
  - pending_clarification：需求或 IE 待澄清，澄清前不执行。
  - out_of_scope：产品确认不在本类测试范围（core/scope_decision.py），保留编号和追溯，不调度。
- verdict_reasons：为什么不是 formal；
- 判据分两类：以“统计项”开头的只记录、不计入结论，其余是协议 / 功能判据。一条用例可以两类都有，
  统计项不会把整条用例降成 statistics_only；只剩统计项时才是；
- preflight：执行前必须回读确认的项目（如公共射频预置），不阻止执行，但结果要附回读证据。

禁止仅凭 ready 或“已自动修正”推导 PASS；未执行的保持未执行（这里不写任何执行结果）。
"""
import re
from typing import Any, Dict, Iterable, List, Optional

from core import design_rules

MODES = ("formal", "statistics_only", "blocked", "pending_clarification", "out_of_scope")
MODE_LABELS = {"formal": "正式判定", "statistics_only": "仅统计", "blocked": "冲突隔离", "pending_clarification": "待澄清", "out_of_scope": "不在测试范围"}

_STATS = re.compile(r"不出\s*PASS|不出通过|仅统计|只记录统计|结论记为待定|不作为通过|不给出通过|不判定通过|statistics[_ ]only", re.I)
# RF 规则说的是公共预置：不按单条返工，执行前回读；其他规则 error 说明这条用例本身跑错场景或误判
PREFLIGHT_RULES = ("RF-",)


def rule_split(issues: List[Dict[str, str]]):
    pre = [i for i in issues if i["rule"].startswith(PREFLIGHT_RULES)]
    own = [i for i in issues if not i["rule"].startswith(PREFLIGHT_RULES)]
    return pre, own


def _text(v: Any) -> str:
    return design_rules._text(v)


def _lines(v: Any) -> List[str]:
    """逐条文字，去掉统计项。"""
    items = v if isinstance(v, list) else [v]
    return [t for t in (_text(x) for x in items if x) if not design_rules.STAT_PREFIX.match(t)]


def criteria_split(tc: Dict[str, Any]):
    """(协议 / 功能判据, 统计项)"""
    items = [str(x) for x in (tc.get("pass_fail") or tc.get("pass_criteria") or []) if str(x).strip()]
    stats = [x for x in items if design_rules.STAT_PREFIX.match(x)]
    return [x for x in items if x not in stats], stats


def _rf_brief(cell: Dict[str, Any]) -> str:
    """候选小区的频点和算出来的 SSREF / GSCN，执行方回读时逐项对。"""
    head = f"{cell.get('cell_id') or 'Cell1'}（{cell.get('band') or '频段未写'}"
    for k, label in (("dl_arfcn", "DL"), ("ul_arfcn", "UL"), ("ssb_arfcn", "SSB")):
        if cell.get(k) not in (None, ""):
            head += f"，{label} {cell[k]}"
    f = design_rules.arfcn_to_khz(cell.get("ssb_arfcn"))
    if f is not None:
        ok, why = design_rules.on_sync_raster(f)
        head += f" = {f / 1000:.3f} MHz" + (f"，{why}" if ok else "，不在同步栅格上")
    return head + "）"


# LTE EARFCN → MHz（TS 36.101 表 5.7.3-1）：band: (F_DL_low, N_Offs-DL, F_UL_low, N_Offs-UL)
_LTE_BANDS = {"B1": (2110, 0, 1920, 18000), "B3": (1805, 1200, 1710, 19200), "B5": (869, 2400, 824, 20400),
              "B7": (2620, 2750, 2500, 20750), "B8": (925, 3450, 880, 21450), "B20": (791, 6150, 832, 24150),
              "B28": (758, 9210, 703, 27210)}

PREFLIGHT_COMMON = [
    "按本轮启用小区逐个回读频点、功率、PCI、带宽、PLMN/TAC；NR 另核对 Point A、kSSB、SCS、CORESET#0、搜索空间和 SI。候选值须经设备验证，变更须记录。",
    "独立正向基线确认同步、解码与可用链路，再复位并施加本轮异常。禁入、缺 SI、关站等负向条件不得要求先在异常配置接入。同步时间、位置、星历、时延、多普勒与 TA 参考点。",
]


def rf_facts(cell: Dict[str, Any]) -> Dict[str, Any]:
    """按配置算出的射频派生量（不改原值）：NR 的 SSREF / GSCN，LTE 的上行 EARFCN 和上下行中心频率。"""
    out: Dict[str, Any] = {}
    band = str(cell.get("band") or "").upper()
    if cell.get("ssb_arfcn") not in (None, ""):
        f = design_rules.arfcn_to_khz(cell.get("ssb_arfcn"))
        if f is not None:
            out["ssref_mhz"] = round(f / 1000, 3)
            ok, why = design_rules.on_sync_raster(f)
            m = re.search(r"GSCN (\d+)", why) if ok else None
            if m:
                out["gscn"] = int(m.group(1))
    if band in _LTE_BANDS and cell.get("dl_earfcn") not in (None, ""):
        fdl, ndl, ful, nul = _LTE_BANDS[band]
        try:
            n = int(cell["dl_earfcn"])
            ul = int(cell.get("ul_earfcn") or n - ndl + nul)
            out.update({"ul_earfcn": ul, "dl_mhz": round(fdl + 0.1 * (n - ndl), 1), "ul_mhz": round(ful + 0.1 * (ul - nul), 1)})
        except (TypeError, ValueError):
            pass
    return out


def cell_preflight_line(cell: Dict[str, Any]) -> str:
    """逐小区一行回读条目（F06：所有实例都进入核对，不只候选频点），以 cell_id 开头。"""
    f = {**rf_facts(cell), **{k: v for k, v in cell.items() if v not in (None, "")}}
    head = f"{cell.get('cell_id') or 'Cell1'} {cell.get('band') or '频段未写'}"
    if f.get("dl_earfcn") not in (None, ""):
        line = f"{head} EARFCN DL {f['dl_earfcn']} / UL {f.get('ul_earfcn', '?')}"
        if f.get("dl_mhz"):
            line += f"，{f['dl_mhz']:g} / {f.get('ul_mhz', '?'):g} MHz" if isinstance(f.get("ul_mhz"), (int, float)) else f"，DL {f['dl_mhz']} MHz"
        line += "，核对 MIB/SIB1/2"
    else:
        line = f"{head} DL {f.get('dl_arfcn', '?')} / UL {f.get('ul_arfcn', f.get('dl_arfcn', '?'))}"
        if f.get("ssb_arfcn") not in (None, ""):
            line += f"，SSB {f['ssb_arfcn']}"
        if f.get("ssref_mhz"):
            line += f"，{float(f['ssref_mhz']):.3f} MHz"
        line += f"，GSCN {f['gscn']}" if f.get("gscn") else ("，SSB 不在同步栅格上" if f.get("ssb_arfcn") not in (None, "") else "")
    if str(cell.get("rf_status") or "") == "candidate":
        line += "（候选值，须经仪表回读确认）"
    return line


def classify(tc: Dict[str, Any], *, rule_issues: Optional[List[Dict[str, str]]] = None,
             req_has_metrics: Optional[bool] = None) -> Dict[str, Any]:
    """返回 {verdict_mode, verdict_reasons, preflight}，并写回 tc。

    rule_issues：design_rules.check 的结果（不传就现算）；req_has_metrics：所属需求是否给了验收门限（不知道传 None）。"""
    issues = design_rules.check(tc) if rule_issues is None else rule_issues
    pre, own = rule_split(issues)
    reasons: List[str] = []
    if str((tc.get("scope") or {}).get("status") or "") == "out_of_scope":
        mode = "out_of_scope"
        reasons.append(str((tc.get("scope") or {}).get("reason") or "产品确认不在本类测试范围"))
    elif tc.get("status") == "pending_clarification":
        mode = "pending_clarification"
        reasons.extend(str(x) for x in (tc.get("blocked_by") or [])[:5])
    elif any(i["severity"] == design_rules.ERROR for i in own):
        mode = "blocked"
        reasons.extend(design_rules.errors(own))
    else:
        mode = "formal"
        declared = str(tc.get("verdict_mode") or "").strip()
        blob = "\n".join(x for k in ("open_points", "pass_fail", "pass_criteria", "expected", "expected_result", "review_notes")
                         for x in _lines(tc.get(k)))
        formal, stats = criteria_split(tc)
        if declared == "statistics_only":
            mode = "statistics_only"
            reasons.append("用例声明只出统计结果")
        elif stats and not formal:
            mode = "statistics_only"
            reasons.append("判据都是统计项，只出统计结果")
        elif _STATS.search(blob):
            mode = "statistics_only"
            reasons.append("用例写明验收门限未批准，只出统计结果、不出 PASS/FAIL")
        elif str(tc.get("technique") or "") == "performance" and req_has_metrics is False:
            mode = "statistics_only"
            reasons.append("性能用例所属需求没有给出验收门限，用例里的数值是建议值，批准前只出统计")
    preflight = [f"执行前回读确认：{design_rules.as_text(i)}" for i in pre]
    cells = design_rules.view(tc)["cells"]
    preflight += [cell_preflight_line(c) for c in cells if isinstance(c, dict)]
    if cells:
        preflight += PREFLIGHT_COMMON
    tc["verdict_mode"] = mode
    tc["verdict_reasons"] = list(dict.fromkeys(reasons))
    if preflight:
        tc["preflight"] = list(dict.fromkeys(preflight))
    else:
        tc.pop("preflight", None)
    return {"verdict_mode": mode, "verdict_reasons": tc["verdict_reasons"], "preflight": tc.get("preflight", [])}


def summarize(items: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    out = {m: 0 for m in MODES}
    out["with_preflight"] = 0
    for it in items:
        out[it.get("verdict_mode") if it.get("verdict_mode") in MODES else "formal"] += 1
        if it.get("preflight"):
            out["with_preflight"] += 1
    return out
