import React, { useState, useEffect, useRef } from 'react';
import { View, Text, Button, Input, Image } from '@tarojs/components';
import Taro from '@tarojs/taro';
import { wxLogin, getProfile, updateProfile, uploadAvatar } from '@/services/auth';
import styles from './index.module.scss';

const GENDER_OPTIONS = ['男', '女'];

/**
 * 登录页 - 微信一键/自动登录 + 资料补全(含头像昵称填写)
 *
 * 流程:
 *  1) 进入即静默 wx.login -> /auth/wx-login 换 token(无需账号密码、无需用户点授权)
 *  2) 拉取资料:已录过性别/年龄则直接进首页,否则引导补全
 *  3) 补全阶段通过【头像昵称填写组件】绑定微信头像与昵称(微信不提供"登录自动拿昵称头像"的接口)
 *  4) 任何一步用户选择"稍后再填",均作为降级入口,不阻断进入小程序
 *
 * 合规说明:
 *  - openid 由 wx.login 静默获取并在后端绑定;昵称/头像必须由用户主动通过填写组件授权,不能自动读取。
 *  - 用户拒绝补全资料不视为"拒绝授权登录",仅以默认资料/游客态进入,后续可在个人中心补齐。
 */
function LoginPage() {
  const [loading, setLoading] = useState(false)
  const [needProfile, setNeedProfile] = useState(false)
  const [gender, setGender] = useState('')
  const [age, setAge] = useState('')
  const [saving, setSaving] = useState(false)

  // 头像 / 昵称(填写组件)
  const [avatarUrl, setAvatarUrl] = useState('')
  const [nickname, setNickname] = useState('')
  const [uploading, setUploading] = useState(false)

  // 防止 React 严格模式下重复触发自动登录
  const startedRef = useRef(false)

  // 进入登录页即自动发起微信登录(一键/免密)
  useEffect(() => {
    if (startedRef.current) return
    startedRef.current = true
    handleLogin()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const goHome = () => {
    Taro.switchTab({ url: '/pages/index/index' })
  }

  const handleLogin = async () => {
    if (loading) return
    setLoading(true)
    try {
      await wxLogin()
      console.info('[Login] 登录成功')
      // 拉取用户资料:已录过性别/年龄则直接进首页,否则先引导补全
      const profile = await getProfile()
      if (profile?.gender || profile?.age) {
        goHome()
      } else {
        // 预填已存在的头像/昵称,便于用户确认
        if (profile?.avatar_url) setAvatarUrl(profile.avatar_url)
        if (profile?.nickname) setNickname(profile.nickname)
        setNeedProfile(true)
      }
    } catch (err) {
      console.error('[Login] 登录失败', err)
      Taro.showToast({
        title: err instanceof Error ? err.message : '登录失败,请重试',
        icon: 'none',
      })
    } finally {
      setLoading(false)
    }
  }

  // 头像:微信"头像昵称填写组件"——用户主动选择,回调拿到临时路径后上传服务器保存
  const onChooseAvatar = async (e: { detail: { avatarUrl: string } }) => {
    const temp = e.detail.avatarUrl
    if (!temp) return
    setAvatarUrl(temp) // 立即本地预览
    setUploading(true)
    try {
      const url = await uploadAvatar(temp)
      setAvatarUrl(url)
      await updateProfile({ avatar_url: url })
    } catch (err) {
      Taro.showToast({
        title: err instanceof Error ? err.message : '头像上传失败',
        icon: 'none',
      })
    } finally {
      setUploading(false)
    }
  }

  const handleSaveProfile = async () => {
    if (saving) return
    // 年龄基本校验:1-150
    const ageNum = Number(age)
    if (age && (!Number.isFinite(ageNum) || ageNum <= 0 || ageNum > 150)) {
      Taro.showToast({ title: '请输入 1-150 之间的年龄', icon: 'none' })
      return
    }
    setSaving(true)
    try {
      await updateProfile({
        ...(nickname.trim() ? { nickname: nickname.trim() } : {}),
        ...(gender ? { gender } : {}),
        ...(age ? { age: ageNum } : {}),
      })
      await getProfile()
      Taro.showToast({ title: '资料已保存', icon: 'success' })
      goHome()
    } catch (err) {
      console.error('[Login] 保存资料失败', err)
      Taro.showToast({
        title: err instanceof Error ? err.message : '保存失败,请重试',
        icon: 'none',
      })
    } finally {
      setSaving(false)
    }
  }

  return (
    <View className={styles.container}>
      <View className={styles.logo}>
        <Text className={styles.logoText}>医</Text>
      </View>
      <Text className={styles.title}>医学问诊智能体</Text>
      <Text className={styles.subtitle}>
        已自动微信登录 · 隐私加密 · 历史档案{'\n'}为您提供专业医学咨询参考
      </Text>

      {needProfile ? (
        <View className={styles.profileForm}>
          <Text className={styles.formTitle}>完善个人资料</Text>
          <Text className={styles.formHint}>问诊时将自动带入,无需反复填写(均可稍后补齐)</Text>

          {/* 头像:头像昵称填写组件 */}
          <View className={styles.avatarRow}>
            {avatarUrl ? (
              <Image className={styles.avatarImg} src={avatarUrl} mode='aspectFill' />
            ) : (
              <View className={styles.avatarPlaceholder}>
                <Text className={styles.avatarPlaceholderText}>头像</Text>
              </View>
            )}
            <Button
              className={styles.avatarBtn}
              openType='chooseAvatar'
              onChooseAvatar={onChooseAvatar}
              loading={uploading}
            >
              {uploading ? '上传中…' : '选择微信头像'}
            </Button>
          </View>

          {/* 昵称:type=nickname 调用微信昵称填写能力(键盘上方出现"使用微信昵称") */}
          <View className={styles.fieldRow}>
            <Text className={styles.fieldLabel}>昵称</Text>
            <Input
              className={styles.nickInput}
              type='nickname'
              value={nickname}
              placeholder='点击使用微信昵称或自行输入'
              placeholderClass={styles.inputPlaceholder}
              maxlength={20}
              onInput={(e) => setNickname(e.detail.value)}
            />
          </View>

          <View className={styles.fieldRow}>
            <Text className={styles.fieldLabel}>性别</Text>
            <View className={styles.genderRow}>
              {GENDER_OPTIONS.map((item) => (
                <Text
                  key={item}
                  className={`${styles.genderTag} ${gender === item ? styles.genderTagActive : ''}`}
                  onClick={() => setGender(gender === item ? '' : item)}
                >
                  {item}
                </Text>
              ))}
            </View>
          </View>

          <View className={styles.fieldRow}>
            <Text className={styles.fieldLabel}>年龄</Text>
            <Input
              className={styles.ageInput}
              type='number'
              value={age}
              placeholder='请输入年龄'
              placeholderClass={styles.inputPlaceholder}
              maxlength={3}
              onInput={(e) => setAge(e.detail.value)}
            />
          </View>

          <Button
            className={styles.saveBtn}
            loading={saving}
            disabled={saving || (!nickname.trim() && !gender && !age)}
            onClick={handleSaveProfile}
          >
            {saving ? '保存中…' : '保存并进入'}
          </Button>
          <Text className={styles.skipText} onClick={goHome}>稍后再填</Text>
        </View>
      ) : (
        <Button
          className={styles.loginBtn}
          loading={loading}
          disabled={loading}
          onClick={handleLogin}
        >
          {loading ? '登录中…' : '微信一键登录'}
        </Button>
      )}

      <View className={styles.features}>
        <Text className={styles.featureItem}>🔒 数据加密</Text>
        <Text className={styles.featureItem}>📋 问诊档案</Text>
        <Text className={styles.featureItem}>📄 报告导出</Text>
      </View>
    </View>
  )
}

export default LoginPage
