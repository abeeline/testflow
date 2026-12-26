"""跨文件回读比对：同一份设计导出的用例稿（TCD）和可执行用例（协议 JSON / Amarisoft），逐个消息实例比较 IE 树。

按 msg_id 找对应的消息实例（同名消息出现多次时不能按名字对）。IE 比较允许受控变换：
- 路径由 IE 闸门改正（fixed_from → path）；
- 取值由 IE 闸门换算（value_from → value，如 dBm → RSRP-Range 索引）；
- 只改写了路径写法、字段名和取值不变。

剩下的差异分三类：
- misplaced：可执行用例某条消息里的 IE 在源用例里属于另一条消息（消息串入，如 setup 消息里混进了后面 release 消息的 IE）；
- missing：源用例写了、可执行用例里没有；
- changed：同一字段取值不同且没有换算依据。
适配时新增的 IE（源用例没有）记为 added，只作提示。
"""
import re
from typing import Any, Dict, List, Tuple


def _path_key(p: Any) -> str:
    return re.sub(r"\s+", "", str(p or "")).lstrip(".").lower()


def _val_key(v: Any) -> str:
    return re.sub(r"\s+", "", str(v if v is not None else "")).lower()


def _leaf(p: str) -> str:
    return re.sub(r"\[\d+\]$", "", p.split(".")[-1])


def _ie_forms(ie: Dict[str, Any]) -> Tuple[set, set]:
    """一条 IE 可能的（路径集合, 取值集合），含闸门改正前的写法。"""
    paths = {_path_key(ie.get("path"))}
    if ie.get("fixed_from"):
        paths.add(_path_key(ie["fixed_from"]))
    vals = {_val_key(ie.get("value"))}
    if ie.get("value_from") is not None:
        vals.add(_val_key(ie["value_from"]))
    return paths, vals


def _match(ie: Dict[str, Any], pool: List[Dict[str, Any]]) -> Tuple[str, Any]:
    paths, vals = _ie_forms(ie)
    forms = [(other, *_ie_forms(other)) for other in pool]
    # 同一路径可能出现多次（扫描、改正后落到同一父结构），先找取值也相同的
    for other, op, ov in forms:
        if paths & op and vals & ov:
            return "same", other
    for other, op, ov in forms:
        if {_leaf(p) for p in paths} & {_leaf(p) for p in op} and vals & ov:
            return "same", other
    for other, op, _ in forms:
        if _path_key(ie.get("path")) == _path_key(other.get("path")):
            return "changed", other
    return "none", None


def compare_messages(src_msgs: List[Dict[str, Any]], out_msgs: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """src_msgs：TCD message_contents；out_msgs：可执行用例 message_configs。返回差异列表。"""
    src = {str(m.get("msg_id") or ""): m for m in src_msgs or [] if isinstance(m, dict)}
    out = {re.sub(r"-TCD$", "", str(m.get("msg_id") or "")): m for m in out_msgs or [] if isinstance(m, dict)}
    diffs: List[Dict[str, str]] = []

    def add(kind: str, mid: str, text: str) -> None:
        diffs.append({"kind": kind, "msg_id": mid, "message": text})

    for mid, sm in src.items():
        om = out.get(mid)
        s_ies = [i for i in sm.get("ies") or [] if isinstance(i, dict)]
        if om is None:
            if s_ies:
                add("missing", mid, f"消息 {mid} {sm.get('message', '')} 在可执行用例里没有对应的消息实例")
            continue
        o_ies = [i for i in om.get("ies") or [] if isinstance(i, dict)]
        for ie in s_ies:
            kind, other = _match(ie, o_ies)
            if kind == "none":
                add("missing", mid, f"{mid} {sm.get('message', '')} 缺 {ie.get('path')} = {str(ie.get('value'))[:60]}")
            elif kind == "changed":
                add("changed", mid, f"{mid} {ie.get('path')}：用例 {str(ie.get('value'))[:60]}，可执行用例 {str(other.get('value'))[:60]}，没有换算依据")
        for ie in o_ies:
            if _match(ie, s_ies)[0] != "none":
                continue
            home = [k for k, m in src.items() if k != mid and _match(ie, [i for i in m.get("ies") or [] if isinstance(i, dict)])[0] == "same"]
            if home:
                add("misplaced", mid, f"{mid} {om.get('message', '')} 里的 {ie.get('path')} = {str(ie.get('value'))[:60]} "
                                      f"在用例里属于 {'、'.join(home)}，是另一条消息的内容串进来了")
            else:
                add("added", mid, f"{mid} 适配时新增 {ie.get('path')} = {str(ie.get('value'))[:60]}")
    return diffs


def compare_steps(src: Dict[str, Any], out: Dict[str, Any]) -> List[Dict[str, str]]:
    """步骤：序号、角色、动作、消息引用、判定标记；checkpoints 与判定步骤一一对应。"""
    diffs: List[Dict[str, str]] = []
    sp = [p for p in src.get("procedure") or [] if isinstance(p, dict)]
    op = [p for p in out.get("procedure") or [] if isinstance(p, dict)]
    if len(sp) != len(op):
        diffs.append({"kind": "steps", "msg_id": "", "message": f"步骤数不同：用例 {len(sp)}，可执行用例 {len(op)}"})
    for a, b in zip(sp, op):
        for k in ("actor", "action", "message", "msg_ref"):
            # 可执行用例的步骤把消息名放在 params.message
            av, bv = (x.get(k) or (x.get("params") or {}).get(k) or "" for x in (a, b))
            if str(av).strip() != str(bv).strip():
                diffs.append({"kind": "steps", "msg_id": "", "message": f"第 {a.get('step')} 步 {k} 不同：{av} / {bv}"})
        if bool(a.get("verdict")) != bool(b.get("verdict")):
            diffs.append({"kind": "steps", "msg_id": "", "message": f"第 {a.get('step')} 步判定标记不同"})
    if out.get("checkpoints") is not None:
        want = {p.get("step") for p in op if p.get("verdict")}
        have = {c.get("step") for c in out.get("checkpoints") or [] if isinstance(c, dict)}
        if want != have:
            diffs.append({"kind": "steps", "msg_id": "", "message": f"检查点步骤 {sorted(have - want) + sorted(want - have)} 与判定步骤不一致"})
    return diffs


def unexplained(diffs: List[Dict[str, str]]) -> List[Dict[str, str]]:
    return [d for d in diffs if d["kind"] in ("misplaced", "missing", "changed", "steps")]
