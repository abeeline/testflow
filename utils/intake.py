"""需求入口预检：外部渠道（邮件 agent 等）提交前先检查材料，不合格的直接退回需求方修改。

规则只在这里定义，邮件 agent 不写死规则：调用 MCP 工具 check_submission 拿到问题清单和可以直接贴进回信的文字，
get_submission_guide 拿到给需求方看的《需求提交规范》和 Excel 模板。

级别：
- reject：材料不能处理，或质量太差、做出来没有意义 → 退回需求方修改后重发；
- warn：能处理，但效果会打折 → 照常提交，把提示写进回执；
- service：TestFlow 自身的问题（如大模型未配置）→ 不是需求方的错，邮件 agent 应暂缓处理并通知管理员。
"""
import io
import re
from typing import Any, Dict, List


class IntakeError(ValueError):
    """带错误码的入口错误。仍是 ValueError，老的调用方照常按 ValueError 处理。"""

    def __init__(self, code: str, message: str, file: str = ""):
        super().__init__(message)
        self.code, self.file = code, file


# code: (级别, 给需求方的修改建议)
RULES: Dict[str, tuple] = {
    "NO_REQUIREMENTS": ("reject", "请把需求文档作为附件发送（推荐 Excel 需求清单模板），或在正文里逐条写需求，每条以 AR-001： 这样的编号开头。"),
    "UNSUPPORTED_TYPE": ("reject", "请使用 .xlsx / .csv / .docx / .pdf / .txt / .md 格式。"),
    "LEGACY_DOC": ("reject", "旧版 Word（.doc）读不了，请在 Word 里“另存为 .docx”后重发。"),
    "BAD_FILE": ("reject", "文件打不开或已损坏，请确认文件能正常打开后重发。"),
    "SCANNED_PDF": ("reject", "PDF 是扫描图片，读不出文字。请发 Word 原文或文字版 PDF。"),
    "FILE_TOO_LARGE": ("reject", "单个附件不能超过 20 MB，请删去与需求无关的内容（如大图），或拆成几封邮件。"),
    "TOTAL_TOO_LARGE": ("reject", "附件合计不能超过 50 MB，请只发需求相关的文档。"),
    "TOO_MANY_ATTACHMENTS": ("reject", "一封邮件最多 20 个附件，请合并或分批发送。"),
    "TOO_MANY_REQUIREMENTS": ("reject", "一次最多 500 条需求，请按模块分批发送。"),
    "SHEET_NO_HEADER": ("reject", "表格第一行应是表头，下面是数据行。请参考需求清单模板。"),
    "SHEET_NO_DESC_COLUMN": ("reject", "表格里没有找到需求描述列：表头需要有“需求描述”（或“描述 / 需求 / 内容”）列。请参考需求清单模板。"),
    "SHEET_EMPTY": ("reject", "表格里没有读到需求：需求编号列或描述列是空的。"),
    "DOC_EMPTY": ("reject", "文档里没有读到文字，请确认附件内容。"),
    "DOC_TOO_LONG_UNSPLIT": ("reject", "文档很长又没有需求编号，无法拆成逐条需求。请改用 Excel 需求清单，或在文档里给每条需求加行首编号（如 AR-001：…）。"),
    "REQ_TOO_SHORT": ("reject", "需求描述太简略，无法据此做测试设计。请写清楚：在什么条件下、做什么操作、期望什么结果（最好带具体参数，如定时器取值、频段、协议版本）。"),
    "REQ_NO_EXPECTATION": ("warn", "需求里没有看到可验证的期望结果（如“应…”“不得…”“在 10s 内完成…”），测试判据会靠推断，建议补充。"),
    "NO_REQ_IDS": ("warn", "文档没有需求编号，整篇当作一条需求处理。多条需求时请给每条加行首编号（如 AR-001：…），追溯会更清楚。"),
    "NUMBERED_NOT_SPLIT": ("warn", "文档里有 1. 2. 3. 序号，但没有按序号拆成多条需求（单条需求里的步骤也常这么写）。如果它们是独立需求，请改用 AR-001： 这样的编号。"),
    "ROLE_GUESSED": ("warn", "有多份文档，系统把第一份当需求、其余当参考资料。如果不对，请在邮件里说明哪份是需求。"),
    "DUPLICATE_IDS": ("warn", "需求编号有重复，已自动改名，请核对原文。"),
    "REFERENCE_TRUNCATED": ("warn", "参考资料太长，只用了前一部分。请只附与本次需求相关的章节。"),
    "SHEET_ROW_WARNING": ("warn", "需求清单里有需要核对的行。"),
    "ATTACHMENT_IGNORED": ("warn", "有附件没有用上。"),
    "LLM_NOT_CONFIGURED": ("service", "TestFlow 的大模型未配置，只能产出规则骨架。请管理员在“系统设置 → 大模型”中配置后再处理。"),
    "LLM_UNSTABLE": ("service", "TestFlow 连接大模型连续失败（熔断中），现在提交会更慢，部分内容可能按规则降级。可以稍后再提交。"),
}

MIN_REQUIREMENT_CHARS = 10
_EXPECT_WORDS = re.compile(r"应|须|需要|不得|不能|不应|禁止|成功|失败|完成|支持|上报|发起|触发|接收|发送|拒绝|切换|建立|释放|恢复|"
                           r"保持|小于|大于|不超过|以内|内完成|正确|期望|预期|shall|should|must|expect|support", re.I)
_ID_PREFIX = re.compile(r"^\s*(?:【[^】]*】|[\[(（]?[A-Za-z]{1,8}[-_]\d+(?:[-_.]\d+)*[\])）]?)\s*[:：、.．)\-—]?\s*")


def issue(code: str, message: str = "", **extra: Any) -> Dict[str, Any]:
    level, fix = RULES.get(code, ("warn", ""))
    out = {"code": code, "level": level, "audience": "operator" if level == "service" else "requester",
           "message": message or fix, "fix": fix}
    out.update({k: v for k, v in extra.items() if v not in (None, "", [])})
    return out


def from_exception(exc: Exception, file: str = "") -> Dict[str, Any]:
    code = getattr(exc, "code", "") or "BAD_FILE"
    return issue(code, str(exc), file=getattr(exc, "file", "") or file)


def _body(text: str) -> str:
    first, _, rest = str(text or "").partition("\n")
    first = _ID_PREFIX.sub("", first, count=1)
    return re.sub(r"\s+", "", first + rest)


def requirement_quality(requirements: List[str], meta: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """不调大模型的基本质量检查：太短直接退回，看不到期望结果的提醒。内容是否完整、参数是否齐全交给后面的澄清环节。"""
    out: List[Dict[str, Any]] = []
    short, vague = [], []
    for i, text in enumerate(requirements):
        rid = (meta[i].get("req_id") if i < len(meta) else "") or f"第 {i + 1} 条"
        body = _body(text.split("】", 1)[-1] if text.startswith("【") else text)
        if len(body) < MIN_REQUIREMENT_CHARS:
            short.append(f"{rid}（{body[:20] or '空'}）")
        elif not _EXPECT_WORDS.search(text):
            vague.append(rid)
    if short:
        out.append(issue("REQ_TOO_SHORT", f"以下需求描述太简略：{'、'.join(short[:10])}" + (f" 等 {len(short)} 条" if len(short) > 10 else "")
                         + "。" + RULES["REQ_TOO_SHORT"][1], req_ids=short[:50]))
    if vague:
        out.append(issue("REQ_NO_EXPECTATION", f"以下需求没有看到可验证的期望结果：{'、'.join(vague[:10])}"
                         + (f" 等 {len(vague)} 条" if len(vague) > 10 else "") + "。" + RULES["REQ_NO_EXPECTATION"][1], req_ids=vague[:50]))
    return out


def decision(issues: List[Dict[str, Any]]) -> str:
    levels = {i["level"] for i in issues}
    return "reject" if "reject" in levels else "hold" if "service" in levels else "accept"


def reply_text(issues: List[Dict[str, Any]], count: int = 0) -> str:
    """给需求方的回信正文（只含需求方能处理的问题）。"""
    rejects = [i for i in issues if i["level"] == "reject"]
    warns = [i for i in issues if i["level"] == "warn"]
    lines: List[str] = []
    if rejects:
        lines.append("你提交的测试需求材料还不能处理，请按下面的说明修改后重新发送：")
        for n, i in enumerate(rejects, 1):
            where = f"【{i['file']}】" if i.get("file") else ""
            fix = "" if i["fix"] and i["fix"] in i["message"] else f"\n   修改建议：{i['fix']}"
            lines.append(f"{n}. {where}{i['message']}{fix}")
    elif count:
        lines.append(f"已收到 {count} 条需求，开始生成测试设计。")
    if warns:
        lines.append("")
        lines.append("另外有几点提示（不影响处理，但修改后效果更好）：")
        for i in warns:
            where = f"【{i['file']}】" if i.get("file") else ""
            lines.append(f"- {where}{i['message']}")
    if rejects:
        lines += ["", "需求提交规范和 Excel 需求清单模板见附件。"]
    return "\n".join(x for x in lines).strip()


GUIDE = """# 测试需求提交规范

把测试需求发到测试设计邮箱，系统会自动生成测试设计（测试点、测试用例、可执行用例），完成后把产出物回信给你。
材料不符合下面的要求时会被退回，请按退信里的说明修改后重发。

## 1. 怎么发

- **推荐**：用附件《需求清单模板.xlsx》，一行一条需求。
- 也可以发 Word（.docx）或文字版 PDF：每条需求另起一行，以编号开头，如 `AR-001：……`；或者在 Word 里放一张带“需求编号”“需求描述”表头的表格。
- 需求很少时可以直接写在邮件正文里，同样每条以编号开头。
- 参考资料（规范条款、运营商口径、设计说明）可以一起作为附件发送，系统会当作背景资料使用。多份文档时请在正文里说明哪份是需求。

## 2. 每条需求写清楚

| 要素 | 例子 |
| --- | --- |
| 编号 | AR-001（同一封邮件内不要重复） |
| 前提 / 场景 | UE 在 NR SA 小区 n78，已开机 |
| 操作 / 触发 | 注册被网络拒绝，cause #22 |
| 期望结果（可验证） | T3346 运行期间不得再次发起注册；T3346=12min |
| 关键参数 | 定时器取值、频段、协议版本（如 Rel-17）、门限 |

一句话太短（少于 10 个字）、只写了功能名（如“开机注册”）的需求会被退回。

## 3. 文件要求

- 格式：.xlsx / .csv / .docx / .pdf / .txt / .md。旧版 .doc 请另存为 .docx；扫描件 PDF 读不出文字。
- 大小：单个附件不超过 20 MB，合计不超过 50 MB，最多 20 个附件，一次最多 500 条需求。

## 4. 之后会发生什么

1. 收到后会回执：拆出了多少条需求、每个附件当作需求还是参考资料。
2. 需求有不明确的地方时，会回信提问（问题编号如 CLR-003）。请直接回复邮件，每行一条：
   `CLR-003: 你的回答`，或写“采纳”（用系统建议值）、“豁免”（不考虑）。
   确认系统对需求的理解无误时，回复一行 `确认理解: 全部`。
3. 完成后回信附上：测试用例 Excel、测试设计文档、测试架构图。标为“需人工重点复核”的用例请优先检查。
"""

TEMPLATE_HEADERS = ["上级需求编号", "上级需求名称", "需求编号", "需求描述", "细化说明", "备注"]
TEMPLATE_ROWS = [
    ["SR-1", "NTN 接入", "AR-001", "UE 在 NTN 小区注册被拒 cause #22 时，T3346 运行期间不得再次发起注册",
     "T3346=12min；适用 Rel-17", ""],
    ["SR-1", "NTN 接入", "AR-002", "注册成功后 10s 内完成 PDU 会话建立", "DNN=internet", ""],
]


def template_xlsx() -> bytes:
    """需求清单模板：表头能被需求清单导入直接识别。"""
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "需求清单"
    ws.append(TEMPLATE_HEADERS)
    for row in TEMPLATE_ROWS:
        ws.append(row)
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="2F5597")
    for col, width in zip("ABCDEF", (14, 16, 12, 60, 36, 16)):
        ws.column_dimensions[col].width = width
    for row in ws.iter_rows(min_row=2):
        for cell in row:
            cell.alignment = Alignment(wrap_text=True, vertical="top")
    ws.freeze_panes = "A2"
    note = wb.create_sheet("填写说明")
    for line in ["一行一条需求；示例两行可以删除。", "需求编号不要重复；上级需求列可以合并单元格。",
                 "需求描述写清：前提 / 操作 / 期望结果 / 关键参数。", "其他列会原样带入需求文本。"]:
        note.append([line])
    note.column_dimensions["A"].width = 60
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def guide_payload(include_template: bool = True) -> Dict[str, Any]:
    import base64

    out: Dict[str, Any] = {"markdown": GUIDE, "rules": [{"code": k, "level": v[0], "fix": v[1]} for k, v in RULES.items()],
                           "limits": {"min_requirement_chars": MIN_REQUIREMENT_CHARS}}
    if include_template:
        data = template_xlsx()
        out["template"] = {"filename": "需求清单模板.xlsx", "bytes": len(data),
                           "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                           "content_base64": base64.b64encode(data).decode("ascii")}
    return out

