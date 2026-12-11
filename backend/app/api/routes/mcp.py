"""MCP 管理接口（查看 + 测试连接 + 新增 / 连接 / 断开 / 删除）。

职责边界
--------
    读：列表、详情、工具列表、连接测试
    写：新增配置、连接、断开、删除配置

    🔴 只做"配置与连接管理"，**不执行任何 MCP Tool**；
       工具调用仍然只走 Agent 侧（那里有用户确认与本地策略闸门）。

配置存哪
--------
    - 运维配置：`MCP_SERVERS_JSON` 环境变量（进程启动时读入，**不可删除**）；
    - 动态配置：`backend/data/mcp_servers.json`（本接口写入，可删除）。
    同名时 env 优先，文件版本被忽略（见 `app/mcp/bootstrap.py`）。

🔴 状态语义（前端只认 4 个值，必须如实映射）
    connected     已经握手成功、可以列工具
    disconnected  已配置，但还没连（**不是**连不上）
    error         连过，失败了（附可展示的原因）
    unknown       其余情况（当前不会出现，保留给未来）

🔴 不允许把"已配置"显示成"已连接"：
    `GET /servers` 只读缓存状态，**不主动连接**。要让状态变 connected，
    必须真的发生一次连接（点"测试连接"/"连接"，或打开工具列表时懒连接）。

🔴 敏感信息
    - 走 `extensions.serializers.server_to_public` 白名单投影：没有 env / args /
      trusted / token_env；
    - 失败原因只存异常**类型名**，再映射成人话，绝不回显启动命令或路径；
    - 响应里不含认证令牌、不含绝对路径（command 只留文件名）。

🔴 允许用户填 URL ≠ 允许后端访问任意地址
    新增时与**每次连接时**都做 SSRF 检查（`app/mcp/ssrf.py`）。
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, HTTPException, Response, status

from app.api.dependencies import AdminUser, CurrentUser
from app.extensions.enums import McpTransportType, ServerStatus
from app.extensions.mcp_config import validate_mcp_server
from app.extensions.mcp_tools import decide_tool_policy
from app.extensions.models import ValidationIssue
from app.extensions.serializers import server_to_public, tool_to_public
from app.mcp import registry as registry_module
from app.mcp.config_store import ConfigStateError, ConfigStoreError, get_store
from app.mcp.errors import McpConnectionError, McpServerBusyError
from app.mcp.ssrf import check_url_target
from app.mcp.stdio_policy import check_stdio_allowed
from app.schemas.mcp import (
    McpServerCreate,
    McpServerListOut,
    McpServerOut,
    McpTestOut,
    McpToolListOut,
    McpToolOut,
)

router = APIRouter(prefix="/mcp", tags=["MCP"])

# 异常类型 -> 可展示的中文说明。
# 🔴 只映射类型，不回显 str(exc)：原文里有启动命令、路径、甚至 env 片段。
_ERROR_HINTS = {
    "McpConnectionError": "无法连接到 MCP Server（请检查启动命令或网络）",
    "McpTimeoutError": "连接 MCP Server 超时",
    "McpRemoteError": "MCP Server 返回错误",
    "McpProtocolError": "MCP Server 协议响应异常",
    "McpCredentialError": "认证凭据未配置：请检查 token_env 指向的环境变量是否已设置",
    "McpAuthError": "MCP Server 拒绝认证，请检查凭据配置",
    # 会话失效：不是网络问题，重连即可；工具调用不会自动重放
    "McpSessionExpiredError": "MCP 会话已失效，请点击「测试连接」或「连接」重新建立会话",
}


def _error_text(kind: str) -> str:
    if not kind:
        return ""
    return _ERROR_HINTS.get(kind, "MCP Server 连接失败")


def _safe_command(command: str | None) -> str | None:
    """启动命令的对外展示版：绝对路径只留文件名。

    为什么：stdio 的 command 常常是解释器的绝对路径（如 D:/.../python.exe），
    直接返回会暴露部署目录结构。非路径命令（npx / uvx）原样保留。
    """
    if not command:
        return None
    text = command.strip()
    if not text:
        return None

    is_absolute = (
        text.startswith("/")
        or text.startswith("\\")
        or (len(text) > 2 and text[1] == ":" and text[2] in "\\/")
    )
    if not is_absolute:
        return text

    tail = text.replace("\\", "/").rstrip("/").split("/")[-1]
    return tail or None


def _registry():
    # 🔴 延迟取单例：模块级 `from ... import registry` 会把对象绑死在导入时刻，
    #    测试与将来的依赖注入都无法替换它。
    return registry_module.registry


def _raise_invalid(issues) -> None:
    """把配置校验问题转成 422，`loc/msg` 形状与 FastAPI 原生校验一致。"""
    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail=[{"loc": [issue.field], "msg": issue.message} for issue in issues],
    )


def _raise_config_unavailable(exc: ConfigStateError):
    """配置文件损坏/读取失败/锁超时：统一 503，绝不误报为空配置。"""
    raise HTTPException(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        f"MCP 配置文件不可用：{exc}",
    )


def _invalid_reason(name: str) -> str:
    """文件里存在但校验不通过的原因；不存在/其实合法时返回空串。

    🔴 文件损坏时抛 ConfigStateError，调用方负责统一映射 503；
       不能把损坏配置误判成“不存在”。
    """
    items = get_store().load_raw_checked()
    for raw in items:
        if not isinstance(raw, dict) or raw.get("name") != name:
            continue
        result = validate_mcp_server(raw)
        if result.valid:
            return ""
        issue = result.issues[0]
        return f"配置无效：{issue.field} {issue.message}"
    return ""


def _store_invalid_views(reg) -> list[dict]:
    """把"存在但校验不通过"的配置也展示出来。

    🔴 不能静默丢掉：运维以为配了，页面却什么都没有，只能去翻日志。
    🔴 只展示原因，不展示 command / url / args / env 原文。
    """
    items = get_store().load_raw_checked()
    views: list[dict] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        name = raw.get("name")
        if not isinstance(name, str) or not name or reg.config(name) is not None:
            continue
        result = validate_mcp_server(raw)
        if result.valid:
            continue
        issue = result.issues[0]
        transport = str(raw.get("transport") or "unknown").strip().lower()
        if transport not in {McpTransportType.STDIO.value, McpTransportType.HTTP.value}:
            transport = McpTransportType.UNKNOWN.value
        views.append({
            "id": name, "name": name, "description": None,
            "transport": transport, "enabled": False,
            "command": None, "url": None, "source": "file", "auth_type": "none",
            "status": ServerStatus.INVALID.value, "tool_count": None,
            "updated_at": None, "latency_ms": None,
            "error": f"配置无效：{issue.field} {issue.message}",
        })
    return views


def _server_view(name: str) -> dict:
    """把一个 Server 的**当前缓存状态**投影成对外视图（不触发连接）。"""
    reg = _registry()
    config = reg.config(name)
    if config is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"MCP Server 不存在：{name}")

    client = reg.client(name)
    last_error = reg.last_error(name)

    if reg.is_connecting(name) and client is None:
        # 握手进行中：既不是"未连接"，也不是"失败"
        server_status = ServerStatus.CONNECTING
        tool_count = None
        last_error = ""
    elif client is not None:
        server_status = ServerStatus.CONNECTED
        # 连接上了但还没做过 tools/list 时，工具数是"未知"而不是 0
        tools = client.tools
        tool_count = len(tools) if tools else None
    elif not config.enabled:
        # 已禁用：既不主动连接，也不把上次的失败原因挂在当前状态上
        server_status = ServerStatus.DISCONNECTED
        tool_count = None
        last_error = ""
    elif last_error:
        server_status = ServerStatus.ERROR
        tool_count = None
    else:
        server_status = ServerStatus.DISCONNECTED
        tool_count = None

    view = server_to_public(
        config,
        status=server_status,
        tool_count=tool_count,
        latency_ms=reg.latency_ms(name) if client is not None else None,
        error=_error_text(last_error) or None,
        source=reg.source(name) or None,
    )
    # 绝对路径不外泄（见 _safe_command）
    view["command"] = _safe_command(view.get("command"))
    return view


@router.get("/permissions", summary="查询当前用户的 MCP / Skill 管理权限")
async def get_management_permissions(current_user: CurrentUser) -> dict[str, bool]:
    """给前端展示用：只返回布尔结果，不暴露管理员 ID 名单。

    🔴 这不是安全边界：真正的管理接口仍然各自依赖 `AdminUser`。
    """
    return {"can_manage": bool(current_user.is_active and current_user.is_admin)}


@router.get("/servers", response_model=McpServerListOut, summary="MCP Server 列表")
async def list_servers(current_user: AdminUser):
    """列出全部已配置的 Server 及其**当前**状态（不主动连接）。"""
    reg = _registry()
    items = [_server_view(name) for name in reg.names()]
    try:
        items.extend(_store_invalid_views(reg))
    except ConfigStateError as exc:
        _raise_config_unavailable(exc)
    items.sort(key=lambda item: item["name"])

    total = len(items)
    connected = sum(1 for item in items if item["status"] == ServerStatus.CONNECTED.value)
    tool_total = sum(item["tool_count"] or 0 for item in items)
    return McpServerListOut(
        items=[McpServerOut(**item) for item in items],
        summary={"total": total, "connected": connected, "tool_count": tool_total},
    )


@router.post(
    "/servers",
    response_model=McpServerOut,
    status_code=status.HTTP_201_CREATED,
    summary="新增 MCP Server",
)
async def create_server(current_user: AdminUser, payload: McpServerCreate):
    """新增一个 Server 配置。**只登记，不连接**。

    顺序（任何一步失败都不落盘、不注册）：
        字段校验 -> 名称冲突 -> 来源安全（SSRF / STDIO 白名单）-> 写文件 -> 注册

    🔴 添加成功 ≠ 连接成功：返回 201 时状态是 `disconnected`，
       连接要显式调用 `/connect` 或 `/test`。
    """
    reg = _registry()
    store = get_store()

    raw = payload.model_dump(exclude_none=True)
    result = validate_mcp_server(raw)
    if not result.valid:
        _raise_invalid(result.issues)
    assert result.value is not None
    config = result.value

    try:
        file_exists = store.exists(config.name)
    except ConfigStateError as exc:
        _raise_config_unavailable(exc)
    if reg.config(config.name) is not None or file_exists:
        raise HTTPException(
            status.HTTP_409_CONFLICT, f"MCP Server 已存在：{config.name}")

    if config.transport is McpTransportType.STDIO:
        reason = check_stdio_allowed(config.command or "", config.args)
        if reason is not None:
            _raise_invalid([ValidationIssue("command", "stdio_not_allowed", reason)])
    elif config.transport is McpTransportType.HTTP:
        # 🔴 添加时校验目标地址；连接时还会再查一次（DNS 可重绑定）
        reason = await check_url_target(config.url or "")
        if reason is not None:
            _raise_invalid([ValidationIssue("url", "url_forbidden", reason)])

    try:
        await store.add(raw)
    except ConfigStateError as exc:
        _raise_config_unavailable(exc)
    except ConfigStoreError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc))

    # 先落盘再注册：注册是纯内存操作，失败概率极低；万一失败要回滚文件
    try:
        reg.register(config, source="file")
    except Exception:  # noqa: BLE001 - 理论上不会发生
        await store.remove(config.name)
        raise

    return McpServerOut(**_server_view(config.name))


@router.get("/servers/{name}", response_model=McpServerOut, summary="MCP Server 详情")
async def get_server(name: str, current_user: AdminUser):
    reg = _registry()
    if reg.config(name) is None:
        try:
            invalid = [item for item in _store_invalid_views(reg) if item["name"] == name]
        except ConfigStateError as exc:
            _raise_config_unavailable(exc)
        if invalid:
            return McpServerOut(**invalid[0])
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"MCP Server 不存在：{name}")
    return McpServerOut(**_server_view(name))


@router.post("/servers/{name}/connect", response_model=McpTestOut, summary="连接 MCP Server")
async def connect_server(name: str, current_user: AdminUser):
    """建立连接并完成握手（复用已有连接）。

    🔴 连接失败返回 200 + `status=error` + 可展示原因，
       与 `/test` 语义一致；前端据 status 判断，不靠 HTTP 状态码猜。
    """
    reg = _registry()
    config = reg.config(name)
    if config is None:
        try:
            reason = _invalid_reason(name)
        except ConfigStateError as exc:
            _raise_config_unavailable(exc)
        if reason:
            raise HTTPException(status.HTTP_409_CONFLICT, reason)
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"MCP Server 不存在：{name}")

    checked_at = datetime.now().isoformat(timespec="seconds")
    if not config.enabled:
        return McpTestOut(
            status=ServerStatus.DISCONNECTED.value,
            latency_ms=None,
            message="该 Server 已被禁用，请先启用后再连接",
            checked_at=checked_at,
        )

    # 🔴 会话失效后必须由管理员显式重连：这里清掉 EXPIRED 才允许新建 Session
    await reg.reset_session(name)
    client = await reg.get(name)
    if client is None:
        return McpTestOut(
            status=ServerStatus.ERROR.value,
            latency_ms=None,
            message=_error_text(reg.last_error(name)) or "连接失败",
            checked_at=checked_at,
        )

    try:
        await client.list_tools()
    except Exception:  # noqa: BLE001 - 握手成功但发现失败，仍算 connected
        pass

    return McpTestOut(
        status=ServerStatus.CONNECTED.value,
        latency_ms=reg.latency_ms(name),
        message="连接成功",
        checked_at=checked_at,
    )


@router.post("/servers/{name}/disconnect", response_model=McpTestOut, summary="断开 MCP Server")
async def disconnect_server(name: str, current_user: AdminUser):
    """关闭连接，保留配置。"""
    reg = _registry()
    if reg.config(name) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"MCP Server 不存在：{name}")

    checked_at = datetime.now().isoformat(timespec="seconds")
    try:
        closed = await reg.disconnect(name)
    except McpServerBusyError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc))

    message = "已断开连接" if closed else "当前没有活动连接"
    if reg.cleanup_failed(name):
        message = "已停止调用，但底层连接清理失败；该 Server 不会重新开放"
    return McpTestOut(
        status=ServerStatus.DISCONNECTED.value,
        latency_ms=None,
        message=message,
        checked_at=checked_at,
    )


@router.post("/servers/{name}/test", response_model=McpTestOut, summary="测试 MCP Server 连接")
async def test_server(name: str, current_user: AdminUser):
    """真的连一次（或复用已有连接），并顺手做一次工具发现。

    🔴 只做握手 + tools/list，**不执行任何工具**。
    """
    reg = _registry()
    config = reg.config(name)
    if config is None:
        try:
            reason = _invalid_reason(name)
        except ConfigStateError as exc:
            _raise_config_unavailable(exc)
        if reason:
            raise HTTPException(status.HTTP_409_CONFLICT, reason)
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"MCP Server 不存在：{name}")

    checked_at = datetime.now().isoformat(timespec="seconds")
    if not config.enabled:
        return McpTestOut(
            status=ServerStatus.DISCONNECTED.value,
            latency_ms=None,
            message="该 Server 已被禁用，请先启用后再连接",
            checked_at=checked_at,
        )

    # 🔴 与 /connect 一致：只有管理员显式操作才清除 EXPIRED 并新建 Session
    await reg.reset_session(name)
    client = await reg.get(name)

    if client is None:
        return McpTestOut(
            status=ServerStatus.ERROR.value,
            latency_ms=None,
            message=_error_text(reg.last_error(name)) or "连接失败",
            checked_at=checked_at,
        )

    # 连接成功：再拉一次工具，让 tool_count 有真实值
    try:
        await client.list_tools()
    except Exception:  # noqa: BLE001 - 握手成功但发现失败，仍算 connected
        pass

    return McpTestOut(
        status=ServerStatus.CONNECTED.value,
        latency_ms=reg.latency_ms(name),
        message="连接成功",
        checked_at=checked_at,
    )


@router.get("/servers/{name}/tools", response_model=McpToolListOut, summary="MCP Server 工具列表")
async def list_server_tools(name: str, current_user: AdminUser):
    """取某个 Server 的工具列表（懒连接 + 真实 tools/list）。

    🔴 权限结论来自 `decide_tool_policy`（本地策略），**不看** Server 自报的 annotations。
    🔴 这里只列工具，不调用工具。
    """
    reg = _registry()
    config = reg.config(name)
    if config is None:
        try:
            reason = _invalid_reason(name)
        except ConfigStateError as exc:
            _raise_config_unavailable(exc)
        if reason:
            raise HTTPException(status.HTTP_409_CONFLICT, reason)
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"MCP Server 不存在：{name}")
    if not config.enabled:
        raise HTTPException(status.HTTP_409_CONFLICT, "该 MCP Server 已被禁用")

    client = await reg.get(name)
    if client is None:
        # 连不上是"服务不可用"，不是"没有工具" —— 必须让前端显示失败而不是空列表
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            _error_text(reg.last_error(name)) or "连接 MCP Server 失败",
        )

    discovery = await client.list_tools()
    policy = reg.policy(name)

    items = []
    for descriptor in discovery.tools:
        decision = decide_tool_policy(descriptor, policy)
        items.append(McpToolOut(**tool_to_public(descriptor, decision=decision)))

    return McpToolListOut(items=items)


@router.delete(
    "/servers/{name}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除 MCP Server 配置",
)
async def delete_server(name: str, current_user: AdminUser):
    """删除一个**动态配置**的 Server：先持久化删除，再清理运行时。

    顺序：
        进入 DELETING（拒绝新连接/新调用）-> 删除文件配置 -> 关闭 Client
        -> 从 Registry 移除。
    持久化失败会回滚 DELETING，内存配置不丢；
    持久化成功但 Client 关闭失败会返回 500，配置不会在重启后回来，
    且 Registry 保留不可调用的清理失败记录。
    🔴 `MCP_SERVERS_JSON` 里的 Server 不允许在这里删除。
    """
    reg = _registry()
    store = get_store()

    config = reg.config(name)
    try:
        in_file = store.exists(name)
    except ConfigStateError as exc:
        _raise_config_unavailable(exc)
    if config is None and not in_file:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"MCP Server 不存在：{name}")

    if config is not None and reg.source(name) == "env":
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "该 Server 来自环境变量 MCP_SERVERS_JSON，只能由运维删除配置后重启服务",
        )

    # 纯文件项（如“存在但校验失败”的管理页展示项）没有运行时生命周期，
    # 直接走持久化删除。
    if config is None:
        try:
            removed = await store.remove(name)
        except ConfigStateError as exc:
            _raise_config_unavailable(exc)
        except ConfigStoreError as exc:
            raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(exc))
        if not removed:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"MCP Server 不存在：{name}")
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    try:
        await reg.begin_delete(name)
    except McpServerBusyError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc))
    except McpConnectionError as exc:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc))

    try:
        removed = await store.remove(name)
    except ConfigStateError as exc:
        await reg.abort_delete(name)
        _raise_config_unavailable(exc)
    except ConfigStoreError as exc:
        await reg.abort_delete(name)
        raise HTTPException(status.HTTP_500_INTERNAL_SERVER_ERROR, str(exc))

    if not removed:
        await reg.abort_delete(name)
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"MCP Server 不存在：{name}")

    cleaned = await reg.complete_delete(name)
    if not cleaned:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "MCP 配置已删除，但运行时 Client 清理失败；该 Server 不会再被调用",
        )

    return Response(status_code=status.HTTP_204_NO_CONTENT)
