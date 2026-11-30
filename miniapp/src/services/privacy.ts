import Taro from '@tarojs/taro';

/**
 * 隐私接口(微信强制) —— 授权兜底与错误分类
 * ---------------------------------------------------------------------------
 * 背景:app.config.ts 开启了 `__usePrivacyCheck__: true`(2023-10-17 之后无论是否配置都强制启用)。
 * 调用"隐私接口"前必须满足两件事,缺一不可:
 *   ① 该接口对应的隐私类型已在「MP后台-设置-服务内容声明-用户隐私保护指引」中声明;
 *   ② 该用户已同意隐私协议(微信侧记录同步状态)。
 * 任何一条不满足都会失败,且错误码含义完全不同、处置方式也完全不同:
 *   · errno 112  api scope is not declared in the privacy agreement  -> 后台漏声明(补声明约 5 分钟生效)
 *   · (无码)    appid privacy api banned                             -> 接口权限被平台回收(提审勾了"未采集隐私")
 *   · errno 103/104 用户拒绝隐私授权                                  -> 引导用户重新同意
 * 本项目用到的隐私接口与所需声明项(官方对照表):
 *   RecorderManager.start    -> 访问你的麦克风
 *   wx.chooseMedia           -> 收集你选中的照片或视频信息
 *   wx.getLocation           -> 收集你的位置信息
 *   wx.chooseLocation        -> 收集你选择的位置信息
 *   wx.setClipboardData      -> 读取你的剪切板
 *   (wx.requestSubscribeMessage 不在隐私清单内,无需声明)
 */

export type PrivacyErrorKind = 'not_declared' | 'banned' | 'denied' | 'auth' | 'other';

export interface PrivacyIssue {
  kind: PrivacyErrorKind;
  /** 弹窗标题 */
  title: string;
  /** 可操作的说明文案(直接展示给用户/开发者) */
  message: string;
  /** 是否值得重试:未声明与权限被回收重试无意义 */
  retryable: boolean;
  /** 原始 errMsg,便于排查时对账 */
  raw: string;
}

export interface PrivacyAuthResult {
  ok: boolean;
  issue?: PrivacyIssue;
}

interface PrivacyApi {
  requirePrivacyAuthorize?: (opts: {
    success?: () => void;
    fail?: (err: { errMsg?: string; errno?: number }) => void;
  }) => void;
  getPrivacySetting?: (opts: {
    success?: (res: { needAuthorization?: boolean; privacyContractName?: string }) => void;
    fail?: (err: unknown) => void;
  }) => void;
  openPrivacyContract?: (opts: { success?: () => void; fail?: () => void }) => void;
}

function getWx(): PrivacyApi | null {
  const g = globalThis as unknown as { wx?: PrivacyApi };
  return g.wx && typeof g.wx === 'object' ? g.wx : null;
}

// ---------------------------------------------------------------------------
// 错误分类
// ---------------------------------------------------------------------------
const MSG_NOT_DECLARED = 'api scope is not declared in the privacy agreement';
const MSG_BANNED = 'privacy api banned';

/**
 * 最近一次隐私类错误的原始 errMsg。
 *
 * 为什么要留:112 的文案是固定结论("后台没声明"),但**真正的原因有多种**——
 * 声明未提交、审核中、只勾了位置没勾麦克风、小程序未发布导致指引不生效……
 * 光看结论会一直在后台瞎点。原始 errMsg + 基础库版本 + 协议名才是排障证据。
 */
let lastPrivacyRaw = '';

export function lastPrivacyError(): string {
  return lastPrivacyRaw;
}

/** 把任意 errMsg/errno 归一化成可操作的结论 */
export function classifyPrivacyError(err: unknown): PrivacyIssue {
  const obj = (err ?? {}) as { errMsg?: string; errno?: number };
  const raw = typeof err === 'string' ? err : obj.errMsg || '';
  const low = raw.toLowerCase();
  const errno = typeof obj.errno === 'number' ? obj.errno : undefined;

  if (low.includes(MSG_NOT_DECLARED) || errno === 112) {
    lastPrivacyRaw = raw || 'errno=112';
    return {
      kind: 'not_declared',
      title: '功能尚未开通(隐私声明缺失)',
      message:
        '该功能使用了微信隐私接口,但小程序后台的《用户隐私保护指引》里还没声明对应的信息类型(微信错误码 112)。\n' +
        '开发者请到:小程序管理后台 → 设置 → 服务内容声明 → 用户隐私保护指引,勾选对应项并填写用途,' +
        '再点「提交更新」;审核通过并发布后生效(官方称约 5 分钟,实测常需 30~60 分钟)。\n' +
        '⚠️ 勾选 ≠ 生效:未提交/审核中/小程序从未发布,都不会生效。\n' +
        '🔴 若小程序**从未发布上线**:后台这一页改的是「现网版本」的指引,没有现网版本 → ' +
        '勾选 + 审核通过都不会生效,页面也不会回显已填内容。此时要么先发布一个版本,' +
        '要么开发期把 app.json 的 __usePrivacyCheck__ 置为 false(开发版/体验版即不校验)。',
      retryable: false,
      raw: raw || 'errno=112',
    };
  }

  if (low.includes(MSG_BANNED)) {
    lastPrivacyRaw = raw;
    return {
      kind: 'banned',
      title: '接口权限已被平台回收',
      message:
        '微信已回收本小程序该隐私接口的调用权限(appid privacy api banned),通常是提审时勾选了"未采集隐私"或未声明隐私协议导致。\n' +
        '此问题无法通过代码绕过,需在提审时如实声明隐私后重新提交,或走平台申诉。',
      retryable: false,
      raw,
    };
  }

  // ⚠️ 这里不能用 `includes('deny')` 兜底:"getLocation:fail auth deny" 是**系统权限**被拒,
  // 处置是"去设置",而"隐私协议未同意"的处置是"查看并同意协议"——两者不能混。
  if (
    errno === 103 ||
    errno === 104 ||
    low.includes('not authorized') ||
    low.includes('privacy')
  ) {
    lastPrivacyRaw = raw;
    return {
      kind: 'denied',
      title: '需要先同意隐私协议',
      message: '你尚未同意小程序的隐私协议,或此前拒绝过。同意后即可正常使用该功能。',
      retryable: true,
      raw,
    };
  }

  if (low.includes('auth') || low.includes('authorize') || low.includes('permission')) {
    lastPrivacyRaw = raw;
    return {
      kind: 'auth',
      title: '权限被拒绝',
      message: '系统权限未授权,请在「设置」中允许后重试。',
      retryable: true,
      raw,
    };
  }

  return { kind: 'other', title: '操作失败', message: raw || '请稍后重试', retryable: true, raw };
}

/** 是否属于"重试也没用"的隐私阻塞(未声明 / 权限被回收) */
export function isPrivacyBlocking(issue: PrivacyIssue | undefined): boolean {
  return issue?.kind === 'not_declared' || issue?.kind === 'banned';
}

// ---------------------------------------------------------------------------
// 协议入口
// ---------------------------------------------------------------------------
/** 打开《用户隐私保护指引》(微信原生页面) */
export function openPrivacyContract(): void {
  const wxApi = getWx();
  if (typeof wxApi?.openPrivacyContract !== 'function') {
    Taro.showToast({ title: '当前环境不支持查看隐私协议', icon: 'none' });
    return;
  }
  try {
    wxApi.openPrivacyContract({ fail: () => Taro.showToast({ title: '打开隐私协议失败', icon: 'none' }) });
  } catch {
    /* 忽略 */
  }
}

/** 查询微信侧记录的隐私同意状态与协议名称 */
export async function getPrivacyState(): Promise<{ needAuthorization: boolean; contractName: string }> {
  const wxApi = getWx();
  if (typeof wxApi?.getPrivacySetting !== 'function') {
    return { needAuthorization: false, contractName: '' };
  }
  return new Promise((resolve) => {
    try {
      wxApi.getPrivacySetting!({
        success: (res) =>
          resolve({
            needAuthorization: !!res?.needAuthorization,
            contractName: res?.privacyContractName || '',
          }),
        fail: () => resolve({ needAuthorization: false, contractName: '' }),
      });
    } catch {
      resolve({ needAuthorization: false, contractName: '' });
    }
  });
}

// ---------------------------------------------------------------------------
// 授权前置
// ---------------------------------------------------------------------------
let authorized = false;

/**
 * 确保隐私授权已完成(调用隐私接口前的前置检查)。
 *
 * 注意:本函数**不注册** wx.onNeedPrivacyAuthorization —— 一旦注册并自行响应,
 * 微信就不再弹官方的自动隐私弹窗,而我们自绘的弹层万一没渲染出来就会把功能彻底堵死。
 * 保留官方自动弹窗作为兜底:这里只负责"提前问一次",失败时给出可操作的分类原因。
 *
 * 必须在**用户点击的同步链路上**调用(不要在 onLoad 里静默调用)。
 */
export async function ensurePrivacyAuthorized(): Promise<PrivacyAuthResult> {
  if (authorized) return { ok: true };

  const wxApi = getWx();
  if (typeof wxApi?.requirePrivacyAuthorize !== 'function') {
    // 运行时不具备该能力(或基础库 < 2.32.3 不集成隐私功能):交给微信自动弹窗,不阻断
    return { ok: true };
  }

  return new Promise<PrivacyAuthResult>((resolve) => {
    let settled = false;
    const finish = (r: PrivacyAuthResult) => {
      if (settled) return;
      settled = true;
      resolve(r);
    };
    // 兜底超时:避免某些机型既不回调 success 也不回调 fail,导致按钮永久卡住
    setTimeout(
      () =>
        finish({
          ok: false,
          issue: {
            kind: 'other',
            title: '隐私授权未完成',
            message: '未检测到授权结果,请重试;若反复出现,请在开发者工具「清缓存 → 清除授权数据」后重试。',
            retryable: true,
            raw: 'requirePrivacyAuthorize timeout',
          },
        }),
      15000
    );

    try {
      wxApi.requirePrivacyAuthorize!({
        success: () => {
          authorized = true;
          finish({ ok: true });
        },
        fail: (err) => {
          const issue = classifyPrivacyError(err);
          // ⚠️ 112 在这里**不阻断**,只记录(同时把原始错误留给自检面板)。
          // 原因:预检只是一次"提前问",真正的拦截在接口调用处。
          // 当平台侧校验被关闭时(开发期 __usePrivacyCheck__:false,官方给的解法),
          // 这个预检仍可能返回 112 —— 若在此直接 return 失败,等于把功能挡死在自家门口。
          // 放行后由 chooseMedia / RecorderManager 自己报错,我们在调用处按 kind 给降级路径。
          if (issue.kind === 'not_declared' || issue.kind === 'banned') {
            console.warn('[privacy] 预检报', issue.kind, '→ 放行,交由接口本身判定', issue.raw);
            finish({ ok: true });
            return;
          }
          finish({ ok: false, issue });
        },
      });
    } catch (e) {
      finish({ ok: false, issue: classifyPrivacyError(e) });
    }
  });
}

/** 用户拒绝了授权(或需要重新同意)后,允许重新询问 */
export function resetPrivacyCache(): void {
  authorized = false;
}

// ---------------------------------------------------------------------------
// 隐私能力自检
// ---------------------------------------------------------------------------
export interface PrivacyDiagnosis {
  /** 基础库版本 */
  runtime: string;
  /** requirePrivacyAuthorize 是否存在(基础库 <2.32.3 没有) */
  apiAvailable: boolean;
  /** 微信侧是否认为"还需要用户同意" */
  needAuthorization: boolean;
  /**
   * 当前**生效**的隐私协议名称。
   * 这是判断"后台勾选是否生效"最硬的信号:为空 = 当前没有生效版本,
   * 此时不管后台怎么勾,隐私接口都会报 112。
   */
  contractName: string;
  /** 最近一次隐私类错误的原始 errMsg */
  lastError: string;
  verdict: 'ok' | 'no_contract' | 'not_declared' | 'unknown';
  /** 直接可以展示给人看的逐行结论 */
  lines: string[];
}

/**
 * 采集隐私链路的关键状态,用于在真机上确认"后台改动到底生效了没"。
 *
 * 为什么需要它:后台勾选后没有任何"立即生效"的反馈,开发者只能反复试功能。
 * 有了 privacyContractName 与 recent errMsg,就能区分三种完全不同的情况:
 *   协议名为空        -> 后台改动没生效(未提交/审核中/小程序从未发布)
 *   协议名非空 + 112  -> 生效了,但**缺这一类**(比如只勾了位置没勾麦克风)
 *   协议名非空 + 103  -> 生效了,是用户没同意
 */
export async function diagnosePrivacy(): Promise<PrivacyDiagnosis> {
  let runtime = '';
  try {
    runtime = Taro.getSystemInfoSync().SDKVersion || '';
  } catch {
    runtime = '';
  }
  const wxApi = getWx();
  const apiAvailable = typeof wxApi?.requirePrivacyAuthorize === 'function';
  const { needAuthorization, contractName } = await getPrivacyState();
  const lastError = lastPrivacyRaw;

  let verdict: PrivacyDiagnosis['verdict'] = 'ok';
  if (!apiAvailable) verdict = 'unknown';
  else if (!contractName) verdict = 'no_contract';
  else if (/112|not declared/i.test(lastError)) verdict = 'not_declared';

  const lines: string[] = [
    `基础库:${runtime || '未知'}${apiAvailable ? '' : '(过低,隐私接口未启用)'}`,
    `当前生效协议:${contractName || '（空）'}`,
    `用户是否仍需同意:${needAuthorization ? '是' : '否'}`,
    `最近一次隐私错误:${lastError || '（无）'}`,
  ];

  if (verdict === 'no_contract') {
    lines.push(
      '结论:后台**没有生效的隐私协议**。检查三个前置条件——',
      '① 指引是否点了「提交更新」;② 是否审核通过;③ 小程序是否已发布上线（未发布则开发版读取不到新指引）。',
    );
  } else if (verdict === 'not_declared') {
    lines.push(
      '结论:协议已生效,但缺少本次调用的信息类型。语音需要勾「麦克风」;',
      '图片需要勾「选中的照片或视频信息」;定位需要勾「位置信息」。请逐项核对后重新提交。',
    );
  } else if (verdict === 'unknown') {
    lines.push('结论:当前基础库过低(需 ≥2.32.3),隐私校验不生效,但真机可能仍受限,建议升级微信。');
  } else {
    lines.push('结论:隐私链路正常。若功能仍失败,请检查系统权限(设置 → 微信 → 麦克风/位置)。');
  }

  return { runtime, apiAvailable, needAuthorization, contractName, lastError, verdict, lines };
}

// ---------------------------------------------------------------------------
// 统一呈现
// ---------------------------------------------------------------------------
/**
 * 把隐私/权限问题以可操作的方式呈现给用户:
 *   - 未声明 / 权限被回收:弹窗告知真实原因(不再伪装成"录音失败,请重试")
 *   - 需要同意:提供"查看隐私协议"入口
 *   - 权限被拒:提供"去设置"入口
 * Returns: 用户是否点击了确认类按钮
 */
export async function reportPrivacyIssue(
  issue: PrivacyIssue,
  opts: { context?: string; showContract?: boolean } = {}
): Promise<void> {
  const ctx = opts.context ? `${opts.context}\n\n` : '';
  const confirmText =
    issue.kind === 'denied' || issue.kind === 'auth'
      ? opts.showContract
        ? '查看隐私协议'
        : '去设置'
      : '我知道了';

  const res = await Taro.showModal({
    title: issue.title,
    // 未声明/被回收这类"只能开发者处理"的问题,把原始 errMsg 一并展示:
    // 112 与 privacy api banned 的处置完全不同,只给固定文案会让人在后台瞎点。
    content:
      ctx +
      issue.message +
      (issue.raw && (issue.kind === 'not_declared' || issue.kind === 'banned')
        ? `\n\n原始错误:${issue.raw}`
        : ''),
    showCancel: false,
    confirmText,
    confirmColor: '#165dff',
  });

  if (!res.confirm) return;
  if (issue.kind === 'denied' && opts.showContract) {
    openPrivacyContract();
  } else if (issue.kind === 'auth' || issue.kind === 'denied') {
    try {
      await Taro.openSetting();
      resetPrivacyCache();
    } catch {
      /* 忽略:下次点击会再次提示 */
    }
  }
}
