@echo off
rem PC Monitor - dostep z innych komputerow w sieci LAN (wymaga tokenu, wypisywanego w konsoli)
cd /d "%~dp0"
where py >nul 2>nul
if %ERRORLEVEL%==0 (set "PY=py -3") else (set "PY=python")
%PY% pcmon.py --remote %*
pause
