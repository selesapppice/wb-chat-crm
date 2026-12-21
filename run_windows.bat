@echo off
cd /d "%~dp0"
title CRM chats v0.5.0
echo CRM chats v0.5.0
echo Folder: %CD%
if not exist .venv\Scripts\python.exe (
  if exist "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" (
    "%LOCALAPPDATA%\Programs\Python\Python313\python.exe" -m venv .venv
  ) else (
    py -3.13 -m venv .venv
  )
  if errorlevel 1 goto python_error
)
call .venv\Scripts\activate.bat
if not exist .venv\.requirements-v0.5.0 (
  python -m pip install -r requirements.txt
  if errorlevel 1 goto install_error
  type nul > .venv\.requirements-v0.5.0
)
if not exist .env copy .env.example .env >nul
echo Chats and order cards sync automatically for both configured accounts.
python -c "from app.config import get_settings; print('Open http://127.0.0.1:' + str(get_settings().port))"
python -m tools.run_local_crm
pause
exit /b 0

:install_error
echo Failed to install Python dependencies.
pause
exit /b 1

:python_error
echo Python 3.13 is required to create the local environment.
pause
exit /b 1
