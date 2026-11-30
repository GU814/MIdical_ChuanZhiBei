/**
 * 跨页指令通道。
 *
 * 为什么必须绕一道:小程序 `switchTab` **不支持 query 参数**,而咨询页/记录页/我的
 * 都是 tab 页。想"说完话直接进入问诊页并且把那句话发出去",只能在跳转前把动作
 * 塞到 storage,由目标页 onShow 取走。
 *
 * 三重保证幂等:
 *  1) `consume` 先 `removeStorageSync` 再返回 —— 天然原子,重复调用拿不到第二次;
 *  2) 页面内再维护一个 consumed 集合,兜住 eventCenter 与 onShow 同时触发的情况;
 *  3) 8s TTL,页面没来得及消费就自动失效,不会在半小时后突然跳转。
 */

import Taro from '@tarojs/taro';
import type { ActionId, PageKey, PendingIntent, Slots } from './types';

export const PENDING_KEY = 'mb_pending_intent';
export const PENDING_EVENT = 'mb:pending-intent';
const DEFAULT_TTL = 8000;

const consumed = new Set<string>();

function uid(): string {
  return `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
}

export function publishPendingIntent(
  payload: {
    intent: string;
    action: ActionId;
    slots?: Slots;
    targetPage: PageKey;
    source?: PendingIntent['source'];
  },
  ttl = DEFAULT_TTL,
): PendingIntent {
  const now = Date.now();
  const full: PendingIntent = {
    id: uid(),
    intent: payload.intent,
    action: payload.action,
    slots: payload.slots || {},
    targetPage: payload.targetPage,
    source: payload.source || 'voice',
    created_at: now,
    expires_at: now + ttl,
  };
  try {
    Taro.setStorageSync(PENDING_KEY, full);
  } catch {
    /* 存储写失败时无法跨页投递,页面 onShow 会拿不到 —— 属于极端情况,不额外兜底 */
  }
  // ⚠️ 这里**故意不**触发 eventCenter。
  // 原因:tab 页切走后组件仍挂载,若广播出去,后台页面的处理函数会先响应
  // (例如在问诊页说「打开最新记录」,记录页在后台就把详情页 push 了)。
  // 同页动作由 executor 直接 trigger(见 executor.runAction 的 here===home 分支),
  // 跨页动作只走 storage + 目标页 onShow 消费。
  return full;
}

/** 供页面消费。返回 null 表示"这条不是给我的/已过期/已消费"。 */
export function consumePendingIntent(page: PageKey): PendingIntent | null {
  let saved: PendingIntent | '' = '';
  try {
    saved = Taro.getStorageSync(PENDING_KEY);
  } catch {
    return null;
  }
  if (!saved) return null;
  if (saved.targetPage !== page) return null;
  if (Date.now() > saved.expires_at) {
    try {
      Taro.removeStorageSync(PENDING_KEY);
    } catch {
      /* ignore */
    }
    return null;
  }
  if (consumed.has(saved.id)) return null;

  try {
    Taro.removeStorageSync(PENDING_KEY);
  } catch {
    /* ignore */
  }
  consumed.add(saved.id);
  return saved;
}

export function currentPagePath(): PageKey | '' {
  try {
    const pages = Taro.getCurrentPages();
    const cur = pages[pages.length - 1];
    return (cur?.route as PageKey) || '';
  } catch {
    return '';
  }
}
