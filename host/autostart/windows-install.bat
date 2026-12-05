@echo off
REM Starts PocketDesk at every sign-in, without a console window.
REM "Highest" privileges let it control apps that run as administrator.
set "DIR=%~dp0.."
set "PYW="
for /f "delims=" %%i in ('where pyw 2^>nul') do if not defined PYW set "PYW=%%i"
if not defined PYW for /f "delims=" %%i in ('where pythonw 2^>nul') do if not defined PYW set "PYW=%%i"
if not defined PYW (echo Python not found. Install it from python.org first. & pause & exit /b 1)
schtasks /create /f /tn "PocketDesk" /sc onlogon /rl highest /tr "\"%PYW%\" \"%DIR%\server.py\""
echo Installed. Starting it now...
schtasks /run /tn "PocketDesk"
pause
