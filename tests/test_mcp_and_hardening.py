"""MCP 服务与本轮加固（稳定性 / 准确性 / 人工评审 / 需求入口）的离线测试。没配大模型，流水线按规则跑通。"""
import asyncio
import json
import os
import sys
import tempfile
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("TESTFLOW_DATA_DIR", tempfile.mkdtemp(prefix="testflow-test-"))

import pytest  # noqa: E402

from core import clarify_stage  # noqa: E402
from core.events import EventLog  # noqa: E402
from core.llm import JobCancelled, generate_json  # noqa: E402
from nodes import flag_for_human_review  # noqa: E402
from utils.fsio import atomic_write_text, record_lock  # noqa: E402
from utils.req_import import split_requirement_text  # noqa: E402

REQ = ("AR-1001：UE 在 NR SA 小区 n78 注册被拒，cause #22，T3346=12min，T3346 运行期间不得再次发起注册。\n"
       "AR-1002：注册成功后 10s 内完成 PDU 会话建立。")


def _client():
    from fastapi.testclient import TestClient
    import main

    return TestClient(main.app)


def _rpc(client, method, params=None, rid=1, headers=None):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}, headers=headers or {})
    assert r.status_code == 200, r.text
    return r.json()


def _call(client, name, args=None):
    res = _rpc(client, "tools/call", {"name": name, "arguments": args or {}})["result"]
    return res, res.get("structuredContent") or json.loads(res["content"][0]["text"])


# ---------- 需求入口 ----------

def test_split_pasted_requirements():
    r = split_requirement_text(REQ)
    assert r["split_by"] == "req_id" and [m["req_id"] for m in r["meta"]] == ["AR-1001", "AR-1002"]
    # 定时器、频段开头的行不是需求编号，不拆
    assert split_requirement_text("T3346 运行期间不注册\nT3412 超时后发起 TAU")["split_by"] == "none"
    # 只有序号：不自动拆，但给出提示；明确要求时才拆
    one = split_requirement_text("注册流程：\n1. 开机\n2. 注册")
    assert one["split_by"] == "none" and one["warnings"]
    assert len(split_requirement_text("1. 甲需求\n2. 乙需求", "numbered")["requirements"]) == 2


def test_parse_text_endpoint():
    c = _client()
    r = c.post("/api/requirements/parse-text", json={"text": REQ}).json()
    assert len(r["requirements"]) == 2
    assert c.post("/api/requirements/parse-text", json={"text": "x", "mode": "bad"}).status_code == 400


# ---------- 稳定性 ----------

def test_atomic_write_and_lock(tmp_path):
    p = tmp_path / "a" / "record.json"
    atomic_write_text(p, '{"x": 1}')
    assert json.loads(p.read_text()) == {"x": 1}
    assert not [f for f in p.parent.iterdir() if f.name.endswith(".tmp")]
    lock = record_lock("abc123")
    assert lock is record_lock("abc123")
    with lock:
        with lock:  # 可重入
            pass


def test_concurrent_record_updates_do_not_lose_writes():
    import main

    main._write_design_history_record({"record_id": "conc0001", "requirement_input": ["x"], "counter": 0})

    def bump():
        for _ in range(20):
            with record_lock("conc0001"):
                rec = main._load_design_history_record("conc0001")
                rec["counter"] += 1
                main._write_design_history_record(rec)

    threads = [threading.Thread(target=bump) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert main._load_design_history_record("conc0001")["counter"] == 80


def test_generate_json_stops_when_cancelled():
    class LLM:
        enabled = True

        def chat(self, *a, **k):
            raise AssertionError("取消后不应再发请求")

    events = EventLog()
    events.cancelled.set()
    with pytest.raises(JobCancelled):
        generate_json(shared={"llm_client": LLM(), "events": events}, template_name="req_parse.txt", variables={},
                      schema={"type": "object"}, warn_tag="t")


def test_stage_cancel_and_duplicate_guard(monkeypatch):
    import main

    gate = asyncio.Event

    async def slow(payload, events):
        await asyncio.sleep(30)
        return {}

    monkeypatch.setattr(main, "_stage_exec_cases", slow)

    async def run():
        req = main.StageGenerateRequest(test_case_spec={"testcases": [{"tc_id": "TC-001"}]}, history_record_id="dup00001")
        job = await main.stage_start("exec_cases", req)
        # 同一记录同一阶段不能并发
        with pytest.raises(main.HTTPException) as e:
            await main.stage_start("exec_cases", main.StageGenerateRequest(
                test_case_spec={"testcases": [{"tc_id": "TC-001"}]}, history_record_id="dup00001"))
        assert e.value.status_code == 409
        out = await main.stage_cancel(job["job_id"])
        assert out["status"] == "cancelled"
        evs = main.stage_jobs[job["job_id"]]["events"].events
        assert evs[-1]["type"] == "error" and evs[-1]["payload"]["cancelled"]

    del gate
    asyncio.run(run())


def test_hitl_job_expires(monkeypatch):
    import main

    monkeypatch.setenv("TESTFLOW_HITL_IDLE_HOURS", "0.0001")  # 约 0.36 秒

    async def run():
        first = await main.hitl_requirements_start(main.RequirementHITLStartRequest(requirements=["UE 注册被拒 cause #22"]))
        job = main.requirement_hitl_jobs[first["job_id"]]
        await asyncio.wait_for(job["task"], 10)
        assert job["status"] == "expired"

    asyncio.run(run())


# ---------- 准确性 ----------

def test_flag_for_human_review():
    tcs = [
        {"tc_id": "TC-001", "tags": ["Fallback"], "trace": {"source_refs": ["ROW-001"]}},
        {"tc_id": "TC-002", "trace": {"source_refs": ["ROW-002"]}},
        {"tc_id": "TC-003", "trace": {"source_refs": ["ROW-003"]}},
        {"tc_id": "TC-004", "trace": {"source_refs": ["ROW-004"]}, "requirement_configs": [{"status": "conflict"}]},
        {"tc_id": "TC-005", "trace": {"source_refs": ["ROW-005"]}},
    ]
    s = flag_for_human_review(tcs, {"TC-002": ["缺少通过标准"]}, {"ROW-003": ["专家评审：没有等待步骤"]})
    assert s["needs_review"] == 4 and s["fallback"] == 1 and s["unresolved"] == 1 and s["reworked_unreviewed"] == 1
    assert "没有等待步骤" in tcs[2]["review_flags"][0]
    assert tcs[4]["needs_review"] is False and "review_flags" not in tcs[4]


# ---------- 人工评审 ----------

def _spec():
    return {"final_requirements": [{"req_id": "REQ-001", "title": "注册被拒", "expected": ["不再注册"]}],
            "understanding": {"REQ-001": {"confirmed": True}}}


def test_baseline_signature_blocks_forgery():
    spec = _spec()
    ok, g = clarify_stage.freeze(spec, confirmer="王工")
    assert ok and g["frozen"] and not g["unsigned"]
    forged = json.loads(json.dumps(spec))
    forged["baseline"]["confirmer"] = "李工"  # 改确认人
    g2 = clarify_stage.gate_status(forged)
    assert not g2["frozen"] and g2["unsigned"] and not g2["design_allowed"]
    # 自己算指纹伪造基线（没有签名）
    fake = _spec()
    fake["baseline"] = {"version": 1, "confirmer": "x", "frozen_at": "now", "fingerprint": clarify_stage.fingerprint(fake)}
    assert not clarify_stage.gate_status(fake)["frozen"]


def test_review_provenance_in_document():
    import main

    rec = {"record_id": "prov0001", "requirement_input": ["x"], "requirement_spec": _spec(),
           "test_case_spec": {"testcases": [], "quality_summary": {"total": 3, "needs_review": 2, "fallback": 2}}}
    p = main.review_provenance(rec)
    assert p["requirements"]["state"] == "not_frozen" and p["testcases"]["needs_review"] == 2
    clarify_stage.freeze(rec["requirement_spec"], confirmer="王工")
    assert main.review_provenance(rec)["requirements"]["state"] == "frozen"
    doc = main._render_design_document_html(rec)
    assert "评审留痕与可信度" in doc and "王工" in doc and "需人工重点复核 2" in doc


# ---------- MCP ----------

def test_mcp_handshake_and_tools():
    c = _client()
    init = _rpc(c, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}})
    assert init["result"]["protocolVersion"] == "2025-06-18" and "tools" in init["result"]["capabilities"]
    assert c.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}).status_code == 202
    disc = _rpc(c, "server/discover", {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}})["result"]
    assert "2026-07-28" in disc["supportedVersions"] and disc["resultType"] == "complete"
    bad = _rpc(c, "tools/list", {"_meta": {"io.modelcontextprotocol/protocolVersion": "1999-01-01"}})
    assert bad["error"]["code"] == -32022
    names = [t["name"] for t in _rpc(c, "tools/list")["result"]["tools"]]
    assert "start_generation" in names and "get_job" in names
    assert "freeze_requirements" in names and "accept_revision" in names and "export_outputs" in names, "agent 能走完全流程"
    assert _rpc(c, "nope")["error"]["code"] == -32601
    assert c.get("/mcp").status_code == 405


def test_mcp_human_gates_can_be_turned_off(monkeypatch):
    c = _client()
    monkeypatch.setenv("TESTFLOW_MCP_HUMAN_GATES", "0")
    assert "freeze_requirements" not in [t["name"] for t in _rpc(c, "tools/list")["result"]["tools"]]
    res = _rpc(c, "tools/call", {"name": "freeze_requirements", "arguments": {"record_id": "x", "confirmer": "a"}})["result"]
    assert res["isError"] and "网页" in res["content"][0]["text"]


def test_mcp_token_and_origin(monkeypatch):
    c = _client()
    monkeypatch.setenv("TESTFLOW_MCP_TOKEN", "s3cret")
    body = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    assert c.post("/mcp", json=body).status_code == 401
    assert c.post("/mcp", json=body, headers={"Authorization": "Bearer s3cret"}).status_code == 200
    monkeypatch.delenv("TESTFLOW_MCP_TOKEN")
    assert c.post("/mcp", json=body, headers={"Origin": "http://evil.example"}).status_code == 403


def test_mcp_end_to_end_generation():
    with _client() as c:
        _, status = _call(c, "testflow_status")
        assert status["llm"]["enabled"] is False
        _, parsed = _call(c, "parse_requirements", {"text": REQ})
        assert len(parsed["requirements"]) == 2
        res, started = _call(c, "start_generation", {"requirements": REQ, "expert_review": False,
                                                     "test_environments": ["AMARISOFT", "REAL_NETWORK"]})
        assert not res["isError"], started
        assert started["requirements"]["ids"] == ["AR-1001", "AR-1002"]
        job = None
        for _ in range(20):
            _, job = _call(c, "get_job", {"job_id": started["job_id"], "wait_seconds": 5})
            if job["status"] != "running":
                break
        assert job["status"] == "completed", job
        out = job["result"]
        rid = out["record_id"]
        assert out["counts"]["testcases"] >= 2 and out["document_url"].startswith("http")
        # 没配大模型：用例全是规则兜底，必须标成需人工复核；需求没定稿也要说清楚
        assert out["quality_summary"]["fallback"] == out["counts"]["testcases"] == out["quality_summary"]["needs_review"]
        assert out["review"]["requirements"]["state"] == "not_frozen"
        _, tcs = _call(c, "get_design", {"record_id": rid, "section": "testcases", "needs_review_only": True, "limit": 1})
        assert tcs["total"] >= 2 and tcs["next_offset"] == 1 and tcs["items"][0]["review_flags"]
        _, reqs = _call(c, "get_design", {"record_id": rid, "section": "requirements"})
        assert {r["req_id"] for r in reqs["items"]} == {"AR-1001", "AR-1002"}
        _, listed = _call(c, "list_designs", {})
        assert any(i["record_id"] == rid and i["needs_review_count"] for i in listed["items"])
        # 设计阶段要求需求定稿：没定稿时 run_stage 被拒
        res, err = _call(c, "run_stage", {"record_id": rid, "stage": "design"})
        assert res["isError"] and "定稿" in err["error"]
        res, again = _call(c, "run_stage", {"record_id": rid, "stage": "exec_cases"})
        assert not res["isError"], again
        _, job2 = _call(c, "get_job", {"job_id": again["job_id"], "wait_seconds": 30})
        assert job2["status"] == "completed"


def test_mcp_stop_after_requirements_and_clarifications():
    with _client() as c:
        _, started = _call(c, "start_generation", {"requirements": ["UE 注册被拒 cause #22"], "stop_after": "requirements"})
        _, job = _call(c, "get_job", {"job_id": started["job_id"], "wait_seconds": 30})
        assert job["status"] == "completed" and job["result"]["status"] == "requirements_completed"
        rid = job["result"]["record_id"]
        _, clar = _call(c, "get_design", {"record_id": rid, "section": "clarifications"})
        assert "gate" in clar and clar["gate"]["frozen"] is False
        res, err = _call(c, "answer_clarifications", {"record_id": rid, "answers": [{"id": "CLR-999", "action": "waive"}],
                                                      "answered_by": ""})
        assert res["isError"]


def test_mcp_full_flow_by_agent(tmp_path):
    """agent 全程：需求评审 → 回填澄清 + 确认理解 → 定稿 → 设计 → 用例 → 可执行用例 → 导出产出物。"""
    def wait(c, job_id):
        _, job = _call(c, "get_job", {"job_id": job_id, "wait_seconds": 30})
        assert job["status"] == "completed", job
        return job

    with _client() as c:
        _, started = _call(c, "start_generation", {"requirements": REQ, "stop_after": "requirements",
                                                   "test_environments": ["AMARISOFT"], "expert_review": False})
        rid = wait(c, started["job_id"])["result"]["record_id"]
        # 定稿前置条件没满足时拒绝
        res, err = _call(c, "freeze_requirements", {"record_id": rid, "confirmer": "需求方张工"})
        assert res["isError"] and "理解" in err["error"]
        _, clar = _call(c, "get_design", {"record_id": rid, "section": "clarifications", "limit": 50})
        assert clar["understanding_cards"]
        answers = [{"id": it["id"], "action": "waive"} for it in clar["items"] if it.get("blocking") and it["status"] == "open"]
        res, ans = _call(c, "answer_clarifications", {"record_id": rid, "answers": answers, "answered_by": "需求方张工",
                                                      "confirm_understanding": ["all"]})
        assert not res["isError"], ans
        assert ans["gate"]["ready_to_freeze"], ans
        res, fz = _call(c, "freeze_requirements", {"record_id": rid, "confirmer": "需求方张工"})
        assert not res["isError"] and fz["gate"]["frozen"], fz
        for stage in ("design", "testcases", "exec_cases"):
            res, st = _call(c, "run_stage", {"record_id": rid, "stage": stage, "expert_review": False})
            assert not res["isError"], st
            wait(c, st["job_id"])
        _, summary = _call(c, "get_design", {"record_id": rid})
        req = summary["review"]["requirements"]
        assert req["state"] == "frozen" and "经 MCP 提交" in req["confirmer"]
        res, out = _call(c, "export_outputs", {"record_id": rid, "save_to_dir": str(tmp_path)})
        assert not res["isError"], out
        fmts = {f["format"] for f in out["files"]}
        assert fmts == {"xlsx", "document", "map", "exec_cases"}
        for f in out["files"]:
            assert f["bytes"] > 500 and os.path.exists(f["path"])
        assert c.get(f"/api/design-history/{rid}/testcases.xlsx").content[:2] == b"PK"
        route = next(f["route"] for f in out["files"] if f["format"] == "exec_cases")
        assert c.get(f"/api/design-history/{rid}/exec-cases/{route}.json").json()["format"]
        res, bad = _call(c, "accept_revision", {"record_id": rid, "proposal_id": "nope00", "accepted": ["CH-1"], "reviewer": "王工"})
        assert res["isError"]


def test_final_review_accept_requires_reviewer_and_risky_confirm():
    from core import final_revision as FR

    prop = {"changes": [{"change_id": "CH-1", "status": "blocked"}, {"change_id": "CH-2", "status": "ok", "gate": {"unbacked": ["x"]}},
                        {"change_id": "CH-3", "status": "ok", "gate": {}}]}
    assert FR.risky_changes(prop, ["CH-1", "CH-2", "CH-3"]) == ["CH-1", "CH-2"]
    assert FR.risky_changes(prop, ["CH-3"]) == []


def test_split_short_ids_but_not_release_tags():
    assert split_requirement_text("AR-1: 甲\nAR-2: 乙")["split_by"] == "req_id"
    assert split_requirement_text("Rel-17 引入 NTN\nRel-18 扩展 NTN")["split_by"] == "none"
