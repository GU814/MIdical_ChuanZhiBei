import Taro from '@tarojs/taro';
// 自绘图标:源文件 src/assets/icons/media-*.svg,由 scripts/convert-ui-icons.mjs 栅格化为 PNG。
// 小程序 <image> 对 SVG 的支持在 Android 端不稳定,统一走 PNG(与 tabBar 图标一致)。
import micPng from '@/assets/icons/media-mic.png';
import imagePng from '@/assets/icons/media-image.png';

/**
 * 语音 / 图片输入图标配置中心
 * ---------------------------------------------------------------------------
 * 为什么要单独抽一个文件:
 *   面向老年人、儿童的使用者,图标必须"一眼看懂"。而不同团队/产品对"看图说话"
 *   的偏好完全不同(有人要相机、有人要图片、有人要用自家设计的图标),
 *   所以这里把"长什么样"和"干什么"彻底解耦 —— 换图标只改本文件,不碰任何页面逻辑。
 *
 * 换图标两种方式:
 *   ① 一行切换内置风格:改下面的 ACTIVE_ICON_SET(emoji / flat / brand / custom)
 *   ② 换成自己的图片:把 type 改成 'image'、value 填图片地址即可
 *      (支持 https 图片、小程序包内相对路径如 /assets/icons/mic.png、base64)
 *
 * 还支持**运行时覆盖**(不需要重新发版/编译):
 *   Taro.setStorageSync(ICON_OVERRIDE_KEY, { voice: { type: 'image', value: 'https://...' } })
 */

/** 图标可替换的槽位 */
export type IconKey = 'voice' | 'voiceActive' | 'image' | 'send' | 'stop';

/** 单个图标的定义 */
export interface IconDef {
  /** emoji = 直接用字符(零成本、跨端最稳);image = 用图片(自定义设计的图标) */
  type: 'emoji' | 'image';
  /** type=emoji 时是字符,type=image 时是图片地址 */
  value: string;
  /** 图标下方的文字标签。面向老人小孩,强烈建议保留 */
  label?: string;
  /** 按钮主色(图标/文字颜色),不填用主题色 */
  color?: string;
  /** 按钮底色(支持 linear-gradient) */
  bgColor?: string;
}

export type IconSetName = 'emoji' | 'flat' | 'brand' | 'custom';

/**
 * ▼▼▼ 换图标只改这一行 ▼▼▼
 * 'emoji' —— 纯 emoji,跨端最稳(默认)
 * 'flat'  —— 扁平化 emoji(视觉更简洁,同样无需图片资源)
 * 'brand' —— 项目自绘的线性矢量图标(麦克风 / 相册),与 tabBar 图标同一套线条语言
 * 'custom'—— 使用你自己设计的图片图标(需要填 ICON_SETS.custom 里的地址)
 */
export const ACTIVE_ICON_SET: IconSetName = 'brand';

/** 运行时覆盖用的 storage key */
export const ICON_OVERRIDE_KEY = 'mb_icon_override';

// 按钮底色。这里是内联样式字符串，拿不到 SCSS 变量，所以色值必须与
// styles/theme.scss 手动同步（改主题时这两个地方一起改）。
// 三个色块都压暗、降饱和：输入栏紧贴内容区，太亮的色块会把注意力从对话拉走。
const VOICE_BLUE = 'linear-gradient(160deg, #2a5d7c 0%, #1c4560 100%)';
const VOICE_RED = 'linear-gradient(160deg, #b1584f 0%, #a8473f 100%)';
const IMAGE_GREEN = 'linear-gradient(160deg, #4e8c8a 0%, #3d6f6d 100%)';

/** 扁平化 emoji 集(单独抽出来,供 brand 集复用"录音中/发送/停止"三个槽位) */
const FLAT_SET: Record<IconKey, IconDef> = {
  voice: { type: 'emoji', value: '🎙️', label: '按住说话', color: '#ffffff', bgColor: VOICE_BLUE },
  voiceActive: { type: 'emoji', value: '⏹', label: '点击结束', color: '#ffffff', bgColor: VOICE_RED },
  image: { type: 'emoji', value: '📷', label: '拍检查单', color: '#ffffff', bgColor: IMAGE_GREEN },
  send: { type: 'emoji', value: '➤', label: '发送', color: '#ffffff' },
  stop: { type: 'emoji', value: '⏹', label: '停止' },
};

/** 内置图标集 */
const ICON_SETS: Record<IconSetName, Record<IconKey, IconDef>> = {
  // 纯 emoji:最省事,任何环境都能显示
  emoji: {
    voice: { type: 'emoji', value: '🎤', label: '语音', color: '#ffffff', bgColor: VOICE_BLUE },
    voiceActive: { type: 'emoji', value: '🔴', label: '停止', color: '#ffffff', bgColor: VOICE_RED },
    image: { type: 'emoji', value: '🖼️', label: '图片', color: '#ffffff', bgColor: IMAGE_GREEN },
    send: { type: 'emoji', value: '📤', label: '发送', color: '#ffffff' },
    stop: { type: 'emoji', value: '⏹️', label: '停止' },
  },
  // 扁平化:语义更直白(麦克风=说话,相机=拍检查单),老人小孩更容易认
  flat: FLAT_SET,
  // 自绘线性图标:麦克风 / 相册,2 倍线条、圆头圆角,与首页功能图标同一套语言
  brand: {
    voice: { type: 'image', value: micPng, label: '按住说话', bgColor: VOICE_BLUE },
    voiceActive: FLAT_SET.voiceActive,
    image: { type: 'image', value: imagePng, label: '拍检查单', bgColor: IMAGE_GREEN },
    send: FLAT_SET.send,
    stop: FLAT_SET.stop,
  },
  // 自定义:把 value 换成你自己的图标地址即可(留空则自动回退到 flat)
  custom: {
    voice: { type: 'image', value: '', label: '按住说话', bgColor: VOICE_BLUE },
    voiceActive: { type: 'image', value: '', label: '点击结束', bgColor: VOICE_RED },
    image: { type: 'image', value: '', label: '拍检查单', bgColor: IMAGE_GREEN },
    send: { type: 'image', value: '', label: '发送' },
    stop: { type: 'image', value: '', label: '停止' },
  },
};

/**
 * 解析某个槽位最终使用的图标。
 * 优先级:运行时覆盖 > 当前图标集;custom 集未填地址时自动回退到 flat,保证永远不会出现空白按钮。
 */
export function resolveIcon(key: IconKey): IconDef {
  const fromSet = ICON_SETS[ACTIVE_ICON_SET]?.[key] ?? ICON_SETS.flat[key];
  let def: IconDef = { ...fromSet };

  // custom 集留空 -> 回退 flat,避免作者还没放图时按钮变空白
  if (def.type === 'image' && !def.value) {
    def = { ...ICON_SETS.flat[key], label: def.label || ICON_SETS.flat[key].label };
  }

  try {
    const override = Taro.getStorageSync(ICON_OVERRIDE_KEY) as Partial<Record<IconKey, Partial<IconDef>>> | '';
    const o = override && typeof override === 'object' ? override[key] : undefined;
    if (o && o.value) def = { ...def, ...o };
  } catch {
    /* storage 不可用时用默认图标,不影响主流程 */
  }
  return def;
}

/** 一次性取出全部图标(页面里调用一次,避免每帧读 storage) */
export function resolveAllIcons(): Record<IconKey, IconDef> {
  return {
    voice: resolveIcon('voice'),
    voiceActive: resolveIcon('voiceActive'),
    image: resolveIcon('image'),
    send: resolveIcon('send'),
    stop: resolveIcon('stop'),
  };
}

/**
 * 运行时换图标(无需重新编译)。示例:
 *   applyIconOverride({ voice: { type: 'image', value: 'https://xx/mic.png' } })
 *   applyIconOverride(null) // 清除覆盖,回到内置图标
 */
export function applyIconOverride(map: Partial<Record<IconKey, Partial<IconDef>>> | null): void {
  if (map === null) {
    Taro.removeStorageSync(ICON_OVERRIDE_KEY);
    return;
  }
  Taro.setStorageSync(ICON_OVERRIDE_KEY, map);
}
