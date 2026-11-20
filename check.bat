@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
title MetaTraider - проверка (только чтение)
set "VPY=.venv\Scripts\python.exe"
if not exist "%VPY%" goto not_installed
if not exist "config\config.yaml" goto not_installed
tasklist /FI "IMAGENAME eq terminal64.exe" 2>nul | find /I "terminal64.exe" >nul
if errorlevel 1 echo Внимание: MetaTrader 5 не запущен - проверка, скорее всего, не пройдёт.
echo Проверка терминала, счёта и символов. Только чтение, ордера НЕ отправляются.
echo.
"%VPY%" -m bot.cli check
set "CHK=%ERRORLEVEL%"
"%VPY%" tools\setup_helper.py explain-check %CHK%
goto end
:not_installed
echo Проект ещё не установлен. Сначала запустите install.bat или start.bat.
:end
echo.
pause
