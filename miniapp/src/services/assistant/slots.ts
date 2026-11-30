/**
 * 槽位抽取。
 *
 * 只抽"能直接驱动 UI"的四类槽位:序号、成员称呼、开关项、资料字段。
 * 症状描述不抽——它整段就是 consult.ask 的 text,抽了反而失真。
 */

import type { Slots } from './types';
import { extractIndex } from './normalize';

/** 常见亲属称呼。用户几乎不会说"家庭成员 3 号",只会说"给我爸发邀请" */
const KINSHIP = [
  '爸爸', '妈妈', '父亲', '母亲', '儿子', '女儿', '老公', '老婆', '丈夫', '妻子',
  '爷爷', '奶奶', '外公', '外婆', '姥姥', '姥爷', '哥哥', '姐姐', '弟弟', '妹妹',
  '叔叔', '阿姨', '舅舅', '姑姑', '家人', '家属', '老伴',
];

/** 资料字段:与 profile 页的编辑项对齐 */
const PROFILE_FIELD: Array<[RegExp, string]> = [
  [/昵称|名字|称呼/, 'nickname'],
  [/年龄|岁数/, 'age'],
  [/性别/, 'gender'],
  [/头像|照片/, 'avatar'],
];

/** 家庭成员开关:与 family_members 的列名一致 */
const FAMILY_SWITCH: Array<[RegExp, string]> = [
  [/推送|通知|提醒/, 'notify_on_emergency'],
  [/地址|位置/, 'address_shared'],
  [/状态|查看/, 'can_view_status'],
  [/紧急联系人|紧急/, 'emergency_contact'],
];

export function extractSlots(norm: string, raw: string): Slots {
  const slots: Slots = {};

  const { index } = extractIndex(norm);
  if (index != null) slots.index = index;

  const kin = KINSHIP.find((k) => norm.includes(k));
  if (kin) slots.name = kin;

  const field = PROFILE_FIELD.find(([re]) => re.test(norm));
  if (field) slots.field = field[1];

  const sw = FAMILY_SWITCH.find(([re]) => re.test(norm));
  if (sw) {
    slots.key = sw[1];
    // 注意"关闭/关掉"必须先判,否则会被"开"匹配走
    slots.value = /关闭|关掉|别|取消|不要|停/.test(norm)
      ? 'false'
      : /打开|开启|允许|开/.test(norm)
        ? 'true'
        : 'toggle';
  }

  // 症状片段:仅供 consult.ask 使用,保留原始标点
  if (raw && raw.trim()) slots.text = raw.trim();
  return slots;
}
