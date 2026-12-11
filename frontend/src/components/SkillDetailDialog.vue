<script setup>
/**
 * Skill 详情弹窗。
 *
 * 数据来源分两步：
 *   1. 父组件传入列表里的摘要（立即渲染，不闪烁）；
 *   2. 打开时再取 /skills/{name}/content 拿 SKILL.md 原文。
 *
 * 🔴 后端没给正文时**绝不编造**：只展示摘要里的结构化字段，并明确提示
 *    「后端未提供 SKILL.md 正文」。
 * 🔴 不可用 / 格式异常的 Skill 必须显示原因，不能被当成正常 Skill。
 */
import { computed, onMounted, ref } from "vue";

import AppIcon from "@/components/AppIcon.vue";
import BaseButton from "@/components/BaseButton.vue";
import BaseDialog from "@/components/BaseDialog.vue";
import LoadingState from "@/components/LoadingState.vue";
import MarkdownContent from "@/components/MarkdownContent.vue";
import StatusBadge from "@/components/StatusBadge.vue";
import { skillApi } from "@/api/skillApi.js";
import { formatDateTime } from "@/utils/format.js";
import { SKILL_AVAILABILITY, skillAvailabilityMeta } from "@/utils/extensions.js";

const props = defineProps({
  skill: { type: Object, required: true },
  // 🔴 只控制按钮显示；后端 DELETE 接口仍然独立校验管理员权限
  canDelete: { type: Boolean, default: true },
});

const emit = defineEmits(["close", "delete"]);

const content = ref(props.skill.content || "");
const loading = ref(!props.skill.content);
const error = ref("");

const meta = computed(() => skillAvailabilityMeta(props.skill.availability));
const isAvailable = computed(() => props.skill.availability === SKILL_AVAILABILITY.AVAILABLE);

const sections = computed(() => [
  { key: "steps", label: "工作步骤", icon: "layers", items: props.skill.steps },
  { key: "constraints", label: "执行约束", icon: "shield", items: props.skill.constraints },
  { key: "tools", label: "工具使用建议", icon: "cpu", items: props.skill.tools },
  { key: "outputs", label: "输出要求", icon: "file-text", items: props.skill.outputs },
  { key: "notes", label: "注意事项", icon: "info", items: props.skill.notes },
].filter((s) => s.items && s.items.length));

onMounted(async () => {
  if (content.value) return;
  loading.value = true;
  error.value = "";
  try {
    const res = await skillApi.getSkillContent(props.skill.name);
    content.value = res.data.content;
  } catch (err) {
    error.value = err && err.message ? err.message : "Skill 正文加载失败";
  } finally {
    loading.value = false;
  }
});
</script>

<template>
  <BaseDialog :title="`Skill · ${skill.name}`" icon="sparkles" size="lg" @close="emit('close')">
    <div class="skill-detail">
      <div class="kv">
        <div class="kv-row">
          <span class="k">名称</span>
          <span class="v"><strong>{{ skill.name }}</strong></span>
        </div>
        <div class="kv-row">
          <span class="k">可用状态</span>
          <span class="v"><StatusBadge :tone="meta.tone" :label="meta.label" dot /></span>
        </div>
        <div class="kv-row">
          <span class="k">描述</span>
          <span class="v">{{ skill.description || "后端未提供描述。" }}</span>
        </div>
        <div v-if="skill.source" class="kv-row">
          <span class="k">来源</span>
          <span class="v"><code>{{ skill.source }}</code></span>
        </div>
        <div v-if="skill.updatedAt" class="kv-row">
          <span class="k">最近更新</span>
          <span class="v">{{ formatDateTime(skill.updatedAt) }}</span>
        </div>
      </div>

      <p v-if="!isAvailable" class="skill-detail-warn">
        <AppIcon name="alert-circle" :size="14" />
        <span>
          该 Skill 当前<b>不可用</b><template v-if="skill.reason">：{{ skill.reason }}</template>。
          在聊天中无法选择它。
        </span>
      </p>

      <div v-if="skill.scenarios.length" class="skill-detail-block">
        <div class="section-label">适用场景</div>
        <div class="skill-scenarios">
          <span v-for="s in skill.scenarios" :key="s" class="skill-tag">{{ s }}</span>
        </div>
      </div>

      <div v-if="sections.length" class="skill-detail-block">
        <div class="section-label">结构化摘要</div>
        <div class="skill-sections">
          <div v-for="sec in sections" :key="sec.key" class="skill-section">
            <div class="skill-section-head">
              <AppIcon :name="sec.icon" :size="13" />
              {{ sec.label }}
            </div>
            <ol v-if="sec.key === 'steps'" class="skill-list">
              <li v-for="(item, i) in sec.items" :key="i">{{ item }}</li>
            </ol>
            <ul v-else class="skill-list">
              <li v-for="(item, i) in sec.items" :key="i">{{ item }}</li>
            </ul>
          </div>
        </div>
      </div>

      <div class="skill-detail-block">
        <div class="section-label">Skill 正文</div>
        <LoadingState v-if="loading" title="正在加载 SKILL.md…" />
        <div v-else-if="error" class="error-state">
          <strong>正文加载失败</strong>
          <span class="code">{{ error }}</span>
        </div>
        <div v-else-if="content" class="skill-content">
          <MarkdownContent :text="content" />
        </div>
        <div v-else class="empty-state is-compact">
          <div class="state-icon"><AppIcon name="file-text" :size="18" /></div>
          <strong>后端未提供 SKILL.md 正文</strong>
          <span>当前只返回了摘要信息，前端不会编造正文内容。</span>
        </div>
      </div>
    </div>

    <template #footer>
      <BaseButton v-if="canDelete" variant="danger" icon="trash" @click="emit('delete', skill)">
        删除 Skill
      </BaseButton>
      <span class="grow" />
      <button type="button" class="btn" @click="emit('close')">关闭</button>
    </template>
  </BaseDialog>
</template>

<style scoped>
.skill-detail { display: grid; gap: var(--space-5); }
.skill-detail-block { display: grid; gap: var(--space-2); }
.skill-detail-warn {
  display: flex; gap: 6px; align-items: flex-start; margin: 0;
  padding: 8px 10px; font-size: var(--fs-12); color: var(--warn);
  background: var(--warn-soft); border: 1px solid var(--warn-border); border-radius: var(--radius-sm);
}
.skill-scenarios { display: flex; flex-wrap: wrap; gap: 6px; }
.skill-tag {
  font-size: var(--fs-11); padding: 2px 8px; border-radius: var(--radius-full);
  background: var(--brand-softer); border: 1px solid var(--brand-border); color: var(--brand-ink);
}
.skill-sections { display: grid; gap: var(--space-3); }
.skill-section { border: 1px solid var(--border); border-radius: var(--radius-sm); padding: var(--space-3); }
.skill-section-head {
  display: inline-flex; align-items: center; gap: 6px;
  font-size: var(--fs-12); font-weight: 650; color: var(--gray-700); margin-bottom: 6px;
}
.skill-list { margin: 0; padding-left: 18px; font-size: var(--fs-12); color: var(--muted); line-height: var(--lh-relaxed); }
.skill-content {
  border: 1px solid var(--border); border-radius: var(--radius-sm);
  padding: var(--space-4); background: var(--surface);
}
.grow { flex: 1; }
</style>
