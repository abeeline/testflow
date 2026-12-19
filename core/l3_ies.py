"""不在 TS 38.331 里的消息：NAS（TS 24.501）和 MAC CE（TS 38.321）的 IE 核对。

38.331 的 ASN.1 闸门（core/ie_gate.py）对这些消息原来一律记 unchecked，于是“卫星 NG-RAN 不允许指示 = 置位”
这种中文描述可以一路流到仪表侧。这里补两类确定性检查：

NAS（TS 24.501 §8.2 消息内容表，下面列了 NTN 设计稿常用的 5GMM 消息）：
- IE 名必须是该消息表里的 IE 名（大小写、引号写法不敏感）；中文 / 自然语言当 IE 名直接报错；
- 写成 IE 类型名的（如 “5GS tracking area identity list”，消息里的 IE 名是 “TAI list”）自动改成 IE 名；
- 已知的中文写法按 TS 38.523-1 的标准消息内容表改成标准 IE 和取值（见 _NAS_ALIASES，每条都写了出处）。
- 消息表外的消息不核对（unchecked），不猜。

MAC CE（TS 38.321 §6.2.1 LCID / eLCID 表，core/asn1/mac_lcid_table.json，由 scripts/build_mac_lcid_table.py 从规范库生成）：
- “MAC subheader.LCID / eLCID” 取值必须与表里该 MAC CE 的编码一致，不一致按表改正并记 fixed_from / value_from。

返回值与 ie_gate.check_ie 相同：{"status": ok|fixed|warning|error|unchecked, ...}；None 表示不归这里管。
"""
import difflib
import json
import os
import re
from functools import lru_cache
from typing import Any, Dict, List, Optional

_HEADER = [
    "Extended protocol discriminator", "Security header type", "Spare half octet",
]

# TS 24.501 §8.2 各消息的 IE 名（Rel-18）。只收设计稿里用得到的 5GMM 消息；表外消息不核对。
NAS_MESSAGES: Dict[str, List[str]] = {
    "REGISTRATION REQUEST": [
        "Registration request message identity", "5GS registration type", "ngKSI", "5GS mobile identity",
        "Non-current native NAS key set identifier", "5GMM capability", "UE security capability", "Requested NSSAI",
        "Last visited registered TAI", "S1 UE network capability", "Uplink data status", "PDU session status",
        "MICO indication", "UE status", "Additional GUTI", "Allowed PDU session status", "UE's usage setting",
        "Requested DRX parameters", "EPS NAS message container", "LADN indication", "Payload container type",
        "Payload container", "Network slicing indication", "5GS update type", "Mobile station classmark 2",
        "Supported codecs", "NAS message container", "EPS bearer context status", "Requested extended DRX parameters",
        "T3324 value", "UE radio capability ID", "Requested mapped NSSAI", "Additional information requested",
        "Requested WUS assistance information", "N5GC indication", "Requested NB-N1 mode DRX parameters",
        "UE request type", "Paging restriction", "Service-level-AA container", "NID",
        "MS determined PLMN with disaster condition", "Requested PEIPS assistance information",
        "Requested T3512 value", "Unavailability information",
    ],
    "REGISTRATION ACCEPT": [
        "Registration accept message identity", "5GS registration result", "5G-GUTI", "Equivalent PLMNs", "TAI list",
        "Allowed NSSAI", "Rejected NSSAI", "Configured NSSAI", "5GS network feature support", "PDU session status",
        "PDU session reactivation result", "PDU session reactivation result error cause", "LADN information",
        "MICO indication", "Network slicing indication", "Service area list", "T3512 value",
        "Non-3GPP de-registration timer value", "T3502 value", "Emergency number list",
        "Extended emergency number list", "SOR transparent container", "EAP message", "NSSAI inclusion mode",
        "Operator-defined access category definitions", "Negotiated DRX parameters", "Non-3GPP NW policies",
        "EPS bearer context status", "Negotiated extended DRX parameters", "T3447 value", "T3448 value",
        "T3324 value", "UE radio capability ID", "UE radio capability ID deletion indication", "Pending NSSAI",
        "Ciphering key data", "CAG information list", "Truncated 5G-S-TMSI configuration",
        "Negotiated WUS assistance information", "Negotiated NB-N1 mode DRX parameters", "Extended rejected NSSAI",
        "Service-level-AA container", "Negotiated PEIPS assistance information", "5GS additional request result",
        "NSSRG information", "Disaster roaming wait range", "Disaster return wait range",
        "List of PLMNs to be used in disaster condition",
        'Forbidden TAI(s) for the list of "5GS forbidden tracking areas for roaming"',
        'Forbidden TAI(s) for the list of "5GS forbidden tracking areas for regional provision of service"',
        "Extended CAG information list", "NSAG information", "Equivalent SNPNs", "NID", "RAN timing synchronization",
        "Alternative NSSAI", "Maximum time offset", "Unavailability configuration",
    ],
    "REGISTRATION COMPLETE": ["Registration complete message identity", "SOR transparent container"],
    "REGISTRATION REJECT": [
        "Registration reject message identity", "5GMM cause", "T3346 value", "T3502 value", "EAP message",
        "Rejected NSSAI", "CAG information list", "Extended rejected NSSAI", "Disaster return wait range",
        "Extended CAG information list", "Lower bound timer value",
        'Forbidden TAI(s) for the list of "5GS forbidden tracking areas for roaming"',
        'Forbidden TAI(s) for the list of "5GS forbidden tracking areas for regional provision of service"',
        "N3IWF identifier", "TNAN information", "Extended 5GMM cause",
    ],
    "SERVICE REQUEST": [
        "Service request message identity", "ngKSI", "Service type", "5G-S-TMSI", "Uplink data status",
        "PDU session status", "Allowed PDU session status", "NAS message container", "UE request type",
        "Paging restriction",
    ],
    "SERVICE ACCEPT": [
        "Service accept message identity", "PDU session status", "PDU session reactivation result",
        "PDU session reactivation result error cause", "EAP message", "T3448 value", "5GS additional request result",
        'Forbidden TAI(s) for the list of "5GS forbidden tracking areas for roaming"',
        'Forbidden TAI(s) for the list of "5GS forbidden tracking areas for regional provision of service"',
    ],
    "SERVICE REJECT": [
        "Service reject message identity", "5GMM cause", "PDU session status", "T3346 value", "EAP message",
        "T3448 value", "CAG information list", "Disaster return wait range", "Extended CAG information list",
        "Lower bound timer value",
        'Forbidden TAI(s) for the list of "5GS forbidden tracking areas for roaming"',
        'Forbidden TAI(s) for the list of "5GS forbidden tracking areas for regional provision of service"',
        "Extended 5GMM cause",
    ],
    "DEREGISTRATION REQUEST": [  # UE originating 与 UE terminated 合并：两者 IE 名不冲突
        "De-registration request message identity", "De-registration type", "ngKSI", "5GS mobile identity",
        "5GMM cause", "T3346 value", "Rejected NSSAI", "CAG information list", "Extended rejected NSSAI",
        "Disaster return wait range", "Extended CAG information list", "Lower bound timer value",
        'Forbidden TAI(s) for the list of "5GS forbidden tracking areas for roaming"',
        'Forbidden TAI(s) for the list of "5GS forbidden tracking areas for regional provision of service"',
        "Unavailability information",
    ],
    "DEREGISTRATION ACCEPT": ["De-registration accept message identity"],
    "CONFIGURATION UPDATE COMMAND": [
        "Configuration update command message identity", "Configuration update indication", "5G-GUTI", "TAI list",
        "Allowed NSSAI", "Service area list", "Full name for network", "Short name for network",
        "Local time zone", "Universal time and local time zone", "Network daylight saving time",
        "LADN information", "MICO indication", "Network slicing indication", "Configured NSSAI", "Rejected NSSAI",
        "Operator-defined access category definitions", "SMS indication", "T3447 value", "CAG information list",
        "UE radio capability ID", "UE radio capability ID deletion indication", "5GS registration result",
        "Truncated 5G-S-TMSI configuration", "Additional configuration indication", "Extended rejected NSSAI",
        "Service-level-AA container", "NSSRG information", "Disaster roaming wait range",
        "Disaster return wait range", "List of PLMNs to be used in disaster condition", "Extended CAG information list",
        "Updated PEIPS assistance information", "NSAG information", "Priority indicator", "RAN timing synchronization",
        "Extended rejected NSSAI", "Alternative NSSAI", "Maximum time offset",
    ],
}

# IE 类型名（24.501 §9.11）→ 消息里的 IE 名
_TYPE_TO_IE = {
    "5GS tracking area identity list": "TAI list",
    "5GMM cause value": "5GMM cause",
    "5GS tracking area identity": "Last visited registered TAI",
    "GPRS timer 3": "T3512 value",
}

# 已知的中文 / 自然语言写法 → 标准 IE 和取值。每条写出处，只收规范里有明确标准取值的。
_NAS_ALIASES = [
    {
        "pattern": re.compile(r"卫星.*(NG-?RAN)?.*不允许|satellite\s*NG-?RAN\s*not\s*allowed", re.I),
        "messages": {"REGISTRATION REJECT", "SERVICE REJECT"},
        "ie": "Extended 5GMM cause",
        "value": "'00000001'B",
        "source": "TS 24.501 §9.11.3.75 / TS 38.523-1 Table 9.4.1.4.3.3-3：Satellite NG-RAN not allowed in PLMN",
    },
]

_CJK = re.compile(r"[\u3400-\u9fff\uff00-\uffef]")
_QUOTES = str.maketrans({"“": '"', "”": '"', "’": "'", "‘": "'", "（": "(", "）": ")"})


def _key(name: str) -> str:
    """比较用的键：大小写、空格、连字符/下划线不敏感（5GMMCause、5gmm_cause 都等于 “5GMM cause”）。"""
    return re.sub(r"[\s\-_]+", "", str(name or "").translate(_QUOTES)).lower()


def nas_message(name: str) -> Optional[str]:
    """消息名归一：RegistrationReject / registration reject / [REGISTRATION REJECT] → REGISTRATION REJECT。"""
    raw = re.sub(r"[\[\]]", "", str(name or "")).strip()
    raw = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", raw)  # CamelCase → 空格
    raw = re.sub(r"\bDe-?registration\b", "DEREGISTRATION", raw, flags=re.I)
    k = re.sub(r"\s+", " ", raw).upper()
    return k if k in NAS_MESSAGES else None


@lru_cache(maxsize=1)
def _mac_table() -> Dict[str, Any]:
    path = os.path.join(os.path.dirname(__file__), "asn1", "mac_lcid_table.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"source": "", "entries": []}


def mac_table_source() -> str:
    return str(_mac_table().get("source") or "")


def mac_ce(name: str) -> Optional[Dict[str, Any]]:
    """“Differential Koffset MAC CE” → 38.321 表里的条目。"""
    if not is_mac_ce(name):
        return None
    raw = re.sub(r"\s*MAC\s*CE\s*$", "", str(name or ""), flags=re.I).strip()
    k = _key(raw)
    for e in _mac_table().get("entries") or []:
        if _key(e["name"]) == k:
            return e
    return None


def is_mac_ce(name: str) -> bool:
    return bool(re.search(r"\bMAC\s*CE\b", str(name or ""), re.I))


def _check_nas(message: str, ie: Dict[str, Any]) -> Dict[str, Any]:
    names = NAS_MESSAGES[message]
    allowed = {_key(n): n for n in _HEADER + names}
    path = str(ie.get("path") or "").strip()
    k = _key(path)
    if k in allowed:
        if allowed[k] != path:
            ie.setdefault("fixed_from", path)
            ie["path"] = allowed[k]
            return {"status": "fixed", "note": f"按 TS 24.501 {message} 消息表统一 IE 名写法"}
        return {"status": "ok"}
    for alias in _NAS_ALIASES:
        if message in alias["messages"] and alias["pattern"].search(path):
            ie.setdefault("fixed_from", path)
            ie.setdefault("value_from", ie.get("value"))
            ie["path"], ie["value"] = alias["ie"], alias["value"]
            return {"status": "fixed", "note": f"按 {alias['source']} 改为标准 IE 和取值"}
    t = {_key(a): b for a, b in _TYPE_TO_IE.items()}.get(k)
    if t and _key(t) in allowed:
        ie.setdefault("fixed_from", path)
        ie["path"] = t
        return {"status": "fixed", "note": f"“{path}”是 IE 类型名，{message} 里的 IE 名是 “{t}”（TS 24.501 §8.2）"}
    sugg = difflib.get_close_matches(k, list(allowed), n=3, cutoff=0.75)
    issue = (f"NAS IE 名不能写中文或说明文字：{path}" if _CJK.search(path)
             else f"TS 24.501 {message} 里没有 IE “{path}”")
    out: Dict[str, Any] = {"status": "error", "issues": [issue]}
    if sugg:
        out["suggestions"] = [allowed[s] for s in sugg]
    return out


_LCID_PATH = re.compile(r"^(?:MAC\s*sub-?header\.)?(e?LCID)$", re.I)


def _int(value: Any) -> Optional[int]:
    m = re.match(r"^\s*(\d+)\s*$", str(value if value is not None else ""))
    return int(m.group(1)) if m else None


def _check_mac(message: str, ie: Dict[str, Any]) -> Dict[str, Any]:
    entry = mac_ce(message)
    path = str(ie.get("path") or "").strip()
    m = _LCID_PATH.match(path)
    if not m:
        if _CJK.search(path):
            return {"status": "error", "issues": [f"MAC CE 字段名不能写中文：{path}"]}
        return {"status": "unchecked"}
    if not entry:
        return {"status": "warning", "issues": [f"TS 38.321 §6.2.1 LCID 表里没有 MAC CE “{message}”，LCID 未核对"]}
    field = m.group(1).lower()
    want = entry.get("elcid") if field == "elcid" else entry.get("lcid")
    src = f"{entry['table']}（{_mac_table().get('source', 'TS 38.321')}）"
    if want is None:
        return {"status": "error", "issues": [f"{message} 不用 eLCID（{src}：LCID={entry.get('lcid')}）"]}
    got = _int(ie.get("value"))
    if got == want:
        return {"status": "ok"}
    ie.setdefault("value_from", ie.get("value"))
    ie["value"] = want
    return {"status": "fixed", "note": f"{message} 的 {m.group(1)} 按 {src} 应为 {want}"}


def check(message: str, ie: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """NAS / MAC CE 消息的 IE 核对；不归这里管的消息返回 None。"""
    nas = nas_message(message)
    if nas:
        return _check_nas(nas, ie)
    if is_mac_ce(message):
        return _check_mac(message, ie)
    return None
