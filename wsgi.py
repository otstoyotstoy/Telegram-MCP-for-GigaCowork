"""WSGI-обёртка для Passenger (reg.ru): ASGI-приложение запускается через a2wsgi."""
from a2wsgi import ASGIMiddleware

from server import app as asgi_app

application = ASGIMiddleware(asgi_app)
