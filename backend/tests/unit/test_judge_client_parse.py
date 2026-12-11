"""Judge 客户端 JSON 提取测试（纯函数，不调用真实模型）。"""
import pytest

from app.judge.client import extract_json_object


def test_plain_json():
    assert extract_json_object('{"correctness":"correct"}')["correctness"] == "correct"


def test_json_with_code_fence():
    text = '```json\n{"correctness":"correct","score":1.0}\n```'
    assert extract_json_object(text)["score"] == 1.0


def test_json_with_surrounding_text():
    text = '结果如下：{"correctness":"incorrect"} 以上。'
    assert extract_json_object(text)["correctness"] == "incorrect"


def test_no_json_raises():
    with pytest.raises(ValueError):
        extract_json_object("没有 JSON")


def test_non_object_json_raises():
    with pytest.raises(ValueError):
        extract_json_object("[1,2,3]")
