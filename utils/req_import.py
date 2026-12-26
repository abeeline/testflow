"""批量导入需求清单（xlsx / csv）：表格一行就是一条需求。

研发的需求清单通常是两级的：上级需求（SR / Feature / 模块）下面挂若干条下级需求（AR / 子需求），
上级列往往是合并单元格。这里把每一行转成一条需求文本，并带出：
- req_id：用表格里的需求编号（如 AR-99165），后面的追溯矩阵直接用它，不再是 REQ-001 这种流水号；
- group：[上级, 本条]，用例导出时按它分成“一级模块 / 二级模块”。

列靠表头识别，识别不了的列原样拼进需求文本，不丢信息。
"""
import csv
import hashlib
import io
import re
from typing import Any, Dict, List, Optional

from utils.intake import IntakeError

_ID_HEADERS = {"ar", "arid", "ar编号", "需求id", "需求编号", "reqid", "requirementid", "id", "编号", "子需求", "子需求id", "子需求编号"}
_PARENT_KEYS = ("sr", "上级", "父", "parent", "epic", "feature", "特性", "一级")
_NAME_KEYS = ("描述", "名称", "标题", "desc", "name", "title")
_DESC_KEYS = ("描述", "需求", "内容", "desc", "requirement", "text")
_DETAIL_KEYS = ("细化", "拆解", "分解", "说明", "备注", "detail", "note", "comment")
MAX_REQUIREMENTS = 500


def _norm(header: Any) -> str:
    return re.sub(r"[\s_\-/（）()：:]+", "", str(header or "")).lower()


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value).strip()


def _one_line(text: str, limit: int = 0) -> str:
    text = re.sub(r"(?<=[^\x00-\x7f])\s*\n\s*|\s*\n\s*(?=[^\x00-\x7f])", "", str(text or "").strip())  # 中文单元格内换行不留空格
    text = " ".join(text.split())
    return text[:limit] if limit else text


def _short_title(text: str, limit: int = 40) -> str:
    first = re.split(r"[\n。；;]", str(text or "").strip(), maxsplit=1)[0]
    return _one_line(first, limit)


def _read_rows(filename: str, content: bytes) -> List[List[str]]:
    name = (filename or "").lower()
    if name.endswith((".csv", ".tsv", ".txt")):
        text = None
        for enc in ("utf-8-sig", "gb18030"):
            try:
                text = content.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            raise IntakeError("BAD_FILE", "无法识别文件编码，请另存为 UTF-8 的 CSV")
        delimiter = "\t" if name.endswith(".tsv") or text.count("\t") > text.count(",") else ","
        return [[_cell(c) for c in row] for row in csv.reader(io.StringIO(text), delimiter=delimiter)]
    try:
        import openpyxl
        ws = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True).active
        return [[_cell(c) for c in row] for row in ws.iter_rows(values_only=True)]
    except Exception as exc:
        raise IntakeError("BAD_FILE", f"表格读取失败（支持 .xlsx / .csv）: {exc}") from exc


def _is_parent(header: str) -> bool:
    n = _norm(header)
    if n in _ID_HEADERS:
        return False
    return any(n.startswith(k) or (k not in ("sr",) and k in n) for k in _PARENT_KEYS)


def _detect_columns(headers: List[str]) -> Dict[str, Optional[int]]:
    cols: Dict[str, Optional[int]] = {"id": None, "parent_id": None, "parent_name": None, "desc": None, "detail": None}
    for i, h in enumerate(headers):
        n = _norm(h)
        if not n:
            continue
        if cols["id"] is None and n in _ID_HEADERS:
            cols["id"] = i
        elif _is_parent(h):
            key = "parent_name" if any(k in n for k in _NAME_KEYS) else "parent_id"
            if cols[key] is None:
                cols[key] = i
        elif cols["detail"] is None and any(k in n for k in _DETAIL_KEYS):
            cols["detail"] = i
        elif cols["desc"] is None and any(k in n for k in _DESC_KEYS):
            cols["desc"] = i
    return cols


def parse_requirement_sheet(filename: str, content: bytes) -> Dict[str, Any]:
    """返回 {"requirements": [文本], "meta": [{"req_id", "group"}], "groups": [...], "warnings": [...], "columns": {...}}。"""
    return parse_requirement_rows(_read_rows(filename, content), filename, hashlib.sha256(content).hexdigest())


def parse_requirement_rows(table: List[List[str]], filename: str, digest: str, require_id: bool = False) -> Dict[str, Any]:
    """按表格行解析需求（第一行是表头）。表格可以来自 xlsx / csv，也可以是 Word 里的需求表。
    require_id=True 时要求识别出需求编号列（用于从 Word 的若干表格里挑需求表，避免把修订记录表当成需求）。"""
    numbered = [(n, [_cell(c) for c in r]) for n, r in enumerate(table, start=1) if any(r)]  # 保留原表行号，空行不影响
    rows = [r for _, r in numbered]
    if len(rows) < 2:
        raise IntakeError("SHEET_NO_HEADER", "表格里没有数据行（第一行应是表头）")
    headers = rows[0]
    cols = _detect_columns(headers)
    if cols["desc"] is None and cols["detail"] is None:
        raise IntakeError("SHEET_NO_DESC_COLUMN", "没有找到需求描述列：表头里需要有“描述 / 需求 / 内容”之类的列名，当前表头：" + "、".join(h for h in headers if h))
    if require_id and cols["id"] is None:
        raise IntakeError("SHEET_NO_DESC_COLUMN", "表格里没有需求编号列")
    width = len(headers)
    id_label = _one_line(headers[cols["id"]]) if cols["id"] is not None else ""
    parent_label = _one_line(headers[cols["parent_id"]]) if cols["parent_id"] is not None else ""
    used = {k: v for k, v in cols.items() if v is not None}
    extra_cols = [i for i in range(width) if i not in used.values() and headers[i]]

    requirements: List[str] = []
    meta: List[Dict[str, Any]] = []
    warnings: List[str] = []
    seen_ids: Dict[str, int] = {}
    parent_id = parent_name = ""
    for line_no, raw in numbered[1:]:
        row = list(raw) + [""] * (width - len(raw))

        def at(key: str) -> str:
            return row[cols[key]] if cols[key] is not None else ""

        # 上级列是合并单元格：只有第一行有值，往下沿用
        if at("parent_id") and at("parent_id") != parent_id:
            parent_id, parent_name = at("parent_id"), at("parent_name")
        elif at("parent_name"):
            parent_name = at("parent_name")
        desc, detail, rid = at("desc"), at("detail"), at("id")
        if not (desc or detail) or (cols["id"] is not None and not rid):
            continue
        if len(requirements) >= MAX_REQUIREMENTS:
            warnings.append(f"需求超过 {MAX_REQUIREMENTS} 条，后面的行没有导入")
            break

        prefix = id_label if re.fullmatch(r"[A-Za-z]{1,6}", id_label) else "REQ"
        if not rid:
            req_id = f"REQ-{len(requirements) + 1:03d}"
        elif re.fullmatch(r"[\d.]+", rid):
            req_id = f"{prefix.upper()}-{rid}"
        else:
            req_id = _one_line(rid)
        if req_id in seen_ids:
            parent_tag = re.sub(r"\W+", "", f"{parent_label}{parent_id}")
            candidate = f"{req_id}-{parent_tag}" if parent_tag and f"{req_id}-{parent_tag}" not in seen_ids else ""
            n = 2
            while not candidate or candidate in seen_ids:
                candidate, n = f"{req_id}-{n}", n + 1
            warnings.append(f"第 {line_no} 行的需求编号 {rid} 与第 {seen_ids[req_id]} 行重复，本次按 {candidate} 处理，请核对原表")
            req_id = candidate
        seen_ids[req_id] = line_no

        head = [f"{id_label or '需求'} {rid}".strip() if rid else req_id]
        if parent_id or parent_name:
            head.append(" ".join(x for x in (parent_label, parent_id, _one_line(parent_name)) if x))
        head += [f"{_one_line(headers[i])} {_one_line(row[i])}" for i in extra_cols if row[i] and len(row[i]) <= 40]
        body = []
        if desc:
            body.append(f"{_one_line(headers[cols['desc']])}：{desc}")
        if detail:
            body.append(f"{_one_line(headers[cols['detail']])}：\n{detail}")
        body += [f"{_one_line(headers[i])}：{row[i]}" for i in extra_cols if len(row[i]) > 40]
        requirements.append("【" + "｜".join(head) + "】\n" + "\n".join(body))

        level2 = " ".join(x for x in (f"{id_label} {rid}".strip() if rid else req_id, _short_title(desc or detail)) if x)
        level1 = " ".join(x for x in (parent_label, parent_id, _one_line(parent_name, 60)) if x)
        # 来源标识：原表的上级编号、需求编号、行号和文件摘要。重复编号改过名、或以后表格重排，都能追回原始行
        origin = {"id": _one_line(rid), "parent_id": _one_line(parent_id), "row": line_no, "file": filename, "sha256": digest}
        meta.append({"req_id": req_id, "group": [level1, level2] if level1 else [level2], "origin": origin})

    if not requirements:
        raise IntakeError("SHEET_EMPTY", "没有读到需求：需求编号列或描述列为空")
    groups: Dict[str, int] = {}
    for m in meta:
        if len(m["group"]) == 2:
            groups[m["group"][0]] = groups.get(m["group"][0], 0) + 1
    return {
        "requirements": requirements,
        "meta": meta,
        "groups": [{"name": k, "count": v} for k, v in groups.items()],
        "warnings": warnings,
        "columns": {k: _one_line(headers[v]) for k, v in used.items()},
    }


def link_original(parsed: Dict[str, Any], original: Dict[str, Any]) -> List[str]:
    """需求表被改过编号（如消除重复 AR）后，把改号前的编号补回 origin.original_id，返回改号说明。

    parsed / original 都是 parse_requirement_sheet 的结果。按“行号 + 上级编号”对齐，并要求正文一致（去掉编号和空白后比较），
    对不上的不猜。origin.id 仍是当前表里的编号，追溯时两个编号都在。"""
    def body(text: str) -> str:
        return re.sub(r"\s+", "", text.split("】", 1)[-1])

    old = {(m["origin"]["row"], m["origin"]["parent_id"]): (m["origin"], body(t))
           for m, t in zip(original["meta"], original["requirements"])}
    notes = []
    for m, t in zip(parsed["meta"], parsed["requirements"]):
        o = m["origin"]
        hit = old.get((o["row"], o["parent_id"]))
        if not hit or hit[1] != body(t):
            continue
        o["original_id"], o["original_sha256"] = hit[0]["id"], hit[0]["sha256"]
        if hit[0]["id"] != o["id"]:
            notes.append(f"第 {o['row']} 行（{o['parent_id']}）：{hit[0]['id']} → {o['id']}")
    return notes


# ---------- 粘贴的多条需求 ----------
# 需求入口只有一个文本框时，用户常把整张清单粘进来（每条以 AR-123 / REQ-001 这类编号开头）。
# 这种情况整段当成一条需求，后面每一步都会把几条需求混在一起。按编号能确定地拆开时就拆开；
# 只有 “1. 2. 3.” 这类序号时不自动拆（单条需求里的步骤也常这么写），由调用方确认后传 mode="numbered"。

_ID_LINE = re.compile(r"^\s*(?:[-*•·]\s*)?[【\[]?(?P<id>[A-Za-z]{1,8}[-_]\d+(?:[-_.]\d+)*)[】\]]?\s*(?:[:：、.．)）\-—]|\s)\s*(?P<rest>.*)$")
_NUM_LINE = re.compile(r"^\s*(?:(?P<n1>\d{1,3})\s*[.、．)）]|[（(](?P<n2>\d{1,3})[)）])\s*(?P<rest>\S.*)$")
_PREAMBLE_MAX = 40
# 行首这些“字母-数字”不是需求编号：版本（Rel-17）、规范（TS-38）、频段（n-78 / B-3）等
_NOT_REQ_PREFIX = {"rel", "r", "ts", "tr", "n", "b", "band", "cat", "v", "step", "st"}


def _looks_like_req_id(token: str) -> bool:
    prefix = re.split(r"[-_]", token, maxsplit=1)[0].lower()
    return prefix not in _NOT_REQ_PREFIX


def split_requirement_text(text: str, mode: str = "auto") -> Dict[str, Any]:
    """把一段文本拆成多条需求。返回与 parse_requirement_sheet 相同的形状，外加 split_by：

    - mode="auto"：只按行首需求编号拆（AR-99165：… / REQ-001 … / 【SR-12】…），至少两条才拆；
    - mode="numbered"：按行首序号拆（1. / 1、 / (1)），用于调用方已确认“这是多条需求”；
    - mode="none"：不拆。
    拆不开时 requirements 只有一条（原文），split_by="none"。
    """
    raw = str(text or "").strip()
    single = {"requirements": [raw] if raw else [], "meta": [], "groups": [], "warnings": [], "split_by": "none"}
    if not raw or mode == "none":
        return single
    lines = raw.splitlines()
    pattern = _NUM_LINE if mode == "numbered" else _ID_LINE
    starts = [i for i, ln in enumerate(lines) if pattern.match(ln) and (mode == "numbered" or _looks_like_req_id(pattern.match(ln).group("id")))]
    if len(starts) < 2:
        if mode == "auto":
            numbered = [i for i, ln in enumerate(lines) if _NUM_LINE.match(ln)]
            if len(numbered) >= 2:
                single["warnings"].append(f"文本里有 {len(numbered)} 行以序号开头，如果这是 {len(numbered)} 条独立需求，请按序号拆分（mode=numbered）或导入需求清单")
        return single
    preamble = "\n".join(lines[:starts[0]]).strip()
    warnings: List[str] = []
    if preamble and len(preamble) > _PREAMBLE_MAX:
        warnings.append("第一条需求前面有一段说明，已作为背景附在每条需求后面")
    requirements, meta, seen = [], [], {}
    for k, start in enumerate(starts):
        end = starts[k + 1] if k + 1 < len(starts) else len(lines)
        block = "\n".join(lines[start:end]).strip()
        m = pattern.match(lines[start])
        if mode == "numbered":
            req_id = f"REQ-{len(requirements) + 1:03d}"
            title_src = m.group("rest")
        else:
            req_id = m.group("id").upper().replace("_", "-")
            title_src = m.group("rest") or (lines[start + 1] if start + 1 < end else "")
        if req_id in seen:
            n = 2
            while f"{req_id}-{n}" in seen:
                n += 1
            warnings.append(f"需求编号 {req_id} 重复，第二条按 {req_id}-{n} 处理")
            req_id = f"{req_id}-{n}"
        seen[req_id] = True
        if preamble and len(preamble) > _PREAMBLE_MAX:
            block += f"\n（背景）{preamble}"
        requirements.append(block)
        meta.append({"req_id": req_id, "group": [" ".join(x for x in (req_id, _short_title(title_src)) if x)]})
        if len(requirements) >= MAX_REQUIREMENTS:
            warnings.append(f"需求超过 {MAX_REQUIREMENTS} 条，后面的没有拆入")
            break
    return {"requirements": requirements, "meta": meta, "groups": [], "warnings": warnings,
            "split_by": "numbered" if mode == "numbered" else "req_id"}


# ---------- 需求附件（邮件 agent 等外部渠道） ----------
# 需求清单表格按行导入；Word 里有带“编号 + 描述”表头的需求表时按表导入，表外的文字作为背景资料；
# 其余文档（PDF、没有需求表的 Word、纯文本）按行首需求编号拆分，拆不开就整篇作为一条需求。

MAX_SINGLE_REQUIREMENT_CHARS = 30000


def parse_requirement_document(filename: str, content: bytes, mode: str = "auto") -> Dict[str, Any]:
    """返回与 parse_requirement_sheet 相同的形状，外加 split_by、source（文件名 / 类型 / 字数）和 context（表外的说明文字，可作参考资料）。"""
    from utils import doc_extract

    ext = doc_extract.ext_of(filename)
    digest = hashlib.sha256(content).hexdigest()
    if len(content) > doc_extract.MAX_ATTACHMENT_BYTES:
        raise IntakeError("FILE_TOO_LARGE", f"附件 {filename} 超过 {doc_extract.MAX_ATTACHMENT_BYTES // 1024 // 1024} MB", filename)
    if ext in doc_extract.SHEET_EXTS:
        out = parse_requirement_sheet(filename, content)
        out.update(split_by="sheet", source={"file": filename, "kind": "sheet", "sha256": digest}, context="")
        return out
    doc = doc_extract.extract_document(filename, content)
    source = {"file": filename, "kind": doc["kind"], "sha256": digest, "chars": len(doc["text"])}
    best = None
    for idx, table in enumerate(doc.get("tables") or []):
        try:
            parsed = parse_requirement_rows(table, filename, digest, require_id=True)
        except ValueError:
            continue
        if best is None or len(parsed["requirements"]) > len(best[1]["requirements"]):
            best = (idx, parsed)
    if best is not None:
        idx, parsed = best
        table_lines = {" | ".join(c.replace("\n", " ") for c in r) for r in doc["tables"][idx]}
        context = "\n".join(ln for ln in doc["text"].splitlines() if ln not in table_lines).strip()
        parsed.update(split_by="docx_table", source={**source, "table_index": idx}, context=context)
        return parsed
    parsed = split_requirement_text(doc["text"], mode)
    if not parsed["requirements"]:
        raise IntakeError("DOC_EMPTY", f"{filename} 里没有读到文字", filename)
    if parsed["split_by"] == "none" and len(parsed["requirements"][0]) > MAX_SINGLE_REQUIREMENT_CHARS:
        raise IntakeError("DOC_TOO_LONG_UNSPLIT", f"{filename} 有 {len(parsed['requirements'][0])} 字，又没有可拆分的需求编号，整篇作为一条需求太长。"
                         "请改用需求清单（xlsx / csv），或在文档里给每条需求加行首编号（如 AR-001：…）", filename)
    parsed.update(source=source, context="")
    return parsed
