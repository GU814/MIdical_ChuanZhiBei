@echo off
rem 中文 Windows 批处理: 使用系统默认代码页(GBK), 禁止 chcp 65001
cd /d "%~dp0"

echo ============================================
echo  医学问诊智能体 - 小程序后端 API
echo  地址: http://127.0.0.1:8000
echo  健康检查: http://127.0.0.1:8000/healthz
echo  接口文档: http://127.0.0.1:8000/docs
echo ============================================
echo.
echo 未配置 WX_APPID/WX_SECRET 时, 登录走 dev 模拟 openid, 可本地联调.
echo 关闭此窗口即停止服务.
echo.

rem --host 0.0.0.0: 同时监听局域网网卡, 供手机真机联调(127.0.0.1 仍可正常访问)
".venv\Scripts\python.exe" -m uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000

pause
