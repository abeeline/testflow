"""设计规则检查：在 ASN.1 路径检查之外，检查一条用例“能不能跑出它声称要测的场景、能不能据此判定”。

和 core/ie_gate.py 的分工：ie_gate 只管单个 IE 的路径 / 取值是否合法；这里管多个字段之间、字段与步骤 / 判据之间的关系。
同一套规则用在三处：用例质量门（core/quality.py，error 触发返工）、终稿修订闸门（core/final_revision.py）、
可执行用例出口（exec_cases.gate_exec_item），以及离线审计脚本（scripts/audit_design.py）。

规则一律按字段和文字特征判断，不按用例编号。分五组：

- RF：小区射频组合（载波 / SSB 子载波对齐、SSB 是否越出信道带宽、同步栅格、引用的频点是否在小区配置里）；
- MSG：消息实例（同一消息里 SetupRelease 的 setup 和 release 同时出现、同一路径赋两个值、父字段文字和子字段取值矛盾、
  运行时才能得到的取值在产生之前就被使用、measId 引用了没配置的测量对象 / 上报配置）；
- SWEEP：扫描项（扫描值与判据不同步、扫描项没有绑定到字段或步骤）；
- CRIT / CELL：判据比规范严、用未批准的数值定结论；步骤引用的小区或消息实例没有定义；
- PRE：跨字段 / 跨层前提（测量间隙与 SMTC、NTN 常见误写，以及 core/precondition_rules.py 里按领域维护的规则表）。

每条结果：{"rule", "severity"(error/warn), "where", "message"}。error 表示照着执行会跑错场景或误判，
warn 表示需要人确认的风险。
"""
import json
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

from core.export_gate import _LIST_SEP

ERROR = "error"
WARN = "warn"


def _issue(rule: str, severity: str, where: str, message: str) -> Dict[str, str]:
    return {"rule": rule, "severity": severity, "where": where, "message": message}


def _text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False)
    return str(v)


# ---------- 统一视图：TCD 用例和协议 / Amarisoft 可执行用例字段名不同 ----------

def _variations(obj: Dict[str, Any]) -> List[Dict[str, Any]]:
    """扫描项。没写 parameter_variations、只在 ies[].vary 里列取值（“0 / 10 / 63”）的也算，
    与 export_gate.fix_vary 导出时的展开口径一致，免得用例稿放行、导出后才报冲突。"""
    pvs = [v for v in obj.get("parameter_variations") or [] if isinstance(v, dict)]
    if not pvs:  # Amarisoft 用例的扫描项在 key_parameters 里
        pvs = [v for v in obj.get("key_parameters") or [] if isinstance(v, dict) and (v.get("values") or v.get("variants"))]
    if pvs:
        return pvs
    out: List[Dict[str, Any]] = []
    for m in obj.get("message_configs") or obj.get("message_contents") or []:
        for ie in (m.get("ies") or []) if isinstance(m, dict) else []:
            parts = [x for x in _LIST_SEP.split(str(ie.get("vary") or "").strip()) if x] if isinstance(ie, dict) else []
            if len(parts) > 1:
                name = re.sub(r"\[[^\]]*\]$", "", str(ie.get("path") or "").split(".")[-1])
                out.append({"name": name, "values": parts})
    return out


def _exec_cells(cc: Any) -> List[Any]:
    """可执行用例的小区列表。Amarisoft 单小区用例是平铺写法（没有 cells），也要当成一个小区检查，
    否则同一个小区换一种写法就丢掉射频检查和执行前回读。"""
    if isinstance(cc, list):
        return cc
    if not isinstance(cc, dict):
        return []
    if isinstance(cc.get("cells"), list):
        return cc["cells"]
    if any(cc.get(k) not in (None, "") for k in ("band", "dl_arfcn", "ssb_arfcn", "earfcn")):
        return [{"cell_id": "Cell1", **cc}]
    return []


def view(obj: Dict[str, Any]) -> Dict[str, Any]:
    """把 TCD（message_contents / configuration.cells / pass_fail）和可执行用例
    （message_configs / cell_config.cells / pass_criteria / checkpoints）归一成同一种视图。"""
    cfg = obj.get("configuration") if isinstance(obj.get("configuration"), dict) else {}
    cells = cfg.get("cells")
    if cells is None:
        cells = _exec_cells(obj.get("cell_config"))
    msgs = obj.get("message_contents")
    if msgs is None:
        msgs = obj.get("message_configs")
    criteria = list(obj.get("pass_fail") or []) + list(obj.get("pass_criteria") or [])
    criteria += [c.get("expected", "") for c in obj.get("checkpoints") or [] if isinstance(c, dict)]
    return {
        "id": str(obj.get("tc_id") or obj.get("case_id") or obj.get("source_tc_id") or ""),
        "cells": [c for c in cells or [] if isinstance(c, dict)],
        "messages": [m for m in msgs or [] if isinstance(m, dict)],
        "procedure": [p for p in obj.get("procedure") or [] if isinstance(p, dict)],
        "variations": _variations(obj),
        "criteria": [_text(x) for x in criteria if x],
        "raw": obj,
    }


# ---------- RF：小区射频组合 ----------

# TS 38.101-1 表 5.3.2-1 / TS 38.101-5：信道带宽（MHz）和 SCS（kHz）对应的最大传输带宽 N_RB
N_RB = {
    15: {5: 25, 10: 52, 15: 79, 20: 106, 25: 133, 30: 160, 35: 188, 40: 216, 45: 242, 50: 270},
    30: {5: 11, 10: 24, 15: 38, 20: 51, 25: 65, 30: 78, 35: 92, 40: 106, 45: 119, 50: 133, 60: 162, 70: 189,
         80: 217, 90: 245, 100: 273},
    60: {10: 11, 15: 18, 20: 24, 25: 31, 30: 38, 40: 51, 50: 65, 60: 79, 70: 93, 80: 107, 90: 121, 100: 135},
}
# SSB 子载波间隔只有一种的频段（TS 38.104 表 5.4.3.3-1、TS 38.101-5）。其他频段有多种选择：
# 小区写了 ssb_scs_khz 用小区的，否则按小区 SCS 处理。
SSB_SCS = {"n1": 15, "n2": 15, "n3": 15, "n7": 15, "n8": 15, "n20": 15, "n28": 15, "n255": 15, "n256": 15,
           "n77": 30, "n78": 30, "n79": 30}
SSB_SUBCARRIERS = 240  # SSB 占 20 个 RB


def arfcn_to_khz(n: Any) -> Optional[float]:
    """NR-ARFCN → 频率（kHz），TS 38.104 §5.4.2.1。"""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return None
    if 0 <= n < 600000:
        return n * 5.0
    if 600000 <= n < 2016667:
        return 3_000_000.0 + (n - 600000) * 15.0
    if 2016667 <= n <= 3279165:
        return 24_250_080.0 + (n - 2016667) * 60.0
    return None


def on_sync_raster(f_khz: float) -> Tuple[bool, str]:
    """SSREF 是否落在同步栅格上（TS 38.104 §5.4.3.1，常规初搜用的 GSCN）。"""
    if f_khz < 3_000_000:
        for m in (1, 3, 5):
            n = (f_khz - m * 50) / 1200
            if abs(n - round(n)) < 1e-6 and 1 <= round(n) <= 2499:
                return True, f"GSCN {3 * round(n) + (m - 3) // 2}"
        return False, "3 GHz 以下要求 SSREF = N×1200 kHz + M×50 kHz（M = 1/3/5）"
    if f_khz < 24_250_000:
        n = (f_khz - 3_000_000) / 1440
        if abs(n - round(n)) < 1e-6:
            return True, f"GSCN {7499 + round(n)}"
        return False, f"3–24.25 GHz 要求 SSREF = 3000 MHz + N×1.44 MHz，这里 N = {n:.3f}"
    n = (f_khz - 24_250_080) / 17280
    if abs(n - round(n)) < 1e-6:
        return True, f"GSCN {22256 + round(n)}"
    return False, "FR2 要求 SSREF = 24250.08 MHz + N×17.28 MHz"


def _num(v: Any) -> Optional[float]:
    try:
        return float(v)
    except (TypeError, ValueError):
        m = re.search(r"-?\d+(?:\.\d+)?", str(v or ""))
        return float(m.group()) if m else None


def _ssb_usage(cell: Dict[str, Any]) -> str:
    u = str(cell.get("ssb_usage") or cell.get("purpose") or "").lower()
    return "dedicated" if ("dedicated" in u or "专用" in u or "measurement" in u) else "initial"


def check_cells(cells: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    for c in cells:
        cid = str(c.get("cell_id") or c.get("pci") or "?")
        rat = str(c.get("rat") or "").upper()
        if rat and "NR" not in rat:
            continue  # LTE 等不按 NR 栅格核对
        band = str(c.get("band") or "").lower()
        scs = _num(c.get("scs_khz"))
        bw = _num(c.get("bandwidth_mhz"))
        f_ss = arfcn_to_khz(c.get("ssb_arfcn"))
        f_dl = arfcn_to_khz(c.get("dl_arfcn"))
        ssb_scs = _num(c.get("ssb_scs_khz")) or SSB_SCS.get(band) or scs
        where = f"小区 {cid}"
        if f_ss is not None and f_dl is None:
            out.append(_issue("RF-CARRIER-MISSING", WARN, where,
                              f"{where} 只给了 ssb_arfcn {c.get('ssb_arfcn')}，没有载波中心 dl_arfcn：Point A、kSSB、CORESET#0 位置都无法确定，"
                              "请给出载波中心或引用已验证的预置"))
        if f_ss is not None and _ssb_usage(c) == "initial":
            ok, why = on_sync_raster(f_ss)
            if not ok:
                out.append(_issue("RF-SYNC-RASTER", ERROR, where,
                                  f"{where} SSREF {c.get('ssb_arfcn')}（{f_ss / 1000:.3f} MHz）不在同步栅格上，常规初搜找不到：{why}。"
                                  "若这个 SSB 只用于专用信令指定的测量，请在小区上写 ssb_usage=dedicated_measurement 并单独核对"))
        if f_ss is None or f_dl is None or not scs:
            continue
        off = f_ss - f_dl
        # FR1 的 kSSB 以 15 kHz 为单位，SSB 相对载波可以错开 15 kHz；FR2 按 60 kHz
        grid = 15.0 if f_dl < 24_250_000 else 60.0
        if abs(off / grid - round(off / grid)) > 1e-6:
            out.append(_issue("RF-SUBCARRIER-ALIGN", ERROR, where,
                              f"{where} SSREF {c.get('ssb_arfcn')} 与载波 dl_arfcn {c.get('dl_arfcn')} 相差 {off:g} kHz，"
                              f"不是 {grid:g} kHz 子载波的整数倍（{off / grid:.2f}），SSB 与载波不在同一资源栅格上"))
        nrb = N_RB.get(int(scs), {}).get(int(bw)) if bw else None
        if nrb and ssb_scs:
            margin = (nrb * 12 * scs - SSB_SUBCARRIERS * ssb_scs) / 2
            if margin < 0:
                out.append(_issue("RF-SSB-BOUNDARY", ERROR, where,
                                  f"{where} {bw:g} MHz / {scs:g} kHz 只有 {nrb} 个 RB，放不下 SSB（{SSB_SUBCARRIERS} 个 {ssb_scs:g} kHz 子载波）"))
            elif abs(off) > margin + 1e-6:
                out.append(_issue("RF-SSB-BOUNDARY", ERROR, where,
                                  f"{where} SSB 中心偏离载波中心 {off:g} kHz，{bw:g} MHz（{nrb} RB）下最多允许 ±{margin:g} kHz，SSB 越出信道带宽"))
    # 同频点被两个小区以不同 SSREF 使用：小区、SIB4、邻区表、测量对象应共用一个频点来源
    by_dl: Dict[Any, set] = {}
    for c in cells:
        if c.get("dl_arfcn") and c.get("ssb_arfcn"):
            by_dl.setdefault(c["dl_arfcn"], set()).add(c["ssb_arfcn"])
    for dl, ss in by_dl.items():
        if len(ss) > 1:
            out.append(_issue("RF-FREQ-SOURCE", WARN, f"dl_arfcn {dl}",
                              f"同一载波 {dl} 的小区用了不同的 SSREF {sorted(ss)}，请确认是否有意"))
    return out


_FREQ_LEAVES = {"ssbfrequency", "dl-carrierfreq", "carrierfreq", "absolutefrequencyssb", "arfcn-valuenr"}


def check_freq_refs(v: Dict[str, Any]) -> List[Dict[str, str]]:
    """消息里引用的 SSB / 载波频点必须是某个小区配置里的频点（共用一个来源，预置改了引用跟着改）。"""
    known = set()
    for c in v["cells"]:
        for k in ("ssb_arfcn", "dl_arfcn"):
            if c.get(k) not in (None, ""):
                try:
                    known.add(int(c[k]))
                except (TypeError, ValueError):
                    pass
    if not known:
        return []
    out = []
    for m in v["messages"]:
        for ie in m.get("ies") or []:
            if not isinstance(ie, dict):
                continue
            leaf = re.sub(r"(-r\d+|-v\d+)$", "", re.sub(r"\[\d+\]$", "", str(ie.get("path") or "").split(".")[-1])).lower()
            if leaf not in _FREQ_LEAVES:
                continue
            val = str(ie.get("value") or "").strip()
            if not re.fullmatch(r"\d{5,7}", val):
                continue
            if int(val) not in known:
                out.append(_issue("RF-FREQ-REF", ERROR, f"{m.get('msg_id', '')} {ie.get('path')}",
                                  f"{m.get('msg_id', '')} {m.get('message', '')} 的 {ie.get('path')} = {val}，"
                                  f"不是任何小区配置里的频点（{', '.join(str(x) for x in sorted(known))}）：可能是预置改过后留下的旧引用"))
    return out


# ---------- MSG：消息实例 ----------

def check_meas_refs(v: Dict[str, Any]) -> List[Dict[str, str]]:
    """measId 引用的测量对象 / 上报配置要在本条或更早的消息里配置过（增量配置），否则这条 RRCReconfiguration 无法执行。"""
    out: List[Dict[str, str]] = []
    have = {"measObject": False, "reportConfig": False}
    for m in v["messages"]:
        text = [f"{ie.get('path')} = {_text(ie.get('value'))}" for ie in m.get("ies") or [] if isinstance(ie, dict)]
        for k in have:
            have[k] = have[k] or any(f"{k}ToAddModList" in x for x in text)
        if not any("measIdToAddModList" in x for x in text):
            continue
        miss = [f"{k}ToAddModList" for k in have if not have[k]]
        if miss:
            mid = str(m.get("msg_id") or "")
            out.append(_issue("MSG-MEAS-REF", ERROR, mid,
                              f"{mid} 的 measIdToAddModList 引用了测量对象 / 上报配置，但消息里没有 {'、'.join(miss)}：measId 关联不到配置，"
                              "UE 会按重配置失败处理。请补上被引用的条目并写明 id"))
    texts = [(str(m.get("msg_id") or ""), f"{ie.get('path')} = {_text(ie.get('value'))}")
             for m in v["messages"] for ie in m.get("ies") or [] if isinstance(ie, dict)]
    rc = [mid for mid, x in texts if re.search(r"measConfig\.reportConfigToAddModList", x)]
    if rc and not any("measIdToAddModList" in x for _, x in texts):
        out.append(_issue("MSG-MEAS-REF", ERROR, rc[0],
                          f"{rc[0]} 配了 reportConfigToAddModList，但整条用例没有 measIdToAddModList：上报配置没有和测量对象关联，UE 不会测量也不会上报"))
    return out


def _norm_path(p: Any) -> str:
    return re.sub(r"\s+", "", str(p or "")).lstrip(".")


def _strip_idx(p: str) -> str:
    return re.sub(r"\[\d+\]", "", p)


def _value_is_release(v: Any) -> bool:
    return str(v or "").strip().lower() in ("release", "release(null)", "release null", "释放")


_RUNTIME = re.compile(r"(上报的|上报值|按上报|根据上报|按\s*UE\s*上报|实测|测得|测量结果|reported|measured)", re.I)


def check_messages(v: Dict[str, Any]) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    for m in v["messages"]:
        mid = str(m.get("msg_id") or "")
        label = f"{mid} {m.get('message') or m.get('template') or ''}".strip()
        ies = [ie for ie in m.get("ies") or [] if isinstance(ie, dict) and ie.get("path")]
        paths = [(_norm_path(ie["path"]), ie) for ie in ies]
        # 1) SetupRelease：同一消息里既 release 又 setup
        for p, ie in paths:
            if not _value_is_release(ie.get("value")):
                continue
            key = _strip_idx(p).split(".")[-1]
            for q, other in paths:
                if other is ie:
                    continue
                qs = _strip_idx(q)
                if re.search(rf"(^|\.){re.escape(key)}\.setup(\.|$)", qs) or (
                        qs.split(".")[-1] == key and str(other.get("value") or "").strip().lower().startswith("setup")):
                    out.append(_issue("MSG-SETUP-RELEASE", ERROR, label,
                                      f"{label} 同时给 {key} 下发 release 和 setup（{q}）：SetupRelease 是 CHOICE，一条消息只能二选一。"
                                      "如果先启用后释放，应是两条消息实例"))
                    break
        # 2) 同一路径赋了两个不同的值
        seen: Dict[str, Any] = {}
        for p, ie in paths:
            val = str(ie.get("value") if ie.get("value") is not None else "").strip()
            if p in seen and seen[p] != val and not ie.get("vary"):
                out.append(_issue("MSG-DUP-PATH", ERROR, label, f"{label} 的 {p} 赋了两个不同的值：{seen[p]} / {val}"))
            seen.setdefault(p, val)
        # 3) 父字段的说明文字里写的子字段取值与子字段本身矛盾（如父级写 timeToTrigger ms100、子字段是 ms5120）
        for p, ie in paths:
            for q, child in paths:
                if child is ie or not q.startswith(p + "."):
                    continue
                leaf = re.sub(r"\[\d+\]$", "", q.split(".")[-1])
                base = re.sub(r"-[rv]\d+$", "", leaf)
                cval = str(child.get("value") or "").strip()
                if not cval:
                    continue
                for mm in re.finditer(rf"{re.escape(base)}(?:-[rv]\d+)?\s*[=:：]?\s*([A-Za-z]*\d[\w.]*)", _text(ie.get("value"))):
                    if mm.group(1).lower() != cval.lower():
                        out.append(_issue("MSG-PARENT-CHILD", ERROR, label,
                                          f"{label} 的 {p} 取值里写 {base} {mm.group(1)}，子字段 {q} 却是 {cval}：同一字段两个取值，执行方不知道以哪个为准"))
                        break
        # 4) 运行时才能得到的取值，在产生它的步骤之前就被使用
        runtime = [ie for ie in ies if _RUNTIME.search(_text(ie.get("value")))]
        if runtime and v["procedure"]:
            uses = [p for p in v["procedure"] if str(p.get("msg_ref") or "") == mid]
            if uses:
                first = min(int(p.get("step") or 0) for p in uses)
                producers = [p for p in v["procedure"] if int(p.get("step") or 0) < first
                             and (str(p.get("actor") or "").upper() == "UE" or str(p.get("direction") or "").upper() == "UL")
                             and (p.get("message") or p.get("action"))
                             and not re.search(r"complete", str(p.get("message") or ""), re.I)]
                if not producers:
                    out.append(_issue("MSG-RUNTIME-ORDER", ERROR, label,
                                      f"{label} 的 {runtime[0].get('path')} 要用运行时才能得到的值（{_text(runtime[0].get('value'))[:40]}），"
                                      f"但在第 {first} 步下发前没有任何 UE 上报步骤产生它"))
    return out


_PAST = re.compile(r"(?:-|−|–|减|早于|之前)\s*\d+(?:\.\d+)?\s*(?:s|ms|秒|毫秒)|过去", re.I)


def check_epoch(v: Dict[str, Any]) -> List[Dict[str, str]]:
    """服务小区的 epochTime 指当前或后续出现的 SFN，不能写成过去的时刻（SFN 每 10.24 s 回绕，会被解释成未来帧）。"""
    out = []
    for m in v["messages"]:
        for ie in m.get("ies") or []:
            path = str(ie.get("path") or "") if isinstance(ie, dict) else ""
            if not re.search(r"(^|\.)epochTime(-r\d+)?(\.|$)", path) or re.search(r"neigh", path, re.I):
                continue
            if _PAST.search(_text(ie.get("value"))):
                out.append(_issue("PRE-EPOCH-PAST", ERROR, f"{m.get('msg_id', '')} {path}",
                                  f"{m.get('msg_id', '')} 服务小区 {path} 写成过去的时刻（{_text(ie.get('value'))[:40]}）：服务小区的 epochTime "
                                  "指当前或后续出现的 SFN（TS 38.331 EpochTime 字段说明），过去的帧号会被当成下一个 SFN 周期。"
                                  "要观察剩余有效期不足的情形，用合法 epochTime，等一段时间后再开始采样"))
    return out


def _pick(text: str, pat: str) -> Optional[float]:
    m = re.search(pat, text, re.I)
    return float(m.group(1).replace("dot", ".")) if m else None


def check_gap(v: Dict[str, Any]) -> List[Dict[str, str]]:
    """同一条消息配了测量间隙和 SMTC 时，按同一时间基准算每个 SMTC 偏移有没有落进间隙。只在数字都能读出来时判断。"""
    out = []
    for m in v["messages"]:
        gaps, smtc, extra = [], [], []
        for ie in m.get("ies") or []:
            if not isinstance(ie, dict):
                continue
            path, val = str(ie.get("path") or ""), _text(ie.get("value"))
            leaf = path + " = " + val
            if re.search(r"gapOffset", leaf, re.I):
                off = _pick(val, r"gapOffset\D{0,4}(\d+)")
                mgl, rep = _pick(val, r"mgl\D{0,4}(\d+(?:dot\d+)?)"), _pick(val, r"mgrp\D{0,4}(\d+)")
                if None not in (off, mgl, rep):
                    gaps.append((off, mgl, rep))
            elif re.search(r"\.smtc1$", path, re.I):
                mm = re.search(r"sf(\d+)\s*[:：=]\s*(\d+)", val)
                if mm:
                    dur = _pick(val, r"duration\D{0,5}(\d+)") or 1
                    smtc.append((float(mm.group(1)), float(mm.group(2)), dur, "smtc1"))
            elif re.search(r"smtc4list-r17", path, re.I):
                off = _pick(val, r"offset\D{0,3}(\d+)")
                if off is not None:
                    extra.append((off, path.split(".")[-1] + " " + val[:40]))
        if not gaps or not smtc:
            continue
        period, _, dur, _ = smtc[0]
        for off, name in [(s0[1], s0[3]) for s0 in smtc] + extra:
            horizon = max(period, max(g[2] for g in gaps))
            starts = [st for st in (off % period + k * period for k in range(int(horizon // period) + 1)) if st < horizon]
            # n 从 -1 起：上一个周期末尾开始的间隙可以跨到本周期开头（gapOffset 39、mgl 6 覆盖下一周期的 [0, 5)）
            ok = any(g[0] + n * g[2] <= st and st + dur <= g[0] + n * g[2] + g[1]
                     for g in gaps for st in starts for n in range(-1, int(horizon // g[2]) + 1))
            touch = any(st < g[0] + n * g[2] + g[1] and g[0] + n * g[2] < st + dur
                        for g in gaps for st in starts for n in range(-1, int(horizon // g[2]) + 1))
            if ok:
                continue
            gtxt = "、".join(f"[{g[0]:g}, {g[0] + g[1]:g}) ms / {g[2]:g} ms" for g in gaps)
            out.append(_issue("PRE-GAP-SMTC", WARN if touch else ERROR, str(m.get("msg_id") or ""),
                              f"{m.get('msg_id', '')} {name} 的窗口起点 {'、'.join(f'{x:g}' for x in starts)} ms、长 {dur:g} ms，"
                              f"{'只有一部分落在' if touch else '全部落在'}测量间隙 {gtxt} {'内' if touch else '之外'}："
                              "依赖间隙测量的 UE 会测不全或测不到这个目标。请写明 UE 是否需要间隙，并给出每个目标的有效测量机会"))
    return out


_NTN_BAND = re.compile(r"^n?(?:24[89]|25[0-6]|51[0-2])$", re.I)


def _is_ntn(cell: Dict[str, Any]) -> bool:
    return "NTN" in str(cell.get("rat") or "").upper() or bool(_NTN_BAND.match(str(cell.get("band") or "").strip()))


def check_ntn(v: Dict[str, Any]) -> List[Dict[str, str]]:
    """NTN 用例里反复出现、照着执行会判错的几种写法（条款见各条消息）。"""
    out: List[Dict[str, str]] = []
    # 1) T430 只在 RRC_CONNECTED 运行，空闲 / 非激活态的前提应写“持有有效期内的 SIB19”
    ue = _text((v["raw"].get("initial_conditions") or {}).get("ue") if isinstance(v["raw"].get("initial_conditions"), dict) else "")
    if re.search(r"T430\s*(?:正在|已在|在)?\s*运行|T430\s*(?:is\s*)?running", ue, re.I) \
            and re.search(r"RRC_IDLE|RRC_INACTIVE|空闲态|非激活态", ue) and not re.search(r"RRC_CONNECTED|连接态", ue):
        out.append(_issue("PRE-T430-IDLE", ERROR, "initial_conditions",
                          "初始条件写空闲态 / 非激活态时 T430 运行中：T430 在 RRC_CONNECTED 收到 SIB19 或同步重配时启动（TS 38.331 §5.2.2.4.21、§7.1.1），"
                          "离开连接态后要不要停由 UE 实现决定，不能当作空闲态的前提。请改成“已取得在有效期（epochTime + ntn-UlSyncValidityDuration）内的 SIB19”"))
    # 2) NTN 小区的 MIB.cellBarred 必须是 barred
    ntn = {str(c.get("cell_id")) for c in v["cells"] if _is_ntn(c)}
    tn = {str(c.get("cell_id")) for c in v["cells"]} - ntn
    for m in v["messages"]:
        mid = str(m.get("msg_id") or "")
        ies = [ie for ie in m.get("ies") or [] if isinstance(ie, dict)]
        if str(m.get("message") or "").strip().upper() == "MIB" and ntn:
            used = _text([p.get("params") for p in v["procedure"] if str(p.get("msg_ref") or "") == mid]) + str(m.get("purpose") or "")
            on_tn = any(re.search(rf"(?<!\w){re.escape(c)}(?!\d)", used) for c in tn)
            for ie in ies:
                if str(ie.get("path") or "").split(".")[-1] == "cellBarred" and not on_tn \
                        and re.sub(r"\s", "", str(ie.get("value") or "")).lower() == "notbarred":
                    out.append(_issue("PRE-NTN-MIB", ERROR, mid,
                                      f"{mid} 给 NTN 小区的 MIB.cellBarred 写 notBarred：NTN 小区总是广播 cellBarredNTN，并把 MIB.cellBarred 置为 barred"
                                      "（TS 38.331 cellBarredNTN 字段说明），能否驻留只看 cellBarredNTN"))
        # 3) 1 / 2 / 5 ms 的测量间隙只用于 NCSG
        for ie in ies:
            leaf = f"{ie.get('path')} = {_text(ie.get('value'))}"
            mm = re.search(r"mgl(?:-r17)?\s*[=:：]?\s*(?:ms)?([125])(?![\d.]|dot)", leaf)
            if mm and not re.search(r"ncsgInd", _text(ies)):
                out.append(_issue("PRE-GAP-NCSG", ERROR, mid,
                                  f"{mid} 配置 {mm.group(1)} ms 测量间隙但没有 ncsgInd-r17：mgl-r17 的 ms1 / ms2 / ms5 只用于 NCSG（TS 38.331 GapConfig-r17 字段说明）"))
                break
        # 4) RACH-less 切换必须带 targetNTA
        rl = [f"{ie.get('path')} = {_text(ie.get('value'))}" for ie in ies if "rach-LessHO-r18" in f"{ie.get('path')} = {_text(ie.get('value'))}"]
        if any("reconfigurationWithSync" in x for x in rl) and not any("targetNTA" in x for x in rl):
            out.append(_issue("PRE-RACHLESS-NTA", ERROR, mid,
                              f"{mid} 配置了 rach-LessHO-r18 但没有 targetNTA-r18：RRCReconfiguration 带 rach-LessHO 时网络必须配置它（TS 38.331 RACH-LessHO 字段说明）"))
        # 5) NTN 服务小区只支持 per-UE 测量间隙
        per_fr = next((ie for ie in ies if re.search(r"measGapConfig", str(ie.get("path") or ""))
                       and re.search(r"gapFR[12](?!\w)", f"{ie.get('path')} = {_text(ie.get('value'))}")), None)
        if per_fr and v["cells"] and _is_ntn(v["cells"][0]):
            out.append(_issue("PRE-NTN-GAP-UE", ERROR, mid,
                              f"{mid} 在 NTN 服务小区配置 gapFR1 / gapFR2：NTN 服务小区只有 per-UE 测量间隙的要求，应使用 gapUE（TS 38.133 §9.1C.2）"))
        # 6) 两套测量间隙要先确认能力
        gaps = {x for ie in ies for x in re.findall(r"gapToAddModList(?:-r17)?\[(\d+)\]", str(ie.get("path") or ""))}
        if len(gaps) > 1 and "parallelMeasurementGap" not in _text(v["raw"]):
            out.append(_issue("PRE-TWO-GAP-CAP", ERROR, mid,
                              f"{mid} 同时配置两套测量间隙，但没有写 UE 上报 parallelMeasurementGap-r17 = n2 的前提："
                              "NTN 场景的两套间隙以这项能力为条件（TS 38.306、TS 38.133 §9.1C.8），不满足时不能下发"))
    # 7) 广播 SIB25 要在 SIB1 里调度
    names = [str(m.get("message") or "") for m in v["messages"]] + [str(p.get("message") or "") for p in v["procedure"]]
    if any(re.search(r"\bSIB25\b", n) for n in names) and not re.search(
            r"si-SchedulingInfo-v1700|sibType\d*-v1700|schedulingInfoList2-r17", _text([m for m in v["messages"] if "SIB1" in str(m.get("message") or "")])):
        out.append(_issue("PRE-SIB25-SCHED", WARN, "SIB1",
                          "用例广播 SIB25，但没有写 SIB1 的 si-SchedulingInfo-v1700 调度：UE 不会去读 SIB25，后续行为测不到"))
    return out


# 判据里“记录但不计入结论”的检查点以“统计项”开头，不影响其余协议判据
STAT_PREFIX = re.compile(r"^\s*(?:\d+[.、]\s*)?统计项")
_NO_MEAS = re.compile(r"(?:不(?![是受])|未|没有)(?:再)?(?:启动|进行|执行|做|发起|开始)?[^，。；]{0,12}测量(?!间隙|报告|配置|对象|结果)")
_MEAS_OPTIONAL = re.compile(r"distanceThresh|距离门限|t-?Service|覆盖区外|区域外|SIB25|s-NonIntraSearch|s-IntraSearch|SnonIntraSearch|SintraSearch", re.I)


def formal_criteria(v: Dict[str, Any]) -> List[str]:
    """计入 PASS/FAIL 的判据：去掉以“统计项”开头的条目，一条里用分号接在后面的统计项也去掉。"""
    out = []
    for c in v["criteria"]:
        c = re.split(r"[；;]\s*(?=统计项)", c)[0]
        if not STAT_PREFIX.match(c):
            out.append(c)
    return out


def check_criteria(v: Dict[str, Any]) -> List[Dict[str, str]]:
    """判据比规范严，或用没有批准的数值定 PASS/FAIL。"""
    out: List[Dict[str, str]] = []
    whole = _text([v["raw"].get("test_purpose"), v["raw"].get("title"), [m.get("ies") for m in v["messages"]]])
    for c in formal_criteria(v):
        if _NO_MEAS.search(c) and _MEAS_OPTIONAL.search(c + whole) and not re.search(r"不作|不判|不算|允许|可以", c):
            out.append(_issue("CRIT-MEAS-OPTIONAL", WARN, "判据",
                              f"判据“{c[:60]}”把“不测量”当成必须：门限内、t-Service 之前、TN 覆盖区外，规范写的是 UE 可以不测，"
                              "提前测量不违规（TS 38.304 §5.2.4.2、§5.2.4.9）。请改成统计项，只对必须测量的一侧判定"))
        # 整条用例本来就只出统计（性能 / 声明 statistics_only）的不重复提示
        if re.search(r"建议值", c) and v["raw"].get("verdict_mode") != "statistics_only" and v["raw"].get("technique") != "performance":
            out.append(_issue("CRIT-UNAPPROVED", WARN, "判据",
                              f"判据“{c[:60]}”用建议值定 PASS/FAIL：数值没有规范依据或需求方批准时，请拆成功能判据和以“统计项”开头的数值记录"))
    return out


# ---------- 小区引用和消息实例是否齐全 ----------

def check_complete(v: Dict[str, Any]) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    have = {str(c.get("cell_id") or "") for c in v["cells"]}
    if v["cells"]:
        ic = v["raw"].get("initial_conditions") if isinstance(v["raw"].get("initial_conditions"), dict) else {}
        used = _text([ic.get("system_simulator"), v["raw"].get("preconditions") if not ic else "",
                      [[p.get("params"), p.get("expected")] for p in v["procedure"]],
                      [x for pv in v["variations"] for x in pv.get("variants") or []]])
        miss = sorted(set(re.findall(r"(?<![A-Za-z])Cell\d+", used)) - have)
        if miss:
            out.append(_issue("CELL-UNDEFINED", WARN, "configuration.cells",
                              f"步骤、初始条件或扫描项用到 {'、'.join(miss)}，小区配置里没有：请补小区配置，或删掉多余的引用"))
    refs = {str(m.get("msg_id") or "") for m in v["messages"]}
    for p in v["procedure"]:
        params = p.get("params") if isinstance(p.get("params"), dict) else {}
        name = str(p.get("message") or params.get("message") or "")
        # 重配消息没有可用的默认内容：要配什么完全由用例决定
        if str(p.get("actor") or "").upper() == "SS" and name == "RRCReconfiguration" and str(p.get("msg_ref") or "") not in refs:
            out.append(_issue("MSG-NO-CONTENT", WARN, f"步骤 {p.get('step')}",
                              f"步骤 {p.get('step')} 下发 {name}，但没有引用消息内容（msg_ref）：执行方不知道要配置什么，请补消息实例"))
    return out


# ---------- SWEEP：扫描项 ----------

_NUMTOK = re.compile(r"(?<![\w.])(?:ms|s|sf|n|db|dbm|km|m)?(\d+(?:\.\d+)?)(?:\s*(?:ms|s|km|m|db|dbm|khz|mhz|%))?(?![\d.])", re.I)


def _numbers(text: str) -> List[str]:
    return [g for g in _NUMTOK.findall(text or "")]


def _bound_names(v: Dict[str, Any]) -> List[str]:
    names = []
    for m in v["messages"]:
        for ie in m.get("ies") or []:
            if isinstance(ie, dict):
                names.append(re.sub(r"\[\d+\]$", "", str(ie.get("path") or "").split(".")[-1]).lower())
                if ie.get("vary"):
                    names.append(str(ie["vary"]).lower())
    for c in v["cells"]:
        names.extend(str(k).lower() for k in c)
    return names


_OFF = re.compile(r"不携带|不配置|不使能|不带|缺省|关闭|未配置|\bdisabled\b|\babsent\b|\boff\b", re.I)
_ON = re.compile(r"^(?:携带|配置|使能|打开|开启|带|enabled|true|on|supported)$", re.I)


def _check_toggle(where: str, values: List[str], crit: str) -> List[Dict[str, str]]:
    """开 / 关对照：两侧预期相反，判据只写一侧时另一侧会被按同一条判据误判。"""
    off = [x for x in values if _OFF.search(x)]
    on = [x for x in values if x not in off and _ON.match(x.strip())]
    if len(values) != 2 or len(off) != 1 or len(on) != 1:
        return []
    has_on = re.search(r"(?<![不未])(?:使能|开启|打开|对照|enabled|已配置|配置(?:了|时|该))|(?<!不)携带", crit, re.I)
    if has_on:
        return []
    return [_issue("SWEEP-TOGGLE-SYNC", ERROR, where,
                   f"{where} 是开 / 关对照（{off[0]}、{on[0]}），两侧预期相反，但判据没有写“{on[0]}”一侧的预期："
                   "请展开 variants，两侧各写前置和期望")]


def check_sweeps(v: Dict[str, Any]) -> List[Dict[str, str]]:
    out: List[Dict[str, str]] = []
    crit = " ".join(v["criteria"] + [str(p.get("expected") or "") for p in v["procedure"] if p.get("verdict")])
    proc_text = " ".join(_text(p.get("params")) + " " + str(p.get("expected") or "") + " " + str(p.get("action") or "")
                         for p in v["procedure"])
    bound = _bound_names(v)
    names = {str(pv.get("name") or "").strip() for pv in v["variations"]}
    for m in v["messages"]:
        for ie in m.get("ies") or []:
            vary = str(ie.get("vary") or "").strip() if isinstance(ie, dict) else ""
            if vary and vary not in names:
                out.append(_issue("SWEEP-VARY-NAME", WARN, f"{m.get('msg_id', '')} {ie.get('path')}",
                                  f"{m.get('msg_id', '')} {ie.get('path')} 标注随“{vary}”变化，但没有同名扫描项："
                                  "请写成 parameter_variations 里的 name，固定值就去掉标注"))
    for pv in v["variations"]:
        name = str(pv.get("name") or "").strip()
        values = [str(x) for x in pv.get("values") or [] if str(x).strip()]
        variants = [x for x in pv.get("variants") or [] if isinstance(x, dict)]
        if len(values) < 2 or variants:
            continue
        nkey = re.sub(r"-[rv]\d+$", "", name.lower())
        is_field = any(nkey and (b == name.lower() or re.sub(r"-[rv]\d+$", "", b) == nkey) for b in bound)
        where = f"扫描项 {name or '(未命名)'}"
        if not is_field and not any(val in proc_text for val in values) and name.lower() not in proc_text.lower():
            out.append(_issue("SWEEP-UNBOUND", WARN, where,
                              f"{where} 没有绑定到任何消息字段、小区配置或步骤参数：执行方不知道每个取值该改哪里。"
                              "请把 name 对应到 IE 的 vary，或在步骤参数里写明"))
        out.extend(_check_toggle(where, values, crit))
        # 判据只写了其中一部分取值对应的数，其他取值没有自己的预期
        per_val = [(val, [n for n in _numbers(val) if float(n) != 0]) for val in values]
        hit = [val for val, ns in per_val if ns and any(re.search(rf"(?<![\d.]){re.escape(n)}(?![\d.])", crit) for n in ns)]
        miss = [val for val, ns in per_val if ns and val not in hit]
        if hit and miss:
            sev = ERROR if is_field else WARN
            out.append(_issue("SWEEP-CRITERIA-SYNC", sev, where,
                              f"{where} 取值 {'、'.join(values)}，判据 / 期望里只出现了 {'、'.join(hit)} 对应的数值，"
                              f"{'、'.join(miss)} 没有自己的时间计算和预期：要么按取值展开 variants（各自的前置、触发、期望、检查点），"
                              "要么把判据写成随取值推导的表达（如“T/2 内补齐”“T 到期后 STATUS”）"))
    return out


# ---------- 汇总 ----------

def check(obj: Dict[str, Any], *, include: Iterable[str] = ("RF", "MSG", "SWEEP", "PRE", "CRIT")) -> List[Dict[str, str]]:
    v = view(obj)
    inc = set(include)
    out: List[Dict[str, str]] = []
    if "RF" in inc:
        out += check_cells(v["cells"])
        out += check_freq_refs(v)
    if "MSG" in inc:
        out += check_messages(v)
        out += check_meas_refs(v)
    if "SWEEP" in inc:
        out += check_sweeps(v)
    if "PRE" in inc:
        from core import precondition_rules
        out += check_epoch(v)
        out += check_gap(v)
        out += check_ntn(v)
        out += precondition_rules.check(v)
    if "CRIT" in inc:
        out += check_criteria(v)
        out += check_complete(v)
    # 去重（同一小区出现在多条用例里时，单条用例内不重复报）
    seen, uniq = set(), []
    for i in out:
        k = (i["rule"], i["message"])
        if k not in seen:
            seen.add(k)
            uniq.append(i)
    return uniq


def as_text(issue: Dict[str, str]) -> str:
    return f"[{issue['rule']}] {issue['message']}"


def errors(issues: List[Dict[str, str]]) -> List[str]:
    return [as_text(i) for i in issues if i["severity"] == ERROR]


def warnings(issues: List[Dict[str, str]]) -> List[str]:
    return [as_text(i) for i in issues if i["severity"] == WARN]
