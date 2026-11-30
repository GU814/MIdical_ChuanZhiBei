import React, { useEffect, useState } from 'react';
import Taro from '@tarojs/taro';
import { View, Text } from '@tarojs/components';
import styles from './index.module.scss';

/**
 * 全局字号调节（适老化/个性化阅读）
 * - 三档循环：标准 → 大 → 特大
 * - 档位持久化到本地存储，跨会话生效
 * - 页面通过 useFontScale() 取档位，并在容器上拼接对应的修饰类，
 *   页面样式中用 var(--fs-*) 消费字号（见 pages/location/index.module.scss 示例）
 */
export type FontScaleLevel = 'normal' | 'large' | 'xlarge';

const STORAGE_KEY = 'app_font_scale';
const LEVELS: FontScaleLevel[] = ['normal', 'large', 'xlarge'];
const LEVEL_LABEL: Record<FontScaleLevel, string> = {
  normal: '标准',
  large: '大',
  xlarge: '特大',
};

/** 字号档位 Hook：读取本地存储 + 循环切换 */
export function useFontScale() {
  const [level, setLevel] = useState<FontScaleLevel>('normal');

  useEffect(() => {
    try {
      const saved = Taro.getStorageSync(STORAGE_KEY) as string;
      if (saved === 'large' || saved === 'xlarge') setLevel(saved as FontScaleLevel);
    } catch {
      /* 本地存储不可用时静默降级为标准档 */
    }
  }, []);

  const cycle = () => {
    const next = LEVELS[(LEVELS.indexOf(level) + 1) % LEVELS.length];
    setLevel(next);
    try {
      Taro.setStorageSync(STORAGE_KEY, next);
    } catch {
      /* ignore */
    }
    Taro.showToast({ title: `字号：${LEVEL_LABEL[next]}`, icon: 'none' });
  };

  return { level, cycle };
}

/** 「Aa」字号切换按钮（80rpx 圆形，与 $button-height-md 对齐） */
export default function FontScaleButton({
  level,
  onCycle,
}: {
  level: FontScaleLevel;
  onCycle: () => void;
}) {
  const idx = LEVELS.indexOf(level);
  return (
    <View className={styles.fsBtn} onClick={onCycle}>
      <Text className={styles.fsText}>Aa</Text>
      <View className={styles.fsDots}>
        {LEVELS.map((lv, i) => (
          <View key={lv} className={`${styles.dot} ${i <= idx ? styles.dotOn : ''}`} />
        ))}
      </View>
    </View>
  );
}
