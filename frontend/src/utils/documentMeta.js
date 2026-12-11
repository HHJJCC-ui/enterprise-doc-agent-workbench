/**
 * 文档管理页共享的展示元数据（纯常量 / 纯函数，不含任何请求逻辑）。
 *
 * 🔴 后端 DocumentRead 没有 file_type 字段：EXT_LABEL 只用于「按文件名扩展名推断」的展示，
 *    且只覆盖后端 rag/loaders.SUPPORTED_EXTENSIONS 真实支持的 7 种扩展名。
 * 🔴 后端状态为 pending / ready / failed / deleting（RAG-01 新增）；
 *    未知值必须中性降级，不能默认显示为成功。
 */

import { DOC_STATUS, isDeletingStatus } from "./documentDeletion.js";

export const EXT_LABEL = Object.freeze({
  txt: "TXT",
  md: "MD",
  markdown: "MD",
  pdf: "PDF",
  docx: "DOCX",
  html: "HTML",
  htm: "HTML",
});

export const STATUS_META = Object.freeze({
  ready: { text: "可检索", tone: "ok" },
  pending: { text: "待索引", tone: "warn" },
  failed: { text: "索引失败", tone: "bad" },
  // 🔴 RAG-01：删除处理中。不可检索、不可编辑、不可重新索引，只能继续删除或重试。
  deleting: { text: "删除中", tone: "info" },
});

/** 从真实 title 的扩展名得到展示用的类型键；识别不出返回空串。 */
export function typeKeyOf(title) {
  const name = String(title || "");
  const dot = name.lastIndexOf(".");
  if (dot < 0 || dot === name.length - 1) return "";
  const ext = name.slice(dot + 1).toLowerCase();
  return EXT_LABEL[ext] || ext.toUpperCase();
}

/** 未知状态回显原始值 + 中性色调，不默认成功。 */
export function statusMetaOf(status) {
  return STATUS_META[status] || { text: String(status || "未知状态"), tone: "" };
}

export { DOC_STATUS, isDeletingStatus };
