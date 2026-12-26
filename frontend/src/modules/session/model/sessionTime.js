/** 将服务端 UTC 时间补齐到微秒，保证同秒内的消息按真实顺序比较。 */
export function normalizeServerUtcForCompare(value) {
  return value.replace(/(?:\.(\d+))?Z$/, (_, fraction = '') => `.${fraction.padEnd(6, '0')}Z`)
}
