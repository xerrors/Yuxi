export type Json = Record<string, unknown>;

/** 必填字段必须是非空字符串，不能把缺失值或对象转换为资源标识。 */
export function requiredString(value: unknown, field: string, ErrorType: new (message: string) => Error = Error): string {
  if (typeof value !== "string" || !value.trim()) throw new ErrorType(`远程响应缺少 ${field}`);
  return value;
}

export interface Remote {
  name: string;
  url: string;
  apiKey?: string;
  apiKeyId?: string;
}

export interface Config {
  current: string;
  remotes: Record<string, Remote>;
}

export interface SseEvent {
  event?: string;
  id?: string;
  data?: string;
}

export class YuxiError extends Error {
  constructor(message: string, public readonly status?: number, public readonly code?: string) {
    super(message);
    this.name = "YuxiError";
  }

  /** 连接中断、限流和服务端故障允许查询回执或重连。 */
  get retryable(): boolean {
    return !this.status || this.status === 429 || this.status >= 500;
  }
}
