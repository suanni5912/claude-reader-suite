# Creates working Desktop + Start Menu shortcuts for ClaudeDeck Pro Max.
#
# If this folder's path is pure ASCII, the shortcut points straight at
# ClaudeDeck-ProMax.bat here. If the path contains non-ASCII (e.g. Chinese), we must
# work around WScript.Shell (it silently turns Chinese in a shortcut's
# TargetPath/WorkingDirectory into "?", which breaks it): we drop a small ASCII
# launcher in the ASCII parent folder that finds this folder via a wildcard.
param([switch]$Desktop, [switch]$StartMenu)
$ErrorActionPreference = 'Stop'
if (-not $Desktop -and -not $StartMenu) { $Desktop = $true; $StartMenu = $true }

$readerDir = $PSScriptRoot
$icoSrc = Join-Path $readerDir 'claude_reader.ico'

if ($readerDir -match '^[\x00-\x7F]+$') {
    # ---- 纯 ASCII 路径：直接指向本文件夹的 bat，最干净 ----
    $target = Join-Path $readerDir 'ClaudeDeck-ProMax.bat'
    $workdir = $readerDir
    if (Test-Path $icoSrc) { $icoLoc = "$icoSrc,0" } else { $icoLoc = "$env:SystemRoot\System32\shell32.dll,167" }
}
else {
    # ---- 含中文路径：在 ASCII 上级目录放启动器 + 图标 ----
    $parent = Split-Path $readerDir -Parent
    $leaf = Split-Path $readerDir -Leaf
    $ascii = ''
    foreach ($ch in $leaf.ToCharArray()) {
        if ([int][char]$ch -lt 128) { $ascii += $ch } else { break }
    }
    if ($ascii.Length -lt 3) { $ascii = $leaf }
    $wild = $ascii + '*'

    $launcher = Join-Path $parent 'ClaudeReaderLauncher.bat'
    $bat = @"
@echo off
chcp 65001 >nul
set PYTHONUTF8=1
set "READER="
for /d %%G in ("%~dp0$wild") do set "READER=%%G"
if not defined READER (
  echo [!] Reader folder "$wild" not found next to this launcher.
  pause
  exit /b
)
cd /d "%READER%"
where python >nul 2>nul
if errorlevel 1 (
  echo [!] Python not found. Install Python 3 and tick "Add to PATH".
  echo     https://www.python.org/downloads/
  pause
  exit /b
)
echo Starting ClaudeDeck Pro Max...
echo If the browser does not open, go to:  http://127.0.0.1:8765/
echo Keep this window open (closing it stops the server).
echo.
python claude_reader.py
pause
"@
    Set-Content -LiteralPath $launcher -Value $bat -Encoding ASCII

    $icoDst = Join-Path $parent 'ClaudeReader.ico'
    if (Test-Path $icoSrc) { Copy-Item $icoSrc $icoDst -Force; $icoLoc = "$icoDst,0" }
    else { $icoLoc = "$env:SystemRoot\System32\shell32.dll,167" }

    $target = $launcher
    $workdir = $parent
}

$w = New-Object -ComObject WScript.Shell
function New-CRShortcut($lnkPath) {
    $s = $w.CreateShortcut($lnkPath)
    $s.TargetPath = $target
    $s.WorkingDirectory = $workdir
    $s.IconLocation = $icoLoc
    $s.Description = 'ClaudeDeck Pro Max'
    $s.Save()
    Write-Host "  created: $lnkPath"
}
if ($Desktop) { New-CRShortcut (Join-Path ([Environment]::GetFolderPath('Desktop')) 'ClaudeDeck Pro Max.lnk') }
if ($StartMenu) { New-CRShortcut (Join-Path ([Environment]::GetFolderPath('Programs')) 'ClaudeDeck Pro Max.lnk') }
Write-Host "Done."
