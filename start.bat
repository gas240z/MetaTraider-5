@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
title MetaTraider - запуск
set "VPY=.venv\Scripts\python.exe"

rem ---- 1. Установка, если ещё не сделана ---------------------------------
if not exist "%VPY%" goto need_install
if not exist ".venv\metatraider_installed.txt" goto need_install
if not exist "config\config.yaml" goto need_install
if not exist ".env" goto need_install
goto installed
:need_install
echo Первый запуск на этом компьютере - сначала установка.
echo.
call install.bat /from-start
if errorlevel 1 goto fail
:installed

rem ---- 2. Только DEMO ----------------------------------------------------
"%VPY%" tools\setup_helper.py guard-demo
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
echo   2. Войдите в ДЕМО-счёт (Файл - Подключиться к торговому счёту).
echo   3. Включите кнопку "Algo Trading" на верхней панели (она станет зелёной).
echo Жду запуска терминала (проверяю каждые 5 секунд). Выйти: закрыть окно.
:wait_more
timeout /t 5 /nobreak >nul
goto wait_mt5
:mt5_ok
echo MetaTrader 5 запущен.

rem ---- 4. Бот (если ещё не работает) -------------------------------------
"%VPY%" tools\setup_helper.py bot-running
if not errorlevel 1 goto bot_already
echo Запускаю бота в отдельном окне "MetaTraider - БОТ"...
start "MetaTraider - БОТ (не закрывайте это окно)" cmd /k "chcp 65001 >nul & .venv\Scripts\python.exe -m bot.main"
goto dashboard
:bot_already
echo Второго бота не запускаю: окно "MetaTraider - БОТ" уже работает.

rem ---- 5. Дашборд и браузер ----------------------------------------------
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
echo Готово. Дашборд открыт в браузере: http://127.0.0.1:8765
echo Остановить бота: закрыть окно "MetaTraider - БОТ" (или нажать в нём Ctrl+C).
echo Это окно можно закрыть.
timeout /t 15 >nul
exit /b 0

:fail
echo.
pause
exit /b 1
