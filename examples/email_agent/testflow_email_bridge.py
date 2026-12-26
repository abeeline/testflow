"""邮件 agent 对接 TestFlow MCP 的参考实现（只用 Python 标准库）。

流程：中介邮箱收到需求邮件 → 校验发件人 → 预检（check_submission，不合格退信附规范和模板）→ 附件直传 TestFlow（start_generation）→ 等任务结束 →
（澄清模式下）把阻塞问题发给需求方、解析回信回填 → 定稿 → 继续生成 → export_outputs(inline=true) 取产出物 → 回邮件给需求方。

这是参考代码，不是生产服务：重点是接口怎么调、状态怎么存、哪些地方要做校验。按你们的邮件 agent 框架改写即可。

运行：
    export TESTFLOW_MCP_URL=http://testflow-host:8010/mcp TESTFLOW_MCP_TOKEN=...
    export IMAP_HOST=... IMAP_USER=... IMAP_PASSWORD=... SMTP_HOST=... SMTP_PORT=465 SMTP_USER=... SMTP_PASSWORD=...
    export ALLOWED_SENDER_DOMAINS=example.com  MODE=quick   # quick：一键出结果；clarify：先澄清、需求方确认后再出
    export OPERATOR_EMAIL=ops@example.com TESTFLOW_DEADLINE_MINUTES=90   # 暂缓 / 失败通知谁；每段任务的大模型时间预算
    python testflow_email_bridge.py
"""
import base64
import email
import email.policy
import imaplib
import json
import os
import re
import smtplib
import sqlite3
import time
import urllib.error
import urllib.request
from email.message import EmailMessage
from email.utils import getaddresses, make_msgid, parseaddr
from typing import Any, Dict, List, Optional, Tuple

# 邮件里常见、但不是需求材料的附件：签名图片、日历邀请、名片、Outlook 封装。其他附件一律交给 TestFlow 预检（类型不对由它给出退信说明）
IGNORED_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ics", ".vcf", ".p7s")
IGNORED_NAMES = ("winmail.dat",)
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
DEADLINE_MINUTES = float(os.getenv("TESTFLOW_DEADLINE_MINUTES", "90"))  # 每段任务的大模型时间预算，到点按规则降级交付


# ------------------------------------------------------------------ MCP 客户端

class ToolFailed(Exception):
    """工具返回 isError=true：内容里的 error 是给人看的原因。"""


class TestFlowClient:
    """最小 MCP 客户端：Streamable HTTP + JSON 应答，无状态（2026-07-28 每个请求带 _meta 版本；旧版本服务端也兼容）。"""

    PROTOCOL = "2026-07-28"

    def __init__(self, url: str, token: str = "", timeout: int = 90):
        self.url, self.token, self.timeout, self._id = url, token, timeout, 0

    def _rpc(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        self._id += 1
        params = {**params, "_meta": {"io.modelcontextprotocol/protocolVersion": self.PROTOCOL}}
        body = json.dumps({"jsonrpc": "2.0", "id": self._id, "method": method, "params": params}).encode()
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.url, data=body, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            msg = json.loads(resp.read())
        if "error" in msg:
            raise RuntimeError(f"MCP {method} 协议错误：{msg['error']}")
        return msg["result"]

    def call(self, name: str, **arguments: Any) -> Dict[str, Any]:
        res = self._rpc("tools/call", {"name": name, "arguments": arguments})
        data = res.get("structuredContent") or json.loads(res["content"][0]["text"])
        if res.get("isError"):
            raise ToolFailed(data.get("error") if isinstance(data, dict) else str(data))
        return data

    def wait_job(self, job_id: str, max_minutes: float = 180) -> Dict[str, Any]:
        """长轮询到任务结束。get_job 每次最多挂 55 秒，HTTP 超时要比它长（这里 90 秒）。"""
        deadline = time.time() + max_minutes * 60
        while True:
            job = self.call("get_job", job_id=job_id, wait_seconds=50)
            if job["status"] != "running" or time.time() > deadline:
                return job


# ------------------------------------------------------------------ 本地状态（SQLite）

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    message_id TEXT PRIMARY KEY,      -- 需求邮件的 Message-ID，也作为 TestFlow source.external_ref
    requester TEXT NOT NULL,          -- 发件人地址
    subject TEXT,
    job_id TEXT,
    record_id TEXT,
    state TEXT NOT NULL,              -- running / awaiting_answers / done / failed
    last_mail_id TEXT,                -- 我们最近发给需求方的邮件 Message-ID（回信用 In-Reply-To 对上）
    raw BLOB,                         -- 暂缓（held）的原始邮件，TestFlow 恢复后重新处理
    updated_at REAL
);
"""


class Store:
    def __init__(self, path: str):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def get(self, message_id: str) -> Optional[sqlite3.Row]:
        return self.db.execute("SELECT * FROM requests WHERE message_id=?", (message_id,)).fetchone()

    def by_reply(self, refs: List[str]) -> Optional[sqlite3.Row]:
        for ref in refs:
            row = self.db.execute("SELECT * FROM requests WHERE last_mail_id=? OR message_id=?", (ref, ref)).fetchone()
            if row:
                return row
        return None

    def save(self, message_id: str, **fields: Any) -> None:
        fields["updated_at"] = time.time()
        if self.get(message_id):
            sets = ", ".join(f"{k}=?" for k in fields)
            self.db.execute(f"UPDATE requests SET {sets} WHERE message_id=?", (*fields.values(), message_id))
        else:
            cols = ", ".join(["message_id", *fields])
            self.db.execute(f"INSERT INTO requests ({cols}) VALUES ({', '.join('?' * (len(fields) + 1))})", (message_id, *fields.values()))
        self.db.commit()

    def pending(self) -> List[sqlite3.Row]:
        return self.db.execute("SELECT * FROM requests WHERE state='running'").fetchall()

    def held(self) -> List[sqlite3.Row]:
        return self.db.execute("SELECT * FROM requests WHERE state='held'").fetchall()

    def delete(self, message_id: str) -> None:
        self.db.execute("DELETE FROM requests WHERE message_id=?", (message_id,))
        self.db.commit()


# ------------------------------------------------------------------ 邮件解析

def sender_allowed(addr: str, allowed_domains: List[str]) -> bool:
    """发件人可以伪造：生产上还应检查 SPF/DKIM/DMARC 结果（Authentication-Results 头）或只接受内网邮件网关转来的信。"""
    domain = addr.rsplit("@", 1)[-1].lower()
    return bool(allowed_domains) and domain in allowed_domains


def attachments_of(msg: EmailMessage) -> Tuple[List[Dict[str, str]], List[str]]:
    out, skipped = [], []
    for part in msg.iter_attachments():
        name = part.get_filename() or ""
        data = part.get_payload(decode=True) or b""
        ext = os.path.splitext(name.lower())[1]
        if not name or ext in IGNORED_EXTS or name.lower() in IGNORED_NAMES or part.get_content_maintype() == "image":
            continue
        if len(data) > MAX_ATTACHMENT_BYTES:  # 太大的不上传，由 TestFlow 的规则说明原因
            skipped.append(f"{name}（超过 20 MB）")
            continue
        out.append({"filename": name, "content_base64": base64.b64encode(data).decode()})
    return out, skipped


def body_text(msg: EmailMessage) -> str:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    text = part.get_content()
    if part.get_content_type() == "text/html":
        text = re.sub(r"<[^>]+>", " ", text)
    # 去掉回信里引用的原文（"> " 开头、或“-----原始邮件-----”之后）
    text = re.split(r"\n-{3,}\s*(原始邮件|Original Message)", text)[0]
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith(">")).strip()


REQ_LINE = re.compile(r"^\s*[【\[]?[A-Za-z]{1,8}[-_]\d+", re.M)


def requirements_from_body(text: str) -> str:
    """正文里有行首需求编号（AR-001：…）才当需求，否则正文只是“请帮忙做测试设计”之类的说明，不传。"""
    return text if len(REQ_LINE.findall(text)) >= 1 else ""


ANSWER_LINE = re.compile(r"^\s*(CLR-\d+)\s*[:：]\s*(.+)$", re.M | re.I)
CONFIRM_LINE = re.compile(r"^\s*确认理解\s*[:：]\s*(.+)$", re.M)


def parse_answers(text: str) -> Tuple[List[Dict[str, str]], List[str]]:
    """回信格式（发问题时写在邮件里）：
        CLR-003: T3346 取 12 分钟
        CLR-004: 采纳         → accept（采纳 TestFlow 给的建议）
        CLR-005: 豁免         → waive
        确认理解: 全部         或  确认理解: AR-2001, AR-2002
    """
    answers = []
    for cid, val in ANSWER_LINE.findall(text):
        val = val.strip()
        action = {"采纳": "accept", "同意": "accept", "accept": "accept", "豁免": "waive", "waive": "waive"}.get(val.lower(), "answer")
        answers.append({"id": cid.upper(), "action": action, **({"answer": val} if action == "answer" else {})})
    confirm: List[str] = []
    m = CONFIRM_LINE.search(text)
    if m:
        val = m.group(1).strip()
        confirm = ["all"] if val in ("全部", "all", "ALL") else [x for x in re.split(r"[,，、\s]+", val) if x]
    return answers, confirm


# ------------------------------------------------------------------ 发邮件

class Mailer:
    def __init__(self):
        self.host, self.port = os.environ["SMTP_HOST"], int(os.getenv("SMTP_PORT", "465"))
        self.user, self.password = os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"]

    def send(self, to: str, subject: str, text: str, in_reply_to: str = "", files: Optional[List[Dict[str, Any]]] = None) -> str:
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = self.user, to, subject
        msg["Message-ID"] = make_msgid()
        if in_reply_to:
            msg["In-Reply-To"] = msg["References"] = in_reply_to
        msg.set_content(text)
        for f in files or []:
            maintype, subtype = (f.get("mime") or "application/octet-stream").split(";")[0].split("/")
            msg.add_attachment(base64.b64decode(f["content_base64"]), maintype=maintype, subtype=subtype, filename=f["filename"])
        with smtplib.SMTP_SSL(self.host, self.port) as s:
            s.login(self.user, self.password)
            s.send_message(msg)
        return msg["Message-ID"]


# ------------------------------------------------------------------ 主流程

class Bridge:
    def __init__(self, tf: TestFlowClient, store: Store, mailer: Mailer, allowed_domains: List[str], mode: str = "quick",
                 project_id: str = "", operator: str = ""):
        self.tf, self.store, self.mailer = tf, store, mailer
        self.allowed, self.mode, self.project_id, self.operator = allowed_domains, mode, project_id, operator
        self._guide: Optional[Dict[str, Any]] = None

    def guide_files(self) -> List[Dict[str, Any]]:
        """退信附件：《需求提交规范》和 Excel 模板，都从 TestFlow 取，规则改了这里自动跟上。"""
        if self._guide is None:
            self._guide = self.tf.call("get_submission_guide")
        g = self._guide
        md = {"filename": "测试需求提交规范.md", "mime": "text/markdown",
              "content_base64": base64.b64encode(g["markdown"].encode("utf-8")).decode()}
        return [md, g["template"]]

    # 1) 新邮件
    def on_mail(self, msg: EmailMessage, retry: bool = False) -> None:
        message_id = (msg.get("Message-ID") or "").strip()
        requester = parseaddr(msg.get("From", ""))[1].lower()
        subject = str(msg.get("Subject") or "测试设计需求")
        if not message_id or not requester:
            return
        refs = [r for _, r in getaddresses([msg.get("In-Reply-To", ""), msg.get("References", "")]) if r]
        refs = [r if r.startswith("<") else f"<{r}>" for r in refs]
        row = self.store.by_reply(refs) if refs else None
        if row and row["state"] == "awaiting_answers":
            return self.on_answers(row, msg, requester)
        if self.store.get(message_id):
            return  # 同一封邮件重复投递
        if not sender_allowed(requester, self.allowed):
            return  # 不回信，避免成为垃圾邮件反射器
        atts, skipped = attachments_of(msg)
        reqs = requirements_from_body(body_text(msg))
        material: Dict[str, Any] = {"attachments": atts, **({"requirements": reqs} if reqs else {})}
        # 先预检：不合格的直接退回需求方修改，不占生成队列
        check = self.tf.call("check_submission", **material)
        if check["decision"] == "reject":
            self.store.save(message_id, requester=requester, subject=subject, state="rejected")
            text = check["reply_text"] + (f"\n\n以下附件超过 20 MB 没有处理：{'、'.join(skipped)}" if skipped else "")
            self.mailer.send(requester, f"Re: {subject}（需求材料需修改）", text, in_reply_to=message_id, files=self.guide_files())
            return
        if check["decision"] == "hold":
            # TestFlow 自身的问题（大模型未配置等）：不怪需求方，通知管理员（只通知一次），保存原信，恢复后由 retry_held 重新处理
            self.store.save(message_id, requester=requester, subject=subject, state="held", raw=msg.as_bytes())
            if self.operator and not retry:
                ops = "\n".join(f"- {i['message']}" for i in check["issues"] if i["audience"] == "operator")
                self.mailer.send(self.operator, f"[TestFlow 暂停接单] {subject}", f"需求邮件 {message_id}（{requester}）暂缓处理：\n{ops}")
            return
        args: Dict[str, Any] = {
            **material, "expert_review": True, "deadline_minutes": DEADLINE_MINUTES,
            "source": {"channel": "email", "external_ref": message_id, "requester": requester,
                       "requester_name": parseaddr(msg.get("From", ""))[0], "subject": subject[:200]},
            "stop_after": "requirements" if self.mode == "clarify" else "exec_cases",
        }
        if self.project_id:
            args["project_id"] = self.project_id
        try:
            started = self.tf.call("start_generation", **args)
        except ToolFailed as exc:
            self.mailer.send(requester, f"Re: {subject}", f"需求没能提交给 TestFlow：{exc}", in_reply_to=message_id)
            return
        if started.get("deduplicated") and started.get("record_id"):
            # TestFlow 里已有这封邮件的记录（比如本地数据库丢了）：直接接着走，不重新生成
            rid = started["record_id"]
            self.store.save(message_id, requester=requester, subject=subject, record_id=rid, state="done")
            if started["design"]["counts"]["testcases"]:
                return self.deliver(message_id, requester, subject, rid)
            return self.ask_clarifications(message_id, requester, subject, rid)
        if started.get("deduplicated"):  # 同一封邮件的任务还在跑
            self.store.save(message_id, requester=requester, subject=subject, job_id=started["job_id"], state="running")
            return
        self.store.save(message_id, requester=requester, subject=subject, job_id=started["job_id"], state="running")
        note = "\n".join(f"- {a['filename']}：作为{'需求' if a['used_as'] == 'requirements' else '参考资料'}" for a in started.get("attachments") or [])
        self.mailer.send(requester, f"Re: {subject}", check["reply_text"] + (f"\n\n附件用途：\n{note}" if note else "")
                         + (f"\n以下附件超过 20 MB 没有处理：{'、'.join(skipped)}" if skipped else ""), in_reply_to=message_id)

    def retry_held(self) -> None:
        for row in self.store.held():
            msg = email.message_from_bytes(row["raw"], policy=email.policy.default)
            self.store.delete(row["message_id"])
            self.on_mail(msg, retry=True)

    # 2) 任务结束（轮询或 callback 触发）
    def on_job_done(self, row: sqlite3.Row) -> None:
        mid, to, subject = row["message_id"], row["requester"], row["subject"]
        try:
            job = self.tf.call("get_job", job_id=row["job_id"])
        except ToolFailed:
            # TestFlow 重启后内存里的任务没了：按来源找回已归档的记录
            found = self.tf.call("list_designs", external_ref=mid, limit=1)["items"]
            if found and found[0].get("testcase_count"):
                return self.deliver(mid, to, subject, found[0]["record_id"])
            if found and found[0].get("matrix_row_count"):  # 测试设计已归档：从用例阶段接着跑
                st = self.tf.call("run_stage", record_id=found[0]["record_id"], stage="testcases", deadline_minutes=DEADLINE_MINUTES)
                self.store.save(mid, record_id=found[0]["record_id"], job_id=st["job_id"], state="running")
                return
            self.store.save(mid, state="failed")
            self.mailer.send(to, f"Re: {subject}", "TestFlow 服务重启，任务中断了，请重新发送需求邮件。", in_reply_to=mid)
            return
        if job["status"] == "running":
            return
        if job["status"] != "completed":
            partial = job.get("partial") or {}
            if partial.get("record_id") and partial["counts"].get("test_points"):
                # 后面的阶段失败了，但测试设计已归档：先把已完成的部分交付出去，不让需求方空等
                return self.deliver(mid, to, subject, partial["record_id"], note=f"注意：生成中途出错（{job.get('error')}），以下是已完成的部分。")
            self.store.save(mid, state="failed")
            self.mailer.send(to, f"Re: {subject}", f"测试设计生成失败：{job.get('error')}。请稍后重新发送需求邮件。", in_reply_to=mid)
            if self.operator:
                self.mailer.send(self.operator, f"[TestFlow 任务失败] {subject}", f"{mid}（{to}）job {row['job_id']}：{job.get('error')}")
            return
        rid = job["result"]["record_id"]
        self.store.save(mid, record_id=rid)
        if job["kind"] == "auto" and job["result"].get("status") == "requirements_completed":
            return self.ask_clarifications(mid, to, subject, rid)
        if job["kind"] in ("design", "testcases"):  # 澄清模式下逐段继续
            nxt = {"design": "testcases", "testcases": "exec_cases"}[job["kind"]]
            st = self.tf.call("run_stage", record_id=rid, stage=nxt, deadline_minutes=DEADLINE_MINUTES)
            self.store.save(mid, job_id=st["job_id"], state="running")
            return
        self.deliver(mid, to, subject, rid)

    def ask_clarifications(self, mid: str, to: str, subject: str, rid: str) -> None:
        clar = self.tf.call("get_design", record_id=rid, section="clarifications", limit=50)
        blocking = [it for it in clar["items"] if it.get("blocking") and it.get("status") == "open"]
        cards = clar.get("understanding_cards") or []
        if clar["gate"].get("ready_to_freeze"):
            return self.freeze_and_continue(mid, to, rid)
        lines = ["TestFlow 对需求有以下问题，请直接回复本邮件，每行一条：", "  CLR-编号: 你的回答   （或写“采纳”用建议值、“豁免”跳过）", ""]
        for it in blocking:
            lines.append(f"{it['id']}（{it.get('req_id', '')}）{it.get('question', '')}" + (f"\n    建议：{it['suggestion']}" if it.get("suggestion") else ""))
        if cards:
            lines += ["", "另请确认 AI 对需求的理解，无误的话回复一行“确认理解: 全部”（或列出确认的需求编号）："]
            for c in cards:
                lines.append(f"[{c['req_id']}] {c.get('title', '')}\n{c.get('text', '')}")
        mail_id = self.mailer.send(to, f"Re: {subject}（需要你确认）", "\n".join(lines), in_reply_to=mid)
        self.store.save(mid, state="awaiting_answers", last_mail_id=mail_id)

    # 3) 需求方回信
    def on_answers(self, row: sqlite3.Row, msg: EmailMessage, requester: str) -> None:
        if requester != row["requester"]:
            return  # 只接受原需求方的回答
        answers, confirm = parse_answers(body_text(msg))
        mid, rid = row["message_id"], row["record_id"]
        if not answers and not confirm:
            self.mailer.send(requester, f"Re: {row['subject']}", "没有读到回答：请按“CLR-003: 回答”的格式逐行回复。", in_reply_to=msg["Message-ID"])
            return
        res = self.tf.call("answer_clarifications", record_id=rid, answers=answers, answered_by=requester, confirm_understanding=confirm)
        if res.get("rejected"):
            rej = "\n".join(f"- {r.get('id')}：{r.get('reason')}" for r in res["rejected"])
            self.mailer.send(requester, f"Re: {row['subject']}", f"以下回答没有通过核对，请修改后再回复：\n{rej}", in_reply_to=msg["Message-ID"])
        if res["gate"].get("ready_to_freeze"):
            self.freeze_and_continue(mid, requester, rid)
        else:
            self.ask_clarifications(mid, requester, row["subject"], rid)

    def freeze_and_continue(self, mid: str, requester: str, rid: str) -> None:
        # 定稿以需求方名义记录（记录里标“经 MCP 提交”）；只在需求方本人回信确认后调用
        self.tf.call("freeze_requirements", record_id=rid, confirmer=requester, note="邮件确认")
        st = self.tf.call("run_stage", record_id=rid, stage="design", deadline_minutes=DEADLINE_MINUTES)
        self.store.save(mid, job_id=st["job_id"], state="running")

    # 4) 交付
    def deliver(self, mid: str, to: str, subject: str, rid: str, note: str = "") -> None:
        out = self.tf.call("export_outputs", record_id=rid, formats=["xlsx", "document", "map"], inline=True)
        d, review = out["design"], out["review"]
        files = [f for f in out["files"] if f.get("content_base64")]
        links = [f"- {f['filename']}：{f['url']}" for f in out["files"] if not f.get("content_base64")]
        tc = review.get("testcases") or {}
        degraded = d.get("degraded") or {}
        text = "\n".join([
            *([note, ""] if note else []),
            f"测试设计已完成：{d['title']}",
            f"需求 {d['counts']['requirements']} 条，测试点 {d['counts']['test_points']} 个，用例 {d['counts']['testcases']} 条。",
            f"需求状态：{review['requirements']['label']}",
            f"需人工重点复核的用例：{tc.get('needs_review', 0)} 条（Excel“测试用例”页的待确认列写明了原因）。",
            *(["注意：生成过程中大模型不稳定，部分内容按规则兜底生成，这些用例已标为需人工重点复核。"] if degraded.get("any") else []),
            *([f"注意：{n}" for n in out.get("notes") or []]),
            *(["以下文件较大，请从链接下载：", *links] if links else []),
            "", "如需修改，直接回复本邮件写评审意见（每行一条，可用 [TC-003] 指定用例）。",
        ])
        self.mailer.send(to, f"Re: {subject}（测试设计产出物）", text, in_reply_to=mid, files=files)
        self.store.save(mid, state="done")


def poll_inbox(bridge: Bridge) -> None:
    imap = imaplib.IMAP4_SSL(os.environ["IMAP_HOST"])
    imap.login(os.environ["IMAP_USER"], os.environ["IMAP_PASSWORD"])
    imap.select("INBOX")
    _, data = imap.search(None, "UNSEEN")
    for num in data[0].split():
        _, raw = imap.fetch(num, "(RFC822)")
        msg = email.message_from_bytes(raw[0][1], policy=email.policy.default)
        try:
            bridge.on_mail(msg)
        except Exception as exc:  # noqa: BLE001 - 一封信出错不影响其他信
            print("处理邮件失败：", msg.get("Message-ID"), exc)
    imap.logout()


def main() -> None:
    tf = TestFlowClient(os.environ.get("TESTFLOW_MCP_URL", "http://127.0.0.1:8010/mcp"), os.getenv("TESTFLOW_MCP_TOKEN", ""))
    print("TestFlow:", tf.call("testflow_status")["llm"])
    bridge = Bridge(tf, Store(os.getenv("BRIDGE_DB", "email_bridge.sqlite")), Mailer(),
                    [d.strip().lower() for d in os.getenv("ALLOWED_SENDER_DOMAINS", "").split(",") if d.strip()],
                    os.getenv("MODE", "quick"), os.getenv("TESTFLOW_PROJECT_ID", ""), os.getenv("OPERATOR_EMAIL", ""))
    while True:
        poll_inbox(bridge)
        bridge.retry_held()
        for row in bridge.store.pending():
            try:
                bridge.on_job_done(row)
            except (ToolFailed, urllib.error.URLError) as exc:
                print("查询任务失败：", row["job_id"], exc)
        time.sleep(30)


if __name__ == "__main__":
    main()
