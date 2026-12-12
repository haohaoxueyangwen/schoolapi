@echo off
setlocal
cd /d "%~dp0"
if not defined GENAI_TOKEN if not defined GENAI_TOKEN_FILE if not exist "%USERPROFILE%\.claude\genai-token.txt" (
    call "%~dp0update-login.bat"
    if errorlevel 1 exit /b 1
)
uv run --locked python server\service.py ensure %*
if errorlevel 1 pause
