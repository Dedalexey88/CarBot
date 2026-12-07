@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"

set "PYTHON=py -3"
where py >nul 2>nul || set "PYTHON=python"

if not exist ".venv\Scripts\python.exe" (
    echo [CarBot] Создаю виртуальное окружение .venv ...
    %PYTHON% -m venv .venv
    if errorlevel 1 goto :fail
)

call ".venv\Scripts\activate.bat"

echo [CarBot] Проверяю зависимости ...
python -m pip install --disable-pip-version-check -q -r requirements.txt
if errorlevel 1 goto :fail

echo [CarBot] Запуск бота ...
python main.py
if errorlevel 1 goto :fail
exit /b 0

:fail
echo.
echo [CarBot] Не удалось запустить бота. Проверьте сообщение выше.
pause
exit /b 1
