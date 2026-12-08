@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
title MetaTraider - запуск на РЕАЛЬНОМ счёте
set "VPY=.venv\Scripts\python.exe"

rem ---- 1. Установка должна быть сделана -----------------------------------
if not exist "%VPY%" goto not_installed
if not exist ".venv\metatraider_installed.txt" goto not_installed
if not exist "config\config.yaml" goto not_installed
if not exist ".env" goto not_installed

rem ---- 2. В config включён LIVE ------------------------------------------
"%VPY%" tools\live_guard.py config
if errorlevel 1 goto fail

rem ---- 3. Терминал MetaTrader 5 должен быть запущен -----------------------
set "TOLD="
:wait_mt5
tasklist /FI "IMAGENAME eq terminal64.exe" 2>nul | find /I "terminal64.exe" >nul
if not errorlevel 1 goto mt5_ok
if defined TOLD goto wait_more
set "TOLD=1"
echo.
echo Терминал MetaTrader 5 не запущен.
echo   1. Запустите MetaTrader 5.
echo   2. Войдите в РЕАЛЬНЫЙ счёт (Файл - Подключиться к торговому счёту).
echo   3. Включите кнопку "Algo Trading" на верхней панели (она станет зелёной).
echo Жду запуска терминала (проверяю каждые 5 секунд). Выйти: закрыть окно.
:wait_more
timeout /t 5 /nobreak >nul
goto wait_mt5
:mt5_ok
echo MetaTrader 5 запущен.

rem ---- 4. Бот уже работает? ----------------------------------------------
"%VPY%" tools\setup_helper.py bot-running
if not errorlevel 1 goto bot_already

rem ---- 5. В MT5 открыт именно РЕАЛЬНЫЙ счёт -------------------------------
echo.
echo Проверяю, какой счёт открыт в MetaTrader 5 (только чтение)...
"%VPY%" tools\live_guard.py account
if errorlevel 1 goto fail

rem ---- 6. Подтверждение ----------------------------------------------------
color 4F
echo.
echo ==============================================================
echo   ВНИМАНИЕ: РЕАЛЬНЫЙ СЧЁТ. Бот будет торговать РЕАЛЬНЫМИ деньгами.
echo   Сделки открываются сами, убыток возможен. Прибыль не гарантируется.
echo ==============================================================
choice /C YN /M "Запустить бота на реальном счёте? Y - да, N - нет"
if errorlevel 2 goto cancelled
color 07
echo Запускаю бота в отдельном окне "MetaTraider - БОТ LIVE"...
start "MetaTraider - БОТ LIVE (реальный счёт, не закрывайте)" cmd /k "chcp 65001 >nul & .venv\Scripts\python.exe -m bot.main"
goto dashboard
:bot_already
echo Второго бота не запускаю: окно бота уже работает.

rem ---- 7. Дашборд и браузер ----------------------------------------------
:dashboard
netstat -ano -p tcp 2>nul | find "127.0.0.1:8765 " | find "0.0.0.0:0" >nul
if not errorlevel 1 goto dash_already
echo Запускаю дашборд в отдельном окне "MetaTraider - ДАШБОРД"...
start "MetaTraider - ДАШБОРД (не закрывайте это окно)" cmd /k "chcp 65001 >nul & .venv\Scripts\python.exe -m bot.ui"
timeout /t 6 /nobreak >nul
goto browser
:dash_already
echo Дашборд уже работает.
:browser
start "" "http://127.0.0.1:8765"
echo.
echo Готово. Дашборд открыт в браузере: http://127.0.0.1:8765 (метка LIVE - красная).
echo Остановить бота: закрыть окно "MetaTraider - БОТ LIVE" (или нажать в нём Ctrl+C).
echo Это окно можно закрыть.
timeout /t 15 >nul
exit /b 0

:cancelled
color 07
echo Запуск отменён. Бот не запущен.
goto fail
:not_installed
echo Проект ещё не установлен. Сначала запустите install.bat.
:fail
echo.
pause
exit /b 1
