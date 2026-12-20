# -*- coding: utf-8 -*-
"""TRS Workflow launcher.

- Initializes the SQLite database and imports the bundled Excel on first run.
- Starts the Waitress production server.
- Starts the Telegram bot (long polling) in a background thread, unless
  TRS_BOT_MODE=webhook (hosted deployments where Telegram pushes updates to
  the app; register the webhook from Settings after saving the bot token).

Run:  python run.py
Env:  TRS_HOST (default 0.0.0.0), TRS_PORT or PORT (default 8000),
      TRS_DATA_DIR (default ./data), TRS_BOT_MODE (poll|webhook),
      TRS_PUBLIC_URL (https://your-site), TRS_BEHIND_PROXY=1, TRS_COOKIE_SECURE=1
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
    raw_port = os.environ.get("TRS_PORT") or os.environ.get("PORT") or "8000"
    try:
        port = int(raw_port)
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
    import db as D

    stop_event = threading.Event()
    bot_mode = BOT.bot_mode()
    if bot_mode == "webhook":
        print("  بوت تليجرام: وضع Webhook (يُربط تلقائياً عند حفظ الإعدادات من الموقع)")
    else:
        bot_thread = threading.Thread(
            target=BOT.poll_loop,
            kwargs={"stop_event": stop_event},
            daemon=True,
            name="telegram-bot",
        )
        bot_thread.start()

    if host in ("0.0.0.0", "::"):
        ip = local_ip()
    else:
        ip = "127.0.0.1"
    print("-" * 66)
    print(f"  قاعدة البيانات: {D.DB_PATH}")
    if host in ("0.0.0.0", "::"):
        print(f"  على هذا الجهاز : http://127.0.0.1:{port}")
        print(f"  من أجهزة الشبكة: http://{ip}:{port}")
    else:
        print(f"  العنوان المحلي : http://{host}:{port}")
    if bot_mode != "webhook":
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
        print("قد يكون المنفذ مشغولاً. جرّب:  set TRS_PORT=8080  ثم  python run.py")
        sys.exit(1)
    finally:
        stop_event.set()
        print("\nتم إيقاف التشغيل. إلى اللقاء.")


if __name__ == "__main__":
    main()
