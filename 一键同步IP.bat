@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

echo ==========================================
echo  知况晓医 - 一键同步局域网 IP（真机调试）
echo  换 WiFi / 换教室 / IP 变了就双击本文件
echo ==========================================
echo.

set "NODE_EXE=node"
where node >nul 2>&1
if errorlevel 1 (
  echo [失败] 未找到 Node.js（node 命令）。
  echo        请到 https://nodejs.org/ 安装 LTS 版并勾选加入 PATH，
  echo        安装后重新打开本文件即可（仅真机调试同步 IP 时需要）。
  pause
  exit /b 1
)

"%NODE_EXE%" "miniapp\scripts\sync-lan-ip.mjs"
if errorlevel 1 (
  echo.
  echo [失败] 同步未完成，请看上方错误信息。
  pause
  exit /b 1
)

echo [完成] 回到微信开发者工具点「编译」，再重新「预览」扫码。
echo.
pause
