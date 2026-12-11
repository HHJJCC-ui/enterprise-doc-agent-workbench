"""永久删除隔离 fence（HIGH-3：阻止在途请求继续产生新数据）。

为什么需要它
---------------------------------------
    删除流程 start() 提交后，目标用户 is_active=False：
      - 新请求在 get_current_user 处即被 401 拒绝（每次查库，已可靠）；
      - 但**已经通过认证的在途长请求**（SSE 流、Agent 执行、上传、索引）
        不会重新走 get_current_user，会继续向 checkpoint / Milvus /
        uploads / MySQL 写入，且新写入的数据不在删除任务最初采集的快照里。

    fence 是进程内的“该用户正在被永久删除”注册表：
      - 删除流程 start() 提交后 register(user_id, owner_token)，任务终态后 unregister；
      - 所有会产生新用户数据的写入路径在**关键写入节点**调用
        ensure_writable(user_id)，fenced 时立即中止，而不是只在请求
        开始时检查一次。

owner_token 所有权（第四阶段 / 缺口三）
---------------------------------------
    🔴 旧执行者的 owner_token 失效后，不能解除新执行者建立的 fence。
    注册表由 set 升级为 `user_id -> owner_token` 映射；unregister 必须
    携带令牌且匹配才真正解除，返回是否解除成功。不传令牌的调用（旧测试
    兼容路径）保持"幂等无条件解除"语义，但生产路径一律传令牌。

边界（必须如实知晓）
---------------------------------------
    - fence 是单进程内的内存注册表。当前部署是单实例 uvicorn
      （docker-compose 也只有一个 backend 容器），注册表完整覆盖；
      多实例部署由 deployment_guard.fail closed，不假装安全。
    - fence 只拦截“删除已经开始之后”的写入；删除 start() 提交前
      已完成的写入由「最终快照重新采集 + 合并」兜底清理。
    - 有状态的"等待在途写入退出"由 write_gate 负责，与本模块互补。
"""
from __future__ import annotations

import threading


class DeletionFencedError(RuntimeError):
    """目标用户正在被永久删除，写入被拒绝。

    路由层必须转成 409（业务冲突），绝不能吞掉或伪装成功。
    """

    def __init__(self, user_id: int) -> None:
        super().__init__(f"该账号正在被永久删除，无法继续执行写入操作（user_id={user_id}）")
        self.user_id = user_id


# 进程内注册表：user_id -> owner_token（可为 None，兼容不带令牌的旧调用）。
# set + Lock 读写 O(1)，量级 = 同时删除中的用户数。
_fenced: dict[int, str | None] = {}
_lock = threading.Lock()


def register(user_id: int, owner_token: str | None = None, *, takeover: bool = False) -> None:
    """标记用户进入“删除中”隔离区。幂等。

    携带 owner_token 时，默认只有首个注册者写入令牌；重复注册不会覆盖
    （避免旧执行者用新令牌重新注册来抢占 fence）。

    🔴 缺口三补充：重试路径必须显式 `takeover=True`。
       新执行者在 start() 的 users 全表行锁窗口内已经 reset_owner，
       是唯一合法的接管者；若仍沿用“不覆盖”语义，fence 会停留在
       旧执行者令牌上，旧执行者退出时 unregister 反而会解除新执行者的
       fence。takeover 只允许在持锁的 start() 内使用。
    """
    uid = int(user_id)
    with _lock:
        if takeover or owner_token is None or uid not in _fenced:
            _fenced[uid] = owner_token


def unregister(user_id: int, owner_token: str | None = None) -> bool:
    """解除标记（任务终态后调用）。

    🔴 缺口三：携带 owner_token 时必须匹配当前令牌才真正解除，
       防止旧执行者解除新执行者仍然需要的 fence。
       返回 True 表示确实解除了；False 表示令牌不匹配或本就未注册。

    不传令牌时保持旧语义（无条件幂等解除），仅供旧测试兼容路径使用。
    """
    uid = int(user_id)
    with _lock:
        current = _fenced.get(uid, "__NOT_REGISTERED__")
        if current == "__NOT_REGISTERED__":
            return False
        if owner_token is None or current == owner_token:
            del _fenced[uid]
            return True
        return False


def owner_token_of(user_id: int) -> str | None:
    """读取当前 fence 的 owner_token；未注册返回 None。"""
    with _lock:
        return _fenced.get(int(user_id))


def is_fenced(user_id: int) -> bool:
    with _lock:
        return int(user_id) in _fenced


def ensure_writable(user_id: int) -> None:
    """写入节点检查：用户处于删除隔离区时抛 DeletionFencedError。

    🔴 这是给**在途请求**用的检查点，不是认证替代品：
      - 新请求是否放行由 get_current_user 的 is_active 查库负责；
      - fence 只负责让已在途的长请求尽快停止产生新数据。
      有状态的"等待退出"由 write_gate.drain 负责。
    """
    if is_fenced(user_id):
        raise DeletionFencedError(int(user_id))
