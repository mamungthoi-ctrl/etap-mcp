@echo off
chcp 65001 >nul
set PY=C:\ETAP 2102\ThirdParty\Python\Python384\python.exe
if not exist "%PY%" (
  echo Khong tim thay "%PY%". Sua dong "set PY=" cho dung duong dan python.exe cua ETAP.
  pause & exit /b 1
)
"%PY%" "%~dp0server\etap_mcp_server.py" --selftest
echo.
echo (Mo ETAP + 1 project truoc khi chay de thay cua so ETAP va cong etapAPI.)
pause
