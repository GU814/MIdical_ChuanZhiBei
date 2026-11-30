import React, { useEffect, useState } from 'react';
import { View, Text, Input, Textarea, Picker, Switch } from '@tarojs/components';
import Taro, { useRouter } from '@tarojs/taro';
import { createPlan, getPlan, updatePlan } from '@/services/medication';
import type {
  MedicationFrequency,
  MedicationMealRelation,
  MedicationPlanInput,
} from '@/types';
import styles from './index.module.scss';

/**
 * 用药方案编辑页(新建 / 编辑共用)
 *
 * 参数:id 存在为编辑,缺省为新建。
 * 交互约定:
 * - 频率决定哪些字段可见:每天/隔 N 天 → 时点;每周 → 星期 + 时点;按需 → 都不需要。
 * - 「按需服用」不排提醒:它没有固定时点,强排会变成噪音,因此开关自动关闭。
 * - 保存前在前端先校验一遍(与后端规则一致),错误提示更贴近当前表单。
 */

const UNITS = ['片', '粒', '袋', '支', 'ml', 'mg', 'g', '滴', '喷', '单位', '勺'];

const FREQ_OPTIONS: { key: MedicationFrequency; label: string; desc: string }[] = [
  { key: 'daily', label: '每天', desc: '每天固定时点服用' },
  { key: 'every_n_days', label: '隔几天', desc: '按间隔天数循环' },
  { key: 'weekly', label: '每周', desc: '指定星期几服用' },
  { key: 'as_needed', label: '按需', desc: '不排程,需要时再记录' },
];

const MEAL_OPTIONS: { key: MedicationMealRelation; label: string }[] = [
  { key: 'before', label: '饭前' },
  { key: 'after', label: '饭后' },
  { key: 'with', label: '随餐' },
  { key: 'none', label: '不限' },
];

const WEEKDAY_NAMES = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];

function todayStr(): string {
  const d = new Date();
  const m = `${d.getMonth() + 1}`.padStart(2, '0');
  const day = `${d.getDate()}`.padStart(2, '0');
  return `${d.getFullYear()}-${m}-${day}`;
}

function MedicationEditPage() {
  const router = useRouter();
  const editId = Number(router.params?.id || 0);

  const [drugName, setDrugName] = useState('');
  const [dosageValue, setDosageValue] = useState('');
  const [dosageUnit, setDosageUnit] = useState('片');
  const [frequency, setFrequency] = useState<MedicationFrequency>('daily');
  const [times, setTimes] = useState<string[]>(['08:00']);
  const [weekdays, setWeekdays] = useState<number[]>([]);
  const [intervalDays, setIntervalDays] = useState('2');
  const [meal, setMeal] = useState<MedicationMealRelation>('none');
  const [startDate, setStartDate] = useState(todayStr());
  const [endDate, setEndDate] = useState('');
  const [instructions, setInstructions] = useState('');
  const [reminderEnabled, setReminderEnabled] = useState(true);

  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);

  // 编辑模式:拉取原方案回填。只回填一次,避免用户输入被覆盖。
  useEffect(() => {
    if (!editId) return;
    let cancelled = false;
    setLoading(true);
    getPlan(editId, 0)
      .then((p) => {
        if (cancelled) return;
        setDrugName(p.drug_name || '');
        setDosageValue(p.dosage_value == null ? '' : String(p.dosage_value));
        setDosageUnit(p.dosage_unit || '片');
        setFrequency(p.frequency_type || 'daily');
        setTimes(p.times && p.times.length ? p.times : ['08:00']);
        setWeekdays(p.weekdays || []);
        setIntervalDays(String(p.interval_days || 2));
        setMeal(p.meal_relation || 'none');
        setStartDate(p.start_date || todayStr());
        setEndDate(p.end_date || '');
        setInstructions(p.instructions || '');
        setReminderEnabled(!!p.reminder_enabled);
      })
      .catch((err) => {
        console.error('[MedicationEdit] 加载失败', err);
        Taro.showToast({ title: '方案加载失败', icon: 'none' });
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [editId]);

  const needTimes = frequency !== 'as_needed';

  const changeFrequency = (key: MedicationFrequency) => {
    setFrequency(key);
    if (key === 'as_needed') {
      // 按需方案没有固定时点,提醒开关同步关闭(避免出现「按需却定时提醒」)
      setReminderEnabled(false);
    } else if (times.length === 0) {
      setTimes(['08:00']);
    }
  };

  const addTime = () => {
    if (times.length >= 8) {
      Taro.showToast({ title: '最多 8 个时点', icon: 'none' });
      return;
    }
    // 默认给一个未被占用的时点,减少用户操作
    const candidates = ['08:00', '12:00', '18:00', '20:00', '22:00'];
    const next = candidates.find((t) => !times.includes(t)) || '12:00';
    setTimes([...times, next]);
  };

  const updateTime = (index: number, value: string) => {
    const next = [...times];
    next[index] = value;
    setTimes(next);
  };

  const removeTime = (index: number) => {
    if (times.length <= 1) {
      Taro.showToast({ title: '至少保留一个时点', icon: 'none' });
      return;
    }
    setTimes(times.filter((_, i) => i !== index));
  };

  const toggleWeekday = (d: number) => {
    setWeekdays(weekdays.includes(d) ? weekdays.filter((x) => x !== d) : [...weekdays, d].sort());
  };

  const validate = (): string | null => {
    if (!drugName.trim()) return '请填写药品名称';
    if (drugName.trim().length > 60) return '药品名称最多 60 字';
    if (needTimes && times.length === 0) return '请至少添加一个服药时间';
    if (frequency === 'weekly' && weekdays.length === 0) return '请选择每周服药的星期';
    if (frequency === 'every_n_days') {
      const n = Number(intervalDays);
      if (!Number.isFinite(n) || n < 1 || n > 90) return '间隔天数应在 1-90 之间';
    }
    if (dosageValue.trim() !== '') {
      const v = Number(dosageValue);
      if (!Number.isFinite(v) || v < 0) return '剂量数值不正确';
    }
    if (endDate && endDate < startDate) return '结束日期不能早于开始日期';
    if (instructions.length > 200) return '用法备注最多 200 字';
    return null;
  };

  const buildPayload = (): MedicationPlanInput => ({
    drug_name: drugName.trim(),
    dosage_value: dosageValue.trim() === '' ? null : Number(dosageValue),
    dosage_unit: dosageUnit,
    frequency_type: frequency,
    times: needTimes ? times : [],
    weekdays: frequency === 'weekly' ? weekdays : [],
    interval_days: frequency === 'every_n_days' ? Number(intervalDays) : 1,
    meal_relation: meal,
    start_date: startDate,
    end_date: endDate || null,
    instructions: instructions.trim(),
    reminder_enabled: needTimes ? reminderEnabled : false,
  });

  const handleSave = async () => {
    if (saving) return;
    const err = validate();
    if (err) {
      Taro.showToast({ title: err, icon: 'none' });
      return;
    }
    setSaving(true);
    try {
      const payload = buildPayload();
      if (editId) {
        await updatePlan(editId, payload);
      } else {
        await createPlan(payload);
      }
      Taro.showToast({ title: editId ? '已保存' : '已添加', icon: 'success' });
      setTimeout(() => Taro.navigateBack(), 600);
    } catch (e) {
      const msg = (e as Error)?.message || '保存失败,请重试';
      Taro.showToast({ title: msg, icon: 'none' });
    } finally {
      setSaving(false);
    }
  };

  return (
    <View className={styles.container}>
      {/* ---------- 药品与剂量 ---------- */}
      <View className={styles.card}>
        <Text className={styles.cardTitle}>药品</Text>

        <View className={styles.field}>
          <Text className={styles.label}>药品名称</Text>
          <Input
            className={styles.input}
            value={drugName}
            onInput={(e) => setDrugName(e.detail.value)}
            maxlength={60}
            placeholder="如:阿莫西林胶囊"
            placeholderClass={styles.placeholder}
          />
        </View>

        <View className={styles.field}>
          <Text className={styles.label}>单次剂量</Text>
          <View className={styles.doseRow}>
            <Input
              className={styles.doseInput}
              type="digit"
              value={dosageValue}
              onInput={(e) => setDosageValue(e.detail.value)}
              placeholder="如 1"
              placeholderClass={styles.placeholder}
            />
            <View className={styles.unitWrap}>
              {UNITS.map((u) => (
                <Text
                  key={u}
                  className={`${styles.unitChip} ${dosageUnit === u ? styles.chipOn : ''}`}
                  onClick={() => setDosageUnit(u)}
                >
                  {u}
                </Text>
              ))}
            </View>
          </View>
        </View>

        <View className={styles.field}>
          <Text className={styles.label}>与进餐</Text>
          <View className={styles.chipRow}>
            {MEAL_OPTIONS.map((m) => (
              <Text
                key={m.key}
                className={`${styles.chip} ${meal === m.key ? styles.chipOn : ''}`}
                onClick={() => setMeal(m.key)}
              >
                {m.label}
              </Text>
            ))}
          </View>
        </View>
      </View>

      {/* ---------- 服药频率 ---------- */}
      <View className={styles.card}>
        <Text className={styles.cardTitle}>服药频率</Text>

        <View className={styles.freqGrid}>
          {FREQ_OPTIONS.map((f) => (
            <View
              key={f.key}
              className={`${styles.freqItem} ${frequency === f.key ? styles.freqItemOn : ''}`}
              onClick={() => changeFrequency(f.key)}
            >
              <Text
                className={`${styles.freqLabel} ${
                  frequency === f.key ? styles.freqLabelOn : ''
                }`}
              >
                {f.label}
              </Text>
              <Text className={styles.freqDesc}>{f.desc}</Text>
            </View>
          ))}
        </View>

        {frequency === 'every_n_days' && (
          <View className={styles.field}>
            <Text className={styles.label}>间隔天数</Text>
            <View className={styles.inlineRow}>
              <Input
                className={styles.smallInput}
                type="number"
                value={intervalDays}
                onInput={(e) => setIntervalDays(e.detail.value)}
                maxlength={2}
              />
              <Text className={styles.inlineUnit}>天服一次</Text>
            </View>
          </View>
        )}

        {frequency === 'weekly' && (
          <View className={styles.field}>
            <Text className={styles.label}>星期</Text>
            <View className={styles.chipRow}>
              {WEEKDAY_NAMES.map((name, idx) => (
                <Text
                  key={name}
                  className={`${styles.chip} ${weekdays.includes(idx + 1) ? styles.chipOn : ''}`}
                  onClick={() => toggleWeekday(idx + 1)}
                >
                  {name}
                </Text>
              ))}
            </View>
          </View>
        )}

        {needTimes && (
          <View className={styles.field}>
            <Text className={styles.label}>服药时间</Text>
            {times.map((t, idx) => (
              <View key={`${t}-${idx}`} className={styles.timeRow}>
                <Picker
                  mode="time"
                  value={t}
                  onChange={(e) => updateTime(idx, String(e.detail.value))}
                >
                  <View className={styles.timePicker}>
                    <Text className={styles.timeText}>{t}</Text>
                    <Text className={styles.timeHint}>点击修改</Text>
                  </View>
                </Picker>
                <Text className={styles.timeRemove} onClick={() => removeTime(idx)}>
                  删除
                </Text>
              </View>
            ))}
            <Text className={styles.addTime} onClick={addTime}>
              + 添加时间
            </Text>
          </View>
        )}
      </View>

      {/* ---------- 周期与提醒 ---------- */}
      <View className={styles.card}>
        <Text className={styles.cardTitle}>周期与提醒</Text>

        <View className={styles.field}>
          <Text className={styles.label}>开始日期</Text>
          <Picker mode="date" value={startDate} onChange={(e) => setStartDate(String(e.detail.value))}>
            <View className={styles.pickerValue}>
              <Text className={styles.pickerText}>{startDate}</Text>
              <Text className={styles.arrow}>›</Text>
            </View>
          </Picker>
        </View>

        <View className={styles.field}>
          <Text className={styles.label}>结束日期</Text>
          <View className={styles.pickerRow}>
            <Picker
              mode="date"
              value={endDate || startDate}
              onChange={(e) => setEndDate(String(e.detail.value))}
            >
              <View className={styles.pickerValue}>
                <Text className={styles.pickerText}>{endDate || '长期服用'}</Text>
              </View>
            </Picker>
            {!!endDate && (
              <Text className={styles.clearEnd} onClick={() => setEndDate('')}>
                改为长期
              </Text>
            )}
          </View>
        </View>

        <View className={styles.field}>
          <View className={styles.switchRow}>
            <View>
              <Text className={styles.label}>服药提醒</Text>
              <Text className={styles.hint}>
                {needTimes
                  ? '开启后在小程序「用药管理」中显示待办'
                  : '按需服用不设固定时点,不生成提醒'}
              </Text>
            </View>
            <Switch
              checked={needTimes && reminderEnabled}
              disabled={!needTimes}
              color="#2a5d7c"
              onChange={(e) => setReminderEnabled(!!e.detail.value)}
            />
          </View>
        </View>

        <View className={styles.field}>
          <Text className={styles.label}>用法备注</Text>
          <Textarea
            className={styles.textarea}
            value={instructions}
            onInput={(e) => setInstructions(e.detail.value)}
            maxlength={200}
            placeholder="如:温水送服,避免与牛奶同服"
            placeholderClass={styles.placeholder}
          />
        </View>
      </View>

      <Text className={styles.tip}>
        保存后,今天及以后会按此计划生成待办;历史服药记录不会因修改而改变。
      </Text>

      <View
        className={`${styles.saveBtn} ${saving || loading ? styles.saveBtnDisabled : ''}`}
        onClick={handleSave}
      >
        <Text className={styles.saveText}>
          {saving ? '保存中…' : loading ? '加载中…' : editId ? '保存修改' : '添加用药'}
        </Text>
      </View>
    </View>
  );
}

export default MedicationEditPage;
