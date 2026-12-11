"""
文件系统小工具，用于"删文件失败不要影响主流程"这件事在三处都要用
（上传失败清残留、删文档清磁盘、以后清理孤儿文件），
复制三份迟早会出现"某处忘了 try"。
本模块函数都是**同步阻塞**的，调用方必须丢进线程池
（run_in_threadpool / asyncio.to_thread）。
"""

from pathlib import Path


# 创建一个删除文件，处理异常的函数
def unlink_quiet(path: str | Path | None) -> None:
    """
    删除文件，任何失败都静默处理。
    为什么吞掉异常：磁盘清理属于"尽力而为"，
    它失败不应该让一次已经成功的删除/上传操作变成 500。
     missing_ok=True 让"文件本来就不存在"也不算失败（幂等）。
    """

    #判断文件是否为空
    if path is None:
        return

    #删除文件
    try:
        Path(path).unlink(missing_ok=True)   # 删除文件,如果文件不存在,则静默处理
    except OSError:
        # 权限不足 / 文件被占用 / 路径是目录 —— 都不值得让主流程失败
        pass
