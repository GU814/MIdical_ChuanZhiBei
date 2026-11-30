/**
 * 灵动精灵的状态机(纯函数,无 Taro 依赖,可直接单测)。
 *
 * 为什么单独抽出来:
 * 浮球的"形状"完全由状态决定(小球 / 岛 / 红岛 / 结果卡),而状态的迁移又受
 * 语音回调、长按计时器、页面生命周期三路事件驱动。把这些规则写成 switch,
 * 组件里就会出现"某个状态下按钮还能点"这类漏洞 —— 用一张表管住更安全。
 */

import type { OrbState } from '@/services/assistant/types';

export type OrbEvent =
  | { type: 'SHOW' }
  | { type: 'HIDE' }
  | { type: 'GREET_END' }
  | { type: 'TAP' }
  | { type: 'LONG_PRESS' }
  | { type: 'LISTEN_START' }
  | { type: 'LISTEN_END' }
  | { type: 'THINK_START' }
  | { type: 'NEED_CONFIRM' }
  | { type: 'EXECUTE' }
  | { type: 'FEEDBACK' }
  | { type: 'ERROR' }
  | { type: 'EMERGENCY_ASK' }
  | { type: 'EMERGENCY_SEND' }
  | { type: 'EMERGENCY_RESULT' }
  | { type: 'RESET' };

/** 处于这些状态时,点浮球**不应该**重新开始录音(会把面板顶掉) */
export const BUSY_STATES: OrbState[] = [
  'thinking',
  'executing',
  'emergency_locating',
  'emergency_sending',
];

/** 这些状态下显示"展开的岛",其余状态只显示小球 */
export const ISLAND_STATES: OrbState[] = [
  'listening',
  'thinking',
  'confirming',
  'executing',
  'feedback',
  'error',
  'emergency_confirm',
  'emergency_locating',
  'emergency_sending',
  'emergency_result',
];

export function isIsland(state: OrbState): boolean {
  return ISLAND_STATES.indexOf(state) >= 0;
}

export function isBusy(state: OrbState): boolean {
  return BUSY_STATES.indexOf(state) >= 0;
}

export function isEmergencyState(state: OrbState): boolean {
  return state.indexOf('emergency_') === 0;
}

export function reduce(state: OrbState, ev: OrbEvent): OrbState {
  switch (ev.type) {
    case 'SHOW':
      // 已在交互中就别被 onShow 打断
      if (state === 'hidden') return 'greeting';
      return state;

    case 'HIDE':
      return 'hidden';

    case 'GREET_END':
      return state === 'greeting' ? 'idle' : state;

    case 'RESET':
      return state === 'hidden' ? 'hidden' : 'idle';

    case 'TAP':
      if (state === 'hidden') return 'greeting';
      if (state === 'greeting' || state === 'idle') return 'listening';
      if (state === 'listening') return 'thinking';
      // busy / 确认 / 结果态下点击无动作(按钮由面板负责)
      return state;

    case 'LONG_PRESS':
      // 长按是"明确的求助意图",跳过确认
      if (state === 'hidden' || state === 'greeting' || state === 'idle') {
        return 'emergency_locating';
      }
      return state;

    case 'LISTEN_START':
      return 'listening';

    case 'LISTEN_END':
    case 'THINK_START':
      return 'thinking';

    case 'NEED_CONFIRM':
      return 'confirming';

    case 'EXECUTE':
      return 'executing';

    case 'FEEDBACK':
      return 'feedback';

    case 'ERROR':
      return 'error';

    case 'EMERGENCY_ASK':
      return 'emergency_confirm';

    case 'EMERGENCY_SEND':
      return 'emergency_sending';

    case 'EMERGENCY_RESULT':
      return 'emergency_result';

    default:
      return state;
  }
}
