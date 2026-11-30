/**
 * 意图注册表索引 + 动作归属页面。
 *
 * 为什么用 Map 而不是 switch:
 * 47 条意图、36 个动作,写成 switch 会变成 200 行分支,新增页面时最容易漏改某处。
 * 这里所有分发都查表,`ACTION_HOME_PAGE` 缺省表示"就在当前页执行,不跳转"。
 */

import { INTENTS } from './intents';
import type { ActionId, IntentDef, PageKey } from './types';

const MAP = new Map<string, IntentDef>();

/** 注册(可重复调用,用于测试或将来按分包懒注册) */
export function registerIntents(list: IntentDef[]): void {
  list.forEach((d) => MAP.set(d.id, d));
}

registerIntents(INTENTS);

export function getIntent(id: string): IntentDef | null {
  return MAP.get(id) || null;
}

export function allIntents(): IntentDef[] {
  return Array.from(MAP.values());
}

/**
 * 动作归属页面。跨页投递(switchTab 不能带参)时,把待执行动作写到这个页面的
 * pendingIntent 里,由该页 onShow 消费。
 *
 * 未列出的动作(emergency_* / assistant_*)都是"原地执行",不产生跳转。
 */
export const ACTION_HOME_PAGE: Partial<Record<ActionId, PageKey>> = {
  consult_ask: 'pages/consult/index',
  consult_new: 'pages/consult/index',
  consult_history: 'pages/consult/index',
  consult_voice: 'pages/consult/index',
  consult_image: 'pages/consult/index',
  consult_report: 'pages/consult/index',
  consult_stop: 'pages/consult/index',

  records_open_latest: 'pages/records/index',
  records_open_index: 'pages/records/index',
  records_refresh: 'pages/records/index',
  records_load_more: 'pages/records/index',

  record_export: 'pages/recordDetail/index',
  record_share: 'pages/recordDetail/index',

  profile_edit: 'pages/profile/index',
  profile_avatar: 'pages/profile/index',
  profile_subscribe: 'pages/profile/index',
  profile_logout: 'pages/profile/index',

  privacy_share_off: 'pages/privacy/index',
  privacy_cache_off: 'pages/privacy/index',
  privacy_clear: 'pages/privacy/index',

  location_pick: 'pages/location/index',
  location_locate: 'pages/location/index',
  location_set_default: 'pages/location/index',
  location_delete: 'pages/location/index',

  family_add: 'pages/family/index',
  family_invite: 'pages/family/index',
  family_accept: 'pages/family/index',
  family_list: 'pages/family/index',
  family_toggle: 'pages/family/index',
};

/** 只在这些页面挂载精灵(login/share/familyEmergency 不挂,原因见 withAssistant.tsx) */
export const ORB_PAGES: PageKey[] = [
  'pages/index/index',
  'pages/consult/index',
  'pages/records/index',
  'pages/profile/index',
  'pages/recordDetail/index',
  'pages/privacy/index',
  'pages/location/index',
  'pages/family/index',
];
