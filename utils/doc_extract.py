"""从需求附件里取文本：Word（.docx）、PDF、纯文本。不引入新依赖：docx 直接读 zip 里的 XML，PDF 用已有的 pypdf。

外部渠道（邮件 agent 等）发来的需求大多是 Word / PDF 附件。这里只负责“把文件变成文本 + 表格”，
拆成逐条需求由 utils.req_import.parse_requirement_document 负责。旧版 .doc 是二进制格式，读不了，提示另存为 .docx。
"""
import io
import re
import zipfile
from typing import Any, Dict, List
from xml.etree import ElementTree as ET

from utils.intake import IntakeError

MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
MAX_DOCX_XML_BYTES = 50 * 1024 * 1024  # 解压后的 document.xml 上限，防 zip 炸弹

TEXT_EXTS = (".txt", ".md", ".markdown", ".log", ".yaml", ".yml", ".json", ".xml", ".html", ".htm")
SHEET_EXTS = (".xlsx", ".xlsm", ".csv", ".tsv")
DOC_EXTS = (".docx", ".pdf") + TEXT_EXTS
SUPPORTED_EXTS = SHEET_EXTS + DOC_EXTS

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def ext_of(filename: str) -> str:
    m = re.search(r"\.[A-Za-z0-9]+$", str(filename or "").strip())
    return m.group(0).lower() if m else ""


def _decode_text(content: bytes) -> str:
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return content.decode(enc)
        except UnicodeDecodeError:
            continue
    return content.decode("utf-8", errors="ignore")


def _strip_html(text: str) -> str:
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", text)
    text = re.sub(r"(?i)<br\s*/?>|</(p|div|li|tr|h\d)>", "\n", text)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"[ \t]+", " ", text).replace("&nbsp;", " ").replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def _para_text(p: ET.Element) -> str:
    out: List[str] = []
    for node in p.iter():
        tag = node.tag
        if tag == _W + "t" and node.text:
            out.append(node.text)
        elif tag == _W + "tab":
            out.append("\t")
        elif tag in (_W + "br", _W + "cr"):
            out.append("\n")
    return "".join(out).strip()


def _cell_text(tc: ET.Element) -> str:
    return "\n".join(t for t in (_para_text(p) for p in tc.iter(_W + "p")) if t)


def _table_rows(tbl: ET.Element) -> List[List[str]]:
    rows: List[List[str]] = []
    for tr in tbl.findall(_W + "tr"):
        cells: List[str] = []
        for tc in tr.findall(_W + "tc"):
            text = _cell_text(tc)
            span = tc.find(f"{_W}tcPr/{_W}gridSpan")
            n = int(span.get(_W + "val", "1")) if span is not None and str(span.get(_W + "val", "1")).isdigit() else 1
            vmerge = tc.find(f"{_W}tcPr/{_W}vMerge")
            # 纵向合并单元格的续行在 XML 里是空的：沿用上一行同一列的值，和表格里看到的一致
            if vmerge is not None and vmerge.get(_W + "val") != "restart" and not text and rows:
                col = len(cells)
                text = rows[-1][col] if col < len(rows[-1]) else ""
            cells.extend([text] + [""] * (n - 1))
        if any(cells):
            rows.append(cells)
    return rows


def extract_docx(content: bytes) -> Dict[str, Any]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(content))
        info = zf.getinfo("word/document.xml")
    except (zipfile.BadZipFile, KeyError) as exc:
        raise IntakeError("BAD_FILE", "不是有效的 .docx 文件（旧版 .doc 请另存为 .docx）") from exc
    if info.file_size > MAX_DOCX_XML_BYTES:
        raise IntakeError("FILE_TOO_LARGE", "docx 内容过大")
    root = ET.fromstring(zf.read(info))
    body = root.find(_W + "body")
    blocks: List[str] = []
    tables: List[List[List[str]]] = []
    for child in list(body) if body is not None else []:
        if child.tag == _W + "p":
            t = _para_text(child)
            if t:
                blocks.append(t)
        elif child.tag == _W + "tbl":
            rows = _table_rows(child)
            if rows:
                tables.append(rows)
                blocks.append("\n".join(" | ".join(c.replace("\n", " ") for c in r) for r in rows))
    return {"text": "\n".join(blocks), "tables": tables}


def extract_pdf(content: bytes) -> Dict[str, Any]:
    try:
        from pypdf import PdfReader  # type: ignore
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"PDF 解析依赖缺失（pypdf）：{exc}") from exc
    try:
        reader = PdfReader(io.BytesIO(content))
        pages = [(p.extract_text() or "") for p in reader.pages]
    except Exception as exc:  # noqa: BLE001
        raise IntakeError("BAD_FILE", f"PDF 读取失败：{exc}") from exc
    text = "\n".join(pages).strip()
    if not text:
        raise IntakeError("SCANNED_PDF", "PDF 里没有可提取的文字（可能是扫描件），请提供 Word 或文字版 PDF")
    return {"text": text, "tables": [], "pages": len(pages)}


def extract_document(filename: str, content: bytes) -> Dict[str, Any]:
    """返回 {"text": 全文, "tables": [[行[单元格]]], "kind": docx|pdf|text}。表格同时以“a | b”的行形式出现在 text 里。"""
    if len(content) > MAX_ATTACHMENT_BYTES:
        raise IntakeError("FILE_TOO_LARGE", f"附件 {filename} 超过 {MAX_ATTACHMENT_BYTES // 1024 // 1024} MB", filename)
    ext = ext_of(filename)
    if ext == ".docx":
        out = extract_docx(content)
        out["kind"] = "docx"
    elif ext == ".pdf":
        out = extract_pdf(content)
        out["kind"] = "pdf"
    elif ext in TEXT_EXTS:
        text = _decode_text(content)
        out = {"text": _strip_html(text) if ext in (".html", ".htm") else text, "tables": [], "kind": "text"}
    elif ext == ".doc":
        raise IntakeError("LEGACY_DOC", f"{filename}：旧版 .doc 格式读不了，请另存为 .docx", filename)
    else:
        raise IntakeError("UNSUPPORTED_TYPE", f"{filename}：不支持的附件类型 {ext or '（无扩展名）'}，支持 {' / '.join(SUPPORTED_EXTS)}", filename)
    out["text"] = re.sub(r"\n{3,}", "\n\n", out["text"].replace("\r\n", "\n")).strip()
    return out
