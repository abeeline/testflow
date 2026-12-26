"""执行计划语义检查：在最终动作（resolved_sequence）上检查，导出前（exec_cases）和导出后（scripts/semantic_audit.py）各跑一次。

不只看字段在不在、编号连不连续：逐轮核对选值有没有落到动作、互斥动作是否并存、负向轮是否还在等正向上行、
判据是否跨分支、清理是否早于取证、占位符清单是否来自实际动作、引用是否悬空，以及规则库里按制式启用的协议约束。

每条结果：code（规则号）、severity（ERROR 阻断 / REVIEW 人工核实）、case、run（受影响轮次）、path、selected（本轮选值）、
actual（实际值）、expected（期望）、suggestion（建议改法）、basis（规范依据或规则来源）。
"""
import json
import re
from collections import Counter, defaultdict
from typing import Any, Callable, Dict, Iterable, List, Optional

from core import rulebook, run_plan

ERROR, REVIEW = "ERROR", "REVIEW"


def _t(v: Any) -> str:
    return run_plan._text(v)


def _f(code: str, case: str, run: str = "", *, path: str = "", selected: Any = None, actual: Any = None,
       expected: Any = None, suggestion: str = "", severity: str = "", basis: str = "") -> Dict[str, Any]:
    meta = rulebook.rule_meta(code)
    out = {"code": code, "severity": severity or meta.get("severity", ERROR), "title": meta.get("title", code),
           "case": case, "run": run, "path": path}
    for k, v in (("selected", selected), ("actual", actual), ("expected", expected)):
        if v not in (None, "", [], {}):
            out[k] = v
    if suggestion:
        out["suggestion"] = suggestion
    b = basis or rulebook.spec_text(meta)
    if b:
        out["basis"] = b
    return out


def _cells(item: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {str(c.get("cell_id")): c for c in run_plan.cells_of(item.get("cell_config"))}


def _msg_name(a: Dict[str, Any]) -> str:
    return _t((a.get("params") or {}).get("message"))


# ---------------------------------------------------------------- 逐轮通用检查

def check_run(item: Dict[str, Any], run: Dict[str, Any], packs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    case = str(item.get("source_tc_id") or item.get("case_id") or "")
    rid = str(run.get("run_id") or "")
    voc = rulebook.vocab(packs)
    groups = rulebook.exclusive_groups(packs)
    procedure = [p for p in item.get("procedure") or [] if isinstance(p, dict)]
    by_step = {p.get("step"): p for p in procedure}
    seq = run.get("resolved_sequence") or []
    axes = run_plan.axes_of(item)
    chosen = {a["name"]: next((v for v in a["variants"] if str(v["id"]) == str((run.get("select") or {}).get(a["name"]))), None)
              for a in axes}
    criteria = [str(x) for x in item.get("pass_criteria") or []]
    # 序列
    ints = [s.get("step") for s in seq if isinstance(s.get("step"), int)]
    if [s.get("seq") for s in seq] != list(range(1, len(seq) + 1)) or ints != list(run.get("steps") or []) \
            or not set(ints) <= set(by_step):
        out.append(_f("SEM-SEQ-001", case, rid, path="resolved_sequence", actual=ints[:30], expected=run.get("steps")))
    ids = [s.get("instance_id") for s in seq if s.get("instance_id")]
    if len(ids) != len(set(ids)):
        out.append(_f("SEM-SEQ-001", case, rid, path="resolved_sequence[].instance_id", actual="重复的动作实例标识"))
    for k in (run.get("step_overrides") or {}):
        if not str(k).isdigit() or int(k) not in by_step or int(k) not in set(ints) | {h.get("step") for h in run.get("event_handlers") or []}:
            out.append(_f("SEM-OVR-001", case, rid, path=f"step_overrides.{k}", actual=k, expected=sorted(set(ints))))
    # 引用
    msgs = {str(m.get("msg_id")) for m in item.get("message_configs") or []}
    cells = _cells(item)
    for a in seq:
        if a.get("msg_ref") and str(a["msg_ref"]) not in msgs:
            out.append(_f("SEM-REF-001", case, rid, path=f"seq {a.get('seq')}.msg_ref", actual=a["msg_ref"], expected=sorted(msgs)))
        for c in re.findall(r"\bCell\d+\b", _t((a.get("params") or {}).get("cell"))):
            if cells and c not in cells:
                out.append(_f("SEM-REF-001", case, rid, path=f"seq {a.get('seq')}.params.cell", actual=c, expected=sorted(cells),
                              suggestion="补齐小区配置或改为已定义的小区"))
        for k, v in (a.get("params") or {}).items():
            if isinstance(v, str) and run_plan.branch_pick(v, {p for p in re.findall(r"[A-Za-z]{1,3}\d+", v)}) is None \
                    and len([x for x in re.split(r"[；;]", v) if run_plan._BRANCH_PART.match(x)]) >= 2:
                out.append(_f("SEM-BIND-003", case, rid, path=f"seq {a.get('seq')}.params.{k}", actual=v,
                              selected=run.get("values"), suggestion="按本轮选中的变体取出对应取值"))
        rel_cell = _t((a.get("params") or {}).get("cell")).strip().lower()
        if rel_cell and rel_cell in {w.lower() for w in voc.get("relative_cell_words", [])}:
            out.append(_f("SEM-REF-002", case, rid, path=f"seq {a.get('seq')}.params.cell", actual=rel_cell, expected=sorted(cells),
                          suggestion="按前序切换 / 重选目标落到具体小区"))
        if a.get("actor") == "UE" and a.get("action") == "SEND" and a.get("operation") != "observe":
            out.append(_f("SEM-UL-001", case, rid, path=f"seq {a.get('seq')}", actual=a.get("operation")))
        if str(a.get("action") or "").upper() == "REPEAT":
            out.append(_f("SEM-LOOP-001", case, rid, path=f"seq {a.get('seq')}", actual="REPEAT 留在最终序列"))
        # 互斥参数
        keys = set((a.get("params") or {}).keys())
        for g in groups:
            both = [k for k in g["keys"] if k in keys]
            if len(both) >= 2:
                out.append(_f("SEM-EXCL-001", case, rid, path=f"seq {a.get('seq')} step {a.get('step')}.params",
                              selected=run.get("values"), actual=both, expected="只保留本轮选中的一项",
                              suggestion=f"用 replace_params 删除非激活键（{g.get('why', '')}）"))
    # 选值绑定
    for a_ax in axes:
        v = chosen.get(a_ax["name"])
        if not v:
            continue
        mine = _t(v.get("value"))
        sibs = [_t(s.get("value")) for s in a_ax["variants"] if s is not v and len(_t(s.get("value"))) >= 2]
        pre = _t(v.get("preconditions"))
        refs = {n for nums, _, _ in run_plan.step_refs(pre) for n in nums}
        for sib in a_ax["variants"]:
            refs |= {n for nums, _, _ in run_plan.step_refs(_t(sib.get("preconditions"))) for n in nums}
        for act in seq:
            p = by_step.get(act.get("step")) or {}
            if not p or not run_plan._is_branch_step(p, a_ax, refs, voc):
                continue
            for key, val in (act.get("params") or {}).items():
                if not isinstance(val, str) or key in ("message", "direction", "cell"):
                    continue
                left = [s for s in sibs if s in val and s not in mine and mine not in val]
                if left:
                    out.append(_f("SEM-BIND-001", case, rid, path=f"step {act.get('step')}.params.{key}", selected=mine,
                                  actual=val, expected=f"包含本轮取值“{mine}”，不含兄弟取值 {left}",
                                  suggestion="在 step_overrides 中按本轮取值改写该参数并重算占位符清单"))
        # “步骤 N 下发 <命令>”
        for nums, s, e in run_plan.step_refs(pre):
            m = re.match(r"\s*(?:下发|发送|设置为|设为|改为)\s*((?:AT|\+)[^\s；;。，]*(?:<[^<>]*>[^\s；;。，]*)*)", pre[e:])
            if not m:
                continue
            want = m.group(1)
            for n in nums:
                acts = [x for x in seq if x.get("step") == n]
                if acts and not any(want in _t(x.get("params")) for x in acts):
                    out.append(_f("SEM-BIND-001", case, rid, path=f"step {n}.params", selected=mine,
                                  actual=[x.get("params") for x in acts][:1], expected=want,
                                  suggestion="把变体声明的命令落到该步骤的实际参数"))
        # 不发生的步骤
        for nums, s, e in run_plan.step_refs(pre):
            if re.match(r"\s*[^；;。]{0,4}(?:不发生|不执行|跳过|省略)", pre[e:e + 16]):
                hit = [n for n in nums if n in ints]
                if hit:
                    out.append(_f("SEM-NEG-001", case, rid, path=f"steps {hit}", selected=mine, actual="仍在本轮序列中",
                                  expected="不执行", suggestion="从本轮 steps 删除，或改为不阻塞的负向观察"))
        # 无接入
        exp = _t(v.get("expected")) + "；" + pre
        for phrase in voc.get("no_access_phrases", []):
            for m in re.finditer(re.escape(phrase), exp):
                if re.search(r"Cell\d+|小区", exp[max(0, m.start() - 10):m.start()]):
                    continue
                for act in seq:
                    if act.get("operation") == "observe" and _msg_name(act) in voc.get("access_messages", []) \
                            and not act.get("when") and not act.get("optional") and not (by_step.get(act.get("step")) or {}).get("when"):
                        out.append(_f("SEM-NEG-001", case, rid, path=f"seq {act.get('seq')}", selected=mine,
                                      actual=f"无条件等待 {_msg_name(act)}", expected=f"本轮“{phrase}”",
                                      suggestion="删除正向等待，或改为不阻塞的负向观察"))
    # 判据
    scope = run_plan.criterion_scope(criteria, axes)
    modes = {c.get("id"): c.get("mode") for c in item.get("criterion_policy") or []}
    sel = run.get("select") or {}
    for i in run.get("criterion_ids") or []:
        if i not in modes:
            out.append(_f("SEM-CRIT-002", case, rid, path="criterion_ids", actual=i, expected=sorted(modes)))
            continue
        sc = scope.get(i)
        if sc and not all(sel.get(ax) in vids for ax, vids in sc.items() if ax in sel):
            out.append(_f("SEM-CRIT-001", case, rid, path=f"criterion {i}", selected=sel,
                          actual=criteria[i - 1][:60] if i <= len(criteria) else i,
                          expected={k: sorted(v) for k, v in sc.items()}, suggestion="本轮只取对应分支的判据"))
    if run.get("mode") == "formal" and not any(modes.get(i) == "formal" for i in run.get("criterion_ids") or []):
        out.append(_f("SEM-CRIT-002", case, rid, path="mode", actual="formal", expected="至少一条正式判据，或改为 statistics_only"))
    # 清理早于取证
    crit_text = " ".join(criteria[i - 1] for i in run.get("criterion_ids") or [] if 0 < i <= len(criteria))
    if any(w in crit_text for w in voc.get("persistence_words", [])):
        blocks: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for a in seq:
            blocks[a.get("sample") or ""].append(a)
        for smp, acts in blocks.items():
            for i, a in enumerate(acts):
                p = by_step.get(a.get("step")) or {}
                if run_plan._role(p, voc) != "cleanup":
                    continue
                later = [x for x in acts[i + 1:] if run_plan._role(by_step.get(x.get("step")) or {}, voc) == "evidence"
                         and not any(w in _t((by_step.get(x.get("step")) or {}).get("expected")) for w in voc.get("recovery_evidence_words", []))]
                if later:
                    out.append(_f("SEM-ORD-001", case, rid, path=f"step {a.get('step')}{' / ' + smp if smp else ''}",
                                  actual=f"清理在取证步骤 {[x.get('step') for x in later]} 之前", expected="取证完成后再清理",
                                  suggestion="恢复前先留存状态与寻呼证据；必须先恢复时，恢复后的结果只证明恢复可用"))
    # 样本
    if "±" in _t(run.get("values")) and not run.get("samples"):
        out.append(_f("SEM-SAMP-001", case, rid, path="values", actual=run.get("values"), expected="正负边界各自独立样本"))
    # 占位符清单
    found = []
    for a in seq:
        for ph in run_plan._PH.findall(_t(a.get("params"))):
            if ph not in found:
                found.append(ph)
    for h in run.get("event_handlers") or []:
        for ph in run_plan._PH.findall(_t(h.get("respond"))):
            if ph not in found:
                found.append(ph)
    if sorted(found) != sorted(run.get("required_substitutions") or []):
        out.append(_f("SEM-PH-001", case, rid, path="required_substitutions", actual=run.get("required_substitutions"), expected=found))
    return out


def check_variants_effect(item: Dict[str, Any], runs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """F02：同一用例的不同轮次若实际动作、消息绑定、样本、事件完全相同，选值只体现在说明里 → 须给出可验证的外部绑定。"""
    case = str(item.get("source_tc_id") or "")
    sig: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in runs:
        key = json.dumps({
            "seq": [(a.get("step"), a.get("action"), a.get("params")) for a in r.get("resolved_sequence") or []],
            "bind": {k: v for k, v in (r.get("bindings") or {}).items() if k != "selected_values"},
            "samples": r.get("samples"), "events": r.get("event_handlers"), "add": r.get("additional_signaling"),
        }, ensure_ascii=False, sort_keys=True)
        sig[key].append(r)
    out = []
    for group in sig.values():
        if len(group) < 2:
            continue
        for r in group:
            ext = [t for t in r.get("binding_trace") or [] if t.get("status") == "external_required"]
            out.append(_f("SEM-BIND-002", case, r.get("run_id", ""), path="select", selected=r.get("values"),
                          actual=f"与 {[x.get('run_id') for x in group if x is not r]} 的动作、绑定和样本相同",
                          expected="选值须改变动作 / 消息 / 外部预置之一，并可回读验证",
                          suggestion=("已登记外部预置：" + "；".join(t.get("effect", "") for t in ext)[:160] + "，执行前须回读") if ext
                          else "补充外部绑定（夹具 / 预置 / 回读项），否则隔离该轮"))
    return out


# ---------------------------------------------------------------- 规则库检查（按 type 注册）

def _rule_band_scope(item, rule, runs):
    prm = rule.get("params") or {}
    ok = {b.lower() for b in prm.get("allowed_bands") or []}
    out = []
    for cid, c in _cells(item).items():
        if "NTN" in str(c.get("rat") or "").upper() and str(c.get("band") or "").lower() not in ok:
            out.append(_f(rule["id"], str(item.get("source_tc_id") or ""), path=f"cell_config.{cid}.band",
                          actual=c.get("band"), expected=sorted(ok), severity=rule.get("severity")))
    return out


def _causes(obj: Any) -> List[int]:
    t = _t(obj)
    out = [int(x) for x in re.findall(r"#\s*(\d{1,3})(?!\d)", t)]
    if isinstance(obj, dict):
        for k, v in obj.items():
            if "cause" in str(k).lower() and str(v).strip().isdigit():
                out.append(int(v))
    return out


def _rule_nas_cause(item, rule, runs):
    doms = (rule.get("params") or {}).get("domains") or {}
    case = str(item.get("source_tc_id") or "")
    out = []

    def judge(msg: str, obj: Any, path: str, run: str = ""):
        for dname, d in doms.items():
            if msg in d.get("messages", []):
                for code in _causes(obj):
                    if code not in d.get("codes", []):
                        out.append(_f(rule["id"], case, run, path=path, actual=f"{msg} #{code}",
                                      expected=f"{dname} 原因值表内的取值", severity=rule.get("severity"),
                                      suggestion="改用本域定义的原因值；两域原因码不能通用"))
    for m in item.get("message_configs") or []:
        judge(str(m.get("message") or ""), {ie.get("path"): ie.get("value") for ie in m.get("ies") or [] if isinstance(ie, dict)},
              f"message_configs.{m.get('msg_id')}")
    for r in runs:
        for a in r.get("resolved_sequence") or []:
            judge(_msg_name(a), a.get("params"), f"seq {a.get('seq')}", r.get("run_id", ""))
    return out


def _rule_complete(item, rule, runs):
    case = str(item.get("source_tc_id") or "")
    out = []
    msgs = {str(m.get("msg_id")): m for m in item.get("message_configs") or []}
    for pair in (rule.get("params") or {}).get("pairs") or []:
        for r in runs:
            seq = r.get("resolved_sequence") or []
            for i, a in enumerate(seq):
                if _msg_name(a) != pair["complete"] or a.get("operation") != "observe" or a.get("when"):
                    continue
                acc = next((x for x in reversed(seq[:i]) if _msg_name(x) == pair["accept"]), None)
                if acc is None:
                    continue
                blob = _t(acc.get("params")) + _t(msgs.get(str(acc.get("msg_ref") or ""), {}).get("ies"))
                if not any(t.lower() in blob.lower() for t in pair.get("triggers") or []):
                    out.append(_f(rule["id"], case, r.get("run_id", ""), path=f"seq {acc.get('seq')} {pair['accept']}",
                                  actual="Accept 未声明触发 Complete 的 IE", expected=f"{pair['note_param']}：{pair['note_value']}",
                                  severity=rule.get("severity"),
                                  suggestion="在 Accept 中分配新标识并回读，或不以缺少 Complete 判失败"))
    return out


def _rule_rat_domain(item, rule, runs):
    prm = rule.get("params") or {}
    case = str(item.get("source_tc_id") or "")
    cells = _cells(item)
    out = []
    for r in runs:
        for a in r.get("resolved_sequence") or []:
            msg = _msg_name(a)
            cid = next(iter(re.findall(r"\bCell\d+\b", _t((a.get("params") or {}).get("cell")))), "")
            rat = str((cells.get(cid) or {}).get("rat") or "").upper()
            if not rat:
                continue
            bad = (rat in ("LTE", "EUTRA", "E-UTRA") and msg in prm.get("5GS", [])) or \
                  (rat.startswith("NR") and msg in prm.get("EPS", []))
            if bad:
                out.append(_f(rule["id"], case, r.get("run_id", ""), path=f"seq {a.get('seq')}", actual=f"{cid}（{rat}）上的 {msg}",
                              expected="消息域与小区制式一致", severity=rule.get("severity")))
    return out


def _rule_on_demand_si(item, rule, runs):
    prm = rule.get("params") or {}
    case = str(item.get("source_tc_id") or "")
    out = []
    for r in runs:
        blob = _t(r.get("bindings")) + _t(r.get("setup"))
        if not re.search(prm.get("trigger_pattern", "notBroadcasting"), blob):
            continue
        if not r.get("event_handlers"):
            out.append(_f(rule["id"], case, r.get("run_id", ""), path="event_handlers", actual="按需 SI 仍按线性序列",
                          expected="监听起点、触发条件、响应窗口、一次性处理结构化", severity=rule.get("severity")))
    return out


def _rule_cho(item, rule, runs):
    prm = rule.get("params") or {}
    case = str(item.get("source_tc_id") or "")
    out = []
    for m in item.get("message_configs") or []:
        ies = [ie for ie in m.get("ies") or [] if isinstance(ie, dict)]
        defined = set()
        for ie in ies:
            if re.search(r"measIdToAddModList.*\.measId$", str(ie.get("path") or "")):
                try:
                    defined.add(int(ie.get("value")))
                except (TypeError, ValueError):
                    pass
        for r in runs:
            for k, v in (r.get("bindings") or {}).items():
                if k == f"{m.get('msg_id')}.condExecutionCond-r16" and isinstance(v, list):
                    if len(v) > prm.get("max_cond", 2) or (defined and not set(v) <= defined):
                        out.append(_f(rule["id"], case, r.get("run_id", ""), path=k, actual=v,
                                      expected=f"1..{prm.get('max_cond', 2)} 个已定义 measId {sorted(defined)}", severity=rule.get("severity")))
            choice = {c for c in prm.get("choice_members") or [] for ie in ies if c in str(ie.get("path") or "")}
            bound = {c for c in prm.get("choice_members") or [] for k in (r.get("bindings") or {}) if c in k}
            if len(bound) >= 2:
                out.append(_f(rule["id"], case, r.get("run_id", ""), path="bindings", actual=sorted(bound),
                              expected="同一 condEventId CHOICE 只选一个", severity=rule.get("severity")))
            del choice
    return out


def _rule_delegate(item, rule, runs):
    from core import design_rules
    prm = rule.get("params") or {}
    out = []
    try:
        issues = design_rules.check(item)
    except Exception:  # 旧格式数据：委托检查失败不影响其余规则
        return out
    for i in issues:
        if i.get("rule") == prm.get("rule"):
            out.append(_f(rule["id"], str(item.get("source_tc_id") or ""), path=i.get("where", ""), actual=i.get("message", "")[:120],
                          severity=rule.get("severity")))
    return out


RULE_TYPES: Dict[str, Callable] = {
    "band_scope": _rule_band_scope, "nas_cause_domain": _rule_nas_cause, "complete_condition": _rule_complete,
    "rat_message_domain": _rule_rat_domain, "on_demand_si": _rule_on_demand_si, "cho_meas_refs": _rule_cho,
    "delegate": _rule_delegate,
}


# ---------------------------------------------------------------- 入口

def check_item(item: Dict[str, Any], packs: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    packs = packs if packs is not None else rulebook.packs_for(str(item.get("rat") or ""), str(item.get("design_release") or ""))
    plan = item.get("script_plan") or {}
    runs = plan.get("runs") or []
    case = str(item.get("source_tc_id") or "")
    out: List[Dict[str, Any]] = []
    if bool(runs) != bool(plan.get("enabled")):
        out.append(_f("SEM-SEQ-001", case, path="script_plan.enabled", actual=plan.get("enabled"), expected=bool(runs)))
    for r in runs:
        out += check_run(item, r, packs)
    out += check_variants_effect(item, runs)
    if runs:
        axes = run_plan.axes_of(item)
        for a in axes:
            used = {str((r.get("select") or {}).get(a["name"])) for r in runs if a["name"] in (r.get("select") or {})}
            missing = [str(v["id"]) for v in a["variants"] if str(v["id"]) not in used]
            if missing:
                out.append(_f("SEM-AXIS-001", case, path=f"axis {a['name']}", actual=missing, expected="每个取值至少一轮"))
    for rule in rulebook.rules(packs):
        fn = RULE_TYPES.get(rule.get("type") or "")
        if fn:
            out += fn(item, rule, runs if plan.get("enabled") else [])
    return out


def check_bundle(bundle: Dict[str, Any]) -> List[Dict[str, Any]]:
    items = bundle.get("cases") or bundle.get("items") or []
    out = []
    for it in items:
        out += check_item(it)
    return out


def summarize(findings: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    f = list(findings)
    return {"counts": dict(Counter(x["severity"] for x in f)), "by_code": dict(Counter(x["code"] for x in f)),
            "runs_affected": len({x.get("run") for x in f if x.get("run")})}
