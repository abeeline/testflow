"""规则库：按制式和版本启用的声明式规则包（core/rules/*.json）。

规则包分两类内容：
- vocab / exclusive_param_groups / placeholder_classes：执行计划实例化（core/run_plan.py）和语义检查共用的词表；
- rules：每条带 id、severity（ERROR 阻断 / REVIEW 提示人工核实）、fact_type（mandatory 规范强制、allowed 规范允许、
  capability 能力条件、fixture 测试夹具选择、product_scope 产品范围、design 设计一致性）、依据（TS / Release / 版本 / 条款）。
  type 决定由哪个检查器执行（core/semantic_check.py），type=delegate 表示复用 core/design_rules.py 里已有的检查。

新增制式：在 core/rules 下加一个 JSON，写 applies_to.rat / min_release，不用改代码；
新增一种规则类型才需要在 semantic_check.RULE_TYPES 里注册检查函数。规则一律按字段和文字特征判断，不按用例编号。
"""
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

RULES_DIR = Path(__file__).resolve().parent / "rules"
_REL = re.compile(r"(?:R|Rel-?)\s*(\d+)", re.I)


def _release_num(value: Any) -> Optional[int]:
    m = _REL.search(str(value or ""))
    return int(m.group(1)) if m else None


@lru_cache(maxsize=None)
def _load_all(path: str = str(RULES_DIR)) -> tuple:
    packs = []
    for p in sorted(Path(path).glob("*.json")):
        data = json.loads(p.read_text(encoding="utf-8"))
        data["_file"] = p.name
        packs.append(data)
    return tuple(packs)


def all_packs() -> List[Dict[str, Any]]:
    return list(_load_all())


def _rat_match(pack: Dict[str, Any], rat: str) -> bool:
    want = [str(x).upper() for x in (pack.get("applies_to") or {}).get("rat") or ["*"]]
    if "*" in want:
        return True
    rat_u = str(rat or "").upper()
    return any(w in rat_u for w in want)


def packs_for(rat: str = "", release: str = "", *, enabled: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    """适用于该制式 / 版本的规则包。release 为空时不按版本过滤（宁可多查）。enabled 显式指定包名时只用这些。"""
    out = []
    rel = _release_num(release)
    for pack in all_packs():
        if enabled is not None and pack["pack"] not in set(enabled):
            continue
        if not _rat_match(pack, rat):
            continue
        need = _release_num((pack.get("applies_to") or {}).get("min_release"))
        if need and rel and rel < need:
            continue
        out.append(pack)
    return out


def vocab(packs: Optional[List[Dict[str, Any]]] = None) -> Dict[str, List[str]]:
    """合并各包的词表（后加载的包追加，不覆盖）。"""
    out: Dict[str, List[str]] = {}
    for pack in packs if packs is not None else all_packs():
        for k, words in (pack.get("vocab") or {}).items():
            bucket = out.setdefault(k, [])
            bucket.extend(w for w in words if w not in bucket)
    return out


def exclusive_groups(packs: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    out = []
    for pack in packs if packs is not None else all_packs():
        out.extend(pack.get("exclusive_param_groups") or [])
    return out


def placeholder_classes(packs: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    out = []
    for pack in packs if packs is not None else all_packs():
        out.extend(pack.get("placeholder_classes") or [])
    return out


def rules(packs: Optional[List[Dict[str, Any]]] = None, rule_type: str = "") -> List[Dict[str, Any]]:
    out = []
    for pack in packs if packs is not None else all_packs():
        for r in pack.get("rules") or []:
            if not rule_type or r.get("type") == rule_type:
                out.append({**r, "pack": pack["pack"]})
    return out


def rule_meta(rule_id: str) -> Dict[str, Any]:
    for r in rules():
        if r.get("id") == rule_id:
            return r
    return {"id": rule_id, "severity": "ERROR", "title": rule_id}


def spec_text(rule: Dict[str, Any]) -> str:
    parts = []
    for s in rule.get("spec") or []:
        parts.append(" ".join(x for x in (f"TS {s.get('ts')}" if s.get("ts") else "", s.get("version") or s.get("release") or "",
                                            f"§{s.get('clause')}" if s.get("clause") else "") if x))
    basis = rule.get("basis") or {}
    if basis:
        parts.append(f"{basis.get('source', '')} {basis.get('date', '')}".strip())
    return "；".join(p for p in parts if p)


@lru_cache(maxsize=None)
def route_profile(route: str) -> Dict[str, Any]:
    """执行路线的通道描述（core/rules/routes/<route>.json），没有则返回空。"""
    p = RULES_DIR / "routes" / f"{route}.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


def step_via(route: str, step: Dict[str, Any]) -> str:
    """按路线通道表给步骤标注执行 / 观测通道（第一条命中生效）。"""
    prof = route_profile(route)
    if not prof:
        return ""
    msg = str((step.get("params") or {}).get("message") or "")
    cls = next((k for k, pat in (prof.get("message_classes") or {}).items() if msg and re.search(pat, msg)), "")
    for r in prof.get("via") or []:
        if r.get("actor") and r["actor"] != step.get("actor"):
            continue
        if r.get("action") and not re.search(r["action"] if r["action"].startswith("^") else f"^{re.escape(r['action'])}$",
                                              str(step.get("action") or "")):
            continue
        if r.get("message_class") and r["message_class"] != cls:
            continue
        return str(r["value"])
    return ""
