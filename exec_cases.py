"""把测试用例（3GPP 风格 TCD）落地为各执行平台可直接使用的 JSON case。

做法：先由 TCD 确定性投影出各平台草稿（core/tcd.py: project），草稿已包含 TCD 的全部配置、消息内容和步骤；
再交给各路线 LLM 做平台适配（Amarisoft 动作、仪表消息模板、自然语言 goal / AT 指令），
LLM 结果缺的字段用草稿补齐，LLM 不可用时直接用草稿，所以信息不会在这一步丢失。

每条测试用例按验收方案分流到四条路线：
- artemis:   手机实网系统测试，导出 Artemis 用例库格式（artemis-case-library v1, profile=flash）
- at_agent:  模组 AT 实网测试，导出 AT Agent 用例库格式（artemis-case-library v1, profile=at）
- amarisoft: Amarisoft 模拟基站，导出给 Amarisoft Agent 的 case（关键 PHY/协议参数 + 步骤 + 期望信令）
- protocol:  协议分析仪 / 仿真仪表，导出协议流程测试需求（关键消息模板 + IE 覆盖值、信令流程、检查点），供 PRTest 后续落地
"""
import asyncio
import copy
import datetime as dt
import hashlib
import json
import re
import uuid
from typing import Any, Dict, List, Optional, Tuple

from pocketflow import AsyncNode
from core import run_plan, semantic_check, rulebook
from core import amarisoft_kb, asn1_paths, clarify_sync, crosscheck, design_rules, export_gate, ie_gate, l3_ies, spec_kb, verdict
from core.clarification import pending_ids
from core.events import emit
from core.grouping import ensure_suite, suite_tree
from core.llm import generate_json, run_split_on_truncate
from core.quality import uncovered_thresholds
from core.tcd import normalize_tcd, owner_message, project, summarize_for_prompt
from utils.paths import prompt_path
from utils.req_configs import (blob_of, config_status, extract_config_lines, name_key, normalize_explicit_configs,
                               value_present, value_tokens)

ROUTES = ["artemis", "at_agent", "amarisoft", "protocol"]

ROUTE_LABELS = {
    "artemis": "Artemis 手机实网用例",
    "at_agent": "AT Agent 模组实网用例",
    "amarisoft": "Amarisoft 模拟基站用例",
    "protocol": "协议流程测试需求（PRTest）",
}

ROUTE_PROMPTS = {
    "artemis": "exec_case_artemis.txt",
    "at_agent": "exec_case_at_agent.txt",
    "amarisoft": "exec_case_amarisoft.txt",
    "protocol": "exec_case_protocol.txt",
}

ROUTE_LIST_KEY = {"artemis": "cases", "at_agent": "cases", "amarisoft": "cases", "protocol": "items"}

# 每次 LLM 调用处理的用例数。协议需求要逐条展开消息 IE，输出很长，分小批并行生成。
ROUTE_BATCH_SIZE = {"artemis": 6, "at_agent": 6, "amarisoft": 3, "protocol": 2}

# 各路线 item 至少要有的字段，缺了就让 LLM 重试。
ROUTE_ITEM_REQUIRED = {
    "amarisoft": ["source_tc_id", "cell_config", "procedure"],
    "protocol": ["source_tc_id", "message_configs", "signaling_flow"],
}

# 基站/仪表路线要逐项核对“需求写明的配置”是否落到了这些字段里。
CONFIG_ROUTES = ("amarisoft", "protocol")
ROUTE_CONFIG_FIELDS = {
    "amarisoft": ["cell_config", "core_config", "key_parameters", "message_configs", "procedure", "expected_signaling"],
    "protocol": ["cell_config", "core_config", "ue_config", "test_parameters", "message_configs", "procedure", "signaling_flow",
                 "parameter_variations", "checkpoints"],
}

# 写进 bundle 的字段说明，方便下游 Agent 不看文档也能理解每个字段。
FIELD_GUIDE = {
    "amarisoft": {
        "source_tc_id": "来源测试用例编号",
        "test_purpose": "3GPP 测试目的：with（初始状态）/ when（触发）/ then（期望行为）",
        "technique": "测试技术：normal / abnormal / boundary / timer / collision / mobility / interworking / capability / performance / stability",
        "rat": "制式：LTE / NR_SA / NR_NSA / NB-IoT / LTE-M / NR_NTN",
        "ue_preconditions": "UE 初始状态与前置流程（preamble）",
        "cell_config": "小区/PHY 关键参数（band、dl_arfcn/ssb_arfcn、bandwidth_mhz、scs_khz、tdd_pattern、plmn、tac、cell_id、功率、SIB 字段等），按此生成 enb/gnb 配置",
        "core_config": "核心网/NAS 参数（注册接受/拒绝及 cause、T3412/T3512/T3324 等定时器、PSM/eDRX、APN/DNN、IMS、鉴权），按此生成 mme 配置",
        "key_parameters": "本用例要验证或扫描的关键参数：name、value 或 values、layer、purpose；各取值的前置或预期不同时用 variants 逐个列出",
        "message_configs": "需要定制的 RRC/NAS 消息：msg_id、message、direction、purpose、ies[{path, value, note}]，path 为 ASN.1 字段路径",
        "procedure": "有序步骤：step、actor（SS=基站侧，UE=被测终端，TESTER=终端侧操作）、action（英文动作名）、params（具体取值，含 message/direction）、"
                     "expected、verdict（是否判定点）、timing（时序/定时器约束，可无）、msg_ref（引用 message_configs 的 msg_id，可无）、"
                     "via（该步骤经哪条通道执行或观测，按 core/rules/routes/amarisoft.json 标注）",
        "expected_signaling": "期望信令序列：layer、direction、message、key_ies",
        "pass_criteria": "通过标准（保留原用例数值门限）；以“统计项”开头的只记录结果，不计入 PASS/FAIL",
        "references": "3GPP 规范条款",
        "requirement_configs": "需求原文写明的配置及落地情况：status=applied 已落到上面字段，patched 生成结果里没有、已按需求原值补入（applied_to 写明补到哪），not_applicable 不适用（note 说明），conflict 与用例取值冲突，pending_clarification 需求取值与规范不符、待需求方澄清（未写入）",
        "open_points": "执行前仍需确认的问题",
        "status": "pending_clarification = 待澄清：需求或消息 IE 还有没定的问题（见 blocked_by），澄清前不要执行；没有该字段表示可执行",
        "verdict_mode": "判定资格：formal 执行后按实际结果正式判定；statistics_only 只采集统计、验收门限未批准不出 PASS/FAIL；"
                        "blocked 配置或流程有冲突（见 verdict_reasons），不进入自动判定；pending_clarification 待澄清不执行；"
                        "out_of_scope 产品确认不在本类测试范围（见 scope），保留编号和追溯、不调度。没有执行就没有结果，不能由 ready 推导 PASS",
        "verdict_reasons": "不是 formal 的原因",
        "scope": "范围决定（只在产品确认不在本类测试范围时出现）：status=out_of_scope、reason、decided_by、date、clarifications、superseded_open_points",
        "preflight": "执行前必须回读确认的项（如公共射频预置的最终 DL/UL、SSREF、GSCN、Point A、kSSB、CORESET#0），结果要附回读证据",
        "blocked_by": "待澄清的原因（IE 不符合 TS 38.331 ASN.1、所属需求的阻塞澄清问题）",
        "message_configs[].ies[].asn1": "IE 按 TS 38.331 ASN.1 核对的结论：ok / fixed（已改正，fixed_from 是原路径）/ warning / error / unchecked（非 RRC 消息）",
        "amarisoft_kb": "Amarisoft 知识库（amarisoft-kb MCP）查到的参考：template 按制式和场景取的配置模板（Tier 1 实验室跑通优先）；"
                        "params 参数名在官方参数库里的完整嵌套路径 / 类型 / 默认值 / 取值范围（写 .cfg 以它为准），params_not_found 是没查到的"
                        "（可能是描述性名字，写配置前用 lookup_amarisoft_param 再核对）；arfcn_check 频点 / SSB 计算器的结果，problems 非空的已写进 open_points；"
                        "cn_nas_abnormal 负向 NAS / 核心网场景的拒绝原因注入参数和免重启 Remote API；kb_version 知识库版本。没有该字段表示知识库未配置或没查到",
        "agent_rules": "（顶层）下游 Agent 使用 3gpp-kb / amarisoft-kb 的作业规范：写配置和脚本前查字段、上机前预校验、失败先定性",
        "knowledge_bases": "（顶层）本文件生成时接入的知识库 MCP 地址（不含 API Key），下游 Agent 接同样的地址",
    },
    "protocol": {
        "source_tc_id": "来源测试用例编号",
        "test_purpose": "3GPP 测试目的：with（初始状态）/ when（触发）/ then（期望行为）",
        "technique": "测试技术：normal / abnormal / boundary / timer / collision / mobility / interworking / capability / performance / stability",
        "layers": "被测协议层",
        "preconditions": "进入被测流程前 UE 状态",
        "cell_config": "仪表侧小区基础配置，统一为 {cells: [...]}（单小区也是数组）；每个小区 dl_arfcn / ul_arfcn / ssb_arfcn、bandwidth_mhz、scs_khz、pci、plmn、tac；"
                       "字段名只用 ASCII，说明性内容在 notes[{label, value}]；NTN 小区带 orbit_profile（轨道类型/高度/波束/上行同步参考点/scenario_ref）"
                       "和 channel_profile（信道模型/强弱场/多普勒时延按星历自动），只描述场景，完整轨道根数和衰落参数用仪表 3GPP 预置；"
                       "判定依赖的具体数值在 profile.explicit，explicit_reason 写原因；source 以 export_gate 开头的是导出时按说明提取或按仪表典型配置补的",
        "core_config": "仪表侧核心网/NAS 配置（注册接受/拒绝及 cause、NAS 定时器、APN/DNN 等）",
        "ue_config": "UE 侧设置和 UE 本地行为参数（如 UE 侧 NAS 定时器取值），不是仪表下发的消息内容",
        "test_parameters": "需求写明、但不属于小区 / 核心网 / UE / 某条消息的测试参数（门限、次数等）",
        "procedure": "完整的有序步骤，执行以它为准：step、actor（SS=仪表侧，UE=被测终端，TESTER=终端侧操作）、action（英文动作名）、params、"
                     "expected、verdict（是否判定点）、timing、msg_ref。改位置、改功率、注入故障、等待、恢复这类非消息动作只出现在这里",
        "message_configs": "仪表要下发/校验的关键消息：msg_id、message、template、direction、ies[{path, value, note, vary}]，path 为 ASN.1 字段路径，按此写消息模板 XML 覆盖值",
        "signaling_flow": "procedure 中信令步骤的视图：seq、step（对应 procedure 的步骤号）、direction、layer、message、config_ref（引用 msg_id）、key_ies、timing",
        "parameter_variations": "需要扫描的参数，name 对应 ies[].vary；各取值的前置或预期不同时用 variants 逐个列出（id、value、preconditions、expected）：每个 variant 单独执行一轮，"
                                "preconditions 写明改哪个字段或哪一步，expected 是这一轮自己的判据",
        "checkpoints": "逐项检查点",
        "pass_criteria": "通过标准；以“统计项”开头的只记录结果，不计入 PASS/FAIL",
        "requirement_configs": "需求原文写明的配置及落地情况：status=applied 已落到上面字段，patched 生成结果里没有、已按需求原值补入（applied_to 写明补到哪），not_applicable 不适用（note 说明），conflict 与用例取值冲突，pending_clarification 需求取值与规范不符、待需求方澄清（未写入），missing 没有落地且无法确定该放在哪（见 open_points）",
        "references": "3GPP 规范条款",
        "open_points": "落地前仍需确认的问题",
        "status": "pending_clarification = 待澄清：需求或消息 IE 还有没定的问题（见 blocked_by），澄清前不要编写 XML / 执行；没有该字段表示可执行",
        "verdict_mode": "判定资格：formal 执行后按实际结果正式判定；statistics_only 只采集统计、验收门限未批准不出 PASS/FAIL；"
                        "blocked 配置或流程有冲突（见 verdict_reasons），不进入自动判定；pending_clarification 待澄清不执行；"
                        "out_of_scope 产品确认不在本类测试范围（见 scope），保留编号和追溯、不调度。没有执行就没有结果，不能由 ready 推导 PASS",
        "verdict_reasons": "不是 formal 的原因",
        "scope": "范围决定（只在产品确认不在本类测试范围时出现）：status=out_of_scope、reason、decided_by、date、clarifications、superseded_open_points",
        "preflight": "执行前必须回读确认的项（如公共射频预置的最终 DL/UL、SSREF、GSCN、Point A、kSSB、CORESET#0），结果要附回读证据",
        "blocked_by": "待澄清的原因（IE 不符合 TS 38.331 ASN.1、所属需求的阻塞澄清问题）",
        "message_configs[].ies[].asn1": "IE 核对结论：RRC 按 TS 38.331 ASN.1，NAS 按 TS 24.501 消息 IE 表，MAC CE 按 TS 38.321 LCID 表；"
                                        "ok / fixed（已改正，fixed_from 是原路径，value_from 是原取值）/ warning / error / unchecked（不在以上范围）",
        "export_fixes": "导出闸门做的结构整理（cells[] 归一、vary 指向扫描项名、中文键挪进 notes 等），便于审阅",
        "tester_actions": "（顶层）全部 TESTER 侧动作及出现的用例，下游按实验室 DUT 钩子（ADB / AT / GNSS 模拟器）映射",
        "spec_baseline": "（顶层）本文件核对所依据的规范版本",
        "content_sha256": "（顶层）items 内容摘要；内容变了摘要就变，下游据此判断是不是同一份稿",
    },
}

PLAN_GUIDE = {
    "procedure": "步骤模板。只按 script_plan.runs 展开执行，禁止按模板顺序直接串行下发",
    "criterion_policy": "每条判据：id（pass_criteria 的 1 起始序号）、mode（formal / statistics_only / pending_clarification / out_of_scope）、"
                        "source（requirement / spec / engineering / design / requirement_or_assumption，启发式推断）、approval（pending 表示未经产品批准）、"
                        "applies_to（只对这些分支生效）。轮次限制优先于用例和条目",
    "script_plan": "唯一调度入口（plan_version 见此字段）。enabled=false 禁止生成或下发。每个 runs 元素独立复位",
    "script_plan.runs": "逐轮实例：run_id、run_key（稳定键：轴名=变体号）、select / values（本轮选值）、mode、setup、bindings（消息字段绑定，"
                        "没有时为 selected_values）、binding_trace（选值→生效位置→验证方式；status=external_required 须执行前回读）、steps、"
                        "step_overrides（params 逐键覆盖，replace_params 全量替换并删除未列出的键，值为 OMIT 表示连子字段删除）、"
                        "additional_signaling、guards、expected、criterion_ids、criteria_text（替换同号判据文字）、resolved_sequence、"
                        "required_substitutions / substitution_classes（产品命令 / 运行时变量 / 外部夹具 / 人工操作）、samples（同一轮的独立样本）、"
                        "event_handlers（触发式响应）、loops（循环体只出现一次 + LOOP_END）、requires（执行器必须支持的能力）、repairs（生成时的通用修复说明）、"
                        "status=blocked + blocked_by（本轮被语义检查隔离，其余轮次照常）",
    "resolved_sequence": "已合并步骤覆盖、附加信令、样本、事件监听与循环的本轮动作列表。按 seq 调度一次；instance_id 唯一；step 回指模板（after-N 为附加信令）；"
                         "UE SEND 只监听（operation=observe）。读不懂 requires 中能力的执行器必须报 BLOCKED，不得退回模板串行",
    "result_policy": "缺前提或未映射控制项 BLOCKED，能力不适用 N/A，抓取不全、回读不符或证据不足 INCONCLUSIVE。只有满足证据条件的 formal 子项可 PASS/FAIL；"
                     "statistics_only 不判分；未执行项不计入通过率",
    "plan_check": "导出前语义检查（core/semantic_check.py）的结果：errors / reviews 计数与逐条 findings（code、run、path、actual、expected、suggestion、basis）",
    "design_release": "设计依据的 3GPP Release（按 IE 后缀和引用推断，设备端须核实支持版本）",
}
for _r in ("amarisoft", "protocol"):
    FIELD_GUIDE[_r].update(PLAN_GUIDE)
SOURCE_LINES_NOTE = ("需求原文中的配置行（原样摘录）。status：covered=取值都已出现在本文件的 case 中，partial=部分出现，"
                     "other_route=不在本文件、但已出现在其他执行平台的用例中（见 found_in），not_found=所有平台的用例里都没有，请人工确认是否遗漏；"
                    "superseded=原文字段已被需求澄清替换（见 replaced_by），澄清后的字段已配置。covered 只表示取值已写进用例，不表示已执行或已通过")

MODULE_FORM_FACTORS = {"通信模组", "车载模组"}
PHONE_FORM_FACTORS = {"智能手机", "功能手机", "穿戴产品"}

# 与 Artemis / AT Agent 的 PortableCaseTask 字段上限保持一致（导入接口 extra=forbid）。
_TITLE_MAX = 120
_GOAL_MAX = 20000
_TEXT_MAX = 4000
_GROUP_MAX = 80
_CODE_MAX = 120
_REQ_MAX = 2000

# 稳定的命名空间，同一个 tc_id 每次导出得到同一个 id，重复导入时平台能识别。
_CASE_NS = uuid.UUID("6f1c2a52-9d0e-4b7e-8f43-7a1d2c5e9b10")


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return "；".join(_text(v) for v in value if _text(v))
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False)
    return str(value).strip()


def _cut(value: Any, limit: int) -> str:
    s = _text(value)
    return s if len(s) <= limit else s[: limit - 1] + "…"


def _form_factors(product_profile: Dict[str, Any]) -> set:
    selected = (product_profile or {}).get("selected") or {}
    values = selected.get("form_factor") if isinstance(selected, dict) else None
    return set(values or [])


def route_for_testcase(tc: Dict[str, Any], product_profile: Dict[str, Any]) -> str:
    env = str(((tc.get("test_environment") or {}).get("primary")) or "").upper()
    if env == "AMARISOFT":
        return "amarisoft"
    if env == "PROTOCOL_ANALYZER":
        return "protocol"
    blob = json.dumps(tc, ensure_ascii=False).upper()
    if "AT+" in blob or "AT指令" in blob or any(
            str(p.get("action") or "").upper().startswith("AT_") for p in tc.get("procedure") or [] if isinstance(p, dict)):
        return "at_agent"
    forms = _form_factors(product_profile)
    if forms & MODULE_FORM_FACTORS and not forms & PHONE_FORM_FACTORS:
        return "at_agent"
    return "artemis"


def _tc_summary(tc: Dict[str, Any]) -> Dict[str, Any]:
    """只给 LLM 必要字段（TCD 视图），控制提示词长度。"""
    return summarize_for_prompt(tc)


def _requirement_index(requirement_spec: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    out = {}
    for r in (requirement_spec or {}).get("final_requirements", []) or []:
        if isinstance(r, dict) and r.get("req_id"):
            out[str(r["req_id"])] = r
    return out


def _requirement_view(req: Dict[str, Any]) -> Dict[str, Any]:
    """给可执行用例 LLM 的需求视图：标题 + 预期/验收/约束 + 需求写明的配置。"""
    view = {k: req.get(k) for k in ("req_id", "title", "preconditions", "trigger", "expected", "constraints") if req.get(k)}
    acc = req.get("acceptance") or {}
    if isinstance(acc, dict) and (acc.get("pass_fail") or acc.get("kpi")):
        view["acceptance"] = {k: acc.get(k) for k in ("pass_fail", "kpi") if acc.get(k)}
    configs = normalize_explicit_configs(req)
    if configs:
        view["explicit_configs"] = [{k: v for k, v in c.items() if k != "req_id"} for c in configs]
    clar = req.get("clarification") or {}
    if clar.get("notes"):
        view["clarification"] = {"status": clar.get("status"), "notes": clar["notes"]}
    return view


def gate_exec_item(route: str, item: Dict[str, Any], tc: Dict[str, Any], pending_reqs: set) -> Dict[str, Any]:
    """可执行用例出口的闸门：消息 IE 按 TS 38.331 ASN.1 核对（能确定的改正，其余标待澄清）；
    源用例待澄清、或所属需求有阻塞澄清问题的，整条标为待澄清（status=pending_clarification），下游不要直接执行。"""
    rep = {"errors": [], "fixed": [], "warnings": []}
    if route not in ("amarisoft", "protocol"):
        return rep  # 实网用例不带消息 IE；Artemis / AT Agent 导入格式不允许多余字段
    kb = spec_kb.default_kb()
    cross = (lambda message, ie: spec_kb.crosscheck_ie(kb, message, ie)) if kb else None
    rep = ie_gate.gate_item(item, "message_configs", autofix=True, crosscheck=cross)
    if route == "protocol":
        ex = export_gate.gate_protocol_item(item)
        rep["fixed"].extend(ex["fixes"])
        rep["warnings"].extend(f"{item.get('case_id', '')} {o}" for o in ex["open_points"])
    for o in ie_gate.unreferenced_messages(item, "message_configs"):
        text = f"消息配置 {o} 没有被任何步骤引用，仪表不会下发：请在 procedure 里加发送步骤（msg_ref）或删除"
        rep["warnings"].append(f"{item.get('case_id', '')} {text}")
        ops = item.setdefault("open_points", [])
        if text not in ops:
            ops.append(text)
    if isinstance(tc.get("scope"), dict) and tc["scope"]:
        item["scope"] = copy.deepcopy(tc["scope"])  # 范围决定随用例带到可执行用例（core/scope_decision.py）
        item["open_points"] = list(tc.get("open_points") or item.get("open_points") or [])
    reasons = []
    if tc.get("status") == ie_gate.PENDING:
        reasons.extend(x for x in tc.get("blocked_by") or [] if x not in (item.get("blocked_by") or []))
    rids = [str(r) for r in (tc.get("trace") or {}).get("req_ids") or []]
    if any(r in pending_reqs for r in rids) and not reasons:
        reasons.append(f"所属需求 {', '.join(r for r in rids if r in pending_reqs)} 有阻塞的澄清问题待需求方回答")
    if reasons:
        ie_gate.mark_pending(item, reasons)
    apply_rules_and_verdict(item, tc, rep)
    return rep


def apply_rules_and_verdict(item: Dict[str, Any], tc: Dict[str, Any], rep: Optional[Dict[str, Any]] = None) -> List[Dict[str, str]]:
    """可执行用例出口再跑一遍设计规则（导出 / 适配阶段也可能引入冲突，如两条同名消息被并成一条），
    结果写进 open_points，并按结果和源用例计算判定资格（verdict_mode / verdict_reasons / preflight）。"""
    issues = design_rules.check(item)
    for d in crosscheck.compare_messages((tc or {}).get("message_contents") or [], item.get("message_configs") or []):
        if d["kind"] in ("misplaced", "changed", "missing"):
            issues.append({"rule": f"EXPORT-{d['kind'].upper()}", "severity": design_rules.ERROR if d["kind"] == "misplaced" else design_rules.WARN,
                           "where": d["msg_id"], "message": d["message"]})
    pre, own = verdict.rule_split(issues)
    ops = item.setdefault("open_points", [])
    if not isinstance(ops, list):
        ops = item["open_points"] = [str(ops)]
    for i in own:
        text = f"设计规则：{design_rules.as_text(i)}"
        if text not in ops:
            ops.append(text)
        if rep is not None and i["severity"] == design_rules.ERROR:
            rep.setdefault("warnings", []).append(f"{item.get('case_id', '')} {text}")
    declared = (tc or {}).get("verdict_mode")
    verdict.classify(item, rule_issues=issues)
    if item["verdict_mode"] == "formal" and declared == "statistics_only":
        item["verdict_mode"] = "statistics_only"
        item["verdict_reasons"] = list((tc or {}).get("verdict_reasons") or ["源用例只出统计结果"])
    return issues


def _linked_configs(tc: Dict[str, Any], req_index: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for rid in (tc.get("trace") or {}).get("req_ids") or []:
        req = req_index.get(str(rid))
        if req:
            out.extend(normalize_explicit_configs(req))
    return out


def _trace_for(tc: Dict[str, Any], req_index: Dict[str, Dict[str, Any]], bug_ids: List[str]) -> Dict[str, Any]:
    trace = tc.get("trace") or {}
    req_ids = [str(x) for x in (trace.get("req_ids") or []) if str(x).strip()]
    return {
        "tc_id": tc.get("tc_id", ""),
        "objective_id": tc.get("objective_id", ""),
        "req_ids": req_ids,
        "row_ids": [str(x) for x in (trace.get("source_refs") or []) if str(x).strip()],
        "req_titles": [str((req_index.get(r) or {}).get("title", "")) for r in req_ids],
        "bug_ids": list(bug_ids),
    }


def _priority(tc: Dict[str, Any], llm_value: Any = None) -> str:
    for v in [llm_value, tc.get("priority"), *(tc.get("tags") or [])]:
        s = str(v or "").upper()
        if s in ("P0", "P1", "P2"):
            return s
    return "P1"


def _msg_key(m: Dict[str, Any], fallback_dir: Any = "") -> Tuple[str, str]:
    return str(m.get("message") or "").strip().lower(), str(m.get("direction") or fallback_dir or "").upper()


def _ie_path_key(path: Any) -> str:
    """IE 归一键：完整路径（含列表下标），去空白、去开头的点、忽略大小写。只比较叶子名会把不同父结构下的同名字段当成同一个。"""
    return re.sub(r"\s+", "", str(path or "")).lstrip(".").lower()


def _match_draft_message(dm: Dict[str, Any], mine: List[Dict[str, Any]], draft_msgs: List[Dict[str, Any]],
                         taken: set) -> Optional[Dict[str, Any]]:
    """草稿消息对应 LLM 输出里的哪个消息实例。

    先按 msg_id（同时消息名一致）对；对不上时，只有该“消息名 + 方向”在草稿和 LLM 输出里都只出现一次才按名字对。
    同一用例里出现两条 RRCReconfiguration（先 setup 后 release）时绝不能按名字归并：那样会把第二条的 IE 塞进第一条。"""
    name, direction = _msg_key(dm)
    mid = str(dm.get("msg_id") or "")
    for m in mine:
        if id(m) in taken:
            continue
        if mid and str(m.get("msg_id") or "") == mid and (not name or _msg_key(m)[0] in (name, "")):
            return m
    same_draft = [d for d in draft_msgs if _msg_key(d) == (name, direction)]
    same_mine = [m for m in mine if _msg_key(m, direction) == (name, direction) and id(m) not in taken]
    if name and len(same_draft) == 1 and len(same_mine) == 1 and not (
            str(same_mine[0].get("msg_id") or "") and any(str(d.get("msg_id") or "") == str(same_mine[0].get("msg_id")) for d in draft_msgs if d is not dm)):
        return same_mine[0]
    return None


def _merge_message_configs(item: Dict[str, Any], draft: Dict[str, Any]) -> None:
    """TCD 里写明的消息 IE 是上游定下来的内容：LLM 适配时漏掉的消息 / IE 按草稿补回，已有的不动。

    按消息实例合并（msg_id 优先），不按消息名归并；IE 按完整路径比较。补回的 IE 记 note，便于导出后回读比对。"""
    mine = [m for m in item.get("message_configs") or [] if isinstance(m, dict)]
    draft_msgs = [dm for dm in draft.get("message_configs") or [] if isinstance(dm, dict)]
    used_ids = {str(m.get("msg_id") or "") for m in mine}
    taken: set = set()
    for dm in draft_msgs:
        target = _match_draft_message(dm, mine, draft_msgs, taken)
        if target is None:
            extra = copy.deepcopy(dm)
            if extra.get("msg_id") and extra["msg_id"] in used_ids:
                extra["msg_id"] = f"{extra['msg_id']}-TCD"
            used_ids.add(str(extra.get("msg_id") or ""))
            mine.append(extra)
            taken.add(id(extra))
            continue
        taken.add(id(target))
        old_id, new_id = str(target.get("msg_id") or ""), str(dm.get("msg_id") or "")
        if new_id and old_id != new_id:  # 步骤的 msg_ref 用的是草稿编号，适配时改了编号的要改回来
            target["msg_id"] = new_id
            used_ids.add(new_id)
            for f in item.get("signaling_flow") or []:
                if isinstance(f, dict) and str(f.get("config_ref") or "") == old_id:
                    f["config_ref"] = new_id
        ies = target.setdefault("ies", [])
        if not isinstance(ies, list):
            continue
        have = {_ie_path_key(ie.get("path")) for ie in ies if isinstance(ie, dict)}
        # LLM 改写了路径写法（补了中间层）但字段和取值没变的，也算已有
        leaf_vals = {(name_key(_ie_path_key(ie.get("path")).split(".")[-1]), name_key(ie.get("value")))
                     for ie in ies if isinstance(ie, dict)}
        for ie in dm.get("ies") or []:
            if not isinstance(ie, dict):
                continue
            key = _ie_path_key(ie.get("path"))
            if key in have or (name_key(key.split(".")[-1]), name_key(ie.get("value"))) in leaf_vals:
                continue
            ies.append({**ie, "note": "；".join(x for x in (ie.get("note"), "来自测试用例，适配时遗漏已补回") if x)})
            have.add(key)
    if mine:
        item["message_configs"] = mine


def _merge_with_draft(route: str, item: Dict[str, Any], draft: Dict[str, Any]) -> Dict[str, Any]:
    """LLM 输出缺的或空的字段用草稿补齐（草稿来自 TCD，信息完整）。"""
    for k, v in draft.items():
        if k.startswith("_"):
            continue
        if route == "protocol" and k == "procedure" and v:
            item[k] = v  # 有序步骤以用例为准：适配只补平台细节，不能增删或调换步骤
            continue
        cur = item.get(k)
        if cur in (None, "", [], {}):
            item[k] = v
        elif isinstance(cur, dict) and isinstance(v, dict):
            for dk, dv in v.items():  # 小区/核心网配置：草稿里有、LLM 漏掉的键补回
                cur.setdefault(dk, dv)
    if route in CONFIG_ROUTES:
        _merge_message_configs(item, draft)
    return item


# ---------- 需求配置落地校验（基站 / 仪表路线） ----------

def _fill_config(route: str, item: Dict[str, Any], c: Dict[str, Any], clash: bool) -> str:
    """把一项需求配置按 target 放进 case，返回落到的字段路径。clash 表示已有同名但取值不同的项，需求值另存不覆盖。"""
    name = c["name"] or "param"
    key = f"{name}（需求值）" if clash else name
    target = c.get("target") or ""
    if target in ("cell", "core"):
        field = f"{target}_config"
        if not isinstance(item.get(field), dict):
            item[field] = {}
        item[field][key] = c["value"]
        return f"{field}.{key}"
    if target == "message":
        # 只补进需求原文点了名的那条消息；找不到就不补，交给人确认。
        # 不能塞进第一条消息：方向和所属容器都可能是错的，执行方照着构造就是一条错误的消息。
        holder = owner_message(item.get("message_configs") or [], c)
        if holder is None:
            return ""
        holder.setdefault("ies", []).append({"path": key, "value": c["value"], "note": c.get("source_text", ""), "vary": ""})
        return f"message_configs.{holder.get('msg_id', '')}"
    if route == "amarisoft":
        item.setdefault("key_parameters", []).append(
            {"name": name, "value": c["value"], "layer": c.get("layer", ""), "purpose": "需求写明的配置"})
        return "key_parameters"
    field = "ue_config" if target == "ue" else "test_parameters"
    if not isinstance(item.get(field), dict):
        item[field] = {}
    item[field][key] = c["value"]
    return f"{field}.{key}"


def _match_llm_entry(cfg: Dict[str, Any], entries: List[Dict[str, Any]]) -> Dict[str, Any]:
    name = str(cfg.get("name") or "").strip().lower()
    value = str(cfg.get("value") or "").strip().lower()
    for e in entries:
        if name and str(e.get("name") or "").strip().lower() == name and (
                not value or str(e.get("value") or "").strip().lower() in (value, "")):
            return e
    for e in entries:
        if value and str(e.get("value") or "").strip().lower() == value:
            return e
    return {}


def apply_requirement_configs(route: str, item: Dict[str, Any], configs: List[Dict[str, Any]]) -> List[str]:
    """核对需求写明的配置是否落到了 case 的配置字段里，没落的按需求原值补进去。
    逐项结果写到 item.requirement_configs，返回被补入的项（用于告警）。"""
    llm_entries = [e for e in (item.get("requirement_configs") or []) if isinstance(e, dict)]
    fields = ROUTE_CONFIG_FIELDS[route]
    results, patched, used, unplaced = [], [], set(), []
    for c in [c for c in configs if c.get("clarification")]:
        results.append({"req_id": c.get("req_id", ""), "name": c["name"], "value": c["value"], "layer": c.get("layer", ""),
                        "target": c.get("target", ""), "source_text": c.get("source_text", ""), "applied_to": "",
                        "status": "pending_clarification", "note": f"需求取值与规范不符，待需求方澄清，未写入：{c['clarification']}"})
    configs = [c for c in configs if not c.get("clarification")]
    for c in configs:
        e = _match_llm_entry(c, llm_entries)
        if e:
            used.add(id(e))
        llm_status = str(e.get("status") or "").strip().lower()
        note, applied_to = str(e.get("note") or ""), e.get("applied_to", "")
        st = config_status(c, item, fields)
        if st["status"] == "applied":
            status = "conflict" if llm_status == "conflict" else "applied"
        elif llm_status == "not_applicable":
            status = "not_applicable"
        else:
            applied_to = _fill_config(route, item, c, clash=st["status"] == "conflict")
            if applied_to:
                status = "patched"
                note = "生成结果中未出现，已按需求原值补入" + (
                    f"（case 中同名项为 {_text(st['found'][0])}，未覆盖，请确认）" if st["found"] else "")
                patched.append(f"{c['name']}={c['value']}")
            else:
                status = "missing"
                note = "生成结果中未出现，也无法确定它属于哪条消息，没有自动补入"
                unplaced.append(f"需求配置未落地：{c['name']}={c['value']}，无法确定它属于哪条消息（需求原文：{str(c.get('source_text') or '')[:80]}），请确认应放在哪里")
        results.append({
            "req_id": c.get("req_id", ""), "name": c["name"], "value": c["value"], "layer": c.get("layer", ""),
            "target": c.get("target", ""), "source_text": c.get("source_text", ""),
            "applied_to": applied_to, "status": status, "note": note,
        })
    # LLM 自己从原文配置行补充的条目也保留，同样核对一次
    blob = blob_of(item, fields)
    for e in llm_entries:
        if id(e) in used:
            continue
        status = str(e.get("status") or "").strip().lower() or "applied"
        if status == "applied" and not value_present(e.get("value"), blob):
            status = "missing"
        results.append({**e, "status": status})
    item["requirement_configs"] = results
    clashes = [r for r in results if r["status"] == "patched" and "同名项" in r["note"]]
    if clashes or unplaced:
        ops = item.setdefault("open_points", [])
        if not isinstance(ops, list):
            ops = item["open_points"] = [str(ops)]
        ops.extend(f"需求配置待确认：{r['name']}={r['value']}，{r['note']}" for r in clashes)
        ops.extend(x for x in unplaced if x not in ops)
    return patched


_FIELD_NAME = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*-[rv]\d{2,4}")


def value_finder(items: List[Dict[str, Any]], blob: str):
    """判断一个需求取值有没有落到用例里。取值是 ASN.1 字段名（如 enhancedMeasurementNGSO-r17）时，
    要真的配在消息 IE 或配置里才算；步骤说明、信令备注里提到不算。"""
    configured = "\n".join(clarify_sync.ie_text(it) for it in items)
    return lambda v: clarify_sync.has_field(str(v), configured) if _FIELD_NAME.fullmatch(str(v)) else value_present(v, blob)


def apply_replacements(bundles: Dict[str, Dict[str, Any]], spec: Dict[str, Any]) -> None:
    """需求原文里的字段已被澄清否定时，按澄清后的字段核对覆盖，不再按旧名字算。"""
    reps = [r for r in clarify_sync.replacements(spec) if r["old"]]
    items = [it for b in bundles.values() for it in b.get("cases") or b.get("items") or []]
    configured = "\n".join(clarify_sync.ie_text(it) for it in items if isinstance(it, dict))
    for b in bundles.values():
        for line in (b.get("source_requirement") or {}).get("config_lines") or []:
            mine = [r for r in reps if r["req_id"] == line.get("req_id") and any(str(v) == r["old"] for v in line.get("values") or [])]
            if not mine:
                continue
            new = list(dict.fromkeys(f for r in mine for f in r["new"]))
            lost = [f for f in new if not clarify_sync.has_field(f, configured)]
            line["replaced_by"] = {"clarifications": [r["id"] for r in mine], "fields": new, "not_configured": lost}
            line["status"] = "not_found" if lost else "superseded"


def source_lines_coverage(lines: List[Dict[str, Any]], items: List[Dict[str, Any]], route: str) -> List[Dict[str, Any]]:
    """原文配置行逐条核对：取值是否出现在本路线的任一 case 里。"""
    blob = "".join(blob_of(it, ROUTE_CONFIG_FIELDS[route]) for it in items)
    present = value_finder(items, blob)
    out = []
    for line in lines:
        vals = line.get("values") or value_tokens(line["text"])
        hit = [v for v in vals if present(v)]
        status = "covered" if vals and len(hit) == len(vals) else ("partial" if hit else "not_found")
        out.append({"line_id": line["line_id"], **({"req_id": line["req_id"]} if line.get("req_id") else {}),
                    "text": line["text"], "values": vals, "matched_values": hit, "status": status})
    return out


# ---------- 各平台导出格式 ----------

def _artemis_case(item: Dict[str, Any], tc: Dict[str, Any], trace: Dict[str, Any], profile: str,
                  ordinal: int = 1) -> Dict[str, Any]:
    tc_id = str(tc.get("tc_id") or item.get("source_tc_id") or "")
    goal = _cut(item.get("goal"), _GOAL_MAX) or _cut(tc.get("title"), _GOAL_MAX) or tc_id
    preconditions = _text(item.get("preconditions"))
    if preconditions:
        goal = _cut(f"前置条件：{preconditions}\n{goal}", _GOAL_MAX)
    req_text = "；".join(f"{r} {t}".strip() for r, t in zip(trace["req_ids"], trace["req_titles"]))
    task = {
        "goal": goal,
        "profile": profile,
        "case_code": _cut(tc_id, _CODE_MAX),
        "group": _cut(item.get("group") or " / ".join(x for x in ((tc.get("suite") or {}).get("level1"), (tc.get("suite") or {}).get("level2")) if x), _GROUP_MAX),
        "redline": bool(item.get("redline")),
        "expected_result": _cut(item.get("expected_result"), _TEXT_MAX),
        "test_kind": "verification",
        "bug_ids": trace["bug_ids"][:30],
        "requirements": _cut(req_text, _REQ_MAX),
        "priority": _priority(tc, item.get("priority")),
    }
    return {
        # id 只由用例编号和序号决定：重新生成时大模型改了标题措辞，id 也不变，重新导入不会多出重复用例
        "id": str(uuid.uuid5(_CASE_NS, f"{profile}:{tc_id}:{ordinal}")),
        "title": _cut(item.get("title") or tc.get("title") or tc_id, _TITLE_MAX),
        "task": task,
    }


def build_bundle(route: str, items: List[Dict[str, Any]], tc_index: Dict[str, Dict[str, Any]],
                 req_index: Dict[str, Dict[str, Any]], bug_ids: List[str],
                 source_lines: List[Dict[str, Any]] = None) -> Dict[str, Any]:
    exported_at = _now()
    if route in ("artemis", "at_agent"):
        profile = "flash" if route == "artemis" else "at"
        cases = []
        ordinals: Dict[str, int] = {}
        for item in items:
            tc_key = str(item.get("source_tc_id") or "")
            tc = tc_index.get(tc_key, {})
            ordinals[tc_key] = ordinals.get(tc_key, 0) + 1
            cases.append(_artemis_case(item, tc, _trace_for(tc, req_index, bug_ids), profile, ordinals[tc_key]))
        # 同一用例拆出多条时 id 可能撞车，按顺序去重。
        seen = set()
        for c in cases:
            while c["id"] in seen:
                c["id"] = str(uuid.uuid4())
            seen.add(c["id"])
        return {"format": "artemis-case-library", "version": 1, "exported_at": exported_at, "cases": cases}

    out_items = []
    for idx, item in enumerate(items, start=1):
        tc = tc_index.get(str(item.get("source_tc_id") or ""), {})
        prefix = "AMS" if route == "amarisoft" else "PRT"
        entry = {"case_id": f"{prefix}-{idx:03d}", **item, "priority": _priority(tc, item.get("priority")),
                 "suite": ensure_suite(tc, req_index), "trace": _trace_for(tc, req_index, bug_ids)}
        if route == "amarisoft":
            for p in entry.get("procedure") or []:
                if isinstance(p, dict) and not p.get("via"):
                    via = rulebook.step_via(route, p)
                    if via:
                        p["via"] = via
        attach_plan(entry, tc)
        out_items.append(entry)
    suites = suite_tree(out_items)
    source = {"note": SOURCE_LINES_NOTE, "config_lines": source_lines_coverage(source_lines or [], out_items, route)}
    if route == "amarisoft":
        # v4：新增 suites（两级用例分组）和每条 case 的 suite
        # v3：新增 test_purpose、technique、references、procedure[].verdict（来自 3GPP TCD）；v2 起有 message_configs、requirement_configs
        # v5：逐轮执行计划（script_plan / criterion_policy / plan_check）、design_release、content_sha256、spec_baseline
        # v6：case 的 amarisoft_kb（Amarisoft 知识库查到的模板 / 官方字段 / 频点核对），顶层 agent_rules、knowledge_bases
        return stamp_bundle({"format": "testflow-amarisoft-case", "version": AMARISOFT_BUNDLE_VERSION, "exported_at": exported_at,
                             "field_guide": FIELD_GUIDE["amarisoft"], "agent_rules": list(amarisoft_kb.AGENT_RULES),
                             "knowledge_bases": amarisoft_kb.knowledge_bases(),
                             "source_requirement": source, "suites": suites, "cases": out_items})
    # v7：cell_config 统一为 {cells: [...]}；NAS / MAC CE 的 IE 也核对；新增 export_fixes、顶层 tester_actions、
    #     spec_baseline、content_sha256（内容变了摘要就变，避免改过的稿还是同一个版本号）
    # v6：新增 procedure（完整有序步骤，含非消息动作）、ue_config、test_parameters；signaling_flow / checkpoints 带 step
    # v5：新增 suites（两级用例分组）和每条的 suite
    # v4：新增 test_purpose、technique（来自 3GPP TCD）；v3 起有 requirement_configs、source_requirement、field_guide
    return stamp_protocol_bundle({
        "format": "testflow-protocol-test-requirement", "version": PROTOCOL_BUNDLE_VERSION, "exported_at": exported_at,
        "field_guide": FIELD_GUIDE["protocol"], "source_requirement": source, "suites": suites, "items": out_items})


PROTOCOL_BUNDLE_VERSION = 8  # v8：逐轮执行计划（script_plan / criterion_policy / plan_check）、design_release
AMARISOFT_BUNDLE_VERSION = 6


def _design_release(item: Dict[str, Any]) -> str:
    """按消息 IE 后缀和引用推断设计依据的 Release：出现 -r18 / Rel-18 就是 R18，NTN 默认 R17。"""
    blob = json.dumps([item.get("message_configs"), item.get("procedure"), item.get("references"), item.get("key_parameters"),
                       item.get("parameter_variations")], ensure_ascii=False)
    rels = [int(x) for x in re.findall(r"-r(1[5-9])\b", blob)]
    rels += [int(a or b) for a, b in re.findall(r"Rel-?(1[5-9])|\bR(1[5-9])\b", blob)]
    if rels:
        return f"R{max(rels)}"
    return "R17" if "NTN" in str(item.get("rat") or "").upper() else ""


def annotate_rules(item: Dict[str, Any], packs: List[Dict[str, Any]]) -> List[str]:
    """规则库驱动的模板标注（不按用例编号）：期望 Complete 时在对应 Accept 上写明触发条件（NAS-COMPLETE-001）；小区补派生射频量。"""
    notes = []
    procedure = item.get("procedure") or []
    for rule in rulebook.rules(packs, "complete_condition"):
        for pair in (rule.get("params") or {}).get("pairs") or []:
            for i, p in enumerate(procedure):
                params = p.get("params") or {}
                if params.get("message") != pair["accept"]:
                    continue
                # 用例里任何位置期望过 Complete，就给每个 Accept 写明触发条件（同一用例多次注册时口径一致）
                later = [q for q in procedure if (q.get("params") or {}).get("message") == pair["complete"]]
                if not later:
                    continue
                if any(t.lower() in json.dumps(params, ensure_ascii=False).lower() for t in pair.get("triggers") or []):
                    continue
                params[pair["note_param"]] = "当本轮需 Complete 时分配新值并回读"
                p["params"] = params
                text = (f"期望 {pair['complete']} 时，先在 {pair['accept']} 中分配新标识并核实 UE 收到；未证实触发条件不以缺少 Complete 判失败"
                        f"（{rule['id']}，{rulebook.spec_text(rule)}）")
                if text not in notes:
                    notes.append(text)
    for c in run_plan.cells_of(item.get("cell_config")):
        for k, v in verdict.rf_facts(c).items():
            c.setdefault(k, v)
    return notes


def attach_plan(entry: Dict[str, Any], tc: Dict[str, Any]) -> None:
    """生成逐轮执行计划并在最终动作上做语义检查。ERROR 只隔离受影响的轮次，其余轮次照常（F05）。"""
    entry["design_release"] = entry.get("design_release") or _design_release(entry)
    packs = rulebook.packs_for(str(entry.get("rat") or ""), entry["design_release"])
    notes = annotate_rules(entry, packs)
    if notes:
        entry["plan_notes"] = notes
    if entry.get("verdict_mode") not in (None, "", "formal"):
        # 非正式用例不得带硬判定点：判定标记改为取证标记，检查点改名为观察点（统计轮不产出 PASS/FAIL）
        for p in entry.get("procedure") or []:
            if p.get("verdict"):
                p["verdict"] = False
                p["evidence"] = True
        if entry.get("checkpoints"):
            entry["observation_points"] = entry.pop("checkpoints")
    if entry.get("status") == ie_gate.PENDING or entry.get("verdict_mode") in ("pending_clarification", "out_of_scope"):
        if entry.get("procedure"):
            entry["withheld_procedure"] = entry["procedure"]
        entry["procedure"] = []
    res = run_plan.build_plan(entry, tc, case_id=entry["case_id"], packs=packs)
    entry["criterion_policy"] = res["criterion_policy"]
    entry["script_plan"] = res["script_plan"]
    findings = semantic_check.check_item(entry, packs)
    bad: Dict[str, List[str]] = {}
    for f in findings:
        if f["severity"] == "ERROR" and f.get("run"):
            bad.setdefault(f["run"], []).append(f"{f['code']} {f.get('path', '')}")
    for r in entry["script_plan"]["runs"]:
        if r["run_id"] in bad:
            r["status"] = "blocked"
            r["blocked_by"] = list(dict.fromkeys(bad[r["run_id"]]))
    entry["plan_check"] = {"errors": sum(1 for f in findings if f["severity"] == "ERROR"),
                           "reviews": sum(1 for f in findings if f["severity"] == "REVIEW"),
                           "rule_packs": [p["pack"] for p in packs], "findings": findings}


def stamp_bundle(bundle: Dict[str, Any]) -> Dict[str, Any]:
    """Amarisoft 用例稿的内容摘要和规范基线（与协议稿同一种序列化规则）。"""
    group = bundle.get("cases") or []
    bundle["spec_baseline"] = {
        "behavior": "按 design_release 和 references 使用对应 Release 的条款，设备端须核实支持版本",
        "template_dictionary": {"rrc": asn1_paths.spec_version() or "TS 38.331 ASN.1", "nas": "TS 24.501 §8.2 消息 IE 表（core/l3_ies.py）",
                                "mac": l3_ies.mac_table_source() or "TS 38.321 §6.2.1"},
        "rule_packs": sorted({p for c in group for p in (c.get("plan_check") or {}).get("rule_packs") or []}),
        "scope": "模板路径字典版本不代表行为版本，编码及完整 IE 组合须在目标端复核。",
    }
    bundle["plan_version"] = run_plan.PLAN_VERSION
    bundle["plan_compat"] = run_plan.PLAN_COMPAT
    bundle["content_sha256"] = run_plan.content_digest(group)
    return bundle


def stamp_protocol_bundle(bundle: Dict[str, Any], exported_at: str = "") -> Dict[str, Any]:
    """写顶层的 tester_actions / spec_baseline / content_sha256；重新核对或修订后再调用一次，摘要和导出时间跟着变。"""
    items = bundle.get("items") or []
    bundle["version"] = PROTOCOL_BUNDLE_VERSION
    bundle["field_guide"] = FIELD_GUIDE["protocol"]
    if exported_at:
        bundle["exported_at"] = exported_at
    bundle["tester_actions"] = export_gate.tester_actions(items)
    bundle["plan_version"] = run_plan.PLAN_VERSION
    bundle["plan_compat"] = run_plan.PLAN_COMPAT
    bundle["spec_baseline"] = {
        "rrc": asn1_paths.spec_version() or "TS 38.331 ASN.1",
        "nas": "TS 24.501 §8.2 消息 IE 表（core/l3_ies.py）",
        "mac": l3_ies.mac_table_source() or "TS 38.321 §6.2.1",
    }
    digest = hashlib.sha256(json.dumps(items, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    bundle["content_sha256"] = digest
    return bundle


def build_traceability(tcs: List[Dict[str, Any]], routes: Dict[str, str], bundles: Dict[str, Dict[str, Any]],
                       req_index: Dict[str, Dict[str, Any]], bug_ids: List[str]) -> List[Dict[str, Any]]:
    """需求 → 用例 → 可执行 case 的追溯矩阵。"""
    exec_ids: Dict[str, List[str]] = {}
    for route, bundle in bundles.items():
        for c in bundle.get("cases") or bundle.get("items") or []:
            tc_id = (c.get("task") or {}).get("case_code") if route in ("artemis", "at_agent") else (c.get("trace") or {}).get("tc_id")
            exec_ids.setdefault(str(tc_id or ""), []).append(c.get("case_id") or c.get("id"))
    rows = []
    for tc in tcs:
        tc_id = str(tc.get("tc_id") or "")
        t = _trace_for(tc, req_index, bug_ids)
        route = routes.get(tc_id, "")
        rows.append({
            "bug_ids": t["bug_ids"],
            "req_ids": t["req_ids"],
            "req_titles": t["req_titles"],
            "origins": [{"req_id": r, **req_index[r]["origin"]} for r in t["req_ids"] if (req_index.get(r) or {}).get("origin")],
            "objective_id": t["objective_id"],
            "row_ids": t["row_ids"],
            "suite": ensure_suite(tc, req_index),
            "tc_id": tc_id,
            "tc_title": tc.get("title", ""),
            "test_environment": (tc.get("test_environment") or {}).get("primary", ""),
            "route": route,
            "route_label": ROUTE_LABELS.get(route, route),
            "exec_case_ids": exec_ids.get(tc_id, []),
        })
    return rows


class ExecutableCaseNode(AsyncNode):
    """按路线并行调用 LLM，把测试用例转换成各平台 case。"""

    async def prep_async(self, shared):
        shared["current_node"] = "ExecutableCaseNode"
        emit(shared, "node_running", {"node": "ExecutableCaseNode", "label": "生成可执行用例"})
        # 旧历史记录里的用例（steps 格式）也先转成 TCD
        tcs = [tc if "procedure" in tc and "configuration" in tc else normalize_tcd(tc, i)
               for i, tc in enumerate((shared.get("test_case_spec") or {}).get("testcases", []), start=1) if isinstance(tc, dict)]
        profile = shared.get("product_profile") or {}
        overrides = shared.get("route_overrides") or {}
        routes = {}
        for tc in tcs:
            tc_id = str(tc.get("tc_id") or "")
            forced = str(overrides.get(tc_id) or "")
            routes[tc_id] = forced if forced in ROUTES else route_for_testcase(tc, profile)
        return {"testcases": tcs, "routes": routes, "product_profile": profile}

    async def exec_async(self, prep_res):
        tcs = prep_res["testcases"]
        routes = prep_res["routes"]
        shared = self._shared
        req_index = _requirement_index(shared.get("requirement_spec") or {})
        source_lines = extract_config_lines(shared.get("input_requirements") or [])
        meta = shared.get("requirement_meta") or []
        if len(meta) == len(shared.get("input_requirements") or []):  # 导入的需求清单：标出每行原文属于哪条需求
            for line in source_lines:
                line["req_id"] = str((meta[line["req_no"] - 1] or {}).get("req_id") or "")

        groups: Dict[str, List[Dict[str, Any]]] = {r: [] for r in ROUTES}
        for tc in tcs:
            groups[routes[str(tc.get("tc_id") or "")]].append(tc)

        for r in ROUTES:
            text = prompt_path(ROUTE_PROMPTS[r]).read_text(encoding="utf-8") if groups[r] else ""
            missing_vars = [v for v in ("{draft_json}",) + (("{requirement_configs_json}",) if r in CONFIG_ROUTES else ())
                            if groups[r] and v not in text]
            if missing_vars:
                shared.setdefault("warnings", []).append(
                    f"ExecutableCaseNode-{r}: 当前提示词缺少 {'、'.join(missing_vars)}（可能是旧版自定义模板），"
                    "结果只做事后补齐；建议在 Prompt Settings 恢复默认模板")

        def _schema(route: str) -> Dict[str, Any]:
            list_key = ROUTE_LIST_KEY[route]
            item_schema: Dict[str, Any] = {"type": "object", "required": ["source_tc_id"]}
            if route in ROUTE_ITEM_REQUIRED:
                item_schema = {"type": "object", "required": ROUTE_ITEM_REQUIRED[route],
                               "properties": {"message_configs": {"type": "array"}, "signaling_flow": {"type": "array"},
                                              "cell_config": {"type": "object"}, "procedure": {"type": "array"},
                                              "requirement_configs": {"type": "array"}}}
            return {"type": "object", "required": [list_key], "properties": {list_key: {"type": "array", "items": item_schema}}}

        draft_only = {r: 0 for r in ROUTES}  # 没经过大模型适配、直接用草稿的用例数
        pending_reqs = pending_ids(shared.get("requirement_spec") or {})
        gate_stats = {r: {"ie_fixed": 0, "ie_errors": 0} for r in ROUTES}
        kb_stats = {"annotated": 0, "arfcn_problems": 0}

        drafts = {str(tc.get("tc_id") or ""): project(routes[str(tc.get("tc_id") or "")], tc) for tc in tcs}
        # Amarisoft 知识库（core/amarisoft_kb.py）：没配 / 没 Key / 连不上时为 None，不影响生成
        akb = await asyncio.to_thread(amarisoft_kb.default_kb) if groups["amarisoft"] else None

        async def akb_refs(batch_tcs: List[Dict[str, Any]]) -> str:
            if not akb:
                return "{}"
            refs = {}
            for tc in batch_tcs:
                tc_id = str(tc.get("tc_id") or "")
                r = await asyncio.to_thread(akb.references, {**drafts[tc_id], "title": tc.get("title") or drafts[tc_id].get("title")})
                if r:
                    refs[tc_id] = r
            return json.dumps(refs, ensure_ascii=False)

        async def llm_batch(route: str, batch_tcs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
            list_key = ROUTE_LIST_KEY[route]
            rids = list(dict.fromkeys(str(r) for tc in batch_tcs for r in (tc.get("trace") or {}).get("req_ids") or []))
            data = await asyncio.to_thread(  # 并发上限由 core.llm 统一控制
                generate_json,
                shared=shared,
                template_name=ROUTE_PROMPTS[route],
                variables={
                    "testcases_json": json.dumps([_tc_summary(tc) for tc in batch_tcs], ensure_ascii=False),
                    "draft_json": json.dumps([drafts[str(tc.get("tc_id") or "")] for tc in batch_tcs], ensure_ascii=False),
                    "requirements_json": json.dumps([_requirement_view(req_index[r]) for r in rids if r in req_index],
                                                    ensure_ascii=False),
                    "product_profile_json": json.dumps(prep_res["product_profile"].get("selected", {}), ensure_ascii=False),
                    "amarisoft_kb_json": await akb_refs(batch_tcs) if route == "amarisoft" else "{}",
                    "requirement_configs_json": json.dumps(
                        {"per_testcase": {str(tc.get("tc_id") or ""): _linked_configs(tc, req_index) for tc in batch_tcs},
                         "source_config_lines": [{"line_id": x["line_id"], "text": x["text"]} for x in source_lines]},
                        ensure_ascii=False),
                },
                schema=_schema(route),
                warn_tag=f"ExecutableCaseNode-{route}",
                raise_on_truncate=len(batch_tcs) > 1,
            )
            return [x for x in data.get(list_key, []) if isinstance(x, dict)]

        async def run_batch(route: str, batch_tcs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
            items: List[Dict[str, Any]] = []
            used_llm = False
            if shared["llm_client"].enabled:
                try:
                    parts = await run_split_on_truncate(batch_tcs, lambda b: llm_batch(route, b))
                    items = [x for part in parts for x in part]
                    used_llm = True
                except Exception as exc:
                    shared.setdefault("warnings", []).append(f"ExecutableCaseNode-{route}: LLM 适配失败，使用由用例直接映射的草稿: {exc}")
            elif batch_tcs:
                shared.setdefault("warnings", []).append(f"ExecutableCaseNode-{route}: LLM未配置，使用由用例直接映射的草稿")
            tcs_by_id = {str(tc.get("tc_id") or ""): tc for tc in batch_tcs}
            # LLM 结果缺的字段用 TCD 草稿补齐
            for it in items:
                tc_id = str(it.get("source_tc_id") or "")
                if tc_id in tcs_by_id:
                    _merge_with_draft(route, it, copy.deepcopy(drafts[tc_id]))
            covered = {str(x.get("source_tc_id") or "") for x in items}
            missing = [tc for tc in batch_tcs if str(tc.get("tc_id") or "") not in covered]
            if missing and used_llm:
                shared.setdefault("warnings", []).append(
                    f"ExecutableCaseNode-{route}: {len(missing)} 条用例未被 LLM 覆盖，已用由用例直接映射的草稿补齐")
            items.extend(copy.deepcopy(drafts[str(tc.get("tc_id") or "")]) for tc in missing)
            draft_only[route] += len(missing)
            if route in CONFIG_ROUTES:
                patched = 0
                for it in items:
                    configs = _linked_configs(tcs_by_id.get(str(it.get("source_tc_id") or ""), {}), req_index)
                    patched += len(apply_requirement_configs(route, it, configs))
                if patched:
                    shared.setdefault("warnings", []).append(
                        f"ExecutableCaseNode-{route}: {patched} 项需求写明的配置未出现在生成结果中，已按需求原值补入（requirement_configs 标为 patched）")
            else:
                # 实网用例靠 expected_result 判定：用例通过标准里的数值门限（2s、95%、-110dBm）改写时丢了就按原文补回
                for it in items:
                    tc = tcs_by_id.get(str(it.get("source_tc_id") or ""), {})
                    lost = uncovered_thresholds(tc.get("pass_fail"), [_text(it.get("expected_result")), _text(it.get("goal"))])
                    if lost:
                        it["expected_result"] = "；".join(x for x in [_text(it.get("expected_result"))] + lost if x)
            for it in items:
                rep = gate_exec_item(route, it, tcs_by_id.get(str(it.get("source_tc_id") or ""), {}), pending_reqs)
                gate_stats[route]["ie_fixed"] += len(rep["fixed"])
                gate_stats[route]["ie_errors"] += len(rep["errors"])
                if route == "amarisoft" and akb:
                    info = await asyncio.to_thread(akb.annotate_item, it)
                    kb_stats["annotated"] += bool(info)
                    kb_stats["arfcn_problems"] += sum(len(c["problems"]) for c in info.get("arfcn_check") or [])
            return items

        async def run_route(route: str, route_tcs: List[Dict[str, Any]]):
            size = ROUTE_BATCH_SIZE.get(route, 5)
            batches = [route_tcs[i:i + size] for i in range(0, len(route_tcs), size)]
            parts = await asyncio.gather(*(run_batch(route, b) for b in batches))
            return route, [item for part in parts for item in part]

        jobs = [run_route(r, g) for r, g in groups.items() if g]
        results = dict(await asyncio.gather(*jobs)) if jobs else {}

        tc_index = {str(tc.get("tc_id") or ""): tc for tc in tcs}
        bug_ids = [str(b) for b in (shared.get("bug_ids") or []) if str(b).strip()]
        bundles = {r: build_bundle(r, items, tc_index, req_index, bug_ids, source_lines) for r, items in results.items()}
        # 一行配置只要落在任一平台的用例里就不算丢（例如时延门限属于实网用例，不会出现在基站 / 仪表文件里）
        blobs = {r: blob_of({"x": b.get("cases") or b.get("items")}, ["x"]) for r, b in bundles.items()}
        finders = {r: value_finder(b.get("cases") or b.get("items") or [], blobs[r]) for r, b in bundles.items() if r in CONFIG_ROUTES}
        apply_replacements(bundles, shared.get("requirement_spec") or {})
        lost = set()
        for r in CONFIG_ROUTES:
            for line in ((bundles.get(r) or {}).get("source_requirement") or {}).get("config_lines") or []:
                if line["status"] != "not_found":
                    continue
                if line.get("req_id") and line["req_id"] in pending_reqs:
                    line["status"] = "pending_clarification"  # 需求本身待澄清，取值没进用例是对的，不再催着补
                    continue
                if line.get("replaced_by"):
                    lost.add(line["line_id"])
                    continue
                elsewhere = [o for o, blob in blobs.items() if o != r and any(
                    finders[o](v) if o in finders else value_present(v, blob) for v in line["values"])]
                if elsewhere:
                    line["status"], line["found_in"] = "other_route", elsewhere
                else:
                    lost.add(line["line_id"])
        if lost:
            shared.setdefault("warnings", []).append(
                f"可执行用例: 需求原文有 {len(lost)} 行配置的取值没有出现在任何平台的用例中（{', '.join(sorted(lost)[:10])}），"
                "请在导出文件的 source_requirement 中确认是否遗漏")
        if kb_stats["arfcn_problems"]:
            shared.setdefault("warnings", []).append(
                f"ExecutableCaseNode-amarisoft: Amarisoft 知识库频点计算器报了 {kb_stats['arfcn_problems']} 个频点 / SSB 问题，已写进对应用例的 open_points")
        if groups["amarisoft"] and not akb:
            shared.setdefault("warnings", []).append(
                "ExecutableCaseNode-amarisoft: 未接入 Amarisoft 知识库（amarisoft-kb 没配地址 / API Key 或连不上），"
                "用例没有官方字段和频点核对；可在“系统设置 → 知识库”配置")
        pending_counts = {r: sum(1 for c in (b.get("cases") or b.get("items") or []) if c.get("status") == ie_gate.PENDING)
                          for r, b in bundles.items()}
        for r, st in gate_stats.items():
            if st["ie_fixed"]:
                shared.setdefault("warnings", []).append(
                    f"ExecutableCaseNode-{r}: {st['ie_fixed']} 条消息 IE 路径已按 TS 38.331 ASN.1 改正（open_points 有记录）")
            if st["ie_errors"]:
                shared.setdefault("warnings", []).append(
                    f"ExecutableCaseNode-{r}: {st['ie_errors']} 条消息 IE 不符合 TS 38.331 ASN.1 且无法确定改法，所在用例标为待澄清")
        if any(pending_counts.values()):
            shared.setdefault("warnings", []).append(
                "可执行用例: " + "、".join(f"{ROUTE_LABELS.get(r, r)} {n} 条" for r, n in pending_counts.items() if n)
                + " 标为待澄清（status=pending_clarification，blocked_by 写明原因），澄清前不要直接执行")
        return {
            "generated_at": _now(),
            "summary": {r: len(groups[r]) for r in ROUTES},
            "pending_clarification": pending_counts,
            "draft_only": draft_only,
            "route_labels": ROUTE_LABELS,
            "routes": routes,
            "bundles": bundles,
            "traceability": build_traceability(tcs, routes, bundles, req_index, bug_ids),
        }

    async def post_async(self, shared, prep_res, exec_res):
        shared["executable_cases"] = exec_res
        shared.setdefault("trace", []).append({"node": "ExecutableCaseNode", "time": _now()})
        emit(shared, "module_result", {"module": "executable_cases", "data": exec_res["summary"]})
        return "default"

    async def _run_async(self, shared):
        self._shared = shared
        return await super()._run_async(shared)


def export_offline(record: Dict[str, Any], *, design_revision: str = "") -> Dict[str, Any]:
    """不接 LLM，按设计记录直接生成可执行用例（与页面上未配置 LLM 时同一条路径）。脚本和回归测试用。"""
    class _Off:
        enabled = False

    shared = {"llm_client": _Off(), "warnings": [], "trace": [], "requirement_spec": record.get("requirement_spec") or {},
              "test_case_spec": record.get("test_case_spec") or {}, "input_requirements": record.get("requirement_input") or [],
              "requirement_meta": record.get("requirement_meta") or [], "bug_ids": record.get("bug_ids") or []}
    node = ExecutableCaseNode()
    asyncio.run(node._run_async(shared))
    ex = shared["executable_cases"]
    if design_revision:
        for b in ex["bundles"].values():
            b["design_revision"] = design_revision
    ex["warnings"] = [w for w in shared.get("warnings") or [] if "LLM未配置" not in w]
    return ex
