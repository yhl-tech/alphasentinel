@echo off
chcp 65001 >nul
echo 选择要查看的日志：
echo 1. API 日志
echo 2. 调度器日志
echo.
set /p choice=输入 1 或 2：
if "%choice%"=="1" (
    powershell Get-Content logs\api.log -Wait -Tail 50
) else (
    powershell Get-Content logs\scheduler.log -Wait -Tail 50
)
