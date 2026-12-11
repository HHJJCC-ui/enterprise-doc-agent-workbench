from fastapi import HTTPException, status

from app.services import deletion_fence, write_gate

# 校验当前用户是否拥有指定会话，并根据需要更新会话信息
async def ensure_owned_conversation(repo, user_id: int, thread_id: str, question: str | None = None):
    """校验当前用户是否拥有指定会话，并根据需要更新会话信息。

    🔴 第三轮问题 1 修复：标题 touch()/commit() 是真实写入，必须在
    写入许可内、且 fence 检查**之后**执行，杜绝"检查前已写入"的窗口。
    """
    #thread_id前缀
    prefix = f"u{user_id}:"
    #校验thread_id是否以前缀开头
    if not thread_id.startswith(prefix):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"thread_id 必须以 {prefix} 开头",
        )
    #根据用户ID和会话ID查询会话信息（只读，无需写入许可）
    conv = await repo.get_by_thread(user_id, thread_id)
    #校验会话是否存在
    if conv is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="会话不存在")
    if question:
        # 🔴 写入许可覆盖标题写入，且 fence 检查在 touch 之前。
        async with write_gate.acquire_async(user_id):
            deletion_fence.ensure_writable(user_id)
            #更新会话标题
            await repo.touch(conv,title = question[:30])
            #提交数据库事务
            await repo.commit()
    return conv
