import React, { useEffect, useState } from 'react';
import { View, Text, Button, Image } from '@tarojs/components';
import Taro, { useDidShow } from '@tarojs/taro';
import { isLoggedIn, getProfile, ensureLogin } from '@/services/auth';
import { getLatestSession } from '@/services/medical';
import { getToday } from '@/services/medication';
import DisclaimerBanner from '@/components/DisclaimerBanner';
import { STORAGE_KEYS } from '@/config';
import type { MedicationToday, UserProfile } from '@/types';
import styles from './index.module.scss';
import { withAssistant } from '@/components/AssistantOrb/withAssistant';
// 常用功能图标:线性矢量图标(源文件 src/assets/icons/*.svg,改形状改 SVG 即可)
import iconRecords from '@/assets/icons/home-records.png';
import iconProfile from '@/assets/icons/home-profile.png';
import iconFamily from '@/assets/icons/home-family.png';
import iconMedication from '@/assets/icons/home-medication.png';

interface GridItem {
  /** 图标图片地址(由 webpack 处理为包内路径或 base64) */
  image: string
  title: string
  desc: string
  bg: string
  action: () => void
}

function HomePage() {
  const [user, setUser] = useState<UserProfile | null>(null)
  const [hasUnfinished, setHasUnfinished] = useState(false)
  // 今日用药进度:无待办时为 null,不渲染提醒条(避免占位影响原有首页布局)
  const [todayMeds, setTodayMeds] = useState<MedicationToday | null>(null)

  const loadUser = async () => {
    // 进入首页即尝试静默自动登录(免除账号密码);成功后再拉取资料。
    if (!isLoggedIn()) {
      const res = await ensureLogin()
      if (!res.loggedIn) {
        Taro.reLaunch({ url: '/pages/login/index' })
        return
      }
    }
    try {
      const cached = Taro.getStorageSync(STORAGE_KEYS.USER)
      if (cached) setUser(cached)
      const profile = await getProfile()
      setUser(profile)
    } catch (err) {
      console.error('[Home] 获取用户信息失败', err)
    }
  }

  const checkUnfinished = async () => {
    try {
      const latest = await getLatestSession()
      setHasUnfinished(!latest.is_complete)
    } catch (err) {
      // 404 表示无未完成会话,正常情况
      setHasUnfinished(false)
    }
  }

  /**
   * 今日用药进度。
   * 失败时静默降级为「不显示」:首页的首要任务是问诊入口,
   * 用药模块异常不应在首页弹错误、更不能阻断其它内容加载。
   */
  const loadTodayMeds = async () => {
    if (!isLoggedIn()) return
    try {
      const data = await getToday()
      setTodayMeds(data.summary.total > 0 ? data : null)
    } catch (err) {
      console.warn('[Home] 今日用药加载失败(忽略)', err)
      setTodayMeds(null)
    }
  }

  useEffect(() => {
    loadUser()
  }, [])

  useDidShow(() => {
    // 每次回到首页都尝试加载(已登录才拉数据;未登录时由 loadUser 内部自动登录)
    loadUser()
    checkUnfinished()
    loadTodayMeds()
  })

  const goConsult = () => Taro.switchTab({ url: '/pages/consult/index' })
  // 电话式语音问诊:像打电话一样说话,系统逐轮追问并语音播报建议
  const goVoiceConsult = () => Taro.navigateTo({ url: '/pages/voiceConsult/index' })
  const goRecords = () => Taro.switchTab({ url: '/pages/records/index' })
  const goProfile = () => Taro.switchTab({ url: '/pages/profile/index' })
  const goFamily = () => Taro.navigateTo({ url: '/pages/family/index' })
  const goMedication = () => Taro.navigateTo({ url: '/pages/medication/index' })

  const gridItems: GridItem[] = [
    {
      image: iconRecords,
      title: '历史记录',
      desc: '查看就诊档案',
      // 四个入口的底色统一压到 8%~10% 透明度：并排时互为背景而不互相抢，
      // 各自由图标本身的颜色来区分。色值见 styles/theme.scss 的 accent 组。
      bg: 'rgba(78, 140, 138, 0.09)',
      action: goRecords,
    },
    {
      image: iconProfile,
      title: '个人中心',
      desc: '账户与资料',
      bg: 'rgba(42, 93, 124, 0.08)',
      action: goProfile,
    },
    {
      // 用药管理占用原「隐私设置」的位置(第 3 格)。隐私入口保留在「我的 → 隐私与数据安全」。
      image: iconMedication,
      title: '用药管理',
      desc: '服药计划、提醒与打卡记录',
      bg: 'rgba(123, 107, 168, 0.09)',
      action: goMedication,
    },
    {
      image: iconFamily,
      title: '家庭成员',
      desc: '多人管理与紧急守护',
      bg: 'rgba(95, 135, 104, 0.09)',
      action: goFamily,
    },
  ]

  const initial = user?.nickname?.[0] || '用'

  // 今日进度文案:已过点 > 待服 > 全部完成,只报最有行动价值的一条。
  // 三条并列会让人不知道该先处理哪一件;无待办时整条不渲染,这里返回空串。
  const medBarDesc = todayMeds
    ? `${todayMeds.summary.done}/${todayMeds.summary.total} 已完成 · ${
        todayMeds.summary.overdue > 0
          ? `${todayMeds.summary.overdue} 次已过点`
          : todayMeds.summary.pending > 0
          ? `${todayMeds.summary.pending} 次待服`
          : '今日已全部完成'
      }`
    : ''

  return (
    <View className={styles.container}>
      <View className={styles.header}>
        <View className={styles.avatar}>
          <Text className={styles.avatarText}>{initial}</Text>
        </View>
        <View className={styles.headerInfo}>
          <Text className={styles.greeting}>您好,</Text>
          <Text className={styles.userName}>{user?.nickname || '欢迎使用'}</Text>
        </View>
        <Text className={styles.brand}>医学问诊</Text>
      </View>

      <View className={styles.heroCard}>
        <Text className={styles.heroTitle}>开始智能问诊</Text>
        <Text className={styles.heroDesc}>
          {hasUnfinished ? '您有未完成的问诊,继续上次对话' : 'AI 医生将引导您完成 5 阶段问诊并生成报告'}
        </Text>
        <Button className={styles.heroBtn} onClick={goConsult}>
          {hasUnfinished ? '继续问诊 →' : '开始咨询 →'}
        </Button>
        {/* 电话式语音问诊:语音描述症状 -> 多轮追问 -> 语音播报建议;半双工可随时插话 */}
        <View className={styles.voiceEntry} onClick={goVoiceConsult}>
          <Text className={styles.voiceEntryText}>📞 电话式语音问诊 · 边说边记,随时插话 ›</Text>
        </View>
      </View>

      {/* 今日进度条:只在当天真有服药安排时出现。
          入口已由下方「常用功能」的第 5 张卡片常驻承担,这里不再兼任入口,
          只负责"今天还差几次"这一眼信息 —— 没有待办就整条不渲染,不占位。 */}
      {todayMeds && (
        <View className={styles.medBar} onClick={goMedication}>
          <View className={styles.medBarMain}>
            <Text className={styles.medBarTitle}>今日用药</Text>
            <Text className={styles.medBarDesc}>{medBarDesc}</Text>
          </View>
          <Text className={styles.medBarAction}>去打卡 ›</Text>
        </View>
      )}

      {/* 栏目头：标题 + 一条延伸到底的细线。只是排版容器，不承载任何交互 */}
      <View className={styles.sectionHead}>
        <Text className={styles.sectionTitle}>常用功能</Text>
        <View className={styles.sectionRule} />
      </View>
      <View className={styles.grid}>
        {gridItems.map((item) => (
          <View key={item.title} className={styles.gridItem}>
            <View className={styles.card} onClick={item.action}>
              <View className={styles.cardIcon} style={{ background: item.bg }}>
                <Image className={styles.cardIconImg} src={item.image} mode="aspectFit" />
              </View>
              <Text className={styles.cardTitle}>{item.title}</Text>
              <Text className={styles.cardDesc}>{item.desc}</Text>
            </View>
          </View>
        ))}
      </View>

      <View className={styles.phaseSection}>
        <Text className={styles.phaseTitle}>问诊阶段说明</Text>
        <View className={styles.phaseItem}>
          <View className={styles.phaseNum}>1</View>
          <View className={styles.phaseInfo}>
            <Text className={styles.phaseName}>基础底座</Text>
            <Text className={styles.phaseText}>用户认证 · 会话持久化 · 数据加密 · 输入安全</Text>
          </View>
        </View>
        <View className={styles.phaseItem}>
          <View className={styles.phaseNum}>2</View>
          <View className={styles.phaseInfo}>
            <Text className={styles.phaseName}>体验闭环</Text>
            <Text className={styles.phaseText}>历史记录 · 报告导出 · 多成员 · 加载优化</Text>
          </View>
        </View>
        <View className={styles.phaseItem}>
          <View className={styles.phaseNum}>3</View>
          <View className={styles.phaseInfo}>
            <Text className={styles.phaseName}>运营增值</Text>
            <Text className={styles.phaseText}>知识库后台 · 监控统计 · 反馈机制 · 无障碍</Text>
          </View>
        </View>
      </View>

      <DisclaimerBanner />
    </View>
  )
}

export default withAssistant(HomePage, 'pages/index/index')
