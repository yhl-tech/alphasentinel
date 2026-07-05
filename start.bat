@echo off
title AlphaSentinel

if not exist "logs" mkdir logs
set PYTHONPATH=%CD%

echo [1/2] Starting API at http://localhost:8001 ...
start "Alpha-API" cmd /k "set PYTHONPATH=%CD% && python -m uvicorn api.main:app --host 127.0.0.1 --port 8001"

timeout /t 4 >nul

echo [2/2] Starting scheduler ...
start "Alpha-Scheduler" cmd /k "set PYTHONPATH=%CD% && python scheduler\main.py"

timeout /t 3 >nul
start http://localhost:8001/ui

echo Done! http://localhost:8001/ui
echo Close the two black windows to stop.
pause