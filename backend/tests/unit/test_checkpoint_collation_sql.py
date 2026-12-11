"""Checkpointer Collation SQL 补丁：精确匹配、结构校验、fail-closed、幂等。"""

from __future__ import annotations

import pytest
from langgraph.checkpoint.mysql import base as mysql_base

from app.db import checkpointer

RAW_SQL = mysql_base.SELECT_SQL

CHANNEL_UNICODE = "utf8mb4_unicode_ci"
VERSION_UNICODE = "utf8mb4_unicode_ci"
CHANNEL_0900 = "utf8mb4_0900_ai_ci"
VERSION_0900 = "utf8mb4_0900_ai_ci"

PATCHED_UNICODE = checkpointer.patch_checkpoint_select_sql(
    RAW_SQL, CHANNEL_UNICODE, VERSION_UNICODE
)
PATCHED_0900 = checkpointer.patch_checkpoint_select_sql(
    RAW_SQL, CHANNEL_0900, VERSION_0900
)


def _assert_patch_error(sql, channel, version, match="不兼容|异常|拒绝|非法"):
    with pytest.raises(checkpointer.CheckpointSQLPatchError, match=match):
        checkpointer.patch_checkpoint_select_sql(sql, channel, version)


def test_import_does_not_leave_unresolved_sql():
    # 导入时不猜测数据库 collation；Checkpointer 使用前才会应用补丁。
    assert RAW_SQL.count(checkpointer._RAW_CHANNEL_JOIN) == 1
    assert RAW_SQL.count(checkpointer._RAW_VERSION_JOIN) == 1
    assert "COLLATE " not in RAW_SQL


@pytest.mark.parametrize("collation", [CHANNEL_UNICODE, CHANNEL_0900])
def test_patch_success_puts_collate_only_on_derived_side(collation):
    patched = checkpointer.patch_checkpoint_select_sql(RAW_SQL, collation, collation)
    assert f"on bl.channel = channel_versions.channel COLLATE {collation}" in patched
    assert f"and bl.version = channel_versions.version COLLATE {collation}" in patched
    assert "bl.channel COLLATE" not in patched
    assert "bl.version COLLATE" not in patched
    assert patched.count("COLLATE ") == 2
    assert "BINARY" not in patched


def test_patch_preserves_json_table_join_filters_and_limit():
    patched = PATCHED_UNICODE
    for marker in checkpointer._REQUIRED_SQL_MARKERS:
        assert patched.count(marker) == 1
    assert "inner join checkpoint_blobs bl" in patched
    assert patched.count("LIMIT") == RAW_SQL.count("LIMIT") == 0
    assert patched.count("{WHERE}") == 2


def test_only_the_two_join_fragments_change():
    expected = PATCHED_UNICODE
    stripped_raw = RAW_SQL.replace(checkpointer._RAW_CHANNEL_JOIN, "", 1).replace(
        checkpointer._RAW_VERSION_JOIN, "", 1
    )
    stripped_patched = expected.replace(
        "on bl.channel = channel_versions.channel COLLATE utf8mb4_unicode_ci", "", 1
    ).replace(
        "and bl.version = channel_versions.version COLLATE utf8mb4_unicode_ci", "", 1
    )
    assert stripped_raw == stripped_patched


def test_patch_is_idempotent_for_same_collation():
    assert checkpointer.patch_checkpoint_select_sql(
        PATCHED_UNICODE, CHANNEL_UNICODE, VERSION_UNICODE
    ) == PATCHED_UNICODE
    assert checkpointer.patch_checkpoint_select_sql(
        PATCHED_UNICODE, CHANNEL_UNICODE, VERSION_UNICODE
    ).count("COLLATE ") == 2


def test_repatch_changes_only_target_collation():
    patched = checkpointer.patch_checkpoint_select_sql(
        PATCHED_UNICODE, CHANNEL_0900, VERSION_0900
    )
    assert patched == PATCHED_0900
    assert "COLLATE utf8mb4_unicode_ci" not in patched
    assert "COLLATE utf8mb4_0900_ai_ci" in patched


def test_missing_channel_fragment_fails_closed():
    _assert_patch_error(
        RAW_SQL.replace(checkpointer._RAW_CHANNEL_JOIN, "", 1),
        CHANNEL_UNICODE,
        VERSION_UNICODE,
    )


def test_missing_version_fragment_fails_closed():
    _assert_patch_error(
        RAW_SQL.replace(checkpointer._RAW_VERSION_JOIN, "", 1),
        CHANNEL_UNICODE,
        VERSION_UNICODE,
    )


def test_duplicate_channel_fragment_fails_closed():
    bad = RAW_SQL.replace(
        checkpointer._RAW_CHANNEL_JOIN,
        checkpointer._RAW_CHANNEL_JOIN + "\n" + checkpointer._RAW_CHANNEL_JOIN,
        1,
    )
    _assert_patch_error(bad, CHANNEL_UNICODE, VERSION_UNICODE, "channel raw=2")


def test_partial_patch_fails_closed():
    bad = RAW_SQL.replace(
        checkpointer._RAW_CHANNEL_JOIN,
        "on bl.channel = channel_versions.channel COLLATE utf8mb4_unicode_ci",
        1,
    )
    _assert_patch_error(bad, CHANNEL_UNICODE, VERSION_UNICODE)


def test_different_existing_patch_collations_can_be_repatched_safely():
    bad = RAW_SQL.replace(
        checkpointer._RAW_CHANNEL_JOIN,
        "on bl.channel = channel_versions.channel COLLATE utf8mb4_unicode_ci",
        1,
    ).replace(
        checkpointer._RAW_VERSION_JOIN,
        "and bl.version = channel_versions.version COLLATE utf8mb4_0900_ai_ci",
        1,
    )
    patched = checkpointer.patch_checkpoint_select_sql(bad, CHANNEL_0900, VERSION_0900)
    assert "on bl.channel = channel_versions.channel COLLATE utf8mb4_0900_ai_ci" in patched
    assert "and bl.version = channel_versions.version COLLATE utf8mb4_0900_ai_ci" in patched


def test_changed_json_table_skeleton_fails_closed():
    bad = RAW_SQL.replace(
        "from checkpoints, json_table(", "from checkpoints, json_table_x(", 1
    )
    _assert_patch_error(bad, CHANNEL_UNICODE, VERSION_UNICODE, "结构不兼容")


def test_changed_where_placeholder_count_fails_closed():
    bad = RAW_SQL.replace("{WHERE}", "", 1)
    _assert_patch_error(bad, CHANNEL_UNICODE, VERSION_UNICODE, "占位符")


def test_changed_thread_filter_fails_closed():
    bad = RAW_SQL.replace(
        "where bl.thread_id = checkpoints.thread_id",
        "where bl.thread_id <> checkpoints.thread_id",
        1,
    )
    _assert_patch_error(bad, CHANNEL_UNICODE, VERSION_UNICODE, "结构不兼容")


def test_added_limit_fails_closed():
    bad = RAW_SQL.replace("from checkpoints {WHERE}", "from checkpoints {WHERE} LIMIT 1", 1)
    _assert_patch_error(bad, CHANNEL_UNICODE, VERSION_UNICODE, "LIMIT")


@pytest.mark.parametrize("bad", ["", "   ", None, 123])
def test_empty_or_non_string_fails_closed(bad):
    _assert_patch_error(bad, CHANNEL_UNICODE, VERSION_UNICODE, "为空|类型非法")


@pytest.mark.parametrize("bad", ["", "utf8mb4;drop", "utf8 mb4_unicode_ci", None, 1])
def test_invalid_collation_fails_closed(bad):
    _assert_patch_error(RAW_SQL, bad, VERSION_UNICODE, "排序规则名称非法")
