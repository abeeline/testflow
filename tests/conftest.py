import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


@pytest.fixture(autouse=True)
def _reset_llm_breaker():
    """熔断器是进程级状态：每个测试从“接口正常”开始，前一个测试里的失败不影响下一个。"""
    from core.llm import breaker

    breaker.reset()
    yield
    breaker.reset()


@pytest.fixture(autouse=True)
def _offline_kb(monkeypatch, tmp_path_factory):
    """测试不访问真实知识库：本机保存的知识库 Key / 设置和 TESTFLOW_KB_API_KEY 都不带进测试。"""
    from utils import mcp_kb

    d = tmp_path_factory.mktemp("kbcfg")
    monkeypatch.setattr(mcp_kb, "SETTINGS_PATH", d / "kb-settings.json")
    monkeypatch.setattr(mcp_kb, "CREDENTIALS_PATH", d / "kb-credentials.json")
    monkeypatch.delenv(mcp_kb.ENV_API_KEY, raising=False)
    mcp_kb._tool_cache.clear()
