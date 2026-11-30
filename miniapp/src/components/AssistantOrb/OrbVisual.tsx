import { View, Image } from '@tarojs/components';
import classnames from 'classnames';
import styles from './index.module.scss';
import bodyPng from '@/assets/assistant/doctor-body.png';
import headPng from '@/assets/assistant/doctor-head.png';
import eyesOpenPng from '@/assets/assistant/doctor-eyes-open.png';
import eyesClosedPng from '@/assets/assistant/doctor-eyes-closed.png';
import stethPng from '@/assets/assistant/doctor-stethoscope.png';

/**
 * 纯展示件:呼吸小球 / 声波 / 思考点。
 *
 * 小球里是「小医」的人物形象 —— 一位穿白大褂、挂听诊器的医生。
 *
 * 为什么拆成 5 张图叠着放,而不是一张:
 *   人物要动,动的部位必须能单独驱动。5 个图层共用同一套 120×120 viewBox,
 *   渲染成同尺寸 PNG 后绝对定位叠满同一个盒子,坐标天然对齐,不需要任何
 *   定位微调;哪一层要改形状,只改对应的 SVG 再跑 scripts/convert-assistant.mjs。
 *   图层顺序(自下而上):身体 → 听诊器 → 头(含五官) → 睁眼 / 闭眼。
 *
 * 为什么五官不画在头里:
 *   眨眼是"睁眼图层淡出 + 闭眼图层淡入",两张图在同一个位置互换,
 *   比用 CSS 压扁一个椭圆更像真的眨眼(压扁会把瞳孔挤成一条线)。
 *
 * 动画全部只碰 transform / opacity,不碰 width/height —— 后者在 iOS 微信
 * webview 上会掉帧。
 */

export function OrbCore({ emergency }: { emergency?: boolean }) {
  return (
    <View className={classnames(styles.orb, emergency && styles.orbEmergency)}>
      {/* 左上角柔光:让球看起来是"被打光"的,而不是一块平色 */}
      <View className={styles.orbGlow} />
      <View className={styles.doctor}>
        <Image className={styles.docLayer} src={bodyPng} mode="aspectFit" />
        <Image className={classnames(styles.docLayer, styles.docSteth)} src={stethPng} mode="aspectFit" />
        <View className={styles.docHead}>
          <Image className={styles.docLayer} src={headPng} mode="aspectFit" />
          <Image className={classnames(styles.docLayer, styles.eyesOpen)} src={eyesOpenPng} mode="aspectFit" />
          <Image className={classnames(styles.docLayer, styles.eyesClosed)} src={eyesClosedPng} mode="aspectFit" />
        </View>
      </View>
    </View>
  );
}

/** 听音声波:5 根条,用 nth-child 错开动画延迟做出"流动"感 */
export function Waveform({ tone }: { tone?: 'normal' | 'danger' }) {
  return (
    <View className={classnames(styles.wave, tone === 'danger' && styles.waveDanger)}>
      <View className={styles.bar} />
      <View className={styles.bar} />
      <View className={styles.bar} />
      <View className={styles.bar} />
      <View className={styles.bar} />
    </View>
  );
}

export function Dots() {
  return (
    <View className={styles.dots}>
      <View className={styles.dot} />
      <View className={styles.dot} />
      <View className={styles.dot} />
    </View>
  );
}

export function Tick({ ok }: { ok: boolean }) {
  return (
    <View className={classnames(styles.tick, ok ? styles.tickOk : styles.tickBad)}>
      <View className={ok ? styles.tickCheck : styles.tickCross} />
    </View>
  );
}
