"""
讯飞语音听写(流式版)WebAPI 接入层
===================================

提供两种用法:
1. IatStreamSession —— 实时流式会话(小程序"边说边出字"主链路):
   配合 /ws/asr/live 端点:feed() 逐帧喂 PCM,finish() 定稿。
2. transcribe_sync() —— 整段一次性转写(POST /api/asr,ASR_BACKEND=xfyun):
   音频统一转 16k/16bit/单声道 PCM 后灌入单条会话,拿定稿文本。

协议要点(必须严格遵守,否则握手即失败):
- 鉴权:HMAC-SHA256 签名拼进 URL(authorization/date/host 三个 query 参数)
- 首帧带 common(app_id)+ business(语言/领域/口音/dwa),status=0
- 音频按 1280 字节/帧(16k*16bit*单声道=32000B/s,恰 40ms)base64 后发送
- 尾帧 {"data":{"status":2}}
- 单条会话音频总时长 ≤60s(与小程序 MAX_RECORD_MS=60000 对齐)
- 开 wpgs 动态修正后,结果段带 pgs 标记:apd=追加 / rpl=按 rg 区间替换(边说边改字)

错误处理:讯飞 code!=0 或连接失败抛 XfyunError,
由上层决定降级(本地 faster-whisper)还是透传给前端。
"""

import asyncio
import base64
import hashlib
import hmac
import io
import json
import logging
from datetime import datetime, timezone
from email.utils import format_datetime
from urllib.parse import quote, urlparse

import websockets
from websockets.exceptions import ConnectionClosed

import config

logger = logging.getLogger(__name__)

# 16kHz * 16bit * 单声道 = 32000 B/s;1280B 恰好 40ms,是讯飞推荐的帧大小
FRAME_BYTES = 1280


class XfyunError(RuntimeError):
    """讯飞侧错误(code!=0 或连接失败);code 为讯飞错误码,本地异常为 -1"""

    def __init__(self, message: str, code: int = -1):
        super().__init__(f"[讯飞{code}] {message}")
        self.code = code


def _check_credentials() -> None:
    if not (config.XF_APPID and config.XF_API_KEY and config.XF_API_SECRET):
        raise XfyunError(
            "服务端未配置讯飞密钥,请在 .env 填写 XF_APPID/XF_API_KEY/XF_API_SECRET", code=-1
        )


def build_auth_url() -> str:
    """
    组装带鉴权签名的 WebSocket URL。

    签名串: host + date + request-line 三行,HMAC-SHA256 后 base64,
    再与 api_key/algorithm/headers 一起拼成 authorization(整体再 base64)。
    host/path 自动从 XF_IAT_URL 解析,换域名不用改两处。
    """
    _check_credentials()
    url = config.XF_IAT_URL
    parsed = urlparse(url)
    host = parsed.hostname or "iat-api.xfyun.cn"
    path = parsed.path or "/v2/iat"

    date = format_datetime(datetime.now(timezone.utc), usegmt=True)
    signature_origin = f"host: {host}\ndate: {date}\nGET {path} HTTP/1.1"
    signature = base64.b64encode(
        hmac.new(
            config.XF_API_SECRET.encode("utf-8"),
            signature_origin.encode("utf-8"),
            hashlib.sha256,
        ).digest()
    ).decode("ascii")

    authorization_origin = (
        f'api_key="{config.XF_API_KEY}", algorithm="hmac-sha256", '
        f'headers="host date request-line", signature="{signature}"'
    )
    authorization = base64.b64encode(authorization_origin.encode("utf-8")).decode("ascii")
    return f"{url}?authorization={quote(authorization)}&date={quote(date)}&host={quote(host)}"


class IatStreamSession:
    """
    单条讯飞听写会话(对应一次 ≤60s 的说话)。

    生命周期: start() -> feed(pcm)*N -> finish() 或 abort() -> close()(内部自动)
    并发模型: 全 async;接收循环跑在独立 task 里,
              feed 只管发送,finish 等 _final_event 给出定稿。

    与小程序 LiveAsr 的约定对齐:
      - finish 永远返回"已识别到的最好结果"(超时/断连不抛错,返回累积文本);
      - 讯飞侧明确报错(code!=0)才抛 XfyunError,由上层决定降级。
    """

    def __init__(self, *, accent: str | None = None, sample_rate: int = 16000):
        self._accent = (accent or getattr(config, "XF_ACCENT", "mandarin") or "mandarin").strip()
        self._sample_rate = sample_rate
        self._ws = None
        self._recv_task: asyncio.Task | None = None
        self._first_sent = False
        self._segments: dict[int, str] = {}  # sn -> 段文本(定稿=按 sn 排序拼接)
        self._final_text = ""
        self._final_event = asyncio.Event()
        self._error: XfyunError | None = None
        self._closed = False
        self._bytes_fed = 0

    # ------------------------------------------------------------------ 属性

    @property
    def text(self) -> str:
        """当前累积文本(实时链路把它当增量结果推给前端)"""
        if self._final_text:
            return self._final_text
        return "".join(self._segments[k] for k in sorted(self._segments))

    @property
    def near_limit(self) -> bool:
        """是否接近讯飞单会话 60s 上限(提前 2s 主动定稿,防服务端掐断丢尾字)"""
        guard = max(10, int(getattr(config, "XF_MAX_SESSION_SECONDS", 60))) - 2
        return self._bytes_fed >= guard * self._sample_rate * 2

    # ------------------------------------------------------------------ 生命周期

    async def start(self) -> None:
        _check_credentials()
        try:
            self._ws = await websockets.connect(
                build_auth_url(),
                open_timeout=10,
                # 讯飞会话上限 60s,这里留足余量,避免长会话被客户端先掐断
                close_timeout=3,
            )
        except Exception as e:
            raise XfyunError(f"连接讯飞失败: {e}") from e
        self._recv_task = asyncio.create_task(self._recv_loop())

    async def feed(self, pcm: bytes) -> str:
        """喂一段裸 PCM(16k/16bit/单声道),返回当前累积文本"""
        if self._closed:
            return self.text
        if self._error:
            raise self._error
        if not pcm:
            return self.text
        self._bytes_fed += len(pcm)
        interval = max(0, int(getattr(config, "XF_SEND_INTERVAL_MS", 0) or 0)) / 1000.0
        for i in range(0, len(pcm), FRAME_BYTES):
            chunk = pcm[i:i + FRAME_BYTES]
            status = 0 if not self._first_sent else 1
            await self._send_frame(chunk, status)
            self._first_sent = True
            if interval:
                await asyncio.sleep(interval)
        return self.text

    async def finish(self, timeout: float | None = None) -> str:
        """发送尾帧并等待定稿文本。超时/断连不抛错,返回已识别内容(不丢用户的话)。"""
        timeout = timeout or float(getattr(config, "XF_FINAL_TIMEOUT", 8))
        if self._closed:
            return self.text
        if self._error:
            raise self._error
        try:
            # 一个字都没说过也要让服务端正常收尾(空首帧+尾帧)
            if not self._first_sent:
                await self._send_frame(b"", 0)
                self._first_sent = True
            await self._ws.send(json.dumps({"data": {"status": 2}}))
        except XfyunError:
            raise
        except Exception as e:
            if self._final_event.is_set():
                return self.text
            raise XfyunError(f"发送结束帧失败: {e}") from e

        if self._error:
            raise self._error
        try:
            await asyncio.wait_for(self._final_event.wait(), timeout)
        except asyncio.TimeoutError:
            logger.warning("等待讯飞定稿超时(%.1fs),返回已识别内容", timeout)
        return self.text

    async def abort(self) -> None:
        """中途取消:停接收循环、断连接,已识别内容直接丢弃"""
        self._closed = True
        if self._recv_task:
            self._recv_task.cancel()
        if self._ws:
            try:
                await self._ws.close()
            except Exception:  # noqa: BLE001
                pass

    async def close(self) -> None:
        """释放资源;异常全部吞掉(调用方已拿到结果或错误)"""
        await self.abort()

    # ------------------------------------------------------------------ 内部实现

    async def _send_frame(self, chunk: bytes, status: int) -> None:
        fmt = f"audio/L16;rate={self._sample_rate}"
        data = {
            "status": status,
            "format": fmt,
            "encoding": "raw",
            "audio": base64.b64encode(chunk).decode("ascii"),
        }
        if status == 0:
            business = {
                "language": "zh_cn",
                "domain": "iat",
                "accent": self._accent,
            }
            # wpgs=动态修正(边说边改字);关闭则纯追加
            if getattr(config, "XF_WPGS", True):
                business["dwa"] = "wpgs"
            payload = {
                "common": {"app_id": config.XF_APPID},
                "business": business,
                "data": data,
            }
        else:
            payload = {"data": data}
        try:
            await self._ws.send(json.dumps(payload))
        except ConnectionClosed as e:
            if self._final_event.is_set():
                return
            raise XfyunError(f"发送音频帧时连接已关闭: {e}") from e

    async def _recv_loop(self) -> None:
        """
        接收循环:解析增量结果并维护 _segments;收到 status==2(最终)后置事件。
        任何异常都要放行 _final_event,否则 finish() 会永远挂起。
        """
        try:
            async for message in self._ws:
                payload = json.loads(message)
                code = payload.get("code", 0)
                if code != 0:
                    self._error = XfyunError(payload.get("message", "未知错误"), code=code)
                    logger.error("讯飞返回错误 code=%s message=%s sid=%s",
                                 code, payload.get("message"), payload.get("sid"))
                    break
                data = payload.get("data") or {}
                result = data.get("result")
                if result:
                    self._merge_result(result)
                if data.get("status") == 2:
                    self._final_text = self.text
                    break
        except asyncio.CancelledError:
            raise
        except ConnectionClosed as e:
            if not self._final_event.is_set():
                self._error = self._error or XfyunError(f"讯飞连接关闭: {e}")
        except Exception as e:  # noqa: BLE001
            if not self._final_event.is_set():
                self._error = XfyunError(f"接收讯飞结果异常: {e}")
        finally:
            self._final_event.set()

    def _merge_result(self, result: dict | str) -> None:
        """
        合并一个结果段到 _segments。

        v2 的 result 直接是对象(个别网关版本是转义字符串,做一次兼容解析):
          - 段内文本: ws[].cw[].w 逐个拼接
          - pgs="apd": 追加,直接按 sn 存
          - pgs="rpl": 动态修正,删除 rg=[start,end) 区间内旧段后按 sn 存
        """
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except (json.JSONDecodeError, TypeError):
                return
        sn = result.get("sn")
        if sn is None:
            return
        text = ""
        for ws in result.get("ws") or []:
            for cw in ws.get("cw") or []:
                text += cw.get("w", "") or ""
        if not text:
            return
        if result.get("pgs") == "rpl":
            start, end = (result.get("rg") or [0, 0])[:2]
            for s in [s for s in self._segments if start <= s < end]:
                del self._segments[s]
        self._segments[sn] = text


# ---------------------------------------------------------------------------
# 整段一次性转写(POST /api/asr,ASR_BACKEND=xfyun)
# ---------------------------------------------------------------------------

def decode_to_pcm16k(audio: bytes, ext: str | None) -> bytes:
    """
    任意支持格式(m4a/mp3/wav/amr)→ 16k/16bit/单声道 裸 PCM。

    讯飞 iat 只接受 16k(或 8k)16bit 单声道 PCM;小程序实时链路直出裸 PCM
    无需本函数,这里服务"整段上传"路径(对应时序图第②步:转格式)。
    用 PyAV(已随 faster-whisper 安装)解码+重采样,不依赖系统 ffmpeg。
    """
    ext = (ext or "").lower().lstrip(".")
    if ext in ("pcm", "raw", ""):
        # 视为已是裸 PCM(RecorderManager format=PCM 直出;上游 transcribe 已补过 WAV 头,
        # 能走到这里的 pcm 说明是 chunk 之外的直传场景)
        return audio
    import av

    out = bytearray()
    resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
    with av.open(io.BytesIO(audio)) as container:
        for frame in container.decode(audio=0):
            resampled = resampler.resample(frame)
            for rf in resampled or []:
                out += bytes(rf.planes[0])
        # 冲刷重采样器里缓存的尾巴(失败不影响主流程)
        try:
            for rf in resampler.resample(None) or []:
                out += bytes(rf.planes[0])
        except Exception:  # noqa: BLE001
            pass
    return bytes(out)


async def transcribe_async(audio: bytes, filename: str | None = None) -> str:
    """整段音频 → 定稿文本(单条讯飞会话,≤60s)。方言/热词后处理由 asr_service 统一做。"""
    ext = (filename or "").rsplit(".", 1)[-1].lower() if filename else ""
    pcm = decode_to_pcm16k(audio, ext)
    if not pcm or not pcm.strip(b"\x00"):
        raise ValueError("音频内容为空或全静音")

    session = IatStreamSession()
    try:
        await session.start()
        await session.feed(pcm)
        return await session.finish()
    finally:
        await session.close()


def transcribe_sync(audio: bytes, filename: str | None = None) -> str:
    """
    同步包装:供 asr_service.transcribe 在线程池(asyncio.to_thread)里调用。
    工作线程内没有事件循环,asyncio.run 在这里是安全的。
    """
    return asyncio.run(transcribe_async(audio, filename))
