@echo off
setlocal
cd /d "%~dp0"
uv run --locked schoolapi.py --relogin %*
pause
