# -*- coding: utf-8 -*-
"""WSGI entry point for hosted Python servers (gunicorn / uWSGI / PythonAnywhere / Render).

- Render: not required (render.yaml runs ``python run.py`` so the Telegram polling thread starts too).
- PythonAnywhere: paste the contents of ``deploy/pythonanywhere_wsgi.py`` into the WSGI
  configuration file of the web app (or import this module's ``application`` and set the
  TRS_BOT_MODE=webhook / TRS_PUBLIC_URL environment variables yourself).
"""
from app import app

application = app
