import { useState, useRef } from 'react';
import { View, Text, Image, Button } from '@tarojs/components';
import Taro from '@tarojs/taro';
import { getSharedLiveAsr } from '@/services/asrStream';
import { API_BASE } from '@/config';
import styles from './index.module.scss';

export default function Demo() {
  const [voiceText, setVoiceText] = useState('');
  const [imageResult, setImageResult] = useState('');
  const [recording, setRecording] = useState(false);
  const [analyzing, setAnalyzing] = useState(false);
  const [selectedImage, setSelectedImage] = useState('');
  
  const asrRef = useRef(getSharedLiveAsr());

  // 语音录入
  const handleVoiceStart = async () => {
    try {
      setRecording(true);
      setVoiceText('正在聆听...');
      
      await asrRef.current.start({
        onInterim: (text) => {
          setVoiceText(text || '正在识别...');
        },
        onError: (err) => {
          Taro.showToast({ title: err, icon: 'none' });
          setRecording(false);
          setVoiceText('');
        },
      }, 'demo');
    } catch (err) {
      console.error('语音启动失败', err);
      setRecording(false);
    }
  };

  const handleVoiceStop = async () => {
    try {
      const finalText = await asrRef.current.stop();
      setVoiceText(finalText || '未识别到内容');
      setRecording(false);
    } catch (err) {
      console.error('语音停止失败', err);
      setRecording(false);
    }
  };

  // 图片识别
  const handleImagePick = async () => {
    try {
      const res = await Taro.chooseMedia({
        count: 1,
        mediaType: ['image'],
        sourceType: ['album', 'camera'],
      });

      if (!res.tempFiles || res.tempFiles.length === 0) return;

      const file = res.tempFiles[0];
      setSelectedImage(file.tempFilePath);
      setAnalyzing(true);
      setImageResult('正在分析图片...');

      // 上传并识别
      const uploadRes = await Taro.uploadFile({
        url: `${API_BASE}/api/ocr/recognize`,
        filePath: file.tempFilePath,
        name: 'file',
        header: {
          'Content-Type': 'multipart/form-data',
        },
      });

      const data = JSON.parse(uploadRes.data);
      if (data.text) {
        setImageResult(data.text);
      } else {
        setImageResult('未识别到文字内容');
      }
    } catch (err: any) {
      console.error('图片识别失败', err);
      Taro.showToast({
        title: err.errMsg || '识别失败',
        icon: 'none',
      });
      setImageResult('');
    } finally {
      setAnalyzing(false);
    }
  };

  return (
    <View className={styles.container}>
      <View className={styles.header}>
        <Text className={styles.title}>功能演示</Text>
        <Text className={styles.subtitle}>语音录入 + 图片识别</Text>
      </View>

      {/* 语音录入区域 */}
      <View className={styles.section}>
        <View className={styles.sectionHeader}>
          <Text className={styles.sectionTitle}>语音录入</Text>
        </View>
        
        <View className={styles.voiceArea}>
          {recording ? (
            <View className={styles.recordingIndicator}>
              <View className={styles.pulse} />
              <Text className={styles.recordingText}>正在录音...</Text>
            </View>
          ) : (
            <Text className={styles.placeholder}>
              点击下方按钮开始语音输入
            </Text>
          )}
          
          {voiceText && !recording && (
            <View className={styles.resultBox}>
              <Text className={styles.resultLabel}>识别结果：</Text>
              <Text className={styles.resultText}>{voiceText}</Text>
            </View>
          )}
        </View>

        <View className={styles.btnGroup}>
          {!recording ? (
            <Button 
              className={styles.btnPrimary} 
              onClick={handleVoiceStart}
            >
              开始录音
            </Button>
          ) : (
            <Button 
              className={styles.btnDanger} 
              onClick={handleVoiceStop}
            >
              停止录音
            </Button>
          )}
        </View>
      </View>

      {/* 图片识别区域 */}
      <View className={styles.section}>
        <View className={styles.sectionHeader}>
          <Text className={styles.sectionTitle}>图片识别</Text>
        </View>

        <View className={styles.imageArea}>
          {selectedImage ? (
            <Image 
              src={selectedImage} 
              className={styles.previewImage}
              mode="aspectFit"
            />
          ) : (
            <View className={styles.imagePlaceholder}>
              <Text className={styles.placeholderIcon}>📷</Text>
              <Text className={styles.placeholderText}>
                点击下方按钮选择图片
              </Text>
            </View>
          )}

          {imageResult && (
            <View className={styles.resultBox}>
              <Text className={styles.resultLabel}>识别结果：</Text>
              <Text className={styles.resultText}>{imageResult}</Text>
            </View>
          )}
        </View>

        <View className={styles.btnGroup}>
          <Button 
            className={styles.btnPrimary}
            onClick={handleImagePick}
            loading={analyzing}
          >
            {analyzing ? '识别中...' : '选择图片'}
          </Button>
        </View>
      </View>
    </View>
  );
}
