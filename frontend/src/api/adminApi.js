/**
 * 管理员中心 API。
 *
 * 🔴 所有写操作都由后端重新验证数据库 is_admin；
 *    前端不缓存“我是管理员”作为授权依据。
 */
import { request } from "./client.js";

const BASE = "/api/v1/admin";

export const adminApi = {
  /** GET /api/v1/admin/users?page=&page_size= */
  async listUsers({ page = 1, pageSize = 20 } = {}, opts) {
    const query = `?page=${encodeURIComponent(page)}&page_size=${encodeURIComponent(pageSize)}`;
    return request("GET", `${BASE}/users${query}`, undefined, opts);
  },

  /** PATCH /api/v1/admin/users/{id}/admin body: {is_admin} */
  async setAdmin(userId, isAdmin, opts) {
    return request(
      "PATCH",
      `${BASE}/users/${encodeURIComponent(userId)}/admin`,
      { is_admin: Boolean(isAdmin) },
      opts
    );
  },

  /** DELETE /api/v1/admin/users/{id}（停用，可恢复） */
  async deactivateUser(userId, opts) {
    return request("DELETE", `${BASE}/users/${encodeURIComponent(userId)}`, undefined, opts);
  },

  /** 兼容旧调用名：实际语义是停用，不是永久删除 */
  async deleteUser(userId, opts) {
    return this.deactivateUser(userId, opts);
  },

  /** POST /api/v1/admin/users/{id}/restore（恢复停用账号） */
  async restoreUser(userId, opts) {
    return request("POST", `${BASE}/users/${encodeURIComponent(userId)}/restore`, undefined, opts);
  },

  /** GET /api/v1/admin/users/{id}/deletion-preview（只读影响预览） */
  async deletionPreview(userId, opts) {
    return request("GET", `${BASE}/users/${encodeURIComponent(userId)}/deletion-preview`, undefined, opts);
  },

  /** DELETE /api/v1/admin/users/{id}/permanent（永久删除，不可恢复） */
  async permanentDeleteUser(userId, opts) {
    return request("DELETE", `${BASE}/users/${encodeURIComponent(userId)}/permanent`, undefined, opts);
  },
};
