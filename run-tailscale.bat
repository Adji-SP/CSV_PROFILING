@echo off
setlocal EnableExtensions DisableDelayedExpansion
if /i "%~1"=="--help" (
    echo Usage: run-tailscale.bat [-CheckOnly] [-WithoutMqtt]
    echo Starts the dashboard with the login gateway for the configured Tailscale hostname.
    exit /b 0
)
pushd "%~dp0" || exit /b 1
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "scripts\dev-public.ps1" %*
set "result=%errorlevel%"
popd
if not "%result%"=="0" if "%~1"=="" pause
exit /b %result%
