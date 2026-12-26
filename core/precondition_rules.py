"""跨字段 / 跨层前提规则（领域规则表）。

一条用例声称要验证某个行为（触发条件写在测试目的、步骤、期望或判据里），就必须在配置里真正打开让这个行为发生的开关。
比如“调度 HARQ 进程 16 以上”需要 5 bit 的 HARQ 进程号字段，“TAR 触发 SR”需要 timingAdvanceSR-r17=enabled。
漏了配置，UE 按规范就不会有被测行为，用例要么跑错场景，要么把正确行为判成失败。

规则只看字段和文字，不看用例编号。新增领域规则：往 RULES 里加一项，或在数据目录放
domain_rules/*.json（同样的字段），启动时自动加载。

字段：
- id / title / spec：规则编号、说明、规范依据；
- trigger：正则（全部满足），匹配“声称要测”的文字（测试目的、步骤、期望、判据、消息）；
- requires：正则列表，任一出现在配置里（消息 IE、小区 / 核心网 / UE 配置、初始条件、步骤参数）即满足；
- context：可选 {正则: requires}，按第一个 trigger 命中的那句话的上下文（如上行 / 下行）换一组要求；
- negative：可选正则，用例明确写了“不配置 / 缺省 / 去掉”该字段，视为有意的负测，不报；
- severity：error / warn。
"""
import json
import os
import re
from typing import Any, Dict, List

from core.design_rules import ERROR, WARN, _issue, _text

# “HARQ 进程 16”“进程（如 16）”“HARQ process ID = 31”；“16 个进程”是数量，不算
_HIGH_PID = (r"(?:HARQ\s*(?:进程)?\s*(?:ID|号|process(?:\s*ID)?)?|进程\s*(?:号|ID)?)\s*(?:[=:：]|[（(]如)?\s*"
             r"(?:1[6-9]|2\d|3[01])(?![\d个])")

RULES: List[Dict[str, Any]] = [
    {
        "id": "PRE-HARQ-5BIT",
        "title": "调度 HARQ 进程号 ≥16 需要 5 bit 进程号字段",
        "spec": "TS 38.212 §7.3.1.1.2 / §7.3.1.2.2；TS 38.331 PDSCH-Config / PUSCH-Config",
        "trigger": [_HIGH_PID,
                    # 只有 DCI 动态调度才要在 DCI 里携带进程号；CG / SPS 的进程号按公式推算，不需要 5 bit 字段
                    r"DCI\s*[01]_1|动态调度|PDCCH\s*调度|调度\s*(?:HARQ\s*)?(?:进程|process)|调度\s*(?:PUSCH|PDSCH)|SCHEDULE_[UD]L|schedul\w*\s+(?:HARQ\s*)?process"],
        "context": {
            r"PUSCH|上行|\bUL\b|DCI\s*0_1": [r"harq-ProcessNumberSizeDCI-0-1-r17"],
            r"PDSCH|下行|\bDL\b|DCI\s*1_1": [r"harq-ProcessNumberSizeDCI-1-1-r17"],
        },
        "requires": [r"harq-ProcessNumberSizeDCI-[01]-1-r17"],
        "negative": r"(不配置|缺省|去掉|未配置|不带)[^。；]{0,30}harq-ProcessNumberSizeDCI",
        "severity": ERROR,
        "message": "用例要调度 HARQ 进程号 16 以上，但没有配置 5 bit 进程号字段（{need}）：DCI 里只有 4 bit，UE 无法解出 16–31，"
                   "按正常调度判定会误判。请在活动 BWP 的 PDSCH-Config / PUSCH-Config 补上，并保留回退 DCI（4 bit）对照",
    },
    {
        "id": "PRE-HARQ-32",
        "title": "使用 16 以上的 HARQ 进程需要配置 32 个进程",
        "spec": "TS 38.331 nrofHARQ-ProcessesForPDSCH-v1700 / nrofHARQ-ProcessesForPUSCH-r17",
        "trigger": [_HIGH_PID],
        "requires": [r"nrofHARQ-ProcessesFor(?:PDSCH|PUSCH)-(?:v1700|r17)", r"\bn32\b", r"32\s*个\s*(?:HARQ\s*)?进程"],
        "negative": r"(不配置|缺省|未配置)[^。；]{0,30}(n32|nrofHARQ)",
        "severity": ERROR,
        "message": "用例要使用 HARQ 进程 16 以上，但没有配置 32 个进程（nrofHARQ-ProcessesForPDSCH-v1700 / PUSCH-r17 = n32）",
    },
    {
        "id": "PRE-SPS-FIRST-FEEDBACK",
        "title": "禁用反馈的 SPS 进程首包仍反馈，取决于 harq-FeedbackEnablingforSPSactive-r17",
        "spec": "TS 38.331 BWP-DownlinkDedicated；TS 38.213 §9.1.2 / §9.1.3",
        "trigger": [r"SPS", r"(首|第一|first)", r"(禁用|去使能|disabled|关闭|disable)", r"(HARQ|反馈|ACK)"],
        "requires": [r"harq-FeedbackEnablingforSPSactive-r17"],
        "negative": r"(不配置|缺省|去掉|未配置)[^。；]{0,30}harq-FeedbackEnablingforSPSactive",
        "severity": ERROR,
        "message": "用例要验证禁用反馈的 SPS 进程首包仍反馈，但没有写 harq-FeedbackEnablingforSPSactive-r17：该字段缺省时首包也不反馈，"
                   "请分“字段为 true / 字段缺省”两组写各自预期",
    },
    {
        "id": "PRE-TAR-SR",
        "title": "TAR 触发 SR 需要 timingAdvanceSR-r17=enabled",
        "spec": "TS 38.321 §5.4.8 / §5.4.4",
        "trigger": [r"\bTAR\b|Timing\s*Advance\s*Report", r"(\bSR\b|调度请求|scheduling\s*request)", r"(触发|trigger|关联|associated|待发|pending)"],
        "requires": [r"timingAdvanceSR-r17"],
        "negative": r"(不使能|不配置|缺省|去掉|未配置|disabled)[^。；]{0,30}timingAdvanceSR",
        "severity": ERROR,
        "message": "用例依赖 TAR 触发 SR / RA，但没有配置 tar-Config-r17.setup.timingAdvanceSR-r17 = enabled：未使能时 TAR 不会触发 SR，"
                   "按“收到 SR”判定会误判。还要写明有效 SR 资源、UL-SCH 资源不足、隔离其他 SR 来源",
    },
    {
        "id": "PRE-CAUSE15-SAT",
        "title": "#15 禁用卫星接入需要写明安全前提和终端策略",
        "spec": "TS 24.501 §5.5.1.2.5 / §9.11.3.109",
        "trigger": [r"(#\s*15|cause\s*#?\s*15|原因值?\s*#?\s*15)", r"(卫星|satellite|Sat-NR|NTN)", r"(禁用|禁止|forbid|barred|disable)"],
        "requires": [r"(完整性|integrity|安全上下文|security\s*context|已保护|protected)"],
        "negative": r"(未保护|不带完整性|无安全上下文)",
        "severity": WARN,
        "message": "用例要求 #15 后禁用卫星 NG-RAN，但没有写 NAS 安全上下文 / 完整性校验前提和终端是否允许按 #15 禁用的策略："
                   "这些条件不满足时 UE 只做 TAI 级禁止，不能要求 PLMN 级禁用",
    },
    {
        "id": "PRE-T430-EPOCH",
        "title": "T430 计时要以 epochTime 和有效期为原点",
        "spec": "TS 38.331 §5.2.2.4.21 / §5.2.2.6",
        "trigger": [r"T430"],
        "requires": [r"epochTime", r"epoch\s*time", r"历元"],
        "severity": WARN,
        "message": "用例涉及 T430 但没有写 epochTime（时间原点）：T430 从 epochTime 起算有效期，未写原点无法确定到期时刻和判定窗口",
    },
    {
        "id": "PRE-RLC-STATUS-ISOLATE",
        "title": "按重组定时器判定 STATUS 要排除其他 STATUS 触发",
        "spec": "TS 38.322 §5.3.4",
        "trigger": [r"t-Reassembly", r"STATUS"],
        "requires": [r"t-StatusProhibit", r"P\s*=\s*0", r"poll\s*(位|bit)?\s*=?\s*0", r"不置\s*P"],
        "severity": WARN,
        "message": "用例按 t-Reassembly 到期判定 STATUS PDU，但没有写 t-StatusProhibit 或 Poll 位控制：轮询或其他触发也会产生 STATUS，"
                   "时间判定会被干扰",
    },
]


def _load_extra() -> List[Dict[str, Any]]:
    base = os.environ.get("TESTFLOW_DATA_DIR") or ""
    d = os.path.join(base, "domain_rules") if base else ""
    out: List[Dict[str, Any]] = []
    if d and os.path.isdir(d):
        for name in sorted(os.listdir(d)):
            if name.endswith(".json"):
                try:
                    with open(os.path.join(d, name), encoding="utf-8") as f:
                        data = json.load(f)
                    out.extend(r for r in (data if isinstance(data, list) else [data]) if isinstance(r, dict) and r.get("id"))
                except (OSError, ValueError):
                    continue
    return out


def rules() -> List[Dict[str, Any]]:
    return RULES + _load_extra()


def _claim_text(v: Dict[str, Any]) -> str:
    raw = v["raw"]
    parts = [_text(raw.get("test_purpose")), _text(raw.get("title")), _text(raw.get("scenario"))]
    parts += [_text(p.get("action")) + " " + _text(p.get("params")) + " " + _text(p.get("expected")) + " " + _text(p.get("message"))
              for p in v["procedure"]]
    parts += v["criteria"]
    parts += [_text(pv) for pv in v["variations"]]
    return "\n".join(parts)


def _config_text(v: Dict[str, Any]) -> str:
    raw = v["raw"]
    parts = []
    for m in v["messages"]:
        for ie in m.get("ies") or []:
            if isinstance(ie, dict):
                parts.append(f"{ie.get('path')} = {_text(ie.get('value'))}")
    for k in ("configuration", "cell_config", "core_config", "ue_config", "test_parameters", "initial_conditions",
              "preconditions", "ue_preconditions", "key_parameters"):
        parts.append(_text(raw.get(k)))
    parts += [_text(p.get("params")) for p in v["procedure"]]
    parts += [_text(x.get("preconditions")) for pv in v["variations"] for x in pv.get("variants") or [] if isinstance(x, dict)]
    return "\n".join(parts)


def check(v: Dict[str, Any]) -> List[Dict[str, str]]:
    claim = _claim_text(v)
    config = _config_text(v)
    everything = claim + "\n" + config
    out: List[Dict[str, str]] = []
    for r in rules():
        trig = r.get("trigger") or []
        if not trig or not all(re.search(t, claim, re.I) for t in trig):
            continue
        if r.get("negative") and re.search(r["negative"], everything, re.I):
            continue
        near = "\n".join(x for x in re.split(r"[\n。；]", claim) if re.search(trig[0], x, re.I))
        needs = [reqs for ctx, reqs in (r.get("context") or {}).items() if re.search(ctx, near, re.I)]
        if not needs:
            needs = [r.get("requires") or []]
        missing = [reqs for reqs in needs if reqs and not any(re.search(q, config, re.I) for q in reqs)]
        if not missing:
            continue
        need = "、".join(dict.fromkeys(q.replace("\\b", "").replace("\\s*", " ") for reqs in missing for q in reqs[:1]))
        out.append(_issue(r["id"], r.get("severity") or WARN, r.get("title", ""),
                          str(r.get("message") or r.get("title")).replace("{need}", need)
                          + (f"（依据：{r['spec']}）" if r.get("spec") else "")))
    return out
