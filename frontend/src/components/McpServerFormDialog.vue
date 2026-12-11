<script setup>
/**
 * 新增 MCP Server 表单。
 *
 * 🔴 三个边界：
 *   1. 表单只负责"收集 + 前端基础校验"，真正的配置校验、SSRF、STDIO 白名单
 *      全部由后端裁决 —— 前端通过 ≠ 后端接受；
 *   2. 认证只填**环境变量名**，界面上不出现令牌值输入框，也从不回显已保存凭据；
 *   3. 提交成功后 Server 仍是 disconnected —— 创建不等于连接成功。
 */
import { computed, reactive, ref } from "vue";

import BaseButton from "@/components/BaseButton.vue";
import BaseDialog from "@/components/BaseDialog.vue";
import BaseInput from "@/components/BaseInput.vue";

const props = defineProps({
  submitting: { type: Boolean, default: false },
  error: { type: String, default: "" },
});

const emit = defineEmits(["close", "submit"]);

const form = reactive({
  name: "",
  transport: "http",
  description: "",
  enabled: true,
  command: "",
  argsText: "",
  url: "",
  authType: "none",
  tokenEnv: "",
  headersText: "",
});

const touched = reactive({ name: false, command: false, url: false, tokenEnv: false });
const localError = ref("");

const NAME_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/;
const ENV_RE = /^MCP_[A-Za-z0-9_]{1,64}$/;
const HEADER_RE = /^[A-Za-z0-9][A-Za-z0-9-]{0,63}$/;

const nameError = computed(() => {
  if (!touched.name) return "";
  const v = form.name.trim();
  if (!v) return "名称不能为空";
  if (!NAME_RE.test(v)) return "只能字母/数字/下划线/连字符，以字母或数字开头，最长 64";
  return "";
});

const commandError = computed(() => {
  if (form.transport !== "stdio" || !touched.command) return "";
  return form.command.trim() ? "" : "STDIO 必须填写启动命令";
});

const urlError = computed(() => {
  if (form.transport !== "http" || !touched.url) return "";
  const v = form.url.trim();
  if (!v) return "HTTP 必须填写服务地址";
  if (!/^https?:\/\//i.test(v)) return "地址必须以 http:// 或 https:// 开头";
  return "";
});

const tokenEnvError = computed(() => {
  if (form.transport !== "http" || form.authType !== "bearer" || !touched.tokenEnv) return "";
  const v = form.tokenEnv.trim();
  if (!v) return "Bearer 认证必须填写环境变量名";
  if (!ENV_RE.test(v)) return "变量名必须以 MCP_ 开头，只能字母/数字/下划线";
  return "";
});

function parseArgs() {
  return form.argsText
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter(Boolean);
}

function parseHeaders() {
  const out = {};
  for (const line of form.headersText.split(/\r?\n/)) {
    const text = line.trim();
    if (!text || text.startsWith("#")) continue;
    const index = text.indexOf(":");
    if (index <= 0) throw new Error(`自定义请求头格式应为「名称: MCP_环境变量」，收到：${text}`);
    const header = text.slice(0, index).trim();
    const env = text.slice(index + 1).trim();
    if (!HEADER_RE.test(header)) throw new Error(`请求头名不合法：${header}`);
    if (!ENV_RE.test(env)) throw new Error(`请求头 ${header} 引用的环境变量必须以 MCP_ 开头`);
    out[header] = env;
  }
  return out;
}

function submit() {
  touched.name = true;
  touched.command = true;
  touched.url = true;
  touched.tokenEnv = true;
  localError.value = "";

  if (nameError.value || commandError.value || urlError.value || tokenEnvError.value) return;
  if (props.submitting) return;

  const payload = {
    name: form.name.trim(),
    transport: form.transport,
    enabled: Boolean(form.enabled),
  };
  const description = form.description.trim();
  if (description) payload.description = description;

  try {
    if (form.transport === "stdio") {
      payload.command = form.command.trim();
      payload.args = parseArgs();
    } else {
      payload.url = form.url.trim();
      if (form.authType === "bearer") {
        payload.auth = { type: "bearer", token_env: form.tokenEnv.trim() };
      }
      const headers = parseHeaders();
      if (Object.keys(headers).length) payload.headers_env = headers;
    }
  } catch (err) {
    localError.value = err && err.message ? err.message : "表单格式有误";
    return;
  }

  emit("submit", payload);
}
</script>

<template>
  <BaseDialog title="添加 MCP Server" icon="plus" size="lg" @close="emit('close')">
    <div class="form">
      <div class="form-row">
        <BaseInput
          v-model="form.name"
          label="名称"
          placeholder="例如 filesystem"
          :error="nameError"
          hint="唯一标识，创建后不可改名"
          @blur="touched.name = true"
        />
      </div>

      <div class="form-row">
        <span class="field-label">传输方式</span>
        <div class="segmented" role="group" aria-label="传输方式">
          <button
            type="button"
            class="segment"
            :class="{ 'is-active': form.transport === 'http' }"
            @click="form.transport = 'http'"
          >
            远程 HTTP
          </button>
          <button
            type="button"
            class="segment"
            :class="{ 'is-active': form.transport === 'stdio' }"
            @click="form.transport = 'stdio'"
          >
            本地 STDIO
          </button>
        </div>
      </div>

      <BaseInput v-model="form.description" label="描述" placeholder="这个 Server 提供什么能力（可选）" />

      <template v-if="form.transport === 'http'">
        <BaseInput
          v-model="form.url"
          label="服务地址"
          placeholder="https://example.com/mcp"
          :error="urlError"
          hint="只支持 http / https；本机与内网地址默认被拒绝"
          @blur="touched.url = true"
        />

        <div class="form-row">
          <span class="field-label">认证方式</span>
          <select v-model="form.authType" class="select-field" aria-label="认证方式">
            <option value="none">无认证</option>
            <option value="bearer">Bearer Token（环境变量）</option>
          </select>
        </div>

        <BaseInput
          v-if="form.authType === 'bearer'"
          v-model="form.tokenEnv"
          label="令牌所在环境变量"
          placeholder="MCP_TOKEN_REMOTE"
          :error="tokenEnvError"
          hint="只填变量名，不填令牌本身；必须以 MCP_ 开头，由运维在服务器上设置"
          @blur="touched.tokenEnv = true"
        />

        <BaseInput
          v-model="form.headersText"
          label="自定义请求头（可选）"
          type="text"
          :rows="3"
          placeholder="X-Api-Key: MCP_HEADER_X_API_KEY"
          hint="每行一个「请求头: MCP_环境变量」。值同样只存环境变量引用"
        />
      </template>

      <template v-else>
        <BaseInput
          v-model="form.command"
          label="启动命令"
          placeholder="python"
          :error="commandError"
          hint="必须是服务端预先登记的白名单命令，否则后端会拒绝"
          @blur="touched.command = true"
        />
        <BaseInput
          v-model="form.argsText"
          label="参数（每行一个）"
          :rows="4"
          placeholder="-m&#10;my_mcp_server"
          hint="按行拆分，不做 shell 解析；不支持一次填多个命令"
        />
      </template>

      <label class="check">
        <input v-model="form.enabled" type="checkbox" />
        <span>创建后立即启用（未启用时不会建立连接）</span>
      </label>

      <p v-if="localError || error" class="form-error">{{ localError || error }}</p>

      <p class="form-note">
        安全说明：配置只会保存连接参数与环境变量名，不会保存令牌明文；
        保存成功后状态是「未连接」，需要再点「连接」或「测试连接」。
      </p>
    </div>

    <template #footer>
      <span class="grow" />
      <BaseButton :disabled="submitting" @click="emit('close')">取消</BaseButton>
      <BaseButton variant="primary" :loading="submitting" @click="submit">保存并登记</BaseButton>
    </template>
  </BaseDialog>
</template>

<style scoped>
.form { display: grid; gap: var(--space-4); }
.form-row { display: grid; gap: 6px; }
.field-label { font-size: var(--fs-12); font-weight: 600; color: var(--gray-700); }
.segmented {
  display: inline-flex;
  padding: 3px;
  gap: 3px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: var(--radius-full);
  width: fit-content;
}
.segment {
  border: 0;
  background: transparent;
  padding: 6px 14px;
  border-radius: var(--radius-full);
  font: inherit;
  font-size: var(--fs-12);
  color: var(--muted);
  cursor: pointer;
}
.segment.is-active { background: var(--surface); color: var(--text-strong); box-shadow: var(--shadow-xs); }
.check { display: flex; align-items: center; gap: 8px; font-size: var(--fs-12); color: var(--muted); }
.form-error {
  margin: 0; padding: 8px 10px;
  font-size: var(--fs-12); color: var(--bad);
  background: var(--bad-soft); border: 1px solid var(--bad-border); border-radius: var(--radius-sm);
}
.form-note { margin: 0; font-size: var(--fs-11); color: var(--faint); line-height: var(--lh-relaxed); }
.grow { flex: 1; }
</style>
