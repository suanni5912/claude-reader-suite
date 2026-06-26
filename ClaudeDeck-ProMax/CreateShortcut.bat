@echo off
chcp 65001 >nul
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0make_shortcuts.ps1" -Desktop -StartMenu
echo.
echo ============================================================
echo  Shortcuts created on the Desktop and in the Start Menu.
echo  Double-click the Desktop icon to launch, or press Start and
echo  type "ClaudeDeck" to find it.
echo.
echo  To pin to the taskbar: right-click the Start Menu entry
echo  "ClaudeDeck Pro Max"  -^>  "Pin to taskbar".
echo ============================================================
echo.
pause
