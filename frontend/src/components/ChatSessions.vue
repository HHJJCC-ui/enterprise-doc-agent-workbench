<script setup>
/**
 * Agent 会话侧栏（纯展示 + 事件上报）。
 *
 * 🔴 职责边界：所有会话 CRUD 的真实 API 调用仍由 AgentView 负责，
 *    本组件只管理本地 UI 态（搜索词、行内编辑），并 emit 结构化动作。
 * 🔴 能力边界：切换会话由 AgentView 调 GET /conversations/{id}/messages 回放历史，
 *    只展示服务端真实存在的正文（受 Task 18 裁剪限制最多最近 5 轮）；
 *    来源/步骤/模型名/时间后端不返回，一律留空，不伪造任何历史消息。
 * 🔴 thread_id 只来自后端返回的会话对象，本组件不拼接、不推断。
 */
import { computed, ref } from "vue";
import { RouterLink } from "vue-router";

import AppIcon from "@/components/AppIcon.vue";
import BrandLogo from "@/components/BrandLogo.vue";
import EmptyState from "@/components/EmptyState.vue";

const props = defineProps({
  conversations: { type: Array, default: () => [] },
  activeId: { type: [Number, String], default: null },
  ready: { type: Boolean, default: false },
  open: { type: Boolean, default: false },
});

const emit = defineEmits(["create", "select", "rename", "delete", "close"]);

const keyword = ref("");
const editingId = ref(null);
const editTitle = ref("");

const filtered = computed(() => {
  const kw = keyword.value.trim().toLowerCase();
  if (!kw) return props.conversations;
  return props.conversations.filter((c) => String(c.title || "").toLowerCase().includes(kw));
});

const groups = computed(() => {
  const today = new Date().toDateString();
  const out = [];
  for (const c of filtered.value) {
    const d = new Date(c.updated_at || c.created_at);
    const label = !Number.isNaN(d.getTime()) && d.toDateString() === today ? "今天" : "更早";
    let g = out.find((x) => x.label === label);
    if (!g) {
      g = { label, items: [] };
      out.push(g);
    }
    g.items.push(c);
  }
  return out;
});

function convTime(c) {
  const d = new Date(c.updated_at || c.created_at);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
}

function startRename(c) {
  editingId.value = c.id;
  editTitle.value = c.title;
}
function cancelRename() {
  editingId.value = null;
}
function commitRename(c) {
  if (editingId.value !== c.id) return;
  const title = editTitle.value.trim();
  editingId.value = null;
  emit("rename", c, title);
}
function choose(c) {
  editingId.value = null;
  emit("select", c);
}
</script>

<template>
  <aside class="chat-sessions" :class="{ 'is-open': open }" :aria-label="open ? '会话列表（抽屉）' : '会话列表'">
    <!-- 品牌 + 页面标识 -->
    <div class="sessions-brand">
      <span class="sessions-brand-mark"><BrandLogo :size="24" decorative /></span>
      <span class="sessions-brand-text">
        <strong>知枢 <em>ZHISHU</em></strong>
        <span>Agent 智能工作台</span>
      </span>
      <button class="sessions-close icon-btn" type="button" title="关闭会话列表" aria-label="关闭会话列表" @click="emit('close')">
        <AppIcon name="x" :size="15" />
      </button>
    </div>

    <div class="sessions-head">
      <button class="sessions-new" type="button" :disabled="!ready" @click="emit('create')">
        <AppIcon name="plus" :size="15" />
        <span>新建会话</span>
        <AppIcon name="arrow-right" :size="14" />
      </button>
      <div class="search-field sessions-search">
        <span class="search-icon"><AppIcon name="search" :size="14" /></span>
        <input v-model="keyword" type="search" placeholder="搜索会话…" aria-label="搜索会话" />
      </div>
    </div>

    <div class="sessions-scroll">
      <template v-if="groups.length">
        <div v-for="group in groups" :key="group.label" class="sessions-group">
          <div class="sessions-group-label">{{ group.label }}</div>
          <div
            v-for="c in group.items"
            :key="c.id"
            class="conv-item"
            :class="{ 'is-active': c.id === activeId }"
          >
            <template v-if="editingId === c.id">
              <input
                v-model="editTitle"
                class="conv-edit"
                maxlength="100"
                aria-label="会话标题"
                @keyup.enter="commitRename(c)"
                @keyup.esc="cancelRename"
                @blur="commitRename(c)"
              />
            </template>
            <template v-else>
              <button class="conv-title" type="button" :title="c.title" @click="choose(c)">
                {{ c.title }}
              </button>
              <span class="conv-meta">{{ convTime(c) }}</span>
              <span class="conv-btns">
                <button class="icon-btn" type="button" title="重命名" aria-label="重命名" @click="startRename(c)">
                  <AppIcon name="pencil" :size="13" />
                </button>
                <button class="icon-btn" type="button" title="删除会话" aria-label="删除会话" @click="emit('delete', c)">
                  <AppIcon name="trash" :size="13" />
                </button>
              </span>
            </template>
          </div>
        </div>
      </template>
      <EmptyState
        v-else
        compact
        :icon="keyword ? 'search' : 'message'"
        :title="keyword ? '没有匹配的会话' : '还没有会话'"
        :desc="keyword ? '试试其它关键词' : '点击上方「新建会话」开始'"
      />
    </div>

    <div class="sessions-foot">
      <p class="sessions-boundary">
        会话记忆保存在服务端。切换会话会回放最近的历史问答（最多 5 轮）；来源与执行过程不回放。
      </p>
      <RouterLink class="sessions-user" :to="{ name: 'settings' }" @click="emit('close')">
        <AppIcon name="settings" :size="14" />
        <span>账户与设置</span>
        <AppIcon name="chevron-right" :size="13" />
      </RouterLink>
    </div>
  </aside>
</template>
