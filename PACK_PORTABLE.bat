@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
for %%I in ("%~dp0..") do set "PARENT_DIR=%%~fI"
set "PORTABLE_DIR=%PARENT_DIR%\CloudAgent_Portable"
if defined CLOUD_AGENT_BUILD_OUTPUT_DIR set "PORTABLE_DIR=%CLOUD_AGENT_BUILD_OUTPUT_DIR%"
set "ARCHIVE=%PARENT_DIR%\CloudAgent_Portable.zip"
if defined CLOUD_AGENT_PORTABLE_ARCHIVE set "ARCHIVE=%CLOUD_AGENT_PORTABLE_ARCHIVE%"

if not exist "%PORTABLE_DIR%\CloudAgent.exe" (
  echo CloudAgent_Portable has not been built yet. Run build.bat first.
  pause
  exit /b 1
)

set "CLOUD_AGENT_PORTABLE_DIR=%PORTABLE_DIR%"
set "CLOUD_AGENT_PORTABLE_ARCHIVE=%ARCHIVE%"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$src = $env:CLOUD_AGENT_PORTABLE_DIR; $out = $env:CLOUD_AGENT_PORTABLE_ARCHIVE; if (Test-Path -LiteralPath $out) { Remove-Item -LiteralPath $out -Force }; Compress-Archive -LiteralPath $src -DestinationPath $out -CompressionLevel Optimal"
if errorlevel 1 (
  echo Could not create portable ZIP.
  pause
  exit /b 1
)

echo Created: %ARCHIVE%
echo The archive contains the complete one-folder application and any local sandbox runtime already downloaded.
echo IMPORTANT: This folder may contain config.json and sandbox keys after setup. Keep the ZIP private.
exit /b 0
