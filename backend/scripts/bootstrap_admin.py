"""本地初始化管理员（一次性维护命令）。

用法（在 backend 目录执行）：

    python -m scripts.bootstrap_admin --user-id 7

    # 一次性迁移旧的 MCP_ADMIN_USER_IDS（执行后即可删除该环境变量）
    python -m scripts.bootstrap_admin --from-env

🔴 不提供 HTTP 初始化接口；不打印密码、密码哈希或 Token。
🔴 不在应用启动时同步环境变量，避免 UI 撤销后又被旧配置重新提权。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys

from app.db.session import AsyncSessionLocal, engine
from app.models.user import User

_ENV_NAME = "MCP_ADMIN_USER_IDS"
_ID_PATTERN = re.compile(r"^[0-9]+$")


def parse_env_admin_ids(raw: str | None) -> list[int]:
    """严格解析旧环境变量；任何非法项返回空列表。"""
    if raw is None or not raw.strip():
        return []
    ids: list[int] = []
    for token in raw.split(","):
        candidate = token.strip()
        if not _ID_PATTERN.match(candidate):
            return []
        value = int(candidate)
        if value <= 0:
            return []
        if value not in ids:
            ids.append(value)
    return ids


async def promote_user(session, user_id: int) -> tuple[str, User | None]:
    """把指定用户设为管理员；返回状态字符串。"""
    user = await session.get(User, user_id)
    if user is None:
        return "not_found", None
    if not user.is_active:
        return "inactive", user
    if user.is_admin:
        return "already_admin", user

    user.is_admin = True
    await session.commit()
    return "promoted", user


def _print_result(status: str, user_id: int, user: User | None) -> None:
    if status == "not_found":
        print(f"用户不存在：id={user_id}", file=sys.stderr)
    elif status == "inactive":
        print(f"用户已停用，拒绝提升：id={user_id}", file=sys.stderr)
    elif status == "already_admin":
        print(f"已是管理员（幂等）：id={user.id} username={user.username}")
    else:
        print(f"已设为管理员：id={user.id} username={user.username}")


async def main(args: argparse.Namespace) -> int:
    if args.user_id is None and not args.from_env:
        print("必须指定 --user-id 或 --from-env", file=sys.stderr)
        return 2

    target_ids: list[int] = []
    if args.user_id is not None:
        if args.user_id <= 0:
            print("--user-id 必须是正整数", file=sys.stderr)
            return 2
        target_ids.append(args.user_id)
    if args.from_env:
        env_ids = parse_env_admin_ids(os.getenv(_ENV_NAME))
        if not env_ids:
            print(f"{_ENV_NAME} 为空或格式非法，未执行任何修改", file=sys.stderr)
            return 2
        for value in env_ids:
            if value not in target_ids:
                target_ids.append(value)

    exit_code = 0
    try:
        async with AsyncSessionLocal() as session:
            for user_id in target_ids:
                status, user = await promote_user(session, user_id)
                _print_result(status, user_id, user)
                if status in {"not_found", "inactive"}:
                    exit_code = 1
    finally:
        await engine.dispose()
    return exit_code


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="把已有用户设为管理员（本地维护命令）")
    parser.add_argument("--user-id", type=int, default=None, help="数据库 users.id")
    parser.add_argument(
        "--from-env",
        action="store_true",
        help=f"一次性迁移 {_ENV_NAME} 中的用户 ID（不在启动时自动同步）",
    )
    return parser


if __name__ == "__main__":
    sys.exit(asyncio.run(main(build_parser().parse_args())))
