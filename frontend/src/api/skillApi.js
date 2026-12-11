/**
 * Skill 管理 API 服务层。
 *
 * Skill 是「Agent 可使用的任务能力」，由后端的 Skill Loader 从磁盘加载 SKILL.md。
 * 前端只负责展示与选择，不解析 SKILL.md、不执行任何 Skill。
 *
 * 🔴 搜索在前端完成（见 utils/extensions.js#filterSkills），不新增后端搜索接口。
 * 🔴 后端只返回摘要时，详情页只展示摘要，**不编造正文**。
 */
import { ApiError, request } from "./client.js";
import {
  MOCK_ENABLED,
  mockGetSkill,
  mockGetSkillContent,
  mockListSkills,
} from "./extensionsMock.js";
import { normalizeSkill, normalizeSkillList } from "@/utils/extensions.js";

const BASE = "/api/v1/skills";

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

export const skillApi = {
  /** GET /api/v1/skills → {items: SkillSummary[]} */
  async listSkills(opts) {
    if (MOCK_ENABLED) {
      const res = await mockCall(mockListSkills);
      return { ...res, data: normalizeSkillList(res.data) };
    }
    const res = await request("GET", BASE, undefined, opts);
    return { ...res, data: normalizeSkillList(res.data) };
  },

  /**
   * POST /api/v1/skills  multipart/form-data，字段名 file
   * → 201 SkillDetail（含后端回读的正文）
   *
   * 🔴 上传成功 ≠ 校验通过：后端会解析 frontmatter、校验名称并回读，
   *    失败返回 409 / 413 / 422，错误信息可直接展示。
   */
  async uploadSkill(file, opts) {
    if (MOCK_ENABLED) rejectMockWrite("上传 Skill");
    const fd = new FormData();
    fd.append("file", file);
    return request("POST", BASE, fd, { timeout: 60000, ...opts });
  },

  /** DELETE /api/v1/skills/{name} → 204 */
  async deleteSkill(name, opts) {
    if (MOCK_ENABLED) rejectMockWrite("删除 Skill");
    return request("DELETE", `${BASE}/${encodeURIComponent(name)}`, undefined, opts);
  },

  /** GET /api/v1/skills/{name} → SkillDetail */
  async getSkill(name, opts) {
    const path = `${BASE}/${encodeURIComponent(name)}`;
    if (MOCK_ENABLED) {
      const res = await mockCall(mockGetSkill, name);
      return { ...res, data: normalizeSkill(res.data) };
    }
    const res = await request("GET", path, undefined, opts);
    return { ...res, data: normalizeSkill(res.data) };
  },

  /**
   * GET /api/v1/skills/{name}/content → {name, content}
   * 单独一个接口是为了：列表页不拉全文（几十个 Skill 会很大），
   * 只有打开详情时才取 SKILL.md 原文。
   */
  async getSkillContent(name, opts) {
    const path = `${BASE}/${encodeURIComponent(name)}/content`;
    if (MOCK_ENABLED) {
      const res = await mockCall(mockGetSkillContent, name);
      return { ...res, data: { name: String(res.data.name || name), content: String(res.data.content || "") } };
    }
    const res = await request("GET", path, undefined, opts);
    const d = res.data && typeof res.data === "object" ? res.data : {};
    return { ...res, data: { name: String(d.name || name), content: String(d.content || "") } };
  },
};

export default skillApi;
