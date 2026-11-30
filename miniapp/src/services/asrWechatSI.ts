/**
 * 微信「同声传译」插件实现 —— 小程序里延迟最低的实时识别路径。
 *
 * 为什么它是最优解:
 *   微信官方插件在**客户端内**完成采集与流式上传,接口直接吐中间结果(onRecognize),
 *   首字延迟通常在 300~600ms,且:
 *     · 不需要自建 ASR 服务、不占自己服务器的 CPU;
 *     · 免费、无需鉴权、无需配置域名白名单(插件自带);
 *     · 中文识别准确率优于自建 whisper-base(尤其带口音/环境噪声时)。
 *
 * ⚠️ 启用前提(两件事,缺一不可):
 *   1) 小程序后台 → 设置 → 第三方设置 → 插件管理 → 添加插件「微信同声传译」;
 *   2) app.config.ts 的 plugins 里声明。
 *   没启用时 requirePlugin 返回 undefined,由 asrRealtime 自动回退到自建分片链路
 *   (asrStream 的 LiveAsr),不会报错、不影响现有功能。
 *
 * ⚠️ 平台兼容:仅真机(Android/iOS)可用,开发者工具与 PC 端小程序不支持,
 *   isWechatSiAvailable() 会返回 false 并走回退路径。
 *
 * 本实现相对自建链路 LiveAsr 的几个关键健壮性约定(两者行为保持一致,便于上层无差别替换):
 *   · 共享单例:RecordRecognitionManager 是全局单例,必须全 App 只 new 一个识别器;
 *   · 每次 start 先解绑再绑定回调,避免单例上回调叠加(否则 onFinal 会被触发多次);
 *   · start 前先做隐私授权,manager.start 同步 try/catch,并有 onStart 看门狗;
 *   · onRecognize 持续维护 finalText,作为 onStop/超时不回结果时的兜底;
 *   · settle 幂等:onFinal 最多触发一次;cancel 后迟到的 onStop 不再吐出结果。
 */

import Taro from '@tarojs/taro';
import { classifyPrivacyError, ensurePrivacyAuthorized, type PrivacyIssue } from './privacy';

export interface RealtimeAsrHooks {
  onStart?: () => void;
  /**
   * 中间结果(插件会持续吐出,已被"确认"的部分不会再变)。
   * 第二个参数 durationSec 由自建分片链路提供,插件路径不产出时长。
   */
  onInterim?: (text: string, durationSec?: number) => void;
  /** 最终定稿;空串也会回调(页面据此提示"没有识别到内容"),但每轮最多一次 */
  onFinal?: (text: string) => void;
  /** 第二个参数在隐私/权限类失败时给出分类结论,页面据此展示可操作弹窗 */
  onError?: (message: string, issue?: PrivacyIssue) => void;
  /** 弱网/降级提示(仅自建分片链路与自动降级时会触发) */
  onWeakNet?: (message: string) => void;
  /** 录音达到最大时长被自动停止(插件路径下由微信内部触发) */
  onAutoStop?: () => void;
}

export interface RealtimeAsrLike {
  /**
   * @param owner 调用方标识,仅 LiveAsr(共享单例)使用,用于 `releaseHooks(owner)` 归属校验;
   *   插件链路每个 route 实例独占 manager,忽略该参数。
   */
  start(hooks: RealtimeAsrHooks, owner?: string): Promise<void>;
  stop(): Promise<string>;
  cancel(): Promise<void>;
  readonly isRecording: boolean;
  dispose(): void;
}

interface SiManager {
  start: (opts: { lang?: string; duration?: number }) => void;
  stop: () => void;
  onRecognize?: (cb: (res: { result?: string }) => void) => void;
  onStop?: (cb: (res: { result?: string; tempFilePath?: string }) => void) => void;
  onStart?: (cb: (res?: unknown) => void) => void;
  onError?: (cb: (res: { errMsg?: string; errno?: number; result?: string }) => void) => void;
  // 部分基础库提供 off* 解绑;没有时由"共享单例 + 覆盖式 on*"兜底
  offRecognize?: (cb?: unknown) => void;
  offStop?: (cb?: unknown) => void;
  offStart?: (cb?: unknown) => void;
  offError?: (cb?: unknown) => void;
}

interface SiPlugin {
  getRecordRecognitionManager?: () => SiManager;
}

/** 插件名(固定) */
const PLUGIN_NAME = 'WechatSI';
/** 与自建链路一致的录音上限(毫秒) */
const MAX_RECORD_MS = 60000;
/** manager.start 后多久还没等到 onStart 就判定启动失败(插件个别机型会静默不回调) */
const START_TIMEOUT_MS = 3000;
/** 主动 stop 后 onStop 迟迟不来的兜底(与自建链路一致) */
const STOP_GUARD_MS = 8000;

let cachedAvailable: boolean | null = null;

/**
 * 插件是否可用。
 * 结果做缓存:requirePlugin 在未声明插件时会告警,反复调用会刷屏。
 */
export function isWechatSiAvailable(): boolean {
  if (cachedAvailable !== null) return cachedAvailable;
  try {
    const fn = (Taro as unknown as { requirePlugin?: (name: string) => unknown }).requirePlugin;
    if (typeof fn !== 'function') {
      cachedAvailable = false;
      return false;
    }
    const plugin = fn.call(Taro, PLUGIN_NAME) as SiPlugin | null;
    const ok = !!plugin && typeof plugin.getRecordRecognitionManager === 'function';
    if (!ok) {
      console.info('[ASR] 微信同声传译插件不可用,回退到自建分片识别');
    }
    cachedAvailable = ok;
    return ok;
  } catch {
    cachedAvailable = false;
    return false;
  }
}

/** 安全拿到插件 manager(任何异常都转为 null,绝不向外抛) */
function getSiManager(): SiManager | null {
  try {
    const fn = (Taro as unknown as { requirePlugin?: (name: string) => unknown }).requirePlugin;
    const plugin = fn?.call(Taro, PLUGIN_NAME) as SiPlugin | null;
    return plugin?.getRecordRecognitionManager?.() ?? null;
  } catch {
    return null;
  }
}

/**
 * 插件版实时识别器。
 *
 * 与自建链路的行为约定保持一致,便于上层无差别替换:
 *   · start/stop/cancel 语义相同;
 *   · 中间结果吐给 onInterim,定稿吐给 onFinal(每轮最多一次);
 *   · isRecording 供页面判断当前状态;
 *   · 启动阶段的非隐私致命错误通过 onError(kind='other') 上报,
 *     由 asrRealtime 的路由层自动降级到自建分片,识别过程中的错误直接透传。
 */
export class WechatSiAsr implements RealtimeAsrLike {
  private manager: SiManager | null = null;
  private hooks: RealtimeAsrHooks = {};

  /** 已调用 manager.start,等待 onStart 确认(乐观态,供页面立即更新按钮) */
  private starting = false;
  /** 已收到 onStart,真正在录音 */
  private recording = false;
  /** 用户主动 stop(用于区分 60s 到点的自动停止) */
  private stopping = false;
  /** 本轮是否已结算(settle 幂等,保证 onFinal 最多一次) */
  private settled = false;
  /** 本轮是否被取消(取消后迟到的 onStop 不再吐结果) */
  private cancelled = false;

  /** 持续维护的最新识别文本,作为 onStop 不回结果时的兜底 */
  private finalText = '';
  private resolveStop: ((text: string) => void) | null = null;

  private startTimer: ReturnType<typeof setTimeout> | null = null;
  private guard: ReturnType<typeof setTimeout> | null = null;

  get isRecording(): boolean {
    // starting 也计入:页面 await start() 后会立刻查 isRecording,
    // 此时 onStart 尚未回调,但不能让页面把它误判为"没启动"而复位。
    return this.recording || this.starting;
  }

  async start(hooks: RealtimeAsrHooks = {}, _owner?: string): Promise<void> {
    if (this.recording || this.starting) return;

    // 1) 隐私授权必须在用户点击链路上最先完成(与 LiveAsr 一致)
    const auth = await ensurePrivacyAuthorized();
    if (!auth.ok) {
      const issue = auth.issue ?? classifyPrivacyError('privacy authorize failed');
      hooks.onError?.(issue.title, issue);
      return;
    }

    // 2) 拿 manager(拿不到属于运行环境问题,交给上层降级)
    const manager = getSiManager();
    if (!manager) {
      hooks.onError?.('当前环境不支持微信实时识别,请用文字输入', {
        kind: 'other',
        title: '实时识别不可用',
        message: 'RecordRecognitionManager 不可用',
        retryable: true,
        raw: '',
      });
      return;
    }

    // 3) 重置本轮状态
    this.hooks = hooks;
    this.manager = manager;
    this.finalText = '';
    this.resolveStop = null;
    this.starting = true;
    this.recording = false;
    this.stopping = false;
    this.settled = false;
    this.cancelled = false;

    this.bindHandlers(manager);

    // 4) onStart 看门狗:个别机型 manager.start 既不抛错也不回调,
    //    没有它会永远停在"聆听中"。
    this.armStartWatchdog();

    // 5) 同步启动;同步抛错立刻上报(异步失败走 onError)
    try {
      manager.start({ lang: 'zh_CN', duration: MAX_RECORD_MS });
    } catch (e) {
      const issue = classifyPrivacyError(e);
      this.failStart(issue.title, issue);
    }
  }

  /** 停止并等待定稿 */
  stop(): Promise<string> {
    return new Promise<string>((resolve) => {
      if (!this.recording && !this.starting) {
        resolve(this.finalText);
        return;
      }
      this.stopping = true;
      this.resolveStop = resolve;

      // 兜底:插件没回调时不能让页面永远卡在"识别中"
      this.guard = setTimeout(() => {
        console.warn('[ASR] 插件识别超时,返回已识别内容');
        this.settle(this.finalText);
      }, STOP_GUARD_MS);

      try {
        this.manager?.stop();
      } catch {
        this.settle(this.finalText);
      }
    });
  }

  /** 中途取消:停止录音并丢弃结果(迟到的 onStop 不会再触发 onFinal) */
  async cancel(): Promise<void> {
    if (!this.recording && !this.starting) return;
    this.cancelled = true;
    this.finalText = '';
    try {
      this.manager?.stop();
    } catch {
      /* ignore */
    }
    this.settle('');
  }

  dispose(): void {
    this.hooks = {};
    this.clearTimers();
    this.starting = false;
    this.recording = false;
    this.stopping = false;
    this.resolveStop = null;
  }

  // --------------------------------------------------------------------------
  // 内部实现
  // --------------------------------------------------------------------------

  /**
   * 绑定回调到单例 manager:先尽量解绑再绑定,避免回调叠加。
   * (微信大部分 on* 是"覆盖"语义,但不同基础库行为不一致,显式 off 更稳妥。)
   */
  private bindHandlers(manager: SiManager) {
    const off = (name: 'Start' | 'Recognize' | 'Stop' | 'Error') => {
      try {
        const offFn = (manager as unknown as Record<string, unknown>)[`off${name}`];
        if (typeof offFn === 'function') {
          (offFn as (...a: unknown[]) => void).call(manager);
        }
      } catch {
        /* 不支持 off 就忽略,覆盖式 on* 兜底 */
      }
    };
    off('Start');
    off('Recognize');
    off('Stop');
    off('Error');

    manager.onStart?.(() => {
      // onStart 来了说明采集真的起来了,清看门狗、进入录音态
      this.clearStartTimer();
      if (!this.recording) {
        this.starting = false;
        this.recording = true;
      }
      this.hooks.onStart?.();
    });

    // 中间结果:插件会不断吐出更完整的句子,直接覆盖展示。
    // 同时维护 finalText —— onStop/超时若不回 result,至少有最近一次中间结果可用。
    manager.onRecognize?.((res) => {
      const t = (res?.result || '').trim();
      if (!t) return;
      // 个别机型不回调 onStart 而直接出结果,这里一并确认启动态
      this.clearStartTimer();
      this.starting = false;
      this.recording = true;
      this.finalText = t;
      this.hooks.onInterim?.(t);
    });

    manager.onStop?.((res) => {
      const t = (res?.result || this.finalText || '').trim();
      this.finalText = t;
      // 到 60s 上限被系统自动停止(用户没有点 stop):给一次明确提示
      if (!this.stopping) {
        this.hooks.onAutoStop?.();
      }
      this.settle(t);
    });

    manager.onError?.((res) => {
      const raw = res?.errMsg || res?.result || '';
      const issue = classifyPrivacyError(res ?? raw);

      // 还没真正开始录音就失败:这是"启动失败",交由上层(路由)决定是否降级;
      // 已经在录音过程中出错:直接透传给页面,中途切换会让用户重说。
      if (!this.recording) {
        // 先尝试释放可能半死的采集会话
        try {
          manager.stop();
        } catch {
          /* ignore */
        }
        this.failStart(issue.kind === 'other' ? raw || '语音识别启动失败' : issue.title, issue);
        return;
      }

      // 录音过程中出错:若已有识别内容,优先保留成果;否则按错误上报
      if (this.finalText.trim()) {
        this.settle(this.finalText);
      } else {
        this.settle('', { error: issue.title || raw || '识别失败,请重试', issue });
      }
    });
  }

  private armStartWatchdog() {
    this.clearStartTimer();
    this.startTimer = setTimeout(() => {
      // 已 onStart 或已结算则不处理
      if (this.recording || this.settled) return;
      console.warn('[ASR] 微信插件启动后未收到 onStart,判定启动失败');
      try {
        this.manager?.stop();
      } catch {
        /* ignore */
      }
      this.failStart('微信实时识别未正常启动', {
        kind: 'other',
        title: '实时识别未启动',
        message: 'onStart 超时',
        retryable: true,
        raw: 'start watchdog timeout',
      });
    }, START_TIMEOUT_MS);
  }

  /** 启动阶段失败:置位复位并上报(kind 为 other 时上层会降级到自建链路) */
  private failStart(message: string, issue: PrivacyIssue) {
    this.clearTimers();
    this.starting = false;
    this.recording = false;
    // 启动失败不走 onFinal(没有任何有效结果),只走 onError
    this.settle('', { error: message, issue, silent: true });
  }

  /**
   * 本轮结算(幂等)。
   * @param text        定稿文本
   * @param error       非空表示这是一次错误结算:回调 onError 而不是 onFinal
   * @param issue       隐私错误分类
   * @param silent      true 表示既不回调 onFinal 也不回调 onError(由调用方自行处理)
   */
  private settle(
    text: string,
    opts: { error?: string; issue?: PrivacyIssue; silent?: boolean } = {},
  ) {
    if (this.settled) return; // 关键:迟到的 onStop/guard 不再重复结算
    this.settled = true;
    this.clearTimers();
    this.starting = false;
    this.recording = false;
    this.stopping = false;

    const resolve = this.resolveStop;
    this.resolveStop = null;
    resolve?.(text);

    if (this.cancelled) return; // 取消:静默丢弃,不回调
    if (opts.silent) return;
    if (opts.error) {
      this.hooks.onError?.(opts.error, opts.issue);
      return;
    }
    // 空串也回调:页面统一给出"没有识别到内容"的提示,避免静默结束
    this.hooks.onFinal?.(text);
  }

  private clearStartTimer() {
    if (this.startTimer) {
      clearTimeout(this.startTimer);
      this.startTimer = null;
    }
  }

  private clearTimers() {
    this.clearStartTimer();
    if (this.guard) {
      clearTimeout(this.guard);
      this.guard = null;
    }
  }
}

// ---------------------------------------------------------------------------
// 全局唯一实例
//
// 与 LiveAsr 同理:RecordRecognitionManager 是全局单例,若浮球与页面各自 new,
// 后注册的回调会顶掉前者。共享之后谁用谁负责 start(hooks),用完 dispose/release。
// 并发互斥仍由 services/assistant/audioArbiter.ts 保证。
// ---------------------------------------------------------------------------
let shared: WechatSiAsr | null = null;

export function getSharedWechatSiAsr(): WechatSiAsr {
  if (!shared) shared = new WechatSiAsr();
  return shared;
}
