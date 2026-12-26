"""需求澄清的结论有没有真正落到用例里。

澄清把不存在的字段改名、删除或换了位置之后，已经生成的用例可能还写着旧字段，或者没有一条用例配置了新字段。
只看“原文里的取值出现过”会把这两种情况都算成已覆盖，所以按 IE 重新核对：

- stale：用例的消息 IE、判据或步骤里还在用已被澄清否定的字段名（逐条用例）；
- gaps：澄清结论里点名的新字段，该需求的任何一条用例都没有配置（按需求）。说明文字、待确认项里提到不算配置。
"""
import re
from typing import Any, Dict, List

from core import asn1_paths as A
from core.design_rules import _text

_TOKEN = re.compile(r"(?<![A-Za-z0-9\-])[a-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*-[rv]\d{2,4}(?![A-Za-z0-9\-])")
_REVIEW_NOTE = re.compile(r"（TestFlow 按.*$", re.S)
RESOLVED = ("resolved_by_spec", "resolved_by_owner")


def ie_text(obj: Dict[str, Any]) -> str:
    """一条用例 / 可执行用例里真正会下发或配置的内容（不含说明、判据、待确认项）。"""
    parts = []
    for m in obj.get("message_contents") or obj.get("message_configs") or []:
        for ie in (m.get("ies") or []) if isinstance(m, dict) else []:
            if isinstance(ie, dict):
                parts.append(f"{ie.get('path')} = {_text(ie.get('value'))}")
                if ie.get("vary"):  # 扫描值也会下发
                    parts.append(_text(ie.get("vary")))
    for k in ("configuration", "cell_config", "core_config", "ue_config", "test_parameters", "key_parameters"):
        parts.append(_text(obj.get(k)))
    for p in obj.get("procedure") or []:
        if isinstance(p, dict):
            parts.append(_text(p.get("params")))
    return "\n".join(parts)


def has_field(name: str, text: str) -> bool:
    return re.search(r"(?<![A-Za-z0-9\-])" + re.escape(name) + r"(?![A-Za-z0-9\-])", text) is not None


def replacements(spec: Dict[str, Any]) -> List[Dict[str, Any]]:
    """已有结论的澄清 → {id, req_id, old, new[]}。old 是规范里不存在、已被否定的字段；new 是结论里点名且规范里有的字段。"""
    out = []
    for it in ((spec or {}).get("clarifications") or {}).get("items") or []:
        if it.get("status") not in RESOLVED:
            continue
        old = str(it.get("field") or "")
        text = _REVIEW_NOTE.sub("", str(it.get("resolution") or ""))
        new = [t for t in dict.fromkeys(_TOKEN.findall(text)) if t != old and A.field_exists(t)]
        if not old or A.field_exists(old):
            old = ""
        if old or new:
            out.append({"id": it.get("id", ""), "req_id": str(it.get("req_id") or ""), "old": old, "new": new,
                        "by": it.get("status")})
    return out


def check(spec: Dict[str, Any], tcs: List[Dict[str, Any]]) -> Dict[str, Any]:
    by_req: Dict[str, List[Dict[str, Any]]] = {}
    for tc in tcs or []:
        for r in (tc.get("trace") or {}).get("req_ids") or []:
            by_req.setdefault(str(r), []).append(tc)
    stale: Dict[str, List[str]] = {}
    gaps: List[Dict[str, Any]] = []
    covered: List[Dict[str, Any]] = []
    cache: Dict[str, str] = {}

    def all_configs() -> Dict[str, str]:
        if not cache:
            cache.update({str(tc.get("tc_id", "")): ie_text(tc) for tc in tcs or []})
        return cache

    for rep in replacements(spec):
        mine = by_req.get(rep["req_id"]) or []
        configs = {tc.get("tc_id", ""): ie_text(tc) for tc in mine}
        if rep["old"]:
            for tc in mine:
                used = configs[tc.get("tc_id", "")]
                if _TOKEN.fullmatch(rep["old"]):  # 不带版本后缀的名字在判据里多半只是简称，不算误用
                    used += "\n" + _text([tc.get("pass_fail"), [
                        p.get("expected") for p in tc.get("procedure") or [] if isinstance(p, dict)]])
                if has_field(rep["old"], used):
                    stale.setdefault(tc.get("tc_id", ""), []).append(
                        f"{rep['id']} 已确认 {rep['old']} 不是规范字段，用例还在使用"
                        + (f"，应改用 {'、'.join(rep['new'])}" if rep["new"] else "，应删除相关配置和预期"))
        # 只对需求方改了字段的澄清查缺口：规范直接定的写法由 IE 闸门逐条核对
        if rep["by"] == "resolved_by_owner" and mine:
            missing = [f for f in rep["new"] if not any(has_field(f, t) for t in configs.values())]
            elsewhere = {f: sorted(i for i, t in all_configs().items() if has_field(f, t)) for f in missing}
            elsewhere = {f: ids for f, ids in elsewhere.items() if ids}
            for f, ids in elsewhere.items():
                covered.append({"req_id": rep["req_id"], "clarification": rep["id"], "field": f, "tc_ids": ids,
                                "message": f"{rep['req_id']} 的澄清 {rep['id']} 点名的 {f} 由其他需求的用例 {'、'.join(ids[:6])} 下发"})
            missing = [f for f in missing if f not in elsewhere]
            if missing:
                gaps.append({"req_id": rep["req_id"], "clarification": rep["id"], "fields": missing,
                             "tc_ids": [tc.get("tc_id", "") for tc in mine],
                             "message": f"{rep['req_id']} 的澄清 {rep['id']} 确定用 {'、'.join(missing)}，但没有一条用例把它写进消息 IE 或配置，不能算已覆盖"})
    return {"stale": stale, "gaps": gaps, "covered_elsewhere": covered}
