import Taro from '@tarojs/taro';
import { API_BASE, STORAGE_KEYS } from '@/config';
import { trySilentRelogin } from './api';

// ==================== 多模态输入上传封装 ====================
// 语音识别 / 图片识别后端走 multipart 文件上传(Taro.uploadFile),
// 返回统一的 { text } 结构,前端再把 text 作为输入接入现有 SSE 问诊。
//
// ⚠️ Taro.uploadFile 与 Taro.request 是两条独立通道:
//    401 静默重登只在 api.ts 的 request 里实现了,上传通道必须自己复用同一套逻辑,
//    否则登录态一失效,就会出现"文本聊天正常、语音/图片全部报错"。

export interface RecognizeResult {
  text: string;
}

interface UploadFileOptions {
  url: string; // 已含 API_BASE 的路径(可带 query)
  filePath: string; // 本地临时文件路径
  name: string; // 表单字段名(audio / image)
  timeout?: number; // 超时(ms)。增量识别用小超时,避免卡住整条准实时链路
}

/** 单次上传(不做鉴权重试),便于 uploadFile 在外层做"401 -> 重登 -> 重试一次" */
function doUpload(
  opts: UploadFileOptions
): Promise<{ statusCode: number; data: string }> {
  const token = Taro.getStorageSync(STORAGE_KEYS.TOKEN);
  const url = `${API_BASE}${opts.url}`;
  // 打点:音频/图片**发出去之前**——记录目标地址、字段与文件是否存在
  Taro.getFileSystemManager().getFileInfo({
    filePath: opts.filePath,
    success: (info) =>
      console.info('[ASR] upload:begin', {
        url,
        name: opts.name,
        size: info.size,
      }),
    fail: (e) =>
      console.warn('[ASR] upload:file-missing', {
        url,
        filePath: opts.filePath,
        err: e,
      }),
  });
  return new Promise((resolve, reject) => {
    Taro.uploadFile({
      url,
      filePath: opts.filePath,
      name: opts.name,
      header: token ? { Authorization: `Bearer ${token}` } : {},
      timeout: opts.timeout ?? 120000,
      success: (res) => {
        // 打点:服务端**返回了什么**——status + body 前 200 字符。
        // 有 status=200 且 text=""  => 音频到了,但被判为静音/无语音(看后端 no_speech_prob)
        // 有 status=401/502         => 鉴权或后端问题
        // 无这条日志              => 请求根本没出去(域名/网络/路径)
        console.info('[ASR] upload:done', {
          url,
          status: res.statusCode,
          body: String(res.data).slice(0, 200),
        });
        resolve({ statusCode: res.statusCode, data: String(res.data) });
      },
      fail: (err) => {
        const errMsg = (err as { errMsg?: string })?.errMsg || '';
        console.warn('[ASR] upload:fail', { url, errMsg });
        if (errMsg.includes('ERR_CONNECTION_REFUSED') || errMsg.includes('request:fail')) {
          reject(new Error(`无法连接后端服务 ${API_BASE}:请先启动后端再重试`));
        } else if (errMsg.includes('timeout') || errMsg.includes('time out')) {
          // 微信真机上报的是 "uploadFile:fail fail:time out"(带空格),工具里是 "timeout",两者都要认
          reject(new Error('识别超时,请重试'));
        } else {
          reject(new Error(errMsg || '上传失败'));
        }
      },
    });
  }) as Promise<{ statusCode: number; data: string }>;
}

/**
 * 通用文件上传 + 结果解析。
 * - 401:先静默重登换新 token 再重试一次(与 api.ts 行为一致),仍失败才报"登录已过期";
 * - 4xx/5xx:从 { detail } 提取可读错误信息(503 的模型缺失指引原样透出)。
 */
async function uploadFile<T extends RecognizeResult>(
  opts: UploadFileOptions,
  attempt = 0
): Promise<T> {
  const res = await doUpload(opts);

  if (res.statusCode === 401) {
    if (attempt === 0) {
      const refreshed = await trySilentRelogin();
      if (refreshed) return uploadFile<T>(opts, attempt + 1);
    }
    throw new Error('登录已过期,请重新进入小程序再试');
  }

  if (res.statusCode >= 400) {
    let detail = `识别失败(${res.statusCode})`;
    try {
      const parsed = JSON.parse(res.data) as { detail?: string };
      if (parsed.detail) detail = parsed.detail;
    } catch {
      /* 非 JSON 错误体,用默认文案 */
    }
    throw new Error(detail);
  }

  try {
    return JSON.parse(res.data) as T;
  } catch {
    throw new Error('识别结果解析失败,请重试');
  }
}

/**
 * 语音识别:录音文件 -> 文本
 */
export function recognizeSpeech(filePath: string): Promise<RecognizeResult> {
  return uploadFile<RecognizeResult>({ url: '/api/asr', filePath, name: 'audio' });
}

/**
 * 增量语音识别:录音过程中的**裸 PCM** 片段 -> 文本(准实时"边说边出字"用)。
 * 结果可能为空串(用户还没开口),调用方按"暂无内容"处理即可,不是错误。
 */
export function recognizeSpeechChunk(
  filePath: string,
  sampleRate: number
): Promise<RecognizeResult> {
  return uploadFile<RecognizeResult>({
    url: `/api/asr/chunk?sample_rate=${sampleRate}`,
    filePath,
    name: 'audio',
    // 15s 而不是默认 120s:增量请求是"这一轮没赶上就跳过"的语义,卡太久会让后续分片排队。
    // 之前 8s 在真机上必超时——每条分片原本都走讯飞新建 websocket,加上建连/握手远超 8s;
    // 现在后端增量已固定走本地 faster-whisper(毫秒级),15s 只是给首次加载模型和弱网留余量。
    timeout: 15000,
  });
}

/**
 * 图片识别:图片文件 -> 文本
 *
 * @param prompt 自定义识别指令;给了它就**不套用**场景模板
 * @param scene  识别场景:auto(自动判断类型) / drug(药品三段式) / report(报告化验单)
 *               不传即 auto —— 上传药品照片时会自动识别药名并输出适应症/用法用量/禁忌
 */
export function recognizeImage(
  filePath: string,
  prompt?: string,
  scene?: string
): Promise<RecognizeResult> {
  const params: string[] = [];
  if (prompt) params.push(`prompt=${encodeURIComponent(prompt)}`);
  if (scene) params.push(`scene=${encodeURIComponent(scene)}`);
  const qs = params.length ? `?${params.join('&')}` : '';
  return uploadFile<RecognizeResult>({ url: `/api/vision${qs}`, filePath, name: 'image' });
}
