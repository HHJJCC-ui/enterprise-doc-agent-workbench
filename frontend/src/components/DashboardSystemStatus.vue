<script setup>
/**
 * Dashboard 系统状态 + 真实能力说明（纯展示 + emit）。
 *
 * 🔴 健康状态只来自父组件真实 GET /health 的结果，加载/失败/在线状态明确，
 *    不使用静态绿点伪装在线；失败时展示真实错误文案与请求地址。
 * 🔴 能力分组由父组件从真实 GET /openapi.json 的 paths 推导，
 *    只标出确实暴露的端点；未加载成功时不展示任何能力，绝不写死清单。
 * 🔴 没有「最近活动」接口，本组件不展示任何历史会话/文档/检索记录。
 */
import { ref } from "vue";

import AppIcon from "@/components/AppIcon.vue";
import BaseButton from "@/components/BaseButton.vue";
import EmptyState from "@/components/EmptyState.vue";
import StatusBadge from "@/components/StatusBadge.vue";

const props = defineProps({
  health: { type: Object, required: true },
  healthBadge: { type: Object, required: true },
  caps: { type: Object, required: true },
  capsBadge: { type: Object, required: true },
  capabilityGroups: { type: Array, default: () => [] },
  apiBase: { type: String, default: "" },
});

defineEmits(["refresh"]);

const rawOpen = ref(false);
const capOpen = ref(false);

function healthTone() {
  if (props.health.state === "busy") return "is-busy";
  if (props.health.state === "ok") return "is-ok";
  if (props.health.state === "bad") return "is-bad";
  return "is-idle";
}
</script>

<template>
  <section class="db-status" aria-label="系统运行状态">
    <div class="db-section-label">
      <h2>系统状态</h2>
      <span>来自真实健康检查与接口清单</span>
    </div>

    <div class="db-status-grid">
      <!-- 后端连接状态 -->
      <div class="db-status-card" :class="healthTone()">
        <div class="db-status-head">
          <span class="db-status-head-title">
            <AppIcon name="shield" :size="15" />
            后端服务
          </span>
          <StatusBadge :tone="healthBadge.tone" :label="healthBadge.text" dot />
        </div>

        <p class="db-status-line">
          <template v-if="health.state === 'busy'">正在发起 <code>GET /health</code> 请求…</template>
          <template v-else-if="health.state === 'ok'">
            服务响应 <code>{{ health.status }} {{ health.statusText }}</code>
            <span v-if="health.ms !== null"> · {{ health.ms }} ms</span>
          </template>
          <template v-else-if="health.state === 'bad'">
            <strong class="db-status-error">连接失败：{{ health.body.split("\n")[0] }}</strong>
          </template>
          <template v-else>尚未执行检查</template>
        </p>

        <div class="db-status-meta">
          <span>后端地址：<code>{{ apiBase || "Vite 代理 → 127.0.0.1:8000" }}</code></span>
          <span v-if="health.at">最后检查 {{ health.at }}</span>
        </div>

        <div class="db-status-tools">
          <BaseButton variant="primary" size="sm" icon="refresh" :disabled="health.state === 'busy'" @click="$emit('refresh')">
            {{ health.state === "busy" ? "检查中…" : "重新检查" }}
          </BaseButton>
          <button class="db-raw-toggle" type="button" :aria-expanded="rawOpen" @click="rawOpen = !rawOpen">
            查看响应
            <AppIcon :name="rawOpen ? 'chevron-up' : 'chevron-down'" :size="13" />
          </button>
        </div>
        <pre v-if="rawOpen" class="db-raw">{{ health.body }}</pre>
      </div>

      <!-- 真实能力清单 -->
      <div class="db-status-card">
        <div class="db-status-head">
          <span class="db-status-head-title">
            <AppIcon name="layers" :size="15" />
            当前可用能力
          </span>
          <StatusBadge :tone="capsBadge.tone" :label="capsBadge.text" />
        </div>

        <div v-if="caps.state === 'loading'" class="db-caps-loading">正在读取 <code>GET /openapi.json</code>…</div>
        <EmptyState
          v-else-if="caps.state === 'error'"
          compact
          tone="bad"
          icon="alert-circle"
          title="能力清单读取失败"
          :desc="caps.error"
        />
        <template v-else-if="capabilityGroups.length">
          <ul class="db-caps-list">
            <li v-for="g in capabilityGroups" :key="g.label">
              <span class="db-caps-dot" />
              <strong>{{ g.label }}</strong>
              <span class="db-caps-count">{{ g.count }} 个端点</span>
            </li>
          </ul>
          <button class="db-raw-toggle db-caps-toggle" type="button" :aria-expanded="capOpen" @click="capOpen = !capOpen">
            {{ capOpen ? "收起接口明细" : "查看接口明细" }}
            <AppIcon :name="capOpen ? 'chevron-up' : 'chevron-down'" :size="13" />
          </button>
          <div v-if="capOpen" class="db-caps-detail">
            <div v-for="g in capabilityGroups" :key="g.label + '-detail'" class="db-caps-group">
              <strong>{{ g.label }}</strong>
              <div v-for="p in g.paths" :key="p" class="db-caps-path"><code>{{ p }}</code></div>
            </div>
          </div>
        </template>
        <EmptyState v-else compact icon="inbox" title="后端未暴露业务接口" />
      </div>
    </div>

    <!-- 使用引导：没有历史活动接口，不伪造最近记录 -->
    <div class="db-guide">
      <div class="db-guide-head">
        <strong>三步开始使用</strong>
        <span>仅指向当前系统已实现的页面</span>
      </div>
      <ol class="db-guide-steps">
        <li><span>01</span><strong>接入文档</strong><em>在文档库上传文件并建立索引</em></li>
        <li><span>02</span><strong>检索验证</strong><em>用知识检索确认内容可被召回</em></li>
        <li><span>03</span><strong>交给 Agent</strong><em>在智能工作台提问并核对引用来源</em></li>
      </ol>
    </div>
  </section>
</template>

<style scoped>
.db-status { margin-bottom: var(--space-6); }
.db-section-label { display: flex; align-items: baseline; gap: var(--space-3); margin-bottom: var(--space-4); }
.db-section-label h2 { margin: 0; font-size: var(--fs-15); font-weight: 650; color: var(--text-strong); }
.db-section-label span { font-size: var(--fs-11); color: var(--faint); }

.db-status-grid { display: grid; grid-template-columns: 1fr 1fr; gap: var(--space-4); }
.db-status-card {
  padding: var(--space-4);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--surface);
  min-width: 0;
}
.db-status-card.is-ok { border-left: 3px solid var(--ok); }
.db-status-card.is-bad { border-left: 3px solid var(--bad); }
.db-status-card.is-busy { border-left: 3px solid var(--brand); }
.db-status-card.is-idle { border-left: 3px solid var(--border-strong); }
.db-status-head { display: flex; align-items: center; justify-content: space-between; gap: var(--space-3); }
.db-status-head-title { display: inline-flex; align-items: center; gap: 6px; font-size: var(--fs-13); font-weight: 650; color: var(--text-strong); }
.db-status-head-title svg { color: var(--brand); }
.db-status-line { margin: var(--space-3) 0 0; font-size: var(--fs-12); line-height: 1.65; color: var(--muted); min-height: 20px; }
.db-status-line code, .db-status-meta code, .db-caps-path code {
  font-family: var(--mono);
  font-size: var(--fs-11);
  background: var(--code-bg);
  padding: 1px 5px;
  border-radius: 4px;
}
.db-status-error { color: var(--bad); font-weight: 600; }
.db-status-meta { display: flex; flex-wrap: wrap; gap: var(--space-2) var(--space-4); margin-top: var(--space-3); font-size: var(--fs-11); color: var(--faint); }
.db-status-tools { display: flex; align-items: center; gap: var(--space-3); margin-top: var(--space-4); }
.db-raw-toggle {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  border: 0;
  background: transparent;
  padding: 4px 0;
  font: inherit;
  font-size: var(--fs-11);
  font-weight: 600;
  color: var(--muted);
  cursor: pointer;
}
.db-raw-toggle:hover { color: var(--brand); }
.db-raw-toggle:focus-visible { outline: 2px solid var(--brand); outline-offset: 2px; }
.db-raw {
  margin: var(--space-2) 0 0;
  padding: var(--space-3);
  max-height: 180px;
  overflow: auto;
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  background: var(--code-bg);
  font-family: var(--mono);
  font-size: var(--fs-11);
  line-height: 1.6;
  white-space: pre-wrap;
  word-break: break-word;
}

.db-caps-loading { margin-top: var(--space-3); font-size: var(--fs-12); color: var(--muted); }
.db-caps-list { list-style: none; margin: var(--space-3) 0 0; padding: 0; display: grid; gap: 8px; }
.db-caps-list li { display: flex; align-items: center; gap: var(--space-2); font-size: var(--fs-12); }
.db-caps-dot { width: 6px; height: 6px; flex: 0 0 auto; border-radius: 50%; background: var(--accent); }
.db-caps-list strong { font-weight: 600; color: var(--text); }
.db-caps-count { margin-left: auto; font-size: var(--fs-11); color: var(--faint); }
.db-caps-toggle { margin-top: var(--space-4); }
.db-caps-detail { margin-top: var(--space-3); padding-top: var(--space-3); border-top: 1px solid var(--border-subtle); max-height: 220px; overflow: auto; }
.db-caps-group { margin-bottom: var(--space-3); }
.db-caps-group strong { display: block; font-size: var(--fs-11); color: var(--muted); margin-bottom: 4px; }
.db-caps-path { padding: 2px 0; }

.db-guide {
  margin-top: var(--space-4);
  padding: var(--space-4);
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--surface-2);
}
.db-guide-head { display: flex; align-items: baseline; gap: var(--space-3); flex-wrap: wrap; }
.db-guide-head strong { font-size: var(--fs-13); font-weight: 650; color: var(--text-strong); }
.db-guide-head span { font-size: var(--fs-11); color: var(--faint); }
.db-guide-steps { list-style: none; display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: var(--space-4); margin: var(--space-4) 0 0; padding: 0; }
.db-guide-steps li { display: flex; flex-direction: column; gap: 4px; min-width: 0; }
.db-guide-steps li > span { font-family: var(--mono); font-size: var(--fs-11); color: var(--accent-strong); }
.db-guide-steps strong { font-size: var(--fs-12); font-weight: 650; color: var(--text); }
.db-guide-steps em { font-style: normal; font-size: var(--fs-11); line-height: 1.6; color: var(--muted); }

@media (max-width: 1000px) {
  .db-status-grid { grid-template-columns: 1fr; }
}
@media (max-width: 760px) {
  .db-status-grid { gap: var(--space-3); }
  .db-status-card { padding: var(--space-3); }
  .db-guide { padding: var(--space-3); }
  .db-guide-steps { grid-template-columns: 1fr; gap: var(--space-3); }
  .db-guide-steps li { flex-direction: row; align-items: baseline; flex-wrap: wrap; gap: var(--space-2); }
  .db-guide-steps em { flex-basis: 100%; }
}
</style>
