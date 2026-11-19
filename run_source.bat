@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

rem Default launch is hidden. Pass --visible for troubleshooting.
if /i "%~1"=="--visible" goto :visible
if /i "%~1"=="--background" goto :background
if exist "%SystemRoot%\System32\wscript.exe" (
  "%SystemRoot%\System32\wscript.exe" //B //NoLogo "%~dp0run_source_hidden.vbs"
  exit /b 0
)
goto :visible

:background
call :run_application > "%CD%\run_source_console.log" 2>&1
exit /b %ERRORLEVEL%

:visible
call :run_application > "%CD%\run_source_console.log" 2>&1
set "APP_EXIT=%ERRORLEVEL%"
echo.
echo Cloud Agent process exited with code %APP_EXIT%.
echo ==================== STARTUP OUTPUT ====================
if exist "%CD%\run_source_console.log" type "%CD%\run_source_console.log"
echo ==================== END STARTUP OUTPUT ====================
echo Review cloud_agent.log, cloud_agent_crash.log and run_source_console.log.
echo Press any key to close this diagnostic console.
pause >nul
exit /b %APP_EXIT%

:run_application
set "VENV_DIR=%CD%\.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "RUNTIME_REQ=%CD%\requirements-runtime.txt"
set "RUN_LOG=%CD%\run_source_console.log"

if not exist "%RUNTIME_REQ%" (
  echo ERROR: requirements-runtime.txt was not found.
  exit /b 1
)

if not exist "%VENV_PY%" (
  echo [1/3] Creating .venv with Python 3.13...
  where py >nul 2>&1
  if errorlevel 1 (
    echo ERROR: Python Launcher py.exe was not found.
    exit /b 1
  )
  py -3.13 -m venv "%VENV_DIR%"
  if errorlevel 1 (
    echo ERROR: Could not create .venv with Python 3.13.
    py -0p
    exit /b 1
  )
)

if not exist "%VENV_PY%" (
  echo ERROR: .venv was not created correctly.
  exit /b 1
)

echo [2/3] Checking application dependencies...
"%VENV_PY%" -c "import PySide6, requests; print('Python runtime dependencies OK')"
if errorlevel 1 (
  echo Installing runtime dependencies. Internet connection is required...
  "%VENV_PY%" -m pip install --disable-pip-version-check -r "%RUNTIME_REQ%"
  if errorlevel 1 (
    echo ERROR: Dependency installation failed.
    exit /b 1
  )
)

echo [3/3] Starting Cloud Agent without a console window.
echo Logs: run_source_console.log, cloud_agent.log and cloud_agent_crash.log
set "CLOUD_AGENT_CONSOLE=0"
set "PYTHONUNBUFFERED=1"
set "PYTHONFAULTHANDLER=1"
set "PYTHONPATH=%CD%"
"%VENV_PY%" -X faulthandler -u -m app.main
exit /b %ERRORLEVEL%
