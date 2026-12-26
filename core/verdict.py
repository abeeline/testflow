"""判定资格：把“能不能跑”“跑了能不能出正式 PASS/FAIL”分开表达。

ready（没有待澄清标记）只说明设计可以执行，不代表可以据此判定 UE 通过。每条用例 / 可执行用例带：

- verdict_mode：
  - formal：前提、判据和证据齐备，执行后按实际结果判定；
  - statistics_only：可以采集数据，但验收门限未经批准（性能类建议值等），只出统计，不出正式 PASS/FAIL；
  - blocked：必要配置或流程有冲突（设计规则 error 未消除），隔离，不进入自动判定队列；
  - pending_clarification：需求或 IE 待澄清，澄清前不执行。
- verdict_reasons：为什么不是 formal；
- 判据分两类：以“统计项”开头的只记录、不计入结论，其余是协议 / 功能判据。一条用例可以两类都有，
  统计项不会把整条用例降成 statistics_only；只剩统计项时才是；
- preflight：执行前必须回读确认的项目（如公共射频预置），不阻止执行，但结果要附回读证据。

禁止仅凭 ready 或“已自动修正”推导 PASS；未执行的保持未执行（这里不写任何执行结果）。
"""
import re
from typing import Any, Dict, Iterable, List, Optional

from core import design_rules

MODES = ("formal", "statistics_only", "blocked", "pending_clarification")
MODE_LABELS = {"formal": "正式判定", "statistics_only": "仅统计", "blocked": "冲突隔离", "pending_clarification": "待澄清"}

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


def classify(tc: Dict[str, Any], *, rule_issues: Optional[List[Dict[str, str]]] = None,
             req_has_metrics: Optional[bool] = None) -> Dict[str, Any]:
    """返回 {verdict_mode, verdict_reasons, preflight}，并写回 tc。

    rule_issues：design_rules.check 的结果（不传就现算）；req_has_metrics：所属需求是否给了验收门限（不知道传 None）。"""
    issues = design_rules.check(tc) if rule_issues is None else rule_issues
    pre, own = rule_split(issues)
    reasons: List[str] = []
    if tc.get("status") == "pending_clarification":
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
    cand_cells = [c for c in design_rules.view(tc)["cells"] if str(c.get("rf_status") or "") == "candidate"]
    cand = [_rf_brief(c) for c in cand_cells]
    if cand:
        preflight.append(f"{'；'.join(cand)}。以上频点是按栅格算出的候选值，未经仪表验证：先完成 MIB / SIB1（NTN 小区加 SIB19）解码和接入，再跑本用例")
    if pre or cand:
        preflight.append("执行前回读并记录最终 DL/UL 载频、SSREF、GSCN、Point A、kSSB、SCS、CORESET#0 和搜索空间；没有回读证据的结果不作正式判定")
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
