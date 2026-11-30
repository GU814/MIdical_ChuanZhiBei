/**
 * 实时语音识别的统一入口。
 *
 * 策略(strategy):
 *   auto   —— 优先微信同声传译插件(延迟最低),不可用或插件启动失败时回退自建分片链路;(默认)
 *   plugin —— 只用插件,不可用或启动失败时给错误提示(适合插件已稳定上线后强制收敛);
 *   chunk  —— 只用自建分片链路(排查插件问题 / 不想依赖插件时用)。
 *
 * 上层页面只认 RealtimeAsrLike 这套接口(start/stop/cancel/isRecording/dispose),
 * 换实现不用改 UI —— 这是把"实时识别"这件事与具体技术路径解耦的关键。
 *
 * 自动降级(RealtimeAsrRouter)的边界:
 *   · 插件在"真正开始录音(onStart)之前"出现非隐私类致命错误(管理器缺失、启动看门狗超时、
 *     同步异常)时,同一次 start 内自动切到自建 LiveAsr 并透传全部 hooks,顺带 onWeakNet 提示;
 *   · 隐私/权限类失败不降级(LiveAsr 同样过不了隐私授权,直接交页面处理);
 *   · 已 onStart 之后的错误不降级(中途切换会让用户重新说一遍,直接透传);
 *   · LiveAsr 是全局共享单例(浮球也在用),降级不创建/销毁它。
 */

import { getSharedLiveAsr } from './asrStream';
import {
  getSharedWechatSiAsr,
  isWechatSiAvailable,
  type RealtimeAsrHooks,
  type RealtimeAsrLike,
} from './asrWechatSI';
import { REALTIME_ASR } from '@/config';

export type { RealtimeAsrLike, RealtimeAsrHooks } from './asrWechatSI';

/**
 * 路由层:首选插件,启动阶段失败则降级自建分片。
 * 对页面完全透明,接口与单条链路一致。
 */
class RealtimeAsrRouter implements RealtimeAsrLike {
  private readonly plugin: RealtimeAsrLike | null;
  private readonly fallback: RealtimeAsrLike;
  private active: RealtimeAsrLike;
  private hooks: RealtimeAsrHooks = {};
  /** 当前调用方标识,透传给共享的 LiveAsr 做 hooks 归属校验 */
  private owner = '';

  /** 插件是否已真正进入录音态(之后的错误不再降级) */
  private pluginStarted = false;
  /** 本轮是否已触发降级(避免 onError 重复触发时反复切换) */
  private degraded = false;
  private fallbackStartPromise: Promise<void> | null = null;

  constructor(usePlugin: boolean) {
    this.plugin = usePlugin ? getSharedWechatSiAsr() : null;
    this.fallback = getSharedLiveAsr();
    this.active = this.plugin ?? this.fallback;
  }

  get isRecording(): boolean {
    return this.active?.isRecording ?? false;
  }

  async start(hooks: RealtimeAsrHooks = {}, owner = ''): Promise<void> {
    this.hooks = hooks;
    this.owner = owner;
    this.pluginStarted = false;
    this.degraded = false;
    this.fallbackStartPromise = null;

    const plugin = this.plugin; // 局部常量:让闭包内也能保留非空收窄
    if (!plugin) {
      this.active = this.fallback;
      return this.fallback.start(hooks, owner);
    }

    this.active = plugin;
    await plugin.start({
      ...hooks,
      onStart: () => {
        this.pluginStarted = true;
        this.active = plugin;
        hooks.onStart?.();
      },
      onError: (msg, issue) => {
        const isPrivacy = !!issue && issue.kind !== 'other';
        // 仅"未真正开始录音 + 非隐私错误 + 尚未降级"时自动切换
        if (!this.pluginStarted && !this.degraded && !isPrivacy) {
          console.warn('[ASR] 插件启动失败,降级到自建分片链路:', msg);
          this.degrade();
        } else {
          hooks.onError?.(msg, issue);
        }
      },
    });

    // 同步路径上的降级(管理器缺失等)在 await 内已发起,这里等它完成,
    // 保证页面 await start() 后读到的 isRecording 与降级目标一致。
    if (this.degraded && this.fallbackStartPromise) {
      await this.fallbackStartPromise;
    }
  }

  stop(): Promise<string> {
    return this.active.stop();
  }

  async cancel(): Promise<void> {
    return this.active.cancel();
  }

  dispose(): void {
    // 插件实例是本路由专用,可清理回调;
    // fallback(LiveAsr)是全局共享单例(浮球也在用),绝不销毁。
    this.plugin?.dispose();
    this.active = this.plugin ?? this.fallback;
  }

  /** 切到自建分片并复用同一批 hooks */
  private degrade(): void {
    this.degraded = true;
    this.active = this.fallback;
    this.hooks.onWeakNet?.('微信实时识别暂不可用,已切换为标准语音识别');
    this.fallbackStartPromise = this.fallback.start(this.hooks, this.owner).catch(() => {
      // LiveAsr 内部已经把错误转成 onError,这里吞掉未处理 rejection 即可
    });
  }
}

let sharedRouter: RealtimeAsrRouter | null = null;

export function createRealtimeAsr(): RealtimeAsrLike {
  const strategy = REALTIME_ASR.STRATEGY;

  if (strategy === 'chunk') {
    return getSharedLiveAsr();
  }

  const pluginAvailable = isWechatSiAvailable();
  if (pluginAvailable) {
    console.info('[ASR] 使用微信同声传译插件(实时流式,启动失败自动降级)');
  } else if (strategy === 'plugin') {
    console.warn('[ASR] 策略为 plugin 但插件不可用,回退自建分片链路');
  }

  // Router 内部在 start 时才会再次检测插件,这里只决定"是否尝试插件";
  // 单例与 LiveAsr 一致,避免浮球/页面各自路由导致状态分叉。
  if (!sharedRouter) {
    sharedRouter = new RealtimeAsrRouter(pluginAvailable);
  }
  return sharedRouter;
}

/** 当前实际会走哪条链路(便于在页面/调试面板上显示) */
export function describeRealtimeStrategy(): string {
  if (REALTIME_ASR.STRATEGY === 'chunk') return '自建分片识别';
  return isWechatSiAvailable() ? '微信同声传译插件(失败自动降级)' : '自建分片识别(插件未启用)';
}
