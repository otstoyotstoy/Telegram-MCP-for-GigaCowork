# Этот файл копируется в ~/www/<поддомен>/passenger_wsgi.py
# Поменяйте APP_DIR и путь к python виртуального окружения под свой аккаунт.
import os
import sys

APP_DIR = os.path.expanduser("~/telegram-mcp")
INTERP = os.path.join(APP_DIR, "venv", "bin", "python")

if sys.executable != INTERP and os.path.exists(INTERP):
    os.execl(INTERP, INTERP, *sys.argv)

sys.path.insert(0, APP_DIR)
os.chdir(APP_DIR)

from wsgi import application  # noqa: E402,F401
