/**
 * 语音口令唤醒监听 —— "不点按钮也能叫醒小医"。
 *
 * 两种唤醒入口共用同一条意图链路:
 *   1) 点击精灵 → AssistantOrb.onTap 直接 startListening(),不需要说唤醒词;
 *   2) 未点击 → 本服务以短会话循环听"你好，晓医 / 晓医 / 小医…",命中后把
 *      整句(含唤醒词)交回浮球,由 resolveIntent 统一 stripWake + 千问解析。
 *
 * 实现约束(改之前先读):
 *   · RecorderManager 是全局单例,所以必须复用 getSharedLiveAsr(),不能 new 第二个;
 *   · 唤醒会话用 audioArbiter 的 'wake' 持有者,orb/consult 可**抢占**它,
 *     否则问诊页的语音按钮会被常驻监听挡死;
 *   · 唤醒会话的音频**不做定稿识别**(cancel),避免每次静默都打一次 /api/asr;
 *     只有 RealTime 分片用来判断有没有唤醒词;
 *   · 隐私/权限错误静默停止,不弹窗 —— 用户没主动点击时弹隐私框体验很差。
 */

import { getSharedLiveAsr } from '../asrStream';
import { stripWake } from './normalize';
import { audioArbiter } from './audioArbiter';

/** 单个唤醒监听窗口。太长浪费 CPU,太短容易漏掉慢速口令 */
const SESSION_MS = 5000;
/** 两轮之间的静默间隔 */
const COOLDOWN_MS = 800;
/** 连续失败多少次后彻底停下(避免无权限时每 6s 重试一次) */
const FAIL_LIMIT = 2;

export interface WakeListenerOptions {
  /** 听到唤醒词。传完整识别文本(可能含唤醒词后的指令),由浮球决定下一步 */
  onWakeText: (text: string) => void;
  /** 静默失败(无权限/无录音能力),供调试,不用于弹窗 */
  onUnavailable?: (reason: string) => void;
}

let running = false;
let generation = 0;
let wakeSessionActive = false;
let sessionTimer: ReturnType<typeof setTimeout> | null = null;
let cooldownTimer: ReturnType<typeof setTimeout> | null = null;
let options: WakeListenerOptions | null = null;
let failCount = 0;

function clearTimers(): void {
  if (sessionTimer) {
    clearTimeout(sessionTimer);
    sessionTimer = null;
  }
  if (cooldownTimer) {
    clearTimeout(cooldownTimer);
    cooldownTimer = null;
  }
}

/** ASR 常把"嗯…那个…"放在句首,先剥掉再判唤醒词 */
function trimLeadingFiller(text: string): string {
  return (text || '').replace(/^(?:嗯|呃|额|那个|就是|然后|啊|呀|哦|诶|[，,。！？!?\s])+/, '');
}

/** 是否说了唤醒词(与 normalize.stripWake 同一口径,供 UI/测试复用) */
export function isWakePhrase(text: string): boolean {
  return stripWake(trimLeadingFiller(text)).woken;
}

/** 停掉唤醒会话但不取消正在进行的正常命令录音 */
async function cancelWakeSession(): Promise<void> {
  clearTimers();
  if (!wakeSessionActive) return;
  wakeSessionActive = false;
  const asr = getSharedLiveAsr();
  if (asr.isRecording && asr.hooksHolder === 'orb') {
    try {
      await asr.cancel();
    } catch {
      /* 录音器可能已被系统释放 */
    }
    // cancel() 只是发出 stop(),onStop 是异步的;等 recording 真的落下再返回,
    // 否则紧随其后的 startListening() 会被 LiveAsr 的 `if (this.recording) return` 吞掉。
    for (let i = 0; i < 30 && asr.isRecording; i += 1) {
      await new Promise((r) => setTimeout(r, 50));
    }
    asr.releaseHooks('orb');
  }
  audioArbiter.release('wake');
}

/** 内部复位:停会话、清回调,但不改变 generation(由 start/stop 负责) */
async function resetListener(): Promise<void> {
  running = false;
  options = null;
  await cancelWakeSession();
}

/** 对外:彻底停止唤醒监听(页面隐藏、点击精灵、进入对话态时调用) */
export async function stopWakeListener(): Promise<void> {
  generation += 1;
  await resetListener();
}

/** 唤醒命中:先释放麦克风,再把整句交回浮球 */
async function fireWake(text: string, gen: number): Promise<void> {
  if (!running || gen !== generation) return;
  const cb = options?.onWakeText;
  running = false;
  generation += 1;
  await cancelWakeSession();
  if (cb) cb(text);
}

async function runSession(gen: number): Promise<void> {
  if (!running || gen !== generation) return;

  // 用户/问诊页正在录音 → 让路,稍后再试
  if (audioArbiter.isBusy()) {
    scheduleNext(gen, SESSION_MS);
    return;
  }
  if (!audioArbiter.tryAcquire('wake')) {
    scheduleNext(gen, SESSION_MS);
    return;
  }
  wakeSessionActive = true;

  const asr = getSharedLiveAsr();
  let fired = false;
  try {
    await asr.start(
      {
        onInterim: (text) => {
          if (!running || gen !== generation || fired) return;
          // 被 orb/consult 抢占后,本会话的音频不再属于唤醒监听,立刻退出
          if (audioArbiter.owner() !== 'wake') {
            void cancelWakeSession();
            return;
          }
          const clean = trimLeadingFiller(text);
          if (!isWakePhrase(clean)) return;
          fired = true;
          failCount = 0;
          void fireWake(clean, gen);
        },
        onError: () => {
          // 静默失败:没有点击上下文,不弹任何框
          void cancelWakeSession();
          failCount += 1;
          if (failCount >= FAIL_LIMIT) {
            running = false;
            options?.onUnavailable?.('wake_asr_unavailable');
          }
        },
        // 唤醒会话靠 cancel 结束,永不定稿,所以这两个回调刻意为空
        onFinal: () => undefined,
        onAutoStop: () => undefined,
      },
      'orb',
    );
  } catch {
    void cancelWakeSession();
    failCount += 1;
    if (failCount >= FAIL_LIMIT) running = false;
    return;
  }

  if (!asr.isRecording) {
    await cancelWakeSession();
    scheduleNext(gen, SESSION_MS);
    return;
  }

  sessionTimer = setTimeout(() => {
    if (!running || gen !== generation || fired) return;
    void cancelWakeSession().then(() => scheduleNext(gen, COOLDOWN_MS));
  }, SESSION_MS);
}

function scheduleNext(gen: number, delayMs: number): void {
  if (!running || gen !== generation) return;
  cooldownTimer = setTimeout(() => void runSession(gen), delayMs);
}

/**
 * 开始常驻唤醒监听。重复调用会先停掉旧会话(幂等)。
 *
 * 注意:必须在用户已同意隐私协议的前提下调用;无权限时本服务会静默退出,
 * 点击精灵仍可走完整的授权/打字兜底链路。
 */
export function startWakeListener(opts: WakeListenerOptions): void {
  const token = ++generation;
  void resetListener().then(() => {
    // 复位是异步的:期间若已收到 stop 或新一轮 start,这次启动必须作废,
    // 否则会在页面隐藏后偷偷把麦克风重新打开。
    if (token !== generation) return;
    options = opts;
    running = true;
    failCount = 0;
    void runSession(token);
  });
}
