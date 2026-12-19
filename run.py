# -*- coding: utf-8 -*-
"""TRS Workflow launcher.

- Initializes the SQLite database and imports the bundled Excel on first run.
- Starts the Waitress production server.
- Starts the Telegram bot (long polling) in a background thread.

Run:  python run.py
Env:  TRS_HOST (default 0.0.0.0), TRS_PORT (default 8000)
"""
import os
import socket
import sys
import threading


def local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def main():
    host = os.environ.get("TRS_HOST", "0.0.0.0").strip() or "0.0.0.0"
    try:
        port = int(os.environ.get("TRS_PORT", "8000"))
    except ValueError:
        port = 8000

    print("=" * 66)
    print("  TRS Workflow — إدارة المعدات والبريمات والصيانات")
    print("=" * 66)
    print("  جارٍ تهيئة قاعدة البيانات واستيراد ملف Excel أول مرة ...")
    print("  (قد يستغرق 5–15 ثانية في أول تشغيل فقط)")

    # Importing the app triggers init_db + initial Excel import (first run only)
    from app import app
    import bot as BOT

    stop_event = threading.Event()
    bot_thread = threading.Thread(
        target=BOT.poll_loop,
        kwargs={"stop_event": stop_event},
        daemon=True,
        name="telegram-bot",
    )
    bot_thread.start()

    ip = local_ip()
    print("-" * 66)
    print(f"  على هذا الجهاز : http://127.0.0.1:{port}")
    if host in ("0.0.0.0", "::"):
        print(f"  من أجهزة الشبكة: http://{ip}:{port}")
    print("  الدخول الافتراضي: admin / admin123")
    print("  غيّر كلمة المرور من: الملف الشخصي")
    print("  تليجرام: الإعدادات ← أضف Bot Token ← فعّل البوت ← احفظ")
    print("  لإيقاف التشغيل: Ctrl+C")
    print("=" * 66)

    from waitress import serve

    try:
        serve(app, host=host, port=port, threads=8, channel_timeout=120)
    except KeyboardInterrupt:
        pass
    except OSError as exc:
        print(f"\n[خطأ] تعذر تشغيل الخادم على {host}:{port} — {exc}")
        print("قد يكون المنفذ مستخدماً. جرّب:  set TRS_PORT=8080  ثم  python run.py")
        sys.exit(1)
    finally:
        stop_event.set()
        print("\nتم إيقاف التشغيل. إلى اللقاء.")


if __name__ == "__main__":
    main()
