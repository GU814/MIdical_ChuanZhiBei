/**
 * 语音精灵「小医」服务层对外出口。
 *
 * 组件(AssistantOrb)只 import 这里,不直接碰 matcher/executor/internal,
 * 这样以后换匹配策略(比如把 L1 换成小模型)时,组件一行都不用改。
 */

export type {
  ActionId,
  IntentDef,
  IntentMatch,
  OrbState,
  PageKey,
  PendingIntent,
  RouteTarget,
  Slots,
} from './types';

export { INTENTS } from './intents';
export { ACTION_HOME_PAGE, allIntents, getIntent, ORB_PAGES } from './registry';
export {
  matchByRule,
  resolveIntent,
  rememberIntent,
  recentIntents,
  isCurrentLocationRequest,
  isConsultRecordsRequest,
  EXECUTE_THRESHOLD,
} from './matcher';
export { ACTION_EVENT, runAction, runRoute, isTabPage } from './executor';
export { consumePendingIntent, currentPagePath, PENDING_EVENT } from './pendingIntent';
export { audioArbiter, busyHint } from './audioArbiter';
export { isWakePhrase, startWakeListener, stopWakeListener } from './wakeListener';
export {
  copyFallbackText,
  describeResult,
  failedReasons,
  lastEmergency,
  locate,
  resultTone,
  triggerEmergency,
} from './emergency';
export type { Coords } from './emergency';

import { EXECUTE_THRESHOLD } from './matcher';
import type { IntentMatch } from './types';

/**
 * 要不要先问一句再执行。
 *
 * 三条独立触发条件:
 *  - 意图自己声明了 confirm(inline/modal);
 *  - danger=true(清数据/退出/删成员),**无视置信度**;
 *  - 置信度落在 0.6~0.8 的"有点像"区间。
 */
export function needsConfirm(match: IntentMatch): boolean {
  if (!match.intent) return false;
  if (match.intent.danger) return true;
  if (match.intent.confirm && match.intent.confirm !== 'none') return true;
  return match.confidence < EXECUTE_THRESHOLD;
}

/** 给用户看的一句确认语:"要给『爸爸』发邀请吗？" */
export function confirmText(match: IntentMatch): string {
  const def = match.intent;
  if (!def) return '你刚才是想？';
  const name = match.slots.name ? `『${match.slots.name}』` : '';
  // 去掉标题里的进度性前缀与疑问尾,避免拼出"正在打开…，确定吗？"
  const clean = def.title.replace(/^(好的，|正在)/, '').replace(/吗$/, '');
  if (def.danger) return `${clean}${name}，确定吗？`;
  return `是要${clean}吗？`;
}
