<script setup>
/**
 * MCP 工具确认卡片。
 *
 * 数据全部来自后端 `confirm` SSE 事件（经 utils/confirm.js 规范化），
 * 组件自身**不推断**工具权限、不判断工具是否安全、不做二次脱敏。
 *
 * 🔴 三条边界：
 *   1. 显示后端给的 tool_name / server / reason / 过期时间，**以及后端已脱敏的
 *      参数预览**（MCP-02）。参数原文里可能含密钥，脱敏责任在后端；
 *      前端不做"哪个字段敏感"的猜测，只如实展示后端给的占位。
 *   2. 卡片绑定的是事件里的 request_id + thread_id，点击时原样回传，
 *      前端改不了"要执行哪个调用"——执行依据只有服务端 checkpoint 里的原始参数。
 *   3. 按钮状态只是**体验**，真正的并发/过期/越权判定全在后端 CAS。
 */
import { computed, onBeforeUnmount, onMounted, ref } from "vue";

import AppIcon from "@/components/AppIcon.vue";
import BaseButton from "@/components/BaseButton.vue";
import {
  CONFIRM_STATUS,
  canSubmitConfirm,
  formatRemaining,
  isConfirmExpired,
  remainingSeconds,
} from "@/utils/confirm.js";

const props = defineProps({
  confirmation: { type: Object, required: true },
});

const emit = defineEmits(["approve", "reject"]);

// 每秒重算剩余时间；只是界面倒计时，过期判定仍以后端 409 为准
const now = ref(Date.now());
let timer = null;
onMounted(() => {
  timer = setInterval(() => {
    now.value = Date.now();
  }, 1000);
});
onBeforeUnmount(() => {
  if (timer) clearInterval(timer);
  timer = null;
});

const status = computed(() => props.confirmation.status);
const expired = computed(
  () => status.value === CONFIRM_STATUS.EXPIRED || isConfirmExpired(props.confirmation.expiresAt, now.value),
);
const remaining = computed(() => remainingSeconds(props.confirmation.expiresAt, now.value));
const clickable = computed(() => canSubmitConfirm(props.confirmation, now.value));
const submitting = computed(() => status.value === CONFIRM_STATUS.SUBMITTING);

const title = computed(() => props.confirmation.toolName || "未知工具");
const serverLabel = computed(() => props.confirmation.server || "—");
const reasonText = computed(() => props.confirmation.reason || "该工具需要你确认后才能执行");
// 🔴 MCP-02：后端已脱敏的参数预览；为空表示该工具没有参数或后端未下发
const argumentRows = computed(() => {
  const list = props.confirmation.arguments;
  return Array.isArray(list) ? list : [];
});

const statusText = computed(() => {
  switch (status.value) {
    case CONFIRM_STATUS.SUBMITTING:
      return "正在提交…";
    case CONFIRM_STATUS.APPROVED:
      // 不加"正在执行"：卡片不知道这一轮何时结束，写死了就会一直显示"正在执行"
      return "已批准";
    case CONFIRM_STATUS.REJECTED:
      return "已拒绝，未执行";
    case CONFIRM_STATUS.EXPIRED:
      return "确认已过期";
    case CONFIRM_STATUS.ERROR:
      return "确认失败";
    default:
      return expired.value ? "确认已过期" : "";
  }
});

const tone = computed(() => {
  switch (status.value) {
    case CONFIRM_STATUS.APPROVED:
      return "ok";
    case CONFIRM_STATUS.REJECTED:
      return "muted";
    case CONFIRM_STATUS.EXPIRED:
    case CONFIRM_STATUS.ERROR:
      return "bad";
    default:
      return expired.value ? "bad" : "warn";
  }
});

function onApprove() {
  if (!clickable.value) return;
  emit("approve");
}
function onReject() {
  if (!clickable.value) return;
  emit("reject");
}
</script>

<template>
  <div class="mcp-confirm" :class="`tone-${tone}`">
    <div class="mcp-confirm-head">
      <span class="mcp-confirm-icon"><AppIcon name="shield" :size="15" /></span>
      <div class="mcp-confirm-title">
        <strong>需要确认后执行</strong>
        <span class="mcp-confirm-sub">MCP 工具调用</span>
      </div>
      <span v-if="statusText" class="mcp-confirm-state">{{ statusText }}</span>
    </div>

    <div class="mcp-confirm-body">
      <div class="mcp-confirm-row">
        <span class="k">工具</span>
        <span class="v"><code>{{ title }}</code></span>
      </div>
      <div class="mcp-confirm-row">
        <span class="k">MCP Server</span>
        <span class="v">{{ serverLabel }}</span>
      </div>
      <div class="mcp-confirm-row">
        <span class="k">原因</span>
        <span class="v">{{ reasonText }}</span>
      </div>
      <div v-if="remaining !== null && !expired && status === 'pending'" class="mcp-confirm-row">
        <span class="k">剩余时间</span>
        <span class="v">{{ formatRemaining(remaining) }}</span>
      </div>

      <!-- 🔴 MCP-02：本次调用的参数（后端已脱敏）。用户必须能看清自己批准的是什么。 -->
      <div class="mcp-confirm-args">
        <div class="mcp-confirm-args-head">
          <span class="k">本次调用参数</span>
          <span class="mcp-confirm-args-hint">
            {{ argumentRows.length ? `共 ${argumentRows.length} 项` : "该工具无参数" }}
          </span>
        </div>
        <div v-if="argumentRows.length" class="mcp-confirm-args-list">
          <div
            v-for="row in argumentRows"
            :key="row.name"
            class="mcp-confirm-arg"
            :class="{ 'is-redacted': row.redacted }"
          >
            <span class="mcp-confirm-arg-name">{{ row.name }}</span>
            <pre class="mcp-confirm-arg-value">{{ row.value }}</pre>
          </div>
        </div>
        <p v-else class="mcp-confirm-args-empty">后端未下发参数预览。</p>
        <p class="mcp-confirm-args-note">
          参数由后端脱敏后下发；执行依据是服务端 checkpoint 里的原始参数，
          前端无法修改。标注「已脱敏」的字段不会显示原值。
        </p>
      </div>
    </div>

    <p v-if="confirmation.error" class="mcp-confirm-error">
      <AppIcon name="alert-circle" :size="13" />
      {{ confirmation.error }}
    </p>

    <p class="mcp-confirm-note">
      <AppIcon name="info" :size="12" />
      工具是否允许执行由服务端安全策略判定；这里只转达你的选择。
    </p>

    <div class="mcp-confirm-actions">
      <BaseButton
        variant="primary"
        size="sm"
        icon="check"
        :loading="submitting"
        :disabled="!clickable"
        @click="onApprove"
      >
        批准执行
      </BaseButton>
      <BaseButton size="sm" icon="x" :disabled="!clickable" @click="onReject">
        拒绝
      </BaseButton>
    </div>
  </div>
</template>

<style scoped>
.mcp-confirm {
  max-width: var(--chat-thread-max);
  margin: var(--space-2) auto 0;
  padding: var(--space-3) var(--space-4);
  background: var(--surface);
  border: 1px solid var(--border-strong);
  border-left: 3px solid var(--warn);
  border-radius: var(--radius-md);
  box-shadow: var(--shadow-xs);
}
.mcp-confirm.tone-ok { border-left-color: var(--ok); }
.mcp-confirm.tone-bad { border-left-color: var(--bad); }
.mcp-confirm.tone-muted { border-left-color: var(--border-strong); }

.mcp-confirm-head { display: flex; align-items: center; gap: var(--space-2); }
.mcp-confirm-icon {
  display: grid; place-items: center;
  width: 26px; height: 26px; flex: 0 0 auto;
  border-radius: var(--radius-sm);
  background: var(--warn-soft);
  color: var(--warn);
}
.tone-ok .mcp-confirm-icon { background: var(--ok-soft); color: var(--ok); }
.tone-bad .mcp-confirm-icon { background: var(--bad-soft); color: var(--bad); }
.tone-muted .mcp-confirm-icon { background: var(--surface-3); color: var(--faint); }

.mcp-confirm-title { display: flex; flex-direction: column; line-height: 1.3; min-width: 0; }
.mcp-confirm-title strong { font-size: var(--fs-13); }
.mcp-confirm-sub { font-size: var(--fs-11); color: var(--faint); }
.mcp-confirm-state {
  margin-left: auto;
  font-size: var(--fs-11);
  font-weight: 600;
  color: var(--muted);
  white-space: nowrap;
}

.mcp-confirm-body { display: grid; gap: 4px; margin-top: var(--space-2); }
.mcp-confirm-row { display: grid; grid-template-columns: 76px minmax(0, 1fr); gap: var(--space-2); font-size: var(--fs-12); }
.mcp-confirm-row .k { color: var(--muted); }
.mcp-confirm-row .v { min-width: 0; word-break: break-word; }
.mcp-confirm-row code { font-family: var(--mono); font-size: var(--fs-12); }

/* ---- MCP-02：参数展示区 ---- */
.mcp-confirm-args {
  margin-top: var(--space-3);
  padding-top: var(--space-2);
  border-top: 1px dashed var(--border);
  display: grid;
  gap: var(--space-2);
}
.mcp-confirm-args-head { display: flex; align-items: baseline; gap: var(--space-2); font-size: var(--fs-12); }
.mcp-confirm-args-head .k { color: var(--muted); }
.mcp-confirm-args-hint { color: var(--faint); font-size: var(--fs-11); }
.mcp-confirm-args-list { display: grid; gap: var(--space-2); }
.mcp-confirm-arg {
  display: grid;
  gap: 2px;
  padding: var(--space-2);
  background: var(--surface-2);
  border: 1px solid var(--border-subtle);
  border-radius: var(--radius-sm);
}
.mcp-confirm-arg.is-redacted { border-color: var(--warn-border); background: var(--warn-soft); }
.mcp-confirm-arg-name { font-family: var(--mono); font-size: var(--fs-11); color: var(--muted); }
.mcp-confirm-arg-value {
  margin: 0;
  max-height: 180px;
  overflow: auto;
  font-family: var(--mono);
  font-size: var(--fs-12);
  line-height: 1.5;
  white-space: pre-wrap;
  word-break: break-all;
  color: var(--text);
}
.mcp-confirm-args-empty { margin: 0; font-size: var(--fs-11); color: var(--faint); }
.mcp-confirm-args-note { margin: 0; font-size: var(--fs-11); line-height: 1.6; color: var(--faint); }

.mcp-confirm-error {
  display: flex; align-items: flex-start; gap: 6px;
  margin: var(--space-2) 0 0;
  font-size: var(--fs-12); color: var(--bad);
}
.mcp-confirm-note {
  display: flex; align-items: center; gap: 5px;
  margin: var(--space-2) 0 0;
  font-size: var(--fs-11); color: var(--faint);
}
.mcp-confirm-actions { display: flex; gap: var(--space-2); margin-top: var(--space-3); }
</style>
