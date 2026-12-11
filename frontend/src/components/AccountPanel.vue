<script setup>
/**
 * 设置页 · 账户信息（纯只读 + 事件转发）。
 *
 * 🔴 UserRead 只有 id / username / created_at 三个字段（见 backend/app/schemas/user.py），
 *    后端也没有资料编辑 / 修改密码接口 → 这里绝不放输入框、编辑或改密按钮。
 * 🔴 用户信息来自 useAuth 的 currentUser（GET /api/v1/auth/me），不伪造邮箱/手机/头像。
 *    头像只是用户名首字母的视觉派生，不是后端头像字段。
 */
import AppIcon from "@/components/AppIcon.vue";
import BaseButton from "@/components/BaseButton.vue";
import EmptyState from "@/components/EmptyState.vue";
import LoadingState from "@/components/LoadingState.vue";
import StatusBadge from "@/components/StatusBadge.vue";
import { authReady } from "@/composables/useAuth";
import { formatDateTime } from "@/utils/format";

defineProps({
  user: { type: Object, default: null },
  refreshing: { type: Boolean, default: false },
});
defineEmits(["refresh", "logout"]);
</script>

<template>
  <div class="ap">
    <LoadingState v-if="!authReady" skeleton :rows="3" title="正在确认登录状态…" />

    <EmptyState
      v-else-if="!user"
      icon="user"
      title="当前未登录"
      desc="没有有效的本地令牌，请登录后查看账户信息。"
    >
      <template #actions>
        <BaseButton size="sm" variant="primary" icon="refresh" @click="$emit('refresh')">重新加载</BaseButton>
        <RouterLink class="btn sm" :to="{ name: 'login' }">去登录</RouterLink>
      </template>
    </EmptyState>

    <template v-else>
      <div class="ap-identity">
        <div class="ap-avatar" aria-hidden="true">{{ String(user.username || "?").slice(0, 1).toUpperCase() }}</div>
        <div class="ap-identity-main">
          <strong :title="user.username">{{ user.username || "—" }}</strong>
          <span class="mono">用户 ID #{{ user.id }}</span>
        </div>
        <StatusBadge
          :tone="user.is_active === false ? 'bad' : 'ok'"
          :label="user.is_active === false ? '已停用' : '已登录'"
          dot
        />
      </div>

      <div class="ap-grid">
        <div class="ap-cell"><span>用户名</span><strong :title="user.username">{{ user.username || "—" }}</strong></div>
        <div class="ap-cell"><span>用户 ID</span><strong class="mono">#{{ user.id }}</strong></div>
        <div class="ap-cell"><span>注册时间</span><strong>{{ formatDateTime(user.created_at) }}</strong></div>
        <div class="ap-cell">
          <span>权限</span>
          <strong>{{ user.is_admin ? "管理员" : "普通用户" }}</strong>
        </div>
        <div class="ap-cell">
          <span>账号状态</span>
          <strong>{{ user.is_active === false ? "已停用（逻辑删除）" : "正常" }}</strong>
        </div>
        <div class="ap-cell"><span>身份来源</span><strong class="mono ap-src">GET /api/v1/auth/me</strong></div>
      </div>

      <div class="ap-readonly">
        <AppIcon name="info" :size="15" />
        <span>账户资料由认证接口返回，仅提供 <code>id / username / is_admin / is_active / created_at</code>。当前系统没有资料编辑或密码修改接口，因此这里只做只读展示。</span>
      </div>

      <div class="ap-actions">
        <BaseButton icon="refresh" :loading="refreshing" @click="$emit('refresh')">刷新账户信息</BaseButton>
        <BaseButton variant="danger" icon="log-out" @click="$emit('logout')">退出登录</BaseButton>
      </div>

      <div class="ap-note">
        <AppIcon name="shield" :size="15" />
        <span>退出登录只清除本地令牌。后端使用无状态 JWT，没有「注销」接口，令牌在过期前依然有效。</span>
      </div>
    </template>
  </div>
</template>

<style scoped>
.ap-identity { display: flex; align-items: center; gap: var(--space-3); min-width: 0; }
.ap-avatar {
  width: 48px; height: 48px; flex: 0 0 auto;
  display: grid; place-items: center;
  border-radius: var(--radius-md);
  background: var(--brand-soft); border: 1px solid var(--brand-border); color: var(--brand-ink);
  font-size: var(--fs-18); font-weight: 650;
}
.ap-identity-main { flex: 1 1 auto; min-width: 0; display: flex; flex-direction: column; gap: 3px; }
.ap-identity-main strong { font-size: var(--fs-16); font-weight: 650; color: var(--text-strong); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ap-identity-main span { font-size: var(--fs-11); color: var(--faint); }

.ap-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: var(--space-3); margin-top: var(--space-5); }
.ap-cell {
  display: grid; gap: 4px; min-width: 0;
  padding: var(--space-3);
  border: 1px solid var(--border-subtle); border-radius: var(--radius-sm);
  background: var(--surface-2);
}
.ap-cell > span { font-size: var(--fs-11); color: var(--faint); }
.ap-cell > strong { font-size: var(--fs-13); font-weight: 600; color: var(--text); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ap-cell .ap-src { font-size: var(--fs-11); color: var(--brand-ink); }

.ap-readonly, .ap-note {
  display: flex; align-items: flex-start; gap: var(--space-2);
  margin-top: var(--space-4); padding: var(--space-3);
  border: 1px solid var(--info-border); border-radius: var(--radius-sm);
  background: var(--info-soft); color: var(--info);
  font-size: var(--fs-12); line-height: 1.7;
}
.ap-readonly svg, .ap-note svg { flex: 0 0 auto; margin-top: 2px; }
.ap-readonly code { font-family: var(--mono); font-size: var(--fs-11); }
.ap-note { border-color: var(--border); background: var(--surface-2); color: var(--muted); }

.ap-actions { display: flex; gap: var(--space-2); flex-wrap: wrap; margin-top: var(--space-5); }

@media (max-width: 700px) {
  .ap-grid { grid-template-columns: minmax(0, 1fr); }
  .ap-actions { width: 100%; }
  .ap-actions :deep(.btn) { flex: 1 1 140px; min-height: 40px; }
}
</style>
