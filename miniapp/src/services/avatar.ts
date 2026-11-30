import Taro from '@tarojs/taro'
import { API_BASE } from '@/config'

/**
 * 头像渲染地址解析。
 *
 * 背景:微信基础库 3.18+ 的 <image> 组件拒绝加载 http:// 明文图片,
 * 报「不再支持 HTTP 协议,请升级到 HTTPS」+「渲染层网络层错误 Failed to load image」。
 * 而本地联调/真机调试时后端返回的头像地址是 http://IP:8000/static/avatars/xxx.jpeg,
 * 因此头像一直显示不出来。
 *
 * 解法:用 Taro.request 的 arraybuffer 模式把图片拉下来转成 data URI
 * (data:image/jpeg;base64,...),data URI 不受 HTTPS 检查限制,真机/工具通用。
 *
 * 缓存策略:模块级 Map 按原始 URL 缓存,同一会话内切页不重复拉取。
 * 不做 storage 持久化——微信单 key 上限 1MB,头像 base64 很容易超限。
 */

/** 内存缓存:原始头像 URL -> data URI */
const cache = new Map<string, string>()
/** 并发去重:同一 URL 的拉取 Promise */
const flights = new Map<string, Promise<string>>()

/**
 * 微信 chooseAvatar 返回的本地临时路径(以及 data URI)可直接渲染,无需转换。
 * 注意 http://tmp/ 是微信临时目录,不能当后端地址重写。
 */
function isDirectlyRenderable(url: string): boolean {
  return (
    url.startsWith('data:') ||
    url.startsWith('https://') ||
    url.startsWith('wxfile://') ||
    url.startsWith('http://tmp/')
  )
}

/** 把后端完整 URL 按当前 API_BASE 重写,避免现场换 IP 后旧地址失效 */
function toCurrentBase(url: string): string {
  const path = url.replace(/^https?:\/\/[^/]+/, '')
  return `${API_BASE}${path}`
}

/** ArrayBuffer -> base64(优先用微信原生 API,降级自实现,避免基础库差异) */
function arrayBufferToBase64(buffer: ArrayBuffer): string {
  const native = (
    Taro as unknown as { arrayBufferToBase64?: (b: ArrayBuffer) => string }
  ).arrayBufferToBase64
  if (typeof native === 'function') return native.call(Taro, buffer)

  const bytes = new Uint8Array(buffer)
  const table = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/'
  let out = ''
  for (let i = 0; i < bytes.length; i += 3) {
    const a = bytes[i]
    const b = bytes[i + 1]
    const c = bytes[i + 2]
    out += table[a >> 2]
    out += table[((a & 3) << 4) | ((b ?? 0) >> 4)]
    out += b === undefined ? '=' : table[((b & 15) << 2) | ((c ?? 0) >> 6)]
    out += c === undefined ? '=' : table[c & 63]
  }
  return out
}

/** 从 URL 后缀推断 MIME,默认 jpeg */
function mimeFromUrl(url: string): string {
  const path = url.split('?')[0]
  const ext = path.slice(path.lastIndexOf('.') + 1).toLowerCase()
  if (ext === 'png') return 'image/png'
  if (ext === 'gif') return 'image/gif'
  if (ext === 'webp') return 'image/webp'
  return 'image/jpeg'
}

/**
 * 把头像地址转成 <Image> 可直接渲染的 src。
 * - https / 本地临时路径 / data URI:原样返回
 * - http:// 后端静态地址:拉取为 arraybuffer 转 data URI(带内存缓存与并发去重)
 * 转换失败时返回空串,页面退化成文字首字母头像,不影响其他功能。
 */
export async function resolveAvatarSrc(raw: string): Promise<string> {
  if (!raw) return ''
  if (isDirectlyRenderable(raw)) return raw

  const cached = cache.get(raw)
  if (cached) return cached

  const inflight = flights.get(raw)
  if (inflight) return inflight

  const flight = (async () => {
    try {
      const res = await Taro.request({
        url: toCurrentBase(raw),
        method: 'GET',
        responseType: 'arraybuffer',
      })
      const buf = res.data as ArrayBuffer
      if (!buf || buf.byteLength < 16) return ''
      const src = `data:${mimeFromUrl(raw)};base64,${arrayBufferToBase64(buf)}`
      cache.set(raw, src)
      return src
    } catch (err) {
      console.warn('[Avatar] 头像加载失败,降级为文字头像', err)
      return ''
    } finally {
      flights.delete(raw)
    }
  })()

  flights.set(raw, flight)
  return flight
}

/** 退出登录时清空缓存,避免残留上一个用户的头像 */
export function clearAvatarCache(): void {
  cache.clear()
  flights.clear()
}
