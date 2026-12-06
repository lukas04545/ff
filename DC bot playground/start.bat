@echo off
rem Starts the playground bot (creates a virtual environment on the first start).
cd /d "%~dp0"
if not exist .venv (
  py -3 -m venv .venv || python -m venv .venv
  .venv\Scripts\pip install -r requirements.txt || pause
)
if not exist .env (
  copy .env.example .env >nul
  echo Put your bot token into .env, then start again.
  pause
  exit /b 1
)
.venv\Scripts\python bot.py
pause
