@echo off
setlocal
cd /d "%~dp0"
uv run --locked python sync_dsh.py --choose-home --school-only %*
if errorlevel 1 pause
