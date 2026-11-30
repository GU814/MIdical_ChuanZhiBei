import Taro from '@tarojs/taro';
import { request, fetchAndStoreToken } from './api';
import { STORAGE_KEYS, API_BASE } from '@/config';
import type { WxLoginResult, UserProfile } from '@/types';

/**
 * 微信授权登录:
 * wx.login 取 code -> POST /auth/wx-login 换 token -> 存 storage
 */
export async function wxLogin(): Promise<WxLoginResult> {
  // 登录合并到 api.ts 的全局 singleflight:冷启动自动登录、页面主动登录、
  // 401 静默重登共用同一个飞行中的 Promise,避免重复换取 code / token。
  return fetchAndStoreToken<WxLoginResult>()
}

export async function getProfile(): Promise<UserProfile> {
  const profile = await request<UserProfile>({ url: '/auth/me' })
  Taro.setStorageSync(STORAGE_KEYS.USER, profile)
  return profile
}

export async function updateProfile(data: Partial<UserProfile>): Promise<void> {
  await request({
    url: '/auth/profile',
    method: 'PUT',
    data: data as Record<string, unknown>,
  })
}

export function logout(): void {
  Taro.removeStorageSync(STORAGE_KEYS.TOKEN)
  Taro.removeStorageSync(STORAGE_KEYS.USER)
  Taro.removeStorageSync(STORAGE_KEYS.SESSION_ID)
  Taro.reLaunch({ url: '/pages/login/index' })
}

export function isLoggedIn(): boolean {
  return !!Taro.getStorageSync(STORAGE_KEYS.TOKEN)
}

type EnsureLoginResult = { loggedIn: boolean; error?: string };

/** 同一时刻只允许一个 ensureLogin 在跑(与 api.ts 的登录 flight 叠加双保险) */
let ensureLoginFlight: Promise<EnsureLoginResult> | null = null;

/**
 * 自动登录(静默,无弹窗):
 * - 已有持久化 token 即视为已登录(登录态由 storage 保存,过期由 request 的 401 静默重登续期)。
 * - 无 token 时静默执行 wx.login 换 token。wx.login 本身【不需要用户点授权】,因此可"进入即登录、免除账号密码"。
 * 返回是否登录成功,供首页/冷启动判断;失败多为后端未启动或网络问题。
 */
export function ensureLogin(): Promise<EnsureLoginResult> {
  const token = Taro.getStorageSync(STORAGE_KEYS.TOKEN)
  if (token) return Promise.resolve({ loggedIn: true })

  if (ensureLoginFlight) return ensureLoginFlight

  const flight = (async (): Promise<EnsureLoginResult> => {
    try {
      await wxLogin()
      return { loggedIn: true }
    } catch (err) {
      return {
        loggedIn: false,
        error: err instanceof Error ? err.message : '登录失败,请检查网络或后端服务',
      }
    }
  })()

  ensureLoginFlight = flight
  const clear = () => {
    if (ensureLoginFlight === flight) ensureLoginFlight = null
  }
  flight.then(clear, clear)

  return flight
}

/**
 * 上传头像到后端并拿到永久 URL。
 * chooseAvatar 回调拿到的是【临时文件】,必须上传到服务器保存,否则小程序关闭即失效。
 * 后端端点:POST /auth/avatar(鉴权),返回 { avatar_url }。
 */
export async function uploadAvatar(filePath: string): Promise<string> {
  const token = Taro.getStorageSync(STORAGE_KEYS.TOKEN)
  const res = await Taro.uploadFile({
    url: `${API_BASE}/auth/avatar`,
    filePath,
    name: 'file',
    header: token ? { Authorization: `Bearer ${token}` } : {},
  })
  const data = JSON.parse(res.data) as { avatar_url?: string; detail?: string }
  if (!data.avatar_url) {
    throw new Error(data.detail || '头像上传失败')
  }
  return data.avatar_url
}
