@echo off
setlocal
cd /d "%~dp0"
where uv >nul 2>nul
if errorlevel 1 (
    echo Install uv first: https://docs.astral.sh/uv/getting-started/installation/
    pause
    exit /b 1
)
echo DSH / Anthropic: http://127.0.0.1:5000
echo OpenAI: http://127.0.0.1:5000/v1
echo Local API Key: local-proxy
uv run --locked schoolapi.py --login-window --host 127.0.0.1 --port 5000 --api-format both --api-key local-proxy %*
if errorlevel 1 pause
