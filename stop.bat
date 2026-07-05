@echo off
chcp 65001 >nul
echo 停止 AlphaSentinel 服务...

taskkill /f /fi "WINDOWTITLE eq Alpha-API*" >nul 2>&1
taskkill /f /fi "WINDOWTITLE eq Alpha-Scheduler*" >nul 2>&1
taskkill /f /im uvicorn.exe >nul 2>&1

echo [OK] 服务已停止
echo 如需停止 Redis/Memurai：net stop Memurai
pause
