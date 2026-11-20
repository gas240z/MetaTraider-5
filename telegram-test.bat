@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
title MetaTraider - проверка Telegram
set "VPY=.venv\Scripts\python.exe"
if not exist "%VPY%" goto not_installed
if not exist "config\config.yaml" goto not_installed
echo Отправляю в Telegram тестовое сообщение и тестовую картинку-график (ордеров нет)...
echo.
"%VPY%" -m bot.cli telegram-test
if errorlevel 1 goto failed
echo.
echo Проверьте чат в Telegram: должны прийти сообщение и картинка.
goto end
:failed
echo.
echo Не доставлено. Причина - в строке выше. Токен и chat_id задаются в файле .env
echo (TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID); после правки запустите telegram-test.bat снова.
goto end
:not_installed
echo Проект ещё не установлен. Сначала запустите install.bat или start.bat.
:end
echo.
pause
