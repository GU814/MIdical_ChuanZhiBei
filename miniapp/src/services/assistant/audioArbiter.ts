/**
 * 录音仲裁器。
 *
 * 背景(不修就会出真 bug):
 * 微信 `RecorderManager` 是**全局单例**,`LiveAsr` 在构造函数里就向它注册了
 * onFrameRecorded / onStop / onError(`asrStream.ts`)。第二个实例创建时:
 *   - 若语义是"替换" → 问诊页的 onStop 被顶掉 → `finish()` 永不执行 →
 *     `stop()` 返回的 Promise **永久 pending** → 录音按钮卡死在"聆听中";
 *   - 若语义是"追加" → 一次 stop 触发两次定稿 → 两条用户气泡 + 两次 ASR 请求。
 *
 * 所以浮球与问诊页的麦克风必须互斥。仲裁状态挂在 `Taro.getApp()` 上:
 * 每个页面是独立 bundle,模块级变量在某些构建产物里可能各有一份,不可靠。
 */

import Taro from '@tarojs/taro';

/**
 * 'wake' 是**可抢占**的唤醒监听持有者:真正要说话的 orb / consult 一进来就顶掉它。
 * 不加这一档的话,常驻唤醒监听会把麦克风一直占住,问诊页的语音按钮直接失效。
 */
export type AudioOwner = 'consult' | 'orb' | 'wake';

interface ArbiterState {
  owner: AudioOwner | null;
  since: number;
}

const APP_KEY = '__mb_audio_arbiter__';
/** 超过这个时长视为上一个持有者已异常退出(MAX_RECORD_MS=60s + 10s 余量) */
const STALE_MS = 70_000;

function state(): ArbiterState {
  try {
    const app = Taro.getApp() as unknown as Record<string, ArbiterState>;
    if (app) {
      if (!app[APP_KEY]) app[APP_KEY] = { owner: null, since: 0 };
      return app[APP_KEY];
    }
  } catch {
    /* 模块初始化阶段 getApp 可能未就绪,落到下面的全局兜底 */
  }
  const g = globalThis as unknown as Record<string, ArbiterState>;
  if (!g[APP_KEY]) g[APP_KEY] = { owner: null, since: 0 };
  return g[APP_KEY];
}

export const audioArbiter = {
  /** 尝试占用麦克风。同一 owner 幂等;wake 可被 orb/consult 抢占。 */
  tryAcquire(owner: AudioOwner): boolean {
    const s = state();
    const fresh = s.owner && Date.now() - s.since < STALE_MS;
    if (fresh && s.owner === owner) {
      s.since = Date.now();
      return true;
    }
    // 唤醒监听只是"竖着耳朵听",任何真实录音请求都能直接顶掉它
    if (fresh && s.owner !== 'wake') return false;
    s.owner = owner;
    s.since = Date.now();
    return true;
  },

  release(owner: AudioOwner): void {
    const s = state();
    if (s.owner === owner) {
      s.owner = null;
      s.since = 0;
    }
  },

  isBusy(exclude?: AudioOwner): boolean {
    const s = state();
    if (!s.owner) return false;
    if (Date.now() - s.since >= STALE_MS) return false;
    // 对 orb / consult 来说,wake 不算"别人在占用"——它们可以抢占
    if (exclude && (s.owner === exclude || s.owner === 'wake')) return false;
    return true;
  },

  owner(): AudioOwner | null {
    const s = state();
    return Date.now() - s.since < STALE_MS ? s.owner : null;
  },
};

/** 给用户看的提示文案(两个方向共用) */
export function busyHint(exclude: AudioOwner): string {
  const who = audioArbiter.owner();
  if (who === exclude || who === 'wake' || !who) return '';
  return who === 'consult' ? '小医正在聆听，请稍候' : '我正在听你说话，稍等一下';
}
