@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

for %%I in ("%~dp0..") do set "PARENT_DIR=%%~fI"
set "OUT_DIR=%PARENT_DIR%\CloudAgent_Portable"
if defined CLOUD_AGENT_BUILD_OUTPUT_DIR set "OUT_DIR=%CLOUD_AGENT_BUILD_OUTPUT_DIR%"
set "TEMP_DIST=%TEMP%\CloudAgent_PyInstaller_Dist"
set "TEMP_WORK=%TEMP%\CloudAgent_PyInstaller_Work"

if not exist ".venv\Scripts\python.exe" (
    echo [1/6] Creating developer environment...
    py -3.13 -m venv .venv
    if errorlevel 1 goto :error
)

set "PY=.venv\Scripts\python.exe"
echo [2/6] Installing build dependencies...
%PY% -m pip install --upgrade pip
if errorlevel 1 goto :error
%PY% -m pip install -r requirements.txt
if errorlevel 1 goto :error

echo [3/6] Preparing isolated build folders...
if exist "%TEMP_DIST%\CloudAgent_Portable" rmdir /s /q "%TEMP_DIST%\CloudAgent_Portable"
if exist "%TEMP_WORK%" rmdir /s /q "%TEMP_WORK%"
if not exist "%TEMP_DIST%" mkdir "%TEMP_DIST%"
if not exist "%TEMP_WORK%" mkdir "%TEMP_WORK%"

if not exist "%OUT_DIR%" mkdir "%OUT_DIR%"


echo [4/6] Building one-folder Windows application...
%PY% -m PyInstaller --noconfirm --clean --distpath "%TEMP_DIST%" --workpath "%TEMP_WORK%" CloudAgent.spec
if errorlevel 1 goto :error

if not exist "%TEMP_DIST%\CloudAgent_Portable\CloudAgent.exe" (
    echo ERROR: CloudAgent.exe was not created.
    goto :error
)

%PY% -m PyInstaller --noconfirm --clean --distpath "%TEMP_DIST%\Updater" --workpath "%TEMP_WORK%\Updater" CloudAgentUpdater.spec
if errorlevel 1 goto :error
if not exist "%TEMP_DIST%\Updater\CloudAgentUpdater.exe" (
    echo ERROR: CloudAgentUpdater.exe was not created.
    goto :error
)


echo [5/6] Publishing application beside the source folder...
rem Replace only application binaries. Preserve local config, sandbox runtime, logs and jobs.
if exist "%OUT_DIR%\_internal" rmdir /s /q "%OUT_DIR%\_internal"
if exist "%OUT_DIR%\CloudAgent.exe" del /f /q "%OUT_DIR%\CloudAgent.exe"
xcopy /e /i /y "%TEMP_DIST%\CloudAgent_Portable\*" "%OUT_DIR%\" >nul
if errorlevel 1 goto :error

rem Documentation and bootstrap package are managed build assets; refresh these only.
if exist "%OUT_DIR%\docs" rmdir /s /q "%OUT_DIR%\docs"
if exist "%OUT_DIR%\examples" rmdir /s /q "%OUT_DIR%\examples"
if exist "%OUT_DIR%\bootstrap\package" rmdir /s /q "%OUT_DIR%\bootstrap\package"
if not exist "%OUT_DIR%\docs" mkdir "%OUT_DIR%\docs"
xcopy /e /i /y "docs" "%OUT_DIR%\docs" >nul
copy /y "README.md" "%OUT_DIR%\README.md" >nul
if exist "examples" xcopy /e /i /y "examples" "%OUT_DIR%\examples" >nul
if not exist "%OUT_DIR%\bootstrap" mkdir "%OUT_DIR%\bootstrap"
copy /y "bootstrap\README_RU.md" "%OUT_DIR%\bootstrap\README_RU.md" >nul
if not exist "%OUT_DIR%\bootstrap\package" mkdir "%OUT_DIR%\bootstrap\package"
xcopy /e /i /y "bootstrap\package" "%OUT_DIR%\bootstrap\package" >nul
copy /y "docs\RESTORE_RUNTIME_RU.md" "%OUT_DIR%\ИНСТРУКЦИЯ_ПЕРЕНОСИМОСТЬ_RU.md" >nul
copy /y "VERSION" "%OUT_DIR%\VERSION" >nul
if not exist "%OUT_DIR%\updates" mkdir "%OUT_DIR%\updates"
copy /y "%TEMP_DIST%\Updater\CloudAgentUpdater.exe" "%OUT_DIR%\updates\CloudAgentUpdater.exe" >nul
if errorlevel 1 goto :error

rem Bootstrap a fresh portable folder with existing local settings and runtime, but never overwrite output-side user data.
if not defined CI (
    if not exist "%OUT_DIR%\config.json" if exist "config.json" copy /y "config.json" "%OUT_DIR%\config.json" >nul
    if not exist "%OUT_DIR%\cloud_agent_stats.json" if exist "cloud_agent_stats.json" copy /y "cloud_agent_stats.json" "%OUT_DIR%\cloud_agent_stats.json" >nul
    rem Preserve an existing portable encrypted vault and other app-local data when rebuilding beside an existing folder.
    if exist "data\" if not exist "%OUT_DIR%\data\" xcopy /e /i /y "data" "%OUT_DIR%\data" >nul
    if exist "sandbox\sbx_config.json" if not exist "%OUT_DIR%\sandbox\sbx_config.json" (
        if not exist "%OUT_DIR%\sandbox" mkdir "%OUT_DIR%\sandbox"
        copy /y "sandbox\sbx_config.json" "%OUT_DIR%\sandbox\sbx_config.json" >nul
    )
    for %%R in (python libs browser) do (
        if exist "sandbox\%%R\" if not exist "%OUT_DIR%\sandbox\%%R\" (
            if not exist "%OUT_DIR%\sandbox" mkdir "%OUT_DIR%\sandbox"
            xcopy /e /i /y "sandbox\%%R" "%OUT_DIR%\sandbox\%%R" >nul
        )
    )
)

if not exist "%OUT_DIR%\CloudAgent.exe" (
    echo ERROR: Final EXE is missing from the portable output folder.
    goto :error
)

echo [6/6] Portable folder created successfully.
echo.
echo Output folder: %OUT_DIR%
echo This is a complete one-folder application. It includes the embedded app runtime.
echo Local config, portable vault, sandbox Python/Chrome runtime, logs and jobs were preserved.
echo On first launch, the sandbox runtime may still download Python, Selenium, Chrome and ChromeDriver.
echo Run PACK_PORTABLE.bat to create a ZIP of the full portable folder.
exit /b 0

:error
echo.
echo BUILD FAILED. Existing portable settings and runtime were not intentionally removed.
echo Review the error above and the PyInstaller temporary folders:
echo %TEMP_DIST%
echo %TEMP_WORK%
if not defined CI pause
exit /b 1
