@echo off
chcp 65001 >nul
cd /d %~dp0..
echo [1/2] Autopilot 离线回归（不需要数据库、不调模型）
.venv\Scripts\python.exe scripts\check_autopilot.py
echo.
echo [2/2] 重启后端后可以访问：
echo     http://127.0.0.1:8000/api/autopilot/selftest      规则自检
echo     http://127.0.0.1:8000/api/autopilot/cycle?dry_run=true  （POST）预览这一轮会给谁打招呼、说什么
echo     http://127.0.0.1:8000/#autopilot                  看板
pause
