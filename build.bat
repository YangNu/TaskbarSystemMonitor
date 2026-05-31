@echo off
chcp 65001 > nul
cd /d "%~dp0"

echo === TaskbarSystemMonitor 빌드 시작 ===

".venv\Scripts\python.exe" -m PyInstaller --noconfirm --onefile --windowed --uac-admin ^
  --name "TaskbarSystemMonitor" ^
  --icon "icon.ico" ^
  --add-data "icon.ico;." ^
  --collect-all HardwareMonitor ^
  --collect-all pythonnet ^
  --collect-all clr_loader ^
  taskbar_monitor.py

echo.
if exist "dist\TaskbarSystemMonitor.exe" (
  echo [완료] dist\TaskbarSystemMonitor.exe
) else (
  echo [실패] 빌드 로그를 확인하세요.
)
pause
