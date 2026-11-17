#!/bin/bash
# Для cron: каждые 5 минут убеждаемся, что воркер работает (второй экземпляр сам завершится).
#   */5 * * * * $HOME/telegram-mcp/run_worker.sh
cd "$(dirname "$0")" || exit 1
nohup ./venv/bin/python worker.py >> data/worker.stdout.log 2>&1 &
