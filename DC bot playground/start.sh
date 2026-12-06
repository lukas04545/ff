#!/usr/bin/env bash
# Starts the playground bot (creates a virtual environment on the first start).
cd "$(dirname "$0")"
if [ ! -d .venv ]; then
  python3 -m venv .venv && .venv/bin/pip install -r requirements.txt || exit 1
fi
[ -f .env ] || { cp .env.example .env; echo "Put your bot token into .env, then start again."; exit 1; }
exec .venv/bin/python bot.py
