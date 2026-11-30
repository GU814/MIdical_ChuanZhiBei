/**
 * 执行器:把"意图"变成"页面真的动了"。
 *
 * 分三类:
 *  1) switchTab / navigateTo —— 纯跳转;
 *  2) action + 已在目标页 —— 通过 eventCenter 通知页面内处理函数(不写 storage);
 *  3) action + 不在目标页 —— 先写 pendingIntent 再跳,由目标页 onShow 消费。
 *     (switchTab 不能带 query,这是唯一可靠的做法)
 *
 * 全程查表,不出现 switch(action)。
 */

import Taro from '@tarojs/taro';
import { ACTION_HOME_PAGE } from './registry';
import { currentPagePath, publishPendingIntent } from './pendingIntent';
import type { ActionId, IntentMatch, PageKey, Slots } from './types';

/** 页内动作事件:页面订阅后自行执行(consult 的发送、family 的打开弹层等) */
export const ACTION_EVENT = 'mb:action-pending';

/**
 * 语音识别文本投递事件。
 *
 * 用途:浮球识别出了一句话,但意图引擎没匹配到任何指令(典型:口述症状而被噪声/断句带偏)。
 * 以前这种情况只会弹一句"没听懂",识别出来的文字**直接被丢弃**,用户说完了什么都看不到。
 * 现在把文本投递给当前页 —— 有输入框的页面(问诊页)直接填进输入框,用户可以改完再发。
 */
export const VOICE_TEXT_EVENT = 'mb:voice-text';

const TAB_PAGES: PageKey[] = [
  'pages/index/index',
  'pages/consult/index',
  'pages/records/index',
  'pages/profile/index',
];

export function isTabPage(page: PageKey): boolean {
  return TAB_PAGES.includes(page);
}

export interface ActionPayload {
  action: ActionId;
  slots: Slots;
  intent: string;
}

function qs(params?: Record<string, string>): string {
  if (!params) return '';
  const parts = Object.keys(params)
    .filter((k) => params[k] != null && params[k] !== '')
    .map((k) => `${encodeURIComponent(k)}=${encodeURIComponent(params[k])}`);
  return parts.length ? `?${parts.join('&')}` : '';
}

export type RunOutcome =
  | { status: 'inline' }        // 由浮球自己处理(紧急求助/自控)
  | { status: 'handled' }       // 已在本页触发
  | { status: 'navigating' }    // 已跳转并在目标页排队
  | { status: 'failed'; reason: string };

/** 只做跳转类意图 */
export async function runRoute(match: IntentMatch): Promise<RunOutcome> {
  const def = match.intent;
  if (!def) return { status: 'failed', reason: 'no_intent' };
  const route = def.route;

  try {
    if (route.type === 'switchTab') {
      await Taro.switchTab({ url: route.url });
      return { status: 'handled' };
    }
    if (route.type === 'navigateTo') {
      await Taro.navigateTo({ url: `${route.url}${qs(route.params)}` });
      return { status: 'handled' };
    }
    if (route.type === 'action') {
      return await runAction(route.action, match.slots, def.id);
    }
    // 识别失败兜底:刻意不跳页。由浮球自己用气泡提示"没听懂"。
    if (route.type === 'none') {
      return { status: 'inline' };
    }
  } catch (err) {
    return { status: 'failed', reason: 'navigate_failed' };
  }
  return { status: 'failed', reason: 'no_route' };
}

/** 页内动作:就地触发或跨页投递 */
export async function runAction(
  action: ActionId,
  slots: Slots,
  intentId: string,
): Promise<RunOutcome> {
  // 紧急与自控一律由浮球内部消化,不涉及页面
  if (action.indexOf('emergency_') === 0 || action.indexOf('assistant_') === 0) {
    return { status: 'inline' };
  }

  const home = ACTION_HOME_PAGE[action];
  if (!home) return { status: 'failed', reason: 'no_home_page' };

  const payload: ActionPayload = { action, slots, intent: intentId };
  const here = currentPagePath();

  if (here === home) {
    Taro.eventCenter.trigger(ACTION_EVENT, payload);
    return { status: 'handled' };
  }

  // 跨页:先排队再跳。故意不传 query(query 会污染业务参数,且 switchTab 根本不支持)
  publishPendingIntent({
    intent: intentId,
    action,
    slots,
    targetPage: home,
    source: 'voice',
  });

  try {
    if (isTabPage(home)) {
      await Taro.switchTab({ url: `/${home}` });
    } else {
      await Taro.navigateTo({ url: `/${home}` });
    }
    return { status: 'navigating' };
  } catch {
    return { status: 'failed', reason: 'navigate_failed' };
  }
}
