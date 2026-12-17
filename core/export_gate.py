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
    fix_vary(item)
    if not item.get("message_configs"):
        _note(item, "open_points", "message_configs 为空：仪表要下发的消息（广播参数等）没有写出，请补齐")
    return {"fixes": [x for x in item.get("export_fixes") or [] if x not in before_fix],
            "open_points": [x for x in item.get("open_points") or [] if x not in before_op]}
