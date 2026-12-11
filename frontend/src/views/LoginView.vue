<script setup>
/**
 * 登录 / 注册页 —— ZHISHU Enterprise AI Workspace
 * 表单校验规则与后端 Pydantic 模型逐条对齐（前端校验只是提前反馈，不是安全边界）：
 *   UserCreate  username 3–50 / ^[a-zA-Z0-9_]+$ / password ≥8 且 UTF-8 ≤72 字节
 *   UserLogin   username 1–50 / password 1–128
 *
 * 🔴 认证链路（api.login / api.register / GET /auth/me / JWT / redirect 跳转）完全沿用原有实现。
 * 🔴 密码显隐只切换 input 的 type，不改动、不持久化、不打印密码本身。
 * 🔴 登录失败文案由后端返回（401 不区分「用户不存在 / 密码错误」，防枚举），前端不自行区分。
 */
import { computed, ref } from "vue";
import { useRoute, useRouter } from "vue-router";

import { ApiError } from "@/api/client";
import AppIcon from "@/components/AppIcon.vue";
import AuthBrandPanel from "@/components/AuthBrandPanel.vue";
import BaseButton from "@/components/BaseButton.vue";
import BaseInput from "@/components/BaseInput.vue";
import BrandLogo from "@/components/BrandLogo.vue";
import { authBusy, login, register } from "@/composables/useAuth";
import { toast } from "@/composables/useToast";

const route = useRoute();
const router = useRouter();

const mode = ref("login"); // login | register
const form = ref({ username: "", password: "", confirm: "" });
const errors = ref({ username: "", password: "", confirm: "" });
const submitErr = ref("");
const showPassword = ref(false);

const isRegister = computed(() => mode.value === "register");
const submitText = computed(() => {
  if (authBusy.value) return isRegister.value ? "注册中…" : "登录中…";
  return isRegister.value ? "注册并登录" : "登录";
});

function switchMode(next) {
  if (mode.value === next) return;
  mode.value = next;
  errors.value = { username: "", password: "", confirm: "" };
  submitErr.value = "";
  form.value.password = "";
  form.value.confirm = "";
}

/** 输入时清除对应字段的过时错误；完整校验仍在提交时执行（规则不变）。 */
function clearError(key) {
  if (errors.value[key]) errors.value[key] = "";
  if (submitErr.value) submitErr.value = "";
}

/** bcrypt 的 72 字节上限按字节算，不是字符数。 */
function utf8Bytes(s) {
  return new TextEncoder().encode(s).length;
}

function validate() {
  const username = form.value.username.trim();
  const password = form.value.password;
  const e = { username: "", password: "", confirm: "" };

  if (!username) e.username = "请输入用户名";
  else if (username.length > 50) e.username = "用户名最多 50 个字符";
  else if (isRegister.value) {
    if (username.length < 3) e.username = "用户名至少 3 个字符";
    else if (!/^[a-zA-Z0-9_]+$/.test(username)) e.username = "用户名只能包含字母、数字、下划线";
  }

  if (!password) e.password = "请输入密码";
  else if (isRegister.value) {
    if (password.length < 8) e.password = "密码至少 8 个字符";
    else if (utf8Bytes(password) > 72) e.password = `密码过长：UTF-8 编码后 ${utf8Bytes(password)} 字节，上限 72 字节`;
  }

  if (isRegister.value && form.value.confirm !== password) e.confirm = "两次输入的密码不一致";

  errors.value = e;
  return !e.username && !e.password && !e.confirm;
}

async function onSubmit() {
  submitErr.value = "";
  if (!validate()) return;

  const username = form.value.username.trim();
  const password = form.value.password;

  try {
    if (isRegister.value) {
      await register(username, password);
      toast("ok", "注册成功", `账号 ${username} 已创建，正在为你登录…`);
    }
    await login(username, password);
    toast("ok", "登录成功", `欢迎回来，${username}`);
    const redirect = typeof route.query.redirect === "string" ? route.query.redirect : "";
    router.replace(redirect && redirect !== "/login" ? redirect : { name: "dashboard" });
  } catch (err) {
    const e = err instanceof ApiError ? err : new ApiError(String((err && err.message) || err));
    submitErr.value = e.message;
    toast("bad", isRegister.value ? "注册失败" : "登录失败", e.message);
  }
}
</script>

<template>
  <div class="lv-page">
    <AuthBrandPanel />

    <main class="lv-panel">
      <div class="lv-card">
        <!-- 移动端品牌行：品牌区收缩为横幅后，表单侧保留品牌识别 -->
        <div class="lv-card-brand">
          <BrandLogo :size="26" decorative />
          <strong>知枢 <em>ZHISHU</em></strong>
        </div>

        <div class="lv-head">
          <h1>{{ isRegister ? "创建账户" : "欢迎回来" }}</h1>
          <p>{{ isRegister ? "注册后即可使用企业知识与智能体工作台" : "登录后继续使用你的知识库与会话" }}</p>
        </div>

        <div class="lv-tabs" role="group" aria-label="登录或注册">
          <button
            type="button"
            class="lv-tab"
            :class="{ 'is-active': mode === 'login' }"
            :aria-pressed="mode === 'login'"
            @click="switchMode('login')"
          >登录</button>
          <button
            type="button"
            class="lv-tab"
            :class="{ 'is-active': mode === 'register' }"
            :aria-pressed="mode === 'register'"
            @click="switchMode('register')"
          >注册</button>
        </div>

        <form class="lv-form" novalidate @submit.prevent="onSubmit">
          <BaseInput
            id="a-user"
            :model-value="form.username"
            label="用户名"
            :placeholder="isRegister ? '3–50 位字母 / 数字 / 下划线' : '请输入用户名'"
            autocomplete="username"
            :error="errors.username"
            @update:model-value="form.username = $event; clearError('username')"
          />

          <div class="field" :class="{ 'has-error': !!errors.password }">
            <label for="a-pass">密码</label>
            <div class="lv-pass-wrap">
              <input
                id="a-pass"
                v-model="form.password"
                :type="showPassword ? 'text' : 'password'"
                :autocomplete="isRegister ? 'new-password' : 'current-password'"
                :placeholder="isRegister ? '至少 8 个字符' : '请输入密码'"
                @input="clearError('password')"
              />
              <button
                type="button"
                class="lv-eye"
                :title="showPassword ? '隐藏密码' : '显示密码'"
                :aria-label="showPassword ? '隐藏密码' : '显示密码'"
                :aria-pressed="showPassword"
                @click="showPassword = !showPassword"
              >
                <!-- 显隐只切换 input 的 type，不改动密码值 -->
                <svg v-if="showPassword" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19M14.12 14.12a3 3 0 1 1-4.24-4.24" />
                  <line x1="1" y1="1" x2="23" y2="23" />
                </svg>
                <svg v-else viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                  <path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7-10-7-10-7z" />
                  <circle cx="12" cy="12" r="3" />
                </svg>
              </button>
            </div>
            <div v-if="errors.password" class="err">{{ errors.password }}</div>
            <div v-else-if="isRegister" class="hint-text">当前 {{ utf8Bytes(form.password) }} / 72 字节（UTF-8）</div>
          </div>

          <BaseInput
            v-if="isRegister"
            id="a-confirm"
            :model-value="form.confirm"
            type="password"
            label="确认密码"
            placeholder="再输入一次"
            autocomplete="new-password"
            :error="errors.confirm"
            @update:model-value="form.confirm = $event; clearError('confirm')"
          />

          <p v-if="submitErr" class="lv-submit-err" role="alert" aria-live="polite">
            <AppIcon name="alert-circle" :size="14" />
            <span>{{ submitErr }}</span>
          </p>

          <BaseButton class="lv-submit" variant="primary" size="lg" type="submit" :loading="authBusy" :disabled="authBusy">
            {{ submitText }}
          </BaseButton>
        </form>

        <p class="lv-foot">
          真实调用 <code>{{ isRegister ? "POST /api/v1/auth/register" : "POST /api/v1/auth/login" }}</code>
          · 登录成功后由 <code>GET /api/v1/auth/me</code> 确认身份
        </p>
      </div>
    </main>
  </div>
</template>

<style scoped>
.lv-page {
  min-height: 100vh;
  display: grid;
  grid-template-columns: minmax(0, 1.05fr) minmax(0, 1fr);
  background: var(--surface);
}

.lv-panel {
  display: flex;
  align-items: center;
  justify-content: center;
  padding: var(--space-9) var(--space-6);
  min-width: 0;
}

.lv-card {
  width: 100%;
  max-width: 440px;
  padding: var(--space-7);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  background: var(--surface);
  box-shadow: var(--shadow-md);
}

/* 移动端品牌行（桌面由品牌区承担品牌识别） */
.lv-card-brand { display: none; align-items: center; gap: var(--space-2); margin-bottom: var(--space-5); }
.lv-card-brand strong { font-size: var(--fs-14); font-weight: 650; color: var(--text-strong); }
.lv-card-brand em { font-style: normal; font-size: var(--fs-11); font-weight: 600; letter-spacing: 0.14em; color: var(--accent-strong); }

.lv-head { margin-bottom: var(--space-5); }
.lv-head h1 { font-size: var(--fs-22); font-weight: 650; letter-spacing: -0.02em; }
.lv-head p { margin-top: 6px; font-size: var(--fs-13); color: var(--muted); }

.lv-tabs {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 4px;
  background: var(--surface-3);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  padding: 4px;
  margin-bottom: var(--space-5);
}
.lv-tab {
  appearance: none;
  border: none;
  background: transparent;
  font: inherit;
  font-size: var(--fs-13);
  font-weight: 550;
  color: var(--muted);
  padding: 7px 0;
  border-radius: var(--radius-xs);
  cursor: pointer;
  transition: background var(--dur-fast) var(--ease), color var(--dur-fast) var(--ease);
}
.lv-tab:hover { color: var(--text); }
.lv-tab.is-active { background: var(--surface); color: var(--text-strong); font-weight: 650; box-shadow: var(--shadow-xs); }
.lv-tab:focus-visible { outline: 2px solid var(--brand); outline-offset: -2px; }

.lv-form { display: grid; gap: var(--space-4); }

/* 密码字段：显隐按钮叠在输入框右侧，只切换 type */
.lv-pass-wrap { position: relative; min-width: 0; }
.lv-pass-wrap input { padding-right: 44px; }
.lv-eye {
  position: absolute;
  right: 6px;
  top: 50%;
  transform: translateY(-50%);
  width: 32px;
  height: 32px;
  display: grid;
  place-items: center;
  border: none;
  border-radius: var(--radius-xs);
  background: transparent;
  color: var(--faint);
  cursor: pointer;
  transition: color var(--dur-fast) var(--ease), background var(--dur-fast) var(--ease);
}
.lv-eye:hover { color: var(--brand); background: var(--surface-3); }
.lv-eye:focus-visible { outline: 2px solid var(--brand); outline-offset: 1px; }
.lv-eye svg { width: 18px; height: 18px; }

.lv-submit-err {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  margin: 0;
  padding: var(--space-2) var(--space-3);
  border: 1px solid var(--bad-border);
  border-radius: var(--radius-sm);
  background: var(--bad-soft);
  color: var(--bad);
  font-size: var(--fs-12);
  line-height: 1.55;
  word-break: break-word;
}
.lv-submit-err svg { flex: 0 0 auto; margin-top: 2px; }

.lv-submit { width: 100%; min-height: 44px; margin-top: var(--space-1); font-size: var(--fs-14); }

.lv-foot { margin: var(--space-5) 0 0; font-size: var(--fs-11); line-height: 1.8; color: var(--faint); text-align: center; }
.lv-foot code { font-family: var(--mono); font-size: var(--fs-11); background: var(--code-bg); padding: 1px 5px; border-radius: 4px; }

@media (max-width: 920px) {
  .lv-page { grid-template-columns: minmax(0, 1fr); }
  .lv-panel { align-items: flex-start; padding: var(--space-6) var(--space-5) var(--space-8); }
  .lv-card { max-width: 100%; padding: var(--space-6) var(--space-5); box-shadow: var(--shadow-sm); }
  .lv-card-brand { display: flex; }
  .lv-submit { min-height: 46px; }
}
</style>
