@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
title MetaTraider - установка
set "FROM_START=%~1"

echo ==============================================================
echo   MetaTraider: установка (нужна один раз)
echo   Только ДЕМО-счёт. Ордера при установке не отправляются.
echo ==============================================================
echo.

rem ---- 1. Python 3.10-3.13, 64-бит ------------------------------------
set "CHECKPY=import sys,struct;sys.exit(0 if (3,10)<=sys.version_info[:2]<=(3,13) and struct.calcsize('P')*8==64 else 1)"
set "PYCMD="
call :trypy py -3.12
if not defined PYCMD call :trypy py -3.13
if not defined PYCMD call :trypy py -3.11
if not defined PYCMD call :trypy py -3.10
if not defined PYCMD call :trypy python
if not defined PYCMD call :trypyexe "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not defined PYCMD call :trypyexe "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if not defined PYCMD call :trypyexe "%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
if not defined PYCMD call :trypyexe "%LOCALAPPDATA%\Programs\Python\Python310\python.exe"
if defined PYCMD goto have_python

echo Python 3.10-3.13 (64-бит) на компьютере не найден.
where winget >nul 2>&1
if errorlevel 1 goto no_winget
echo Устанавливаю Python 3.12 через winget (только для текущего пользователя, права администратора не нужны)...
winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
call :trypyexe "%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if not defined PYCMD call :trypy py -3.12
if defined PYCMD goto have_python
echo.
echo Python установлен, но это окно его пока не видит.
echo Закройте это окно и запустите install.bat ещё раз.
goto fail

:no_winget
echo.
echo Автоматическая установка недоступна (нет winget). Установите Python вручную:
echo   1. Откройте сайт https://www.python.org/downloads/windows/
echo   2. Скачайте "Windows installer (64-bit)" для Python 3.12.
echo   3. В первом окне установщика поставьте галочку "Add python.exe to PATH",
echo      затем нажмите "Install Now".
echo   4. Закройте это окно и снова запустите install.bat (или start.bat).
goto fail

:have_python
echo Найден Python:
%PYCMD% --version

rem ---- 2. Окружение .venv ---------------------------------------------
if not exist ".venv\Scripts\python.exe" goto make_venv
".venv\Scripts\python.exe" -c "%CHECKPY%" >nul 2>&1
if not errorlevel 1 goto deps
echo Старое окружение .venv не подходит - создаю заново.
rmdir /s /q ".venv"
:make_venv
echo Создаю окружение .venv ...
%PYCMD% -m venv .venv
if errorlevel 1 goto venv_failed

:deps
set "VPY=.venv\Scripts\python.exe"
echo.
echo Устанавливаю библиотеки (нужен интернет, это займёт несколько минут)...
"%VPY%" -m pip install --disable-pip-version-check --upgrade pip
"%VPY%" -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto pip_failed
echo.
echo Проверяю, что все библиотеки загружаются:
"%VPY%" tools\setup_helper.py verify-imports
if errorlevel 1 goto pip_failed

rem ---- 3. .env и config\config.yaml -----------------------------------
echo.
"%VPY%" tools\setup_helper.py setup
if errorlevel 1 goto fail
"%VPY%" tools\setup_helper.py mark-installed

rem ---- 4. Проверка подключения (только чтение) --------------------------
echo.
echo ==============================================================
echo   Проверка подключения к MetaTrader 5 (только чтение, ордеров нет)
echo ==============================================================
tasklist /FI "IMAGENAME eq terminal64.exe" 2>nul | find /I "terminal64.exe" >nul
if not errorlevel 1 goto run_check
echo MetaTrader 5 сейчас не запущен.
echo Запустите MT5, войдите в ДЕМО-счёт и включите кнопку "Algo Trading".
choice /C YN /M "MT5 запущен? Y - выполнить проверку, N - пропустить"
if errorlevel 2 goto skip_check
:run_check
"%VPY%" -m bot.cli check
set "CHK=%ERRORLEVEL%"
"%VPY%" tools\setup_helper.py explain-check %CHK%
goto done
:skip_check
echo Проверка пропущена. Её можно выполнить позже: check.bat

:done
echo.
echo Установка завершена. Запуск бота и дашборда: двойной клик по start.bat
if /I not "%FROM_START%"=="/from-start" pause
exit /b 0

:venv_failed
echo ОШИБКА: не удалось создать окружение .venv.
goto fail
:pip_failed
echo.
echo ОШИБКА: библиотеки не установились. Проверьте интернет и запустите install.bat ещё раз.
echo Если ошибка повторяется, сделайте снимок экрана этого окна.
goto fail
:fail
echo.
pause
exit /b 1

rem ---- подпрограммы ----------------------------------------------------
:trypy
%* -c "%CHECKPY%" >nul 2>&1
if not errorlevel 1 set PYCMD=%*
exit /b 0

:trypyexe
if not exist "%~1" exit /b 0
"%~1" -c "%CHECKPY%" >nul 2>&1
if not errorlevel 1 set PYCMD="%~1"
exit /b 0
