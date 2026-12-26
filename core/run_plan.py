"""执行计划实例化：把用例模板（procedure + 扫描轴 + 判据）展开成逐轮、可直接调度的 script_plan。

为什么单独一层：V10 之前导出的是“模板 + 文字说明”，扫描值、步骤取舍、判据归属都靠执行侧读文字理解，
V11 人工补了逐轮计划，但仍出现选值没落到动作、互斥参数并存、判据跨分支、恢复早于取证等问题。
这些问题的共同根因是：轮次没有在生成阶段被实例化，各文件从模板分别派生。这里统一实例化一次，
Excel / HTML / 两份 JSON / 接口清单都从同一份逐轮结果派生。

流程（同一套用于所有用例，不按用例编号特判）：

1. 轴与组合：parameter_variations / key_parameters 的 variants 是轴；按 applies_when（依赖）/ only_with（关联）/
   plan_combinations（显式组合）展开，被依赖的轴在外层。
2. 推断（文字 → 结构）：变体文字里“步骤 N 不发生 / 不执行 / 跳过”“步骤 N 下发 <命令>”、步骤上的“仅 V1~V3”“D1 扫描项：”、
   判据的分支标签（“无卡开机受限驻留：”“duration=6000：”“(V4)”）、IE 名与扫描值、正负边界（±）。
3. 设计指令：TCD 里人工评审确认过的结构化决定（variant.steps / step_overrides / criteria / bindings，
   case.plan_directives 按组合给出），覆盖推断结果。
4. 通用修复（总是执行，指令也不能绕过，除非 keep 声明理由）：
   选值绑定到动作参数并删掉兄弟取值；互斥参数只留选中一支（replace_params 删除非激活键）；
   判据按分支标签收紧；故障后的取证先于清理；正负边界拆成独立样本；按需触发的动作改成事件处理器；
   REPEAT 展开为唯一动作实例；占位符清单从最终动作重新计算。
5. 派生：values / setup / expected / bindings / binding_trace（选值→生效位置→验证方式）/ guards /
   required_substitutions / substitution_classes / resolved_sequence / mode。

结果的一致性由 core/semantic_check.py 在最终动作上再检查一遍（导出前、导出后都跑）。
"""
import copy
import hashlib
import json
import math
import re
from itertools import product
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from core import rulebook

PLAN_VERSION = "2.0"
PLAN_COMPAT = ("V11 script_plan 字段全部保留（runs[].select / values / mode / setup / bindings / steps / step_overrides / "
               "additional_signaling / guards / expected / criterion_ids / resolved_sequence / required_substitutions）。"
               "新增 run_key、samples、event_handlers、binding_trace、substitution_classes、repairs、requires。"
               "读不懂 requires 中能力（如 event_handlers）的执行器必须把该轮报 BLOCKED，不得退回按模板串行下发。")

STAT_PREFIX = re.compile(r"^\s*(?:\d+[.、]\s*)?统计项")
_PH = re.compile(r"<[^<>]{1,40}>")
_VID = re.compile(r"\b([A-Z])(\d{1,2})\b")
_STEP_REF = re.compile(r"步骤\s*(\d+)((?:\s*(?:[~～\-–至到、,，和及]|\s)\s*\d+)*)")
_CJK = re.compile(r"[\u4e00-\u9fff]+")
_WORD = re.compile(r"#?\d+(?:\.\d+)?\s*(?:km|ms|s|min|dB|dBm|°)?|[A-Za-z][A-Za-z0-9_\-+.]*", re.I)
_KV = re.compile(r"([A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*)\s*[=＝]\s*([A-Za-z0-9.+\-]+)")


# ---------------------------------------------------------------- 工具

def _text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    return json.dumps(v, ensure_ascii=False)


def _norm(s: str) -> str:
    s = re.sub(r"-r1\d\b", "", str(s or ""))
    return re.sub(r"\s+", "", s).lower()


def tokens(s: str) -> Set[str]:
    s = re.sub(r"-r1\d\b", "", str(s or ""))
    out: Set[str] = set()
    for run in _CJK.findall(s):
        if len(run) == 1:
            out.add(run)
        out.update(run[i:i + 2] for i in range(len(run) - 1))
    out.update(re.sub(r"\s+", "", w).lower() for w in _WORD.findall(s))
    return out


def kv_pairs(s: str) -> Dict[str, str]:
    return {re.sub(r"-r1\d$", "", k).lower(): v.lower() for k, v in _KV.findall(str(s or ""))}


def expand_ids(text: str) -> List[str]:
    """“V1~V3” → V1 V2 V3；“V1、V4” → V1 V4。"""
    out: List[str] = []
    for m in re.finditer(r"([A-Z])(\d{1,2})(?:\s*[~～\-–至到]\s*\1?(\d{1,2}))?", text):
        a = int(m.group(2))
        b = int(m.group(3)) if m.group(3) else a
        out.extend(f"{m.group(1)}{i}" for i in range(a, b + 1) if b - a < 20)
    return list(dict.fromkeys(out))


def step_refs(text: str) -> List[Tuple[List[int], int, int]]:
    """找出“步骤 3”“步骤 3~7”“步骤 3、5”及其在文字中的位置。"""
    out = []
    for m in _STEP_REF.finditer(text):
        nums = [int(m.group(1))]
        tail = m.group(2) or ""
        if re.search(r"[~～\-–至到]", tail):
            last = re.findall(r"\d+", tail)
            if last:
                nums = list(range(nums[0], int(last[-1]) + 1))
        else:
            nums += [int(x) for x in re.findall(r"\d+", tail)]
        out.append((nums, m.start(), m.end()))
    return out


def label_of(criterion: str) -> Tuple[str, str]:
    """判据的分支标签：顶层第一个“：”之前的短语（括号内的冒号不算）。返回 (标签, 括号内文字)。"""
    depth, cut = 0, -1
    for i, ch in enumerate(criterion[:60]):
        if ch in "（(":
            depth += 1
        elif ch in "）)":
            depth = max(0, depth - 1)
        elif ch in "：:" and depth == 0:
            cut = i
            break
    if cut <= 0:
        return "", ""
    head = criterion[:cut]
    inner = " ".join(re.findall(r"[（(]([^）)]*)[）)]", head))
    return re.sub(r"[（(][^）)]*[）)]", "", head).strip(), inner


def cells_of(cell_config: Any) -> List[Dict[str, Any]]:
    """统一读取扁平小区和 cells 列表两种表示（F01）。"""
    if not isinstance(cell_config, dict):
        return []
    if isinstance(cell_config.get("cells"), list):
        return [c for c in cell_config["cells"] if isinstance(c, dict)]
    if cell_config.get("cell_id") or cell_config.get("band"):
        return [cell_config]
    return []


# ---------------------------------------------------------------- 轴与组合

def axes_of(item: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw = item.get("key_parameters") if "key_parameters" in item else item.get("parameter_variations")
    out = []
    for a in raw or []:
        if not isinstance(a, dict) or not [v for v in a.get("variants") or [] if isinstance(v, dict)]:
            continue
        vs = []
        for i, v in enumerate(a["variants"], start=1):
            v = dict(v)
            v.setdefault("id", f"V{i}")
            v["_text"] = " ".join(_text(v.get(k)) for k in ("value", "preconditions", "expected"))
            vs.append(v)
        out.append({"name": str(a.get("name") or ""), "variants": vs, "applies_when": a.get("applies_when") or {},
                    "purpose": a.get("purpose") or "", "raw": a})
    return out


def _axis_order(axes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """被依赖的轴放外层；其余保持声明顺序。"""
    names = [a["name"] for a in axes]
    deps = {a["name"]: set(a["applies_when"]) & set(names) for a in axes}
    ordered: List[str] = []
    while len(ordered) < len(names):
        progressed = False
        for n in names:
            if n not in ordered and deps[n] <= set(ordered):
                ordered.append(n)
                progressed = True
        if not progressed:  # 循环依赖：按声明顺序
            ordered += [n for n in names if n not in ordered]
    by = {a["name"]: a for a in axes}
    return [by[n] for n in ordered]


def combinations(axes: List[Dict[str, Any]], design: Dict[str, Any]) -> List[Dict[str, str]]:
    explicit = design.get("plan_combinations")
    names = [a["name"] for a in axes]
    if isinstance(explicit, list) and explicit:
        return [{n: str(c[n]) for n in names if n in c} for c in explicit if isinstance(c, dict)]
    if not axes:
        return [{}]
    order = _axis_order(axes)
    seen, out = set(), []
    for combo in product(*[a["variants"] for a in order]):
        sel = {}
        for a, v in zip(order, combo):
            cond = a["applies_when"]
            if cond and any(sel.get(k) not in [str(x) for x in vals] for k, vals in cond.items() if k in names):
                continue
            sel[a["name"]] = str(v["id"])
        ok = True
        for a in order:
            vid = sel.get(a["name"])
            v = next((x for x in a["variants"] if str(x["id"]) == vid), None)
            for k, vals in ((v or {}).get("only_with") or {}).items():
                if sel.get(k) not in [str(x) for x in vals]:
                    ok = False
        key = tuple(sorted(sel.items()))
        if ok and key not in seen:
            seen.add(key)
            out.append({n: sel[n] for n in names if n in sel})
    return out


def run_key(select: Dict[str, str]) -> str:
    """稳定轮次键：轴名=变体号，按轴名排序。排序变化不会制造逻辑删除（F08）。"""
    return "|".join(f"{k}={v}" for k, v in sorted(select.items())) or "baseline"


# ---------------------------------------------------------------- 匹配

def _df(variants: List[Dict[str, Any]]) -> Dict[str, int]:
    df: Dict[str, int] = {}
    for v in variants:
        for t in tokens(v["_text"]):
            df[t] = df.get(t, 0) + 1
    return df


def match_label(label: str, inner: str, axis: Dict[str, Any]) -> Optional[Set[str]]:
    """分支标签 → 该轴的变体号集合；拿不准返回 None（不收紧）。"""
    vs = axis["variants"]
    ids = {str(v["id"]) for v in vs}
    explicit = [i for i in expand_ids(f"{label} {inner}") if i in ids]
    if explicit:
        return set(explicit)
    if not label or re.match(r"^(?:统计项|主判据|备注|说明)", label):
        return None
    kv = kv_pairs(label)
    if kv:
        hit = {str(v["id"]) for v in vs if kv.items() <= kv_pairs(_text(v.get("value"))).items()}
        if hit and hit != ids:
            return hit
    nums = set(_NUM.findall(label.replace("−", "-")))
    if len(nums) >= 2:
        hit = {str(v["id"]) for v in vs if set(_NUM.findall(_text(v.get("value")).replace("−", "-"))) and
               set(_NUM.findall(_text(v.get("value")).replace("−", "-"))) <= nums}
        if hit and hit != ids:
            return hit
    contained = {str(v["id"]) for v in vs if _contained(label, _text(v.get("value")))}
    if contained and contained != ids:
        return contained
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9\-+]{1,15}", label.strip()):
        word = {str(v["id"]) for v in vs if re.search(rf"(?<![A-Za-z0-9]){re.escape(label.strip())}(?![A-Za-z0-9])", _text(v.get("value")))}
        if word and word != ids:
            return word
    if nums:
        hit = {str(v["id"]) for v in vs if set(_NUM.findall(_text(v.get("value")).replace("−", "-"))) and
               set(_NUM.findall(_text(v.get("value")).replace("−", "-"))) <= nums}
        if hit and hit != ids:
            return hit
    if len(label) > 25:  # 长句更像陈述而不是分支名，不做模糊匹配
        return None
    df = _df(vs)
    n = len(vs)
    lt = tokens(label)
    scores = {}
    for v in vs:
        vt = tokens(v["_text"])
        if _negation_mismatch(label, v["_text"], lt & vt):
            scores[str(v["id"])] = 0.0
            continue
        scores[str(v["id"])] = sum(math.log(n / df[t]) for t in lt & vt if df.get(t, n) < n)
    best = max(scores.values()) if scores else 0
    if best <= 0:
        return None
    hit = {k for k, s in scores.items() if s >= best - 1e-9}
    # 只靠一个词命中不算数（如“参数”“16”），至少两个区分性词或一个原因值（#11）
    for k in hit:
        vt = tokens(next(v["_text"] for v in vs if str(v["id"]) == k))
        strong = [t for t in lt & vt if df.get(t, n) < n]
        if len(strong) < 2 and not any(t.startswith("#") for t in strong):
            return None
    return hit if hit != ids else None


_NUM = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?")
_NEG = "未不无非"


def _negation_mismatch(label: str, vtext: str, toks: Optional[Set[str]] = None) -> bool:
    """标签说“受保护的”，变体写“未受保护的”：同一个词一边带否定前缀一边不带，不能算命中。
    否定字本身和后面的字组成的词两边都有（“无卡”）时视为一致。"""
    toks = toks if toks is not None else {t for t in tokens(label) if _CJK.match(t)} & tokens(vtext)
    for t in toks:
        if not _CJK.match(t) or len(t) < 2:
            continue
        pv = [m.start() for m in re.finditer(re.escape(t), vtext)]
        pl = [m.start() for m in re.finditer(re.escape(t), label)]
        if not pv or not pl:
            continue
        neg_v = [vtext[i - 1] + t[0] for i in pv if i > 0 and vtext[i - 1] in _NEG]
        neg_l = [label[i - 1] + t[0] for i in pl if i > 0 and label[i - 1] in _NEG]
        plain_v = any(i == 0 or vtext[i - 1] not in _NEG for i in pv)
        if neg_v and not plain_v and not any(x in label for x in neg_v):
            return True
        if neg_l and not any(x in vtext for x in neg_l):
            return True
    return False


def _contained(label: str, value: str) -> bool:
    nv, nl = _norm(value), _norm(label)
    if len(nv) < 2:
        return False
    for m in re.finditer(re.escape(nv), nl):
        if m.start() > 0 and nl[m.start() - 1] in _NEG + "去":
            continue
        return True
    return False


def criterion_scope(criteria: List[str], axes: List[Dict[str, Any]]) -> Dict[int, Dict[str, Set[str]]]:
    """每条判据只对哪些分支生效：{判据号: {轴名: 变体号集合}}，没有标签的判据对所有轮生效。"""
    out: Dict[int, Dict[str, Set[str]]] = {}
    for i, c in enumerate(criteria, start=1):
        label, inner = label_of(str(c))
        if not label and not inner:
            continue
        for a in axes:
            hit = match_label(label, inner, a)
            if hit:
                out.setdefault(i, {})[a["name"]] = hit
    return out


def step_scope(procedure: List[Dict[str, Any]], axes: List[Dict[str, Any]]) -> Dict[int, Dict[str, Set[str]]]:
    """步骤上的“仅 V1~V3：”“D1 扫描项：”“branch: V4” → 该步骤只在这些分支执行。"""
    out: Dict[int, Dict[str, Set[str]]] = {}
    for p in procedure:
        sid = p.get("step")
        if not isinstance(sid, int):
            continue
        exp = _text(p.get("expected"))
        params = p.get("params") or {}
        cands = []
        m = re.match(r"^\s*仅\s*((?:[A-Z]\d{1,2}(?:\s*[~～\-–、,，和]\s*[A-Z]?\d{1,2})*))\s*[：:]", exp)
        if m:
            cands.append(m.group(1))
        if params.get("branch"):
            cands.append(_text(params.get("branch")))
        for c in cands:
            ids = expand_ids(c)
            owners = [a for a in axes if set(ids) <= {str(v["id"]) for v in a["variants"]}]
            if len(owners) == 1 and ids:
                out[sid] = {owners[0]["name"]: set(ids)}
        if sid in out:
            continue
        m = re.match(r"^\s*([^：:，。；（()）]{1,20}?)\s*(?:扫描项|分支)\s*[：:]", exp)
        if m and len(re.findall(r"(?:扫描项|分支)\s*[：:]", exp)) == 1:
            for a in axes:
                hit = match_label(m.group(1), "", a)
                if hit:
                    out[sid] = {a["name"]: hit}
                    break
    return out


def _in_scope(scope: Dict[str, Set[str]], select: Dict[str, str]) -> bool:
    return all(select.get(axis) in ids for axis, ids in scope.items() if axis in select) and \
        all(axis in select for axis in scope)


# ---------------------------------------------------------------- 推断单个变体的效果

def _is_branch_step(p: Dict[str, Any], axis: Dict[str, Any], refs: Set[int], voc: Dict[str, List[str]]) -> bool:
    if p.get("step") in refs:
        return True
    blob = _text(p.get("expected")) + _text(p.get("params"))
    if any(w in blob for w in voc.get("branch_markers", [])):
        return True
    return any(axis["name"] and axis["name"] in ph for ph in _PH.findall(_text(p.get("params"))))


def _commands(text: str, prefix: str) -> List[str]:
    """从变体文字里取出与模板参数同前缀的命令，如 “AT+<位置注入>=90,121,… 和 AT+<位置注入>=-90,121,…”。"""
    out = []
    for m in re.finditer(re.escape(prefix) + r"((?:<[^<>]{0,40}>|[^\s；;。<])*)", text):
        out.append((prefix + m.group(1)).rstrip("，,、"))
    return out


def _signed_samples(value: str) -> List[str]:
    m = re.search(r"±\s*(\d+(?:\.\d+)?)", value)
    if not m:
        return []
    return [value.replace(m.group(0), f"+{m.group(1)}"), value.replace(m.group(0), f"−{m.group(1)}")]


def infer_variant(item: Dict[str, Any], axis: Dict[str, Any], v: Dict[str, Any], voc: Dict[str, List[str]],
                  packs: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """一个变体对模板的结构化效果（只从字段和文字推断，不看用例编号）。"""
    eff: Dict[str, Any] = {"skip": set(), "overrides": {}, "samples": [], "bindings": {}, "trace": [], "repairs": []}
    text = _text(v.get("preconditions")) + "；" + _text(v.get("expected"))
    pre = _text(v.get("preconditions"))
    procedure = item.get("procedure") or []
    by_step = {p.get("step"): p for p in procedure}
    refs_all: Set[int] = set()
    for sib in axis["variants"]:
        for nums, _, _ in step_refs(_text(sib.get("preconditions"))):
            refs_all.update(nums)
    # 1) 步骤不发生 / 不下发并等待
    for nums, s, e in step_refs(pre):
        tail = pre[e:e + 16]
        if re.match(r"\s*(?:不下发|不发送)[^；;。]*", tail):
            wait = re.search(r"等待\s*(\d+(?:\.\d+)?\s*(?:s|ms|min|秒|分钟))", pre[e:e + 40])
            for n in nums:
                if n in by_step:
                    ov = {"action": "WAIT", "replace_params": {"duration": re.sub(r"\s+", "", wait.group(1))} if wait else {},
                          "expected": "不发送任何指令，观察默认行为"}
                    eff["overrides"][n] = ov
                    eff["trace"].append({"effect": f"步骤 {n} 改为 WAIT，删除原命令参数", "verify": "抓取确认该时段没有发出原命令"})
            continue
        if any(tail.lstrip().startswith(w) for w in voc.get("negation_step_verbs", [])) or \
                re.match(r"\s*[^；;。]{0,4}(?:不发生|不执行|跳过|省略)", tail):
            eff["skip"].update(n for n in nums if n in by_step)
            eff["trace"].append({"effect": f"步骤 {'、'.join(map(str, nums))} 本轮不执行", "verify": "执行记录中不出现该步骤"})
    # 2) 选值绑定到动作参数（B01 类）
    sib_values = [str(s.get("value")) for s in axis["variants"] if s is not v and len(str(s.get("value") or "")) >= 2]
    mine = str(v.get("value") or "")
    for p in procedure:
        sid = p.get("step")
        if sid in eff["skip"] or not _is_branch_step(p, axis, refs_all, voc):
            continue
        for key, val in (p.get("params") or {}).items():
            if not isinstance(val, str) or key in ("message", "direction", "cell"):
                continue
            new = val
            m = re.match(r"^([A-Za-z]+\+?[^=]*=)", val)
            cmds = _commands(text, m.group(1)) if m else []
            if len(cmds) >= 2:
                eff["samples"] = [{"sample_id": f"S{i}", "value": c, "params": {sid: {key: c}}} for i, c in enumerate(cmds, start=1)]
                eff["trace"].append({"effect": f"步骤 {sid} params.{key} 拆成 {len(cmds)} 个独立样本", "verify": "逐样本回读返回码与分发结果"})
                continue
            if len(cmds) == 1 and sid in set(n for nums, _, _ in step_refs(pre) for n in nums) | {sid for _ in [0] if _PH.search(val)}:
                new = cmds[0]
            else:
                for sv in sorted(sib_values, key=len, reverse=True):
                    if sv in new and mine not in new:
                        new = new.replace(sv, mine)
            if new != val:
                eff["overrides"].setdefault(sid, {}).setdefault("params", {})[key] = new
                eff["trace"].append({"effect": f"步骤 {sid} params.{key} = {new}", "verify": "回读实际下发的命令 / 配置值与返回码"})
    # 3) 正负边界拆样本
    if not eff["samples"]:
        signed = _signed_samples(mine)
        if signed:
            eff["samples"] = [{"sample_id": f"S{i}", "value": s} for i, s in enumerate(signed, start=1)]
            eff["trace"].append({"effect": "正负边界拆成两个独立样本", "verify": "每个样本独立记录结果与采样标识"})
    # 4) IE 名 × 扫描值 → 消息绑定
    msgs = item.get("message_configs") or []
    for part in re.split(r"\s*[×xX*/]\s*|\s*[，,]\s*", axis["name"]):
        if not re.match(r"^[A-Za-z][\w\-]+$", part or ""):
            continue
        for m in msgs:
            for ie in m.get("ies") or []:
                path = str((ie or {}).get("path") or "")
                if path.split(".")[-1] == part or path.endswith("." + part):
                    tok = re.split(r"[，,；;（(]", mine.strip())[0].strip()
                    if re.search(r"\bOMIT\b|缺省|不携带|不下发", tok, re.I):
                        tok = "OMIT"
                    if tok:
                        eff["bindings"][f"{m.get('msg_id')}.{part}"] = int(tok) if tok.isdigit() else tok
                        eff["trace"].append({"effect": f"{m.get('msg_id')}.{part} = {tok}", "verify": "解码实际下发消息核对该字段"})
                    break
            if any(k.endswith("." + part) for k in eff["bindings"]):
                break
    # 5) 变体点名的条件事件 → 条件切换执行条件只引用这些事件的 measId（规则库 type=cho_meas_refs）
    for rule in rulebook.rules(packs, "cho_meas_refs") if packs is not None else []:
        members = (rule.get("params") or {}).get("choice_members") or []
        # 事件名后面紧跟“+ 5s”这类时间运算时是时刻（如 T1 + 5s），不是条件事件
        named = {m for m in members
                 if re.search(rf"(?<![A-Za-z0-9]){re.escape(re.sub(r'^condEvent|-r1\d$', '', m))}(?![A-Za-z0-9])(?!\s*[+＋\-−]\s*\d)", mine)}
        if not named:
            continue
        for m in msgs:
            ies = [ie for ie in m.get("ies") or [] if isinstance(ie, dict)]
            rc_event: Dict[int, str] = {}
            for ie in ies:
                mm = re.search(r"reportConfigToAddModList\[(\d+)\].*condEventId\.(condEvent[\w-]+)", str(ie.get("path") or ""))
                if mm:
                    rc_event[int(mm.group(1))] = mm.group(2)
            rc_id = {}
            for ie in ies:
                mm = re.search(r"reportConfigToAddModList\[(\d+)\]\.reportConfigId$", str(ie.get("path") or ""))
                if mm:
                    rc_id[int(mm.group(1))] = ie.get("value")
            meas: Dict[int, Dict[str, Any]] = {}
            for ie in ies:
                mm = re.search(r"measIdToAddModList\[(\d+)\]\.(measId|reportConfigId)$", str(ie.get("path") or ""))
                if mm:
                    meas.setdefault(int(mm.group(1)), {})[mm.group(2)] = ie.get("value")
            if not rc_event or not meas:
                continue
            ev_by_rc = {rc_id.get(i): e for i, e in rc_event.items()}
            keep = sorted(int(x["measId"]) for x in meas.values() if ev_by_rc.get(x.get("reportConfigId")) in named and "measId" in x)
            drop = sorted(int(x["measId"]) for x in meas.values() if "measId" in x and int(x["measId"]) not in keep)
            if keep and len(keep) <= (rule.get("params") or {}).get("max_cond", 2):
                eff["bindings"][f"{m.get('msg_id')}.condExecutionCond-r16"] = keep
                if drop:
                    eff["bindings"][f"{m.get('msg_id')}.omit_measIds"] = drop
                eff["trace"].append({"effect": f"{m.get('msg_id')}.condExecutionCond-r16 = {keep}，删除未用 measId {drop} 及其报告配置",
                                     "verify": "解码 RRCReconfiguration 核对 condExecutionCond 与 measIdToAddModList", "rule": rule["id"]})
            # 变体里的 key = value 落到对应事件的字段
            for k, val in _KV.findall(mine):
                for ie in ies:
                    path = str(ie.get("path") or "")
                    if re.sub(r"-r1\d$", "", k) in _text(ie.get("value")) + path:
                        ev = next((e for e in named if e in path), path.split(".")[-1])
                        eff["bindings"][f"{m.get('msg_id')}.{ev}.{k}"] = int(val) if val.isdigit() else val
                        break
    return eff


# ---------------------------------------------------------------- 通用修复

def _sim(a: str, b: str) -> float:
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _negated(text: str) -> bool:
    return bool(re.search(r"不补|不发|不重发|不下发|保持|hold|不再", text, re.I))


def choose_exclusive(params: Dict[str, Any], group: List[str], run_text: str, override: Dict[str, Any]) -> Optional[str]:
    """互斥参数组里本轮选哪一支：先看覆盖值像哪一支的模板值，再看本轮选值文字。拿不准返回 None。"""
    present = [k for k in group if k in params]
    for k in present:
        ov = override.get(k)
        if isinstance(ov, str):
            best = max(present, key=lambda x: (_text(params.get(x)) and _text(params.get(x)) in ov, _sim(_text(params.get(x)), ov)))
            return best
    scores = {}
    for k in present:
        tv = _text(params.get(k))
        s = _sim(tv, run_text) + (1.0 if tv and tv in run_text else 0.0)
        s += 0.5 if _negated(tv) == _negated(run_text) else -0.5
        scores[k] = s
    ranked = sorted(scores.items(), key=lambda x: -x[1])
    if len(ranked) >= 2 and ranked[0][1] - ranked[1][1] < 0.2:
        return None
    return ranked[0][0] if ranked else None


def _exclusive_groups_for(p: Dict[str, Any], groups: List[Dict[str, Any]]) -> List[List[str]]:
    keys = set((p.get("params") or {}).keys())
    out = [g["keys"] for g in groups if len(keys & set(g["keys"])) >= 2]
    action = str(p.get("action") or "")
    if "_OR_" in action.upper():
        alt = [k for k in keys if k not in ("message", "direction", "cell")]
        if len(alt) == 2 and alt not in out:
            out.append(sorted(alt))
    return out


def _role(p: Dict[str, Any], voc: Dict[str, List[str]]) -> str:
    action = str(p.get("action") or "").upper()
    blob = _text(p.get("expected")) + " " + _text(p.get("params"))
    if p.get("verdict") or p.get("evidence") or action in ("CHECK", "CAPTURE_LOG", "VERIFY"):
        return "evidence"
    if action in ("RESET", "RESTORE", "CLEANUP") or any(w in _text(p.get("expected")) for w in voc.get("cleanup_words", [])):
        return "cleanup"
    if "SEND" in action and p.get("actor") == "SS":
        return "stimulus"
    return "action"


def reorder_cleanup(steps: List[int], by_step: Dict[int, Dict[str, Any]], run_criteria_text: str,
                    voc: Dict[str, List[str]]) -> Tuple[List[int], List[str]]:
    """故障后的取证先于清理：恢复步骤若早于验证原状态的取证步骤，挪到这些取证之后（F05 / B04 类）。"""
    if not any(w in run_criteria_text for w in voc.get("persistence_words", [])):
        return steps, []
    out, notes = list(steps), []
    for i, sid in enumerate(list(out)):
        p = by_step.get(sid) or {}
        if _role(p, voc) != "cleanup":
            continue
        idx = out.index(sid)
        later = out[idx + 1:]
        ev = [s for s in later if _role(by_step.get(s) or {}, voc) == "evidence"
              and not any(w in _text((by_step.get(s) or {}).get("expected")) for w in voc.get("recovery_evidence_words", []))]
        if not ev:
            continue
        last = max(later.index(s) for s in ev)
        # 取证依赖的激励（如寻呼）跟着取证走，清理放在最后一个取证之后
        new = out[:idx] + later[:last + 1] + [sid] + later[last + 1:]
        notes.append(f"步骤 {sid}（清理/恢复）移到取证步骤 {'、'.join(map(str, ev))} 之后，避免恢复后的结果掩盖故障阶段证据")
        out = new
    return out, notes


_SETUP_ACTION = re.compile(r"^(?:START_|CONFIG|SET_|PREPARE|INIT|ENABLE_)", re.I)
EXPAND_LIMIT = 80  # 展开后动作数不超过这个值时逐个展开，否则保留一次循环体 + LOOP_END（每次迭代的实例号由执行器派生）


def expand_repeats(steps: List[int], by_step: Dict[int, Dict[str, Any]], voc: Dict[str, List[str]]
                   ) -> Tuple[List[Any], List[str], List[Dict[str, Any]]]:
    """REPEAT 动作展开（F03）。返回 (步骤序列, 说明, 循环定义)。

    - 循环体：expected 写了“步骤 a~b”就用它；否则取 REPEAT 之前的已选步骤，去掉开头的准备类动作（START_ / CONFIG / 广播 SIB）。
    - 两个以上激励共用后面的响应步骤（去程、回程各一条切换命令）时，每个激励后面各跟一次响应。
    - “共 N 次”且循环体里有 k 个激励：按激励计数，重复 ceil(N/k) 组。
    - 展开后不超过 EXPAND_LIMIT 个动作就逐个展开；否则循环体只出现一次，后面跟 LOOP_END（count、body），
      要求执行器支持 loops，否则该轮 BLOCKED。
    - “换另一种方式重复”这类跨分支重复由其他轮次覆盖，不在本轮展开。"""
    out: List[Any] = []
    notes: List[str] = []
    loops: List[Dict[str, Any]] = []
    for sid in steps:
        p = by_step.get(sid) or {}
        if str(p.get("action") or "").upper() != "REPEAT":
            out.append(sid)
            continue
        exp = _text(p.get("expected"))
        if any(w in exp for w in voc.get("repeat_switch_words", [])):
            notes.append(f"步骤 {sid}（{exp[:30]}）由其他轮次覆盖，本轮不展开")
            continue
        refs = [n for nums, _, _ in step_refs(exp) for n in nums]
        prior = [x for x in out if isinstance(x, int)]
        if refs:
            body = [x for x in prior if x in refs]
        else:
            i = 0
            while i < len(prior):
                q = by_step.get(prior[i]) or {}
                msg = _text((q.get("params") or {}).get("message") or q.get("message"))
                if _SETUP_ACTION.match(str(q.get("action") or "")) or (q.get("actor") == "SS" and re.match(r"^(?:MIB|SIB\d+)$", msg)):
                    i += 1
                    continue
                break
            body = prior[i:]
        try:
            count = int(re.search(r"\d+", _text((p.get("params") or {}).get("count"))).group())
        except (AttributeError, ValueError):
            count = 0
        if not body:
            notes.append(f"步骤 {sid} REPEAT 找不到循环体")
            continue
        stimuli = [s for s in body if _role(by_step.get(s) or {}, voc) == "stimulus"]
        responses = [s for s in body if s not in stimuli]
        if len(stimuli) >= 2 and responses and body.index(responses[0]) > body.index(stimuli[-1]):
            body = [x for s in stimuli for x in [s] + responses]
        per = len(stimuli) if len(stimuli) >= 2 and ("往返" in exp or "交替" in exp) else 1
        reps = max(1, math.ceil(count / per)) if count else 0
        start = len(out) - len([x for x in out[::-1] if True][:0])  # 占位，保持可读
        # 去掉循环体在 out 中的首次出现，再按组装回
        head = list(out)
        for s in body[::-1]:
            pass
        first = next((i for i, x in enumerate(head) if x == body[0]), len(head))
        head = head[:first]
        if reps and reps * len(body) <= EXPAND_LIMIT:
            out = head + body * reps
            notes.append(f"步骤 {sid} REPEAT×{count} 展开为 {reps} 组 {body}")
        else:
            lid = f"L{len(loops) + 1}"
            out = head + body + [f"loop-{sid}"]
            loops.append({"loop_id": lid, "step": sid, "marker": f"loop-{sid}", "count": reps or None, "body_steps": body,
                          "declared": _text((p.get("params") or {}).get("count")) or exp[:40]})
            notes.append(f"步骤 {sid} REPEAT×{count or '未写次数'}：循环体 {body} 只展开一次，LOOP_END 声明重复 {reps or '未定'} 组")
    return out, notes, loops


# ---------------------------------------------------------------- 主流程

def _merge_override(dst: Dict[str, Any], src: Dict[str, Any]) -> None:
    for k, v in (src or {}).items():
        if k == "params" and isinstance(v, dict):
            dst.setdefault("params", {}).update(v)
        else:
            dst[k] = copy.deepcopy(v)


def _action(p: Dict[str, Any], ov: Dict[str, Any]) -> Dict[str, Any]:
    params = copy.deepcopy(p.get("params") or {})
    if "replace_params" in ov:
        keep = {k: params[k] for k in ("message", "direction", "cell") if k in params and ov.get("action") in (None, p.get("action"))}
        params = {**keep, **copy.deepcopy(ov["replace_params"])}
    for k, val in (ov.get("params") or {}).items():
        params[k] = val
    params = {k: val for k, val in params.items() if val != "OMIT"}
    a = {"step": p.get("step"), "actor": p.get("actor", ""), "action": ov.get("action") or p.get("action", ""), "params": params}
    for k in ("msg_ref", "timing"):
        if p.get(k):
            a[k] = p[k]
    if ov.get("when") or p.get("when"):
        a["when"] = ov.get("when") or p.get("when")
    if a["actor"] == "UE" and a["action"] == "SEND":
        a["operation"] = "observe"
    return a


def classify_placeholder(ph: str, voc_classes: List[Dict[str, Any]], context: str) -> str:
    """占位符分类（F06）：运行时变量 → 外部夹具 → 出现在 AT / URC 命令里的产品命令参数 → 词表 → 默认产品命令。"""
    by = {c["class"]: c for c in voc_classes}
    if re.search(r"(?:AT\+|^\+)" + re.escape(f"<{ph}>"), context):
        return "product_command"
    for cls in ("runtime_variable", "external_fixture"):
        if cls in by and re.search(by[cls]["pattern"], ph, re.I):
            return cls
    if context.startswith(("AT", "+")):
        return "product_command"
    for cls in ("manual_operation", "product_command"):
        if cls in by and re.search(by[cls]["pattern"], ph, re.I):
            return cls
    return "product_command"


def criterion_policy(item: Dict[str, Any], axes: List[Dict[str, Any]], scope: Dict[int, Dict[str, Set[str]]]) -> List[Dict[str, Any]]:
    """每条判据的模式、来源、适用分支和批准状态（F04）。来源是启发式推断，未经产品批准的一律 approval=pending。"""
    crit = [str(x) for x in item.get("pass_criteria") or item.get("pass_fail") or []]
    pending = item.get("verdict_mode") == "pending_clarification" or item.get("status") == "pending_clarification"
    out_scope = item.get("verdict_mode") == "out_of_scope" or str((item.get("scope") or {}).get("status")) == "out_of_scope"
    stats_case = item.get("verdict_mode") == "statistics_only"
    ops = _text(item.get("open_points"))
    eng_nums = set(re.findall(r"(\d+(?:\.\d+)?)\s*(?:s|ms|min|km|%)", " ".join(
        o for o in item.get("open_points") or [] if re.search(r"工程|建议|未批准", _text(o)))))
    out = []
    for i, c in enumerate(crit, start=1):
        if out_scope:
            mode = "out_of_scope"
        elif pending:
            mode = "pending_clarification"
        elif STAT_PREFIX.match(c) or stats_case:
            mode = "statistics_only"
        else:
            mode = "formal"
        nums = set(re.findall(r"(\d+(?:\.\d+)?)\s*(?:s|ms|min|km|%)", c))
        if nums & eng_nums or re.search(r"工程|建议值|观察窗口", c):
            source, approval = "engineering", "pending"
        elif re.search(r"TS\s*\d|§", c):
            source, approval = "spec", "n/a"
        elif nums:
            source, approval = "requirement_or_assumption", "pending"
        else:
            source, approval = "design", "n/a"
        if mode == "out_of_scope":
            approval = "n/a"
        entry = {"id": i, "mode": mode, "source": source, "approval": approval}
        if i in scope:
            entry["applies_to"] = {k: sorted(v) for k, v in scope[i].items()}
        out.append(entry)
    return out


def build_plan(item: Dict[str, Any], design: Optional[Dict[str, Any]] = None, *, case_id: str = "",
               packs: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """返回 {"script_plan", "criterion_policy", "notes"}；不修改 item。design 是源 TCD（读 plan_directives 等设计指令）。"""
    design = design or {}
    case_id = case_id or str(item.get("case_id") or "")
    packs = packs if packs is not None else rulebook.packs_for(str(item.get("rat") or ""), str(item.get("design_release") or ""))
    voc = rulebook.vocab(packs)
    groups = rulebook.exclusive_groups(packs)
    ph_classes = rulebook.placeholder_classes(packs)
    axes = axes_of(item)
    procedure = [p for p in item.get("procedure") or [] if isinstance(p, dict)]
    by_step = {p.get("step"): p for p in procedure}
    criteria = [str(x) for x in item.get("pass_criteria") or item.get("pass_fail") or []]
    cscope = criterion_scope(criteria, axes)
    policy = criterion_policy(item, axes, cscope)
    modes = {p["id"]: p["mode"] for p in policy}
    mode_case = str(item.get("verdict_mode") or "formal")
    if mode_case == "out_of_scope":
        return {"script_plan": {"enabled": False, "runs": [], "plan_version": PLAN_VERSION,
                                "disabled_reason": "产品确认不在本类测试范围，零调度（保留编号和追溯）"},
                "criterion_policy": policy, "notes": []}
    if mode_case in ("pending_clarification", "blocked") or item.get("status") == "pending_clarification" or not procedure:
        return {"script_plan": {"enabled": False, "runs": [], "plan_version": PLAN_VERSION,
                                "disabled_reason": "用例待澄清或冲突隔离，零调度" if procedure else "没有可执行步骤"},
                "criterion_policy": policy, "notes": []}
    sscope = step_scope(procedure, axes)
    directives = {run_key({k: str(v) for k, v in (d.get("select") or {}).items()}): d
                  for d in design.get("plan_directives") or [] if isinstance(d, dict)}
    runs = []
    for n, select in enumerate(combinations(axes, design), start=1):
        rid = f"{case_id}-R{n:02d}"
        chosen = {a["name"]: next(v for v in a["variants"] if str(v["id"]) == select[a["name"]]) for a in axes if a["name"] in select}
        repairs: List[str] = []
        # ---- 推断
        skip: Set[int] = set()
        overrides: Dict[int, Dict[str, Any]] = {}
        samples: List[Dict[str, Any]] = []
        bindings: Dict[str, Any] = {}
        trace: List[Dict[str, Any]] = []
        for a in axes:
            if a["name"] not in chosen:
                continue
            v = chosen[a["name"]]
            eff = infer_variant(item, a, v, voc, packs)
            skip |= eff["skip"]
            for sid, ov in eff["overrides"].items():
                _merge_override(overrides.setdefault(sid, {}), ov)
            samples = samples or eff["samples"]
            bindings.update(eff["bindings"])
            for t in eff["trace"]:
                trace.append({"axis": a["name"], "value": v.get("value"), **t})
            # 变体自带的结构化指令
            for sid in (v.get("steps") or {}).get("skip") or []:
                skip.add(int(sid))
            for sid, ov in (v.get("step_overrides") or {}).items():
                _merge_override(overrides.setdefault(int(sid), {}), ov)
            bindings.update(v.get("bindings") or {})
        steps = [p["step"] for p in procedure if isinstance(p.get("step"), int)
                 and p["step"] not in skip and _in_scope(sscope.get(p["step"], {}), select)]
        crit_ids = [i for i in range(1, len(criteria) + 1)]
        extra_setup: List[str] = []
        guards: List[str] = []
        additional: List[Dict[str, Any]] = []
        mode_hint = ""
        criteria_text: Dict[str, str] = {}
        # ---- 设计指令（人工评审确认过的逐组合决定）
        d = directives.get(run_key(select)) or {}
        if d:
            if d.get("steps"):
                steps = [int(s) for s in d["steps"]]
            for sid, ov in (d.get("step_overrides") or {}).items():
                _merge_override(overrides.setdefault(int(sid), {}), ov)
            if d.get("criterion_ids"):
                crit_ids = [int(i) for i in d["criterion_ids"]]
            if d.get("bindings_replace"):
                bindings = dict(d.get("bindings") or {})
            else:
                bindings.update(d.get("bindings") or {})
            additional = copy.deepcopy(d.get("additional_signaling") or [])
            extra_setup = list(d.get("setup_extra") or [])
            guards = [g for g in d.get("guards") or [] if not str(g).startswith(("以下参数须映射并回读", "本轮仅采集"))]
            mode_hint = str(d.get("mode") or "")
            criteria_text = dict(d.get("criteria_text") or {})
            if d.get("samples") and not samples:
                samples = copy.deepcopy(d["samples"])
        # ---- 通用修复：判据按分支收紧
        kept = []
        for i in crit_ids:
            sc = cscope.get(i)
            if sc and not all(select.get(ax) in ids for ax, ids in sc.items() if ax in select):
                repairs.append(f"判据 {i} 标注为其他分支（{'；'.join(f'{k}={sorted(v)}' for k, v in sc.items())}），本轮不引用")
                continue
            if sc and any(ax not in select for ax in sc):
                repairs.append(f"判据 {i} 属于本轮未选择的轴，本轮不引用")
                continue
            kept.append(i)
        crit_ids = kept
        # ---- 通用修复：互斥参数只留一支
        run_text = " ".join(_text(v.get("value")) + " " + _text(v.get("preconditions")) for v in chosen.values())
        for sid in list(dict.fromkeys(steps)):
            p = by_step.get(sid)
            if not p:
                continue
            ov = overrides.get(sid, {})
            base = {**(p.get("params") or {}), **(ov.get("replace_params") or {})} if "replace_params" in ov else dict(p.get("params") or {})
            for g in _exclusive_groups_for({"params": base, "action": p.get("action")}, groups):
                pick = choose_exclusive(base, g, run_text, ov.get("params") or {})
                if not pick:
                    continue
                ov_val = None
                for k in g:
                    if isinstance((ov.get("params") or {}).get(k), str):
                        ov_val = ov["params"][k]
                val = ov_val if ov_val is not None else base.get(pick)
                tmpl = _text((p.get("params") or {}).get(pick))
                if ov_val is not None and tmpl and tmpl not in ov_val and pick in (p.get("params") or {}):
                    m = re.search(r"[（(]([^）)]*(?:时延|时刻|时基)[^）)]*)[）)]", tmpl)
                    if m:
                        val = f"{ov_val}（{m.group(1)}）"
                new_params = {k: x for k, x in base.items() if k not in g}
                new_params[pick] = val
                overrides[sid] = {**{k: x for k, x in ov.items() if k not in ("params", "replace_params")}, "replace_params": new_params}
                dropped = [k for k in g if k in base and k != pick]
                if dropped:
                    repairs.append(f"步骤 {sid} 互斥参数只保留 {pick}，删除 {'、'.join(dropped)}")
                    trace.append({"axis": "、".join(chosen) or "-", "value": " / ".join(_text(v.get("value")) for v in chosen.values()),
                                  "effect": f"步骤 {sid} 仅执行 {pick}", "verify": "抓取确认未执行互斥动作"})
        # ---- 通用修复：负向轮去掉无条件正向等待
        for a in axes:
            v = chosen.get(a["name"])
            if not v:
                continue
            exp = _text(v.get("expected")) + "；" + _text(v.get("preconditions"))
            for phrase in voc.get("no_access_phrases", []):
                for m in re.finditer(re.escape(phrase), exp):
                    before = exp[max(0, m.start() - 10):m.start()]
                    if re.search(r"Cell\d+|小区", before):
                        continue  # 限定到某个小区的“无接入”不影响其他小区的步骤
                    for sid in list(steps):
                        p = by_step.get(sid) or {}
                        msg = _text((p.get("params") or {}).get("message") or p.get("message"))
                        if p.get("actor") == "UE" and str(p.get("action")).upper() == "SEND" and \
                                msg in voc.get("access_messages", []) and not p.get("when") and not p.get("optional"):
                            steps = [s for s in steps if s != sid]
                            repairs.append(f"本轮“{phrase}”，删除步骤 {sid} 对 {msg} 的无条件等待")
        # ---- 通用修复：故障后的取证先于清理
        run_crit_text = " ".join(criteria[i - 1] for i in crit_ids if 0 < i <= len(criteria))
        steps, notes = reorder_cleanup(steps, by_step, run_crit_text, voc)
        repairs += notes
        # ---- REPEAT 展开
        loops: List[Dict[str, Any]] = []
        if any(str((by_step.get(s) or {}).get("action") or "").upper() == "REPEAT" for s in steps):
            steps, notes, loops = expand_repeats(steps, by_step, voc)
            repairs += notes
        # ---- 事件处理器（规则库：按需 SI 等）
        handlers, steps, ev_notes = _event_handlers(item, chosen, bindings, steps, by_step, packs, voc, a_text=run_text)
        repairs += ev_notes
        # ---- 样本展开
        block = steps
        seq_steps: List[Tuple[Any, str]] = []
        if samples:
            for smp in samples:
                seq_steps += [(s, smp["sample_id"]) for s in block]
        else:
            seq_steps = [(s, "") for s in block]
        # ---- 展开动作序列
        resolved: List[Dict[str, Any]] = []
        add_by_after: Dict[int, List[Dict[str, Any]]] = {}
        for x in additional:
            add_by_after.setdefault(int(x.get("after") or 0), []).append(x)
        emitted_after: Set[Tuple[int, str]] = set()
        for h in handlers:
            pos = next((i for i, (s, _) in enumerate(seq_steps) if s == h["arm_before"]), 0)
            seq_steps.insert(pos, (f"arm-{h['step']}", ""))
        for s, smp in seq_steps:
            if isinstance(s, str) and s.startswith("loop-"):
                lp = next(x for x in loops if x["marker"] == s)
                body_ids = [a["seq_tmp"] for a in resolved if a.get("step") in lp["body_steps"] and "seq_tmp" in a][-len(lp["body_steps"]):]
                resolved.append({"step": s, "actor": "TESTER", "action": "LOOP_END",
                                 "params": {"loop_id": lp["loop_id"], "count": lp["count"], "body_steps": lp["body_steps"],
                                            "declared": lp["declared"]}, "body_seq": body_ids})
                continue
            if isinstance(s, str):
                h = next(x for x in handlers if f"arm-{x['step']}" == s)
                resolved.append({"step": s, "actor": "SS", "action": "ARM_EVENT_HANDLER",
                                 "params": {"handler_id": h["handler_id"], "trigger": h["trigger"], "respond_with_step": h["step"]}})
                continue
            p = by_step.get(s)
            if not p:
                continue
            ov = dict(overrides.get(s, {}))
            if smp:
                smp_params = next((x.get("params") or {} for x in samples if x["sample_id"] == smp), {})
                for k, val in (smp_params.get(s) or smp_params.get(str(s)) or {}).items():
                    ov.setdefault("params", {})
                    ov["params"] = {**ov["params"], k: val}
            act = _action(p, ov)
            if smp:
                act["sample"] = smp
                if not (next((x.get("params") or {} for x in samples if x["sample_id"] == smp), {})):
                    act["params"] = {**act["params"], "sample_value": next(x["value"] for x in samples if x["sample_id"] == smp)} \
                        if _is_branch_step(p, axes[0], set(), voc) and axes else act["params"]
            act["seq_tmp"] = len(resolved) + 1
            resolved.append(act)
            if (s, smp) not in emitted_after:
                emitted_after.add((s, smp))
                for x in add_by_after.get(s, []):
                    params = {k: val for k, val in x.items() if k not in ("after", "actor", "action")}
                    actor = x.get("actor") or ("UE" if str(x.get("direction")).upper() == "UL" else "SS")
                    resolved.append({"step": f"after-{s}", "actor": actor, "action": x.get("action") or "SEND", "params": params,
                                     "operation": "observe" if actor == "UE" else "send"})
        for i, a in enumerate(resolved, start=1):
            a["seq"] = i
            a["instance_id"] = f"{rid}-A{i:03d}"
            a.pop("seq_tmp", None)
            if "body_seq" in a:
                a["params"]["body_seq"] = a.pop("body_seq")
        resolved = [{"seq": a.pop("seq"), **a} for a in resolved]
        repairs += _pick_branch_values(resolved, set(select.values()))
        repairs += _align_completion_triggers(resolved, packs)
        repairs += _resolve_relative_cells(resolved, by_step, voc, set(select.values()))
        # ---- 派生字段
        values = {name: chosen[name].get("value") for name in select if name in chosen}
        setup = [str(chosen[name].get("preconditions")) for name in select if name in chosen and chosen[name].get("preconditions")]
        setup += [x for x in extra_setup if x not in setup]
        expected = [str(chosen[name].get("expected")) for name in select if name in chosen and chosen[name].get("expected")]
        subs, classes = _substitutions(resolved, handlers, by_step, ph_classes)
        run_modes = [modes.get(i) for i in crit_ids]
        mode = "formal" if "formal" in run_modes else "statistics_only"
        if mode_hint == "statistics_only" or mode_case == "statistics_only":
            mode = "statistics_only"
        # 期望建立在未经确认的假设上（如默认策略）：只采集，不出 PASS/FAIL（F04 assumption）
        assumed = [w for w in voc.get("assumption_words", []) for v in chosen.values() if w in _text(v.get("expected"))]
        if assumed and mode == "formal":
            mode = "statistics_only"
            repairs.append(f"本轮期望依赖未确认的假设（{assumed[0]}），改为仅统计")
        if subs:
            mapped = [s for s in subs if classes.get(s) in ("product_command", "external_fixture", "manual_operation")]
            if mapped:
                guards.append("以下参数须映射并回读，未映射则阻塞该步骤：" + "、".join(mapped))
        if mode == "statistics_only":
            guards.append("本轮仅采集，不输出 PASS/FAIL，忽略模板判定标记。")
        # 门限来自需求假设或工程建议、尚未经产品批准：判据保留，结论标为临时（不当作已确认的验收结论）
        provisional = [c["id"] for c in policy if c["id"] in crit_ids and c.get("mode") == "formal" and c.get("approval") == "pending"]
        if provisional and mode == "formal":
            guards.append(f"判据 {'、'.join(map(str, provisional))} 的门限未经产品批准：结论记为 PROVISIONAL，批准前不作为最终验收结论")
        if not bindings:
            bindings = {"selected_values": values} if values else {}
        verified = {t["axis"] for t in trace}
        for name in select:
            if name in chosen and name not in verified:
                trace.append({"axis": name, "value": chosen[name].get("value"),
                              "effect": "外部预置：" + (_text(chosen[name].get("preconditions"))[:80] or "未写"),
                              "verify": "执行前回读预置结果；无回读证据的轮次记 INCONCLUSIVE",
                              "status": "external_required"})
        run = {
            "run_id": rid, "run_key": run_key(select), "select": dict(select), "values": values, "mode": mode,
            "setup": setup, "bindings": bindings, "steps": [s for s, _ in seq_steps if isinstance(s, int)],
            "step_overrides": {str(k): v for k, v in sorted(overrides.items()) if k in set(steps)},
            "additional_signaling": additional, "guards": list(dict.fromkeys(guards)), "expected": expected,
            "criterion_ids": crit_ids, "resolved_sequence": resolved, "required_substitutions": subs,
            "substitution_classes": classes, "binding_trace": trace,
        }
        if criteria_text:
            run["criteria_text"] = criteria_text
        if provisional and mode == "formal":
            run["provisional_criteria"] = provisional
        if samples:
            run["samples"] = [{k: x[k] for k in ("sample_id", "value") if k in x} for x in samples]
        requires = []
        if handlers:
            run["event_handlers"] = [{k: h[k] for k in h if k != "arm_before"} for h in handlers]
            requires.append("event_handlers")
        if loops:
            run["loops"] = [{k: x[k] for k in x if k != "marker"} for x in loops]
            requires.append("loops")
            if any(not x["count"] for x in loops):
                guards.append("循环次数未写明，执行前须确认，否则本轮 BLOCKED")
        if samples:
            requires.append("samples")
        if requires:
            run["requires"] = requires
        if repairs:
            run["repairs"] = list(dict.fromkeys(repairs))
        if d:
            run["design_directive"] = d.get("provenance") or "plan_directives"
        runs.append(run)
    return {"script_plan": {"enabled": bool(runs), "runs": runs, "plan_version": PLAN_VERSION}, "criterion_policy": policy, "notes": []}


_BRANCH_PART = re.compile(r"^\s*([A-Za-z]{1,3}\d+)\s*[：:]\s*(.+?)\s*$")


def branch_pick(text: str, selected: Set[str]) -> Optional[str]:
    """“V1：Cell1；V2：Cell11” 这类按分支写的取值，按本轮选中的变体取出对应部分；不是这种写法或无法唯一确定时返回 None。"""
    parts = [x for x in re.split(r"[；;]", text) if x.strip()]
    if len(parts) < 2:
        return None
    pairs = []
    for x in parts:
        m = _BRANCH_PART.match(x)
        if not m:
            return None
        pairs.append((m.group(1), m.group(2)))
    hit = [v for k, v in pairs if k in selected]
    return hit[0] if len(hit) == 1 else None


def _pick_branch_values(resolved: List[Dict[str, Any]], selected: Set[str]) -> List[str]:
    notes = []
    for a in resolved:
        for k, v in list((a.get("params") or {}).items()):
            if isinstance(v, str):
                got = branch_pick(v, selected)
                if got is not None:
                    a["params"][k] = got
                    notes.append(f"seq {a['seq']} 的 {k} 按本轮分支取值为 {got}")
    return notes


def _resolve_relative_cells(resolved: List[Dict[str, Any]], by_step: Dict[Any, Dict[str, Any]],
                            voc: Dict[str, List[str]], selected: Optional[Set[str]] = None) -> List[str]:
    """“目标小区”等相对称呼按前一个触发动作的期望（“切换到 CellN”）落到具体小区；推不出则保留，由 SEM-REF-002 报出。"""
    rel = [w.lower() for w in voc.get("relative_cell_words", [])]
    pats = [re.compile(x, re.I) for x in voc.get("cell_transition_patterns", [])]
    notes: List[str] = []
    last_target = ""
    for a in resolved:
        p = by_step.get(a.get("step")) or {}
        exp = _text(p.get("expected"))
        exp = branch_pick(exp, selected or set()) or exp
        lead = re.match(r"^\s*(?:仅\s*)?([A-Za-z]{1,3}\d+)\s*[：:]", exp)
        if lead and selected and lead.group(1) not in selected:
            exp = ""  # 写给其他分支的期望不参与推断
        blob = exp + " " + _text(a.get("params"))
        for pat in pats:
            m = pat.search(blob)
            if m:
                last_target = m.group(1)
                break
        cell = _text((a.get("params") or {}).get("cell")).strip()
        if cell and cell.lower() in rel and last_target and cell.lower().startswith(("目标", "target")):
            a["params"] = {**a["params"], "cell": last_target}
            notes.append(f"seq {a['seq']} 的“{cell}”按前序切换目标落为 {last_target}")
    return list(dict.fromkeys(notes)) if len(notes) <= 3 else notes[:3] + [f"共 {len(notes)} 处相对小区已落到具体小区"]


CONDITIONAL_PREFIX = "当本轮需 Complete"


def _align_completion_triggers(resolved: List[Dict[str, Any]], packs) -> List[str]:
    """判据要求观测 Complete 且写明了触发条件（require），而对应 Accept 未声明该 IE 时，
    把触发条件写进 Accept 的配置实例，使配置与判据一致（规则库 complete_condition）。"""
    notes: List[str] = []
    for rule in rulebook.rules(packs, "complete_condition"):
        for pair in (rule.get("params") or {}).get("pairs") or []:
            trig = [t for t in pair.get("triggers") or []]
            # 模板上的条件式标注（“当本轮需 Complete 时…”）在轮次内落成确定值
            for a in resolved:
                prm = a.get("params") or {}
                val = _text(prm.get(pair["note_param"]))
                if prm.get("message") == pair["accept"] and val.startswith(CONDITIONAL_PREFIX):
                    a["params"] = {**prm, pair["note_param"]: val[len(CONDITIONAL_PREFIX):].lstrip("时，, ") or "分配新值并回读"}
            for i, a in enumerate(resolved):
                prm = a.get("params") or {}
                if prm.get("message") != pair["complete"] or a.get("operation") != "observe":
                    continue
                req = _text(prm.get("require"))
                hit = next((t for t in trig if t.lower() in req.lower()), None)
                if not hit:
                    continue
                acc = next((x for x in reversed(resolved[:i]) if (x.get("params") or {}).get("message") == pair["accept"]), None)
                if acc is None or any(t.lower() in _text(acc.get("params")).lower() for t in trig):
                    continue
                acc["params"] = {**acc["params"], hit: req + "（执行前回读）"}
                notes.append(f"seq {acc['seq']} {pair['accept']} 补充 {hit}，与 seq {a['seq']} 期望的 {pair['complete']} 一致（{rule['id']}）")
    accepts = {pair["accept"] for rule in rulebook.rules(packs, "complete_condition")
               for pair in (rule.get("params") or {}).get("pairs") or []}
    for a in resolved:
        prm = a.get("params") or {}
        stale = [k for k, v in prm.items() if _text(v).startswith(CONDITIONAL_PREFIX)]
        if stale and prm.get("message") not in accepts:
            a["params"] = {k: v for k, v in prm.items() if k not in stale}
            notes.append(f"seq {a['seq']} {prm.get('message')} 不是 Accept 消息，去掉模板遗留的 {'、'.join(stale)} 标注")
    return notes


def _event_handlers(item, chosen, bindings, steps, by_step, packs, voc, a_text=""):
    """规则库里的触发式响应（type=on_demand_si）：被选为“按需”的 SIB 发送步骤不进入线性序列，改为事件处理器。"""
    handlers, notes = [], []
    blob = a_text + " " + _text(bindings)
    for rule in rulebook.rules(packs, "on_demand_si"):
        prm = rule.get("params") or {}
        if not re.search(prm.get("trigger_pattern", "notBroadcasting"), blob):
            continue
        names = set(re.findall(r"SIB\d+", " ".join(_text(v.get("value")) + _text(v.get("preconditions")) for v in chosen.values())
                               + " " + " ".join(chosen.keys())))
        names.discard("SIB1")
        for sid in list(steps):
            p = by_step.get(sid) or {}
            msg = _text((p.get("params") or {}).get("message") or p.get("message"))
            if p.get("actor") != "SS" or not re.match(prm.get("sib_pattern", r"^SIB\d+"), msg) or (names and msg not in names):
                continue
            arm = next((s for s in steps if str((by_step.get(s) or {}).get("action") or "").upper() in prm.get("listen_before_actions", [])), None)
            if arm is None:
                arm = next((s for s in steps if s != sid), sid)
            steps = [s for s in steps if s != sid]
            handlers.append({"handler_id": f"EH{len(handlers) + 1}", "step": sid, "message": msg,
                             "trigger": prm.get("trigger", ""), "listen_from": f"步骤 {arm} 之前", "arm_before": arm,
                             "respond": {"action": p.get("action"), "params": p.get("params") or {}, "window": prm.get("window", "")},
                             "once": True, "no_prebroadcast": True, "on_timeout": prm.get("on_timeout", ""),
                             "rule": rule["id"], "basis": rulebook.spec_text(rule)})
            notes.append(f"步骤 {sid}（{msg}）为按需 SI：改为事件处理器，在步骤 {arm} 之前开始监听，收到请求后只响应一次，禁止预广播（{rule['id']}）")
    return handlers, steps, notes


def _substitutions(resolved, handlers, by_step, ph_classes) -> Tuple[List[str], Dict[str, str]]:
    found: List[str] = []
    classes: Dict[str, str] = {}
    blobs = [(_text(a.get("params")), _text((a.get("params") or {}).get("at") or (a.get("params") or {}).get("cmd") or "")) for a in resolved]
    blobs += [(_text(h.get("respond")), "") for h in handlers]
    for blob, cmd in blobs:
        for ph in _PH.findall(blob):
            if ph not in found:
                found.append(ph)
                classes[ph] = classify_placeholder(ph.strip("<>"), ph_classes, cmd if ph in cmd else "")
    return found, classes


def content_digest(group: List[Dict[str, Any]]) -> str:
    return hashlib.sha256(json.dumps(group, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
