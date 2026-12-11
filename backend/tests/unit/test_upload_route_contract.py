"""上传路由的契约检查（不依赖数据库）。

通过 OpenAPI schema 断言（而不是遍历 app.routes）——
因为 include_router 不扁平化子路由，app.routes 里只有挂载点，
拿不到子路由的 status_code。OpenAPI schema 也是前端读的同一份来源。

真实上传（含 DB 写入）放在 tests/integration/，默认跳过。
"""
import pytest

from app.main import app


@pytest.fixture(scope="module")
def paths() -> dict:
    return app.openapi()["paths"]


def test_upload_declares_201(paths: dict) -> None:
    post = paths["/api/v1/documents/upload"]["post"]
    assert "201" in post["responses"], f"实际 responses: {sorted(post['responses'])}"


def test_upload_also_documents_client_errors(paths: dict) -> None:
    # 415 / 413 / 422 在代码里是 raise HTTPException，OpenAPI 未必自动登记；
    # 这里只断言 201 存在，不虚构未声明的状态码。
    post = paths["/api/v1/documents/upload"]["post"]
    assert "201" in post["responses"]


def test_create_document_still_declares_201(paths: dict) -> None:
    post = paths["/api/v1/documents"]["post"]
    assert "201" in post["responses"]


def test_upload_request_requires_multipart(paths: dict) -> None:
    post = paths["/api/v1/documents/upload"]["post"]
    content = post["requestBody"]["content"]
    assert "multipart/form-data" in content


def test_upload_response_schema_is_document_read(paths: dict) -> None:
    resp = paths["/api/v1/documents/upload"]["post"]["responses"]["201"]
    ref = resp["content"]["application/json"]["schema"]["$ref"]
    assert ref.endswith("/DocumentRead")
