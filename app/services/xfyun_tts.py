"""
讯飞在线语音合成(流式版)WebAPI 接入层
===================================

用途:把问诊回复文本合成 mp3,供小程序 InnerAudioContext 播放。
第一阶段只做「整段文本一次送入 -> 流式收集音频分片 -> 聚合成完整 mp3」,
不做超拟人的双向分段输入/服务端取消 —— 半双工打断在客户端 stop() 即可。

协议要点(与 xfyun_asr.py 同构,不要改动签名规则):
- 鉴权:HMAC-SHA256 签名拼进 URL(host/date/authorization),date 为 GMT/RFC1123,
  超过 300s 偏差会被拒;host/path 自动从 config.XF_TTS_URL 解析。
- 请求:aue=lame 必须同时传 sfl=1(开启流式返回);text 走 base64(UTF8)。
- 文本长度:讯飞硬限 base64 前 <8000 字节(约 2000 汉字);本项目默认更保守
  (XF_TTS_MAX_TEXT_BYTES=2000),避免单段音频过长与费用失控。
- 响应:data.audio 为 base64 音频分片,data.status=2 表示全部返回完毕。

错误处理:讯飞 code!=0 或连接异常抛 XfyunTtsError;上层路由按 code 映射为
可读提示(未授权/额度不足/并发超限/文本超长/超时),并保留文字展示作为降级。

合规提示:在线合成不带 AIGC 元数据水印,显式标识由小程序界面常驻提示承担
(见 voiceConsult 页面的「AI 生成语音」标识);隐式标识需换超拟人合成并开
implicit_watermark,列入第二阶段。
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
from datetime import datetime, timezone
from email.utils import format_datetime
from urllib.parse import quote, urlparse

import websockets
from websockets.exceptions import ConnectionClosed

import config

logger = logging.getLogger(__name__)


class XfyunTtsError(RuntimeError):
    """讯飞侧错误(code!=0 或连接失败);code 为讯飞错误码,本地异常为 -1"""

    def __init__(self, message: str, code: int = -1):
        super().__init__(f"[讯飞TTS {code}] {message}")
        self.message = message
        self.code = code


# 讯飞返回码 -> 用户可读提示(只提示可操作的结论,不暴露内部细节)
ERROR_HINTS = {
    -1: "语音合成服务暂不可用,请稍后重试",
    10005: "语音合成未授权,请检查讯飞应用是否开通「在线语音合成」",
    10006: "语音合成参数错误,请稍后重试",
    10007: "语音合成参数无效,请稍后重试",
    10010: "语音合成授权不足,请在讯飞控制台提交工单",
    10019: "语音合成会话超时,请重试",
    10109: "播报内容过长,已改为文字显示",
    10110: "语音合成授权不足,请在讯飞控制台提交工单",
    10160: "语音合成请求格式错误,请重试",
    10161: "语音合成文本编码错误,请重试",
    10163: "语音合成参数校验失败,请重试",
    10200: "语音合成读取超时,请检查网络后重试",
    11200: "语音合成功能未授权或额度已用完,请检查讯飞控制台",
    11201: "语音合成调用次数超限,请稍后再试",
    11202: "语音合成请求过于频繁,请稍后再试",
    11203: "语音合成并发已满,请稍后再试",
    99999: "语音合成连接中断,请重试",
}


def hint_for(exc: XfyunTtsError) -> str:
    """给前端的友好提示:优先用映射表,未知码保留原始 message"""
    return ERROR_HINTS.get(exc.code, f"语音合成失败:{exc.message}")


def _check_credentials() -> None:
    if not (config.XF_APPID and config.XF_API_KEY and config.XF_API_SECRET):
        raise XfyunTtsError(
            "服务端未配置讯飞密钥,请在 .env 填写 XF_APPID/XF_API_KEY/XF_API_SECRET"
        )


def build_tts_auth_url() -> str:
    """组装带签名的 TTS WebSocket URL(与 xfyun_asr.build_auth_url 同规则,只是目标不同)"""
    _check_credentials()
    url = config.XF_TTS_URL
    parsed = urlparse(url)
    host = parsed.hostname or "tts-api.xfyun.cn"
    path = parsed.path or "/v2/tts"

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


def validate_text(text: str | None) -> str:
    """清洗并校验待合成文本,超长抛 XfyunTtsError(10109 语义)"""
    cleaned = (text or "").strip()
    if not cleaned:
        raise ValueError("播报内容为空")
    # 控制字符会导致讯飞 10163;换行保留(引擎按句切分),其余不可见字符剔除
    cleaned = "".join(ch for ch in cleaned if ch in "\n\r\t" or ord(ch) >= 32)
    if not cleaned.strip():
        raise ValueError("播报内容为空")

    max_bytes = int(getattr(config, "XF_TTS_MAX_TEXT_BYTES", 2000) or 2000)
    raw = cleaned.encode("utf-8")
    if len(raw) >= max_bytes:
        raise XfyunTtsError(
            f"播报内容超过 {max_bytes} 字节上限,请缩短回复文本", code=10109
        )
    # 讯飞硬限 8000 字节,留足 base64 膨胀与协议余量
    if len(raw) >= 7800:
        raise XfyunTtsError("播报内容超过讯飞 8000 字节硬限", code=10109)
    return cleaned


class TtsSession:
    """
    单条讯飞合成会话(一次文本 -> 一个完整 mp3)。

    生命周期: start() -> synthesize(text) -> close()；
    异常或客户端打断时 abort() 立即断连,避免继续占用并发额度。
    """

    def __init__(self):
        self._ws = None
        self._closed = False

    async def start(self) -> None:
        _check_credentials()
        try:
            self._ws = await websockets.connect(
                build_tts_auth_url(),
                open_timeout=10,
                close_timeout=3,
                max_size=None,
            )
        except Exception as e:  # noqa: BLE001
            raise XfyunTtsError(f"连接讯飞合成服务失败: {e}") from e

    async def synthesize(self, text: str) -> bytes:
        """发送一次完整文本并收集音频分片;超时/断连抛 XfyunTtsError"""
        if self._ws is None:
            raise XfyunTtsError("合成会话尚未建立")
        cleaned = validate_text(text)
        payload = {
            "common": {"app_id": config.XF_APPID, "uid": "voice_consult"},
            "business": {
                "aue": getattr(config, "XF_TTS_AUE", "lame"),
                "sfl": 1,  # aue=lame 必传,否则无法流式返回 mp3
                "auf": getattr(config, "XF_TTS_AUF", "audio/L16;rate=16000"),
                "vcn": getattr(config, "XF_TTS_VCN", "x4_xiaoyan"),
                "speed": int(getattr(config, "XF_TTS_SPEED", 50)),
                "volume": int(getattr(config, "XF_TTS_VOLUME", 50)),
                "pitch": int(getattr(config, "XF_TTS_PITCH", 50)),
                "tte": "utf8",
            },
            "data": {
                "status": 2,
                "text": base64.b64encode(cleaned.encode("utf-8")).decode("ascii"),
            },
        }
        try:
            await self._ws.send(json.dumps(payload))
            audio = bytearray()
            timeout = float(getattr(config, "XF_TTS_TIMEOUT", 20))
            while True:
                message = await asyncio.wait_for(self._ws.recv(), timeout)
                resp = json.loads(message)
                code = resp.get("code", 0)
                if code != 0:
                    raise XfyunTtsError(resp.get("message", "未知错误"), code=code)
                data = resp.get("data") or {}
                chunk = data.get("audio")
                if chunk:
                    audio += base64.b64decode(chunk)
                if data.get("status") == 2:
                    break
            if not audio:
                raise XfyunTtsError("合成结果为空")
            return bytes(audio)
        except asyncio.TimeoutError as e:
            raise XfyunTtsError("合成超时,请检查网络后重试", code=10200) from e
        except XfyunTtsError:
            raise
        except ConnectionClosed as e:
            raise XfyunTtsError(f"讯飞连接已关闭: {e}", code=99999) from e
        except Exception as e:  # noqa: BLE001
            raise XfyunTtsError(f"合成异常: {e}") from e

    async def abort(self) -> None:
        self._closed = True
        if self._ws:
            try:
                await self._ws.close()
            except Exception:  # noqa: BLE001
                pass

    async def close(self) -> None:
        await self.abort()


async def synthesize_async(text: str) -> bytes:
    """异步合成整段文本 -> mp3 bytes"""
    cleaned = validate_text(text)
    session = TtsSession()
    try:
        await session.start()
        return await session.synthesize(cleaned)
    finally:
        await session.close()


def synthesize_sync(text: str) -> bytes:
    """同步包装:供路由在线程池(asyncio.to_thread)里调用,避免阻塞事件循环"""
    return asyncio.run(synthesize_async(text))
