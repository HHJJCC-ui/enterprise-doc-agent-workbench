"""数据库 Engine 配置测试（Task 14）。

目标：确认 SQL 调试输出默认关闭，且能用环境变量临时打开。
不连接数据库 —— 只检查 Engine 的 echo 属性与 Settings 的取值。
"""
from app.core.config import Settings
from app.db.session import engine


def test_engine_echo_is_disabled_by_default() -> None:
    # 修复前是硬编码 echo=True，每条 SQL 都刷日志
    assert engine.echo is False


def test_settings_default_echo_false() -> None:
    assert Settings().db.echo is False


def test_echo_can_be_enabled_by_env(monkeypatch) -> None:
    # 排查问题时设 DB_ECHO=true 即可，不需要改代码
    monkeypatch.setenv("DB_ECHO", "true")
    assert Settings().db.echo is True


def test_echo_env_false_keeps_it_off(monkeypatch) -> None:
    monkeypatch.setenv("DB_ECHO", "false")
    assert Settings().db.echo is False
