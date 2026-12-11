/**
 * 单轮用户提问的请求生命周期（F-03 / B-02 前端侧）。
 *
 * 🔴 F-B02 之后 req.id 不再是本地序号，而是**标准 UUIDv4**，
 *    并作为 `Idempotency-Key` 请求头同时送给 /chat/stream 与它的
 *    降级 /chat/agent。两条链路由此共享后端 agent_requests 的同一行。
 *
 * 它仍然只负责前端侧这三件事：
 *   1. 前端重复提交保护（同一时刻只允许一轮在途请求）；
 *   2. 同一轮降级调用保护（一轮最多一次 /chat/agent）；
 *   3. 旧请求响应隔离（迟到帧、finally 不污染新请求）。
 * 🔴 它**不进请求体**：StreamRequest / AgentRequest 仍只有
 *    {question, thread_id}，L9 契约零变更。
 * 🔴 它**不提供执行幂等**：真正的执行资格判定在后端
 *    IdempotencyService.claim()（B-02 T3/T5a/T5b）。
 *
 * 一个 token（req）= 一轮用户主动提交 = 一个 Idempotency-Key
 * = 一个 AbortController = 一个 assistant 消息对象。
 *
 * 为什么是独立模块：这段状态机不依赖 Vue，可在 Node 里直接 import 做内存测试，
 * 把「重复降级 / 旧请求覆盖新请求」这类竞态变成可证伪的断言。
 * 状态互斥用单个 phase 表达，不堆叠多个全局布尔：
 *   "active"    在途且仍负责页面；"cancelled" 用户停止 / 会话作废；"settled" 已收尾。
 *   gotAnswer / fallbackStarted 是本轮业务事实，跟着 token 走，不放在组件作用域。
 */
import { createIdempotencyKey } from "./idempotency.js";

/**
 * 哪些 HTTP 状态属于「重试也解决不了」——不进降级链路（F-B02 / F6）。
 * 401/403：认证授权问题（R-04）；409：后端已判定冲突 / 冻结，
 * 再用同一个 Idempotency-Key 打 /chat/agent 必然还是 409。
 */
export function shouldSkipFallback(status) {
  return status === 401 || status === 403 || status === 409;
}

export function createRequestLifecycle() {
  let active = null;

  /** 每次「用户主动提交」调用一次：生成新的 Idempotency-Key 并接管共享状态。 */
  function begin() {
    const req = {
      id: createIdempotencyKey(),
      ctrl: null,
      assistant: null,
      phase: "active",
      gotAnswer: false,
      fallbackStarted: false,
    };
    active = req;
    return req;
  }

  /** 身份守卫：该 token 是否仍是当前请求（不判断是否已取消/已收尾）。 */
  function isActive(req) {
    return Boolean(req) && active === req;
  }

  /** 写入守卫：身份有效且本轮仍处于 active。迟到帧 / 取消 / 已收尾一律 false。 */
  function isLive(req) {
    return isActive(req) && req.phase === "active";
  }

  /**
   * 降级闸门：同一轮最多成功一次。
   * 重复异常、重复回调、已有有效答案、已取消、已被新请求接管 → 一律 false。
   */
  function claimFallback(req) {
    if (!isLive(req) || req.gotAnswer || req.fallbackStarted) return false;
    req.fallbackStarted = true;
    return true;
  }

  /**
   * 用户停止生成 / 切换会话 / 组件卸载：立刻让本轮所有回调失效，
   * 并交出「当前请求」位置，使新提问无需等旧请求的 finally 就能发起。
   * 旧 finally 仍会在「没有新请求接管」时清理共享状态（见 canRelease）。
   */
  function invalidate() {
    const req = active;
    if (!req) return null;
    req.phase = "cancelled";
    active = null;
    return req;
  }

  /** finally 用：本轮是否仍被允许清理 running / ctrl / currentAssistant。 */
  function canRelease(req) {
    return active === req || active === null;
  }

  /** 收尾；返回 true 表示调用方可以安全清理共享状态。 */
  function finish(req) {
    if (!req || req.phase === "settled") return false;
    req.phase = "settled";
    if (!canRelease(req)) return false; // 新请求已接管 → 绝不触碰共享状态
    if (active === req) active = null;
    return true;
  }

  return {
    begin,
    isActive,
    isLive,
    claimFallback,
    invalidate,
    canRelease,
    finish,
    current: () => active,
  };
}
