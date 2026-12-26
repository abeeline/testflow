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
