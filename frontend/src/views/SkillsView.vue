<script setup>
/**
 * Skill 管理页。
 *
 * 数据来自 `skillApi`（GET /api/v1/skills 等）。
 * 🔴 搜索在前端完成（名称 + 描述），不新增后端搜索接口；
 * 🔴 不可用 / 格式异常的 Skill 必须显式标注，不能伪装成可用；
 * 🔴 后端只返回摘要时不编造 SKILL.md 正文（详情弹窗负责提示）。
 */
import { computed, onMounted, ref } from "vue";

import AppIcon from "@/components/AppIcon.vue";
import BaseButton from "@/components/BaseButton.vue";
import BaseDialog from "@/components/BaseDialog.vue";
import EmptyState from "@/components/EmptyState.vue";
import ExtensionsDataNotice from "@/components/ExtensionsDataNotice.vue";
import LoadingState from "@/components/LoadingState.vue";
import PageHeader from "@/components/PageHeader.vue";
import SkillCard from "@/components/SkillCard.vue";
import SkillDetailDialog from "@/components/SkillDetailDialog.vue";
import SkillUploadDialog from "@/components/SkillUploadDialog.vue";
import { mcpApi } from "@/api/mcpApi.js";
import { skillApi } from "@/api/skillApi.js";
import { MOCK_ENABLED } from "@/api/extensionsMock.js";
import { toast } from "@/composables/useToast.js";
import { SKILL_AVAILABILITY, filterSkills } from "@/utils/extensions.js";

const skills = ref([]);
const loading = ref(true);
const refreshing = ref(false);
const error = ref("");
const errorStatus = ref(0);
const notImplemented = ref(false);
const keyword = ref("");
const sortBy = ref("default");
const detailSkill = ref(null);
// 后端权限状态：写操作入口按此隐藏；列表仍对所有登录用户开放（AgentView 选择器依赖）
const canManage = ref(false);

// 上传
const uploadOpen = ref(false);
const uploading = ref(false);
const uploadError = ref("");

// 删除
const delTarget = ref(null);
const deleting = ref(false);
const deleteError = ref("");
const deleteErrorStatus = ref(0);

const SORT_OPTIONS = [
  { value: "default", label: "默认顺序" },
  { value: "name-asc", label: "名称 A → Z" },
  { value: "name-desc", label: "名称 Z → A" },
];

const searched = computed(() => filterSkills(skills.value, keyword.value));
const visibleSkills = computed(() => {
  const list = searched.value.slice();
  if (sortBy.value === "name-asc") list.sort((a, b) => a.name.localeCompare(b.name));
  if (sortBy.value === "name-desc") list.sort((a, b) => b.name.localeCompare(a.name));
  return list;
});

const total = computed(() => skills.value.length);
const availableCount = computed(
  () => skills.value.filter((s) => s.availability === SKILL_AVAILABILITY.AVAILABLE).length
);
const unavailableCount = computed(
  () =>
    skills.value.filter(
      (s) =>
        s.availability === SKILL_AVAILABILITY.UNAVAILABLE ||
        s.availability === SKILL_AVAILABILITY.INVALID
    ).length
);

async function load({ silent = false } = {}) {
  if (silent) refreshing.value = true;
  else loading.value = true;
  error.value = "";
  notImplemented.value = false;
  try {
    const res = await skillApi.listSkills();
    skills.value = res.data.items;
  } catch (err) {
    errorStatus.value = (err && err.status) || 0;
    notImplemented.value = errorStatus.value === 404;
    error.value = err && err.message ? err.message : "Skill 列表加载失败";
  } finally {
    loading.value = false;
    refreshing.value = false;
  }
}

function clearFilters() {
  keyword.value = "";
  sortBy.value = "default";
}

function openUpload() {
  uploadError.value = "";
  uploadOpen.value = true;
}

async function onUpload(file) {
  if (uploading.value) return;
  uploading.value = true;
  uploadError.value = "";
  try {
    const res = await skillApi.uploadSkill(file);
    const name = res.data && res.data.name ? res.data.name : "Skill";
    toast("ok", "Skill 已添加", `${name} · 已通过后端校验`);
    uploadOpen.value = false;
    // 🔴 必须重新拉列表：以后端扫描结果为准，不在前端本地伪造一条
    await load({ silent: true });
  } catch (err) {
    uploadError.value = err && err.message ? err.message : "上传失败";
  } finally {
    uploading.value = false;
  }
}

function openDelete(skill) {
  detailSkill.value = null;
  deleteError.value = "";
  deleteErrorStatus.value = 0;
  delTarget.value = skill;
}

function closeDelete() {
  if (deleting.value) return;
  delTarget.value = null;
}

async function confirmDelete() {
  if (!delTarget.value || deleting.value) return;
  deleting.value = true;
  deleteError.value = "";
  deleteErrorStatus.value = 0;
  try {
    await skillApi.deleteSkill(delTarget.value.name);
    toast("ok", "Skill 已删除", delTarget.value.name);
    delTarget.value = null;
    await load({ silent: true });
  } catch (err) {
    deleteErrorStatus.value = (err && err.status) || 0;
    deleteError.value = err && err.message ? err.message : "删除失败";
  } finally {
    deleting.value = false;
  }
}

onMounted(async () => {
  try {
    const res = await mcpApi.getPermissions();
    canManage.value = res.data && res.data.can_manage === true;
  } catch {
    canManage.value = false;
  }
  await load();
});
</script>

<template>
  <div class="skill-page">
    <PageHeader
      eyebrow="工作区"
      title="Skill 管理"
      subtitle="管理 Agent 可使用的任务能力，通过 Skill 为 Agent 提供专业的工作流程和执行规范。"
    >
      <template #actions>
        <BaseButton icon="refresh" :loading="refreshing" @click="load({ silent: true })">
          刷新列表
        </BaseButton>
        <BaseButton v-if="canManage" variant="primary" icon="upload" @click="openUpload">
          添加 Skill
        </BaseButton>
      </template>
    </PageHeader>

    <ExtensionsDataNotice v-if="MOCK_ENABLED" scope="Skill 列表与正文" />

    <!-- ==================== 统计 ==================== -->
    <div class="skill-stats">
      <div class="skill-stat">
        <span class="skill-stat-label">Skill 总数</span>
        <strong class="skill-stat-value">{{ loading || error ? "—" : total }}</strong>
      </div>
      <div class="skill-stat">
        <span class="skill-stat-label">可用</span>
        <strong class="skill-stat-value" :class="{ 'is-ok': !loading && !error && availableCount > 0 }">
          {{ loading || error ? "—" : availableCount }}
        </strong>
      </div>
      <div class="skill-stat">
        <span class="skill-stat-label">不可用 / 异常</span>
        <strong class="skill-stat-value" :class="{ 'is-warn': !loading && !error && unavailableCount > 0 }">
          {{ loading || error ? "—" : unavailableCount }}
        </strong>
      </div>
    </div>

    <!-- ==================== 列表 ==================== -->
    <section class="card">
      <div class="card-head">
        <div>
          <h2>Skill 列表</h2>
          <span class="card-head-sub">
            {{ loading ? "加载中…" : `共 ${total} 个，当前显示 ${visibleSkills.length} 个` }}
          </span>
        </div>
        <div class="skill-toolbar">
          <label class="search-field skill-search">
            <span class="search-icon"><AppIcon name="search" :size="14" /></span>
            <input
              v-model="keyword"
              type="search"
              placeholder="搜索 Skill 名称或描述…"
              aria-label="搜索 Skill 名称或描述"
            />
          </label>
          <select v-model="sortBy" class="select-field" aria-label="按名称排序">
            <option v-for="opt in SORT_OPTIONS" :key="opt.value" :value="opt.value">
              {{ opt.label }}
            </option>
          </select>
        </div>
      </div>

      <div class="card-body">
        <LoadingState v-if="loading" skeleton :rows="4" />

        <div v-else-if="error" class="error-state">
          <strong v-if="notImplemented">后端接口不可用</strong>
          <strong v-else>Skill 列表加载失败</strong>
          <span>{{ error }}</span>
          <span v-if="errorStatus" class="code">HTTP {{ errorStatus }}</span>
          <p v-if="errorStatus === 503" class="skill-hint">
            技能目录不可用（SKILL_ROOT 指向的目录不存在或不可访问），
            需要运维先创建目录或修正配置。
          </p>
          <p v-else-if="notImplemented" class="skill-hint">
            当前后端没有提供 <code>GET /api/v1/skills</code>（可能是版本不匹配），
            请确认前后端版本一致后重试。
          </p>
          <div class="state-actions">
            <BaseButton size="sm" icon="refresh" @click="load()">重试</BaseButton>
          </div>
        </div>

        <EmptyState
          v-else-if="!skills.length"
          icon="sparkles"
          title="暂无 Skill"
          desc="后端还没有加载到任何 Skill，或 Skill 目录为空。"
        >
          <template #actions>
            <BaseButton size="sm" icon="refresh" @click="load()">重新加载</BaseButton>
          </template>
        </EmptyState>

        <EmptyState
          v-else-if="!visibleSkills.length"
          icon="search"
          title="没有匹配的 Skill"
          :desc="`没有名称或描述包含「${keyword}」的 Skill。`"
        >
          <template #actions>
            <BaseButton size="sm" @click="clearFilters">清除筛选</BaseButton>
          </template>
        </EmptyState>

        <div v-else class="skill-grid">
          <SkillCard
            v-for="skill in visibleSkills"
            :key="skill.name"
            :skill="skill"
            @open="detailSkill = $event"
          />
        </div>
      </div>
    </section>

    <SkillDetailDialog
      v-if="detailSkill"
      :skill="detailSkill"
      :can-delete="canManage"
      @close="detailSkill = null"
      @delete="openDelete"
    />

    <SkillUploadDialog
      v-if="uploadOpen"
      :submitting="uploading"
      :error="uploadError"
      @close="uploadOpen = false"
      @submit="onUpload"
    />

    <!-- ==================== 删除确认 ==================== -->
    <BaseDialog
      v-if="delTarget"
      title="删除 Skill"
      icon="trash"
      icon-tone="danger"
      @close="closeDelete"
    >
      <p>确定要删除下面这个 Skill 吗？会删除它所在的目录，此操作不可撤销。</p>
      <div class="del-target">
        <strong>{{ delTarget.name }}</strong>
        <span v-if="delTarget.source" class="mono">{{ delTarget.source }}</span>
      </div>
      <p v-if="deleteError" class="del-error">{{ deleteError }}</p>
      <p v-if="deleteErrorStatus === 409" class="del-note">
        后端出于路径安全拒绝了这次删除（符号链接 / Windows Junction / 路径越界）。
        前端不会尝试递归删除，请由运维在服务器上人工确认该目录后再处理。
      </p>
      <p v-else-if="deleteErrorStatus === 422" class="del-note">
        该目录不是有效 Skill（缺少 SKILL.md 且目录非空），后端不会递归删除未知文件。
        请先确认目录内容，或由运维手工清理。
      </p>
      <p v-else-if="deleteErrorStatus === 503" class="del-note">
        技能目录当前不可用，请先确认 SKILL_ROOT 指向的目录存在且可访问。
      </p>
      <p class="del-note">
        正在使用该 Skill 的回答不会被打断；删除后下一轮会提示「该 Skill 不可用」。
      </p>
      <template #footer>
        <span class="grow" />
        <BaseButton :disabled="deleting" @click="closeDelete">取消</BaseButton>
        <BaseButton variant="danger-solid" :loading="deleting" @click="confirmDelete">
          确认删除
        </BaseButton>
      </template>
    </BaseDialog>
  </div>
</template>

<style scoped>
.skill-stats {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--space-3);
  margin-bottom: var(--space-5);
}
.skill-stat {
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: var(--space-4);
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-xs);
}
.skill-stat-label { font-size: var(--fs-11); color: var(--faint); font-weight: 600; letter-spacing: 0.02em; }
.skill-stat-value { font-size: var(--fs-22); font-weight: 700; color: var(--text-strong); line-height: 1.2; }
.skill-stat-value.is-ok { color: var(--ok); }
.skill-stat-value.is-warn { color: var(--warn); }
.skill-toolbar { display: flex; gap: var(--space-2); align-items: center; flex-wrap: wrap; }
.skill-search { min-width: 220px; }
.skill-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(300px, 1fr));
  gap: var(--space-4);
}
.skill-hint { margin: var(--space-2) 0 0; font-size: var(--fs-12); color: var(--muted); max-width: 640px; }
.del-target {
  display: grid; gap: 2px;
  padding: 10px 12px;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--surface-2);
}
.del-target .mono { font-size: var(--fs-11); color: var(--faint); }
.del-error {
  margin: var(--space-2) 0 0; padding: 8px 10px;
  font-size: var(--fs-12); color: var(--bad);
  background: var(--bad-soft); border: 1px solid var(--bad-border); border-radius: var(--radius-sm);
}
.del-note { margin: var(--space-2) 0 0; font-size: var(--fs-11); color: var(--faint); }
.grow { flex: 1; }
@media (max-width: 760px) {
  .skill-stats { grid-template-columns: 1fr; }
  .skill-grid { grid-template-columns: 1fr; }
  .skill-search { min-width: 0; width: 100%; }
}
</style>
