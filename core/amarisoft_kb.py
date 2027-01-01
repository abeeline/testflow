"""Amarisoft 知识库（MCP：amarisoft-kb，见 utils/mcp_kb.py 的 DEFAULT_AMARISOFT_MCP_URL）接入 Amarisoft 用例生成。

amarisoft-kb 收录 Amarisoft 官网手册、6,653 条配置参数、315 条 Remote API、实验室跑通的配置模板和排障规则。
这里把它用在“Amarisoft 模拟基站用例”路线（exec_cases.py）上，原则和 3GPP 规范库一样：查到的才写，查不到的不编。

1. 生成前（prompt_context）：按用例的制式和场景取配置模板（get_amarisoft_template），
   负向 NAS / 核心网用例再取拒绝原因注入参数和免重启 Remote API（lookup_cn_nas_abnormal），放进提示词给大模型参考；
2. 生成后（annotate_item），结果写进 case 的 amarisoft_kb 字段，交给下游 Amarisoft Agent：
   - cell_config / core_config / key_parameters 里的参数名逐个查官方参数库（lookup_amarisoft_param），
     查到的附上完整嵌套路径、类型、默认值、取值范围，Agent 按它写 .cfg，不用凭记忆；
   - 有频段和频点的小区跑一次频点 / SSB 计算器（calc_arfcn_ssb），计算器报错的写进 open_points；
3. 导出的 bundle 顶层带 agent_rules（AGENT_RULES，4 条 MCP 作业规范）和 knowledge_bases（MCP 地址，不含 Key），
   下游 Agent 写配置、写 Remote API 脚本、排障时照着调 amarisoft-kb / 3gpp-kb。

工具的参数名按 tools/list 返回的 inputSchema 自动对应（_args），服务端改了参数名也能用。
知识库没配、没配 API Key、或连不上时什么都不做，不影响用例生成；连续失败两次后本轮不再请求。
"""
import json
import re
import threading
from typing import Any, Dict, List, Optional

from utils import mcp_kb

SIGNATURE_TOOL = "lookup_amarisoft_param"
TIMEOUT = 30
MAX_PARAM_LOOKUPS = 12  # 每条 case 最多查多少个参数名
MAX_TEXT = 1500  # 模板 / 异常场景参考写进 case 时每段最多多少字
MAX_FAILURES = 2

# 团队 Agent 规则（与仓库根目录 CLAUDE.md、.cursor/rules/mcp-kb.mdc 同一份），写进 Amarisoft bundle 的 agent_rules
AGENT_RULES = [
    "先查标准再设计：涉及协议流程、SIB/RRC IE、NAS Cause 或 Timer 时，优先调 3gpp-kb（lookup_asn1 / lookup_cause / lookup_timer / "
    "lookup_procedure）确认标准定义，不要凭记忆写协议行为。",
    "严禁凭记忆编造 Amarisoft 字段与 API：修改 .j2/.cfg 或 Remote API 脚本前，必须先用 amarisoft-kb 的 get_amarisoft_template、"
    "lookup_amarisoft_param、lookup_amarisoft_api 或 lookup_cn_nas_abnormal 核对准确字段名与层级；"
    "遇到实战技巧优先查 search_amarisoft_docs(..., doc_type=\"wiki\")。",
    "配置生成后必须预校验：凡涉及新频点/带宽/邻区切换，先调用 calc_arfcn_ssb 核验频段边界与 ssb_nr_arfcn；"
    "生成完整 .cfg 后调用 validate_amarisoft_config，有 Error 必须先修复再上机。",
    "失败排障先定性：遇到基站报错或用例失败，先用 diagnose_amarisoft_error 区分是配置写法、API 传参、平台状态机还是 UE 流程问题；"
    "涉及 NAS 原始十六进制码流时，用 3gpp-kb 的 decode_nas 联合分析。",
]

# 用例的 rat → get_amarisoft_template 的制式
RAT_MAP = {"LTE": "LTE", "LTE-M": "LTE", "LTE_M": "LTE", "CAT-M": "LTE", "NR_SA": "NR", "NR": "NR", "NR_NSA": "NSA",
           "NSA": "NSA", "NB-IOT": "NBIOT", "NB_IOT": "NBIOT", "NBIOT": "NBIOT", "NR_NTN": "NRNTN", "NR-NTN": "NRNTN",
           "NTN": "NRNTN", "NB-NTN": "NBNTN", "NB_NTN": "NBNTN", "NBNTN": "NBNTN", "IOT_NTN": "NBNTN", "REDCAP": "REDCAP"}

# 逻辑参数 → 工具 inputSchema 里可能的参数名（按顺序取第一个存在的）
ARG_NAMES = {
    "rat": ["rat", "mode", "technology", "system", "standard"],
    "scenario": ["scenario", "query", "keyword", "keywords"],
    "name": ["name", "param", "param_name", "parameter", "key", "query", "keyword"],
    "query": ["query", "scenario", "keyword", "keywords", "text", "cause"],
    "band": ["band"],
    "arfcn": ["dl_arfcn", "arfcn", "nr_arfcn", "earfcn", "dl_earfcn"],
    "ssb_arfcn": ["ssb_nr_arfcn", "ssb_arfcn"],
    "bandwidth": ["bandwidth_mhz", "bandwidth", "bw_mhz", "bw", "channel_bandwidth"],
    "scs": ["scs_khz", "scs", "subcarrier_spacing"],
    "config": ["cfg_text", "config", "content", "cfg", "config_text", "text"],
    "log": ["error_text", "log", "error", "text", "query"],
    "doc_type": ["doc_type"],
    "top_k": ["top_k"],
    "include_content": ["include_content"],
}

# calc_arfcn_ssb 的 rat 只分 NR / LTE / NRNTN / NBNTN（频段表）
CALC_RAT = {"NR": "NR", "NSA": "NR", "REDCAP": "NR", "NRNTN": "NRNTN", "LTE": "LTE", "NBIOT": "LTE", "NBNTN": "NBNTN"}

_NOT_FOUND = re.compile(r"not found|no match|no result|未找到|没有找到|不存在", re.I)
_NAS_NEG = re.compile(r"Reject|cause|Deregistration|Detach|PDUSessionRelease|Release.*PDU|\b40[34]\b|\b423\b|拒绝|去注册|去附着", re.I)
_PARAM_NAME = re.compile(r"^[a-z][a-z0-9_]{2,60}$")
_PROBLEM_KEYS = ("errors", "error", "issues")


def _props(tool: Dict[str, Any]) -> Dict[str, Any]:
    return ((tool or {}).get("inputSchema") or {}).get("properties") or {}


def _args(tool: Dict[str, Any], values: Dict[str, Any]) -> Dict[str, Any]:
    """按 inputSchema 把逻辑参数对应到工具的参数名；schema 没给参数表时用每组的第一个名字。"""
    props = _props(tool)
    out: Dict[str, Any] = {}
    for logical, value in values.items():
        if value in (None, "", [], {}):
            continue
        names = ARG_NAMES.get(logical, [logical])
        name = next((n for n in names if n in props), None) if props else names[0]
        if name and name not in out:
            out[name] = value
    return out


def _compact(value: Any, limit: int = MAX_TEXT) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    text = re.sub(r"\n{3,}", "\n\n", str(text or "")).strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _found(res: Any) -> bool:
    if res in (None, "", [], {}):
        return False
    if isinstance(res, dict):
        if res.get("found") is False or res.get("ok") is False:
            return False
        lists = [v for k, v in res.items() if k in ("results", "matches", "params", "parameters", "items", "hits")]
        if lists:
            return any(isinstance(v, list) and v for v in lists)
    return not (isinstance(res, str) and _NOT_FOUND.search(res[:200]))


def _param_refs(res: Any, limit: int = 2) -> List[Dict[str, Any]]:
    """参数库结果 → 精简的引用（路径、类型、默认值、范围、锚点），格式不认识时保留一段文本。"""
    entries: List[Any] = []
    if isinstance(res, dict):
        for k in ("results", "matches", "params", "parameters", "items", "hits"):
            if isinstance(res.get(k), list):
                entries = res[k]
                break
        else:
            entries = [res]
    elif isinstance(res, list):
        entries = res
    keep = ("component", "param_name", "name", "full_path", "path", "value_type", "type", "default_val", "default",
            "range_or_enum", "range", "values", "unit", "description", "url", "anchor", "section_num")
    out = []
    for e in entries[:limit]:
        if isinstance(e, dict):
            ref = {k: e[k] for k in keep if e.get(k) not in (None, "", [])}
            if isinstance(ref.get("description"), str):
                ref["description"] = _compact(ref["description"], 200)
            out.append(ref or {"text": _compact(e, 300)})
        else:
            out.append({"text": _compact(e, 300)})
    return out


def _problems(res: Any) -> List[str]:
    """校验 / 计算器结果里的错误项（valid/ok 为 false 或 errors/issues 非空）。"""
    if not isinstance(res, dict):
        text = str(res or "")
        return [_compact(text, 300)] if re.search(r"\berror\b|越界|超出|invalid|不合法", text, re.I) else []
    out: List[str] = []
    for k in _PROBLEM_KEYS:
        v = res.get(k)
        if isinstance(v, list):
            out.extend(_compact(x, 300) for x in v if x)
        elif v:
            out.append(_compact(v, 300))
    if not out and (res.get("valid") is False or res.get("ok") is False):
        out.append(_compact(res.get("message") or res.get("reason") or res, 300))
    return out


def rat_of(item: Dict[str, Any]) -> str:
    raw = str(item.get("rat") or "").strip().upper().replace(" ", "_")
    title = json.dumps([item.get("title"), item.get("objective")], ensure_ascii=False).upper()
    if "REDCAP" in title and raw in ("NR_SA", "NR", ""):
        return "REDCAP"
    return RAT_MAP.get(raw, RAT_MAP.get(raw.replace("_", "-"), ""))


def _cells(cell_config: Any) -> List[Dict[str, Any]]:
    if isinstance(cell_config, dict) and isinstance(cell_config.get("cells"), list):
        return [c for c in cell_config["cells"] if isinstance(c, dict)]
    return [cell_config] if isinstance(cell_config, dict) and cell_config else []


def _int(v: Any) -> Optional[int]:
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return None


def _num(v: Any) -> Optional[float]:
    m = re.match(r"\s*(\d+(?:\.\d+)?)", str(v)) if v not in (None, "") else None
    return float(m.group(1)) if m else None


def _first(d: Dict[str, Any], names: List[str]) -> Any:
    return next((d[n] for n in names if d.get(n) not in (None, "")), None)


class AmarisoftKB:
    def __init__(self, mcp_url: str, timeout: int = TIMEOUT, auth: Optional[str] = None):
        """auth 为 None 时用按地址保存的鉴权头（含同主机共用、环境变量）；脚本临时传 Key 时给字符串，不落盘。"""
        self.url = mcp_url
        self.timeout = timeout
        self.auth = auth
        self._tools: Dict[str, Dict[str, Any]] = {}
        self._cache: Dict[str, Any] = {}
        self._lock = threading.Lock()
        self._failures = 0
        self.version = ""
        self.enabled = False
        if not (auth or mcp_kb.kb_ready(mcp_url)):
            return
        try:
            self._tools = {t["name"]: t for t in mcp_kb.list_tools(mcp_url, timeout, auth)}
        except Exception:
            self._tools = {}
        self.enabled = SIGNATURE_TOOL in self._tools

    def has(self, tool: str) -> bool:
        return self.enabled and tool in self._tools

    def call(self, tool: str, values: Dict[str, Any]) -> Any:
        """调用一个工具，结果按参数缓存；失败返回 None，连续失败 MAX_FAILURES 次后本实例停用。"""
        if not self.has(tool) or self._failures >= MAX_FAILURES:
            return None
        args = _args(self._tools[tool], values)
        key = f"{tool}:{json.dumps(args, ensure_ascii=False, sort_keys=True)}"
        with self._lock:
            if key in self._cache:
                return self._cache[key]
        try:
            res = mcp_kb.call_tool(self.url, tool, args, self.timeout, self.auth)
            self._failures = 0
        except Exception:
            self._failures += 1
            return None
        with self._lock:
            self._cache[key] = res
        return res

    def kb_version(self) -> str:
        if not self.version and self.has("get_kb_overview"):
            res = self.call("get_kb_overview", {})
            if isinstance(res, dict):
                docs = res.get("doc_versions") if isinstance(res.get("doc_versions"), dict) else {}
                self.version = str(res.get("version") or res.get("kb_version") or docs.get("lteenb")
                                   or next(iter(docs.values()), "") or "")
        return self.version

    # ---- 单项查询 ----
    def template(self, rat: str, scenario: str) -> str:
        """只取模板清单（名称、Tier、场景、关键块 / 频段），不带全文：全文由下游 Agent 按名字再取。"""
        if not rat:
            return ""
        res = self.call("get_amarisoft_template", {"rat": rat, "scenario": scenario[:200], "top_k": 3, "include_content": False})
        if not _found(res):
            return ""
        rows = res.get("results") if isinstance(res, dict) else None
        if isinstance(rows, list):
            keep = ("name", "tier", "scenarios", "summary", "key_params", "case_status")
            rows = sorted((r for r in rows if isinstance(r, dict)), key=lambda r: r.get("tier") or 9)
            return _compact([{k: r[k] for k in keep if r.get(k) not in (None, "", [], {})} for r in rows])
        return _compact(res)

    def param(self, name: str) -> List[Dict[str, Any]]:
        """只认参数名完全一致的条目（参数库是模糊检索，dl_arfcn 也会带回不相干的 phy）。"""
        res = self.call(SIGNATURE_TOOL, {"name": name, "top_k": 5})
        if not _found(res):
            return []
        refs = _param_refs(res, limit=5)
        named = [r for r in refs if r.get("param_name") or r.get("name")]
        if named:  # 结果带参数名：按名字精确过滤；不带名字的格式原样保留
            refs = [r for r in named if str(r.get("param_name") or r.get("name")).lower() == name.lower()]
        return refs[:2]

    def cn_nas(self, query: str) -> str:
        res = self.call("lookup_cn_nas_abnormal", {"query": query[:300], "top_k": 5})
        return _compact(res) if _found(res) else ""

    def arfcn(self, cell: Dict[str, Any], rat: str) -> Optional[Dict[str, Any]]:
        """小区频点跑 calc_arfcn_ssb；用例写了 ssb_nr_arfcn 的，再核对它是不是该信道里合法的 SSB 候选（GSCN 栅格）。"""
        band = _first(cell, ["band", "nr_band", "lte_band"])
        arfcn = _int(_first(cell, ["dl_arfcn", "dl_nr_arfcn", "nr_arfcn", "dl_earfcn", "earfcn", "arfcn"]))
        ssb = _int(_first(cell, ["ssb_nr_arfcn", "ssb_arfcn"]))
        calc_rat = CALC_RAT.get(rat, "")
        if band in (None, "") or arfcn is None or not calc_rat:
            return None
        band = str(band).strip()
        if band.isdigit():
            band = ("n" if calc_rat in ("NR", "NRNTN") else "B") + band
        values = {"rat": calc_rat, "band": band, "arfcn": arfcn,
                  "bandwidth": _num(_first(cell, ["bandwidth_mhz", "bandwidth", "bw_mhz", "channel_bandwidth_mhz"])),
                  "scs": _int(_first(cell, ["scs_khz", "subcarrier_spacing", "scs"]))}
        res = self.call("calc_arfcn_ssb", values)
        if not isinstance(res, dict):
            return None
        problems = _problems(res)
        cands = [c.get("ssb_nr_arfcn") for c in res.get("candidate_gscns") or [] if isinstance(c, dict)]
        if ssb is not None and cands and ssb not in cands:
            problems.append(f"ssb_nr_arfcn {ssb} 不是 {band} arfcn {arfcn} 信道内的 SSB 候选"
                            f"（GSCN 栅格，推荐 {res.get('recommended_ssb_nr_arfcn')}，范围 {min(cands)}..{max(cands)}）")
        summary = {k: res[k] for k in ("valid", "freq_mhz", "band_range_mhz", "channel_edge_mhz", "raster_ok", "scs_bw_status",
                                       "ssb_case", "recommended_ssb_nr_arfcn", "recommended_gscn", "ssb_bitmap_len", "warnings")
                   if res.get(k) not in (None, "", [])}
        return {"input": {**values, **({"ssb_nr_arfcn": ssb} if ssb is not None else {})}, "problems": problems, "result": summary}

    def validate_config(self, text: str) -> Optional[Any]:
        return self.call("validate_amarisoft_config", {"config": text})

    def diagnose(self, log: str) -> Optional[Any]:
        return self.call("diagnose_amarisoft_error", {"log": log[:4000]})

    def search_docs(self, query: str, doc_type: str = "") -> Optional[Any]:
        return self.call("search_amarisoft_docs", {"query": query[:300], "doc_type": doc_type})

    # ---- 用例级 ----
    def _nas_query(self, item: Dict[str, Any]) -> str:
        parts: List[str] = []
        core = item.get("core_config")
        if isinstance(core, dict):
            parts.extend(f"{k}={v}" for k, v in core.items() if _NAS_NEG.search(f"{k} {v}"))
        for s in item.get("expected_signaling") or []:
            if isinstance(s, dict) and _NAS_NEG.search(json.dumps(s, ensure_ascii=False)):
                parts.append(str(s.get("message") or ""))
                ies = s.get("key_ies")
                if isinstance(ies, dict):
                    parts.extend(f"{k}={v}" for k, v in ies.items() if re.search(r"cause", str(k), re.I))
        for p in item.get("procedure") or []:
            if isinstance(p, dict):
                msg = str((p.get("params") or {}).get("message") or "") if isinstance(p.get("params"), dict) else ""
                if msg and _NAS_NEG.search(msg):
                    parts.append(msg)
        parts = list(dict.fromkeys(x for x in parts if x))
        return " ".join(parts)[:300]

    def references(self, item: Dict[str, Any]) -> Dict[str, Any]:
        """生成前给提示词用的参考：模板、负向 NAS 场景的注入参数。item 可以是 TCD 草稿。"""
        out: Dict[str, Any] = {}
        rat = rat_of(item)
        tpl = self.template(rat, str(item.get("title") or item.get("objective") or ""))
        if tpl:
            out["template"] = {"rat": rat, "reference": tpl}
        q = self._nas_query(item)
        if q:
            ref = self.cn_nas(q)
            if ref:
                out["cn_nas_abnormal"] = {"query": q, "reference": ref}
        return out

    def annotate_item(self, item: Dict[str, Any]) -> Dict[str, Any]:
        """生成后核对：参数名查官方参数库、小区频点跑计算器；结果写进 item["amarisoft_kb"]，
        计算器报错写进 open_points。返回写入的内容（知识库不可用时为空）。"""
        if not self.enabled:
            return {}
        info: Dict[str, Any] = dict(self.references(item))
        names: List[str] = []
        for field in ("cell_config", "core_config"):
            cfg = item.get(field)
            for cell in _cells(cfg) if field == "cell_config" else ([cfg] if isinstance(cfg, dict) else []):
                names.extend(str(k) for k in cell.keys())
        names.extend(str(p.get("name") or "") for p in item.get("key_parameters") or [] if isinstance(p, dict))
        names = [n for n in dict.fromkeys(names) if _PARAM_NAME.match(n)][:MAX_PARAM_LOOKUPS]
        params = {n: refs for n in names for refs in [self.param(n)] if refs}
        if params:
            info["params"] = params
            info["params_not_found"] = [n for n in names if n not in params]
        checks = []
        rat = rat_of(item)
        for i, cell in enumerate(_cells(item.get("cell_config"))):
            r = self.arfcn(cell, rat)
            if r:
                r["cell"] = i
                checks.append(r)
        if checks:
            info["arfcn_check"] = checks
            ops = item.setdefault("open_points", [])
            if not isinstance(ops, list):
                ops = item["open_points"] = [str(ops)]
            for c in checks:
                for prob in c["problems"]:
                    text = f"频点核对（amarisoft-kb calc_arfcn_ssb，小区 {c['cell']}）：{prob}"
                    if text not in ops:
                        ops.append(text)
        if info:
            ver = self.kb_version()
            if ver:
                info["kb_version"] = ver
            item["amarisoft_kb"] = info
        return info


_KBS: Dict[str, AmarisoftKB] = {}


def default_kb() -> Optional[AmarisoftKB]:
    """设置里的 Amarisoft 知识库可用时返回它（按地址复用，查询结果有缓存），否则 None。"""
    try:
        url = mcp_kb.KBSettings().read()["amarisoft_mcp_url"]
    except Exception:
        return None
    if not mcp_kb.kb_ready(url):
        return None
    kb = _KBS.get(url)
    if kb is None or kb._failures >= MAX_FAILURES:
        kb = AmarisoftKB(url)
        if not kb.enabled:
            return None
        _KBS[url] = kb
    return kb


def knowledge_bases() -> Dict[str, str]:
    """写进 bundle 的 MCP 地址（不含 Key），下游 Agent 据此接入同样的知识库。"""
    try:
        cfg = mcp_kb.KBSettings().read()
    except Exception:
        return {}
    out = {}
    if cfg.get("mcp_url"):
        out["3gpp-kb"] = cfg["mcp_url"]
    if cfg.get("amarisoft_mcp_url"):
        out["amarisoft-kb"] = cfg["amarisoft_mcp_url"]
    return out
