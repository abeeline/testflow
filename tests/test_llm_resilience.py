"""内网大模型不稳定时任务仍能交付：网络重试与自修复分开计数、熔断、时间预算、按批降级、失败任务带回已完成部分。"""
import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("TESTFLOW_DATA_DIR", tempfile.mkdtemp(prefix="testflow-test-"))

import pytest  # noqa: E402

import core.llm as L  # noqa: E402
from core.events import EventLog  # noqa: E402
from utils.llm_client import LLMHTTPError, LLMResponse  # noqa: E402

KW = dict(template_name="req_parse.txt", variables={k: "" for k in (
    "glossary_json", "doc_meta_json", "text_chunk", "rag_context", "review_feedback", "product_profile_json")},
    schema={"type": "object", "required": ["ok"]})
REQ = "AR-1001：UE 在 NR SA 小区 n78 注册被拒，cause #22，T3346=12min。\nAR-1002：注册成功后 10s 内完成 PDU 会话建立。"


class Script:
    """按顺序回放：异常就抛，字符串就作为模型输出。"""
    enabled, api_base = True, "http://llm.intra"

    def __init__(self, steps, model="m1"):
        self.steps, self.calls, self.model = list(steps), 0, model

    def chat(self, messages, **kw):
        self.calls += 1
        step = self.steps.pop(0) if self.steps else '{"ok": true}'
        if isinstance(step, Exception):
            raise step
        return LLMResponse(step, "stop")


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(L, "_BACKOFF_BASE", 0)


def test_transport_retries_do_not_eat_repair_budget():
    # 3 次网络失败 + 2 次不合格输出，第 6 次才对：旧逻辑 3 次就放弃
    net = RuntimeError("LLM 请求失败: timed out")
    c = Script([net, LLMHTTPError(502, "bad gateway"), net, "不是 JSON", '{"bad": 1}', '{"ok": true}'])
    assert L.generate_json(shared={"llm_client": c}, warn_tag="T", **KW) == {"ok": True}
    assert c.calls == 6


def test_breaker_opens_then_recovers(monkeypatch):
    monkeypatch.setattr(L, "BREAKER_FAILS", 3)
    monkeypatch.setattr(L, "BREAKER_COOLDOWN", 60)
    monkeypatch.setattr(L, "TRANSPORT_RETRIES", 1)
    net = RuntimeError("LLM 请求失败: timed out")
    dead = Script([net] * 50)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            L.generate_json(shared={"llm_client": dead}, warn_tag="T", **KW)
    real_calls = dead.calls
    assert real_calls == 3, "第 3 次失败后熔断"
    # 熔断期间不再请求接口，直接 LLMUnavailable，调用方走降级
    with pytest.raises(L.LLMUnavailable):
        L.generate_json(shared={"llm_client": dead}, warn_tag="T", **KW)
    assert dead.calls == real_calls
    assert L.breaker.status()["http://llm.intra|m1"]["open"]
    # 别的模型不受影响
    assert L.generate_json(shared={"llm_client": Script([], model="m2")}, warn_tag="T", **KW) == {"ok": True}
    # 冷却到期：放一个试探请求，成功后恢复
    st = L.breaker._state["http://llm.intra|m1"]
    st["open_until"] = time.time() - 1
    ok = Script([])
    ok.model = "m1"
    assert L.generate_json(shared={"llm_client": ok}, warn_tag="T", **KW) == {"ok": True}
    assert "http://llm.intra|m1" not in L.breaker.status()


def test_breaker_waits_for_recovery_instead_of_degrading(monkeypatch):
    """短暂断连：熔断后等冷却再试，恢复了就照常用大模型，不降级。"""
    monkeypatch.setattr(L, "BREAKER_FAILS", 2)
    monkeypatch.setattr(L, "TRANSPORT_RETRIES", 3)
    net = RuntimeError("LLM 请求失败: timed out")
    c = Script([net, net])

    def before(key, _orig=L.breaker.before):
        st = L.breaker._state.get(key)
        if st and st["fails"] >= 2:
            st["open_until"] = time.time() - 1  # 模拟冷却已过
        return _orig(key)

    monkeypatch.setattr(L.breaker, "before", before)
    assert L.generate_json(shared={"llm_client": c}, warn_tag="T", **KW) == {"ok": True}


def test_fatal_and_deadline_fail_fast():
    c = Script([LLMHTTPError(401, "invalid key")])
    with pytest.raises(L.LLMFatal):
        L.generate_json(shared={"llm_client": c}, warn_tag="T", **KW)
    ev = EventLog()
    ev.llm_deadline = time.time() - 1
    c = Script([])
    with pytest.raises(L.LLMUnavailable, match="预算"):
        L.generate_json(shared={"llm_client": c, "events": ev}, warn_tag="T", **KW)
    assert c.calls == 0
    shared = {"llm_client": c, "events": ev}
    assert L.generate_json_or_fallback(shared=shared, fallback={"ok": "rule"}, warn_tag="T", **KW) == {"ok": "rule"}
    assert "降级" in shared["warnings"][0]


# ---------- 整条流水线 ----------

def _client():
    from fastapi.testclient import TestClient
    import main

    return TestClient(main.app)


def _call(c, name, args):
    r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
    res = r.json()["result"]
    return res, res.get("structuredContent") or json.loads(res["content"][0]["text"])


@pytest.mark.parametrize("failure", [RuntimeError("LLM 请求失败: <urlopen error timed out>"), LLMHTTPError(503, "upstream down"), "抱歉"])
def test_pipeline_delivers_when_llm_is_down(monkeypatch, failure):
    """大模型整段不可用：任务不失败，按规则交付并标降级（之前测试设计一步会让整个任务失败）。"""
    import main

    class Down:
        enabled, api_base, model = True, "http://llm.down", "m"

        def __init__(self, *a, **k):
            pass

        def chat(self, messages, **kw):
            if isinstance(failure, Exception):
                raise failure
            return LLMResponse(failure, "stop")

    monkeypatch.setattr(main, "LLMClient", Down)
    with _client() as c:
        _, st = _call(c, "start_generation", {"requirements": REQ, "test_environments": ["AMARISOFT"]})
        _, job = _call(c, "get_job", {"job_id": st["job_id"], "wait_seconds": 30})
        assert job["status"] == "completed", job
        res = job["result"]
        assert res["counts"]["testcases"] >= 2 and res["counts"]["exec_cases"]
        assert res["degraded"]["any"] and res["degraded"]["design_batches"]
        assert res["quality_summary"]["needs_review"] == res["counts"]["testcases"]
        _, status = _call(c, "testflow_status", {})
        assert "llm_health" in status


def test_failed_job_returns_partial_record(monkeypatch):
    import main

    async def boom(payload, events):
        raise RuntimeError("用例阶段意外错误")

    monkeypatch.setattr(main, "_stage_testcases", boom)
    with _client() as c:
        _, st = _call(c, "start_generation", {"requirements": REQ, "expert_review": False})
        _, job = _call(c, "get_job", {"job_id": st["job_id"], "wait_seconds": 30})
        assert job["status"] == "failed" and "意外错误" in job["error"]
        assert job["partial"]["counts"]["test_points"] >= 2 and job["partial"]["record_id"]
        assert "export_outputs" in job["next"]


def test_deadline_param_passed(monkeypatch):
    import main

    seen = {}

    async def fake(payload, events):
        seen["deadline"] = events.llm_deadline
        return {"warnings": []}

    monkeypatch.setattr(main, "_stage_auto", fake)
    with _client() as c:
        t0 = time.time()
        _, st = _call(c, "start_generation", {"requirements": REQ, "deadline_minutes": 30})
        _call(c, "get_job", {"job_id": st["job_id"], "wait_seconds": 10})
    assert 29 * 60 < seen["deadline"] - t0 < 31 * 60
