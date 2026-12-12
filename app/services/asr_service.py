"""
语音识别服务(ASR) - 语音输入 -> 文本

通过 OpenAI 兼容的 /v1/audio/transcriptions 接口完成语音转写。
- 本地 Ollama:需先 `ollama pull whisper`,ASR_MODEL 设为 whisper(注意:Ollama 官方库已下架 whisper 模型)
- OpenAI:ASR_MODEL 设为 whisper-1,ASR_API_BASE_URL 指向 https://api.openai.com/v1
- 本地 faster-whisper(推荐,完全离线、无需密钥):ASR_BACKEND=local,ASR_MODEL 设为模型尺寸
  (base/small/medium/large-v3),权重经 HF 镜像(hf-mirror.com)下载

设计要点:
- 未启用(ASR_ENABLED=false)时抛 NotImplementedError,由路由转成 501,前端给出友好提示
- 与问诊主 LLM 共用 "OpenAI 兼容" 协议,但允许独立配置地址/模型/密钥
- 异常安全:任何底层异常都向上抛出,由路由统一转成 502,不污染问诊主流程
"""

import io
import logging
import os
import tempfile
import wave

import config

logger = logging.getLogger(__name__)

# 懒加载的同步客户端(语音转写是一次性请求,用同步客户端放线程池即可)
_client = None

# 懒加载的本地 faster-whisper 模型(进程内常驻,首次转写时下载权重)
_fw_model = None


# ---------------------------------------------------------------------------
# 方言适配:把热词拼进 initial_prompt 做解码偏置(L1 级优化)
# ---------------------------------------------------------------------------
def _effective_initial_prompt(*, for_chunk: bool = False) -> str | None:
    """
    组装解码提示词。

    方言档位 off 时保持原有行为;light/strong 时在提示词里追加**医疗热词表**,
    让解码器在"音近字"上倾向输出领域词汇(血压/血糖/头疼...),
    这是对带口音语音最廉价且有效的纠偏手段(无需重训模型)。

    ⚠️ for_chunk=True(增量分片)时返回 None,**不注入任何提示词**:
      真机实测静音分片会吐出「肩膀肩膀…」「体肤肤肤…」,根源在于纯静音窗口
      没有声学约束时,解码器会把 initial_prompt 里的医疗词念出来并循环。
      增量只是"边说边出字"的临时预览,术语准确率由定稿链路保障;
      去掉 prompt 同时减少每片的 prompt 编码开销,对延迟只会有正面影响。
      定稿(/api/asr)保留完整提示词,术语纠偏能力不受影响。
    """
    if for_chunk:
        return None
    base = (getattr(config, "ASR_INITIAL_PROMPT", "") or "").strip()
    mode = (getattr(config, "ASR_DIALECT_MODE", "light") or "light").lower()
    if mode == "off":
        return base or None

    hot = (getattr(config, "ASR_HOTWORDS", "") or "").strip()
    parts = [base] if base else []
    if mode == "strong":
        parts.append("说话人可能带有方言口音,请按说话人的真实用词转写,不要改写成普通话书面语。")
    parts.append("内容涉及症状、部位、时间、用药、检查项目等医学名词。")
    if hot:
        # 去掉多余空白,避免提示词过长挤占解码预算
        words = "、".join(w.strip() for w in hot.replace(";", ",").replace("，", ",").split(",") if w.strip())
        if words:
            parts.append(f"可能出现的词:{words}。")
    prompt = "".join(parts).strip()
    return prompt or None


def _decode_kwargs(lightweight: bool = False) -> dict:
    """
    把方言档位翻译成 faster-whisper 解码参数。

    lightweight=True 专供**增量分片**(/api/asr/chunk)使用,只做一件事:关掉 temperature
    fallback。原因(实测证据,同一份 3.9s 语音、同一本地 base/int8 模型):
      · 开启 fallback(默认):15.08s,且最终文本为空 —— 与真机日志的 11.4s/15.6s 吻合;
      · 关闭 fallback:0.90s,文本完整。
    fallback 的机制是"解码置信度不够时,换更高 temperature 整段重解码",最多 6 轮;
    而增量链路带一长串医疗热词 initial_prompt,每轮重解码都要重新编码这段 prompt,
    于是短分片被放大成十几秒,前端 15s 上传超时、迟到失败回调报红都源于此。
    增量只是"边说边出字"的临时预览,定稿(/api/asr)另走高质量后端,这里牺牲一点
    难解码片段的兜底能力换取数量级提速是划算的。

    ⚠️ 2026-11-30 修订:早期诊断把「关闭 fallback」当成重复幻觉的诱因。
    但直接恢复会把增量链路拖回 15s 超时,属于用一个故障换另一个故障。
    抑制重复幻觉改由三处承担,**均不增加解码耗时**:
      ① condition_on_previous_text=False(已有);
      ② 增量不注入热词 initial_prompt(见 _effective_initial_prompt);
      ③ 解码后按 segment 指标 + 文本重复串确定性过滤(见 _filter_segments)。
    确需开启时设 ASR_CHUNK_TEMPERATURE_FALLBACK=true(会牺牲实时性)。
    """
    mode = (getattr(config, "ASR_DIALECT_MODE", "light") or "light").lower()
    beam = int(getattr(config, "ASR_BEAM_SIZE", 5) or 5)
    if mode == "strong":
        beam = max(beam, 8)
    temp_fallback = bool(getattr(config, "ASR_TEMPERATURE_FALLBACK", True)) or mode == "strong"
    if lightweight:
        temp_fallback = bool(getattr(config, "ASR_CHUNK_TEMPERATURE_FALLBACK", False))
    return {
        "beam_size": beam,
        "vad_filter": bool(getattr(config, "ASR_VAD_FILTER", True)),
        # 医疗口述常出现自纠正,关闭上文条件可显著降低"滚句子/重复"概率
        "condition_on_previous_text": False,
        "temperature": [0.0, 0.2, 0.4, 0.6, 0.8, 1.0] if temp_fallback else 0.0,
    }


def _normalize_language() -> str | None:
    """'' / auto -> None(交给模型自动检测)"""
    lang = (getattr(config, "ASR_LANGUAGE", "") or "").strip()
    if lang.lower() in ("", "auto", "auto-detect", "none"):
        return None
    return lang


def pcm_to_wav(pcm_bytes: bytes, sample_rate: int | None = None, channels: int | None = None) -> bytes:
    """
    微信小程序录音机在 format='PCM' 下产出的是**裸 PCM**(16bit 小端、单声道),
    没有文件头。这里就地包一层 WAV 头,才能交给解码器(faster-whisper/ffmpeg)处理。
    """
    rate = sample_rate or int(getattr(config, "ASR_PCM_SAMPLE_RATE", 16000) or 16000)
    ch = channels or int(getattr(config, "ASR_PCM_CHANNELS", 1) or 1)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(ch)
        w.setsampwidth(2)  # 16bit
        w.setframerate(rate)
        w.writeframes(pcm_bytes)
    return buf.getvalue()


def _get_client():
    """获取 ASR 专用 OpenAI 兼容客户端(懒加载单例)"""
    global _client
    if _client is not None:
        return _client
    from openai import OpenAI

    try:
        import httpx
        try:
            http_client = httpx.Client(proxy=None)
        except TypeError:
            http_client = httpx.Client(proxies=None)
        _client = OpenAI(
            api_key=config.ASR_API_KEY if config.ASR_API_KEY else "not-needed",
            base_url=config.ASR_API_BASE_URL,
            timeout=config.LLM_TIMEOUT,
            http_client=http_client,
        )
    except Exception as e:
        logger.error(f"ASR 客户端初始化失败: {e}")
        raise
    return _client


def transcribe(audio_bytes: bytes, filename: str | None = None, *, postprocess: bool = True) -> str:
    """
    将音频字节转写为文本。

    Args:
        audio_bytes: 完整音频文件的二进制内容
        filename: 原始文件名(用于推断扩展名,便于后端按格式处理)
        postprocess: 是否做方言同音纠错(增量识别的中间结果传 False 以压低延迟)
    Returns:
        识别出的纯文本(已 strip)
    Raises:
        NotImplementedError: ASR 未启用
        Exception: 转写失败(网络/模型不可用/不支持格式等)
    """
    if not config.ASR_ENABLED:
        raise NotImplementedError(
            "语音识别未启用:请在 .env 设置 ASR_ENABLED=true 并配置 ASR_MODEL"
            "(本地 Ollama 需先 `ollama pull whisper`)。"
        )

    if not audio_bytes:
        raise ValueError("音频内容为空")

    # 小程序准实时识别上传的是裸 PCM:先补 WAV 头,否则解码器无法识别
    ext = (filename or "").rsplit(".", 1)[-1].lower() if filename else ""
    if ext in ("pcm", "raw"):
        audio_bytes = pcm_to_wav(audio_bytes)
        filename = "chunk.wav"

    # 后端选择:local=进程内 faster-whisper(离线);xfyun=讯飞听写;其余走 OpenAI 兼容接口(Ollama/OpenAI)
    backend = (getattr(config, "ASR_BACKEND", "ollama") or "ollama").lower()
    if backend == "local":
        text = _transcribe_local(audio_bytes, filename)
    elif backend == "xfyun":
        text = _transcribe_xfyun(audio_bytes, filename)
    else:
        ext = (filename or "audio.mp3").rsplit(".", 1)[-1].lower() or "mp3"
        # OpenAI SDK 的 file 参数支持 (filename, content) 元组
        file_tuple = (f"speech.{ext}", audio_bytes)

        client = _get_client()
        try:
            resp = client.audio.transcriptions.create(
                model=config.ASR_MODEL,
                file=file_tuple,
            )
        except Exception as e:
            # 常见:Ollama 未拉取 whisper -> 404/模型不存在;把根因透出便于排障
            logger.error(f"语音转写调用失败: {e}")
            raise

        text = (getattr(resp, "text", None) or "").strip()

    if postprocess and text:
        text = _postprocess(text)
    return text


def transcribe_chunk(pcm_bytes: bytes, sample_rate: int | None = None) -> str:
    """
    增量(准实时)识别专用:裸 PCM -> 文本,**只做解码 + 确定性幻觉清洗,不做纠错**。

    为什么不做纠错:边说边出字要求单次响应尽可能快;拼音/LLM 纠错放在最终定稿
    那一次做一次即可,否则每 700ms 一次的中间解码会白白叠加开销。
    但「静音重复幻觉」过滤是纯正则、亚毫秒级,且必须在增量阶段就做:
    否则「体肤肤肤…」会被前端 interim 气泡逐片累积成一整屏垃圾字。
    (2026-11-30:由 _filter_segments 在解码后统一执行,无需在此额外调用。)

    ⚠️ 为什么**不跟随 ASR_BACKEND**:
    .env 里 ASR_BACKEND=xfyun 是为"整段定稿"选的高质量后端——若增量也走它,
    每条 0.5s 分片都要新建一条讯飞 websocket(建连+握手+等 final 约 8s),
    叠加前端 8s 上传超时必然 time out,真机经局域网时尤其明显。
    增量链路固定走进程内 faster-whisper:无网络往返、模型常驻,单次解码毫秒级;
    定稿(/api/asr)仍走 transcribe() 并跟随 ASR_BACKEND,质量不受影响。
    """
    if not pcm_bytes:
        return ""
    wav = pcm_to_wav(pcm_bytes, sample_rate)
    # lightweight=True:关闭 temperature fallback,单片从十几秒压回亚秒级(见 _decode_kwargs 注释)
    return _transcribe_local(wav, "chunk.wav", lightweight=True)


def _postprocess(text: str) -> str:
    """方言同音纠错(L2/L3);后处理异常绝不影响识别主流程可用性"""
    try:
        from app.services import asr_postprocess

        return asr_postprocess.postprocess(text)
    except Exception as e:  # noqa: BLE001
        logger.warning("语音后处理失败,返回原始识别结果: %s", e)
        return text



def _transcribe_xfyun(audio_bytes: bytes, filename: str | None) -> str:
    """
    讯飞听写整段转写(ASR_BACKEND=xfyun)。

    讯飞失败(网络/配额/签名)时按 XF_FALLBACK_LOCAL 回退本地 faster-whisper,
    保证语音功能始终可用;回退也失败才向上抛(路由统一转 502)。
    """
    from app.services import xfyun_asr

    try:
        return xfyun_asr.transcribe_sync(audio_bytes, filename)
    except ValueError:
        raise  # 空音频等入参问题:换后端也一样,直接抛给路由
    except Exception as e:  # noqa: BLE001
        if not getattr(config, "XF_FALLBACK_LOCAL", True):
            raise
        logger.warning("讯飞转写失败(%s),回退本地 faster-whisper", e)
        return _transcribe_local(audio_bytes, filename)


def _segment_noise_reason(seg) -> str:
    """
    单个解码分段是否是「静音/低置信度/重复」垃圾。返回丢弃原因,空串表示保留。

    faster-whisper 的 Segment 带 no_speech_prob / compression_ratio / avg_logprob
    三个置信度指标。默认阈值本就是 0.6 / 2.4 / -1.0,但单 temperature 解码时
    faster-whisper 只把这些值用作"是否重解码"的判据,**不会丢弃文本**——
    所以循环幻觉仍会原样返回。这里在 Python 侧补上真正的丢弃动作。
    属性缺失(旧版本)时 getattr 返回 0.0,不会误杀正常分段。
    """
    no_speech = float(getattr(seg, "no_speech_prob", 0.0) or 0.0)
    compression = float(getattr(seg, "compression_ratio", 0.0) or 0.0)
    avg_logprob = float(getattr(seg, "avg_logprob", 0.0) or 0.0)
    if no_speech > float(getattr(config, "ASR_NO_SPEECH_MAX", 0.6)):
        return f"no_speech_prob={no_speech:.2f}"
    if compression > float(getattr(config, "ASR_COMPRESSION_RATIO_MAX", 2.4)):
        return f"compression_ratio={compression:.2f}"
    if avg_logprob < float(getattr(config, "ASR_AVG_LOGPROB_MIN", -1.0)):
        return f"avg_logprob={avg_logprob:.2f}"
    return ""


def _filter_segments(segments) -> tuple[str, int]:
    """
    分段级 + 文本级双重过滤,返回 (清洗后的文本, 丢弃的分段数)。

    ⚠️ 文本级过滤**逐分段**执行,不是拼完整段再判:否则一个「体肤肤肤…」
    垃圾分段会把同一轮里的正常分段一起拖累成整段丢弃。
    判据复用 asr_postprocess.clean_hallucination(),与定稿链路、/api/chat
    闸门共用同一套规则,避免「后端放过了、前端又拦下」的规则漂移。
    """
    from app.services.asr_postprocess import clean_hallucination

    enabled = bool(getattr(config, "ASR_HALLUCINATION_FILTER", True))
    kept: list[str] = []
    dropped = 0
    for seg in segments:
        reason = _segment_noise_reason(seg)
        if reason:
            dropped += 1
            logger.info("ASR 丢弃疑似静音/重复分段: %s preview=%r", reason, (seg.text or "")[:24])
            continue
        piece = seg.text or ""
        if enabled and piece:
            piece = clean_hallucination(piece)
        if not piece.strip():
            dropped += 1
            continue
        kept.append(piece)
    return "".join(kept).strip(), dropped


def _transcribe_local(audio_bytes: bytes, filename: str | None, *, lightweight: bool = False) -> str:
    """
    本地 faster-whisper 后端:进程内离线转写,无需 Ollama 或外部 API。

    模型权重经 HF 镜像(hf-mirror.com)按需下载并缓存到本地;首次调用会触发下载。
    依赖已在 venv 安装:faster-whisper / av(PyAV,用于解码 mp3 等格式)。

    lightweight=True 时走轻量解码(关 temperature fallback),仅增量分片使用;默认 False
    保持定稿链路原有解码质量。
    """
    from faster_whisper import WhisperModel

    model_size = getattr(config, "ASR_MODEL_SIZE", None) or getattr(config, "ASR_MODEL", "base") or "base"
    device = getattr(config, "ASR_DEVICE", "cpu") or "cpu"
    compute_type = getattr(config, "ASR_COMPUTE_TYPE", "int8") or "int8"

    # 优先使用预先下载到本地的权重目录(完全离线,绝不走 HuggingFace Hub)
    local_dir = getattr(config, "ASR_LOCAL_MODEL_DIR", None) or ""
    if local_dir and os.path.isdir(local_dir) and os.path.exists(os.path.join(local_dir, "model.bin")):
        model_path = local_dir
        # 彻底禁止任何网络回退,确保离线运行
        os.environ["HF_HUB_OFFLINE"] = "1"
        os.environ["TRANSFORMERS_OFFLINE"] = "1"
        logger.info("使用本地权重目录加载 faster-whisper: %s (%s/%s)", model_path, device, compute_type)
    else:
        # 兜底:经 HF 镜像按需下载(默认 hf-mirror.com,可在环境变量覆盖)
        os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
        os.environ.setdefault("HF_HUB_DISABLE_PROXY", "1")
        os.environ.setdefault("no_proxy", f"hf-mirror.com,{os.environ.get('no_proxy', '')}")
        os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "600")
        os.environ.setdefault("HF_DOWNLOAD_TIMEOUT", "600")
        model_path = model_size
        logger.info("本地权重目录未配置/不存在,改为经 HF 镜像下载: %s (%s/%s)", model_path, device, compute_type)

    global _fw_model
    if _fw_model is None:
        _fw_model = WhisperModel(model_path, device=device, compute_type=compute_type)

    ext = (filename or "audio.mp3").rsplit(".", 1)[-1].lower() or "mp3"
    with tempfile.NamedTemporaryFile(suffix="." + ext, delete=False) as tf:
        tf.write(audio_bytes)
        tmp_path = tf.name

    # 打点:确认「音频是否真的送到了识别服务」,以及它有多长。
    # 采样率 16000Hz / 16bit / 单声道 => 32000 字节/秒,据此可反推录音时长;
    # 若 seconds 远小于用户实际说话时长,说明前端采集/上传时丢了数据。
    _log_received("audio", audio_bytes, ext, sample_rate_hint=16000)

    try:
        language = _normalize_language()
        kwargs = _decode_kwargs(lightweight=lightweight)
        segments, info = _fw_model.transcribe(
            tmp_path,
            language=language,
            initial_prompt=_effective_initial_prompt(for_chunk=lightweight),
            **kwargs,
        )
        # 单 temperature 解码时 faster-whisper 只用置信度指标决定是否重解码,
        # 不会丢弃低质量文本 —— 这里补上真正的分段级 + 文本级过滤。
        text, dropped = _filter_segments(segments)
        if dropped:
            logger.info("ASR 分段过滤: dropped=%d text_len=%d", dropped, len(text))

        # 打点:区分「音频是静音/被 VAD 过滤」与「识别器异常」。
        # · 识别非空        -> 正常
        # · 空 + 时长极短    -> 前端没送到有效音频
        # · 空 + 时长正常    -> 音频到了但被判定无语音(环境噪声小/音量低/语言不匹配)
        try:
            logger.info(
                "ASR 转写完成: duration=%.2fs lang=%s(%.2f) text_len=%d preview=%r",
                float(getattr(info, "duration", 0.0) or 0.0),
                getattr(info, "language", None),
                float(getattr(info, "language_probability", 0.0) or 0.0),
                len(text),
                text[:40],
            )
        except Exception:  # noqa: BLE001
            logger.info("ASR 转写完成: text_len=%d", len(text))
    finally:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
    return text


def _log_received(
    kind: str,
    payload: bytes,
    ext: str,
    *,
    sample_rate_hint: int | None = None,
) -> None:
    """
    记录"服务端实际收到了什么"。
    排查「无报错但没文字」时,这条日志是判断故障段落的分水岭:
      · 根本没有这条日志 -> 请求没到后端(域名/网络/路径/鉴权前就失败)
      · seconds 极小     -> 前端采集没拿到数据
      · seconds 正常     -> 后端收到音频,问题在解码/VAD/语言参数
    """
    size = len(payload)
    if ext in ("pcm", "raw") and sample_rate_hint:
        seconds = size / float(sample_rate_hint * 2)
    else:
        # mp3/wav 等容器无法按字节估算,只报大小
        seconds = -1.0
    rms = -1.0
    try:
        # 粗略能量估计:判断是不是一段"静音"(全 0 字节也是一种典型故障)
        import array

        if ext in ("pcm", "raw") and size >= 2:
            arr = array.array("h")
            arr.frombytes(payload[: size - (size % 2)])
            if len(arr):
                sq = sum((float(v) / 32768.0) ** 2 for v in arr[:: max(1, len(arr) // 2000)])
                rms = (sq / max(1, len(arr[:: max(1, len(arr) // 2000)]))) ** 0.5
    except Exception:  # noqa: BLE001
        rms = -1.0

    logger.info(
        "ASR 收到 %s: ext=%s bytes=%d approx_seconds=%.2f rms=%.4f",
        kind, ext, size, seconds, rms,
    )
    if seconds >= 0 and seconds < 0.3:
        logger.warning("ASR 音频过短(<0.3s),前端很可能没采集到数据")
    if rms >= 0 and rms < 0.005:
        logger.warning("ASR 音频能量接近静音(rms<0.005),可能被 VAD 判为无语音")
