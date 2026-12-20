# -*- coding: utf-8 -*-
"""PythonAnywhere WSGI configuration — paste this whole file into the Web tab's WSGI file.

PythonAnywhere creates a file like /var/www/<username>_pythonanywhere_com_wsgi.py; replace
its contents with this file. It assumes the project lives at ~/trs-workflow and runs the
Telegram bot in webhook mode (no always-on polling process needed on free accounts).

The public site URL used for webhook registration is taken automatically from the browser
address when you save the Telegram settings (works for both .pythonanywhere.com and
.eu.pythonanywhere.com accounts). Set TRS_PUBLIC_URL only if you need to override it.
"""
import os
import sys

HOME = os.environ.get("TRS_HOME") or os.path.expanduser("~")
PROJECT = os.path.join(HOME, "trs-workflow")

if PROJECT not in sys.path:
    sys.path.insert(0, PROJECT)

os.environ.setdefault("TRS_BOT_MODE", "webhook")
os.environ.setdefault("TRS_COOKIE_SECURE", "1")
os.environ.setdefault("TRS_BEHIND_PROXY", "1")

from app import app as application  # noqa: E402
