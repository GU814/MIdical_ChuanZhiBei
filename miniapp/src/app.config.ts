/**
 * 开发期隐私校验开关。
 *
 * true  = 关掉微信的隐私协议校验(仅对「开发版 / 体验版」生效)
 * false = 正常校验(线上必须为 false,即 __usePrivacyCheck__: true)
 *
 * 改回线上状态只需把这一行改成 false,无需再动其它代码。
 */
const DEV_SKIP_PRIVACY_CHECK = true;

export default defineAppConfig({
  pages: [
    'pages/index/index',
    'pages/consult/index',
    // 电话式语音问诊(讯飞 TTS 播报 + 半双工打断)
    'pages/voiceConsult/index',
    'pages/records/index',
    'pages/profile/index',
    'pages/login/index',
    'pages/recordDetail/index',
    'pages/privacy/index',
    'pages/location/index',
    'pages/share/index',
    'pages/family/index',
    'pages/familyEmergency/index',
    'pages/demo/index',
    // 用药管理:列表(今日待办+方案)/ 编辑 / 详情
    'pages/medication/index',
    'pages/medicationEdit/index',
    'pages/medicationDetail/index',
  ],
  // 按需注入(用时注入的前提):基础库 2.11.1+ 支持,未达版本自动忽略、无副作用。
  // 仅注入当前访问页面所需的代码与依赖组件,降低启动注入耗时与运行时内存。
  // 注意:本工程为 Taro React,自定义组件均被内联进各页 JS,无独立 usingComponents,
  // 故无需(也无法)配置 componentPlaceholder;本字段即为本工程支持该能力的方式。
  lazyCodeLoading: 'requiredComponents',

  // ============ 实时语音识别(可选加速) ============
  // 启用「微信同声传译」插件后,边说边出字的首字延迟可从 ~1s 降到 300~600ms。
  // 启用步骤:
  //   1) 小程序后台 → 设置 → 第三方设置 → 插件管理 → 添加「微信同声传译」(已添加);
  //   2) 确认下面 version 与后台「插件管理」页显示的版本一致(官方当前多为 0.3.5,
  //      若后台显示更高版本,把这里改成对应版本,否则会报版本不匹配);
  //   3) 保持 config/index.ts 的 REALTIME_ASR.STRATEGY = 'auto'(未启用时自动回退自建链路)。
  // ⚠️ 仅真机(Android/iOS)可用,开发者工具与 PC 端不支持(会自动回退自建链路)。
  //
  // 🔴 2026-10-21 现状:后台尚未完成授权(微信报「插件 wx069ba97219f66d99 未授权使用」),
  //    开发者工具只是打红字,但**真机上一份未授权的插件声明可能导致小程序直接启动失败**。
  //    因此先保持注释状态;后台授权生效后,取消下面这段注释 + 把 STRATEGY 改回 'auto' 即可。
  // plugins: {
  //   WechatSI: {
  //     version: '0.3.5',
  //     provider: 'wx069ba97219f66d99',
  //   },
  // },

  // ============ 隐私合规(微信强制) ============
  // 自 2023-09-15 起,调用任何"隐私接口"(麦克风/相册/位置/剪切板等)前,必须已取得用户同意。
  //
  // 🔴 关于 __usePrivacyCheck__(2026-10 定论,依据微信服务市场官方回复):
  //    · 小程序后台「设置 → 服务内容声明 → 用户隐私保护指引」改的是**现网版本**;
  //    · 小程序**从未发布上线**时并不存在"现网版本",勾选 + 审核通过**都不会生效**,
  //      页面甚至不会回显你填过的内容 —— 所有隐私接口(录音 / chooseMedia / 定位)
  //      一律报 errno 112 "api scope is not declared in the privacy agreement";
  //    · 此阶段官方给出的开发期解法:把 __usePrivacyCheck__ 置为 false,
  //      **开发版与体验版不再校验隐私协议**,隐私接口可正常调用。
  // 所以这里做成一个开关:开发期 false 先把三个功能打通,发布前必须改回 true。
  // ⚠️ 严禁带 false 提审/上线:线上仍受平台隐私校验约束,且属于规避行为。
  __usePrivacyCheck__: !DEV_SKIP_PRIVACY_CHECK,

  // ⚠️ 仅靠这里的配置**不够**:微信要求"用到的隐私接口"必须在小程序管理后台
  //    「设置 → 服务内容声明 → 用户隐私保护指引」中逐项声明,否则调用会直接失败:
  //      errno 112  "A:fail api scope is not declared in the privacy agreement"
  //      (未声明;补充声明后约 5 分钟生效)
  //    另一变体  "A:fail appid privacy api banned"
  //      (提审时勾了"未采集隐私",接口权限被平台回收,只能重新提审/申诉)
  // 本项目实际用到 / 必须声明的隐私项(官方对照表):
  //    RecorderManager.start   → 「访问你的麦克风」            (语音输入)
  //    wx.chooseMedia          → 「收集你选中的照片或视频信息」 (图片输入;相机走系统权限 scope.camera)
  //    wx.getLocation          → 「收集你的位置信息」          (紧急求助/就近医院)
  //    wx.chooseLocation       → 「收集你选择的位置信息」      (保存常用地点)
  //    wx.setClipboardData     → 「读取你的剪切板」            (复制家庭邀请口令)
  // 未用到的无需声明;wx.requestSubscribeMessage 不在隐私清单内,也无需声明。
  // 前端已按错误码分类给出可操作提示,见 services/privacy.ts。

  // ============ 地理位置权限(隐私接口,须申报 + 声明) ============
  // 微信地理位置接口分两类,且在 requiredPrivateInfos 中【互斥】,不能同时声明:
  //   · 模糊位置 getFuzzyLocation / scope.userFuzzyLocation:返回±500m 模糊坐标,门槛低、隐私风险小,医疗场景推荐优先。
  //   · 精确位置 getLocation / scope.userLocation:返回精确实时坐标,类目资质审核更严。
  // 本工程因"紧急求助"需向 120 调度推送精确实时坐标,故【保留精确位置】;
  // 若后续"保存常用地点"无需精确,可改为只声明 getFuzzyLocation 以降低审核难度。
  // 以下为代码中实际调用的地理位置接口(已剔除未使用的 onLocationChange)。
  requiredPrivateInfos: ['getLocation', 'chooseLocation'],
  // 每个用到的 scope 都必须在此声明用途文案(展示给用户 + 隐私保护指引一致)
  // ⚠️ desc 有硬性长度限制:**≤30 个字符**(中文/字母/数字/空格/标点各算 1)。
  //    超限时真机调试会直接抛 80058「desc(...) exceeds 30, word count: N」,
  //    定位接口根本不会被调用。改动后请先数字符再构建。
  permission: {
    'scope.userLocation': {
      // 22 字符,留 8 字符余量
      desc: '用于紧急求助时向120推送位置及保存常用地点',
    },
  },
  window: {
    backgroundTextStyle: 'dark',
    navigationBarBackgroundColor: '#fbf9f5',
    navigationBarTitleText: '医学问诊智能体',
    navigationBarTextStyle: 'black',
    backgroundColor: '#f7f4ef',
  },
  tabBar: {
    // 与 styles/theme.scss 保持同源：未选中走三级文字色，选中走主色。
    // 原生 tabBar 是独立的一层，无法继承 CSS 变量，所以这里的色值必须手动同步。
    color: '#8a8279',
    selectedColor: '#2a5d7c',
    backgroundColor: '#fbf9f5',
    borderStyle: 'white',
    list: [
      {
        pagePath: 'pages/index/index',
        text: '首页',
        iconPath: 'assets/tabbar/home.png',
        selectedIconPath: 'assets/tabbar/home-selected.png',
      },
      {
        pagePath: 'pages/consult/index',
        text: '咨询',
        iconPath: 'assets/tabbar/consult.png',
        selectedIconPath: 'assets/tabbar/consult-selected.png',
      },
      {
        pagePath: 'pages/records/index',
        text: '记录',
        iconPath: 'assets/tabbar/records.png',
        selectedIconPath: 'assets/tabbar/records-selected.png',
      },
      {
        pagePath: 'pages/profile/index',
        text: '我的',
        iconPath: 'assets/tabbar/profile.png',
        selectedIconPath: 'assets/tabbar/profile-selected.png',
      },
    ],
  },
})
