<script setup>
/**
 * 管理员中心：用户列表、授予/撤销管理员、停用、恢复、永久删除。
 *
 * 🔴 前端只负责展示、二次确认与用户名校验；
 *    权限、“最后一个管理员”保护、真实清理都在后端事务中完成。
 * 🔴 永久删除必须二次确认 + 输入用户名完全一致；展示只读影响预览。
 */
import { computed, onMounted, ref } from "vue";

import AppIcon from "@/components/AppIcon.vue";
import BaseButton from "@/components/BaseButton.vue";
import BaseDialog from "@/components/BaseDialog.vue";
import BaseInput from "@/components/BaseInput.vue";
import EmptyState from "@/components/EmptyState.vue";
import LoadingState from "@/components/LoadingState.vue";
import PageHeader from "@/components/PageHeader.vue";
import StatusBadge from "@/components/StatusBadge.vue";
import { adminApi } from "@/api/adminApi.js";
import { currentUser } from "@/composables/useAuth.js";
import { toast } from "@/composables/useToast.js";
import {
  canRunConfirm,
  isAdminUser,
  matchesDeleteUsername,
  normalizeAdminUser,
  userActionState,
  userRoleLabel,
  userStatusLabel,
} from "@/utils/admin.js";
import { formatDateTime } from "@/utils/format.js";

const users = ref([]);
const summary = ref({ total: 0, active: 0, admins: 0, inactive: 0 });
const total = ref(0);
const page = ref(1);
const pageSize = 20;
const loading = ref(true);
const error = ref("");

// confirm: { kind: grant|revoke|deactivate|restore|permanent, user }
const confirm = ref(null);
const confirmBusy = ref(false);
const confirmError = ref("");

// 永久删除二次确认
const deleteUsername = ref("");
const preview = ref(null);
const previewLoading = ref(false);

const canManage = computed(() => isAdminUser(currentUser.value));
const canPrev = computed(() => page.value > 1);
const canNext = computed(() => page.value * pageSize < total.value);

// 预览字段名中文映射（纯展示常量）
const previewLabels = {
  documents: "文档",
  conversations: "对话",
  agent_requests: "Agent 运行记录",
  thread_execution: "会话占用记录",
  checkpoints: "Checkpoint 记录",
  vectors: "向量记录",
  files: "专属文件",
  redis_keys: "Redis 键",
};

const deleteNameMatches = computed(
  () => !!confirm.value && matchesDeleteUsername(deleteUsername.value, confirm.value.user.username)
);

const confirmTitle = computed(() => {
  if (!confirm.value) return "";
  return {
    grant: "设为管理员",
    revoke: "撤销管理员",
    deactivate: "停用用户",
    restore: "恢复用户",
    permanent: "永久删除用户",
  }[confirm.value.kind] || "";
});

async function load() {
  loading.value = true;
  error.value = "";
  try {
    const res = await adminApi.listUsers({ page: page.value, pageSize });
    const data = res.data || {};
    users.value = (data.items || []).map(normalizeAdminUser);
    summary.value = data.summary || summary.value;
    total.value = Number(data.total || users.value.length);
  } catch (err) {
    error.value = err && err.message ? err.message : "用户列表加载失败";
  } finally {
    loading.value = false;
  }
}

function stateOf(user) {
  return userActionState(currentUser.value, user, summary.value.admins);
}

function openConfirm(kind, user) {
  confirmError.value = "";
  deleteUsername.value = "";
  preview.value = null;
  confirm.value = { kind, user };
  if (kind === "permanent") loadPreview(user);
}

function openGrant(user) { openConfirm("grant", user); }
function openRevoke(user) { openConfirm("revoke", user); }
function openDeactivate(user) { openConfirm("deactivate", user); }
function openRestore(user) { openConfirm("restore", user); }
function openPermanent(user) { openConfirm("permanent", user); }

async function loadPreview(user) {
  previewLoading.value = true;
  try {
    const res = await adminApi.deletionPreview(user.id);
    preview.value = res.data || null;
  } catch (err) {
    // 预览失败不阻断确认框，但明确标注未知，不伪造数量
    preview.value = { error: err && err.message ? err.message : "预览加载失败", counts: null };
  } finally {
    previewLoading.value = false;
  }
}

function closeConfirm() {
  if (confirmBusy.value) return;
  confirm.value = null;
}

async function runConfirm() {
  if (!confirm.value || confirmBusy.value) return;
  const { kind, user } = confirm.value;
  if (!canRunConfirm({
    kind, user, busy: confirmBusy.value, deleteUsername: deleteUsername.value,
  })) {
    confirmError.value = kind === "permanent"
      ? "用户名不一致，请输入目标用户的完整用户名"
      : "操作进行中，请勿重复提交";
    return;
  }
  confirmBusy.value = true;
  confirmError.value = "";
  try {
    if (kind === "deactivate") {
      await adminApi.deactivateUser(user.id);
      toast("ok", "用户已停用", `${user.username} 无法登录，可随时恢复`);
    } else if (kind === "restore") {
      await adminApi.restoreUser(user.id);
      toast("ok", "用户已恢复", `${user.username} 可以重新登录`);
    } else if (kind === "permanent") {
      await adminApi.permanentDeleteUser(user.id);
      toast("ok", "用户已永久删除", `${user.username} 及其专属数据已清理`);
    } else {
      await adminApi.setAdmin(user.id, kind === "grant");
      toast("ok", kind === "grant" ? "已设为管理员" : "已撤销管理员", user.username);
    }
    confirm.value = null;
    await load();
  } catch (err) {
    confirmError.value = err && err.message ? err.message : "操作失败";
  } finally {
    confirmBusy.value = false;
  }
}

function goPage(delta) {
  page.value += delta;
  load();
}

onMounted(() => {
  if (canManage.value) load();
  else loading.value = false;
});
</script>

<template>
  <div class="admin-page">
    <PageHeader
      eyebrow="系统管理"
      title="管理中心"
      subtitle="管理注册用户与管理员权限。停用可恢复；永久删除不可恢复。"
    >
      <template #actions>
        <BaseButton icon="refresh" :loading="loading" @click="load">刷新列表</BaseButton>
      </template>
    </PageHeader>

    <div v-if="!canManage" class="error-state">
      <strong>没有管理员权限</strong>
      <span>当前账号不是有效管理员，无法查看用户管理数据。</span>
    </div>

    <template v-else>
      <div class="admin-stats">
        <div class="admin-stat">
          <span>用户总数</span><strong>{{ loading ? "—" : summary.total }}</strong>
        </div>
        <div class="admin-stat">
          <span>正常使用</span><strong>{{ loading ? "—" : summary.active }}</strong>
        </div>
        <div class="admin-stat">
          <span>管理员</span><strong>{{ loading ? "—" : summary.admins }}</strong>
        </div>
        <div class="admin-stat">
          <span>已停用</span><strong>{{ loading ? "—" : summary.inactive }}</strong>
        </div>
      </div>

      <div class="card">
        <div class="admin-card-head">
          <div>
            <strong>用户列表</strong>
            <span class="faint">共 {{ total }} 个注册账号</span>
          </div>
          <div class="admin-pager">
            <BaseButton size="sm" :disabled="!canPrev || loading" @click="goPage(-1)">上一页</BaseButton>
            <span class="faint">第 {{ page }} 页</span>
            <BaseButton size="sm" :disabled="!canNext || loading" @click="goPage(1)">下一页</BaseButton>
          </div>
        </div>

        <div class="card-body">
          <LoadingState v-if="loading" skeleton :rows="5" />
          <div v-else-if="error" class="error-state">
            <strong>用户列表加载失败</strong>
            <span>{{ error }}</span>
          </div>
          <EmptyState v-else-if="!users.length" icon="user" title="暂无用户" desc="还没有注册用户。" />
          <div v-else class="admin-table-wrap">
            <table class="admin-table">
              <thead>
                <tr>
                  <th>用户 ID</th>
                  <th>用户名</th>
                  <th>注册时间</th>
                  <th>账号状态</th>
                  <th>管理员权限</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="user in users" :key="user.id">
                  <td class="mono">#{{ user.id }}</td>
                  <td><strong>{{ user.username }}</strong></td>
                  <td>{{ formatDateTime(user.createdAt) }}</td>
                  <td>
                    <StatusBadge
                      :tone="user.isActive ? 'ok' : 'bad'"
                      :label="userStatusLabel(user.isActive)"
                      dot
                    />
                  </td>
                  <td>
                    <StatusBadge
                      :tone="user.isAdmin ? 'primary' : ''"
                      :label="userRoleLabel(user.isAdmin)"
                    />
                  </td>
                  <td>
                    <div class="admin-actions">
                      <BaseButton
                        v-if="stateOf(user).canGrant"
                        size="sm" variant="subtle"
                        @click="openGrant(user)"
                      >设为管理员</BaseButton>
                      <BaseButton
                        v-if="user.isActive && user.isAdmin"
                        size="sm" variant="ghost"
                        :disabled="!stateOf(user).canRevoke"
                        :title="stateOf(user).reason || '撤销管理员'"
                        @click="openRevoke(user)"
                      >撤销管理员</BaseButton>
                      <template v-if="user.isActive">
                        <BaseButton
                          size="sm" variant="ghost"
                          :disabled="!stateOf(user).canDeactivate"
                          :title="stateOf(user).reason || '停用用户'"
                          @click="openDeactivate(user)"
                        >停用</BaseButton>
                      </template>
                      <template v-else>
                        <BaseButton
                          size="sm" variant="primary"
                          :disabled="!stateOf(user).canRestore"
                          :title="stateOf(user).reason || '恢复用户'"
                          @click="openRestore(user)"
                        >恢复</BaseButton>
                      </template>
                      <BaseButton
                        size="sm" variant="danger"
                        icon="trash"
                        :disabled="!stateOf(user).canPermanentDelete"
                        :title="stateOf(user).reason || '永久删除（不可恢复）'"
                        @click="openPermanent(user)"
                      >永久删除</BaseButton>
                    </div>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>

          <p class="admin-note">
            <AppIcon name="info" :size="13" />
            停用只是禁止登录，数据保留且可恢复；永久删除会清理能够确认归属于该用户的专属数据，且不可恢复。
          </p>
        </div>
      </div>
    </template>

    <BaseDialog
      v-if="confirm"
      :title="confirmTitle"
      :icon="confirm.kind === 'permanent' || confirm.kind === 'deactivate' ? 'trash' : 'shield'"
      :icon-tone="confirm.kind === 'permanent' || confirm.kind === 'deactivate' ? 'danger' : 'brand'"
      :size="confirm.kind === 'permanent' ? 'lg' : 'md'"
      @close="closeConfirm"
    >
      <template v-if="confirm.kind === 'deactivate'">
        <p>确认停用用户 <strong>{{ confirm.user.username }}</strong> 吗？</p>
        <ul class="confirm-list">
          <li>该用户将无法登录，已有 JWT 下次请求时失效。</li>
          <li>文档、对话与知识库数据保留。</li>
          <li>可在列表中随时恢复。</li>
        </ul>
      </template>

      <template v-else-if="confirm.kind === 'restore'">
        <p>确认恢复用户 <strong>{{ confirm.user.username }}</strong> 吗？</p>
        <ul class="confirm-list">
          <li>恢复后该用户可以重新登录，原有管理员权限不变。</li>
          <li>历史业务数据保持原样。</li>
        </ul>
      </template>

      <template v-else-if="confirm.kind === 'permanent'">
        <p class="danger-warn">
          此操作将永久删除该用户账号及能够确认归属于该用户的专属业务数据，删除后无法恢复。
        </p>
        <p>目标用户：<strong>{{ confirm.user.username }}</strong>（#{{ confirm.user.id }}）</p>

        <div class="preview-box">
          <div class="preview-head">
            <strong>删除影响预览</strong>
            <span v-if="previewLoading" class="faint">加载中…</span>
          </div>
          <div v-if="preview && preview.error" class="preview-error">{{ preview.error }}</div>
          <div v-else-if="preview && preview.counts" class="preview-grid">
            <div v-for="(value, key) in preview.counts" :key="key" class="preview-item">
              <span>{{ previewLabels[key] || key }}</span>
              <strong>{{ value === null ? '未知' : value }}</strong>
            </div>
          </div>
          <div v-else class="faint">暂无预览数据</div>
        </div>

        <BaseInput
          v-model="deleteUsername"
          label="请输入目标用户名以确认（需完全一致）"
          :placeholder="confirm.user.username"
          :disabled="confirmBusy"
          autocomplete="off"
        />
        <p v-if="deleteUsername && !deleteNameMatches" class="admin-error">
          用户名不一致，无法执行永久删除
        </p>
      </template>

      <p v-else-if="confirm.kind === 'grant'">
        确认将用户 <strong>{{ confirm.user.username }}</strong> 设置为管理员吗？
        管理员可以管理 MCP Server、Skill 和系统用户。
      </p>
      <p v-else>
        确认撤销用户 <strong>{{ confirm.user.username }}</strong> 的管理员权限吗？
      </p>

      <p v-if="confirmError" class="admin-error">{{ confirmError }}</p>

      <template #footer>
        <span class="grow" />
        <BaseButton :disabled="confirmBusy" @click="closeConfirm">取消</BaseButton>
        <BaseButton
          :variant="confirm.kind === 'permanent' || confirm.kind === 'deactivate' ? 'danger-solid' : 'primary'"
          :loading="confirmBusy"
          :disabled="(confirm.kind === 'permanent' && !deleteNameMatches) || confirmBusy"
          @click="runConfirm"
        >{{ confirm.kind === 'permanent' ? '确认永久删除' : '确认' }}</BaseButton>
      </template>
    </BaseDialog>
  </div>
</template>

<style scoped>
.admin-page { display: grid; gap: var(--space-5); }
.admin-stats {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--space-3);
}
.admin-stat {
  display: grid; gap: 6px;
  padding: var(--space-4);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--surface);
}
.admin-stat span { font-size: var(--fs-12); color: var(--muted); }
.admin-stat strong { font-size: var(--fs-22, 22px); color: var(--text-strong); }
.admin-card-head {
  display: flex; align-items: center; justify-content: space-between;
  gap: var(--space-3);
  padding: var(--space-4);
  border-bottom: 1px solid var(--border);
}
.admin-card-head > div:first-child { display: grid; gap: 2px; }
.admin-card-head strong { font-size: var(--fs-14); color: var(--text-strong); }
.admin-card-head .faint { font-size: var(--fs-11); }
.admin-pager { display: inline-flex; align-items: center; gap: 8px; font-size: var(--fs-11); }
.admin-table-wrap { overflow-x: auto; }
.admin-table { width: 100%; border-collapse: collapse; font-size: var(--fs-12); }
.admin-table th,
.admin-table td {
  padding: 10px 12px;
  text-align: left;
  border-bottom: 1px solid var(--border);
  white-space: nowrap;
}
.admin-table th { color: var(--muted); font-weight: 600; background: var(--surface-2); }
.admin-table tbody tr:last-child td { border-bottom: 0; }
.admin-actions { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
.admin-note {
  display: flex; align-items: center; gap: 6px; margin: var(--space-3) 0 0;
  font-size: var(--fs-11); color: var(--faint);
}
.confirm-list { margin: 8px 0 0; padding-left: 18px; font-size: var(--fs-12); color: var(--muted); line-height: var(--lh-relaxed); }
.danger-warn {
  margin: 0 0 var(--space-3); padding: 10px 12px;
  color: var(--bad); background: var(--bad-soft);
  border: 1px solid var(--bad-border); border-radius: var(--radius-sm);
  font-size: var(--fs-12); line-height: var(--lh-relaxed);
}
.preview-box {
  margin: var(--space-3) 0;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface-2);
  padding: var(--space-3);
}
.preview-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px; }
.preview-head strong { font-size: var(--fs-12); }
.preview-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 6px 16px; }
.preview-item { display: flex; justify-content: space-between; font-size: var(--fs-11); color: var(--muted); }
.preview-item strong { color: var(--text-strong); }
.preview-error { color: var(--bad); font-size: var(--fs-12); }
.admin-error {
  margin: var(--space-2) 0 0; padding: 8px 10px;
  color: var(--bad); background: var(--bad-soft);
  border: 1px solid var(--bad-border); border-radius: var(--radius-sm);
  font-size: var(--fs-12);
}
.grow { flex: 1; }
@media (max-width: 760px) {
  .admin-stats { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .admin-card-head { align-items: flex-start; flex-direction: column; }
  .preview-grid { grid-template-columns: 1fr; }
}
</style>
