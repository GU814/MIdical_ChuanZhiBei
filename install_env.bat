@echo off
rem 中文 Windows 批处理: 使用系统默认代码页(GBK), 禁止 chcp 65001 (UTF-8 多字节会导致解析错位)
cd /d "%~dp0"

echo ============================================
echo  医学问诊智能体 - 一键环境安装
echo  流程: 虚拟环境 - 依赖 - .env密钥 - Ollama模型 - 数据库
echo ============================================
echo.

where python >nul 2>nul
if %errorlevel% neq 0 (
    echo [错误] 未找到 Python, 请先安装 Python 3.9+ 并勾选 Add to PATH
    echo        下载地址: https://www.python.org/downloads/
    pause
    exit /b 1
)

python install_env.py %*
set "INSTALL_RC=%errorlevel%"

echo.
echo ============================================
if "%INSTALL_RC%"=="0" (
    echo  如上全部显示 [OK] 即安装完成
    echo  下一步: 双击 start-all.bat 一键启动
) else (
    echo  [警告] 安装返回码 %INSTALL_RC%, 部分步骤可能未完成。
    echo         请查看上方输出, 或双击 一键体检.bat 自查。
)
echo ============================================
pause
exit /b %INSTALL_RC%
