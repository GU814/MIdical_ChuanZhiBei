import Taro from '@tarojs/taro';
import { API_BASE, STORAGE_KEYS } from '@/config';

export interface RequestOptions<T = unknown> {
  url: string;
  method?: 'GET' | 'POST' | 'PUT' | 'DELETE';
  data?: Record<string, unknown> | unknown;
  auth?: boolean; // 是否注入 Bearer token,默认 true
  header?: Record<string, string>;
  /**
   * 预期内的错误状态码(如新用户查「最近未完成会话」必然 404)。
   * 命中时不打印 console.error 噪音,但仍以异常抛出,由调用方静默处理。
   */
  quietStatuses?: number[];
  /**
   * 内部使用:为 true 时,401 不触发静默重登 / 清登录态,仅抛出。
   * 用于静默重登自身的换 token 请求,避免递归与误清登录态。
   */
  noAuthGuard?: boolean;
}

/**
 * 预期内错误:用于区分「业务上正常的空结果」与「真故障」。
 * 只在日志层面静默,调用方的 try/catch 行为与普通 Error 完全一致。
 */
export class ExpectedError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'ExpectedError';
  }
}

/**
 * 全局唯一的"wx.login 换 token"飞行中的 Promise。
 *
 * 冷启动时 app.tsx 的自动登录、首页初始化、以及并发请求撞到的 401 会同时触发登录。
 * 不做合并的话,同一时刻会发出 3~4 次 wx.login + POST /auth/wx-login:
 * 后发的 code 会让先前的 code 作废、token 互相覆盖,日志里还会刷屏。
 * 这里把"取 code -> 换 token -> 写 storage"整体做成 singleflight,
 * 同一时刻无论多少调用方,底层只发一次登录请求。
 */
let loginFlight: Promise<{ token: string }> | null = null;

/**
 * 执行一次完整的微信登录并持久化 token(全局 singleflight)。
 * 返回后端原始响应(调用方可用泛型拿到完整字段,见 WxLoginResult)。
 * 失败时抛异常;内部换 token 请求走 noAuthGuard,不会递归触发 401 守卫。
 */
export function fetchAndStoreToken<T extends { token: string } = { token: string }>(): Promise<T> {
  if (loginFlight) return loginFlight as Promise<T>

  const flight = (async () => {
    console.info('[Auth] 开始微信登录')
    const { code } = await Taro.login()
    if (!code) throw new Error('微信登录失败:未获取到 code')
    console.info('[Auth] 获取 code 成功,请求后端换 token')
    const result = await request<{ token: string }>({
      url: '/auth/wx-login',
      method: 'POST',
      data: { code },
      auth: false,
      noAuthGuard: true,
    })
    if (!result?.token) throw new Error('微信登录失败:后端未返回 token')
    Taro.setStorageSync(STORAGE_KEYS.TOKEN, result.token)
    return result
  })()

  loginFlight = flight
  // settle 后释放;只清自己这一次,避免误清新发起的 flight。
  // then 的两个分支都传 handler,避免失败时产生未处理的 rejection。
  const clear = () => {
    if (loginFlight === flight) loginFlight = null
  }
  flight.then(clear, clear)

  return flight as Promise<T>
}

/**
 * 静默重登:复用全局 singleflight 登录。
 * 成功返回 true;失败(无 code / 换 token 异常)返回 false,不弹 UI、不跳页,
 * 由调用方按原逻辑处理。
 *
 * 导出给 uploadFile(multimodal.ts)复用:Taro.uploadFile 走独立通道,
 * 不经过 request 的 401 守卫 —— 若不在这里复用,登录态一过期就会出现
 * "文本聊天能自愈、语音/图片直接报错"的诡异现象。
 */
export async function trySilentRelogin(): Promise<boolean> {
  try {
    await fetchAndStoreToken()
    return true
  } catch {
    return false
  }
}

/**
 * 统一请求封装:
 * - 自动注入 Authorization: Bearer <token>
 * - 401 时先尝试静默重登换新 token 并重试;仅当重登也失败才清除 token 并跳转登录页
 * - 统一错误处理
 */
export async function request<T = unknown>(
  opts: RequestOptions<T>,
  _attempt = 0,
): Promise<T> {
  const { url, method = 'GET', data, auth = true, header = {}, quietStatuses = [], noAuthGuard = false } = opts
  const fullUrl = url.startsWith('http') ? url : `${API_BASE}${url}`

  const finalHeader: Record<string, string> = {
    'Content-Type': 'application/json',
    ...header,
  }

  if (auth) {
    // 冷启动时页面可能比 app.tsx 的自动登录先发请求,此时 storage 还没有 token,
    // 直接发出去必然 401 -> 静默重登 -> 重试。先等同一份登录 flight 完成,
    // 既能消掉启动瞬间的 401,又与自动登录共用同一次 wx.login。
    // noAuthGuard 的内部请求(换 token 自身)必须跳过,否则会递归等待自己。
    if (!noAuthGuard && !Taro.getStorageSync(STORAGE_KEYS.TOKEN)) {
      try {
        await fetchAndStoreToken()
      } catch {
        // 登录失败仍照常发请求,让下面的 401 分支走原有的清登录态/跳登录页逻辑
      }
    }
    const token = Taro.getStorageSync(STORAGE_KEYS.TOKEN)
    if (token) {
      finalHeader.Authorization = `Bearer ${token}`
    }
  }

  console.info(`[API] ${method} ${fullUrl}`)
  try {
    const res = await Taro.request({
      url: fullUrl,
      method,
      data: data as Record<string, unknown>,
      header: finalHeader,
      timeout: 60000,
    })

    if (res.statusCode === 401) {
      // 方案一:需鉴权的请求且尚未重试过时,先静默重登一次换新 token,再重试原请求,
      // 避免 token 过期即被强制登出、丢失登录记录。
      if (!noAuthGuard && auth !== false && _attempt === 0) {
        const refreshed = await trySilentRelogin()
        if (refreshed) {
          return request<T>({ ...opts, noAuthGuard: false }, _attempt + 1)
        }
      }
      // 静默重登失败 / 已重试过 / 内部请求:保持原行为,清登录态并跳登录页
      console.warn('[API] 401 未授权,清除登录态')
      Taro.removeStorageSync(STORAGE_KEYS.TOKEN)
      Taro.removeStorageSync(STORAGE_KEYS.USER)
      Taro.removeStorageSync(STORAGE_KEYS.SESSION_ID)
      Taro.reLaunch({ url: '/pages/login/index' })
      throw new Error('登录已过期,请重新登录')
    }

    if (res.statusCode >= 400) {
      const detail =
        (res.data as { detail?: string })?.detail || `请求失败(${res.statusCode})`
      // 预期内错误(如「无未完成会话」404):仍抛出供调用方分支处理,但不刷红色日志
      if (quietStatuses.includes(res.statusCode)) {
        throw new ExpectedError(detail)
      }
      console.error(`[API] ${method} ${fullUrl} 失败: ${res.statusCode}`, res.data)
      throw new Error(detail)
    }

    return res.data as T
  } catch (err) {
    if (err instanceof ExpectedError) throw err
    console.error(`[API] ${method} ${fullUrl} 异常:`, err)
    // Taro.request 失败时抛出的是带 errMsg 的对象(不是 Error),转成可读错误便于定位
    if (err instanceof Error) throw err
    const errMsg = (err as { errMsg?: string })?.errMsg || ''
    if (errMsg.includes('url not in domain list') || errMsg.includes('domain')) {
      throw new Error(
        '请求被拦截:请关闭开发者工具「详情-本地设置」中的域名校验(urlCheck),或改用已配置的 HTTPS 合法域名'
      )
    }
    // 连接被拒绝/超时:绝大多数情况是后端没启动或网络不通
    if (
      errMsg.includes('ERR_CONNECTION_REFUSED') ||
      errMsg.includes('CONNECTION_REFUSED') ||
      errMsg === 'request:fail' ||
      errMsg.includes('request:fail')
    ) {
      throw new Error(
        `无法连接后端服务 ${API_BASE}:请确认后端已启动且真机与电脑在同一局域网`
      )
    }
    if (errMsg.includes('ERR_CONNECTION_TIMED_OUT') || errMsg.includes('CONNECTION_TIMED_OUT')) {
      throw new Error(
        `连接超时 ${API_BASE}:请检查网络连接,确认真机能访问该地址,或尝试重启后端服务`
      )
    }
    if (errMsg.includes('timeout')) {
      throw new Error('请求超时:后端可能正在加载模型,请稍后重试')
    }
    throw new Error(errMsg || '网络请求失败,请检查后端服务是否已启动')
  }
}

export default { request }
