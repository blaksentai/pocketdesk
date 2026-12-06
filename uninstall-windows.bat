@echo off
REM Removes PocketDesk's autostart task, unlock service and Tailscale address. Leaves Tailscale and the files.
net session >nul 2>&1 || (powershell -NoProfile -Command "Start-Process '%~f0' -Verb RunAs" & exit /b)
schtasks /end /tn PocketDesk >nul 2>&1
schtasks /delete /tn PocketDesk /f >nul 2>&1
cd /d "%~dp0host"
python winservice.py stop >nul 2>&1
python winservice.py remove >nul 2>&1
"%ProgramFiles%\Tailscale\tailscale.exe" serve reset >nul 2>&1
echo PocketDesk autostart, service and Tailscale address removed.
echo To also forget your passwords, delete host\config.json
pause
