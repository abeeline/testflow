"""知识库检索（MCP 方式）。

每个知识库只需要一个 MCP 地址，例如 http://aifoundry.example.com:8099/mcp/server/<id>/mcp。
“系统设置 → 知识库”里填公共知识库的 MCP 地址，保存在 config/kb-settings.json；
每个项目可以另填自己知识库的 MCP 地址（存在项目里）。检索时同时查“项目知识库 + 公共知识库”。

调用流程（JSON-RPC 2.0，POST 到 MCP 地址）：
    1. tools/list   取工具清单（按地址缓存）
    2. 选检索工具：有 search_clauses 的（3GPP 规范库，见 3gpp.beeline.work）按结构化检索调用并整理成带条款引用的回答；
       否则选 inputSchema 里有 query 参数的工具，再不行用第一个工具，arguments = {"query": 带引用提示词的问题}
    3. 把 result.content[].text 拼成回答，并从“引用来源”里解析出资料名称

鉴权：需要 Authorization 头的知识库（如 Bearer token），头的取值按 MCP 地址存在 config/kb-credentials.json，
不随项目和设置接口回显；请求时按地址自动带上。也可以把 Claude / Cursor 的 mcpServers 配置 JSON 整段粘进地址框，
地址和 headers.Authorization 会自动拆出来（parse_mcp_config）。

3GPP 规范库另有结构化接口（lookup_asn1 / get_clause / search_clauses），供 IE 核对等确定性流程直接调用，见 call_tool。

默认配置（DEFAULT_SERVERS）：公共知识库默认是 3gpp-kb（https://3gpp.beeline.work/mcp），Amarisoft 知识库默认是
amarisoft-kb（https://3gpp.beeline.work/amarisoft-mcp），两者用同一个 MCP API Key：
同一主机只要存过一次鉴权头，另一个地址自动沿用（KBCredentials.get）；也可以用环境变量 TESTFLOW_KB_API_KEY 给默认主机统一配置。
默认主机没配 Key 时不发请求（kb_ready），避免每次检索都报 401。Amarisoft 知识库的用法见 core/amarisoft_kb.py。
"""
import json
import os
import re
import tempfile
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from utils.paths import CONFIG_DIR

SETTINGS_PATH = CONFIG_DIR / "kb-settings.json"
DEFAULT_SPEC_MCP_URL = "https://3gpp.beeline.work/mcp"
DEFAULT_AMARISOFT_MCP_URL = "https://3gpp.beeline.work/amarisoft-mcp"
# 与 Claude / Cursor 的 mcpServers 配置同名，粘贴整段配置时按名字（或地址）认出哪个是哪个
DEFAULT_SERVERS = {"3gpp-kb": DEFAULT_SPEC_MCP_URL, "amarisoft-kb": DEFAULT_AMARISOFT_MCP_URL}
DEFAULT_HOSTS = {urlsplit(u).hostname for u in DEFAULT_SERVERS.values()}
ENV_API_KEY = "TESTFLOW_KB_API_KEY"
CREDENTIALS_PATH = CONFIG_DIR / "kb-credentials.json"
DEFAULT_TIMEOUT = 60
DEFAULT_MAX_QUERY_CHARS = 500
DEFAULT_TOOL_NAME = "3GPP调用"
# 知识库回答带进上下文时每条最多多少字（比本地片段长，因为回答本身就是整理过的内容）
MAX_ANSWER_CHARS = 2000
_lock = threading.Lock()
_tool_cache: Dict[str, List[Dict[str, Any]]] = {}
_tool_lock = threading.Lock()

CITATION_PROMPT = """请基于知识库内容回答以下问题。回答时务必在末尾列出引用的资料名称和章节编号（如有），格式示例：

📚 引用来源：
- [资料名称] 章节 X.X

用户问题：{query}"""


def normalize_mcp_url(value: str) -> str:
    raw = (value or "").strip()
    if not raw:
        return ""
    p = urlsplit(raw)
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password or p.fragment:
        raise ValueError("请输入完整的 MCP 地址，例如 http://aifoundry.example.com:8099/mcp/server/xxxx/mcp")
    return raw


def normalize_auth(value: str) -> str:
    """Authorization 头的取值。接受 “Bearer xxx”、“Bearer <xxx>”（照抄示例时常带尖括号）、或只给 token（补 Bearer）。"""
    raw = re.sub(r"\s+", " ", str(value or "")).strip()
    if raw.lower().startswith("authorization:"):
        raw = raw.split(":", 1)[1].strip()
    if not raw:
        return ""
    scheme, _, token = raw.partition(" ")
    if not token:  # 只有一段：当作 token
        scheme, token = "Bearer", scheme
    token = token.strip().strip("<>").strip()
    if not token or any(c in token for c in "\r\n"):
        raise ValueError("鉴权头格式不对，请填写 Bearer <token>")
    return f"{scheme} {token}"[:2000]


def _server_entry(server: Any) -> Dict[str, str]:
    if not isinstance(server, dict) or not server.get("url"):
        raise ValueError("MCP 配置里没有找到 url")
    headers = server.get("headers") or {}
    auth = next((v for k, v in headers.items() if str(k).lower() == "authorization"), "") if isinstance(headers, dict) else ""
    return {"url": normalize_mcp_url(str(server["url"])), "authorization": normalize_auth(auth) if auth else ""}


def is_amarisoft_server(name: str, url: str) -> bool:
    return "amarisoft" in f"{name} {url}".lower()


def parse_mcp_servers(text: str) -> Optional[Dict[str, Dict[str, str]]]:
    """mcpServers 配置 JSON → {"spec": {url, authorization}, "amarisoft": {...}}（只含出现的）；不是 JSON 返回 None。

    名字或地址里带 amarisoft 的归 Amarisoft 知识库，其余第一个归公共（3GPP）知识库。
    示例里常把 API Key 写成占位符（<替换为…>），这种照样解析，交给 normalize_auth 去掉尖括号；只有占位符时当作没填。
    """
    raw = (text or "").strip()
    if not raw.startswith("{"):
        return None
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ValueError("粘贴的 MCP 配置不是合法 JSON") from exc
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    if not (isinstance(servers, dict) and servers):
        servers = {"": data}
    out: Dict[str, Dict[str, str]] = {}
    for name, server in servers.items():
        entry = _server_entry(server)
        if _is_placeholder(entry["authorization"]):
            entry["authorization"] = ""
        role = "amarisoft" if is_amarisoft_server(str(name), entry["url"]) else "spec"
        out.setdefault(role, entry)
    return out


def _is_placeholder(auth: str) -> bool:
    token = (auth or "").partition(" ")[2]
    return bool(token) and bool(re.search(r"替换|replace|your[_ -]?|API_KEY|xxx", token, re.I))


def parse_mcp_config(text: str) -> Optional[Dict[str, str]]:
    """把 mcpServers 配置 JSON（或单个 server 对象）拆成 {url, authorization}；不是这种 JSON 返回 None。

    同时粘了 3gpp-kb 和 amarisoft-kb 时取 3GPP 那个（Amarisoft 的见 parse_mcp_servers）。"""
    servers = parse_mcp_servers(text)
    if servers is None:
        return None
    return servers.get("spec") or servers["amarisoft"]


def split_url_and_auth(url_field: str, auth_field: Optional[str]) -> tuple[str, Optional[str]]:
    """表单里的地址框可能是地址，也可能是整段 MCP 配置 JSON。返回 (地址, 鉴权头)；鉴权头 None 表示不改。"""
    cfg = parse_mcp_config(url_field)
    if cfg:
        auth = cfg["authorization"] if auth_field is None or not str(auth_field).strip() else normalize_auth(auth_field)
        return cfg["url"], (auth if auth or auth_field is not None else None)
    auth = None if auth_field is None else normalize_auth(auth_field)
    return normalize_mcp_url(url_field), auth


class KBCredentials:
    """按 MCP 地址保存 Authorization 头。单独存文件，接口只回显“是否已配置”。"""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path or CREDENTIALS_PATH)

    def _read(self) -> Dict[str, str]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8")) or {}
        except Exception:
            return {}
        return {str(k): str(v) for k, v in data.items() if isinstance(v, str)} if isinstance(data, dict) else {}

    def get(self, mcp_url: str) -> str:
        """按地址取；没有时沿用同一主机已保存的（3gpp-kb 和 amarisoft-kb 共用一个 API Key），
        默认主机再退到环境变量 TESTFLOW_KB_API_KEY。"""
        url = (mcp_url or "").strip()
        data = self._read()
        if data.get(url):
            return data[url]
        origin = _origin(url)
        if origin:
            for k, v in data.items():
                if v and _origin(k) == origin:
                    return v
        env = os.environ.get(ENV_API_KEY, "").strip()
        if env and urlsplit(url).hostname in DEFAULT_HOSTS:
            try:
                return normalize_auth(env)
            except ValueError:
                return ""
        return ""

    def has(self, mcp_url: str) -> bool:
        return bool(self.get(mcp_url))

    def set(self, mcp_url: str, authorization: str) -> None:
        url = (mcp_url or "").strip()
        if not url:
            return
        with _lock:
            data = self._read()
            if authorization:
                data[url] = authorization
            else:
                data.pop(url, None)
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".kbc-")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                os.replace(tmp, self.path)
                try:
                    os.chmod(self.path, 0o600)
                except OSError:
                    pass
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        with _tool_lock:
            _tool_cache.clear()  # 同主机的其他地址也可能沿用这个鉴权头


def _origin(url: str) -> str:
    try:
        p = urlsplit((url or "").strip())
    except ValueError:
        return ""
    return f"{p.scheme}://{p.netloc}".lower() if p.scheme and p.netloc else ""


def kb_ready(mcp_url: str) -> bool:
    """地址非空，且不是“默认主机但还没配 API Key”。默认地址出厂就填好，没 Key 时不去请求，免得每次都 401。"""
    url = (mcp_url or "").strip()
    if not url:
        return False
    return urlsplit(url).hostname not in DEFAULT_HOSTS or KBCredentials().has(url)


def _clamp(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(int(value), hi))
    except (TypeError, ValueError):
        return default


class KBSettings:
    """读写公共知识库、Amarisoft 知识库的 MCP 地址和查询参数。

    没保存过的地址取默认（DEFAULT_SERVERS）；保存成空串表示不用这个知识库，不再回到默认。"""

    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path or SETTINGS_PATH)

    def read(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {}
        if self.path.exists():
            try:
                data = json.loads(self.path.read_text(encoding="utf-8")) or {}
            except Exception:
                data = {}
        return {
            "mcp_url": str(data.get("mcp_url", DEFAULT_SPEC_MCP_URL) or ""),
            "amarisoft_mcp_url": str(data.get("amarisoft_mcp_url", DEFAULT_AMARISOFT_MCP_URL) or ""),
            "agent_tools": bool(data.get("agent_tools", True)),  # 各环节大模型按需查知识库（core/kb_tools.py）
            "timeout": _clamp(data.get("timeout"), DEFAULT_TIMEOUT, 5, 300),
            "max_query_chars": _clamp(data.get("max_query_chars"), DEFAULT_MAX_QUERY_CHARS, 20, 8000),
        }

    def public(self) -> Dict[str, Any]:
        cfg = self.read()
        cred = KBCredentials()
        return {**cfg, "enabled": bool(cfg["mcp_url"]), "has_auth": cred.has(cfg["mcp_url"]),
                "ready": kb_ready(cfg["mcp_url"]),
                "amarisoft_enabled": bool(cfg["amarisoft_mcp_url"]),
                "amarisoft_has_auth": cred.has(cfg["amarisoft_mcp_url"]),
                "amarisoft_ready": kb_ready(cfg["amarisoft_mcp_url"]),
                "defaults": dict(DEFAULT_SERVERS)}

    def merged(self, mcp_url: str, timeout: Optional[int] = None,
               max_query_chars: Optional[int] = None, amarisoft_mcp_url: Optional[str] = None,
               agent_tools: Optional[bool] = None) -> Dict[str, Any]:
        """amarisoft_mcp_url / agent_tools 为 None 表示不改。"""
        old = self.read()
        return {
            "agent_tools": old["agent_tools"] if agent_tools is None else bool(agent_tools),
            "mcp_url": normalize_mcp_url(mcp_url),
            "amarisoft_mcp_url": old["amarisoft_mcp_url"] if amarisoft_mcp_url is None else normalize_mcp_url(amarisoft_mcp_url),
            "timeout": _clamp(timeout or old["timeout"], DEFAULT_TIMEOUT, 5, 300),
            "max_query_chars": _clamp(max_query_chars or old["max_query_chars"], DEFAULT_MAX_QUERY_CHARS, 20, 8000),
        }

    def save(self, cfg: Dict[str, Any]) -> Dict[str, Any]:
        with _lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".kb-")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(cfg, f, ensure_ascii=False, indent=2)
                os.replace(tmp, self.path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        return self.public()


def _parse_body(raw: str, content_type: str) -> Dict[str, Any]:
    """普通 JSON 或 SSE（data: {...}）两种返回都支持。"""
    text = raw.strip()
    if "text/event-stream" in content_type or text.startswith(("data:", "event:")):
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                payload = line[5:].strip()
                if payload.startswith("{"):
                    return json.loads(payload)
        raise RuntimeError("MCP 返回为空")
    return json.loads(text)


def mcp_rpc(mcp_url: str, method: str, params: Dict[str, Any], timeout: int = DEFAULT_TIMEOUT,
            auth: Optional[str] = None) -> Dict[str, Any]:
    """auth 为 None 时按地址取已保存的鉴权头；传字符串（含空串）则用传入的值（测试未保存的表单时用）。"""
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    authorization = KBCredentials().get(mcp_url) if auth is None else auth
    if authorization:
        headers["Authorization"] = authorization
    req = urllib.request.Request(
        url=mcp_url,
        data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = _parse_body(resp.read().decode("utf-8", errors="replace"), resp.headers.get("Content-Type", ""))
    except urllib.error.HTTPError as exc:
        details = exc.read().decode("utf-8", errors="ignore")[:300]
        hint = "（需要鉴权：请在知识库设置里填写 Authorization，例如 Bearer <token>）" if exc.code in (401, 403) else ""
        raise RuntimeError(f"知识库 HTTP 错误: {exc.code} {details}{hint}") from exc
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"知识库请求失败: {exc}") from exc
    if not isinstance(body, dict):
        raise RuntimeError("知识库返回格式不对")
    if body.get("error"):
        err = body["error"]
        msg = err.get("message") if isinstance(err, dict) else err
        raise RuntimeError(f"知识库返回错误: {msg}")
    return body


def list_tools(mcp_url: str, timeout: int = DEFAULT_TIMEOUT, auth: Optional[str] = None) -> List[Dict[str, Any]]:
    """tools/list 结果。用已保存鉴权时按地址缓存；临时传入的鉴权不缓存。"""
    if auth is None:
        with _tool_lock:
            if mcp_url in _tool_cache:
                return _tool_cache[mcp_url]
    tools = (mcp_rpc(mcp_url, "tools/list", {}, timeout, auth).get("result") or {}).get("tools") or []
    tools = [t for t in tools if isinstance(t, dict) and t.get("name")]
    if auth is None:
        with _tool_lock:
            _tool_cache[mcp_url] = tools
    return tools


def _props(tool: Dict[str, Any]) -> Dict[str, Any]:
    return ((tool.get("inputSchema") or {}).get("properties") or {}) if isinstance(tool, dict) else {}


SPEC_SEARCH_TOOL = "search_clauses"
# 检索型工具：直接传问题，不套“引用来源”提示词（那是给问答式知识库的）
DOC_SEARCH_TOOLS = ("search_amarisoft_docs",)


def pick_search_tool(tools: List[Dict[str, Any]]) -> Dict[str, Any]:
    """3GPP 规范库用 search_clauses；Amarisoft 知识库用 search_amarisoft_docs；
    其他知识库选第一个带 query 参数的工具，都没有就用第一个。"""
    by_name = {t["name"]: t for t in tools}
    for name in (SPEC_SEARCH_TOOL,) + DOC_SEARCH_TOOLS:
        if name in by_name:
            return by_name[name]
    return next((t for t in tools if "query" in _props(t)), tools[0] if tools else {"name": DEFAULT_TOOL_NAME})


def tool_name(mcp_url: str, timeout: int = DEFAULT_TIMEOUT, auth: Optional[str] = None) -> str:
    return str(pick_search_tool(list_tools(mcp_url, timeout, auth)).get("name") or DEFAULT_TOOL_NAME)


def has_tool(mcp_url: str, name: str, timeout: int = DEFAULT_TIMEOUT) -> bool:
    try:
        return any(t["name"] == name for t in list_tools(mcp_url, timeout))
    except Exception:
        return False


def _result_text(body: Dict[str, Any]) -> str:
    result = body.get("result") or {}
    parts = [str(c.get("text") or "") for c in (result.get("content") or []) if isinstance(c, dict)]
    text = "\n".join(p for p in parts if p).strip()
    if result.get("isError"):
        raise RuntimeError(f"知识库工具报错: {text[:300] or '未知错误'}")
    return text


def call_tool(mcp_url: str, name: str, arguments: Dict[str, Any], timeout: int = DEFAULT_TIMEOUT,
              auth: Optional[str] = None) -> Any:
    """调用一个工具；返回内容是 JSON 就解析成对象，否则返回文本。"""
    text = _result_text(mcp_rpc(mcp_url, "tools/call", {"name": name, "arguments": arguments}, timeout, auth))
    try:
        return json.loads(text)
    except ValueError:
        return text


SPEC_SNIPPET_CHARS = 600


def format_clause_hits(data: Any, limit: int = 6) -> Dict[str, Any]:
    """search_clauses 的结构化结果 → 与问答式知识库一致的 {answer, citations}。"""
    results = (data or {}).get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        text = str(data or "")
        return {"answer": text, "citations": parse_citations(text)}
    lines, cites = [], []
    for r in results[:limit]:
        if not isinstance(r, dict):
            continue
        cite = f"TS {r.get('spec_id', '')} {r.get('version', '')} §{r.get('clause', '')} {r.get('title', '')}".strip()
        snippet = re.sub(r"\s+\n", "\n", str(r.get("snippet") or "")).strip()[:SPEC_SNIPPET_CHARS]
        lines.append(f"【{cite}】\n{snippet}")
        if cite not in cites:
            cites.append(cite)
    if not lines:
        return {"answer": "", "citations": []}
    answer = "\n\n".join(lines) + "\n\n📚 引用来源：\n" + "\n".join(f"- {c}" for c in cites)
    return {"answer": answer, "citations": cites}


def format_doc_hits(data: Any, limit: int = 5) -> Dict[str, Any]:
    """search_amarisoft_docs 之类的文档检索结果 → {answer, citations}。认不出的结构按文本返回。"""
    results = None
    if isinstance(data, dict):
        results = next((data[k] for k in ("results", "hits", "matches", "items") if isinstance(data.get(k), list)), None)
    elif isinstance(data, list):
        results = data
    if results is None:
        text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
        return {"answer": text, "citations": parse_citations(text)}
    lines, cites = [], []
    for r in results[:limit]:
        if not isinstance(r, dict):
            lines.append(str(r)[:SPEC_SNIPPET_CHARS])
            continue
        title = " ".join(str(r.get(k) or "") for k in ("doc", "document", "file", "filename", "title", "section", "heading")
                         if r.get(k)).strip() or "Amarisoft 文档"
        url = str(r.get("url") or r.get("anchor") or "")
        snippet = str(r.get("snippet") or r.get("text") or r.get("content") or "").strip()[:SPEC_SNIPPET_CHARS]
        lines.append(f"【{title}】\n{snippet}")
        cite = f"{title} {url}".strip()
        if cite not in cites:
            cites.append(cite)
    if not lines:
        return {"answer": "", "citations": []}
    answer = "\n\n".join(lines) + ("\n\n📚 引用来源：\n" + "\n".join(f"- {c}" for c in cites) if cites else "")
    return {"answer": answer, "citations": cites}


_CITE_HEAD = re.compile(r"引用来源")
_CITE_LINE = re.compile(r"^\s*(?:[-*•·]|\d+[.、)])\s*(.+?)\s*$")


def parse_citations(text: str) -> List[str]:
    """从回答末尾的“📚 引用来源：”列表里取出资料名称（含章节）。"""
    lines = (text or "").splitlines()
    start = next((i for i, l in enumerate(lines) if _CITE_HEAD.search(l)), -1)
    if start < 0:
        return []
    out: List[str] = []
    for line in lines[start + 1:]:
        m = _CITE_LINE.match(line)
        if not m:
            if line.strip():
                break
            continue
        item = re.sub(r"\[([^\]]+)\]", r"\1", m.group(1)).strip()
        if item and item not in out:
            out.append(item)
    return out


def query_kb(mcp_url: str, query: str, timeout: int = DEFAULT_TIMEOUT, auth: Optional[str] = None) -> Dict[str, Any]:
    """调用一次知识库，返回 {answer, citations}。"""
    tool = pick_search_tool(list_tools(mcp_url, timeout, auth))
    name = str(tool.get("name") or DEFAULT_TOOL_NAME)
    if name == SPEC_SEARCH_TOOL:
        args: Dict[str, Any] = {"query": query}
        if "top_k" in _props(tool):
            args["top_k"] = 6
        return format_clause_hits(call_tool(mcp_url, name, args, timeout, auth))
    if name in DOC_SEARCH_TOOLS:
        return format_doc_hits(call_tool(mcp_url, name, {"query": query}, timeout, auth))
    body = mcp_rpc(mcp_url, "tools/call", {"name": name, "arguments": {"query": CITATION_PROMPT.format(query=query)}},
                   timeout, auth)
    answer = _result_text(body)
    return {"answer": answer, "citations": parse_citations(answer)}


def answer_to_hit(scope: str, res: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """把一次回答转成与本地 RAG 一致的片段格式：scope / filename / chunk_id / score / text。"""
    if not res.get("answer"):
        return None
    cites = res.get("citations") or []
    return {
        "scope": scope,
        "filename": "；".join(cites[:3]) or "知识库回答",
        "chunk_id": "",
        "score": 1.0,
        "text": res["answer"],
        "citations": cites,
        "max_chars": MAX_ANSWER_CHARS,
    }


def retrieve(query: str, sources: List[Dict[str, str]], cfg: Optional[Dict[str, Any]] = None) -> tuple[List[Dict[str, Any]], List[str]]:
    """按顺序查询多个知识库（每个 source = {scope, label, mcp_url}），返回 (hits, errors)。

    某个知识库失败只记 error，不影响其他来源和本地检索。
    """
    cfg = cfg or KBSettings().read()
    q = (query or "").strip()[: cfg.get("max_query_chars", DEFAULT_MAX_QUERY_CHARS)]
    hits: List[Dict[str, Any]] = []
    errors: List[str] = []
    if not q:
        return hits, errors
    for src in sources:
        url = (src.get("mcp_url") or "").strip()
        if not kb_ready(url):
            continue
        try:
            res = query_kb(url, q, timeout=cfg.get("timeout", DEFAULT_TIMEOUT))
        except Exception as exc:
            errors.append(f"{src.get('label') or src['scope']}: {exc}")
            continue
        hit = answer_to_hit(src["scope"], res)
        if hit:
            hits.append(hit)
    return hits, errors
