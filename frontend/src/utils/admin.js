/**
 * 管理员中心纯逻辑：身份判断、用户归一化、操作可用性。
 *
 * 🔴 这里的所有判断只用于界面展示；真正的权限与“最后一个管理员”保护
 *    全部在后端事务中完成。
 *
 * 操作语义（与后端严格对齐）：
 *   - 停用     = DELETE /users/{id}        （is_active=false，可恢复）
 *   - 恢复     = POST   /users/{id}/restore（is_active=true）
 *   - 永久删除 = DELETE /users/{id}/permanent（物理删除，不可恢复）
 */

export function isAdminUser(user) {
  return Boolean(user && user.is_admin === true && user.is_active !== false);
}

export function normalizeAdminUser(raw) {
  const r = raw && typeof raw === "object" ? raw : {};
  return {
    id: r.id ?? null,
    username: r.username ? String(r.username) : "",
    isAdmin: r.is_admin === true,
    isActive: r.is_active !== false,
    createdAt: r.created_at ? String(r.created_at) : "",
  };
}

/**
 * 某个目标用户可执行的操作。
 *
 * @param {object|null} currentUser 当前登录用户
 * @param {object|null} target 目标用户（normalizeAdminUser 后的结构）
 * @param {number|null} activeAdmins 当前有效管理员数量（来自后端 summary）
 */
export function userActionState(currentUser, target, activeAdmins = null) {
  if (!target) {
    return {
      canGrant: false, canRevoke: false, canDeactivate: false,
      canRestore: false, canPermanentDelete: false, reason: "",
    };
  }

  const isSelf = Boolean(currentUser && currentUser.id === target.id);
  const isLastAdmin = target.isAdmin === true && activeAdmins === 1;
  let reason = "";
  if (isSelf) reason = "不能操作自己";
  else if (isLastAdmin) reason = "系统必须至少保留一个有效管理员";

  if (!target.isActive) {
    // 已停用：可恢复；永久删除不需要是有效管理员，因此不受 last-admin 限制
    return {
      canGrant: false,
      canRevoke: false,
      canDeactivate: false,
      canRestore: !isSelf,
      canPermanentDelete: !isSelf && !isLastAdmin,
      reason: isSelf ? reason : "",
    };
  }

  return {
    canGrant: !target.isAdmin,
    canRevoke: target.isAdmin && !isSelf && !isLastAdmin,
    canDeactivate: !isSelf && !isLastAdmin,
    canRestore: false,
    canPermanentDelete: !isSelf && !isLastAdmin,
    reason,
  };
}

/** 账号状态：与后端的 is_active 语义一致，不把停用说成“逻辑删除”。 */
export function userStatusLabel(isActive) {
  return isActive ? "正常使用" : "已停用";
}

export function userRoleLabel(isAdmin) {
  return isAdmin ? "管理员" : "普通用户";
}

/** 永久删除二次确认：用户名必须与目标完全一致（区分大小写）。 */
export function matchesDeleteUsername(input, username) {
  if (typeof input !== "string" || typeof username !== "string") return false;
  return input === username;
}

/**
 * 是否允许提交确认操作。
 * 把“防重复提交”从组件里抽成纯函数，便于无框架测试：
 *   - busy 时一律禁止（删除过程中重复点击无效）
 *   - 永久删除必须用户名完全一致
 */
export function canRunConfirm({ kind, user, busy, deleteUsername }) {
  if (!user || busy) return false;
  if (kind === "permanent") return matchesDeleteUsername(deleteUsername, user.username);
  return true;
}
