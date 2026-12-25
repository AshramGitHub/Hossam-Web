@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

echo ========================================================
echo   CorrespondenceSystem - LAN Server Mode
echo ========================================================
echo.

where git >nul 2>&1
if errorlevel 1 (
  echo [INFO] Git is not installed. Skipping update check...
  goto :check_venv
)

if not exist ".git" (
  echo [INFO] Folder is not linked to Git. Skipping update check...
  goto :check_venv
)

echo [1/4] Checking for updates from GitHub...
git fetch origin main
if errorlevel 1 (
  echo [INFO] Offline or GitHub unreachable. Continuing with current local version...
  goto :check_venv
)

git diff --quiet
if errorlevel 1 goto :dirty
git diff --cached --quiet
if errorlevel 1 goto :dirty

git merge --ff-only FETCH_HEAD
if errorlevel 1 (
  echo.
  echo [WARN] Automatic update failed because local and remote branches diverged.
  git status -sb
  echo.
  pause
  goto :check_venv
)
echo [OK] Code is up to date.
goto :check_venv

:dirty
echo [WARN] Local uncommitted changes detected. Skipping git pull to keep your work safe.
git status -sb
echo.

:check_venv
echo [2/4] Checking Python environment...
if not exist ".venv\Scripts\python.exe" (
  echo [INFO] Preparing Python virtual environment for the first time...
  set "PYCMD="
  py --version >nul 2>&1
  if not errorlevel 1 set "PYCMD=py"
  if not defined PYCMD (
    python --version >nul 2>&1
    if not errorlevel 1 set "PYCMD=python"
  )
  if not defined PYCMD (
    for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
      if exist "%%D\python.exe" set "PYCMD=%%D\python.exe"
    )
  )
  if not defined PYCMD (
    for /d %%D in ("%LOCALAPPDATA%\Python\pythoncore-3.*") do (
      if exist "%%D\python.exe" set "PYCMD=%%D\python.exe"
    )
  )
  if not defined PYCMD (
    for /d %%D in ("C:\Program Files\Python3*" "C:\Python3*") do (
      if exist "%%D\python.exe" set "PYCMD=%%D\python.exe"
    )
  )
  if not defined PYCMD (
    for /d %%D in ("%LOCALAPPDATA%\Microsoft\WindowsApps\PythonSoftwareFoundation.Python.3.*") do (
      if exist "%%D\python.exe" set "PYCMD=%%D\python.exe"
    )
  )
  if not defined PYCMD (
    echo [ERROR] Python was not found. Please install Python 3.11 or newer.
    pause
    exit /b 1
  )
  "%PYCMD%" -m venv .venv
  if errorlevel 1 (
    echo [ERROR] Failed to create Python virtual environment.
    pause
    exit /b 1
  )
)

echo [3/4] Checking required packages...
fc /b "requirements.txt" ".venv\requirements.installed.txt" >nul 2>&1
if errorlevel 1 (
  echo [INFO] Installing or updating Python packages from requirements.txt...
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt
  if errorlevel 1 (
    echo.
    echo [ERROR] Failed to install required Python packages.
    echo         Connect to the internet once to install packages, then run again.
    pause
    exit /b 1
  )
  copy /y "requirements.txt" ".venv\requirements.installed.txt" >nul 2>&1
  echo ok> ".venv\ready.txt"
)

echo [4/4] Starting Local LAN Web Server...
echo       Keep this window open while other PCs use the system.
echo.
".venv\Scripts\python.exe" run_web.py --lan --no-browser %*
if errorlevel 1 (
  echo.
  echo [ERROR] Server exited with an error. Review the message above.
  pause
  exit /b 1
)
pause
exit /b 0
