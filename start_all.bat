@echo off
rem 마비 통합 뷰어: 수집기 + 웹서버 실행 후 브라우저 열기
cd /d "%~dp0"
start "mabi-collector" /min python collector.py
start "mabi-web" /min python -m uvicorn app:app --host 127.0.0.1 --port 8000
timeout /t 3 >nul
start http://127.0.0.1:8000
