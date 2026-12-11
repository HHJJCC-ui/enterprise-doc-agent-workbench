/**
 * MCP 管理 API 服务层。
 *
 * 🔴 前端只跟自己的后端说话：
 *    - 浏览器里绝不建立 STDIO 连接、绝不直连任何 MCP Server；
 *    - 真正的连接、握手、工具调用全部由后端负责。
 *
 * 🔴 Mock 与真实调用严格分离：
 *    - 只有 `VITE_AGENT_EXTENSIONS_MOCK=true` 才走演示数据；
 *    - 真实模式请求失败会原样抛出 ApiError，**绝不回退到 Mock**。
 *
 * 所有返回值都经过 `utils/extensions.js` 的归一化：
 * 后端字段缺失时得到 `unknown` / `null`，不会被猜成「已连接」。
 */
import { ApiError, request } from "./client.js";
import {
  MOCK_ENABLED,
  mockGetMcpServer,
  mockGetMcpTool,
  mockListMcpServers,
  mockListMcpTools,
  mockTestMcpServer,
} from "./extensionsMock.js";
import {
  normalizeMcpServer,
  normalizeMcpServerList,
  normalizeMcpTool,
  normalizeMcpToolList,
} from "@/utils/extensions.js";

const BASE = "/api/v1/mcp";

/** 把 mock 抛出的普通 Error 收敛成 ApiError，保证页面只有一种错误类型。 */
async function mockCall(fn, ...args) {
  try {
    return { data: await fn(...args), mock: true };
  } catch (err) {
    if (err instanceof ApiError) throw err;
    throw new ApiError(err && err.message ? err.message : "演示数据调用失败", {
      status: (err && err.status) || 0,
      statusText: "MOCK",
    });
  }
}

/** 写操作在演示模式下没有真实后端，必须明确失败，不能假装成功。 */
function rejectMockWrite(action) {
  throw new ApiError(`演示模式（VITE_AGENT_EXTENSIONS_MOCK=true）不支持${action}`, {
    status: 0,
    statusText: "MOCK",
  });
}

/** 连接/测试接口的同一份归一化。 */
function normalizeTestResult(raw) {
  const r = raw && typeof raw === "object" ? raw : {};
  return {
    status: r.status ?? r.connection_status ?? "",
    // 注意：Number(null) === 0，必须显式挡掉空值，否则「没给」会变成「0 ms」
    latencyMs:
      r.latency_ms === null || r.latency_ms === undefined || r.latency_ms === ""
        ? null
        : Number.isFinite(Number(r.latency_ms))
          ? Number(r.latency_ms)
          : null,
    message: r.message ? String(r.message) : "",
    checkedAt: r.checked_at ? String(r.checked_at) : "",
  };
}

export const mcpApi = {
  /**
   * GET /api/v1/mcp/permissions → {can_manage: boolean}
   * 🔴 只用于前端隐藏/禁用管理入口；真正的权限在后端每个管理接口校验。
   */
  async getPermissions(opts) {
    if (MOCK_ENABLED) return { data: { can_manage: true }, mock: true };
    return request("GET", `${BASE}/permissions`, undefined, opts);
  },

  /** GET /api/v1/mcp/servers → {items: McpServer[], summary?: {total, connected, tool_count}} */
  async listServers(opts) {
    if (MOCK_ENABLED) {
      const res = await mockCall(mockListMcpServers);
      return { ...res, data: normalizeMcpServerList(res.data) };
    }
    const res = await request("GET", `${BASE}/servers`, undefined, opts);
    return { ...res, data: normalizeMcpServerList(res.data) };
  },

  /** GET /api/v1/mcp/servers/{id} → McpServer */
  async getServer(id, opts) {
    const path = `${BASE}/servers/${encodeURIComponent(id)}`;
    if (MOCK_ENABLED) {
      const res = await mockCall(mockGetMcpServer, id);
      return { ...res, data: normalizeMcpServer(res.data) };
    }
    const res = await request("GET", path, undefined, opts);
    return { ...res, data: normalizeMcpServer(res.data) };
  },

  /**
   * POST /api/v1/mcp/servers → 201 McpServer
   * 🔴 只登记配置，不代表连接成功；返回里的 status 通常是 disconnected。
   */
  async createServer(payload, opts) {
    if (MOCK_ENABLED) rejectMockWrite("新增 MCP Server");
    const res = await request("POST", `${BASE}/servers`, payload, opts);
    return { ...res, data: normalizeMcpServer(res.data) };
  },

  /** DELETE /api/v1/mcp/servers/{id} → 204 */
  async deleteServer(id, opts) {
    if (MOCK_ENABLED) rejectMockWrite("删除 MCP Server");
    return request("DELETE", `${BASE}/servers/${encodeURIComponent(id)}`, undefined, opts);
  },

  /** POST /api/v1/mcp/servers/{id}/connect → {status, latency_ms, message, checked_at} */
  async connectServer(id, opts) {
    const path = `${BASE}/servers/${encodeURIComponent(id)}/connect`;
    if (MOCK_ENABLED) {
      const res = await mockCall(mockTestMcpServer, id);
      return { ...res, data: normalizeTestResult(res.data) };
    }
    const res = await request("POST", path, undefined, { timeout: 30000, ...opts });
    return { ...res, data: normalizeTestResult(res.data) };
  },

  /** POST /api/v1/mcp/servers/{id}/disconnect → {status: "disconnected", ...} */
  async disconnectServer(id, opts) {
    const path = `${BASE}/servers/${encodeURIComponent(id)}/disconnect`;
    if (MOCK_ENABLED) {
      return {
        data: { status: "disconnected", latencyMs: null, message: "演示模式", checkedAt: "" },
        mock: true,
      };
    }
    const res = await request("POST", path, undefined, { timeout: 15000, ...opts });
    return { ...res, data: normalizeTestResult(res.data) };
  },

  /** POST /api/v1/mcp/servers/{id}/test → {status, latency_ms, message, checked_at} */
  async testConnection(id, opts) {
    const path = `${BASE}/servers/${encodeURIComponent(id)}/test`;
    if (MOCK_ENABLED) {
      const res = await mockCall(mockTestMcpServer, id);
      return { ...res, data: normalizeTestResult(res.data) };
    }
    const res = await request("POST", path, undefined, { timeout: 20000, ...opts });
    return { ...res, data: normalizeTestResult(res.data) };
  },

  /** GET /api/v1/mcp/servers/{id}/tools → {items: McpTool[]} */
  async listServerTools(id, opts) {
    const path = `${BASE}/servers/${encodeURIComponent(id)}/tools`;
    if (MOCK_ENABLED) {
      const res = await mockCall(mockListMcpTools, id);
      return { ...res, data: normalizeMcpToolList(res.data) };
    }
    const res = await request("GET", path, undefined, opts);
    return { ...res, data: normalizeMcpToolList(res.data) };
  },

  /** GET /api/v1/mcp/tools/{toolId} → McpTool */
  async getTool(toolId, opts) {
    const path = `${BASE}/tools/${encodeURIComponent(toolId)}`;
    if (MOCK_ENABLED) {
      const res = await mockCall(mockGetMcpTool, toolId);
      return { ...res, data: normalizeMcpTool(res.data) };
    }
    const res = await request("GET", path, undefined, opts);
    return { ...res, data: normalizeMcpTool(res.data) };
  },
};

export default mcpApi;
