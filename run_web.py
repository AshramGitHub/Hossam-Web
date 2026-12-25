"""نقطة تشغيل نسخة الويب المحلية (Localhost 127.0.0.1 افتراضياً، أو وضع الشبكة الداخلية --lan بدون إنترنت).

الاستخدام:
    python run_web.py
    python run_web.py --port 8000 --no-browser
    python run_web.py --lan --port 8000 --no-browser
"""
from __future__ import annotations

import argparse
import ipaddress
import os
import socket
import threading
import time
import webbrowser

import uvicorn

LOCAL_HOST = "127.0.0.1"  # الوضع الافتراضي: محلي فقط على نفس الجهاز
LAN_HOST = "0.0.0.0"      # وضع السيرفر المحلي: متاح للأجهزة المتصلة بنفس الشبكة الداخلية


def _is_port_free(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def _pick_port(host: str, preferred: int) -> int:
    for p in range(preferred, preferred + 20):
        if _is_port_free(host, p):
            return p
    return preferred


def _detect_lan_ips() -> list[str]:
    """اكتشاف عناوين IP المحلية للجهاز بدون أي اتصال بالإنترنت."""
    found: list[str] = []

    # 1) فحص المسار الافتراضي عبر UDP محلي (لا يرسل أي حزم فعلية)
    for probe in ("10.255.255.255", "192.168.255.255"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((probe, 1))
                ip = s.getsockname()[0]
                if ip and ip not in found and not ip.startswith("127."):
                    found.append(ip)
        except OSError:
            pass

    # 2) فحص عناوين اسم الجهاز المحلي
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = str(info[4][0])
            try:
                parsed = ipaddress.ip_address(ip)
                if parsed.is_private and not parsed.is_loopback and ip not in found:
                    found.append(ip)
            except ValueError:
                pass
    except OSError:
        pass

    return found


def main() -> None:
    parser = argparse.ArgumentParser(description="تشغيل نظام المكاتبات محلياً أو كسيرفر للشبكة الداخلية")
    parser.add_argument("--port", type=int, default=int(os.environ.get("CORRESPONDENCE_PORT", "8000")))
    parser.add_argument("--no-browser", action="store_true", help="عدم فتح المتصفح تلقائياً")
    parser.add_argument(
        "--lan",
        action="store_true",
        default=os.environ.get("CORRESPONDENCE_ALLOW_LAN", "").strip().lower() in ("1", "true", "yes", "on"),
        help="تفعيل وضع السيرفر المحلي للشبكة الداخلية (يسمح للأجهزة المتصلة بنفس الشبكة بفتح النظام من المتصفح)",
    )
    parser.add_argument(
        "--https",
        action="store_true",
        default=os.environ.get("CORRESPONDENCE_HTTPS", "").strip().lower() in ("1", "true", "yes", "on"),
        help="تفعيل تشفير الاتصال HTTPS بشهادة محلية (موصى به جداً على الشبكة الداخلية)",
    )
    parser.add_argument("--ssl-cert", default=os.environ.get("CORRESPONDENCE_SSL_CERT", ""), help="مسار شهادة TLS (اختياري)")
    parser.add_argument("--ssl-key", default=os.environ.get("CORRESPONDENCE_SSL_KEY", ""), help="مسار المفتاح الخاص لـ TLS (اختياري)")
    args = parser.parse_args()

    bind_host = LAN_HOST if args.lan else LOCAL_HOST
    if args.lan:
        os.environ["CORRESPONDENCE_ALLOW_LAN"] = "1"
    else:
        os.environ.pop("CORRESPONDENCE_ALLOW_LAN", None)

    lan_ips = _detect_lan_ips() if args.lan else []
    hostname = socket.gethostname() or ""

    ssl_certfile: str | None = None
    ssl_keyfile: str | None = None
    if args.https:
        if args.ssl_cert and args.ssl_key:
            ssl_certfile = args.ssl_cert
            ssl_keyfile = args.ssl_key
        else:
            from app import crypto_utils
            c_path, k_path = crypto_utils.ensure_local_tls_cert(lan_ips=lan_ips, hostname=hostname)
            ssl_certfile = str(c_path)
            ssl_keyfile = str(k_path)

    scheme = "https" if args.https else "http"
    port = _pick_port(bind_host, args.port)
    local_url = f"{scheme}://{LOCAL_HOST}:{port}"

    print("=" * 64)
    print("  نظام إدارة المكاتبات والإشارات — نسخة الويب")
    if args.lan:
        print(f"  الوضع: سيرفر محلي للشبكة الداخلية (LAN / {scheme.upper()}) — بدون إنترنت")
        print(f"  على السيرفر نفسه : {local_url}")
        if lan_ips:
            for ip in lan_ips:
                print(f"  للأجهزة الأخرى   : {scheme}://{ip}:{port}")
        if hostname:
            print(f"  أو باسم السيرفر  : {scheme}://{hostname}:{port}")
        if args.https:
            print(f"  شهادة التشفير    : {ssl_certfile}")
        print("  ملاحظة: لو منع جدار الحماية الاتصال، اسمح للمنفذ TCP في الشبكة الخاصة.")
    else:
        print(f"  العنوان: {local_url}")
        print(f"  الوضع: محلي فقط (127.0.0.1 / {scheme.upper()}) — بدون إنترنت")
    print("  للإغلاق اضغط Ctrl+C")
    print("=" * 64)

    if not args.no_browser:
        def _open():
            time.sleep(1.1)
            webbrowser.open(local_url)
        threading.Thread(target=_open, daemon=True).start()

    uvicorn_kwargs: dict = {"host": bind_host, "port": port, "log_level": "info"}
    if ssl_certfile and ssl_keyfile:
        uvicorn_kwargs["ssl_certfile"] = ssl_certfile
        uvicorn_kwargs["ssl_keyfile"] = ssl_keyfile
    uvicorn.run("web.server:app", **uvicorn_kwargs)


if __name__ == "__main__":
    main()
