"""LLM 运行时：所有 Agent 的 JSON 生成都走这里。

相比直接 generate + json.loads，多做了几件事：
1) 模板里的 [System] / [User] 段分别作为真正的 system / user 消息发送；
2) 自修复：输出解析失败或不符合 schema 时，把上次输出和具体错误回灌给模型，让它在原答案上修正，
   而不是把同一个提示词盲目重发；
3) 截断识别：finish_reason=length 时抛 LLMTruncated，调用方拆小批次重试（见 run_split_on_truncate）；
4) 顶层是对象的 schema 自动请求 JSON 模式（接口不支持时自动退回）；
5) 记录每个 Agent 的调用次数、修复次数和 token 用量，写进 shared["llm_usage"]，页面可展示；
6) 全局限制同时在途的请求数（各阶段都会并行分批，不限流容易触发接口 429）；
   限流 / 5xx / 网络错误按退避重试（和“输出不合格的自修复”分开计数，网络抖动不占修复次数），
   key 错、模型名错这类重试无用的错误立即报出；
7) 熔断：同一接口连续多次网络失败（内网模型挂了、超时）后暂停请求一段时间，期间的调用立即失败、走规则降级，
   不再每批都等满超时；冷却后放一个请求试探，成功就恢复；
8) 知识库按需查询：请求上挂 3gpp-kb / amarisoft-kb 的查询工具（core/kb_tools.py），模型拿不准时自己查，查完再出结果；
   接口不支持工具调用时自动退回普通调用；
9) 任务时间预算：任务设了截止时间（events.llm_deadline）时，到点后剩下的大模型调用立即失败、走规则降级，保证任务能在预算内交付。
"""
import json
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from core import kb_tools
from utils.llm_client import FATAL_STATUS, LLMTruncated, parse_json_from_llm
from utils.prompt_loader import render_prompt
from utils.schema_validation import validate_jsonschema

DEFAULT_SYSTEM = "You are a senior cellular protocol test engineer. Return strictly valid JSON only."
JSON_RULE = "只输出一个合法 JSON，不要输出 Markdown 代码块以外的解释文字。"
_MAX_ECHO_CHARS = 12000  # 回灌给模型的上次输出最多多少字
_usage_lock = threading.Lock()


def _env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(int(os.getenv(name) or default), high))
    except ValueError:
        return default


MAX_CONCURRENCY = _env_int("TESTFLOW_LLM_CONCURRENCY", 4, 1, 16)
TRANSPORT_RETRIES = _env_int("TESTFLOW_LLM_RETRIES", 3, 0, 10)  # 网络 / 5xx / 限流的重试次数（不含首次）
BREAKER_FAILS = _env_int("TESTFLOW_LLM_BREAKER_FAILS", 5, 1, 100)  # 连续多少次网络失败后熔断
BREAKER_COOLDOWN = _env_int("TESTFLOW_LLM_BREAKER_COOLDOWN", 60, 1, 3600)  # 熔断后暂停多少秒再试探
_slots = threading.BoundedSemaphore(MAX_CONCURRENCY)
_BACKOFF_BASE = 2.0  # 秒；测试里可改成 0


class LLMFatal(RuntimeError):
    """重试无意义的接口错误（鉴权失败、模型不存在等）。"""


class LLMUnavailable(RuntimeError):
    """大模型暂时不可用（熔断中，retry_at 是可以再试的时间）或任务时间预算已用完（retry_at=0）：调用方等待或走规则降级。"""

    def __init__(self, message: str, retry_at: float = 0.0):
        super().__init__(message)
        self.retry_at = retry_at


class _Breaker:
    """按“接口地址 + 模型”记连续网络失败次数。到阈值后打开 BREAKER_COOLDOWN 秒；到期后放行一个试探请求。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._state: Dict[str, Dict[str, float]] = {}

    def before(self, key: str) -> None:
        now = time.time()
        with self._lock:
            st = self._state.get(key)
            if not st or st["fails"] < BREAKER_FAILS:
                return
            if now < st["open_until"]:
                raise LLMUnavailable(f"大模型接口连续 {int(st['fails'])} 次请求失败，暂停到 "
                                     f"{time.strftime('%H:%M:%S', time.localtime(st['open_until']))} 再试", st["open_until"])
            st["open_until"] = now + BREAKER_COOLDOWN  # 半开：这个请求去试探，其他请求继续等冷却

    def success(self, key: str) -> None:
        with self._lock:
            self._state.pop(key, None)

    def failure(self, key: str) -> None:
        with self._lock:
            st = self._state.setdefault(key, {"fails": 0, "open_until": 0.0})
            st["fails"] += 1
            if st["fails"] >= BREAKER_FAILS:
                st["open_until"] = max(st["open_until"], time.time() + BREAKER_COOLDOWN)

    def status(self) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            return {k: {"consecutive_failures": int(v["fails"]), "open": v["fails"] >= BREAKER_FAILS and now < v["open_until"],
                        "retry_at": time.strftime("%H:%M:%S", time.localtime(v["open_until"])) if v["open_until"] else ""}
                    for k, v in self._state.items()}

    def reset(self) -> None:
        with self._lock:
            self._state.clear()


breaker = _Breaker()


def _endpoint_key(client: Any) -> str:
    return f"{getattr(client, 'api_base', '')}|{getattr(client, 'model', '')}"


def _is_transport_error(exc: Exception) -> bool:
    """网络 / 超时 / 5xx / 限流 / 网关回了非 JSON：换个时间再试可能成功的错误。"""
    status = getattr(exc, "status", 0)
    if status:
        return status == 429 or status >= 500 or status == 408
    return not isinstance(exc, (LLMFatal, LLMUnavailable, JobCancelled))


def call_llm(client: Any, messages: List[Dict[str, str]], **kwargs):
    """所有 LLM 请求的统一入口：过熔断器、占一个并发名额再发。"""
    key = _endpoint_key(client)
    with _slots:
        breaker.before(key)  # 拿到名额后再查：排队期间可能已经熔断；半开时只有这一个请求去试探
        try:
            resp = client.chat(messages, **kwargs)
        except Exception as exc:
            if _is_transport_error(exc):
                breaker.failure(key)
            raise
    breaker.success(key)
    return resp


def _sleep_until(shared: Dict[str, Any], when: float) -> None:
    sink = shared.get("events") if isinstance(shared, dict) else None
    deadline = getattr(sink, "llm_deadline", None)
    if deadline:
        when = min(when, deadline)
    while True:
        check_cancelled(shared)
        left = when - time.time()
        if left <= 0:
            return
        time.sleep(min(left, 1.0) if _BACKOFF_BASE else 0)
        if not _BACKOFF_BASE:  # 测试里不真等
            return


def check_deadline(shared: Dict[str, Any]) -> None:
    sink = shared.get("events") if isinstance(shared, dict) else None
    deadline = getattr(sink, "llm_deadline", None)
    if deadline and time.time() >= deadline:
        raise LLMUnavailable("任务时间预算已用完，剩余部分按规则生成")


class JobCancelled(RuntimeError):
    """任务已被取消（页面或外部 agent 调用了取消接口）。"""


def check_cancelled(shared: Dict[str, Any]) -> None:
    sink = shared.get("events") if isinstance(shared, dict) else None
    flag = getattr(sink, "cancelled", None)
    if flag is not None and flag.is_set():
        raise JobCancelled("任务已取消")


def split_prompt(text: str) -> Tuple[str, str]:
    """把模板拆成 (system, user)。没有 [System]/[User] 标记时整段作为 user。"""
    lines = (text or "").splitlines()
    sys_idx = next((i for i, ln in enumerate(lines) if ln.strip() == "[System]"), None)
    user_idx = next((i for i, ln in enumerate(lines) if ln.strip() == "[User]"), None)
    if sys_idx is None or user_idx is None or user_idx < sys_idx:
        return "", text
    system = "\n".join(lines[sys_idx + 1 : user_idx]).strip()
    user = "\n".join(lines[user_idx + 1 :]).strip()
    return system, user


def build_messages(template_name: str, variables: Dict[str, Any]) -> List[Dict[str, str]]:
    system, user = split_prompt(render_prompt(template_name, variables))
    system = (system or DEFAULT_SYSTEM) + "\n" + JSON_RULE
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def record_usage(shared: Dict[str, Any], tag: str, usage: Optional[Dict[str, Any]] = None,
                 repair: bool = False, failed: bool = False) -> None:
    agent = str(tag).split("-Batch")[0]
    usage = usage or {}
    with _usage_lock:
        total = shared.setdefault("llm_usage", {"calls": 0, "repairs": 0, "failures": 0, "prompt_tokens": 0,
                                                "completion_tokens": 0, "by_agent": {}})
        per = total["by_agent"].setdefault(agent, {"calls": 0, "repairs": 0, "failures": 0,
                                                   "prompt_tokens": 0, "completion_tokens": 0})
        for bucket in (total, per):
            bucket["calls"] += 0 if failed else 1
            bucket["repairs"] += 1 if repair else 0
            bucket["failures"] += 1 if failed else 0
            bucket["prompt_tokens"] += int(usage.get("prompt_tokens") or 0)
            bucket["completion_tokens"] += int(usage.get("completion_tokens") or 0)


def _unwrap_for_schema(data: Any, schema: Dict[str, Any]) -> Any:
    """schema 要数组、模型却包了一层对象（JSON 模式下常见）时，取出唯一的数组字段。"""
    if schema.get("type") == "array" and isinstance(data, dict):
        lists = [v for v in data.values() if isinstance(v, list)]
        if len(lists) == 1:
            return lists[0]
    return data


def _repair_message(error: Exception, truncated: bool) -> str:
    if truncated:
        return ("上一次输出因长度上限被截断，JSON 不完整。请重新输出完整 JSON，并压缩篇幅："
                "说明文字尽量简短，只保留与测试相关的字段和取值，不要省略任何必需字段或条目。")
    return ("上一次输出没有通过校验，错误如下：\n" + str(error)[:1500] +
            "\n请在上一次答案的基础上逐条修正这些问题，保留正确的内容，重新输出完整 JSON（不要只输出修改部分）。")


def generate_json(
    *,
    shared: Dict[str, Any],
    template_name: str,
    variables: Dict[str, Any],
    schema: Dict[str, Any],
    warn_tag: str,
    max_retries: int = 2,
    custom_validator: Optional[Callable[[Any], None]] = None,
    temperature: float = 0.2,
    raise_on_truncate: bool = False,
) -> Any:
    """调用 LLM 生成 JSON 并校验，失败时带错误回灌自修复。全部失败抛 RuntimeError。"""
    client = shared["llm_client"]
    if not client.enabled:
        raise RuntimeError(f"{warn_tag}: LLM未配置")
    run_vars = dict(variables)
    schema_text = json.dumps(schema, ensure_ascii=False)
    run_vars.setdefault("output_schema", schema_text)
    run_vars.setdefault("return_schema", schema_text)
    run_vars.setdefault("last_error", "")
    messages = build_messages(template_name, run_vars)
    json_mode = schema.get("type") == "object"
    last_error: Optional[Exception] = None
    attempt = 0  # 已完成的“拿到回复”次数：自修复只按它计
    transport_failures = 0

    while attempt <= max_retries:
        check_cancelled(shared)
        try:
            check_deadline(shared)
            resp, sent = kb_tools.run_with_tools(call_llm, client, messages, shared=shared, tag=warn_tag,
                                                 temperature=temperature, json_mode=json_mode)
        except LLMUnavailable as exc:
            transport_failures += 1
            if exc.retry_at and transport_failures <= TRANSPORT_RETRIES:
                # 熔断中：等到冷却结束再试（其间任务可被取消），不直接降级。短暂断连恢复后照常用大模型
                _sleep_until(shared, exc.retry_at)
                continue
            record_usage(shared, warn_tag, failed=True)
            raise LLMUnavailable(f"{warn_tag}: {exc}") from exc
        except Exception as exc:
            last_error = exc
            record_usage(shared, warn_tag, failed=True)
            if getattr(exc, "status", 0) in FATAL_STATUS:
                raise LLMFatal(f"{warn_tag}: {exc}（请检查“系统设置 → 大模型”的接口地址、API Key 和模型名称）") from exc
            if not _is_transport_error(exc):
                attempt += 1
                continue
            transport_failures += 1
            if transport_failures > TRANSPORT_RETRIES:
                break
            # 限流 / 5xx / 网络抖动 / 超时：退避后原样重试，不占自修复次数；限流等久一点
            factor = 3.0 if getattr(exc, "status", 0) == 429 else 1.0
            time.sleep(min(_BACKOFF_BASE * factor * (3 ** (transport_failures - 1)), 60))
            continue
        record_usage(shared, warn_tag, resp.usage, repair=attempt > 0)
        truncated = resp.finish_reason == "length"
        if truncated and raise_on_truncate:
            raise LLMTruncated(f"{warn_tag}: 输出被截断")
        try:
            data = _unwrap_for_schema(parse_json_from_llm(resp.text), schema)
            validate_jsonschema(data, schema)
            if custom_validator:
                custom_validator(data)
            return data
        except Exception as exc:
            last_error = exc
            attempt += 1
            # 保留工具往来（查到的依据），在其后接上回灌
            messages = sent[:2] + [m for m in sent[2:] if m.get("tool_calls") or m.get("role") == "tool"] + [
                {"role": "assistant", "content": (resp.text or "")[:_MAX_ECHO_CHARS]},
                {"role": "user", "content": _repair_message(exc, truncated)},
            ]
    raise RuntimeError(f"{warn_tag}: LLM生成失败: {last_error}")


def generate_json_or_fallback(*, shared: Dict[str, Any], fallback: Any, warn_tag: str, **kwargs) -> Any:
    """同 generate_json，失败时记一条告警并返回降级结果。"""
    if not shared["llm_client"].enabled:
        shared.setdefault("warnings", []).append(f"{warn_tag}: LLM未配置，使用降级结果")
        return fallback
    try:
        return generate_json(shared=shared, warn_tag=warn_tag, **kwargs)
    except (LLMTruncated, JobCancelled):
        raise
    except Exception as exc:
        shared.setdefault("warnings", []).append(f"{warn_tag}: 使用降级结果: {exc}")
        return fallback


async def run_split_on_truncate(items: List[Any], worker: Callable[[List[Any]], Any], min_size: int = 1) -> List[Any]:
    """worker(批) 抛 LLMTruncated 时把这一批对半拆开分别重试，直到单条。返回各子批结果列表（按原顺序）。"""
    try:
        return [await worker(items)]
    except LLMTruncated:
        if len(items) <= min_size:
            raise
        mid = len(items) // 2
        left = await run_split_on_truncate(items[:mid], worker, min_size)
        right = await run_split_on_truncate(items[mid:], worker, min_size)
        return left + right


def summarize_usage(usage: Optional[Dict[str, Any]]) -> str:
    if not usage or not usage.get("calls") and not usage.get("failures"):
        return ""
    tokens = int(usage.get("prompt_tokens", 0)) + int(usage.get("completion_tokens", 0))
    parts = [f"LLM 调用 {usage.get('calls', 0)} 次"]
    if usage.get("repairs"):
        parts.append(f"自修复 {usage['repairs']} 次")
    if usage.get("failures"):
        parts.append(f"请求失败 {usage['failures']} 次")
    if tokens:
        parts.append(f"约 {tokens} tokens")
    if usage.get("kb_lookups"):
        parts.append(f"按需查知识库 {usage['kb_lookups']} 次")
    return "，".join(parts)
