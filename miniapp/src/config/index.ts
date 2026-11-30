import Taro from '@tarojs/taro'
import { LAN_API } from './lan-ip.generated'

// 全局配置
// API 基础地址:生产部署需 HTTPS 且在小程序后台配置 request 合法域名
// 本地联调默认用 127.0.0.1 而非 localhost:
// 部分机器 localhost 会优先解析到 IPv6 的 ::1,而后端 uvicorn 只监听 IPv4,
// 结果请求直接 ERR_CONNECTION_REFUSED(开发者工具里表现为 request:fail)。
//
// ⚠️ 真机调试/预览:小程序运行在手机上,127.0.0.1 指向手机自身,连不到 PC 后端。
//    真机改用 LAN_API —— 由 scripts/sync-lan-ip.mjs 在每次构建前自动识别本机
//    当前局域网 IP 生成,源码里不再写死地址,换 WiFi 也不会失效。
//
// 优先级(从高到低):
//   1. 本地存储 mb_api_base —— 现场换网络、来不及重新构建时,在开发者工具
//      「调试器 → Storage」里加一条 mb_api_base=http://新IP:8000,冷启动小程序即可生效
//   2. 构建环境变量 VITE_API_BASE(上线/云端域名走这条)
//   3. 真机 → LAN_API(自动同步的局域网地址);模拟器 → 127.0.0.1
export const STORAGE_KEYS_API_BASE = 'mb_api_base'

function resolveApiBase(): string {
  try {
    const override = Taro.getStorageSync(STORAGE_KEYS_API_BASE)
    if (override && /^https?:\/\//.test(String(override))) {
      return String(override).replace(/\/+$/, '')
    }
  } catch {
    /* 非小程序环境或 storage 不可用,忽略 */
  }
  const envBase = process.env.VITE_API_BASE as string
  if (envBase) return envBase
  try {
    // 开发者工具模拟器:platform === 'devtools';真机:android / ios
    const platform = Taro.getSystemInfoSync().platform
    if (platform && platform !== 'devtools') return LAN_API
  } catch {
    /* 非小程序环境,忽略 */
  }
  return 'http://127.0.0.1:8000'
}

export const API_BASE = resolveApiBase()

// storage 键
export const STORAGE_KEYS = {
  TOKEN: 'mb_token',
  USER: 'mb_user',
  SESSION_ID: 'mb_session_id',
}

// 订阅消息模板 ID(场景 -> 小程序后台申请的模板 ID)
// 留空则该场景不弹授权,待上线前在微信后台申请后填入
export const SUBSCRIBE_TEMPLATES: Record<string, string> = {
  consult_done: '', // 问诊完成 / 复诊提醒
  family_emergency: '', // 家庭成员紧急求助(含实时位置)
}

// 客服会话来源标识(便于后台区分入口)
export const CONTACT_SESSION_FROM = 'medical_bot_profile'

/**
 * 语音精灵「小医」。
 *
 * ENABLED 是**总闸**:置 false 后 withAssistant 会直接渲染原页面,浮球完全不挂载
 * (不注册录音回调、不请求 /api/assistant/command、不显示任何 UI),
 * 用于线上出问题时 30 秒内止血。
 */
export const ASSISTANT = {
  ENABLED: true,
  WAKE_WORD: '你好，晓医',
  /**
   * 语音口令唤醒("不点按钮也能叫醒")。
   * 打开时浮球空闲期间会周期性短录音听唤醒词;关闭后只能点精灵唤醒。
   * ⚠️ 这条链路使用云端分片 ASR,常驻会带来请求量;线上可按机型/电量策略关闭。
   */
  VOICE_WAKE_ENABLED: true,
  /** 「关闭精灵」后多久恢复自动出现(毫秒) */
  CLOSED_TTL_MS: 30 * 60 * 1000,
}

/**
 * 实时语音识别(边说边出字)策略。
 *
 * auto   —— 优先微信同声传译插件(首字 300~600ms),不可用时回退自建分片链路;
 * plugin —— 只用插件;
 * chunk  —— 只用自建分片链路(排查插件问题时临时切换)。
 *
 * ⚠️ 插件需在小程序后台「设置 → 第三方设置 → 插件管理」添加「微信同声传译」,
 *    并在 app.config.ts 的 plugins 里声明,否则 auto 会静默回退到 chunk。
 */
export const REALTIME_ASR = {
  // ⚠️ 2026-10-21:插件在后台尚未授权,暂时强制走自建分片链路。
  //    后台授权生效后:把这里改回 'auto',并取消 app.config.ts 里 plugins 段的注释。
  STRATEGY: 'chunk' as 'auto' | 'plugin' | 'chunk',
}

// 问诊阶段定义
export const STAGES = [
  { value: 1, label: '基本信息' },
  { value: 2, label: '主诉现病史' },
  { value: 3, label: '既往史' },
  { value: 4, label: '系统回顾' },
  { value: 5, label: '完成报告' },
] as const

export function getStageLabel(stage: number): string {
  return STAGES.find((s) => s.value === stage)?.label || '问诊中'
}
