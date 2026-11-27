@echo off
rem PC Monitor - instalacja / aktualizacja (wszystko automatycznie)
cd /d "%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
