@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
title MetaTraider - отчёт
set "VPY=.venv\Scripts\python.exe"
if not exist "%VPY%" goto not_installed
if not exist "config\config.yaml" goto not_installed
set "DAYS="
set /p "DAYS=За сколько последних дней отчёт? (Enter = 7): "
if not defined DAYS set "DAYS=7"
echo %DAYS%| findstr /R "^[0-9][0-9]*$" >nul
if errorlevel 1 goto bad_days
echo.
"%VPY%" -m bot.cli report --days %DAYS%
goto end
:bad_days
echo Нужно целое число дней, например 7 или 30.
goto end
:not_installed
echo Проект ещё не установлен. Сначала запустите install.bat или start.bat.
:end
echo.
pause
