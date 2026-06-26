@echo off
chcp 65001 >nul
set PYTHONUTF8=1
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
  echo.
  echo [!] 没有检测到 Python。
  echo     请先安装 Python 3 ^(勾选 Add to PATH^)，下载地址：
  echo     https://www.python.org/downloads/
  echo.
  pause
  exit /b
)

where claude >nul 2>nul
if errorlevel 1 (
  echo [提示] 未检测到 claude 命令：阅读历史不受影响，
  echo        但「在终端中继续对话」按钮需要安装 Claude Code 才能用。
  echo.
)

echo 正在启动 ClaudeDeck Pro Max...
echo 如果浏览器没自动打开，手动访问： http://127.0.0.1:8765/
echo 这个窗口请保持开着，关掉=服务停止。
echo.
python claude_reader.py
pause
