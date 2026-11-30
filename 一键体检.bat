@echo off
rem 中文 Windows 批处理: 使用系统默认代码页(GBK), 禁止 chcp 65001
cd /d "%~dp0"

echo ============================================
echo  医学问诊智能体 - 环境体检
echo ============================================
echo.

if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" check_env.py %*
) else (
    echo [提示] 尚未安装运行环境, 先用系统 Python 做基础体检:
    echo        完整安装请先运行 install_env.bat
    echo.
    python check_env.py %*
)

echo.
pause
