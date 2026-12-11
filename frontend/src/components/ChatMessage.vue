<script setup>
/**
 * 单条对话消息：用户消息适度收纳，Agent 回答以清晰内容区呈现。
 * 内嵌真实执行过程、白名单 Markdown 正文与引用来源。
 *
 * 🔴绝不 v-html；绝不伪造来源、页码、分数或无正文时的正文。
 */
import { computed, ref } from "vue";

import AppIcon from "@/components/AppIcon.vue";
import BrandLogo from "@/components/BrandLogo.vue";
import MarkdownContent from "@/components/MarkdownContent.vue";
import ToolExecution from "@/components/ToolExecution.vue";

const props = defineProps({
  role: { type: String, required: true }, // user | assistant
  text: { type: String, default: "" },
  time: { type: String, default: "" },
  // Task 20b-2：SSE answer 帧与非流式 AgentAnswer 都带 model，为空时不展示
  model: { type: String, default: "" },
  streaming: { type: Boolean, default: false },
  running: { type: Boolean, default: false },
  steps: { type: Array, default: () => [] },
  sources: { type: Array, default: () => [] },
  error: { type: String, default: "" },
  notice: { type: String, default: "" },
  // F-04-D：乐观插入的用户消息在 SSE + 降级都失败后标记为「未送达」。
  failed: { type: Boolean, default: false },
  // 阶段：本轮**实际随请求提交**的 Skill 名称。
  // 🔴 只来自请求快照，不读当前下拉框，也不代表后端确认执行成功。
  skillName: { type: String, default: "" },
  userInitial: { type: String, default: "U" },
});

const sourcesOpen = ref(false);
const isUser = computed(() => props.role === "user");

/** 分数可能为 null（BM25-only 块），必须先判空再 Number，避免显示 NaN / 0.0000 */
function scoreLabel(s) {
  const v = s.rerank_score ?? s.vector_score ?? null;
  if (v === null || v === undefined || !Number.isFinite(Number(v))) return "";
  return `相关度 ${Number(v).toFixed(4)}`;
}
function sourceName(s) {
  return s.filename || "（未知文件）";
}
function hasPage(s) {
  return s.page !== null && s.page !== undefined && Number.isFinite(Number(s.page));
}
</script>

<template>
  <article class="chat-msg" :class="isUser ? 'is-user' : 'is-ai'">
    <!-- 用户消息：右对齐、适度收纳，不用大圆角气泡 -->
    <template v-if="isUser">
      <div class="chat-user-wrap">
        <div class="chat-bubble chat-user-bubble">{{ text }}</div>
        <div class="chat-msg-meta">
          <span v-if="skillName" class="chat-skill-tag" :title="`本轮请求携带的 Skill：${skillName}`">
            Skill · {{ skillName }}
          </span>
          <span v-if="time" class="chat-msg-time">{{ time }}</span>
          <span class="chat-avatar user">{{ userInitial }}</span>
        </div>
        <!-- 复用既有小字样式；不新增颜色/间距硬编码，也不改动消息顺序与 ID -->
        <div v-if="failed" class="chat-msg-meta">
          <AppIcon name="alert-circle" :size="13" />
          <span class="chat-msg-time">发送失败，请重新输入问题后重试</span>
        </div>
      </div>
    </template>

    <!-- Agent 回答：左侧品牌标识 + 内容区，不以气泡包裹 -->
    <template v-else>
      <div class="chat-ai-rail">
        <span class="chat-avatar ai"><BrandLogo :size="20" decorative /></span>
        <span class="chat-ai-rail-line" aria-hidden="true" />
      </div>

      <div class="chat-msg-body">
        <div class="chat-ai-head">
          <strong class="chat-msg-name">知枢 Agent</strong>
          <span v-if="model" class="chat-msg-time">{{ model }}</span>
          <span v-if="time" class="chat-msg-time">{{ time }}</span>
        </div>

        <ToolExecution v-if="steps.length" :steps="steps" :running="running" />

        <div v-if="error" class="chat-error">
          <AppIcon name="alert-circle" :size="16" />
          <span>{{ error }}</span>
        </div>

        <div v-if="notice" class="chat-notice">
          <AppIcon name="info" :size="16" />
          <span>{{ notice }}</span>
        </div>

        <div v-if="text || streaming" class="chat-answer">
          <span v-if="streaming && !text" class="chat-generating">
            正在生成回答… <span class="typing-caret" aria-hidden="true" />
          </span>
          <MarkdownContent v-else :text="text" :streaming="streaming" />
        </div>

        <div v-if="sources.length" class="chat-sources">
          <button class="chat-sources-head" type="button" :aria-expanded="sourcesOpen" @click="sourcesOpen = !sourcesOpen">
            <AppIcon name="book" :size="14" />
            <span>引用来源 · {{ sources.length }} 条</span>
            <AppIcon :name="sourcesOpen ? 'chevron-up' : 'chevron-down'" :size="13" />
          </button>
          <div v-if="sourcesOpen" class="source-list">
            <article v-for="(s, i) in sources" :key="i" class="source-card">
              <div class="source-card-head">
                <span class="source-card-rank">{{ i + 1 }}</span>
                <strong class="source-card-name" :title="sourceName(s)">{{ sourceName(s) }}</strong>
                <span v-if="scoreLabel(s)" class="badge mono">{{ scoreLabel(s) }}</span>
              </div>
              <div v-if="s.section || hasPage(s)" class="source-card-section">
                <template v-if="s.section">{{ s.section }}</template>
                <template v-if="hasPage(s)"> · 第 {{ Number(s.page) + 1 }} 页</template>
              </div>
              <p v-if="s.preview" class="source-card-preview">{{ s.preview }}</p>
            </article>
          </div>
        </div>
      </div>
    </template>
  </article>
</template>

<style scoped>
/* 本轮实际提交的 Skill 标记：与时间同层级的小字标签，不抢正文视觉。 */
.chat-skill-tag {
  font-size: var(--fs-11);
  font-weight: 600;
  line-height: 1.4;
  padding: 1px 7px;
  border-radius: var(--radius-full);
  color: var(--brand-ink);
  background: var(--brand-soft);
  border: 1px solid var(--brand-border);
  max-width: 220px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>
