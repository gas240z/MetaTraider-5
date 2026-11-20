@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
title MetaTraider - снятие kill-switch
set "VPY=.venv\Scripts\python.exe"
if not exist "%VPY%" goto not_installed
if not exist "config\config.yaml" goto not_installed

echo ==============================================================
echo   Что такое kill-switch
echo ==============================================================
echo Kill-switch - аварийный стоп бота. Он срабатывает сам, например:
echo   - несколько стопов (SL) подряд;
echo   - долго нет связи с сервером при открытых позициях;
echo   - позиция у брокера не совпала с тем, что отправил бот.
echo При срабатывании бот закрывает СВОИ позиции, перестаёт торговать и не запустится,
echo пока блокировку не снимет человек. Причина - в Telegram, в журнале дашборда
echo и в файле logs\bot.jsonl (строки с "kill_switch").
echo Снимайте блокировку только когда поняли причину.
echo.

"%VPY%" tools\setup_helper.py bot-running
if errorlevel 1 goto not_running
echo Сначала закройте окно "MetaTraider - БОТ" (или нажмите в нём Ctrl+C),
echo подождите 15 секунд и запустите unlock.bat снова.
goto end

:not_running
"%VPY%" -m bot.cli unlock
if errorlevel 2 goto end
if not errorlevel 1 goto end
echo.
choice /C YN /M "Снять блокировку kill-switch? Y - да, N - нет"
if errorlevel 2 goto cancelled
"%VPY%" -m bot.cli unlock --confirm
echo После снятия запустите бота: start.bat
goto end

:cancelled
echo Блокировка оставлена.
goto end

:not_installed
echo Проект ещё не установлен. Сначала запустите install.bat или start.bat.

:end
echo.
pause
