"""外部渠道（邮件 agent）对接 MCP：附件直传（docx / pdf / xlsx）、来源去重、inline 导出、完成回调、并发排队。没配大模型，按规则跑通。"""
import base64
import hashlib
import hmac
import io
import json
import os
import sys
import tempfile
import threading
import uuid
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("TESTFLOW_DATA_DIR", tempfile.mkdtemp(prefix="testflow-test-"))

import pytest  # noqa: E402

from utils import doc_extract  # noqa: E402
from utils.req_import import parse_requirement_document  # noqa: E402

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _p(text):
    return f'<w:p><w:r><w:t xml:space="preserve">{text}</w:t></w:r></w:p>'


def _tbl(rows, vmerge_col=None):
    out = []
    for i, row in enumerate(rows):
        cells = []
        for j, c in enumerate(row):
            pr = ""
            if vmerge_col == j and i > 0:
                pr = '<w:tcPr><w:vMerge w:val="restart"/></w:tcPr>' if c else "<w:tcPr><w:vMerge/></w:tcPr>"
            cells.append(f"<w:tc>{pr}{_p(c) if c else '<w:p/>'}</w:tc>")
        out.append("<w:tr>" + "".join(cells) + "</w:tr>")
    return "<w:tbl>" + "".join(out) + "</w:tbl>"


def make_docx(body_xml: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>')
        z.writestr("word/document.xml", f'<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="{W}"><w:body>{body_xml}</w:body></w:document>')
    return buf.getvalue()


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


DOCX_TABLE = make_docx(
    _p("NTN 注册需求说明")
    + _p("背景：本特性用于 NTN 卫星接入场景。")
    + _tbl([["版本", "日期", "修改描述"], ["V1.0", "2026-12-01", "初稿"]])  # 修订记录表：没有编号列，不能当需求表
    + _tbl([["上级需求", "需求编号", "需求描述"],
            ["SR-1 NTN 接入", "AR-2001", "UE 在 NTN 小区注册被拒 cause #22，T3346 运行期间不得再次注册"],
            ["", "AR-2002", "注册成功后 10s 内完成 PDU 会话建立"]], vmerge_col=0)
    + _p("备注：频段 n256。"))
DOCX_TEXT = make_docx(_p("AR-3001：UE 支持 NTN 定时提前（TA）上报。") + _p("AR-3002：UE 在 RLF 后 2s 内发起 RRC 重建。"))


def _client():
    from fastapi.testclient import TestClient
    import main

    return TestClient(main.app)


def _call(client, name, args=None):
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args or {}}})
    assert r.status_code == 200, r.text
    res = r.json()["result"]
    return res, res.get("structuredContent") or json.loads(res["content"][0]["text"])


def _wait(c, job_id, timeout=30):
    _, job = _call(c, "get_job", {"job_id": job_id, "wait_seconds": timeout})
    assert job["status"] == "completed", job
    return job


# ---------- 附件解析 ----------

def test_docx_requirement_table_and_context():
    out = parse_requirement_document("需求.docx", DOCX_TABLE)
    assert out["split_by"] == "docx_table"
    assert [m["req_id"] for m in out["meta"]] == ["AR-2001", "AR-2002"]
    # 纵向合并的上级需求单元格沿用到下一行
    assert "SR-1" in out["meta"][1]["group"][0]
    assert "背景" in out["context"] and "n256" in out["context"] and "AR-2001" not in out["context"]


def test_docx_text_split_by_ids_and_errors():
    out = parse_requirement_document("需求.docx", DOCX_TEXT)
    assert out["split_by"] == "req_id" and [m["req_id"] for m in out["meta"]] == ["AR-3001", "AR-3002"]
    with pytest.raises(ValueError, match="docx"):
        parse_requirement_document("坏文件.docx", b"not a zip")
    with pytest.raises(ValueError, match=".doc"):
        doc_extract.extract_document("旧格式.doc", b"\xd0\xcf\x11\xe0")
    with pytest.raises(ValueError, match="太长"):
        parse_requirement_document("长文.txt", ("很长的需求描述。" * 5000).encode())


def test_scanned_pdf_is_rejected():
    from pypdf import PdfWriter

    w = PdfWriter()
    w.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    w.write(buf)
    with pytest.raises(ValueError, match="扫描件"):
        parse_requirement_document("扫描.pdf", buf.getvalue())


def test_parse_requirements_tool_accepts_docx():
    with _client() as c:
        res, out = _call(c, "parse_requirements", {"filename": "需求.docx", "content_base64": b64(DOCX_TABLE)})
        assert not res["isError"], out
        assert len(out["requirements"]) == 2 and out["split_by"] == "docx_table"


# ---------- 邮件全流程 ----------

def test_email_flow_attachments_dedupe_inline_export():
    tag = uuid.uuid4().hex[:8]
    src = {"channel": "email", "external_ref": f"<msg-{tag}@example.com>", "requester": f"Zhang.{tag}@Example.com", "subject": "NTN 注册测试设计"}
    with _client() as c:
        res, started = _call(c, "start_generation", {
            "attachments": [{"filename": "需求.docx", "content_base64": b64(DOCX_TABLE)},
                            {"filename": "运营商口径.txt", "content_base64": b64("T3346 取 12 分钟".encode())}],
            "source": src, "expert_review": False, "test_environments": ["AMARISOFT"]})
        assert not res["isError"], started
        assert started["requirements"]["ids"] == ["AR-2001", "AR-2002"]
        used = {a["filename"]: a["used_as"] for a in started["attachments"]}
        assert used == {"需求.docx": "requirements", "运营商口径.txt": "reference"}
        # 邮件重复投递：运行中直接返回同一个任务
        _, dup = _call(c, "start_generation", {"requirements": "x", "source": src})
        assert dup["deduplicated"] and dup["job_id"] == started["job_id"]
        _, jobs = _call(c, "list_jobs", {"external_ref": src["external_ref"]})
        assert jobs["items"][0]["job_id"] == started["job_id"]
        job = _wait(c, started["job_id"])
        rid = job["result"]["record_id"]
        assert job["result"]["source"]["external_ref"] == src["external_ref"]
        # 结束后再投递：返回已有记录，不重新生成
        _, dup2 = _call(c, "start_generation", {"requirements": "x", "source": src})
        assert dup2["deduplicated"] and dup2["record_id"] == rid
        _, listed = _call(c, "list_designs", {"requester": f"zhang.{tag}@example.com"})
        assert [i["record_id"] for i in listed["items"]] == [rid]
        _, none = _call(c, "list_designs", {"external_ref": "<other@example.com>"})
        assert none["items"] == []
        record = json.loads(c.get(f"/api/design-history/{rid}").text)
        assert record["source"]["requester"] == src["requester"]

        res, out = _call(c, "export_outputs", {"record_id": rid, "formats": ["xlsx", "document"], "inline": True})
        assert not res["isError"], out
        for f in out["files"]:
            data = base64.b64decode(f["content_base64"])
            assert len(data) == f["bytes"] and hashlib.sha256(data).hexdigest() == f["sha256"]
            assert f["filename"].endswith(f["name"])
        assert base64.b64decode(out["files"][0]["content_base64"])[:2] == b"PK"
        assert out["design"]["counts"]["testcases"] >= 2 and "review" in out["design"]
        # 文本内容不重复带 base64，文件以 resource 块给出
        assert "content_base64" in res["content"][0]["text"] and len(res["content"][0]["text"]) < 200000
        blobs = [b for b in res["content"] if b["type"] == "resource"]
        assert len(blobs) == 2 and blobs[0]["resource"]["blob"] == out["files"][0]["content_base64"]
        # 超出 inline 上限：只给地址
        _, small = _call(c, "export_outputs", {"record_id": rid, "formats": ["xlsx"], "inline": True, "max_inline_bytes": 10})
        assert "content_base64" not in small["files"][0] and small["notes"]
        # force_new 时重新生成
        _, again = _call(c, "start_generation", {"requirements": "AR-1：开机注册", "source": src, "force_new": True,
                                                 "stop_after": "requirements"})
        assert again.get("job_id") and not again.get("deduplicated")
        _wait(c, again["job_id"])


def test_attachment_roles_and_limits():
    with _client() as c:
        # 正文给了需求：Word 自动当参考资料
        _, st = _call(c, "start_generation", {"requirements": "AR-9：开机注册",
                                              "attachments": [{"filename": "a.docx", "content_base64": b64(DOCX_TEXT)}],
                                              "stop_after": "requirements"})
        assert st["attachments"][0]["used_as"] == "reference" and st["requirements"]["count"] == 1
        _wait(c, st["job_id"])
        # 显式 role=requirements：两边合并，编号不冲突
        _, st = _call(c, "start_generation", {"requirements": "AR-9：开机注册",
                                              "attachments": [{"filename": "a.docx", "content_base64": b64(DOCX_TEXT), "role": "requirements"}],
                                              "stop_after": "requirements"})
        assert st["requirements"]["count"] == 3 and "AR-3001" in st["requirements"]["ids"]
        _wait(c, st["job_id"])
        res, err = _call(c, "start_generation", {"attachments": [{"filename": "a.exe", "content_base64": b64(b"MZ")}]})
        assert res["isError"] and "不支持" in err["error"]
        res, err = _call(c, "start_generation", {})
        assert res["isError"]
        res, err = _call(c, "start_generation", {"attachments": [{"filename": "a.docx", "content_base64": b64(b"xx")}]})
        assert res["isError"] and "a.docx" in err["error"]


# ---------- 回调与排队 ----------

def test_callback_posts_signed_result(monkeypatch):
    monkeypatch.setenv("TESTFLOW_MCP_TOKEN", "sekret")
    got = []
    done = threading.Event()

    class H(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = self.rfile.read(int(self.headers["Content-Length"]))
            got.append((self.headers, body))
            self.send_response(204)
            self.end_headers()
            done.set()

        def log_message(self, *a):
            pass

    ref = f"<cb-{uuid.uuid4().hex}@x>"
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with _client() as c:
            hdr = {"Authorization": "Bearer sekret"}
            r = c.post("/mcp", headers=hdr, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "start_generation", "arguments": {
                    "requirements": "AR-1：开机注册", "stop_after": "requirements", "source": {"external_ref": ref},
                    "callback_url": f"http://127.0.0.1:{srv.server_port}/hook"}}})
            started = r.json()["result"]["structuredContent"]
            assert started["callback_url"].endswith("/hook")
            r = c.post("/mcp", headers=hdr, json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "get_job", "arguments": {"job_id": started["job_id"], "wait_seconds": 30}}})
            assert r.json()["result"]["structuredContent"]["status"] == "completed"
            assert done.wait(10)
        headers, body = got[0]
        payload = json.loads(body)
        assert payload["event"] == "job.finished" and payload["job_id"] == started["job_id"]
        assert payload["status"] == "completed" and payload["source"]["external_ref"] == ref
        assert payload["result"]["record_id"]
        sig = "sha256=" + hmac.new(b"sekret", body, hashlib.sha256).hexdigest()
        assert headers["X-TestFlow-Signature"] == sig
    finally:
        srv.shutdown()


def test_bad_callback_url_rejected():
    with _client() as c:
        res, err = _call(c, "start_generation", {"requirements": "AR-1：开机注册", "callback_url": "file:///etc/passwd"})
        assert res["isError"] and "callback_url" in err["error"]


def test_concurrency_limit_queues_jobs(monkeypatch):
    import asyncio

    import main
    from core.events import EventLog

    monkeypatch.setenv("TESTFLOW_MAX_CONCURRENT_JOBS", "1")
    monkeypatch.setattr(main, "_job_semaphore", None)
    gate = asyncio.Event()
    order = []

    async def fake_runner(payload, events):
        order.append(("start", id(payload)))
        await gate.wait()
        return {"warnings": []}

    async def scenario():
        monkeypatch.setitem(main.__dict__, "_stage_design", fake_runner)
        ids = []
        for n in range(2):
            jid = f"q{n}"
            main.stage_jobs[jid] = {"job_id": jid, "stage": "design", "status": "running", "payload": main.StageGenerateRequest(),
                                    "events": EventLog().bind(), "result": None, "error": None}
            main.stage_jobs[jid]["task"] = asyncio.create_task(main._run_stage_job(jid))
            ids.append(jid)
        await asyncio.sleep(0.1)
        assert len(order) == 1 and main.stage_jobs["q1"].get("queued") is True
        assert any(e["payload"].get("label") == "排队中" for e in main.stage_jobs["q1"]["events"].events if e["type"] == "node_running")
        gate.set()
        await asyncio.gather(*(main.stage_jobs[j]["task"] for j in ids))
        assert [main.stage_jobs[j]["status"] for j in ids] == ["completed", "completed"]
        assert main.stage_jobs["q1"]["queued"] is False

    asyncio.run(scenario())


# ---------- 入口预检 ----------

@pytest.fixture
def llm_on(monkeypatch):
    from utils import llm_client

    orig = llm_client.LLMSettings.public
    monkeypatch.setattr(llm_client.LLMSettings, "public", lambda self: {**orig(self), "enabled": True})


def test_check_submission_accepts_good_material(llm_on):
    with _client() as c:
        res, out = _call(c, "check_submission", {"attachments": [{"filename": "需求.docx", "content_base64": b64(DOCX_TABLE)}]})
        assert not res["isError"], out
        assert out["decision"] == "accept" and out["ok"] and out["requirements"]["count"] == 2
        assert out["requirements"]["preview"][0]["req_id"] == "AR-2001"
        assert "已收到 2 条需求" in out["reply_text"]


def test_check_submission_rejects_with_reply(llm_on):
    with _client() as c:
        _, out = _call(c, "check_submission", {"attachments": [
            {"filename": "旧.doc", "content_base64": b64(b"\xd0\xcf")},
            {"filename": "坏.docx", "content_base64": b64(b"xx")},
        ]})
        assert out["decision"] == "reject"
        codes = {i["code"] for i in out["issues"]}
        assert codes == {"LEGACY_DOC", "BAD_FILE"}
        assert "另存为 .docx" in out["reply_text"] and "重新发送" in out["reply_text"]
        # 需求太简略：退回；没有期望结果：提醒
        _, out = _call(c, "check_submission", {"requirements": "AR-1：开机注册\nAR-2：UE 在 n78 小区开机后执行注册流程并检查 5GMM 状态和日志"})
        lv = {i["code"]: i["level"] for i in out["issues"]}
        assert out["decision"] == "reject" and lv["REQ_TOO_SHORT"] == "reject" and "AR-1" in out["reply_text"]
        assert lv.get("REQ_NO_EXPECTATION") == "warn"
        # 什么都没有
        _, out = _call(c, "check_submission", {})
        assert out["decision"] == "reject" and out["issues"][0]["code"] == "NO_REQUIREMENTS"


def test_check_submission_warnings_and_hold(llm_on, monkeypatch):
    with _client() as c:
        two_docs = [{"filename": "a.docx", "content_base64": b64(DOCX_TEXT)}, {"filename": "b.txt", "content_base64": b64("背景说明".encode())}]
        _, out = _call(c, "check_submission", {"attachments": two_docs})
        assert out["decision"] == "accept" and any(i["code"] == "ROLE_GUESSED" for i in out["issues"])
        assert "提示" in out["reply_text"]
        long_text = "UE 在 NTN 小区完成注册后应上报定时提前量，" * 20
        _, out = _call(c, "check_submission", {"requirements": long_text})
        assert any(i["code"] == "NO_REQ_IDS" for i in out["issues"])
    # 大模型没配：暂缓，不怪需求方
    from utils import llm_client

    monkeypatch.setattr(llm_client.LLMSettings, "public", lambda self: {"enabled": False, "model": ""})
    with _client() as c:
        _, out = _call(c, "check_submission", {"attachments": [{"filename": "需求.docx", "content_base64": b64(DOCX_TABLE)}]})
        assert out["decision"] == "hold"
        svc = [i for i in out["issues"] if i["level"] == "service"]
        assert svc and svc[0]["audience"] == "operator" and "大模型" not in out["reply_text"]


def test_submission_guide_and_template():
    from utils import intake
    from utils.req_import import parse_requirement_sheet

    with _client() as c:
        res, out = _call(c, "get_submission_guide", {})
        assert "提交规范" in out["markdown"] and any(r["code"] == "REQ_TOO_SHORT" for r in out["rules"])
        data = base64.b64decode(out["template"]["content_base64"])
        # 模板本身能被需求清单导入识别，且示例需求能通过预检
        parsed = parse_requirement_sheet("需求清单模板.xlsx", data)
        assert [m["req_id"] for m in parsed["meta"]] == ["AR-001", "AR-002"]
        assert not intake.requirement_quality(parsed["requirements"], parsed["meta"])
        assert any(b["type"] == "resource" for b in res["content"]) and len(res["content"][0]["text"]) < 20000
    with open(os.path.join(ROOT, "docs", "REQUIREMENT_SUBMISSION_GUIDE.md"), encoding="utf-8") as f:
        assert f.read() == intake.GUIDE, "docs 里的规范要和 utils/intake.py 的 GUIDE 一致"
