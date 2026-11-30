import React, { useEffect } from 'react';
import { useDidShow, useDidHide } from '@tarojs/taro';
import Taro from '@tarojs/taro';
import { STORAGE_KEYS } from '@/config';
import { ensureLogin } from '@/services/auth';
import PrivacyConsent from '@/components/PrivacyConsent';
// 全局样式
import './app.scss';

function App(props) {
  useEffect(() => {
    // 冷启动自动登录:用户进入小程序即静默 wx.login,无需点击、无需账号密码。
    // - 已有持久化 token:直接进首页(登录态由 storage 保存)。
    // - 无 token:静默换取 token;失败(多为后端未启动/网络问题)再降级到登录页手动重试。
    const autoLogin = async () => {
      const token = Taro.getStorageSync(STORAGE_KEYS.TOKEN);
      if (token) return;
      const res = await ensureLogin();
      if (!res.loggedIn) {
        const pages = Taro.getCurrentPages();
        const route = pages[pages.length - 1]?.route || '';
        if (!route.includes('pages/login')) {
          Taro.reLaunch({ url: '/pages/login/index' });
        }
      }
    };
    autoLogin();
  }, []);

  // 对应 onShow
  useDidShow(() => {});

  // 对应 onHide
  useDidHide(() => {});

  // 隐私同意入口常驻在所有页面之上:
  // 语音(麦克风)/图片(相册·相机)/定位等隐私接口,未完成隐私授权时会被微信直接拦截。
  return (
    <>
      {props.children}
      <PrivacyConsent />
    </>
  );
}

export default App;
