@echo off
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0make_shortcuts.ps1" -StartMenu
echo.
echo ============================================================
echo  Added to the Start Menu.
echo  Press the Start key and type "ClaudeDeck" to find it.
echo.
echo  To pin to the taskbar (Windows blocks doing this by script):
echo    Find "ClaudeDeck Pro Max" in the Start Menu  -^>  right-click
echo    -^>  "Pin to taskbar"  (or "Pin to Start")
echo ============================================================
echo.
pause
