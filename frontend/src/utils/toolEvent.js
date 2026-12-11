/**
 * 把 SSE `tool` 事件转换成执行步骤展示数据。
 *
 * 关键约束（P0-03）：
 *   - status=error / ok=false 表示检索服务异常，不能显示成「命中 0 条」；
 *   - status=no_docs 才是「检索正常完成，但知识库没有相关内容」；
 *   - 旧后端没有 status 字段时，按成功处理，保持兼容。
 */
export function describeToolEvent(data = {}) {
  const name = data.name || "tool";
  const files = Array.isArray(data.filenames) ? data.filenames : [];
  const isError = data.ok === false || data.status === "error";

  if (isError) {
    return {
      icon: "alert-circle",
      label: `检索失败 · ${name}`,
      detail: String(data.message || "知识库服务暂时不可用，请稍后重试"),
      tone: "error",
    };
  }

  return {
    icon: "database",
    label: `工具执行完成 · ${name}`,
    detail: `命中 ${data.count ?? 0} 条${files.length ? ` · ${files.join("、")}` : ""}`,
    tone: "tool",
  };
}
