@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 启动 LLM Gateway: http://127.0.0.1:8100   (Ctrl+C 停止)
".venv\Scripts\python.exe" -m uvicorn gateway.main:app --host 127.0.0.1 --port 8100
