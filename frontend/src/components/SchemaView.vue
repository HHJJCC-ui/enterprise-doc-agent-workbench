<script setup>
/**
 * JSON Schema 的「可读化」渲染。
 *
 * 🔴 需求明确要求：参数 Schema 必须友好展示，不能把复杂 JSON 原样铺在页面上。
 *    所以这里把 schema 拆成「参数名 / 类型 / 必填 / 说明 / 约束」五行结构，
 *    嵌套对象只展示子字段名，数组展示元素类型，枚举展示可选值。
 *
 * 不做的事：不推断默认值、不补全描述、不改写后端给的 schema。
 */
import { computed } from "vue";

const props = defineProps({
  schema: { type: Object, default: null },
});

const REQUIRED_EMPTY = "—";

const properties = computed(() => {
  const s = props.schema;
  if (!s || typeof s !== "object") return [];
  const props_ = s.properties && typeof s.properties === "object" ? s.properties : null;
  if (!props_) return [];
  const required = Array.isArray(s.required) ? s.required.map(String) : [];
  return Object.entries(props_).map(([name, raw]) => {
    const p = raw && typeof raw === "object" ? raw : {};
    return {
      name,
      type: typeLabel(p),
      required: required.includes(name),
      description: p.description ? String(p.description) : "",
      constraints: constraintText(p),
    };
  });
});

/** schema 里既没有 properties 也不是对象时，用一行说明兜底，不铺 JSON。 */
const fallback = computed(() => {
  const s = props.schema;
  if (!s || typeof s !== "object") return "";
  if (properties.value.length) return "";
  const type = s.type ? String(s.type) : "未声明类型";
  const desc = s.description ? ` · ${String(s.description)}` : "";
  return `参数定义：${type}${desc}`;
});

function typeLabel(prop) {
  if (!prop) return REQUIRED_EMPTY;
  const t = prop.type ? String(prop.type) : "";
  if (t === "array") {
    const item = prop.items && typeof prop.items === "object" ? prop.items : {};
    const inner = item.type
      ? String(item.type)
      : item.properties && typeof item.properties === "object"
        ? "object"
        : "";
    return inner ? `array<${inner}>` : "array";
  }
  if (t === "object") {
    const keys = prop.properties && typeof prop.properties === "object"
      ? Object.keys(prop.properties)
      : [];
    return keys.length ? `object { ${keys.join(", ")} }` : "object";
  }
  return t || REQUIRED_EMPTY;
}

function constraintText(prop) {
  const parts = [];
  if (Array.isArray(prop.enum) && prop.enum.length) {
    parts.push(`可选值：${prop.enum.map((v) => String(v)).join(" / ")}`);
  }
  if (prop.default !== undefined && prop.default !== null) {
    parts.push(`默认 ${String(prop.default)}`);
  }
  if (prop.minimum !== undefined) parts.push(`最小 ${prop.minimum}`);
  if (prop.maximum !== undefined) parts.push(`最大 ${prop.maximum}`);
  if (prop.format) parts.push(`格式 ${prop.format}`);
  if (prop.pattern) parts.push(`匹配 ${prop.pattern}`);
  return parts.join("；");
}
</script>

<template>
  <div class="schema-view">
    <div v-if="properties.length" class="schema-table-wrap">
      <table class="table schema-table">
        <thead>
          <tr>
            <th>参数</th>
            <th>类型</th>
            <th>必填</th>
            <th>说明</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="p in properties" :key="p.name">
            <td><code>{{ p.name }}</code></td>
            <td class="schema-type">{{ p.type }}</td>
            <td>
              <span v-if="p.required" class="schema-required">必填</span>
              <span v-else class="faint">可选</span>
            </td>
            <td>
              <div>{{ p.description || "—" }}</div>
              <div v-if="p.constraints" class="schema-constraint">{{ p.constraints }}</div>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <p v-else-if="fallback" class="schema-fallback">{{ fallback }}</p>
    <p v-else class="schema-fallback faint">后端未提供参数定义。</p>
  </div>
</template>

<style scoped>
.schema-table { font-size: var(--fs-12); }
.schema-table th { white-space: nowrap; }
.schema-table td { vertical-align: top; }
.schema-type { font-family: var(--mono); color: var(--muted); white-space: nowrap; }
.schema-required {
  font-size: var(--fs-11);
  font-weight: 650;
  color: var(--bad);
  background: var(--bad-soft);
  border: 1px solid var(--bad-border);
  border-radius: var(--radius-full);
  padding: 1px 7px;
}
.schema-constraint { margin-top: 3px; font-size: var(--fs-11); color: var(--faint); }
.schema-fallback { margin: 0; font-size: var(--fs-12); color: var(--muted); }
.schema-table-wrap { border: 1px solid var(--border); border-radius: var(--radius-sm); overflow: hidden; }
</style>
