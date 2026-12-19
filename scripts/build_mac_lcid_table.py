"""从 3GPP 规范库（MCP get_clause）取 TS 38.321 §6.2.1 的 LCID / eLCID 表，生成 core/asn1/mac_lcid_table.json。

用法：python scripts/build_mac_lcid_table.py <mcp_url> [Authorization]
表里每个 MAC CE 记 {sch, table, lcid, elcid, codepoint}：单字节 eLCID 的 MAC CE 子头写 LCID=34、eLCID=codepoint；
双字节 eLCID 写 LCID=33。
"""
import json
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from utils.mcp_kb import call_tool, normalize_auth  # noqa: E402

OUT = os.path.join(os.path.dirname(__file__), "..", "core", "asn1", "mac_lcid_table.json")
TABLES = {
    "6.2.1-1": ("DL-SCH", "lcid"), "6.2.1-1a": ("DL-SCH", "elcid2"), "6.2.1-1b": ("DL-SCH", "elcid1"),
    "6.2.1-2": ("UL-SCH", "lcid"), "6.2.1-2a": ("UL-SCH", "elcid2"), "6.2.1-2b": ("UL-SCH", "elcid1"),
}
_SKIP = re.compile(r"^(Reserved|Identity of the logical channel|Extended logical channel ID|Padding$)", re.I)


def parse(content: str):
    entries = []
    parts = re.split(r"Table (6\.2\.1-\w+):[^\n]*\n", content)
    for i in range(1, len(parts) - 1, 2):
        name, body = parts[i], parts[i + 1]
        if name not in TABLES:
            continue
        sch, kind = TABLES[name]
        for line in body.splitlines():
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cells) < 2 or not re.match(r"^\d", cells[0]):
                if line.startswith("Table") or (entries and not line.strip().startswith("|") and line.strip()):
                    pass
                continue
            desc = cells[-1]
            if not desc or _SKIP.match(desc) or "–" in cells[0] or "-" in cells[0]:
                continue
            code = int(re.match(r"\d+", cells[0]).group(0))
            e = {"name": desc, "sch": sch, "table": f"TS 38.321 Table {name}", "codepoint": code}
            if kind == "lcid":
                e["lcid"] = code
            elif kind == "elcid1":
                e.update(lcid=34, elcid=code)
            else:
                e.update(lcid=33, elcid=code)
            entries.append(e)
    return entries


def main():
    url = sys.argv[1]
    auth = normalize_auth(sys.argv[2]) if len(sys.argv) > 2 else None
    res = call_tool(url, "get_clause", {"spec_id": "38.321", "clause": "6.2.1", "max_chars": 60000}, auth=auth)
    entries = parse(res["content"])
    data = {"source": f"TS 38.321 {res.get('version', '')} §6.2.1", "entries": entries}
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    print(f"{len(entries)} entries → {OUT}")


if __name__ == "__main__":
    main()
