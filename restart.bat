@echo off
title AlphaSentinel V3.2
set PYTHONPATH=D:\tz\AlphaSentinel_V3.0_COMPLETE\alphasentinel_v3.1\alphasentinel
cd /d D:\tz\AlphaSentinel_V3.0_COMPLETE\alphasentinel_v3.1\alphasentinel

echo [1/2] Starting API at http://localhost:8001 ...
start "Alpha-API" cmd /k "cd /d D:\tz\AlphaSentinel_V3.0_COMPLETE\alphasentinel_v3.1\alphasentinel && set PYTHONPATH=D:\tz\AlphaSentinel_V3.0_COMPLETE\alphasentinel_v3.1\alphasentinel && venv\Scripts\python.exe -m uvicorn api.main:app --host 127.0.0.1 --port 8001"

timeout /t 4 >nul

echo [2/2] Starting scheduler ...
start "Alpha-Scheduler" cmd /k "cd /d D:\tz\AlphaSentinel_V3.0_COMPLETE\alphasentinel_v3.1\alphasentinel && set PYTHONPATH=D:\tz\AlphaSentinel_V3.0_COMPLETE\alphasentinel_v3.1\alphasentinel && venv\Scripts\python.exe scheduler\main.py"

timeout /t 3 >nul
start http://localhost:8001/ui

echo.
echo Done! http://localhost:8001/ui
echo.
pause
