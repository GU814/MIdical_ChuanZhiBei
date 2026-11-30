/**
 * L2 意图解析接口客户端。
 *
 * 超时策略:后端自己会在 2.5s 内返回 fallback,但网络抖动时不能让浮球一直转圈。
 * 这里再加一层 2.8s 硬超时(Promise.race),超时即返回 null 由 matcher 走本地兜底。
 * 底层请求不取消也没关系——它返回的结果没人用,不会产生副作用。
 */

import { request } from '../api';
import type { RouteTarget, Slots } from './types';

export interface AssistantCommandResponse {
  intent: string;
  slots: Slots;
  confidence: number;
  route: RouteTarget;
  reply: string;
  source: 'rule' | 'llm' | 'fallback' | string;
  latency_ms?: number;
  reason?: string;
}

/**
 * 前端等待 L2 的超时。必须 **大于** 后端 config.ASSISTANT_LLM_TIMEOUT_MS(3000),
 * 否则后端还在算、前端已放弃,服务端白跑一次且拿不到任何结果。
 */
const L2_TIMEOUT_MS = 3500;

function withTimeout<T>(p: Promise<T>, ms: number): Promise<T | null> {
  return new Promise<T | null>((resolve) => {
    let done = false;
    const timer = setTimeout(() => {
      if (!done) {
        done = true;
        resolve(null);
      }
    }, ms);
    p.then((v) => {
      if (!done) {
        done = true;
        clearTimeout(timer);
        resolve(v);
      }
    }).catch(() => {
      if (!done) {
        done = true;
        clearTimeout(timer);
        resolve(null);
      }
    });
  });
}

export async function askCommand(
  text: string,
  page: string,
  recentIntents: string[] = [],
): Promise<AssistantCommandResponse | null> {
  return withTimeout(
    request<AssistantCommandResponse>({
      url: '/api/assistant/command',
      method: 'POST',
      data: { text, context: { page, recent_intents: recentIntents.slice(0, 5) } },
    }),
    L2_TIMEOUT_MS,
  );
}
