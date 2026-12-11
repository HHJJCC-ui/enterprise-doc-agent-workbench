/**
 * 工具确认请求的生命周期编排（FE-02）。
 *
 * 为什么从 AgentView 抽出来
 * ------------------------
 * 确认请求与普通提问一样，都是「一次 HTTP 请求 + 一条 SSE 流」，同样会
 * 遇到组件卸载、用户停止、重复点击、迟到帧等问题。修复前 confirmToolCall：
 *   · 没传 AbortSignal → 卸载后旧请求仍继续收流；
 *   · 没走 lifecycle.begin() → submit 闸门失效，旧确认会写新组件状态；
 *   · catch / finally 没有身份守卫 → 旧请求覆盖新状态。
 *
 * 这里把「身份 + 取消 + 状态回写」收进一个不依赖 Vue 的纯逻辑模块，
 * 由 AgentView 注入生命周期与传输函数。这样 Node 里可以直接做内存测试，
 * 和 F-03 的 requestLifecycle 保持同一种可证伪风格。
 *
 * 🔴 前端取消不等于后端一定没执行：取消后只回到 pending 并如实提示，
 *    绝不写成「已取消（未执行）」。真实结果以再次确认返回的 409 / 刷新后的
 *    服务端状态为准。
 */
import { ApiError } from "../api/client.js";
import { CONFIRM_STATUS, canSubmitConfirm } from "./confirm.js";

/** 用户主动取消后的提示：不伪装成"什么都没发生"。 */
export const CONFIRM_ABORT_NOTICE =
  "已取消等待；服务端可能已受理本次确认，如再次确认返回冲突，请刷新页面查看最终状态";

export const CONFIRM_CONFLICT_NOTICE = "（请刷新页面或重新提问）";

/**
 * @param {{
 *   lifecycle: ReturnType<typeof import("./requestLifecycle.js").createRequestLifecycle>,
 *   transport: (payload: object, opts: {signal: AbortSignal, onEvent: (event: string, data: object) => void}) => Promise<unknown>,
 *   now?: () => number,
 * }} deps
 */
export function createConfirmController({ lifecycle, transport, now = () => Date.now() }) {
  /**
   * 提交一次确认 / 拒绝。
   *
   * @param {{
   *   msg: object,
   *   approved: boolean,
   *   payload: object,
   *   hooks?: {
   *     onStart?: (req: object, ctrl: AbortController) => void,
   *     onEvent?: (event: string, data: object, msg: object) => void,
   *     onSettled?: (released: boolean) => void,
   *   },
   * }} args
   * @returns {Promise<{started: boolean, reason?: string, aborted?: boolean, stale?: boolean}>}
   */
  async function submit({ msg, approved, payload, hooks = {} }) {
    const conf = msg && msg.confirm;
    // 只允许「存在且仍是 pending、未过期」的卡片发起确认（防重复点击）。
    if (!conf || !canSubmitConfirm(conf, now())) {
      return { started: false, reason: "not-submittable" };
    }
    // 与普通提问共用同一把闸门：同一时刻只允许一轮在途请求。
    if (lifecycle.current() !== null) {
      return { started: false, reason: "busy" };
    }

    const req = lifecycle.begin();
    const ctrl = new AbortController();
    req.ctrl = ctrl;
    req.assistant = msg;

    conf.status = CONFIRM_STATUS.SUBMITTING;
    conf.error = "";
    hooks.onStart?.(req, ctrl);

    try {
      await transport(payload, {
        signal: ctrl.signal,
        onEvent: (event, data) => {
          // 旧请求（已取消 / 已被新请求接管）的迟到帧一律丢弃。
          if (!lifecycle.isLive(req)) return;
          if (!msg.confirm) return;
          hooks.onEvent?.(event, data, msg);
        },
      });
      // 🔴 请求在取消 / 接管之后才正常结束：真实服务端状态未知，
      //    把卡片放回可点击态，绝不写成"已批准"。
      if (!lifecycle.isActive(req)) {
        if (msg.confirm === conf && conf.status === CONFIRM_STATUS.SUBMITTING) {
          conf.status = CONFIRM_STATUS.PENDING;
          conf.error = CONFIRM_ABORT_NOTICE;
        }
        return { started: true, aborted: false, stale: true };
      }
      // 期间可能来了新的确认（模型又调用了另一个工具）：不覆盖新卡片。
      if (lifecycle.isLive(req) && msg.confirm === conf) {
        conf.status = approved ? CONFIRM_STATUS.APPROVED : CONFIRM_STATUS.REJECTED;
      }
      return { started: true, aborted: false };
    } catch (err) {
      const e = err instanceof ApiError
        ? err
        : new ApiError(String((err && err.message) || err));

      // 🔴 取消 / 卸载：即使本请求已被作废，也要把自己这张卡放回可点击态，
      //    否则卡片会永远停在 submitting 的转圈上。只写本消息自己的卡片，
      //    不会影响新请求的状态。
      if (e.isAborted) {
        if (msg.confirm === conf) {
          conf.status = CONFIRM_STATUS.PENDING;
          conf.error = CONFIRM_ABORT_NOTICE;
        }
        return { started: true, aborted: true, stale: !lifecycle.isActive(req) };
      }

      // 已被切换会话 / 卸载作废，或被新请求接管 → 不写页面、不弹错误。
      if (!lifecycle.isActive(req)) {
        return { started: true, stale: true };
      }
      if (msg.confirm === conf) {
        if (e.status === 409) {
          // 冲突 / 已过期 / 已被处理：重试没有意义，提示刷新。
          conf.status = CONFIRM_STATUS.ERROR;
          conf.error = `${e.message}${CONFIRM_CONFLICT_NOTICE}`;
        } else {
          // 网络类错误：恢复可点击，让用户自己决定是否重试（不自动重试）。
          conf.status = CONFIRM_STATUS.PENDING;
          conf.error = e.message || "确认请求失败，请重试";
        }
      }
      return { started: true, aborted: false, error: e };
    } finally {
      // 🔴 必须无条件调用 finish：它负责把本轮从 lifecycle 里释放，
      //    不能因为调用方没传 onSettled 就跳过（否则提交闸门永远关着）。
      const released = lifecycle.finish(req);
      hooks.onSettled?.(released);
    }
  }

  return { submit };
}
