@echo off
rem 中文 Windows 批处理: 使用系统默认代码页(GBK), 禁止 chcp 65001
cd /d "%~dp0"

echo ============================================
echo  医学问诊智能体 - 一键启动
echo  后端地址: http://127.0.0.1:8000
echo  接口文档: http://127.0.0.1:8000/docs
echo  小程序:   微信开发者工具导入 miniapp/dist/
echo ============================================
echo.

rem ---- 首次运行: 环境未安装时先自动安装 ----
if not exist ".venv\Scripts\python.exe" (
    echo [提示] 检测到首次运行, .venv 不存在, 先执行环境安装...
    echo.
    call install_env.bat
    if errorlevel 1 (
        echo [错误] 环境安装未完成, 请先解决上方问题后重新运行本脚本.
        pause
        exit /b 1
    )
)

rem ---- 启动前体检 + 自动修复 ----
".venv\Scripts\python.exe" check_env.py --fix
if errorlevel 1 (
    echo.
    echo [错误] 环境体检未通过, 请先解决上方 [FAIL] 项后重新运行本脚本.
    echo        详见 TROUBLESHOOTING.md, 或双击 一键体检.bat 自查.
    pause
    exit /b 1
)

rem ---- 延迟 3 秒自动打开接口文档(等服务就绪) ----
start "" /min cmd /c "timeout /t 3 >nul & start "" http://127.0.0.1:8000/docs"

echo.
echo [信息] 正在启动后端服务(关闭本窗口即停止服务)...
".venv\Scripts\python.exe" -m uvicorn app.main:create_app --factory --host 0.0.0.0 --port 8000

pause
