import { useEffect, useState } from 'react';
import { View, Text, Button } from '@tarojs/components';
import Taro from '@tarojs/taro';
import { getPrivacyState, openPrivacyContract, resetPrivacyCache } from '@/services/privacy';
import styles from './index.module.scss';

/**
 * 全局隐私同意入口
 * ---------------------------------------------------------------------------
 * 采用微信官方推荐的"主动查询 + 同意按钮"流程(官方文档「二、接入流程」第 2 节):
 *   1. wx.getPrivacySetting 查询微信侧是否还缺用户同意 → needAuthorization
 *   2. 需要时展示本弹层,内部用 <button open-type="agreePrivacyAuthorization"> 完成同步
 *
 * ⚠️ 刻意**不注册** wx.onNeedPrivacyAuthorization:
 *    一旦注册并自行响应,微信就不再弹官方自动隐私弹窗;若本弹层因任何原因没能渲染,
 *    用户将永远无法完成授权,功能会被彻底堵死。保留官方弹窗作为兜底更安全。
 *
 * 因此本组件只是"提前引导",不接管流程:即使用户点「暂不使用」,
 * 后续调用隐私接口时微信的官方弹窗仍会出现。
 */
export default function PrivacyConsent() {
  const [visible, setVisible] = useState(false);
  const [contractName, setContractName] = useState('');

  useEffect(() => {
    let alive = true;
    void (async () => {
      try {
        const st = await getPrivacyState();
        if (!alive) return;
        setContractName(st.contractName || '');
        if (st.needAuthorization) setVisible(true);
      } catch (e) {
        console.warn('[PrivacyConsent] 查询隐私状态失败,忽略', e);
      }
    })();
    return () => {
      alive = false;
    };
  }, []);

  if (!visible) return null;

  const close = () => setVisible(false);

  const handleAgree = () => {
    // 同意按钮由微信负责同步同意状态,这里只需关掉弹层并清掉本地缓存
    resetPrivacyCache();
    setVisible(false);
    Taro.showToast({ title: '已同意,可正常使用语音与图片', icon: 'none' });
  };

  const handleOpenContract = () => {
    openPrivacyContract();
  };

  return (
    <View className={styles.mask}>
      <View className={styles.panel}>
        <Text className={styles.title}>用户隐私保护提示</Text>
        <Text className={styles.body}>
          为了向您提供语音描述症状、上传检查单照片、就近推荐医院等功能，需要您先阅读并同意
          {contractName ? `《${contractName}》` : '《用户隐私保护指引》'}。
          {'\n'}我们仅在实现上述功能所必需的范围内处理您的信息。
        </Text>

        <View className={styles.link} onClick={handleOpenContract}>
          <Text className={styles.linkText}>{contractName ? `查看《${contractName}》` : '查看隐私保护指引'}</Text>
        </View>

        <Button
          className={styles.agreeBtn}
          id="agree-btn"
          openType="agreePrivacyAuthorization"
          onAgreePrivacyAuthorization={handleAgree}
        >
          同意并继续
        </Button>
        <View className={styles.cancel} onClick={close}>
          <Text className={styles.cancelText}>暂不使用</Text>
        </View>
      </View>
    </View>
  );
}
