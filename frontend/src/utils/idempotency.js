/**
 * 幂等键（B-02 / F-B02 前端侧）。
 *
 * 职责边界：只负责「生成 / 校验一个标准 UUIDv4 字符串」。
 * 不发请求、不读 token、不碰 localStorage、不接触 Vue。
 *
 * 🔴 与后端 app/utils/idempotency.py 的 normalize_idempotency_key 对齐：
 *    36 位标准形式、version=4、variant=8/9/a/b、统一小写。
 *    后端 uuid.UUID() 虽接受 32 位无连字符等宽松格式，但 L54 显式要求
 *    key.lower() == str(parsed)，所以这里只产标准形式。
 */

/** 请求头名；后端两个路由都用 Header(alias="Idempotency-Key") 读取。 */
export const IDEMPOTENCY_HEADER = "Idempotency-Key";

/** 8-4-4-4-12，第三段以 4 开头，第四段首位 8/9/a/b。 */
const UUID_V4 =
  /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

/**
 * 校验并返回统一小写形式。
 * 🔴 只在「显式传了 idempotencyKey」时调用：非法值就地抛错，
 *    不发一个必然 422 的请求（那会把前端写错伪装成后端校验失败）。
 *    没传 key 的接口完全不受影响 —— 只拒绝原本就会炸的输入。
 */
export function assertIdempotencyKey(value) {
  if (typeof value !== "string" || !UUID_V4.test(value)) {
    throw new Error("Idempotency-Key 必须是标准 UUIDv4 字符串");
  }
  return value.toLowerCase();
}

/** 16 字节随机数 → 写版本位 / variant 位 → 拼成标准 UUIDv4。 */
function fromRandomBytes() {
  const bytes = new Uint8Array(16);
  globalThis.crypto.getRandomValues(bytes);
  bytes[6] = (bytes[6] & 0x0f) | 0x40; // version 4
  bytes[8] = (bytes[8] & 0x3f) | 0x80; // variant 10xx
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  return [
    hex.slice(0, 8),
    hex.slice(8, 12),
    hex.slice(12, 16),
    hex.slice(16, 20),
    hex.slice(20),
  ].join("-");
}

/**
 * 每一轮「用户主动提交」调用一次，生成全新的 UUIDv4。
 *
 * crypto.randomUUID() 只在 secure context（https / localhost）可用；
 * 用 http://局域网IP:5173 打开时它是 undefined，所以必须有 fallback。
 * getRandomValues() 不要求 secure context，两个分支都能产出合规 key。
 */
export function createIdempotencyKey() {
  const key = globalThis.crypto?.randomUUID
    ? globalThis.crypto.randomUUID()
    : fromRandomBytes();
  return assertIdempotencyKey(key);
}
