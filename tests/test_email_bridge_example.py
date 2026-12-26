"""examples/email_agent 参考代码对真实 HTTP 服务跑一遍：快速模式和澄清模式各一封邮件，邮件收发用替身。"""
import os
import socket
import sys
import tempfile
import threading
import time
import uuid
from email.message import EmailMessage

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "examples", "email_agent"))
os.environ.setdefault("TESTFLOW_DATA_DIR", tempfile.mkdtemp(prefix="testflow-test-"))

import pytest  # noqa: E402

from test_mcp_email_channel import DOCX_TABLE  # noqa: E402

bridge_mod = pytest.importorskip("testflow_email_bridge")


@pytest.fixture(scope="module")
def server():
    import uvicorn

    import main

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(main.app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    for _ in range(100):
        if srv.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/mcp"
    srv.should_exit = True
    t.join(5)


@pytest.fixture
def llm_on(monkeypatch):
    """预检要求大模型已配置；这里只让预检认为已配置，流水线仍按规则跑（不发真实请求）。"""
    from utils import llm_client

    orig = llm_client.LLMSettings.public
    monkeypatch.setattr(llm_client.LLMSettings, "public", lambda self: {**orig(self), "enabled": True})


class FakeMailer:
    def __init__(self):
        self.sent = []

    def send(self, to, subject, text, in_reply_to="", files=None):
        mid = f"<out-{len(self.sent)}@bridge>"
        self.sent.append({"to": to, "subject": subject, "text": text, "in_reply_to": in_reply_to, "files": files or [], "id": mid})
        return mid


def _mail(mid, sender, subject, body, attach=None, reply_to=""):
    m = EmailMessage()
    m["Message-ID"], m["From"], m["Subject"] = mid, sender, subject
    if reply_to:
        m["In-Reply-To"] = reply_to
    m.set_content(body)
    if attach:
        m.add_attachment(attach, maintype="application", subtype="vnd.openxmlformats-officedocument.wordprocessingml.document",
                         filename="需求.docx")
    return m


def _drain(bridge, rounds=40):
    for _ in range(rounds):
        rows = bridge.store.pending()
        if not rows:
            return
        for row in rows:
            bridge.on_job_done(row)
        time.sleep(0.2)
    raise AssertionError("任务没有结束")


def test_quick_mode(server, tmp_path, llm_on):
    q1 = f"<q1-{uuid.uuid4().hex}@example.com>"
    mailer = FakeMailer()
    bridge = bridge_mod.Bridge(bridge_mod.TestFlowClient(server), bridge_mod.Store(str(tmp_path / "db.sqlite")), mailer,
                               ["example.com"], mode="quick")
    bridge.on_mail(_mail(q1, "张工 <zhang@example.com>", "NTN 测试设计", "请见附件", DOCX_TABLE))
    bridge.on_mail(_mail(q1, "张工 <zhang@example.com>", "NTN 测试设计", "请见附件", DOCX_TABLE))  # 重复投递
    bridge.on_mail(_mail("<evil@x.com>", "x@evil.com", "spam", "AR-1: x"))  # 白名单外：不处理、不回信
    assert len(mailer.sent) == 1 and "已收到 2 条需求" in mailer.sent[0]["text"]
    _drain(bridge)
    final = mailer.sent[-1]
    assert "产出物" in final["subject"] and final["in_reply_to"] == q1
    assert {f["filename"].rsplit("-", 1)[-1] for f in final["files"]} == {"测试用例.xlsx", "测试设计文档.html", "测试架构图.html"}
    assert "需人工重点复核" in final["text"]


def test_clarify_mode(server, tmp_path, llm_on):
    c1 = f"<c1-{uuid.uuid4().hex}@example.com>"
    mailer = FakeMailer()
    tf = bridge_mod.TestFlowClient(server)
    bridge = bridge_mod.Bridge(tf, bridge_mod.Store(str(tmp_path / "db.sqlite")), mailer, ["example.com"], mode="clarify")
    bridge.on_mail(_mail(c1, "li@example.com", "注册测试", "AR-1001：UE 注册被拒 cause #22，T3346 运行期间不得再次注册"))
    _drain(bridge)
    ask = mailer.sent[-1]
    assert "需要你确认" in ask["subject"]
    row = bridge.store.get(c1)
    clar = tf.call("get_design", record_id=row["record_id"], section="clarifications", limit=50)
    lines = [f"{it['id']}: 豁免" for it in clar["items"] if it.get("blocking") and it.get("status") == "open"] + ["确认理解: 全部"]
    # 别人冒充回信：不处理
    bridge.on_mail(_mail("<fake@example.com>", "wang@example.com", "Re", "\n".join(lines), reply_to=ask["id"]))
    assert bridge.store.get(c1)["state"] == "awaiting_answers"
    bridge.on_mail(_mail("<c2@example.com>", "li@example.com", "Re: 注册测试", "\n".join(lines) + "\n\n> 引用的原文", reply_to=ask["id"]))
    _drain(bridge)
    final = mailer.sent[-1]
    assert "产出物" in final["subject"] and final["files"]
    summary = tf.call("get_design", record_id=row["record_id"])
    assert summary["review"]["requirements"]["state"] == "frozen"


def test_parse_answers():
    answers, confirm = bridge_mod.parse_answers("CLR-003: T3346 取 12 分钟\nclr-4：采纳\nCLR-005: 豁免\n确认理解: AR-1, AR-2")
    assert answers == [{"id": "CLR-003", "action": "answer", "answer": "T3346 取 12 分钟"},
                       {"id": "CLR-4", "action": "accept"}, {"id": "CLR-005", "action": "waive"}]
    assert confirm == ["AR-1", "AR-2"]


def test_rejects_bad_material_with_guide(server, tmp_path, llm_on):
    mailer = FakeMailer()
    bridge = bridge_mod.Bridge(bridge_mod.TestFlowClient(server), bridge_mod.Store(str(tmp_path / "db.sqlite")), mailer,
                               ["example.com"], mode="quick")
    m = _mail(f"<r-{uuid.uuid4().hex}@example.com>", "zhao@example.com", "测试需求", "AR-1：开机注册")
    m.add_attachment(b"\x89PNG", maintype="image", subtype="png", filename="image001.png")  # 签名图片：忽略，不导致退信
    bridge.on_mail(m)
    sent = mailer.sent[-1]
    assert "需修改" in sent["subject"] and "太简略" in sent["text"]
    assert {f["filename"] for f in sent["files"]} == {"测试需求提交规范.md", "需求清单模板.xlsx"}
    assert bridge.store.pending() == []


def test_holds_when_llm_not_configured(server, tmp_path):
    mailer = FakeMailer()
    bridge = bridge_mod.Bridge(bridge_mod.TestFlowClient(server), bridge_mod.Store(str(tmp_path / "db.sqlite")), mailer,
                               ["example.com"], mode="quick", operator="ops@example.com")
    mid = f"<h-{uuid.uuid4().hex}@example.com>"
    bridge.on_mail(_mail(mid, "zhao@example.com", "测试需求", "请见附件", DOCX_TABLE))
    assert [s["to"] for s in mailer.sent] == ["ops@example.com"] and "暂停接单" in mailer.sent[0]["subject"]
    assert bridge.store.get(mid)["state"] == "held"
    bridge.retry_held()  # 还没恢复：继续暂缓，不重复通知
    assert len(mailer.sent) == 1 and bridge.store.get(mid)["state"] == "held"
    from utils import llm_client

    orig = llm_client.LLMSettings.public
    llm_client.LLMSettings.public = lambda self: {**orig(self), "enabled": True}
    try:
        bridge.retry_held()  # 恢复后重新处理：提交生成
    finally:
        llm_client.LLMSettings.public = orig
    assert bridge.store.get(mid)["state"] == "running" and mailer.sent[-1]["to"] == "zhao@example.com"
    _drain(bridge)


def test_delivers_degraded_when_llm_down(server, tmp_path, llm_on, monkeypatch):
    """内网大模型整段不可用：仍然交付，回信里说明哪些内容是规则兜底、需人工复核。"""
    import main

    import core.llm as L

    monkeypatch.setattr(L, "_BACKOFF_BASE", 0)

    class Down:
        enabled, api_base, model = True, "http://llm.down", "m"

        def __init__(self, *a, **k):
            pass

        def chat(self, messages, **kw):
            raise RuntimeError("LLM 请求失败: <urlopen error timed out>")

    monkeypatch.setattr(main, "LLMClient", Down)
    mailer = FakeMailer()
    bridge = bridge_mod.Bridge(bridge_mod.TestFlowClient(server), bridge_mod.Store(str(tmp_path / "db.sqlite")), mailer,
                               ["example.com"], mode="quick")
    bridge.on_mail(_mail(f"<d-{uuid.uuid4().hex}@example.com>", "zhang@example.com", "NTN", "请见附件", DOCX_TABLE))
    _drain(bridge)
    final = mailer.sent[-1]
    assert "产出物" in final["subject"] and final["files"] and "大模型不稳定" in final["text"]
