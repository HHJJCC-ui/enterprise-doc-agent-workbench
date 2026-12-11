"""集成测试占位（需要真实 Milvus / 真实 LLM，默认不运行）。

运行方式：
    pytest -m "integration"

本轮（Task 14）只建立骨架，不实现需要外部服务的用例。
Step 7 若补充，会在这里加：
  - 真实 Milvus 的 schema / 索引 / 跨进程验证
  - 真实 LLM 的改写与生成链路
"""
import pytest


@pytest.mark.integration
def test_placeholder() -> None:
    pytest.skip("集成测试尚未实现（需要真实 Milvus / LLM 服务）")
