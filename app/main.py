"""
应用工厂 - 小程序后端 API 服务器

create_app() 组装:
- 中间件链(CORS → Logging → RateLimit → Auth → Audit)
- 业务路由(auth/consultation/records/share)
- 启动时执行数据库迁移

唯一运行形态:入口为 `uvicorn app.main:create_app --factory`(start-api.bat)。
"""

import html
import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

import config
from app.db.migrations import run_migrations
from app.middleware.audit import AuditMiddleware
from app.middleware.auth import AuthMiddleware
from app.middleware.logging import LoggingMiddleware
from app.middleware.rate_limit import RateLimitMiddleware
from app.routers import auth, consultation, records, share, location, subscribe, wxacode, multimodal, family, assistant, asr_ws, medication, tts

logger = logging.getLogger(__name__)


def create_app() -> FastAPI:
    app = FastAPI(
        title="医学问诊智能体 API",
        description="微信小程序后端 - 医学问诊/历史记录/分享",
        version="2.0.0",
        docs_url="/docs",
        redoc_url="/redoc",
    )
    # 由启动自检线程写入,/healthz 直接读缓存(探活不做实时网络探测)
    app.state.vision_status = {"ok": None, "reason": "checking"}

    # ---------- 启动时迁移 ----------
    @app.on_event("startup")
    def _startup():
        try:
            run_migrations()
            logger.info("数据库迁移完成")
        except Exception as e:
            logger.error(f"数据库迁移失败: {e}")

        # 语音助手 L2 模型预热(后台线程,不阻塞启动)。
        # Ollama 首次加载 3B 模型约 3s,恰好超过 ASSISTANT_LLM_TIMEOUT_MS,
        # 结果是"用户当天说的第一句话必然走兜底"——这类问题极难复现。
        # 这里提前把模型常驻起来,后续请求就稳定在 300~600ms。
        def _warmup_assistant():
            try:
                from app.services.assistant_service import warmup_l2_model

                warmup_l2_model()
            except Exception as e:  # 预热失败不影响服务可用性
                logger.warning(f"L2 模型预热失败(忽略): {e}")

        import threading

        threading.Thread(target=_warmup_assistant, daemon=True).start()

        # ---------- 多模态后端自检(后台,不阻塞启动) ----------
        # 现场常绕过 start-all.bat 直接起 uvicorn,此时 check_env.py --fix 不会执行,
        # Ollama 没被拉起时只表现为"图片识别 502"且日志毫无线索。
        # 这里一次性做:探测 -> 必要时自动拉起 -> 复检 -> 写 /healthz 状态 + 醒目日志。
        def _check_vision_backend():
            try:
                from app.services import vision_service

                st = vision_service.probe_vision_backend(timeout=2.0)
                if not config.VISION_ENABLED:
                    app.state.vision_status = {"ok": False, "reason": "disabled"}
                    return
                if st["local"] and not st["ok"] and vision_service.ensure_ollama_running():
                    st = vision_service.probe_vision_backend(timeout=2.0)

                vision_models = [m for m in st["models"] if vision_service.is_vision_model(m)]
                ok = bool(st["ok"] and (not st["local"] or vision_models))
                app.state.vision_status = {
                    "ok": ok,
                    "backend": "ollama" if st["local"] else "openai-compatible",
                    "service_reachable": st["ok"],
                    "configured_model": config.VISION_MODEL,
                    "vision_models": vision_models,
                    "error": "" if ok else (st["error"] or "未安装多模态模型"),
                }
                if not ok:
                    fix = (
                        vision_service.OLLAMA_START_HINT.format(base=config.VISION_API_BASE_URL)
                        if not st["ok"]
                        else f"ollama pull {config.VISION_MODEL}"
                    )
                    logger.warning(
                        "图片识别不可用(base=%s): %s | 修复: %s",
                        config.VISION_API_BASE_URL,
                        "模型服务未启动" if not st["ok"] else "未安装多模态模型",
                        fix,
                    )
                else:
                    logger.info("图片识别就绪: 模型 %s", config.VISION_MODEL)
            except Exception as e:
                logger.warning(f"图片识别自检失败(忽略): {e}")
                app.state.vision_status = {"ok": False, "reason": f"自检异常: {e}"}

        threading.Thread(target=_check_vision_backend, daemon=True).start()

        # 用药提醒调度(守护线程):周期推进到期的服药提醒。
        # 关闭 MEDICATION_REMINDER_ENABLED 后不启动;启动失败不影响服务其它能力,
        # 「今日待办/打卡/记录」不依赖它,仍完全可用。
        try:
            from app.services import medication_scheduler

            medication_scheduler.start()
        except Exception as e:  # 调度失败绝不能让服务起不来
            logger.warning(f"用药提醒调度启动失败(忽略): {e}")

    # ---------- 中间件(注册顺序即生效顺序,后注册先执行外层) ----------
    # CORS 最外层
    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # 执行顺序: CORS -> Logging -> RateLimit -> Auth -> Audit -> 路由
    app.add_middleware(AuditMiddleware)
    app.add_middleware(AuthMiddleware)
    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(LoggingMiddleware)

    # ---------- 根路径跳转(API 模式无网页首页,引导到接口文档) ----------
    @app.get("/", include_in_schema=False)
    async def root():
        from fastapi.responses import RedirectResponse
        return RedirectResponse(url="/docs")

    # ---------- 健康检查 ----------
    @app.get("/healthz", tags=["运维"])
    async def healthz():
        # vision 由启动自检线程写入缓存,探活本身不做网络请求
        return {
            "status": "ok",
            "mode": "miniapp-api",
            "vision": getattr(app.state, "vision_status", {"ok": None, "reason": "checking"}),
        }

    # ---------- 邀请绑定确认页(本地兜底二维码扫出来的页面) ----------
    # 仅在未配置 WX_APPID/WX_SECRET、拿不到微信官方小程序码时用到:
    # 兜底码编码 "{PUBLIC_BASE_URL}/invite?token=xxx",手机扫码后打开本页,
    # 展示绑定确认信息(邀请人/成员称呼/关系/绑定状态),而不是只看到一串裸 token。
    # 真实绑定动作仍需在小程序「家庭成员」页完成(扫官方码或凭口令接受邀请)。
    @app.get("/invite", include_in_schema=False)
    async def invite_landing(token: str = ""):
        from app.db import repositories as repos

        esc = lambda s: html.escape(str(s or ""))

        # ---- 凭 token 反查绑定信息:邀请人、成员称呼、关系、绑定状态 ----
        member = repos.get_family_member_by_token(token) if token else None
        inviter = repos.get_user(member["user_id"]) if member else None

        inviter_name = esc((inviter or {}).get("nickname") or "您的家人")
        member_name = esc((member or {}).get("member_name") or "")
        relationship = esc((member or {}).get("relationship") or "")
        rel_text = f"（{relationship}）" if relationship else ""
        bound_at = esc(member.get("bound_at")) if member else ""
        wx_nick = esc(member.get("wx_nickname")) if member else ""

        if not token:
            status_html = '<div class="st st-err">⚠️ 链接缺少邀请口令,请重新扫码</div>'
            info_html = ""
        elif not member:
            status_html = '<div class="st st-err">⚠️ 邀请无效或已被移除(口令不存在或已过期)</div>'
            info_html = ""
        elif member.get("invite_status") == "bound":
            status_html = (
                '<div class="st st-ok">✅ 该邀请已完成绑定</div>'
                f'<div class="kv"><span>绑定时间</span><b>{bound_at or "未知"}</b></div>'
                f'<div class="kv"><span>绑定微信</span><b>{wx_nick or "未提供昵称"}</b></div>'
            )
            info_html = ""
        else:
            status_html = '<div class="st st-pending">⏳ 待绑定 —— 等待您接受邀请</div>'
            info_html = (
                f'<div class="kv"><span>邀请人</span><b>{inviter_name}</b></div>'
                f'<div class="kv"><span>您的称呼</span><b>{member_name or "家庭成员"}{rel_text}</b></div>'
                '<div class="tip">接受绑定后,邀请人遇到紧急情况时可向您推送提醒;'
                '您也可在获得授权时查看其健康状态摘要。</div>'
            )

        # 待绑定状态才展示口令与复制按钮(已绑定/无效则不重复引导)
        if member and member.get("invite_status") != "bound":
            copy_js = (
                "navigator.clipboard&&navigator.clipboard.writeText("
                "document.getElementById('t').innerText);this.innerText='已复制口令'"
            )
            token_html = (
                '<div class="tip">这是本地兜底二维码(非微信官方小程序码),'
                '扫码无法直接唤起小程序。请复制下面的邀请口令,'
                '打开小程序「家庭成员」页,在邀请横幅中点击「接受邀请」完成绑定。</div>'
                f'<div class="token" id="t">{esc(token)}</div>'
                f'<button onclick="{copy_js}">复制邀请口令</button>'
            )
        else:
            token_html = ""

        return HTMLResponse(f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>家庭成员绑定邀请</title>
<style>
 body{{font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;
 background:#f5f7fa;margin:0;padding:24px;color:#1d2129}}
 .card{{background:#fff;border-radius:12px;padding:20px;box-shadow:0 2px 12px rgba(0,0,0,.06)}}
 h2{{margin:0 0 12px;font-size:19px}}
 .st{{border-radius:8px;padding:10px 12px;font-size:15px;font-weight:600;margin:12px 0}}
 .st-pending{{background:#fff7e8;color:#d25f00}}
 .st-ok{{background:#e8ffea;color:#00b42c}}
 .st-err{{background:#ffece8;color:#f53f3f}}
 .kv{{display:flex;justify-content:space-between;font-size:14px;
 padding:10px 2px;border-bottom:1px solid #f2f3f5}}
 .kv span{{color:#86909c}} .kv b{{font-weight:600}}
 .token{{font-family:ui-monospace,Menlo,Consolas,monospace;font-size:20px;letter-spacing:1px;
 background:#f2f3f5;border-radius:8px;padding:14px;text-align:center;margin:16px 0;word-break:break-all}}
 .tip{{font-size:13px;color:#86909c;line-height:1.7;margin-top:10px}}
 button{{width:100%;border:0;border-radius:8px;background:#165dff;color:#fff;
 font-size:16px;padding:12px;margin-top:8px}}
</style></head><body><div class="card">
<h2>🏠 家庭成员绑定邀请</h2>
{status_html}
{info_html}
{token_html}
<div class="tip">如需扫码直达小程序自动绑定,请在后端 .env 配置有效的
<strong>WX_APPID / WX_SECRET</strong> 并确保小程序已发布线上版本,届时将生成微信官方小程序码。</div>
</div></body></html>""")

    # ---------- 业务路由 ----------
    app.include_router(auth.router)
    app.include_router(consultation.router)
    app.include_router(records.router)
    app.include_router(share.router)
    app.include_router(location.router)
    app.include_router(subscribe.router)
    app.include_router(wxacode.router)
    app.include_router(multimodal.router)
    # 语音播报(讯飞在线合成):POST /api/tts,失败时前端降级为文字
    app.include_router(tts.router)
    app.include_router(family.router)
    app.include_router(assistant.router)
    # 用药管理(方案/待办/打卡/记录/提醒)
    app.include_router(medication.router)
    # /ws/asr/live 实时语音识别(WebSocket 端点,不经过 HTTP 中间件链)
    app.include_router(asr_ws.router)

    # ---------- 静态资源(可选,供分享落地页等) ----------
    import os
    static_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static")
    if os.path.isdir(static_dir):
        app.mount("/static", StaticFiles(directory=static_dir), name="static")

    logger.info("小程序 API 应用创建完成")
    return app
