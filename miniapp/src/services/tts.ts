/**
 * 语音播报(TTS)服务 — 讯飞在线语音合成的客户端封装。
 *
 * 职责边界:
 * - 只负责"文本 -> 音频 -> 播放/停止/打断",不做任何医疗判断;
 * - 与 api.ts 共用鉴权与 401 静默重登,失败时由调用方降级为纯文字展示;
 * - 半双工打断:用户重新开口时调用 stop(),立即停播并释放播放器。
 *
 * 为什么写临时文件而不是直接播网络地址:
 * 小程序 InnerAudioContext 对 arraybuffer 没有原生 src 支持,必须先把
 * /api/tts 返回的 mp3 二进制写入 USER_DATA_PATH,再用本地路径播放。
 */

import Taro from '@tarojs/taro';
import { API_BASE, STORAGE_KEYS } from '@/config';
import { trySilentRelogin } from './api';

export interface SpeakHooks {
  onStart?: () => void;
  onEnd?: () => void;
  onError?: (message: string) => void;
}

interface SpeakHandle {
  /** 停止当前播报(半双工打断);幂等 */
  stop: () => void;
  /** 当前是否仍在播放 */
  isPlaying: () => boolean;
}

const AUDIO_DIR = 'tts';
let seq = 0;

function dataPath(name: string): string {
  const root = (Taro.env && Taro.env.USER_DATA_PATH) || '';
  return root ? `${root}/${AUDIO_DIR}/${name}` : `${AUDIO_DIR}/${name}`;
}

/** 确保目录存在(微信小程序 writeFile 不会自动建目录) */
function ensureDir(): void {
  try {
    Taro.getFileSystemManager().mkdirSync(dataPath(''), true);
  } catch {
    /* 目录已存在或运行时不支持,writeFile 会再报一次,这里不重复抛 */
  }
}

/** arraybuffer -> UTF8 字符串,用于读取后端错误 JSON 的 detail */
function bufferToText(buf: ArrayBuffer): string {
  if (!buf) return '';
  try {
    if (typeof TextDecoder !== 'undefined') return new TextDecoder('utf-8').decode(buf);
  } catch {
    /* 低版本基础库无 TextDecoder,走下面的逐字节解码 */
  }
  const bytes = new Uint8Array(buf);
  let binary = '';
  for (let i = 0; i < bytes.length; i += 8192) {
    binary += String.fromCharCode.apply(null, Array.from(bytes.subarray(i, i + 8192)));
  }
  try {
    return decodeURIComponent(escape(binary));
  } catch {
    return binary;
  }
}

/** 单次请求音频(带 401 静默重登重试一次),返回 mp3 ArrayBuffer */
async function fetchAudio(text: string, attempt = 0): Promise<ArrayBuffer> {
  const token = Taro.getStorageSync(STORAGE_KEYS.TOKEN);
  return new Promise<ArrayBuffer>((resolve, reject) => {
    Taro.request({
      url: `${API_BASE}/api/tts`,
      method: 'POST',
      data: { text },
      responseType: 'arraybuffer',
      timeout: 30000,
      header: {
        'Content-Type': 'application/json',
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
      },
      success: async (res) => {
        if (res.statusCode === 401 && attempt === 0) {
          const refreshed = await trySilentRelogin();
          if (refreshed) {
            fetchAudio(text, 1).then(resolve, reject);
            return;
          }
          reject(new Error('登录已过期,请重新登录后再试'));
          return;
        }
        if (res.statusCode !== 200) {
          let detail = `语音合成失败(${res.statusCode})`;
          try {
            const parsed = JSON.parse(bufferToText(res.data as ArrayBuffer)) as { detail?: string };
            if (parsed.detail) detail = parsed.detail;
          } catch {
            /* 非 JSON 错误体,用默认文案 */
          }
          reject(new Error(detail));
          return;
        }
        resolve(res.data as ArrayBuffer);
      },
      fail: (err) => {
        const errMsg = (err as { errMsg?: string })?.errMsg || '';
        if (errMsg.includes('timeout')) reject(new Error('语音合成超时,请重试'));
        else if (errMsg.includes('ERR_CONNECTION_REFUSED') || errMsg.includes('request:fail'))
          reject(new Error(`无法连接后端服务,请检查网络或服务是否启动`));
        else reject(new Error(errMsg || '语音合成请求失败'));
      },
    });
  });
}

/** 写临时文件;返回文件路径,失败时给出明确原因 */
function writeTempFile(buf: ArrayBuffer): string {
  ensureDir();
  const path = dataPath(`speak-${Date.now()}-${++seq}.mp3`);
  try {
    // data 为 ArrayBuffer 时不传 encoding:部分真机基础库传了会把二进制当文本处理
    Taro.getFileSystemManager().writeFileSync(path, buf);
    return path;
  } catch (e) {
    console.error('[TTS] 写临时文件失败', e);
    throw new Error('语音文件写入失败,请检查存储空间');
  }
}

/** 尽力删除临时文件(播完/打断后都要清理,避免长期占用存储) */
function removeTempFile(path: string): void {
  try {
    Taro.getFileSystemManager().unlinkSync(path);
  } catch {
    /* 文件已被清理或未生成,忽略 */
  }
}

/** 全局单例:InnerAudioContext 是平台资源,页面切换必须复用同一实例 */
class SpeechPlayer {
  private ctx: Taro.InnerAudioContext | null = null;
  private currentPath = '';
  private playing = false;
  private generation = 0;

  get isPlaying(): boolean {
    return this.playing;
  }

  /**
   * 合成并播放一段文本。失败时只回调 onError,不抛异常 —— 让通话页统一降级为文字。
   * 新一次 speak 会自动打断上一次(半双工)。
   */
  async speak(text: string, hooks: SpeakHooks = {}): Promise<SpeakHandle> {
    this.stop();
    const gen = ++this.generation;

    let path = '';
    try {
      const buf = await fetchAudio(text);
      if (gen !== this.generation) return this.handleFor(gen); // 已被 stop/新 speak 取代
      path = writeTempFile(buf);
      this.currentPath = path;
    } catch (e) {
      if (gen !== this.generation) return this.handleFor(gen);
      const message = e instanceof Error ? e.message : String(e);
      console.error('[TTS] 合成失败', message);
      hooks.onError?.(message);
      return this.handleFor(gen);
    }

    return new Promise<SpeakHandle>((resolve) => {
      try {
        const ctx = Taro.createInnerAudioContext();
        this.ctx = ctx;
        ctx.src = path;
        ctx.obeyMuteSwitch = false; // 静音模式下仍播报医疗提示,避免漏听危险信号
        ctx.onPlay(() => {
          if (gen !== this.generation) return;
          this.playing = true;
          hooks.onStart?.();
        });
        const finish = () => {
          if (gen !== this.generation) return;
          this.playing = false;
          removeTempFile(path);
          this.currentPath = '';
          hooks.onEnd?.();
        };
        ctx.onEnded(finish);
        ctx.onError((err) => {
          if (gen !== this.generation) return;
          console.error('[TTS] 播放失败', err);
          this.playing = false;
          removeTempFile(path);
          this.currentPath = '';
          hooks.onError?.('语音播放失败,请查看文字内容');
        });
        ctx.play();
      } catch (e) {
        console.error('[TTS] 播放器初始化失败', e);
        removeTempFile(path);
        hooks.onError?.('当前设备不支持语音播放,请查看文字内容');
      }
      resolve(this.handleFor(gen));
    });
  }

  private handleFor(gen: number): SpeakHandle {
    return {
      stop: () => {
        if (gen !== this.generation) return;
        this.stop();
      },
      isPlaying: () => gen === this.generation && this.playing,
    };
  }

  /** 停播并清理;用户重新开口/结束通话/页面隐藏时调用 */
  stop(): void {
    this.generation += 1;
    this.playing = false;
    if (this.ctx) {
      try {
        this.ctx.stop();
        this.ctx.destroy();
      } catch {
        /* 播放器可能已销毁 */
      }
      this.ctx = null;
    }
    if (this.currentPath) {
      removeTempFile(this.currentPath);
      this.currentPath = '';
    }
  }

  /** 页面卸载时调用;不回调 onEnd,避免触发不必要的状态迁移 */
  destroy(): void {
    this.stop();
  }
}

export const speechPlayer = new SpeechPlayer();
