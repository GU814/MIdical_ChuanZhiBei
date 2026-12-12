import Taro from '@tarojs/taro';
import { recognizeSpeech, recognizeSpeechChunk } from './multimodal';
import {
  classifyPrivacyError,
  ensurePrivacyAuthorized,
  type PrivacyIssue,
} from './privacy';

/**
 * 准实时语音识别(边说边出字)采集器
 * ---------------------------------------------------------------------------
 * 交互目标:用户点一下开始说话,屏幕上就陆续出现识别文字;再点一下结束,文字定稿。
 *
 * 实现原理:
 *   1. RecorderManager 以 format='PCM' + frameSize 录音,onFrameRecorded 会按帧
 *      吐出**裸 PCM**(16bit 小端/单声道/16kHz),在内存里累积;
 *   2. 每 TICK_MS 把「累积到的音频」写成一个临时 .pcm 文件,POST 到 /api/asr/chunk
 *      做增量解码,用返回文本刷新"聆听中"的临时文案 —— 于是字会一段段冒出来;
 *   3. 用户停止时,把**完整音频**再送一次 /api/asr 做定稿(这一次才跑方言纠错),
 *      保证最终进问诊流程的文本质量最高。
 *
 * 为什么不做"只送增量片段":语音识别需要上下文(前文能显著修正后文的同音字),
 * 反复送完整窗口虽然多花一点算力,但准确率远高于切片拼接,且避免了断句对齐的麻烦。
 *
 * 性能保护:
 *   - 单次解码未返回前不发下一次请求(绝不排队,避免 CPU 越积越慢);
 *   - 中间窗口上限 MAX_WINDOW_SEC 秒,超出只取尾部,防止长录音把每次解码拖到几秒。
 */

/** 与后端 config.ASR_PCM_SAMPLE_RATE 必须一致 */
export const PCM_SAMPLE_RATE = 16000;
/** 16bit 单声道:每秒字节数 */
const BYTES_PER_SEC = PCM_SAMPLE_RATE * 2;
/** 每帧大小(KB)。8KB ≈ 256ms,兼顾回调频率与请求开销 */
const FRAME_SIZE_KB = 8;
/** 增量解码节奏。
 *
 * ⚠️ 700ms 是按实测定的,不是拍脑袋:
 *   · 端到端首字延迟 ≈ 分片间隔 + 上传往返 + 解码;
 *   · 后端 faster-whisper(base/int8/CPU)实测 RTF 0.01~0.05,解码**不是**瓶颈,
 *     缩短间隔到 700ms 后单次解码仍在 0.1~0.3s 量级,CPU 完全扛得住;
 *   · 再短(如 300ms)会让请求数翻倍而音频增量不足,首字延迟反而不降、流量上升。 */
const TICK_MS = 700;
/** 中间结果最大回看窗口(秒)。
 * 给模型留上下文能明显减少"边说边改字"的抖动,但窗口越长每次解码越慢,
 * 8s 是准确率与延迟的折中(实测 6~10s 区间结果最稳)。 */
const MAX_WINDOW_SEC = 8;
/** 攒够多少音频才值得发一次增量请求。
 * 0.35s ≈ 5.6KB,刚够 whisper 出一个有意义的片段,能把首字延迟压到 1s 内。 */
const MIN_WINDOW_SEC = 0.35;
/** 最长录音时长(毫秒),与 RecorderManager.duration 一致 */
export const MAX_RECORD_MS = 60000;
// 静音断句的阈值与判据集中在 asrSilence.ts:
// 这段逻辑曾在真机上制造过"点开麦克风就自动停止"的静默故障,必须能被脚本直接回归。
import { applyFrame, newSilenceState, rmsOf, shouldAutoStop, SILENCE_RMS } from './asrSilence';

/**
 * 结算保护窗口:stop() 8s 超时放弃的录音,其 onStop 可能迟到。
 * 这个窗口内到达的 onStop 一律视为"孤儿",只清资源、不二次回调,
 * 否则会重复发一次识别请求并把同一段文本第二次推给页面(重复气泡)。
 */
const ORPHAN_STOP_WINDOW_MS = 3000;
/** 增量请求连续失败多少次判定为弱网(只提示一次,不打断录音) */
const CHUNK_FAIL_LIMIT = 3;
/**
 * 启动看门狗:开始录音后多久还没有拿到第一帧,就判定 live 会话需要重启。
 * 2.5s 在 Android 真机上偏紧(实测首帧常延迟到 3s 左右),会误触发恢复流程;
 * 3.5s 既能容住真机首帧,又不会让"真不支持 PCM"的场景等太久。
 */
const FIRST_FRAME_TIMEOUT_MS = 3500;

/**
 * 识别文本「静音/噪声重复幻觉」判定 —— 与后端
 * app/services/asr_postprocess.py 的 hallucination_reason() 是同一套判据。
 *
 * 真机实测形态:「体肤肤肤肤…」「肩膀肩膀肩膀…」「3,2,1,2,1,2,1…」。
 * 命中时**整段丢弃**,不做局部删改:口述里偶尔的重复(「我我我想问」)
 * 是真实语言现象,局部改写反而会篡改用户原话。
 *
 * 被两处共用:本文件 tick() 拦截增量结果、voiceConsult 页拦截 onInterim/onFinal。
 * 前后端规则必须同时改,否则会出现「一端放过、另一端拦下」的不一致。
 */
export function isGarbageAsrText(text: string): boolean {
  const s = (text || '').trim();
  if (!s) return true;
  // 与后端 asr_postprocess / ChatRequest.max_length 对齐,避免误拦长文本
  if (s.length > 2000) return true;
  // ① 连续/交替重复单元(1~3 字重复 >= 4 次)。先去标点空白覆盖「3,2,1,2,1…」
  //    设 6 字下限:「好好好好」「哈哈哈哈」是真实口语,不该被当成幻觉。
  const compact = s.replace(/[\s,，、。.！!？?;；:：\-—…]+/g, '');
  if (compact.length >= 6 && /(.{1,3}?)\1{3,}/.test(compact)) return true;
  // ② 无任何实义字符
  const meaningful = s.match(/[\u4e00-\u9fff0-9a-zA-Z]/g) || [];
  if (meaningful.length === 0) return true;
  // ③ 纯数字/标点长串
  if (compact.length >= 6 && !/[\u4e00-\u9fff A-Za-z]/.test(s)) return true;
  // ④ 字符种类极少(整屏同一个字)。只判 6~200 字的短分片:
  //    中文常用字有限,更长的正常文本种类占比天然偏低,会被误杀。
  if (meaningful.length >= 6 && meaningful.length <= 200 && new Set(meaningful).size / meaningful.length < 0.18) return true;
  return false;
}

// ---------------------------------------------------------------------------
// 诊断日志:确认「音频到底有没有送达识别服务」
// ---------------------------------------------------------------------------
// 只靠"最后没有文字"无法区分三种完全不同的故障:
//   ① 帧没到  -> durationSec === 0,一次请求都没发过
//   ② 请求发了但服务端判为静音 -> 有响应、text 为空(看后端 no_speech_prob)
//   ③ 结果被前端丢弃 -> 有 text,但被 processOnce 的 800ms 节流 / 空串判断吞掉
// 以下日志按链路顺序打点,现场只需贴控制台即可定位到是哪一段。
interface AsrLogEntry {
  t: number;
  stage: string;
  data: Record<string, unknown>;
}

const _logBuf: AsrLogEntry[] = [];
const LOG_MAX = 60;

function dbg(stage: string, data: Record<string, unknown> = {}): void {
  const entry: AsrLogEntry = { t: Date.now(), stage, data };
  _logBuf.push(entry);
  if (_logBuf.length > LOG_MAX) _logBuf.shift();
  console.info(`[ASR] ${stage}`, data);
}

/** 取出最近若干条诊断日志(供界面/客服排查时粘贴) */
export function getAsrDiagLog(): string {
  return _logBuf
    .map(
      (e) =>
        `${new Date(e.t).toLocaleTimeString('zh-CN', { hour12: false })} ${e.stage} ${JSON.stringify(e.data)}`,
    )
    .join('\n');
}

/** 清空诊断日志 */
export function clearAsrDiagLog(): void {
  _logBuf.length = 0;
}

export interface LiveAsrHooks {
  /** 录制真正开始(麦克风就绪)后回调 */
  onStart?: () => void;
  /** 增量文本更新(每次可能覆盖上一版) */
  onInterim?: (text: string, durationSec: number) => void;
  /** 识别定稿。无论是用户主动停止还是录满自动停止,都会走这里 */
  onFinal?: (text: string) => void;
  /**
   * 出错。第二个参数在"隐私/权限类失败"时给出分类结论,页面据此展示可操作弹窗;
   * 页面也可以直接用第一个参数的短文案做 toast。
   */
  onError?: (message: string, issue?: PrivacyIssue) => void;
  /** 录音达到最大时长被系统自动停止(用于提示用户"已到最长录音时长") */
  onAutoStop?: () => void;
  /** 弱网提示:增量识别连续失败,但录音仍在继续(页面应提示"结束后会补全") */
  onWeakNet?: (message: string) => void;
}

function concatBuffers(list: ArrayBuffer[]): ArrayBuffer {
  const total = list.reduce((n, b) => n + b.byteLength, 0);
  const out = new Uint8Array(total);
  let off = 0;
  for (const b of list) {
    out.set(new Uint8Array(b), off);
    off += b.byteLength;
  }
  return out.buffer;
}

/** 取尾部 n 字节(16bit 单声道按字节切不会错位) */
function tailBuffer(buf: ArrayBuffer, nBytes: number): ArrayBuffer {
  if (buf.byteLength <= nBytes) return buf;
  return buf.slice(buf.byteLength - nBytes);
}

/** 可作为"稳定前缀"断点的字符(标点/空白),避免把半个词钉死 */
const BREAK_CHARS = /[\s，。！？、；：,.!?;:]/;

/** 两段文本的最长公共前缀长度 */
function commonPrefix(a: string, b: string): number {
  const n = Math.min(a.length, b.length);
  let i = 0;
  while (i < n && a[i] === b[i]) i += 1;
  return i;
}

function dataPath(name: string): string {
  // 小程序把用户文件放在 USER_DATA_PATH 下;Taro.env 在个别版本上缺失,做双重兜底
  const g = globalThis as unknown as { wx?: { env?: { USER_DATA_PATH?: string } } };
  const base =
    (Taro as unknown as { env?: { USER_DATA_PATH?: string } }).env?.USER_DATA_PATH ||
    g.wx?.env?.USER_DATA_PATH ||
    '';
  return base ? `${base}/${name}` : name;
}

/** 安全获取录音管理器:拿不到就返回 null,由调用方给出可读提示,绝不抛异常 */
function safeGetRecorderManager(): Taro.RecorderManager | null {
  try {
    const fn = (Taro as unknown as { getRecorderManager?: () => Taro.RecorderManager })
      .getRecorderManager;
    if (typeof fn !== 'function') return null;
    return fn.call(Taro) ?? null;
  } catch (e) {
    console.warn('[LiveAsr] getRecorderManager 不可用', e);
    return null;
  }
}

export class LiveAsr {
  /**
   * ⚠️ 录音管理器必须"安全获取":
   * 个别运行时(PC 端小程序 / 低版本基础库)可能拿不到 getRecorderManager 或它的事件注册方法,
   * 一旦在构造期抛异常,异常会冒泡到页面的 useEffect 里,**导致整个问诊页渲染树挂掉**——
   * 表现就是"语音和图片入口一起失效"。所以这里所有外部 API 都做能力探测 + 兜底。
   */
  private rm: Taro.RecorderManager | null;
  private hooks: LiveAsrHooks = {};

  /**
   * ⚠️ 构造函数必须"绝不抛异常",异常在构造期被消化为空能力实例:
   * rm=null 时 start() 会给出可读提示、stop() 返回空串,所有方法仍可安全调用。
   */
  constructor() {
    try {
      this.rm = safeGetRecorderManager();
      this.bindHandlers();
    } catch (e) {
      this.rm = null;
      console.warn('[LiveAsr] 初始化失败,降级为无录音能力实例', e);
    }
  }

  private chunks: ArrayBuffer[] = [];
  private bytes = 0;
  private timer: ReturnType<typeof setInterval> | null = null;
  private inFlight = false;
  private recording = false;
  private finishing = false;
  private interim = '';
  /** 当前录音模式:live=实时 PCM(边说边出字);file=整段文件(降级) */
  private mode: 'live' | 'file' = 'live';
  /** 是否已经用掉唯一一次 mp3 降级机会(避免无限重启) */
  private fallbackUsed = false;
  /** 正在从 live 切到 file,期间忽略重复的 onError */
  private switching = false;
  /** 累计收到的帧数(诊断用:0 = 采集通道根本没通)。由 silence 状态派生,避免两处计数漂移 */
  private get frames(): number {
    return this.silence.frames;
  }
  /** 帧看门狗定时器 */
  private frameTimer: ReturnType<typeof setTimeout> | null = null;
  private interimPath = dataPath('mb_asr_live.pcm');
  private finalPath = dataPath('mb_asr_final.pcm');
  private handlersBound = false;
  /** 恢复流程中:下一次 onStop 属于被停掉的孤儿录音,吞掉 */
  private suppressStopOnce = false;
  /** 「单例被占用」的连续自动恢复次数(防死循环) */
  private busyRetry = 0;
  /** 中间结果的"已稳定前缀":多轮解码都一致的部分,不会被后续结果改掉 */
  private stableText = '';
  /** 上一轮增量解码的原始结果,用于求公共前缀 */
  private prevInterim = '';
  /** 静音断句状态容器。判据见 asrSilence.ts */
  private silence = newSilenceState();
  /**
   * 迟到的孤儿 onStop 保护窗口截止时间戳。
   * stop() 超时后 RecorderManager 仍可能回调旧的 onStop,窗口内的回调必须吞掉。
   */
  private orphanStopUntil = 0;
  /** 当前持有 hooks 的调用方标识(如 'orb' / 'consult'),防止被别人误清 */
  private hooksOwner = '';
  /** 增量请求连续失败次数 */
  private chunkFails = 0;
  /** 弱网提示是否已发过(只提示一次,避免刷屏) */
  private weakNetNotified = false;
  /** 用户中途取消:停止录音但不识别 */
  private canceled = false;
  /** 延迟打点:录音开始时间 / 首个中间结果时间 */
  private startedAt = 0;
  private firstInterimAt = 0;
  /**
   * 录音会话代次。每轮 start / cancel / finish 都会自增。
   * 增量请求是异步的:若用户已点「说完」或会话已被取消,上一轮迟到的
   * /api/asr/chunk 响应仍会到达,旧逻辑无条件写 interim,造成
   * 「定稿之后文字又冒出来」。回调前比对代次即可彻底丢弃跨轮结果。
   */
  private generation = 0;
  /**
   * 最近一次主动停止(stop()/cancel())锁定的会话代次,onStop 到达时消费一次。
   *
   * ⚠️ 刻意**不在 start() 里清除**:上一轮 rm.stop() 的 onStop 可能在新一轮
   * start() 之后才回调(RecorderManager 是全局单例,onStop 异步且会迟到)。
   * 留着这个旧代次,finish() 才能把它识别为「已被取代的孤儿」并直接丢弃;
   * 否则它会读到被新一轮清空的 chunks,拿上一轮的 tempFilePath 发一次定稿,
   * 造成跨会话串台(真机日志实锤:frame{bytes:331520} → start →
   * finish{branch:temp-file,frames:0} → upload /api/asr size 331520)。
   * onStop 每次消费后置 null,不会污染下一轮的停止判定。
   */
  private pendingStopGen: number | null = null;

  private bindHandlers() {
    if (this.handlersBound) return;
    this.handlersBound = true;
    // 逐个注册,任何一个 API 不存在都只跳过它,绝不抛出
    this.safeBind('onFrameRecorded', (res: { frameBuffer?: ArrayBuffer }) => {
      // ⚠️ 回调覆盖保护:只响应当前活跃会话的帧
      if (!this.recording) {
        dbg('frame:ignore-inactive', { owner: this.hooksOwner });
        return;
      }
      const frame = res?.frameBuffer;
      if (frame && frame.byteLength > 0) {
        this.chunks.push(frame);
        this.bytes += frame.byteLength;
        // 音量监测 + 帧计数统一由 applyFrame 更新(this.frames 是 silence.frames 的派生),
        // 保证"判据看到的计数"与"日志里的计数"永远是同一个值。
        this.silence = applyFrame(this.silence, rmsOf(frame), Date.now());
        // 只打首帧与每 20 帧:既能确认"帧在来",又不刷屏
        if (this.frames === 1 || this.frames % 20 === 0) {
          dbg('frame', {
            frames: this.frames,
            voicedFrames: this.silence.voicedFrames,
            bytes: this.bytes,
            size: frame.byteLength,
          });
        }
      } else {
        dbg('frame-empty', { frames: this.frames, got: !!frame });
      }
    });
    this.safeBind('onStop', (res: { tempFilePath?: string }) => {
      // 消费本次停止锁定的代次:它标识"这个 onStop 属于哪一轮录音"。
      // 必须在任何分支之前读取并清空,避免残留值污染下一次停止判定。
      const stopGen = this.pendingStopGen;
      this.pendingStopGen = null;
      // ⚠️ 回调覆盖保护:只响应当前活跃会话的停止
      if (!this.finishing && !this.recording) {
        dbg('stop:ignore-inactive', { owner: this.hooksOwner });
        return;
      }
      // 恢复流程中吞掉"孤儿录音"的 onStop:它属于上一个会话,不能当成本次定稿
      if (this.suppressStopOnce) {
        this.suppressStopOnce = false;
        dbg('stop:suppressed-orphan');
        return;
      }
      void this.finish(res?.tempFilePath, stopGen);
    });
    this.safeBind('onError', (err: { errMsg?: string; errno?: number }) => {
      // ⚠️ 回调覆盖保护:只响应当前活跃会话的错误
      if (!this.recording && !this.switching) {
        dbg('error:ignore-inactive', { owner: this.hooksOwner });
        return;
      }
      const raw = err?.errMsg || '';
      // ⚠️ 微信的录音失败是**异步回调**报出来的,不是 rm.start() 同步抛异常。
      // 因此"参数不被支持时降级为 mp3 整段录音"必须在这里做,而不是在 beginRecord 的 catch 里。
      const issue = classifyPrivacyError(err);
      console.warn('[LiveAsr] 录音失败', { errMsg: raw, errno: err?.errno, kind: issue.kind });

      // 隐私/权限类错误:换 mp3 也一样过不去,直接给可操作的原因,不做无意义重试
      if (issue.kind !== 'other') {
        this.recording = false;
        this.switching = false;
        this.stopTicker();
        this.hooks.onError?.(issue.title, issue);
        return;
      }

      // 单例被占用:上一段会话出错后没停掉的"孤儿录音"还占着 RecorderManager。
      // 降级 mp3 同样起不来(底层还在录),正确做法是先 stop 释放、再自动重启。
      if (raw.includes('audio is recording')) {
        this.recording = false;
        this.switching = false;
        this.stopTicker();
        this.recoverFromBusyRecorder();
        return;
      }

      // 其他错误(参数不被支持 / 机型差异等):实时模式下自动降级一次 mp3 整段录音
      if (this.mode === 'live' && !this.fallbackUsed && !this.switching) {
        this.degradeToFileMode(raw || '录音失败');
        return; // 降级成功与否都在方法内部完成通知
      }

      this.recording = false;
      this.stopTicker();
      this.hooks.onError?.(raw || '录音失败,请重试');
    });
  }

  /** 有则注册、无则跳过:任何异常都不向外抛 */
  private safeBind(name: string, cb: (...args: never[]) => void) {
    try {
      // ⚠️ 先解绑再注册。RecorderManager 是全局单例,若运行时是"追加"语义,
      // 同一回调会被注册两次 -> 一次 stop 触发两次定稿(两条气泡 + 两次 ASR 请求)。
      // 低版本基础库没有 off* 方法,拿不到就跳过(由共享单例 + stop 超时兜底)。
      const offName = `off${name.slice(2)}`; // onStop -> offStop
      const offFn = (this.rm as unknown as Record<string, unknown> | null)?.[offName];
      if (typeof offFn === 'function') {
        (offFn as (...a: unknown[]) => void).call(this.rm);
      }

      const fn = (this.rm as unknown as Record<string, unknown> | null)?.[name];
      if (typeof fn === 'function') {
        (fn as (...a: unknown[]) => void).call(this.rm, cb);
      } else {
        console.warn(`[LiveAsr] 当前运行时不支持 ${name},已跳过注册`);
      }
    } catch (e) {
      console.warn(`[LiveAsr] 注册 ${name} 失败,已跳过`, e);
    }
  }

  get isRecording(): boolean {
    return this.recording;
  }

  get durationSec(): number {
    return this.bytes / BYTES_PER_SEC;
  }

  /**
   * 开始录音。
   *
   * @param owner 调用方标识('orb' | 'consult' | ...)。RecorderManager 是全局单例,
   *   hooks 也只有一份;带上 owner 后,`releaseHooks(owner)` 只会清掉自己注册的回调,
   *   避免浮球卸载时把问诊页正在用的回调一并抹掉(表现为"点了麦克风没有任何反应")。
   */
  async start(hooks: LiveAsrHooks = {}, owner = ''): Promise<void> {
    this.hooks = hooks;
    this.hooksOwner = owner;
    if (this.recording) return;

    if (!this.rm) {
      hooks.onError?.('当前运行环境不支持录音,无法使用语音输入');
      return;
    }

    // ⚠️ 隐私授权必须在"用户点击"的链路上最先完成:
    // 录音(RecorderManager.start)属于隐私接口「访问你的麦克风」,
    // 未在后台隐私指引声明(errno 112)或用户未同意时,微信会直接拦截。
    const auth = await ensurePrivacyAuthorized();
    if (!auth.ok) {
      const issue = auth.issue ?? classifyPrivacyError('privacy authorize failed');
      hooks.onError?.(issue.title, issue);
      return;
    }

    this.chunks = [];
    this.bytes = 0;
    this.interim = '';
    this.finishing = false;
    this.inFlight = false;
    this.fallbackUsed = false;
    this.switching = false;
    this.busyRetry = 0;
    // 每轮录音重置"实时链路"的状态:稳定前缀、静音计时、弱网计数、延迟打点
    this.stableText = '';
    this.prevInterim = '';
    this.chunkFails = 0;
    this.weakNetNotified = false;
    this.canceled = false;
    this.startedAt = Date.now();
    this.firstInterimAt = 0;
    // ⚠️ 状态必须从 newSilenceState() 起步:lastVoiceAt = 0 且有声帧计数 = 0。
    // 旧写法 `lastVoiceAt = Date.now()` 让静音守卫恒真,表现为点开麦克风约 1.4s
    // 就自动停止、识别结果永远为空 —— 即"语音无法转出文字"的直接原因。
    this.silence = newSilenceState();
    this.orphanStopUntil = 0;
    // 新一轮录音:让上一轮所有在途增量请求的响应全部作废
    this.generation += 1;

    // 直接尝试启动录音,不在这里 await getSetting:
    // 任何 await 都会脱离"用户点击"的同步上下文,反而会让录音权限/隐私弹窗无法弹出。
    dbg('start', {
      mode: 'live',
      sampleRate: PCM_SAMPLE_RATE,
      duration: MAX_RECORD_MS,
      frameSizeKB: FRAME_SIZE_KB,
    });
    if (this.beginRecord('live')) {
      this.recording = true;
      hooks.onStart?.();
      // 关键:rm.start() 对不支持的参数组合常常既不抛异常也不回调 onError,
      // 只能靠"有没有帧"来判断采集是否真的启动了。
      this.armFrameWatchdog();
      return;
    }
    hooks.onError?.('无法开始录音,请检查麦克风权限后重试');
  }

  /**
   * 帧看门狗 —— 「看似正常但永远不出字」的核心防线。
   *
   * 微信 RecorderManager 在 format='PCM' + frameSize 首次启动慢/不被支持时会**静默失败**:
   * 无异常、无 onError。结果是 UI 已切到"正在聆听",实际零字节;
   * 而 tick() 因 chunks 为空从不发请求,finish() 又拿不到 tempFilePath
   * (PCM 不落盘),最后 text='' 被前端当作"没听清"静默吞掉。
   *
   * ⚠️ 真机(Android)实测:首帧回调可能延迟到 3s+
   *   (`watchdog:no-frame` → 旧逻辑降级 mp3 → 立刻撞 `audio is recording`:
   *   底层旧会话还活着,新 start 被拒 → 最终还是靠 recoverFromBusyRecorder
   *   停孤儿 + 重启 live 才收到帧)。所以看门狗不再绕 mp3,直接走恢复路径:
   *   停掉底层"半死"的会话 → 重启 live,一次到位,且保住增量识别能力。
   */
  private armFrameWatchdog(): void {
    if (this.frameTimer) clearTimeout(this.frameTimer);
    this.frameTimer = setTimeout(() => {
      this.frameTimer = null;
      if (!this.recording || this.frames > 0) return; // 已停 / 帧正常,不处理
      dbg('watchdog:no-frame', { mode: this.mode, bytes: this.bytes });
      this.recoverFromBusyRecorder();
    }, FIRST_FRAME_TIMEOUT_MS);
  }

  /**
   * 统一降级入口:停掉可能半死的实时会话,改用 mp3 整段录音。
   * 降级机会只有一次;若 mp3 也起不来,必须显式报错(不能再次静默)。
   */
  private degradeToFileMode(reason: string): void {
    if (this.mode === 'file') return;
    if (this.fallbackUsed) {
      dbg('fallback-exhausted', { reason });
      this.recording = false;
      this.hooks.onError?.(`录音不可用(${reason}),请改用文字输入`);
      return;
    }
    this.fallbackUsed = true;
    this.switching = true;
    this.stopTicker();
    this.chunks = [];
    this.bytes = 0;
    dbg('degrade:live->file', { reason });
    // ⚠️ 刻意**不调 rm.stop()**:对"根本没起来"的会话调 stop 会再触发一次 onStop,
    // 而此时 mode 已被 beginRecord 改成 file、chunks 已清空,
    // finish() 会误判成 branch='no-data' 并弹出误导性的"没有采集到音频"。
    const ok = this.beginRecord('file');
    this.switching = false;
    if (!ok) {
      this.recording = false;
      this.hooks.onError?.('无法开始录音,请检查麦克风权限后重试');
    } else {
      dbg('degrade:ok', { mode: 'file' });
    }
  }

  /**
   * 「operateRecorder:fail:audio is recording」的定向恢复。
   *
   * 场景:某次会话在 onError 里把 recording 置 false / 释放了仲裁器,
   * 但底层 RecorderManager 仍在录音(孤儿录音)。此后任何 rm.start() 都被
   * 微信拒绝,且降级 mp3 同样失败,直到 60s duration 自然耗尽。
   * 恢复动作:先 rm.stop() 停掉孤儿(其 onStop 属于旧会话,需吞掉),再重启 live。
   */
  private recoverFromBusyRecorder(): void {
    if (this.busyRetry >= 2) {
      this.busyRetry = 0;
      this.hooks.onError?.('麦克风被占用且无法自动恢复,请稍候再试');
      return;
    }
    this.busyRetry += 1;
    this.suppressStopOnce = true;
    this.chunks = [];
    this.bytes = 0;
    try {
      this.rm?.stop();
    } catch {
      /* 单例状态由微信侧兜底 */
    }
    setTimeout(() => {
      if (this.beginRecord('live')) {
        this.recording = true;
        this.hooks.onStart?.();
        this.armFrameWatchdog();
        dbg('recover:restart-ok', { attempt: this.busyRetry });
        // 兜底:孤儿 onStop 若迟不到/不来,1.5s 后主动清掉抑制标记,
        // 否则它会把用户接下来的正常停止也吞掉(真机表现为 stop:timeout + 定稿丢失)。
        setTimeout(() => {
          if (this.suppressStopOnce) {
            dbg('stop:suppress-guard-clear');
            this.suppressStopOnce = false;
          }
        }, 1500);
      } else {
        this.hooks.onError?.('麦克风被占用且无法自动恢复,请稍候再试');
      }
    }, 500);
  }

  /**
   * 以指定模式启动录音。
   * live = PCM + frameSize(支持 onFrameRecorded,能"边说边出字");
   * file = mp3 整段录音(任何基础库都支持的老写法)。
   *
   * ⚠️ 判据说明:微信录音失败**多数是异步 onError**,同步抛异常只覆盖参数立即非法的情况。
   * 所以这里的返回值只代表"同步启动有没有问题",真正的降级由 onError 分支触发(见 bindHandlers)。
   */
  private beginRecord(mode: 'live' | 'file'): boolean {
    if (!this.rm) return false;
    this.mode = mode;
    // 每轮录音重置静音状态(含帧计数),判据见 asrSilence.ts
    this.silence = newSilenceState();
    try {
      if (mode === 'live') {
        // rm.start() 官方签名返回 void,失败一律走**异步 onError**;
        // 所以这里只能记录"发出的参数",真正的成败由帧看门狗与 onError 兜住。
        dbg('begin:live', {
          params: {
            sampleRate: PCM_SAMPLE_RATE,
            format: 'PCM',
            frameSizeKB: FRAME_SIZE_KB,
            durationMs: MAX_RECORD_MS,
          },
        });
        this.rm.start({
          duration: MAX_RECORD_MS,
          sampleRate: PCM_SAMPLE_RATE,
          numberOfChannels: 1,
          format: 'PCM',
          frameSize: FRAME_SIZE_KB,
        });
        this.startTicker();
      } else {
        this.rm.start({
          duration: MAX_RECORD_MS,
          format: 'mp3',
          sampleRate: PCM_SAMPLE_RATE,
          numberOfChannels: 1,
          encodeBitRate: 24000,
        });
      }
      return true;
    } catch (e) {
      console.warn(`[LiveAsr] ${mode} 模式启动失败`, e);
      // 同步失败且还没降级过:直接退到 mp3 再试一次
      if (mode === 'live' && !this.fallbackUsed) {
        this.fallbackUsed = true;
        return this.beginRecord('file');
      }
      return false;
    }
  }

  /** 主动结束录音;最终文本通过 stop() 的返回值给出 */
  async stop(): Promise<string> {
    if (!this.recording || !this.rm) return this.interim;
    this.finishing = true;
    // 锁定本轮代次,供随后的 onStop 判断"是否已被新一轮取代"(P1 串台防护)
    this.pendingStopGen = this.generation;
    this.stopTicker();
    return new Promise<string>((resolve) => {
      // 3s 超时兜底:降低用户等待时间,同时给正常识别留够余量。
      // 原 8s 设计过于保守,导致异常时用户体感"卡很久"。
      // 实测正常情况下 stop→onStop 在 500ms 内完成,3s 足够覆盖弱网场景。
      const guard = setTimeout(() => {
        if (this.finalResolve) {
          dbg('stop:timeout', { frames: this.frames, bytes: this.bytes, mode: this.mode });
          this.finalResolve = null;
          this.recording = false;
          this.finishing = false;
          // 本轮已放弃:给随后的孤儿 onStop 开一个吞掉窗口,避免重复识别与重复气泡
          this.orphanStopUntil = Date.now() + ORPHAN_STOP_WINDOW_MS;
          if (!this.interim) {
            this.hooks.onError?.(
              this.frames === 0
                ? '没有采集到音频数据,请检查麦克风权限后重试'
              : '录音结束超时,已停止等待。如果有识别结果会自动填入',
            );
          }
          resolve(this.interim);
        }
      }, 3000);
      this.finalResolve = (text: string) => {
        clearTimeout(guard);
        resolve(text);
      };
      try {
        this.rm!.stop();
      } catch {
        clearTimeout(guard);
        this.recording = false;
        this.finalResolve = null;
        resolve(this.interim);
      }
    });
  }

  /**
   * 清空回调,避免页面卸载后旧回调仍打到已卸载的组件上。
   *
   * @param owner 只在该 owner 与当前持有者一致时才清空;不传则无条件清空(兼容旧写法)。
   */
  releaseHooks(owner?: string) {
    if (owner !== undefined && owner !== this.hooksOwner) {
      dbg('hooks:skip-release', { caller: owner, holder: this.hooksOwner });
      return;
    }
    this.hooks = {};
    this.hooksOwner = '';
  }

  /** 当前持有 hooks 的调用方 */
  get hooksHolder(): string {
    return this.hooksOwner;
  }

  private finalResolve: ((t: string) => void) | null = null;

  private startTicker() {
    this.stopTicker();
    this.timer = setInterval(() => {
      void this.tick();
    }, TICK_MS);
  }

  private stopTicker() {
    if (this.timer) {
      clearInterval(this.timer);
      this.timer = null;
    }
  }

  /** 一次增量解码:写文件 -> 上传 -> 刷新临时文案 */
  private async tick() {
    // 降级模式(整段录音)拿不到帧,没有可增量识别的音频
    if (this.mode !== 'live') return;
    if (this.finishing) return;

    // 静音自动断句:说完停顿约 1.2s 就自动收尾,用户不必再点一次按钮。
    //
    // ⚠️ 必须放在 inFlight 判断**之前**:旧顺序里一次 12s 的慢请求会让所有 700ms
    // tick 全部早退,静音断句被活活饿死,用户只能手动点「说完」。
    // ⚠️ 判据在 asrSilence.shouldAutoStop 里:必须以**有声帧计数**为准,绝不能用帧总数。
    // RecorderManager 在纯静音时照样持续吐帧(frames 恒 > 0),旧代码据此判定的结果是
    // 刚点下麦克风就被认为"沉默了 1.2s" -> 自动停止 -> 空文本 -> 前端报"没有听清",
    // 这正是「语音转不出文字」的直接原因。
    const now = Date.now();
    if (shouldAutoStop(this.silence, now)) {
      dbg('silence:autostop', {
        quietMs: now - this.silence.lastVoiceAt,
        voicedFrames: this.silence.voicedFrames,
        frames: this.silence.frames,
        durationSec: Number(this.durationSec.toFixed(2)),
      });
      void this.stop();
      return;
    }

    if (this.inFlight) return;
    if (this.durationSec < MIN_WINDOW_SEC || this.chunks.length === 0) return;

    // ---------------- VAD 门控:静音窗口绝不送进识别器 ----------------
    // 旧逻辑只要「攒够音频」就上传,voicedFrames===0 的纯静音窗口照样送给
    // faster-whisper,于是 Whisper 在没有声学约束时自回归循环,吐出
    // 「肩膀肩膀…」「体肤肤肤…」这类重复串,再被 mergeInterim 逐片累积成整屏垃圾字。
    // 两道判据:
    //   ① 本轮从未出过声 -> 直接跳过(连请求都不发);
    //   ② 最近 1s 窗口能量低于 SILENCE_RMS -> 跳过(说话中的停顿片)。
    //     ⚠️ 不能用整段 win 的 RMS:win 是 8s 回看窗口,里面含更早的人声,
    //     用整窗会把纯静音片误判为有声。识别仍送完整 win 保留上下文。
    // 跳过只是不发这一片,录音与静音计时照常,不影响用户继续说话。
    if (this.silence.voicedFrames === 0) return;
    const full = concatBuffers(this.chunks);
    const win = tailBuffer(full, MAX_WINDOW_SEC * BYTES_PER_SEC);
    if (rmsOf(tailBuffer(win, BYTES_PER_SEC)) < SILENCE_RMS) {
      dbg('chunk:skip-silence', { frames: this.frames, voicedFrames: this.silence.voicedFrames });
      return;
    }

    this.inFlight = true;
    const bytes = this.bytes;
    const frames = this.frames;
    const generation = this.generation;
    try {
      await this.writePcm(this.interimPath, win);
      const started = Date.now();
      const { text } = await recognizeSpeechChunk(this.interimPath, PCM_SAMPLE_RATE);

      // 跨轮(已换代)的迟到响应一律丢弃 —— 新一轮录音 / 取消之后的旧分片
      // 不能写回气泡。
      // ⚠️ 刻意**不再用 this.finishing 判迟到**(P3):静音断句后 finish() 会
      // 先等本轮最后一个 inFlight 分片返回,它代次相同、属于本轮,理应正常
      // 刷新 interim 把整句补齐,否则用户会看到「出字到一半卡住等定稿」。
      if (generation !== this.generation) {
        dbg('chunk:drop-late', { generation, current: this.generation });
        return;
      }
      // 垃圾文本不参与 LCP 计算,否则会被钉成 stableText 永久残留
      if (isGarbageAsrText(text)) {
        dbg('chunk:drop-garbage', { len: (text || '').length });
        return;
      }

      const merged = this.mergeInterim(text);
      this.interim = merged.display;
      if (!this.firstInterimAt && merged.display) {
        this.firstInterimAt = Date.now();
        dbg('latency:first', { ms: this.firstInterimAt - this.startedAt });
      }
      // 打点:音频是否真的发出去了 / 回来了多少字
      dbg('chunk', {
        frames,
        bytes,
        sentBytes: win.byteLength,
        ms: Date.now() - started,
        textLen: (text || '').length,
        stable: merged.stable.length,
        preview: merged.display.slice(-30),
      });
      this.chunkFails = 0;
      this.hooks.onInterim?.(merged.display, this.durationSec);
    } catch (e) {
      // 增量解码失败不打断录音:定稿那一次仍会拿到完整结果
      this.chunkFails += 1;
      console.warn('[LiveAsr] 增量识别失败', e);
      if (this.chunkFails >= CHUNK_FAIL_LIMIT && !this.weakNetNotified) {
        this.weakNetNotified = true;
        this.hooks.onWeakNet?.('网络不太稳定,录音继续,说完后会自动补全识别');
      }
    } finally {
      this.inFlight = false;
    }
  }

  /**
   * 中间结果合并:把"多轮解码一致的部分"钉成稳定前缀,只让尾部随新音频变化。
   *
   * 直接整体覆盖(旧做法)会有明显抖动:模型每轮都会重写整句,用户看到文字反复跳变。
   * 这里用最长公共前缀(LCP)推进稳定区,并回退到最近的标点/空格再钉死,
   * 避免出现"半个词被固定住"的怪异效果。
   */
  private mergeInterim(text: string): { stable: string; display: string } {
    // 双保险:tick() 已过滤,但垃圾文本绝不能进入 LCP 计算 —— 一旦被钉成
    // stableText,后续正确结果会被强行拼成「垃圾前缀 + 新文本」永久残留。
    if (!text || isGarbageAsrText(text)) return { stable: this.stableText, display: this.stableText };
    const prev = this.prevInterim;
    if (prev) {
      const lcp = commonPrefix(prev, text);
      if (lcp > this.stableText.length) {
        let cut = lcp;
        while (cut > this.stableText.length && !BREAK_CHARS.test(text[cut - 1] || '')) cut -= 1;
        this.stableText = text.slice(0, cut);
      }
    }
    this.prevInterim = text;
    return {
      stable: this.stableText,
      display: this.stableText + text.slice(this.stableText.length),
    };
  }

  /** 中途取消:停止录音,但**不识别、不回传文本** */
  async cancel(): Promise<void> {
    if (!this.recording || !this.rm) return;
    this.canceled = true;
    // 作废本轮所有在途增量请求,防止 cancel 后迟到的响应再写 interim
    this.generation += 1;
    // cancel 的 onStop 同样要锁定代次:切页取消后若紧接着开新一轮,
    // 迟到的 onStop 不能被当成新一轮的定稿(P1)
    this.pendingStopGen = this.generation;
    this.stopTicker();
    this.chunks = [];
    this.bytes = 0;
    this.stableText = '';
    this.prevInterim = '';
    try {
      this.rm.stop();
    } catch {
      /* 单例状态由微信侧兜底 */
    }
  }

  private writePcm(path: string, buffer: ArrayBuffer): Promise<void> {
    return new Promise((resolve, reject) => {
      const fs = Taro.getFileSystemManager();
      fs.writeFile({
        filePath: path,
        data: buffer,
        success: () => resolve(),
        fail: (err) => reject(err),
      });
    });
  }

  /** onStop 回调:停止定时器 -> 定稿识别 -> 交给页面
   *
   * @param stopGen 触发这次 onStop 的停止所属代次(由 stop()/cancel() 锁定);
   *                为 null 表示系统自动停止(录满 60s),没有主动停止动作。
   */
  private async finish(tempFilePath?: string, stopGen: number | null = null) {
    // ---------------- P1:跨会话串台防护(必须放在任何状态改动之前) ----------------
    // 场景:上一轮 rm.stop() 的 onStop 在新一轮 start() 之后才到达。此刻
    //   · this.chunks / bytes 已被新一轮清空(frames=0);
    //   · this.generation 已被新一轮 start() 推高;
    //   · 但 tempFilePath 仍指向**上一轮**的完整音频。
    // 旧逻辑的 branch 判定因此落到 'temp-file',把上一轮音频当新一轮定稿上传,
    // 于是同一段话被识别两次,或冒出不属于本轮的文本(真机日志实锤:
    // frame{bytes:331520} → start → finish{temp-file,frames:0} → upload size 331520)。
    //
    // 判据(全部成立才丢弃,尽量不误伤正常回调):
    //   ① 有主动停止记录且代次已变 —— 明确属于被取代的旧会话;
    //   ② 非 cancel / 非孤儿保护窗口 —— 这两类由下面各自的分支处理;
    //   ③ live 模式且 chunks 为空 —— live 的音频本该在内存里;
    //   ④ onStop 带着 tempFilePath —— 即旧逻辑会走 temp-file 分支的风险点。
    // 直接 return:不发定稿、不回调、**不修改任何属于新一轮的状态**
    // (recording / chunks / finalResolve / generation 全部保持不动)。
    if (
      stopGen !== null &&
      stopGen !== this.generation &&
      !this.canceled &&
      Date.now() >= this.orphanStopUntil &&
      this.mode === 'live' &&
      this.chunks.length === 0 &&
      !!tempFilePath
    ) {
      dbg('finish:stale-stop', {
        stopped: stopGen,
        current: this.generation,
        frames: this.frames,
        bytes: this.bytes,
      });
      return;
    }

    const wasFinishing = this.finishing;
    // ⚠️ 换代**推迟**到「等完本轮最后一次增量」之后(P3),不在入口做。
    // 旧顺序入口就 generation += 1,而静音断句触发的最后一个 inFlight 分片
    // (往往含用户刚说完的完整句)回来时必然被 tick() 判为 drop-late 丢掉,
    // 日志里 8+ 次丢的都是有字结果,用户看到「出字到一半卡住等定稿」。
    this.recording = false;
    this.stopTicker();
    if (this.frameTimer) {
      clearTimeout(this.frameTimer);
      this.frameTimer = null;
    }
    const resolve = this.finalResolve;
    this.finalResolve = null;

    // stop() 已超时放弃后迟到的 onStop:属于被放弃的孤儿会话。
    // 若照常走完全程,会再发一次识别请求、并把同一段文本第二次推给页面 ——
    // 叠加下面的 hooks.onFinal,页面会出重复气泡 / 重复 toast。
    if (Date.now() < this.orphanStopUntil) {
      dbg('finish:orphan-stop', { remainMs: this.orphanStopUntil - Date.now() });
      // 入口已不自动换代,这里补一次(等价旧行为):本轮作废,挡住 stop()
      // 超时前发出的在途增量响应,避免它们把旧文本写回聆听气泡。
      this.generation += 1;
      this.orphanStopUntil = 0;
      this.finishing = false;
      this.chunks = [];
      this.bytes = 0;
      this.interim = '';
      return;
    }

    // 用户中途取消:直接丢弃音频,不识别也不回传文本
    if (this.canceled) {
      // 同样补一次换代:作废 cancel 前所有在途分片
      this.generation += 1;
      this.canceled = false;
      this.finishing = false;
      this.chunks = [];
      this.bytes = 0;
      this.interim = '';
      dbg('finish:canceled');
      resolve?.('');
      return;
    }

    // 到时长上限被系统自动停止时,给用户一个明确提示,而不是"说着说着就断了"
    if (!wasFinishing) this.hooks.onAutoStop?.();

    // ---- P3:先让本轮最后一次增量落地,再换代 ----
    // 静音断句 → stop() 时,最后一次 tick() 发出的请求常还在 inFlight
    // (实测单次往返 1.5~1.9s > 静音 hold 1.2s)。它属于本轮、代次未变,
    // tick() 因此会正常刷新 interim 把整句补齐,用户不会看到文字卡半截。
    // 等完再换代:此后到达的任何增量响应才算「迟到」,一律丢弃。
    // 上限 3s(与 stop() 超时 guard 对齐);正常路径 inFlight=false 时零等待。
    for (let i = 0; i < 30 && this.inFlight; i += 1) {
      await new Promise((r) => setTimeout(r, 100));
    }
    this.generation += 1;

    const full = this.chunks.length ? concatBuffers(this.chunks) : null;
    // 打点:定稿走哪条分支 —— 这是区分"没采集到"与"识别为空"的关键
    // ⚠️ P1 硬底线:temp-file 只属于 mp3 降级模式(mode='file'),因为只有它
    // 没有 onFrameRecorded、音频全在 tempFilePath 里。live 模式的音频在内存
    // chunks 中;即使 chunks 为空也**绝不**使用 tempFilePath —— 那个文件可能
    // 属于上一轮录音,拿它定稿就是跨会话串台。这样即使上面的 stale 判定漏网,
    // 也只会得到 no-data 提示,绝不会把旧音频上传成新一轮文本。
    const branch = full && full.byteLength >= BYTES_PER_SEC * 0.5
      ? 'pcm-final'
      : this.mode === 'file' && tempFilePath
        ? 'temp-file'
        : 'no-data';
    dbg('finish:begin', {
      branch,
      frames: this.frames,
      bytes: this.bytes,
      mode: this.mode,
      tempFilePath: tempFilePath ? '有' : '无',
    });
    try {
      let text = '';
      if (branch === 'pcm-final') {
        await this.writePcm(this.finalPath, full as ArrayBuffer);
        const res = await recognizeSpeech(this.finalPath);
        text = res.text;
      } else if (branch === 'temp-file') {
        const res = await recognizeSpeech(tempFilePath as string);
        text = res.text;
      }
      if (!text) {
        // 区分两种"空":采集为空 vs 识别为空,提示文案不同,便于现场定位
        const msg =
          branch === 'no-data'
            ? '没有采集到音频数据,请检查麦克风权限后重试'
            : '没有听清,请靠近麦克风再说一次';
        dbg('finish:empty', { branch, msg });
        this.hooks.onError?.(msg);
        // ⚠️ 空结果**不回调 onFinal**:页面拿到空串既无心文案可渲染,
        // 又可能与 onError 竞争(两条 toast / 两个 setState),是"报错不断"的来源之一。
      } else {
        dbg('finish:ok', { branch, textLen: text.length, preview: text.slice(0, 30) });
        dbg('latency:final', {
          firstMs: this.firstInterimAt ? this.firstInterimAt - this.startedAt : -1,
          finalMs: Date.now() - this.startedAt,
        });
        this.hooks.onFinal?.(text);
      }
      resolve?.(text);
    } catch (e) {
      const msg = e instanceof Error ? e.message : '识别失败,请重试';
      this.hooks.onError?.(msg);
      // 同样不回调 onFinal(''):失败路径只有一条通知渠道
      resolve?.('');
    } finally {
      this.chunks = [];
      this.bytes = 0;
      this.interim = '';
      // 稳定前缀必须随一轮录音结束清零:旧逻辑只在 start()/cancel() 重置,
      // 定稿后残留的 stableText 会被带进下一次「边说边出字」的拼接。
      this.stableText = '';
      this.prevInterim = '';
      this.finishing = false;
    }
  }

  /** 页面卸载时调用,避免定时器泄漏 */
  dispose() {
    this.stopTicker();
    if (this.frameTimer) {
      clearTimeout(this.frameTimer);
      this.frameTimer = null;
    }
    this.releaseHooks();
    // 录音还在进行时不要清 finalResolve,否则 stop() 的 Promise 就没人 resolve 了
    if (this.recording) return;
    this.chunks = [];
    this.bytes = 0;
    this.finalResolve = null;
  }
}

/**
 * 全局唯一的 LiveAsr 实例。
 *
 * 为什么必须共享:
 * `RecorderManager` 是全局单例,LiveAsr 在构造期就把 onFrameRecorded/onStop/onError
 * 注册上去了。语音精灵(浮球)与问诊页各 new 一个,后注册者会把前者顶掉 ——
 * 问诊页的 onStop 收不到,`stop()` 的 Promise 就永久挂起,录音按钮从此卡死。
 *
 * 共享之后,谁在用谁负责 `start(hooks)`(内部会覆盖 hooks),用完 `releaseHooks()`。
 * 并发互斥由 `services/assistant/audioArbiter.ts` 保证。
 */
let sharedAsr: LiveAsr | null = null;

export function getSharedLiveAsr(): LiveAsr {
  if (!sharedAsr) {
    // 无需 try/catch:LiveAsr 的构造函数已保证不抛(内部能力探测 + rm=null 降级)。
    // 旧写法在 catch 里再 `new LiveAsr()`,同一个构造函数同一份能力探测,必然再失败,
    // 等于没有兜底;真正的兜底放在构造函数与 start() 的空 rm 分支里。
    sharedAsr = new LiveAsr();
  }
  return sharedAsr;
}
