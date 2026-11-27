@echo off
rem PC Monitor - tylko ten komputer (http://127.0.0.1:8787)
cd /d "%~dp0"
where py >nul 2>nul
if %ERRORLEVEL%==0 (set "PY=py -3") else (set "PY=python")
%PY% pcmon.py --open %*
pause
