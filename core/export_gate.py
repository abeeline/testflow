"""协议仪表（CMX500 等）可执行用例的导出闸门：结构契约，确定性检查，能定的直接改，定不了的写 open_points。

和 ie_gate（IE 路径 / 取值按规范核对）互补，这里管“下游 Agent 能不能机读”：
1. cell_config 统一成 {"cells": [...]}：单小区平铺写法包成一个元素；
   中文 / 非 ASCII 键名不当字段名，挪进该层的 notes[{label, value}]；
   TDD 小区 ul_arfcn 缺省时等于 dl_arfcn；dl_arfcn 也没有的不猜，写 open_points。
2. ies[].vary 必须等于 parameter_variations[].name：
   - 只有一个扫描项、或 vary 里列的取值正好是某个扫描项的取值 → 改成该扫描项的名字；
   - vary 写成 “A / B / C” 取值列表、又没有对应扫描项 → 按这些取值新建扫描项（name 用 IE 字段名），vary 指向它；
   - 其余情况写 open_points。
3. message_configs 为空、或 msg_id 没被任何步骤引用 → open_points（后者 ie_gate.unreferenced_messages 已在查）。
4. 汇总 TESTER 侧动作（tester_actions），下游按实验室的 DUT 钩子（ADB / AT / GNSS 模拟器）映射。
5. NTN 小区带星历 / 信道场景描述（orbit_profile / channel_profile）。设计稿只描述场景（轨道类型、高度、波束、上行同步参考点、
   信道模型、强弱场），完整轨道根数和衰落参数用仪表的 3GPP 预置 / 默认配置；判定依赖具体数值时才写 explicit，并写 explicit_reason。
   - 没写 orbit_profile 的，从小区的 satellite 说明里确定性提取（LEO-600 / GEO、准地面固定、参考点在卫星…），提取不出轨道类型的写 open_points；
   - 没写 channel_profile 的，按仪表典型配置补 AWGN + 多普勒/时延按星历自动，强弱场按 ssb_rsrp_dbm 判断，source 标明是默认值；
   - explicit 里写了数值却没有 explicit_reason 的写 open_points。

所有改动记在 item["export_fixes"]，便于审阅。
"""
import re
from typing import Any, Dict, List, Optional

_NON_ASCII = re.compile(r"[^\x00-\x7f]")
_LIST_SEP = re.compile(r"\s*(?:/|、|,|，|\|)\s*")


def _note(item: Dict[str, Any], key: str, text: str) -> None:
    lst = item.setdefault(key, [])
    if text not in lst:
        lst.append(text)


def _ascii_keys(obj: Dict[str, Any], where: str, item: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    notes = list(obj.get("notes") or []) if isinstance(obj.get("notes"), list) else []
    for k, v in obj.items():
        if k == "notes" and isinstance(v, list):
            continue
        if _NON_ASCII.search(str(k)):
            notes.append({"label": str(k), "value": v})
            _note(item, "export_fixes", f"{where} 的中文键 “{k}” 挪进 notes（字段名只用 ASCII）")
        else:
            out[k] = v
    if notes:
        out["notes"] = notes
    return out


NTN_BANDS = {"n252", "n253", "n254", "n255", "n256", "n510", "n511", "n512"}
ORBITS = ("LEO", "MEO", "GEO", "GSO", "HEO")
ORBIT_SCENARIO_REF = "TS 38.508-1 §6.3.4（NTN 卫星场景）/ 仪表 3GPP 预置"
WEAK_RSRP_DBM = -110


def is_ntn_cell(cell: Dict[str, Any]) -> bool:
    if str(cell.get("rat") or "").upper() in ("NR_NTN", "NTN", "IOT_NTN", "NB-IOT_NTN"):
        return True
    if str(cell.get("band") or "").lower() in NTN_BANDS:
        return True
    return bool(cell.get("orbit_profile"))


def orbit_from_text(text: str) -> Dict[str, Any]:
    """从 “LEO-600 透明转发，准地面固定波束” 这类说明里提取场景描述；提取不出的字段不写。"""
    t = str(text or "")
    out: Dict[str, Any] = {}
    m = re.search(r"(?<![A-Za-z])(" + "|".join(ORBITS) + r")(?![A-Za-z])(?:\s*[-‑]?\s*(\d{3,5}))?", t, re.I)
    if m:
        out["orbit"] = m.group(1).upper()
        if m.group(2):
            out["altitude_km"] = int(m.group(2))
        elif out["orbit"] == "GEO":
            out["altitude_km"] = 35786
    if re.search(r"准地面固定|quasi[-\s]?earth[-\s]?fixed", t, re.I):
        out["beam"] = "quasi_earth_fixed"
    elif re.search(r"地面移动|earth[-\s]?moving", t, re.I):
        out["beam"] = "earth_moving"
    if re.search(r"参考点在网关|参考点.*gateway|馈电链路.*UE.*补偿", t, re.I):
        out["ul_sync_ref"] = "gateway"
    elif re.search(r"参考点在卫星|参考点.*satellite", t, re.I):
        out["ul_sync_ref"] = "satellite"
    if re.search(r"透明|transparent", t, re.I):
        out["payload"] = "transparent"
    elif re.search(r"再生|regenerative", t, re.I):
        out["payload"] = "regenerative"
    return out


def ensure_ntn_profiles(item: Dict[str, Any]) -> None:
    for i, cell in enumerate(((item.get("cell_config") or {}).get("cells") or [])):
        if not isinstance(cell, dict) or not is_ntn_cell(cell):
            continue
        label = cell.get("cell_id") or f"cells[{i}]"
        op = cell.get("orbit_profile")
        if not isinstance(op, dict) or not op.get("orbit"):
            derived = orbit_from_text(cell.get("satellite") or "")
            op = {**(op if isinstance(op, dict) else {}), **derived}
            if derived:
                op.setdefault("scenario_ref", ORBIT_SCENARIO_REF)
                op.setdefault("description", cell.get("satellite"))
                op["source"] = "export_gate: 由 satellite 说明提取"
                cell["orbit_profile"] = op
                _note(item, "export_fixes", f"{label} 按 satellite 说明补 orbit_profile（{op.get('orbit')}{'-' + str(op['altitude_km']) if op.get('altitude_km') else ''}）")
            if not op.get("orbit"):
                _note(item, "open_points", f"{label} 是 NTN 小区，但星历场景没写轨道类型：请在 orbit_profile 写 orbit（LEO/MEO/GEO）、altitude_km、beam、ul_sync_ref")
        cp = cell.get("channel_profile")
        if not isinstance(cp, dict) or not cp.get("model"):
            rsrp = cell.get("ssb_rsrp_dbm")
            weak = isinstance(rsrp, (int, float)) and rsrp <= WEAK_RSRP_DBM
            cell["channel_profile"] = {**(cp if isinstance(cp, dict) else {}), "model": "AWGN",
                                       "level": "weak" if weak else "nominal", "doppler_delay": "ephemeris_auto",
                                       "source": "export_gate 默认：仪表典型配置（AWGN，多普勒/时延按星历自动）"}
            _note(item, "export_fixes", f"{label} 未写 channel_profile，按仪表典型配置补 AWGN / {'弱场' if weak else '强场'}")
        for key in ("orbit_profile", "channel_profile"):
            prof = cell.get(key)
            if isinstance(prof, dict) and prof.get("explicit") and not str(prof.get("explicit_reason") or "").strip():
                _note(item, "open_points", f"{label} 的 {key}.explicit 写了具体数值但没写 explicit_reason（判定依赖它的原因），请补上或删掉、改用仪表预置")


def normalize_cell_config(item: Dict[str, Any]) -> None:
    cc = item.get("cell_config")
    if cc is None or cc == {}:
        return
    if isinstance(cc, list):
        cc = {"cells": cc}
    if not isinstance(cc, dict):
        _note(item, "open_points", "cell_config 不是对象，无法机读，请按 {cells: [...]} 填写")
        return
    if not isinstance(cc.get("cells"), list):
        shared = {k: v for k, v in cc.items() if k == "notes"}
        cell = {k: v for k, v in cc.items() if k != "notes"}
        cc = {"cells": [cell], **shared}
        _note(item, "export_fixes", "cell_config 单小区平铺写法改为 {cells: [...]}")
    cells = []
    for i, cell in enumerate(cc["cells"]):
        if not isinstance(cell, dict):
            continue
        cell = _ascii_keys(cell, f"cell_config.cells[{i}]", item)
        label = cell.get("cell_id") or f"cells[{i}]"
        if str(cell.get("duplex") or "").upper() == "TDD":
            if cell.get("dl_arfcn") not in (None, "") and cell.get("ul_arfcn") in (None, ""):
                cell["ul_arfcn"] = cell["dl_arfcn"]
                _note(item, "export_fixes", f"{label} 为 TDD，ul_arfcn 按 dl_arfcn 补上")
            elif cell.get("dl_arfcn") in (None, ""):
                _note(item, "open_points", f"{label} 为 TDD 小区但缺 dl_arfcn / ul_arfcn（只有 ssb_arfcn 不能推出载波中心频点），请补齐")
        cells.append(cell)
    rest = _ascii_keys({k: v for k, v in cc.items() if k != "cells"}, "cell_config", item)
    item["cell_config"] = {"cells": cells, **rest}


def _values_of(pv: Dict[str, Any]) -> List[str]:
    vals = pv.get("values")
    if not isinstance(vals, list):
        vals = [v.get("value") for v in pv.get("variants") or [] if isinstance(v, dict)]
    return [str(v).strip() for v in vals if v not in (None, "")]


def _leaf(path: str) -> str:
    leaf = re.split(r"\.", str(path or ""))[-1]
    return re.sub(r"\[[^\]]*\]$", "", leaf) or str(path or "")


def fix_vary(item: Dict[str, Any]) -> None:
    pvs = [p for p in item.get("parameter_variations") or [] if isinstance(p, dict)]
    item["parameter_variations"] = pvs
    for m in item.get("message_configs") or []:
        for ie in (m.get("ies") or []) if isinstance(m, dict) else []:
            vary = str(ie.get("vary") or "").strip() if isinstance(ie, dict) else ""
            if not vary:
                continue
            names = [str(p.get("name") or "") for p in pvs]
            if vary in names:
                continue
            parts = [x for x in _LIST_SEP.split(vary) if x]
            target: Optional[str] = None
            if len(parts) > 1:
                hits = [p for p in pvs if set(parts) <= set(_values_of(p))]
                target = str(hits[0]["name"]) if len(hits) == 1 else None
            if target is None and len(pvs) == 1:
                target = str(pvs[0].get("name") or "")
            if target:
                ie["vary"] = target
                _note(item, "export_fixes", f"{m.get('msg_id', '')} {ie.get('path')} 的 vary “{vary}” 改为扫描项名 “{target}”")
                continue
            if len(parts) > 1 and not pvs:
                name = _leaf(ie.get("path"))
                pvs.append({"name": name, "values": parts, "source": "export_gate: 由 ies[].vary 取值列表生成"})
                ie["vary"] = name
                _note(item, "export_fixes", f"{m.get('msg_id', '')} {ie.get('path')} 的 vary 取值 {parts} 生成扫描项 “{name}”")
                continue
            _note(item, "open_points", f"{m.get('msg_id', '')} {ie.get('path')} 的 vary “{vary}” 没有对应的 parameter_variations[].name，请补扫描项或改正")


def fix_vary_case(tc: Dict[str, Any]) -> List[str]:
    """用例稿（message_contents）按导出同一套口径把 ies[].vary 改成扫描项名，Excel 和 JSON 就不会各写各的。
    只改名字能唯一确定的，对不上的留给设计规则 SWEEP-VARY-NAME 提示。"""
    probe = {"message_configs": tc.get("message_contents") or [], "parameter_variations": list(tc.get("parameter_variations") or [])}
    fix_vary(probe)
    tc["parameter_variations"] = probe["parameter_variations"]
    return probe.get("export_fixes") or []


def tester_actions(items: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for it in items:
        for s in it.get("procedure") or []:
            if isinstance(s, dict) and str(s.get("actor") or "").upper() == "TESTER" and s.get("action"):
                a = str(s["action"])
                e = out.setdefault(a, {"count": 0, "cases": []})
                e["count"] += 1
                cid = it.get("case_id") or it.get("source_tc_id")
                if cid and cid not in e["cases"]:
                    e["cases"].append(cid)
    return out


def gate_protocol_item(item: Dict[str, Any]) -> Dict[str, List[str]]:
    """就地整理一条协议仪表用例，返回 {fixes, open_points}（本次新增的）。"""
    before_fix = list(item.get("export_fixes") or [])
    before_op = list(item.get("open_points") or [])
    normalize_cell_config(item)
    ensure_ntn_profiles(item)
    fix_vary(item)
    if not item.get("message_configs"):
        _note(item, "open_points", "message_configs 为空：仪表要下发的消息（广播参数等）没有写出，请补齐")
    return {"fixes": [x for x in item.get("export_fixes") or [] if x not in before_fix],
            "open_points": [x for x in item.get("open_points") or [] if x not in before_op]}
