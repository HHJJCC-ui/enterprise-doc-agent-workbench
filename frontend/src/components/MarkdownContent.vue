<script setup>
/**
 * Markdown 渲染器 —— 结构化白名单渲染，零依赖、无 v-html。
 * 代码块带复制按钮；表格独立滚动；流式输出时可显示打字光标。
 */
import { computed, ref } from "vue";

import AppIcon from "@/components/AppIcon.vue";
import { InlineSpans, parseMarkdown } from "@/utils/markdown";

const props = defineProps({
  text: { type: String, default: "" },
  streaming: { type: Boolean, default: false },
});

const blocks = computed(() => parseMarkdown(props.text));
const copied = ref(-1);

async function copyCode(code, index) {
  try {
    await navigator.clipboard.writeText(code);
    copied.value = index;
    setTimeout(() => {
      if (copied.value === index) copied.value = -1;
    }, 1600);
  } catch {
    // 剪贴板不可用（非安全上下文）时静默失败，不打断阅读
    copied.value = -1;
  }
}
</script>

<template>
  <div class="md">
    <template v-for="(b, bi) in blocks" :key="bi">
      <component :is="`h${b.level}`" v-if="b.type === 'heading'">
        <InlineSpans :spans="b.spans" />
      </component>

      <p v-else-if="b.type === 'paragraph'"><InlineSpans :spans="b.spans" /></p>

      <ul v-else-if="b.type === 'list' && !b.ordered">
        <li v-for="(item, li) in b.items" :key="li"><InlineSpans :spans="item" /></li>
      </ul>
      <ol v-else-if="b.type === 'list'">
        <li v-for="(item, li) in b.items" :key="li"><InlineSpans :spans="item" /></li>
      </ol>

      <blockquote v-else-if="b.type === 'quote'"><InlineSpans :spans="b.spans" /></blockquote>

      <hr v-else-if="b.type === 'hr'" />

      <div v-else-if="b.type === 'code'" class="md-code">
        <div class="md-code-bar">
          <span>{{ b.lang || "text" }}</span>
          <button
            class="md-copy"
            :class="{ 'is-copied': copied === bi }"
            type="button"
            :aria-label="copied === bi ? '已复制' : '复制代码'"
            @click="copyCode(b.code, bi)"
          >
            <AppIcon :name="copied === bi ? 'check' : 'copy'" :size="13" />
            {{ copied === bi ? "已复制" : "复制" }}
          </button>
        </div>
        <pre><code>{{ b.code }}</code></pre>
      </div>

      <div v-else-if="b.type === 'table'" class="md-table-wrap">
        <table>
          <thead>
            <tr>
              <th v-for="(cell, ci) in b.head" :key="ci" :style="{ textAlign: b.aligns[ci] || 'left' }">
                <InlineSpans :spans="cell" />
              </th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(row, ri) in b.rows" :key="ri">
              <td v-for="(cell, ci) in row" :key="ci" :style="{ textAlign: b.aligns[ci] || 'left' }">
                <InlineSpans :spans="cell" />
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>
    <span v-if="streaming" class="typing-caret" aria-hidden="true" />
  </div>
</template>
