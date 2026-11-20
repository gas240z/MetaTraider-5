@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
title MetaTraider - сборка переносимого пакета
set "PY=.venv\Scripts\python.exe"
if exist "%PY%" goto run
set "PY=py -3"
where py >nul 2>&1
if not errorlevel 1 goto run
set "PY=python"
:run
echo Собираю переносимый ZIP (без .env, config.yaml, логов, состояния и резервных копий)...
echo.
%PY% tools\build_package.py
if errorlevel 1 goto failed
goto end
:failed
echo.
echo Сборка остановлена - см. сообщение выше.
:end
echo.
pause
