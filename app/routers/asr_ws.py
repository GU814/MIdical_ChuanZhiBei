"""
实时语音识别 WebSocket 端点(/ws/asr/live)
==========================================

小程序"边说边出字"的主链路:RecorderManager(format=PCM)的每一帧
经本端点透传给讯飞听写,增量结果实时推回,定稿文本再由前端送入问诊流程。

协议(与前端 services/asrXfyunLive.ts 约定):
- 上行(客户端 → 服务端):
    · 二进制帧:裸 PCM(16k/16bit/单声道,无文件头)
    · 文本帧 JSON:{"type":"stop"} 结束并定稿 / {"type":"cancel"} 取消丢弃
- 下行(服务端 → 客户端,均为文本 JSON):
    · {"type":"ready"}                       握手完成,可以开始发音频
    · {"type":"interim","text":"..."}        增量文本(边说边出字,直接覆盖展示)
    · {"type":"final","text":"..."}          定稿文本(每连接最多一次,之后连接关闭)
      auto_stop=true 表示因讯飞 60s 会话上限被后台主动定稿(前端提示"已达最长时长")
    · {"type":"error","code":..,"message":".."}  错误(前端据此降级本地 whisper 链路)

说明:鉴权中间件只作用于 HTTP,WebSocket 直达本端点;
上线前需在小程序后台配置 wss:// 合法域名,开发者工具可勾选"不校验合法域名"。
"""

import json
import logging

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

import config
from app.services.xfyun_asr import IatStreamSession, XfyunError

logger = logging.getLogger(__name__)

router = APIRouter()


@router.websocket("/ws/asr/live")
async def asr_live(ws: WebSocket):
    await ws.accept()

    # 密钥未配置:立刻告知,别等用户说完一句才发现(前端可直接降级或提示)
    if not (config.XF_APPID and config.XF_API_KEY and config.XF_API_SECRET):
        await ws.send_json({
            "type": "error",
            "code": -1,
            "message": "服务端未配置讯飞密钥(XF_APPID/XF_API_KEY/XF_API_SECRET)",
        })
        await ws.close()
        return

    session: IatStreamSession | None = None
    try:
        await ws.send_json({"type": "ready"})

        while True:
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break

            pcm = msg.get("bytes")
            text_msg = msg.get("text")

            # ---- 音频帧:懒启动会话(第一帧才连讯飞,减少空连接) ----
            if pcm:
                if session is None:
                    session = IatStreamSession()
                    await session.start()
                interim = await session.feed(pcm)
                # 结果比喂入滞后一拍:空增量不推送,避免前端"边说边出字"闪烁清空
                if interim:
                    await ws.send_json({"type": "interim", "text": interim})
                # 讯飞单会话 60s 硬上限:接近时后台主动定稿,防服务端掐断丢尾字
                if session.near_limit:
                    final = await session.finish()
                    await ws.send_json({"type": "final", "text": final, "auto_stop": True})
                    break

            # ---- 控制消息 ----
            elif text_msg:
                try:
                    cmd = json.loads(text_msg)
                except json.JSONDecodeError:
                    continue
                ctype = cmd.get("type")
                if ctype == "stop":
                    # 用户主动停止:定稿。没说过话(session 为 None)也回空 final,
                    # 前端统一给"没有识别到内容"提示,避免静默结束。
                    final = await session.finish() if session else ""
                    await ws.send_json({"type": "final", "text": final})
                    break
                if ctype == "cancel":
                    break  # 取消:直接丢弃(session.abort 在 finally 统一做)

    except XfyunError as e:
        # 讯飞侧错误(签名/配额/连接失败等):透传给前端,由前端决定降级
        logger.warning("实时识别讯飞错误: %s", e)
        await ws.send_json({"type": "error", "code": e.code, "message": str(e)})
    except WebSocketDisconnect:
        pass
    except Exception as e:  # noqa: BLE001
        logger.exception("实时识别会话异常")
        try:
            await ws.send_json({"type": "error", "code": -1, "message": f"识别服务异常: {e}"})
        except Exception:  # noqa: BLE001
            pass
    finally:
        if session:
            await session.abort()
        try:
            await ws.close()
        except Exception:  # noqa: BLE001
            pass
