@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
if /i "%~1"=="start" goto launch
if /i "%~1"=="stop" goto stop

:menu
echo.
echo    Согласование договоров
echo    1  Запустить или открыть повторно
echo    2  Открыть пароли для проверки   ^(18091^)
echo    3  Открыть пароли для итога      ^(18092^)
echo    4  Остановить оба сайта с сохранением данных
echo    0  Закрыть меню, оставив сайты как есть
choice /c 12340 /n /m "Нажмите цифру: "
if errorlevel 5 exit /b 0
if errorlevel 4 goto stop
if errorlevel 3 goto full
if errorlevel 2 goto snapshot

:launch
echo Запускаются два сайта. При первом запуске дождитесь загрузки и сборки.
call :sites --show
if errorlevel 1 goto failed
curl.exe --noproxy "*" --fail --silent --show-error --max-time 10 http://127.0.0.1:18091/login >nul
if errorlevel 1 goto failed
curl.exe --noproxy "*" --fail --silent --show-error --max-time 10 http://localhost:18092/login >nul
if errorlevel 1 goto failed
echo.
echo ГОТОВО. Проверка  http://127.0.0.1:18091/login
echo         Итог      http://localhost:18092/login
if /i "%~1"=="start" exit /b 0
start "" "http://127.0.0.1:18091/login"
start "" "http://localhost:18092/login"
goto menu

:snapshot
set "mode=snapshot"
goto accounts
:full
set "mode=full"
:accounts
set "accounts=%~dp0.stands\show\%mode%\accounts.tsv"
if not exist "%accounts%" (
    echo Сначала запустите оба сайта через пункт 1.
    goto menu
)
echo Закройте файл с паролями после входа.
start "" notepad.exe "%accounts%"
goto menu

:stop
call :sites --stop-show
if errorlevel 1 goto failed
echo Сайты остановлены. Данные сохранены.
if /i "%~1"=="stop" exit /b 0
goto menu

:sites
wsl.exe --cd "%~dp0." --exec bash scripts/demo.sh snapshot %1
if errorlevel 1 exit /b 1
wsl.exe --cd "%~dp0." --exec bash scripts/demo.sh full %1
exit /b %errorlevel%

:failed
echo Не удалось завершить действие. Проверьте сообщение выше и раздел «Если запуск прервался» в README.md.
echo Не удаляйте папку .stands и данные Docker.
if not "%~1"=="" exit /b 1
pause
goto menu
