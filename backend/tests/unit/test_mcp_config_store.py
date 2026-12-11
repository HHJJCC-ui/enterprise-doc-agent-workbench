"""动态 MCP 配置存储：真实文件的读-改-写与损坏保护。"""

from __future__ import annotations

import asyncio
import json

import pytest

from app.mcp.config_store import ConfigStoreError, McpConfigStore, get_store


def _raw(name: str = "remote") -> dict:
    return {
        "name": name,
        "transport": "http",
        "url": "https://mcp.example.com/mcp",
        "description": "测试",
        "enabled": True,
    }


def test_add_load_remove_roundtrip(tmp_path):
    store = McpConfigStore(tmp_path / "mcp.json")
    asyncio.run(store.add(_raw("alpha")))
    asyncio.run(store.add(_raw("beta")))

    items, errors = store.load_raw()
    assert errors == []
    assert [item["name"] for item in items] == ["alpha", "beta"]

    configs, config_errors = store.load_configs()
    assert config_errors == []
    assert [config.name for config in configs] == ["alpha", "beta"]

    assert asyncio.run(store.remove("alpha")) is True
    assert asyncio.run(store.remove("alpha")) is False
    items, _ = store.load_raw()
    assert [item["name"] for item in items] == ["beta"]


def test_duplicate_add_is_rejected(tmp_path):
    store = McpConfigStore(tmp_path / "mcp.json")
    asyncio.run(store.add(_raw("alpha")))
    with pytest.raises(ConfigStoreError) as exc:
        asyncio.run(store.add(_raw("alpha")))
    assert "已存在" in str(exc.value)


def test_corrupt_file_is_not_overwritten(tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text("{ this is not json", encoding="utf-8")
    store = McpConfigStore(path)

    with pytest.raises(ConfigStoreError):
        asyncio.run(store.add(_raw("alpha")))

    # 原文件必须保持原样，不能被"修复"掉
    assert path.read_text(encoding="utf-8") == "{ this is not json"


def test_invalid_item_is_reported_but_other_items_still_load(tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"servers": [
        {"name": "good", "transport": "http", "url": "https://ok.example.com/mcp"},
        {"name": "bad name!", "transport": "http", "url": "https://ok.example.com/mcp"},
    ]}), encoding="utf-8")

    configs, errors = McpConfigStore(path).load_configs()
    assert [config.name for config in configs] == ["good"]
    assert errors and "servers[1]" in errors[0]


def test_empty_file_is_treated_as_empty_collection(tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text("", encoding="utf-8")
    items, errors = McpConfigStore(path).load_raw()
    assert items == [] and errors == []


def test_write_is_atomic_and_leaves_no_temp_file(tmp_path):
    path = tmp_path / "sub" / "mcp.json"
    store = McpConfigStore(path)
    asyncio.run(store.add(_raw("alpha")))
    assert path.is_file()
    assert not list(path.parent.glob("mcp.json.tmp.*"))


def test_get_store_follows_env(tmp_path, monkeypatch):
    target = tmp_path / "dynamic.json"
    monkeypatch.setenv("MCP_SERVERS_FILE", str(target))
    first = get_store()
    second = get_store()
    assert first is second
    assert first.path == target
