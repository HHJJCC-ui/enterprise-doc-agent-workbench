"""基础设施自检：确认 pytest 能发现测试、能 import 项目代码。

这条测试没有业务含义，只用来验证 Step 1 的骨架是否可用。
如果它失败，说明 pytest.ini 的 pythonpath 或 testpaths 配置有问题。
"""


def test_pytest_runs() -> None:
    assert 1 + 1 == 2


def test_app_package_importable() -> None:
    # 只 import 纯函数模块，不触发数据库/向量库连接
    from app.rag.normalizers import normalize_text

    assert normalize_text("a") == "a"
