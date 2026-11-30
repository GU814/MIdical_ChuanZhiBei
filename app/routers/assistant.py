"""语音助手「小医」意图解析路由。

  POST /api/assistant/command   L2 意图解析(前端规则匹配不到时才调)

安全说明:
- 不加白名单,走全局 AuthMiddleware 的 Bearer 校验(get_current_user 二次兜底);
- 返回体里的 route 一律由服务端根据 INTENT_CATALOG 生成,不采用模型输出;
- 任何异常都返回 200 + fallback,前端不需要处理 4xx/5xx 分支,
  语音场景弹错误提示比"把话转给医生"体验差得多。
"""

import logging

from fastapi import APIRouter, Depends

from app.core.deps import get_current_user
from app.models.schemas import AssistantCommandRequest
from app.services import assistant_service

router = APIRouter(prefix="/api/assistant", tags=["语音助手"])
logger = logging.getLogger(__name__)


@router.post("/command")
async def command(req: AssistantCommandRequest, user_id: int = Depends(get_current_user)):
    """解析一句语音指令。

    请求: {"text":"打开我的病历","context":{"page":"pages/index/index","recent_intents":[]}}
    响应: {"intent","slots","confidence","route","reply","source","latency_ms"}
    """
    return await assistant_service.handle_command(user_id, req.text, req.context)


@router.get("/intents")
async def list_intents(user_id: int = Depends(get_current_user)):
    """返回意图目录(id/title/slots/route)。

    用途:前端启动时校验本地 intents.ts 与后端字典是否漂移(可选);
    也方便调试时确认某句话会被路由到哪。
    """
    return {
        "count": len(assistant_service.INTENT_CATALOG),
        "intents": [
            {"id": k, "title": v["title"], "slots": v["slots"], "route": v["route"]}
            for k, v in assistant_service.INTENT_CATALOG.items()
        ],
    }
