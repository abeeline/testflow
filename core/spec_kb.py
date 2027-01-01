"""用 3GPP 规范库（MCP：lookup_asn1 / search_clauses，见 utils/mcp_kb.py）补充核对 IE 闸门报错的 IE。

离线 ASN.1 树（core/asn1，pycrate 编译，Rel-18）做逐级核对，确定、可复现；规范库是最新版（如 TS 38.331 v19.4.0），
这里只在离线核对报错时再问一次，不替代离线核对：

1. 字段“不存在”的：沿路径找到最后一个合法的父节点，取它的 ASN.1 类型名，到规范库里取该类型的最新定义：
   - 定义里有这个字段 → 离线树版本旧没收录（如 -r19 字段），降为 warning，写明规范库版本；
   - 定义里也没有 → 确认规范里没有，结论里写上规范库版本作为依据（仍是 error）。
2. 取值类型不对的（BIT STRING 写成列表等）：到 TS 38.523-1 / 38.508-1 里检索这个字段的标准取值示例，附在结论里，
   给需求方 / 返工参考（不自动改值）。

规范库没配、或不是 3GPP 规范库（没有 lookup_asn1 工具）时什么都不做。
"""
import re
from typing import Any, Dict, List, Optional

from core import asn1_paths as A
from utils import mcp_kb

_MISSING = re.compile(r"没有字段|不存在|没有该字段|里没有|not found|unknown field", re.I)
_VALUE = re.compile(r"BIT STRING|位串|枚举|ENUMERATED|INTEGER|范围", re.I)


class SpecKB:
    def __init__(self, mcp_url: str, timeout: int = 60):
        self.url = mcp_url
        self.timeout = timeout
        self.enabled = mcp_kb.kb_ready(mcp_url) and mcp_kb.has_tool(mcp_url, "lookup_asn1", timeout)
        self._defs: Dict[str, Optional[Dict[str, Any]]] = {}
        self._examples: Dict[str, List[str]] = {}

    def definition(self, type_name: str) -> Optional[Dict[str, Any]]:
        if type_name in self._defs:
            return self._defs[type_name]
        out = None
        try:
            res = mcp_kb.call_tool(self.url, "lookup_asn1",
                                   {"ie_name": type_name, "spec_id": "38.331", "expand_depth": 0}, self.timeout)
            for d in (res.get("definitions") or []) if isinstance(res, dict) else []:
                if str(d.get("ie_name") or "").lower() == type_name.lower():
                    out = d
                    break
        except Exception:
            out = None
        self._defs[type_name] = out
        return out

    def examples(self, field: str, limit: int = 3) -> List[str]:
        if field in self._examples:
            return self._examples[field]
        lines: List[str] = []
        try:
            res = mcp_kb.call_tool(self.url, "search_clauses",
                                   {"query": field, "spec_id": "38.523-1", "top_k": 5}, self.timeout)
            for r in (res.get("results") or []) if isinstance(res, dict) else []:
                for row in str(r.get("snippet") or "").splitlines():
                    if field in row and "|" in row:
                        cells = [c.strip() for c in row.strip().strip("|").split("|")]
                        if len(cells) >= 2 and cells[1]:
                            text = f"TS {r.get('spec_id')} {r.get('version', '')} §{r.get('clause')}：{cells[1]}"
                            if len(cells) > 2 and cells[2]:
                                text += f"（{cells[2]}）"
                            if text not in lines:
                                lines.append(text)
                if len(lines) >= limit:
                    break
        except Exception:
            lines = []
        self._examples[field] = lines[:limit]
        return self._examples[field]


def _tokens(path: str) -> List[str]:
    return [t for t in str(path or "").split(".") if t]


def _bare(tok: str) -> str:
    return re.sub(r"\[[^\]]*\]", "", tok)


def _parent_type(message: str, tokens: List[str]) -> tuple:
    """最后一个合法前缀的 (类型名, 下一个字段名)。找不到返回 ("", "")。"""
    root_name, root = A.message_root(message)
    if root is None:
        return "", ""
    for i in range(len(tokens) - 1, -1, -1):
        prefix = ".".join(tokens[:i])
        node = A.node_at(message, prefix) if prefix else root
        if node is None:
            continue
        name = A.type_name(node) or (root_name if not prefix else "")
        return name, _bare(tokens[i])
    return "", ""


def crosscheck_ie(kb: SpecKB, message: str, ie: Dict[str, Any]) -> bool:
    """对 asn1.status=error 的 IE 问一次规范库，就地更新 ie["asn1"]。返回是否有改动。"""
    verdict = ie.get("asn1") or {}
    if not kb.enabled or verdict.get("status") != "error" or verdict.get("spec_kb"):
        return False
    issues = " ".join(verdict.get("issues") or [])
    path = str(ie.get("path") or "")
    if _MISSING.search(issues):
        type_name, field = _parent_type(message, _tokens(path))
        if not type_name or not field:
            return False
        d = kb.definition(type_name)
        if not d:
            return False
        ver = f"TS {d.get('spec_id', '38.331')} {d.get('version', '')}".strip()
        if re.search(rf"(?<![\w-]){re.escape(field)}(?![\w-])", str(d.get("definition") or "")):
            verdict.update(status="warning", spec_kb={"found": True, "type": type_name, "version": ver})
            verdict.pop("suggestions", None)
            verdict.pop("elsewhere", None)
            verdict["issues"] = [f"{field} 在 {ver} 的 {type_name} 里有（离线 ASN.1 树 {A.spec_short()} 未收录），路径后段未逐级核对"]
        else:
            verdict["spec_kb"] = {"found": False, "type": type_name, "version": ver}
            verdict["issues"] = list(verdict.get("issues") or []) + [f"{ver} 的 {type_name} 里也没有 {field}"]
        return True
    if _VALUE.search(issues):
        field = _bare(_tokens(path)[-1]) if _tokens(path) else ""
        ex = kb.examples(field) if field else []
        if ex:
            verdict["spec_kb"] = {"examples": ex}
            return True
    return False


def crosscheck_item(kb: SpecKB, item: Dict[str, Any], messages_key: str = "message_configs") -> int:
    n = 0
    for m in item.get(messages_key) or []:
        message = str(m.get("message") or m.get("template") or "") if isinstance(m, dict) else ""
        for ie in (m.get("ies") or []) if isinstance(m, dict) else []:
            if isinstance(ie, dict) and crosscheck_ie(kb, message, ie):
                n += 1
    return n


_KBS: Dict[str, SpecKB] = {}


def _kb_for(url: str) -> SpecKB:
    """按地址复用（定义查询结果会缓存）；连不上的不缓存，下次再试。"""
    kb = _KBS.get(url) or SpecKB(url)
    if kb.enabled:
        _KBS[url] = kb
    return kb


def default_kb() -> Optional[SpecKB]:
    """公共知识库是 3GPP 规范库时返回它，否则 None。"""
    try:
        url = mcp_kb.KBSettings().read()["mcp_url"]
    except Exception:
        return None
    if not mcp_kb.kb_ready(url):  # 默认地址还没配 API Key 时不去请求
        return None
    kb = _kb_for(url)
    return kb if kb.enabled else None
