<script setup>
/**
 * Skill 卡片（列表项）。
 *
 * 🔴 可用性只按后端返回值展示；不可用 / 格式异常必须显式标注，
 *    不能把错误 Skill 伪装成可用。
 */
import { computed } from "vue";

import AppIcon from "@/components/AppIcon.vue";
import StatusBadge from "@/components/StatusBadge.vue";
import { formatDateTime } from "@/utils/format.js";
import { SKILL_AVAILABILITY, skillAvailabilityMeta } from "@/utils/extensions.js";

const props = defineProps({
  skill: { type: Object, required: true },
});

const emit = defineEmits(["open"]);

const meta = computed(() => skillAvailabilityMeta(props.skill.availability));
const selectable = computed(() => props.skill.availability === SKILL_AVAILABILITY.AVAILABLE);
</script>

<template>
  <button
    type="button"
    class="skill-card"
    :class="{ 'is-disabled': !selectable }"
    @click="emit('open', skill)"
  >
    <div class="skill-card-head">
      <span class="skill-card-name">{{ skill.name }}</span>
      <StatusBadge :tone="meta.tone" :label="meta.label" dot />
    </div>

    <p class="skill-card-desc" :class="{ faint: !skill.description }">
      {{ skill.description || "后端未提供描述。" }}
    </p>

    <div v-if="skill.scenarios.length" class="skill-card-tags">
      <span v-for="s in skill.scenarios.slice(0, 3)" :key="s" class="skill-tag">{{ s }}</span>
      <span v-if="skill.scenarios.length > 3" class="skill-tag more">+{{ skill.scenarios.length - 3 }}</span>
    </div>

    <p v-if="skill.availability !== 'available' && skill.reason" class="skill-card-reason">
      <AppIcon name="alert-circle" :size="12" />
      {{ skill.reason }}
    </p>

    <div class="skill-card-foot">
      <span v-if="skill.source" class="skill-card-source mono" :title="skill.source">
        <AppIcon name="file-text" :size="12" />
        {{ skill.source }}
      </span>
      <span v-else class="faint">来源未提供</span>
      <span v-if="skill.updatedAt" class="skill-card-time">{{ formatDateTime(skill.updatedAt) }}</span>
    </div>
  </button>
</template>

<style scoped>
.skill-card {
  display: flex;
  flex-direction: column;
  gap: var(--space-2);
  padding: var(--space-4);
  text-align: left;
  font: inherit;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  box-shadow: var(--shadow-xs);
  cursor: pointer;
  transition: border-color var(--dur-fast) var(--ease), box-shadow var(--dur-fast) var(--ease);
  min-width: 0;
}
.skill-card:hover { border-color: var(--brand-border); box-shadow: var(--shadow-sm); }
.skill-card:focus-visible { outline: none; border-color: var(--brand); box-shadow: var(--shadow-focus); }
.skill-card.is-disabled { background: var(--surface-2); }
.skill-card-head { display: flex; align-items: center; justify-content: space-between; gap: var(--space-2); }
.skill-card-name { font-size: var(--fs-14); font-weight: 650; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.skill-card-desc { margin: 0; font-size: var(--fs-12); color: var(--muted); line-height: var(--lh-base); }
.skill-card-tags { display: flex; flex-wrap: wrap; gap: 6px; }
.skill-tag {
  font-size: var(--fs-11);
  padding: 2px 8px;
  border-radius: var(--radius-full);
  background: var(--brand-softer);
  border: 1px solid var(--brand-border);
  color: var(--brand-ink);
}
.skill-tag.more { background: var(--surface-3); border-color: var(--border); color: var(--muted); }
.skill-card-reason {
  display: flex; gap: 5px; align-items: flex-start; margin: 0;
  font-size: var(--fs-11); color: var(--warn);
}
.skill-card-foot { display: flex; align-items: center; justify-content: space-between; gap: var(--space-2); margin-top: auto; }
.skill-card-source {
  display: inline-flex; align-items: center; gap: 4px;
  font-size: var(--fs-11); color: var(--faint);
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0;
}
.skill-card-time { font-size: var(--fs-11); color: var(--faint); white-space: nowrap; }
</style>
