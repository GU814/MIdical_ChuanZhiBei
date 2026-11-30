/**
 * 静音自动断句的判定逻辑(纯函数)。
 *
 * 为什么单独拆一个文件:
 *   这段判据曾经写死在 LiveAsr.tick() 里,判据出错的表现是"点开麦克风 1.4s 就自动停止、
 *   永远转不出文字",而在真机上它只能在录到第 2~3 个 tick 时才显现 —— 无法快速回归。
 *   抽成纯函数后可以用脚本直接穷举各类帧序列验证,不需要真机、不需要 RecorderManager。
 *
 * ⚠️ 关键教训(历史 bug):不能用 `frames > 0` 作为"用户说过话"的依据。
 * RecorderManager 在纯静音时也照样持续吐帧,frames 恒大于 0,
 * 于是 `lastVoiceAt > 0 && frames > 0` 这个守卫恒真 —— 用户还没开口就被判定"沉默超时"。
 * 正确的依据是**有声帧计数**(帧的 RMS 超过阈值才计数)。
 */

/** 每帧 8KB ≈ 256ms,3 帧 ≈ 0.77s 的真实发声 */
export const MIN_VOICED_FRAMES = 3;
/** 静音持续多久判定为说完(毫秒) */
export const SILENCE_HOLD_MS = 1200;
/** 归一化 RMS 低于此值视为无声(≈ -42dBFS) */
export const SILENCE_RMS = 0.008;

/**
 * 计算一帧裸 PCM(16bit 小端)的归一化 RMS,用于静音检测。
 *
 * 放在这里而不是 asrStream.ts:它是纯函数、不依赖任何运行时 API,
 * 于是"多大的音量算有声"这件事可以被脚本直接验证。
 */
export function rmsOf(buf: ArrayBuffer): number {
  try {
    const view = new DataView(buf);
    const n = Math.floor(buf.byteLength / 2);
    if (n <= 0) return 0;
    // 抽样最多 500 点,够判断有声/无声,又不增加帧回调负担
    const step = Math.max(1, Math.floor(n / 500));
    let sum = 0;
    let count = 0;
    for (let i = 0; i < n; i += step) {
      const v = view.getInt16(i * 2, true) / 32768;
      sum += v * v;
      count += 1;
    }
    return count ? Math.sqrt(sum / count) : 0;
  } catch {
    return 0;
  }
}

export interface SilenceState {
  /** 最近一次检测到人声的时间戳;0 表示本轮还没出过声 */
  lastVoiceAt: number;
  /** 累计有声帧数 */
  voicedFrames: number;
  /** 累计收到的总帧数(仅用于日志诊断,不参与判定) */
  frames: number;
}

/**
 * 是否应当自动收尾。
 *
 * 三个条件缺一不可:
 *   ① 真的出过声(voicedFrames 达标),否则"开口前的等待"会被误判成"说完了";
 *   ② lastVoiceAt 已被写入(>0),与 ① 互为双保险;
 *   ③ 静音已持续 SILENCE_HOLD_MS。
 */
export function shouldAutoStop(s: SilenceState, now: number): boolean {
  if (s.voicedFrames < MIN_VOICED_FRAMES) return false;
  if (s.lastVoiceAt <= 0) return false;
  return now - s.lastVoiceAt >= SILENCE_HOLD_MS;
}

/**
 * 判定一帧有声并累加状态。返回新的状态对象(不修改入参)。
 *
 * frames 在这里一并累加:每收到一帧就调用一次,调用方不必再自己维护计数,
 * 避免"判据用的计数"和"日志里的计数"两处漂移。
 * (写成纯函数是为了让"帧序列 -> 是否自动停止"可以被脚本完整回放。)
 */
export function applyFrame(s: SilenceState, rms: number, now: number): SilenceState {
  const voiced = rms >= SILENCE_RMS;
  return {
    frames: s.frames + 1,
    voicedFrames: s.voicedFrames + (voiced ? 1 : 0),
    lastVoiceAt: voiced ? now : s.lastVoiceAt,
  };
}

/** 新录音开始时的初始状态。lastVoiceAt 必须是 0 */
export function newSilenceState(): SilenceState {
  return { lastVoiceAt: 0, voicedFrames: 0, frames: 0 };
}
