/**
 * 轻量 Markdown 解析（零依赖、白名单、绝不产生 HTML 字符串）。
 *
 * 🔴 安全约束（项目硬性规范）：模型输出是未清洗文本，绝不能用 v-html。
 *    这里把文本解析成结构化 block / span，全部交给 Vue 的真实元素渲染。
 *    标签、脚本、事件属性都只会以纯文本出现。
 *
 * 支持：标题、段落、粗体/斜体/行内代码、链接（http/https/mailto/相对路径白名单）、
 *       有序/无序列表、引用、分隔线、围栏代码块、表格。
 * 刻意不支持：原始 HTML、图片、脚注等 —— 保持最小可审计面。
 */
import { defineComponent, h } from "vue";

const INLINE_RE = /(\*\*([^*\n]+)\*\*|`([^`\n]+)`|\[([^\]\n]+)\]\(([^)\s]+)\)|\*([^*\n]+)\*)/g;

/** 只允许安全协议，避免 javascript: 之类被绑到 href 上 */
function safeHref(raw) {
  const v = String(raw || "").trim();
  if (/^(https?:\/\/|mailto:|\/|#)/i.test(v)) return v;
  return null;
}

export function parseInline(text) {
  const src = String(text ?? "");
  const out = [];
  let last = 0;
  let m;
  INLINE_RE.lastIndex = 0;
  while ((m = INLINE_RE.exec(src)) !== null) {
    if (m.index > last) out.push({ type: "text", text: src.slice(last, m.index) });
    if (m[2] !== undefined) out.push({ type: "strong", text: m[2] });
    else if (m[3] !== undefined) out.push({ type: "code", text: m[3] });
    else if (m[4] !== undefined && m[5] !== undefined) {
      const href = safeHref(m[5]);
      if (href) out.push({ type: "link", text: m[4], href });
      else out.push({ type: "text", text: m[0] });
    } else if (m[6] !== undefined) out.push({ type: "em", text: m[6] });
    last = m.index + m[0].length;
  }
  if (last < src.length) out.push({ type: "text", text: src.slice(last) });
  if (!out.length) out.push({ type: "text", text: "" });
  return out;
}

function splitRow(line) {
  let s = line.trim();
  if (s.startsWith("|")) s = s.slice(1);
  if (s.endsWith("|")) s = s.slice(0, -1);
  return s.split("|").map((c) => c.trim());
}

function isBlockStart(lines, i) {
  const l = lines[i];
  return (
    /^\s*```/.test(l) ||
    /^\s{0,3}#{1,6}\s/.test(l) ||
    /^\s*>/.test(l) ||
    /^\s*[-*+]\s/.test(l) ||
    /^\s*\d+[.)]\s/.test(l) ||
    /^\s*(---+|\*\*\*+|___+)\s*$/.test(l)
  );
}

/** @returns {Array<object>} 结构化块，交给 MarkdownContent.vue 渲染 */
export function parseMarkdown(text) {
  const lines = String(text ?? "").replace(/\r\n?/g, "\n").split("\n");
  const blocks = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];

    const fence = /^\s*```(.*)$/.exec(line);
    if (fence) {
      const lang = (fence[1] || "").trim();
      const buf = [];
      i += 1;
      while (i < lines.length && !/^\s*```\s*$/.test(lines[i])) {
        buf.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1;
      blocks.push({ type: "code", lang, code: buf.join("\n") });
      continue;
    }

    if (!line.trim()) { i += 1; continue; }

    if (/^\s*(---+|\*\*\*+|___+)\s*$/.test(line)) {
      blocks.push({ type: "hr" });
      i += 1;
      continue;
    }

    const heading = /^\s{0,3}(#{1,6})\s+(.*)$/.exec(line);
    if (heading) {
      blocks.push({ type: "heading", level: Math.min(heading[1].length, 4), spans: parseInline(heading[2]) });
      i += 1;
      continue;
    }

    if (/^\s*>/.test(line)) {
      const buf = [];
      while (i < lines.length && /^\s*>/.test(lines[i])) {
        buf.push(lines[i].replace(/^\s*>\s?/, ""));
        i += 1;
      }
      blocks.push({ type: "quote", spans: parseInline(buf.join("\n")) });
      continue;
    }

    // 表格：当前行含 |，且下一行是 --- 分隔行
    if (
      line.includes("|") &&
      i + 1 < lines.length &&
      lines[i + 1].includes("-") &&
      /^\s*\|?[\s:|-]+\|[\s:|-]*$/.test(lines[i + 1])
    ) {
      const head = splitRow(line);
      const aligns = splitRow(lines[i + 1]).map((c) =>
        c.startsWith(":") && c.endsWith(":") ? "center" : c.endsWith(":") ? "right" : "left",
      );
      i += 2;
      const rows = [];
      while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
        rows.push(splitRow(lines[i]).map(parseInline));
        i += 1;
      }
      blocks.push({ type: "table", head: head.map(parseInline), rows, aligns });
      continue;
    }

    const ul = /^\s*[-*+]\s+(.*)$/.exec(line);
    const ol = /^\s*\d+[.)]\s+(.*)$/.exec(line);
    if (ul || ol) {
      const ordered = Boolean(ol);
      const items = [];
      while (i < lines.length) {
        const u = /^\s*[-*+]\s+(.*)$/.exec(lines[i]);
        const o = /^\s*\d+[.)]\s+(.*)$/.exec(lines[i]);
        const hit = ordered ? o : u;
        if (!hit) break;
        items.push(parseInline(hit[1]));
        i += 1;
      }
      blocks.push({ type: "list", ordered, items });
      continue;
    }

    const buf = [line];
    i += 1;
    while (i < lines.length && lines[i].trim() && !isBlockStart(lines, i)) {
      buf.push(lines[i]);
      i += 1;
    }
    blocks.push({ type: "paragraph", spans: parseInline(buf.join("\n")) });
  }

  return blocks;
}

/** 行内片段渲染器：全部用真实元素，无 innerHTML */
export const InlineSpans = defineComponent({
  name: "InlineSpans",
  props: { spans: { type: Array, default: () => [] } },
  setup(props) {
    return () =>
      props.spans.map((s, i) => {
        if (s.type === "strong") return h("strong", { key: i }, s.text);
        if (s.type === "em") return h("em", { key: i }, s.text);
        if (s.type === "code") return h("code", { key: i, class: "inline" }, s.text);
        if (s.type === "link")
          return h("a", { key: i, href: s.href, target: "_blank", rel: "noopener noreferrer" }, s.text);
        return h("span", { key: i }, s.text);
      });
  },
});
