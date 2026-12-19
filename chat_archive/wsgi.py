"""Entry point for gunicorn: chat_archive.wsgi:app"""
from .app import create_app

app = create_app()
