import React from 'react';
import { View, Text } from '@tarojs/components';
import classnames from 'classnames';
import type { SkillResult } from '@/types';
import styles from './index.module.scss';

interface SkillResultCardProps {
  result: SkillResult;
}

// 已知工具的中文名；新工具未登记时用通用标题，不阻断展示。
const TOOL_TITLES: Record<string, string> = {
  'weather.local': '天气查询',
  'weather.http': '天气查询',
};

const FIELD_LABELS: Record<string, string> = {
  location: '地点',
  condition: '天气',
  temperature_c: '气温',
  humidity: '湿度',
  observed_at: '观测时间',
  source: '数据来源',
};

function formatValue(key: string, value: unknown): string {
  if (value === null || value === undefined || value === '') return '—';
  if (key === 'temperature_c') return `${value}℃`;
  if (key === 'humidity') return `${value}%`;
  if (typeof value === 'object') return JSON.stringify(value);
  return String(value);
}

/** .skill 工具结果卡片：只展示后端固定信封里的字段，不做任何自行推断。 */
export default function SkillResultCard({ result }: SkillResultCardProps) {
  const toolId = result?.tool_id || '';
  const title = TOOL_TITLES[toolId] || '工具结果';
  const rows = Object.entries(result?.data || {})
    .slice(0, 6)
    .map(([key, value]) => ({
      key,
      label: FIELD_LABELS[key] || key,
      value: formatValue(key, value),
    }));

  return (
    <View className={styles.card}>
      <View className={styles.header}>
        <Text className={styles.icon}>🧰</Text>
        <View className={styles.headText}>
          <Text className={styles.title}>{title}</Text>
          <Text className={styles.toolId}>{toolId}</Text>
        </View>
        <Text
          className={classnames(
            styles.badge,
            result?.ok ? styles.badgeOk : styles.badgeError
          )}
        >
          {result?.ok ? '调用成功' : '调用失败'}
        </Text>
      </View>

      <View className={styles.display}>{result?.display || '工具未返回内容。'}</View>

      {rows.length > 0 ? (
        <View className={styles.grid}>
          {rows.map((row) => (
            <View className={styles.row} key={row.key}>
              <Text className={styles.rowLabel}>{row.label}</Text>
              <Text className={styles.rowValue}>{row.value}</Text>
            </View>
          ))}
        </View>
      ) : null}

      <View className={styles.footer}>
        <Text className={styles.footerItem}>来源：{result?.source || '—'}</Text>
        <Text className={styles.footerItem}>{result?.latency_ms ?? 0} ms</Text>
        {result?.error ? (
          <Text className={styles.errorCode}>错误码：{result.error}</Text>
        ) : null}
      </View>
    </View>
  );
}
