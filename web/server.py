"""خادم الويب المحلي (FastAPI + Uvicorn) على 127.0.0.1 فقط وبدون إنترنت.

يعيد استخدام طبقة المنطق وقاعدة البيانات في app/ بالكامل مع عزل جلسات المستخدمين
لكل طلب HTTP عبر security.request_user وviewscope.request_view_as.
"""
from __future__ import annotations

import ipaddress
import mimetypes
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
import urllib.parse
from contextlib import asynccontextmanager
from dataclasses import asdict, is_dataclass
from datetime import date, datetime, time as dtime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from app import (
    attachment_store as astore,
    crew_report,
    crypto_utils,
    database as db,
    distribution,
    favorites,
    follow_report,
    links,
    reports,
    security,
    services as sv,
    viewscope,
    visits,
    voyages,
)
from app.security import AppError, CurrentUser, PermissionDenied

WEB_DIR = Path(__file__).resolve().parent
STATIC_DIR = WEB_DIR / "static"
RESOURCES_DIR = db.BASE_DIR / "app" / "resources"

COOKIE_NAME = "cs_local_session"
_ALLOWED_HOSTS = {"127.0.0.1", "localhost", "[::1]", "testserver"}
_SESSIONS_LOCK = threading.Lock()
_SESSIONS: dict[str, dict[str, Any]] = {}
_RESTORE_LOCK = threading.Lock()
_LOGIN_LOCK = threading.Lock()
_LOGIN_FAILS: dict[tuple[str, str], list[float]] = {}
_LOGIN_LOCKED_UNTIL: dict[tuple[str, str], float] = {}


def _max_login_attempts() -> int:
    return max(3, int(os.environ.get("CORRESPONDENCE_MAX_LOGIN_ATTEMPTS", "5")))


def _lockout_seconds() -> int:
    return max(60, int(os.environ.get("CORRESPONDENCE_LOCKOUT_MINUTES", "15")) * 60)


def _session_idle_seconds() -> int:
    return max(60, int(os.environ.get("CORRESPONDENCE_SESSION_IDLE_MIN", "30")) * 60)


def _session_max_seconds() -> int:
    return max(300, int(os.environ.get("CORRESPONDENCE_SESSION_MAX_HOURS", "8")) * 3600)


def _client_ip(request: Request) -> str:
    return (request.client.host if request.client else "") or "local"


def _is_https_request(request: Request) -> bool:
    return request.url.scheme == "https" or (request.headers.get("x-forwarded-proto") or "").lower() == "https"


# ---------------------------------------------------------------- Helpers
def _iso(val: Any) -> Any:
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(val, date):
        return val.isoformat()
    if isinstance(val, dtime):
        return val.strftime("%H:%M")
    if isinstance(val, Path):
        return str(val)
    if is_dataclass(val) and not isinstance(val, type):
        return _clean(asdict(val))
    if isinstance(val, dict):
        return {str(k): _clean(v) for k, v in val.items()}
    if isinstance(val, (list, tuple, set, frozenset)):
        return [_clean(v) for v in val]
    return val


_clean = _iso


def _parse_date(val: str | None) -> date | None:
    if not val:
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError as exc:
        raise AppError(f"تاريخ غير صحيح: {s}") from exc


def _parse_dt(val: str | None) -> datetime | None:
    if not val:
        return None
    s = str(val).strip().replace("T", " ")
    if not s:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(s)
    except ValueError as exc:
        raise AppError(f"تاريخ ووقت غير صحيح: {s}") from exc


def _parse_time(val: str | None) -> dtime | None:
    if not val:
        return None
    s = str(val).strip()
    if not s:
        return None
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(s, fmt).time()
        except ValueError:
            continue
    raise AppError(f"وقت غير صحيح: {s}")


def _parse_bool(val: str | bool | None) -> bool | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        return val
    low = str(val).strip().lower()
    if low in ("1", "true", "yes", "on"):
        return True
    if low in ("0", "false", "no", "off"):
        return False
    return None


def _session_data(request: Request) -> tuple[str | None, dict[str, Any] | None]:
    allow_qtok = os.environ.get("CORRESPONDENCE_ALLOW_QUERY_TOKEN", "").strip().lower() in ("1", "true", "yes")
    tok = (
        request.cookies.get(COOKIE_NAME)
        or (request.headers.get("x-session-token") or "").strip()
        or ((request.query_params.get("token") or "").strip() if allow_qtok else "")
    )
    if not tok:
        return None, None
    now = time.time()
    idle_limit = _session_idle_seconds()
    max_limit = _session_max_seconds()
    with _SESSIONS_LOCK:
        entry = _SESSIONS.get(tok)
        if not entry:
            return None, None
        created = float(entry.get("created_at") or now)
        last_seen = float(entry.get("last_seen") or now)
        if (now - last_seen) > idle_limit or (now - created) > max_limit:
            _SESSIONS.pop(tok, None)
            return None, None
        entry["last_seen"] = now
        uid = entry.get("user_id")
        view_as = entry.get("view_as")
    # Refresh user active/role state from DB so role changes or deactivation apply immediately
    with db.Session() as s:
        u = s.get(db.User, uid)
        if u is None or not u.is_active:
            with _SESSIONS_LOCK:
                _SESSIONS.pop(tok, None)
            return None, None
        cu = CurrentUser(u.id, u.username, u.full_name or "", u.role, u.person_id, u.branch_id)
    return tok, {"user": cu, "view_as": view_as}


def _create_session(user: CurrentUser) -> str:
    tok = secrets.token_urlsafe(32)
    now = time.time()
    with _SESSIONS_LOCK:
        _SESSIONS[tok] = {"user_id": user.id, "view_as": None, "created_at": now, "last_seen": now}
    return tok


def _set_cookie(request: Request, resp: Response, token: str) -> None:
    is_https = _is_https_request(request)
    resp.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=is_https,
        path="/",
    )


def _clear_cookie(request: Request, resp: Response) -> None:
    is_https = _is_https_request(request)
    resp.delete_cookie(key=COOKIE_NAME, path="/", secure=is_https, samesite="lax")


def _record_dict(rec, wf=None, fav_marks: list[dict] | None = None) -> dict[str, Any]:
    atts = []
    for a in getattr(rec, "attachments", []) or []:
        atts.append({
            "id": a.id,
            "file_name": a.file_name or "",
            "description": getattr(a, "description", "") or "",
            "kind": getattr(a, "kind", "link") or "link",
            "store": getattr(a, "store", "") or "",
            "display_path": astore.display(a),
            "is_url": links.is_url(astore.display(a)),
        })
    wf_out = None
    if wf is not None:
        wf_out = {
            "response": _clean(wf.response),
            "tasks": _clean(wf.tasks),
            "resp_tasks": _clean(wf.resp_tasks),
            "responsible": wf.responsible,
            "responsible_with_replies": wf.responsible_with_replies,
            "targets": _clean(wf.targets),
            "intended": wf.intended,
            "directed": wf.directed,
            "recipients": wf.recipients,
            "links": wf.links,
            "link_items": _clean(wf.link_items),
        }
    return {
        "id": rec.id,
        "type": rec.type,
        "number": rec.number or "",
        "code": getattr(rec, "code", "") or "",
        "title": rec.title or "",
        "date": _iso(getattr(rec, "date", None)),
        "correspondence_date": _iso(getattr(rec, "date", None)),
        "received_at": _iso(getattr(rec, "received_at", None)),
        "received_time": _iso(getattr(rec, "received_time", None)),
        "party": rec.party or "",
        "department": rec.department or "",
        "status": rec.status or "",
        "notes": rec.notes or "",
        "is_copy": bool(getattr(rec, "is_copy", False)),
        "seen_by_co": bool(getattr(rec, "seen_by_co", False)),
        "seen_by_co_at": _iso(getattr(rec, "seen_at", None)),
        "origin_entity_id": getattr(rec, "origin_entity_id", None),
        "recipient_entity_id": getattr(rec, "recipient_entity_id", None),
        "receiving_entity_id": getattr(rec, "receiving_entity_id", None),
        "intended_entity_id": getattr(rec, "intended_entity_id", None),
        "department_id": getattr(rec, "department_id", None),
        "response_required": bool(getattr(rec, "response_required", False)),
        "response_immediate": bool(getattr(rec, "response_immediate", False)),
        "response_deadline": _iso(getattr(rec, "response_deadline", None)),
        "response_status": getattr(rec, "response_status", "pending") or "pending",
        "presentation_required": bool(getattr(rec, "presentation_required", False)),
        "presentation_immediate": bool(getattr(rec, "presentation_immediate", False)),
        "presentation_deadline": _iso(getattr(rec, "presentation_deadline", None)),
        "created_by": getattr(rec, "created_by", "") or "",
        "updated_at": _iso(getattr(rec, "updated_at", None)),
        "attachments": atts,
        "wf": wf_out,
        "favorites": fav_marks or [],
    }


def _safe_filename(name: str) -> str:
    base = Path(name or "file").name
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", base).strip(" .")
    return cleaned or "attachment"


def _printable_html(inner_html: str, title: str) -> str:
    """تغليف HTML التقرير بأزرار طباعة/حفظ PDF محلية مع علامة مائية (Watermark) لردع التسريب."""
    me = security.current()
    who = f"{me.full_name} ({me.username})" if me else "system"
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    wm_text = f"{who} • {stamp}".replace("<", "").replace(">", "")
    bar = (
        '<div class="no-print" style="position:sticky;top:0;z-index:99;background:#0f172a;color:#fff;'
        'padding:10px 18px;display:flex;gap:10px;align-items:center;justify-content:space-between;'
        'font-family:Cairo,Tahoma,sans-serif;direction:rtl">'
        f'<strong>{title}</strong>'
        '<div style="display:flex;gap:8px">'
        '<button onclick="window.print()" style="background:#2563eb;color:#fff;border:0;border-radius:8px;'
        'padding:8px 16px;font-weight:700;cursor:pointer;font-family:inherit">🖨️ طباعة / حفظ PDF</button>'
        '<button onclick="window.close()" style="background:#334155;color:#fff;border:0;border-radius:8px;'
        'padding:8px 14px;cursor:pointer;font-family:inherit">إغلاق</button>'
        '</div></div>'
        f'<div class="dlp-watermark" aria-hidden="true">{wm_text}</div>'
        f'<div class="dlp-footer">نسخة مُصدرة بواسطة: {wm_text}</div>'
        '<style>'
        '.dlp-watermark{position:fixed;inset:0;pointer-events:none;z-index:50;display:flex;align-items:center;'
        'justify-content:center;font-size:34px;font-weight:800;color:rgba(15,23,42,0.06);'
        'transform:rotate(-28deg);user-select:none;white-space:nowrap;font-family:Cairo,Tahoma,sans-serif;}'
        '.dlp-footer{margin-top:18px;padding-top:8px;border-top:1px dashed #cbd5e1;font-size:11px;color:#64748b;'
        'text-align:center;font-family:Cairo,Tahoma,sans-serif;direction:rtl;}'
        '@media print{.no-print{display:none!important;}.dlp-watermark{color:rgba(15,23,42,0.09)!important;}}'
        '</style>'
    )
    if "<body" in inner_html.lower():
        return re.sub(r"(<body[^>]*>)", r"\1" + bar, inner_html, count=1, flags=re.IGNORECASE)
    return bar + inner_html


# ---------------------------------------------------------------- App & Middleware
@asynccontextmanager
async def _lifespan(_app: FastAPI):
    sv.init_app()
    yield


app = FastAPI(
    title="نظام إدارة المكاتبات والإشارات (محلي)",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=_lifespan,
)


_LAN_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.(?:local|lan|internal))?$")


def _is_lan_enabled() -> bool:
    return os.environ.get("CORRESPONDENCE_ALLOW_LAN", "").strip().lower() in ("1", "true", "yes", "on")


def _is_allowed_host(host_only: str) -> bool:
    if not host_only or host_only in _ALLOWED_HOSTS:
        return True
    if not _is_lan_enabled():
        return False
    extra = {
        h.strip().lower()
        for h in os.environ.get("CORRESPONDENCE_ALLOWED_HOSTS", "").split(",")
        if h.strip()
    }
    if host_only in extra:
        return True
    raw_ip = host_only[1:-1] if (host_only.startswith("[") and host_only.endswith("]")) else host_only
    try:
        ip = ipaddress.ip_address(raw_ip)
        return ip.is_private or ip.is_loopback or ip.is_link_local
    except ValueError:
        pass
    return bool(_LAN_HOST_RE.match(host_only))


_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _is_same_origin_request(request: Request) -> bool:
    """حماية CSRF: تتحقق من تطابق Origin/Referer مع Host في طلبات التعديل المعتمدة على الكوكي."""
    if request.method.upper() not in _MUTATING_METHODS or not request.url.path.startswith("/api/"):
        return True
    # الترويسات المخصّصة (X-Session-Token) لا يمكن تزويرها عبر نموذج متصفح عابر للنطاقات بدون CORS
    if (request.headers.get("x-session-token") or "").strip():
        return True
    allowed_hosts = {
        h.strip().lower()
        for h in (request.headers.get("host") or "", request.headers.get("x-forwarded-host") or "")
        if h and h.strip()
    }
    origin = (request.headers.get("origin") or "").strip()
    if origin:
        if origin.lower() == "null":
            return False
        parsed = urllib.parse.urlsplit(origin)
        netloc = (parsed.netloc or "").strip().lower()
        return bool(netloc and netloc in allowed_hosts)
    referer = (request.headers.get("referer") or "").strip()
    if referer:
        parsed = urllib.parse.urlsplit(referer)
        netloc = (parsed.netloc or "").strip().lower()
        return bool(netloc and netloc in allowed_hosts)
    return True


@app.middleware("http")
async def _local_security_and_session_middleware(request: Request, call_next):
    # 1) منع أي طلب من Host غير مصرّح به (محلي فقط افتراضياً، أو الشبكة الداخلية عند تفعيل --lan)
    host_hdr = (request.headers.get("host") or "").strip().lower()
    host_only = host_hdr.split(":")[0] if not host_hdr.startswith("[") else host_hdr.split("]")[0] + "]"
    if not _is_allowed_host(host_only):
        msg = (
            "الوصول مسموح من الشبكة المحلية فقط."
            if _is_lan_enabled()
            else "الوصول مسموح محلياً فقط عبر 127.0.0.1."
        )
        return JSONResponse({"detail": msg}, status_code=403)

    # 1.5) حماية CSRF: رفض طلبات التعديل القادمة من Origin أو Referer خارجي
    if not _is_same_origin_request(request):
        return JSONResponse({"detail": "طلب مرفوض لأسباب أمنية (Origin غير مطابق — حماية CSRF)."}, status_code=403)

    # 2) ربط جلسة المستخدم الحالي ووضع view_as بهذا الطلب فقط
    tok, sess = _session_data(request)
    request.state.session_token = tok
    user = sess["user"] if sess else None
    view_as_id = sess["view_as"] if sess else None

    with security.request_user(user), viewscope.request_view_as(view_as_id):
        try:
            response = await call_next(request)
        except PermissionDenied as exc:
            status = 401 if security.current() is None else 403
            response = JSONResponse({"detail": str(exc)}, status_code=status)
        except AppError as exc:
            response = JSONResponse({"detail": str(exc)}, status_code=400)

    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store, private"
        response.headers["Pragma"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; font-src 'self' data:; object-src 'none'; "
        "frame-ancestors 'self'; base-uri 'self'"
    )
    if _is_https_request(request):
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
if RESOURCES_DIR.exists():
    app.mount("/resources", StaticFiles(directory=str(RESOURCES_DIR)), name="resources")


@app.get("/", response_class=HTMLResponse)
def index_page():
    html_path = STATIC_DIR / "index.html"
    if not html_path.exists():
        return HTMLResponse("<h1>واجهة النظام غير موجودة</h1>", status_code=500)
    return HTMLResponse(html_path.read_text(encoding="utf-8"))


@app.get("/api/health")
def health():
    return {"status": "ok", "mode": "lan-offline" if _is_lan_enabled() else "localhost-offline"}


# ---------------------------------------------------------------- Auth & Scope
@app.get("/api/bootstrap")
def api_bootstrap():
    has_u = sv.has_users()
    me = security.current()
    if me is None:
        return {
            "has_users": has_u,
            "authenticated": False,
            "user": None,
            "roles": security.ROLES,
            "statuses": ["قيد المتابعة", "مغلق", "مؤرشف"],
        }
    perms = {k: security.can(k) for k in security.PERMISSIONS}
    return {
        "has_users": has_u,
        "authenticated": True,
        "user": {
            "id": me.id,
            "username": me.username,
            "full_name": me.full_name,
            "role": me.role,
            "role_label": security.ROLES.get(me.role, me.role),
            "person_id": me.person_id,
            "branch_id": me.branch_id,
        },
        "permissions": perms,
        "is_commander": sv.is_current_commander(),
        "view_mode": viewscope.get_mode(),
        "view_mode_labels": viewscope.LABELS,
        "account_info": viewscope.account_info(),
        "view_as": viewscope.view_as_info(),
        "unread_notifications": sv.notification_count(),
        "idle_lock_minutes": sv.get_idle_lock_minutes(),
        "auto_backup_keep": sv.get_auto_backup_keep(),
        "roles": security.ROLES,
        "statuses": ["قيد المتابعة", "مغلق", "مؤرشف"],
    }


@app.post("/api/auth/first-run")
def api_first_run(request: Request, payload: dict[str, Any]):
    username = str(payload.get("username") or "").strip()
    full_name = str(payload.get("full_name") or "").strip()
    password = str(payload.get("password") or "")
    sv.create_first_admin(username, full_name, password)
    ok, msg = sv.authenticate(username, password)
    if not ok:
        raise AppError(msg or "تعذّر تسجيل الدخول.")
    me = security.current()
    assert me is not None
    tok = _create_session(me)
    sv.log_security_event("login_success", "auth", me.id, {"ip": _client_ip(request), "first_run": True}, user=me)
    resp = JSONResponse({"ok": True, "username": me.username, "token": tok})
    _set_cookie(request, resp, tok)
    return resp


@app.post("/api/auth/login")
def api_login(request: Request, payload: dict[str, Any]):
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    ip = _client_ip(request)
    key = (username.lower(), ip)
    now = time.time()
    lock_secs = _lockout_seconds()
    max_attempts = _max_login_attempts()

    with _LOGIN_LOCK:
        locked_until = _LOGIN_LOCKED_UNTIL.get(key, 0.0)
        if locked_until > now:
            rem_min = max(1, int((locked_until - now + 59) // 60))
            return JSONResponse(
                {"detail": f"تم قفل تسجيل الدخول مؤقتاً بسبب تكرار المحاولات الخاطئة. حاول بعد {rem_min} دقيقة."},
                status_code=429,
            )

    ok, msg = sv.authenticate(username, password)
    if not ok:
        locked_now = False
        with _LOGIN_LOCK:
            window = [t for t in _LOGIN_FAILS.get(key, []) if (now - t) <= lock_secs]
            window.append(now)
            _LOGIN_FAILS[key] = window
            if len(window) >= max_attempts:
                _LOGIN_LOCKED_UNTIL[key] = now + lock_secs
                _LOGIN_FAILS.pop(key, None)
                locked_now = True
        sv.log_security_event(
            "login_locked" if locked_now else "login_failed",
            "auth",
            None,
            {"username": username, "ip": ip},
        )
        if locked_now:
            return JSONResponse(
                {"detail": f"تم قفل الحساب مؤقتاً لمدة {lock_secs // 60} دقيقة بعد {max_attempts} محاولات دخول خاطئة."},
                status_code=429,
            )
        return JSONResponse({"detail": msg or "بيانات الدخول غير صحيحة."}, status_code=401)

    with _LOGIN_LOCK:
        _LOGIN_FAILS.pop(key, None)
        _LOGIN_LOCKED_UNTIL.pop(key, None)

    me = security.current()
    assert me is not None
    tok = _create_session(me)
    sv.log_security_event("login_success", "auth", me.id, {"ip": ip}, user=me)
    resp = JSONResponse({"ok": True, "username": me.username, "role": me.role, "token": tok})
    _set_cookie(request, resp, tok)
    return resp


@app.post("/api/auth/logout")
def api_logout(request: Request):
    tok = getattr(request.state, "session_token", None)
    if tok:
        with _SESSIONS_LOCK:
            _SESSIONS.pop(tok, None)
    me = security.current()
    if me is not None:
        sv.log_security_event("logout", "auth", me.id, {"ip": _client_ip(request)}, user=me)
        sv.logout()
    resp = JSONResponse({"ok": True})
    _clear_cookie(request, resp)
    return resp


@app.post("/api/auth/password")
def api_change_password(payload: dict[str, Any]):
    sv.change_own_password(str(payload.get("old_password") or ""), str(payload.get("new_password") or ""))
    return {"ok": True}


@app.post("/api/scope/mode")
def api_set_scope_mode(request: Request, payload: dict[str, Any]):
    mode = viewscope.set_mode(str(payload.get("mode") or ""))
    tok = getattr(request.state, "session_token", None)
    if tok:
        with _SESSIONS_LOCK:
            if tok in _SESSIONS:
                _SESSIONS[tok]["view_as"] = None
    viewscope.clear_view_as()
    return {"mode": mode}


@app.get("/api/scope/accounts")
def api_scope_accounts():
    return {"accounts": viewscope.list_accounts()}


@app.post("/api/scope/view-as")
def api_set_view_as(request: Request, payload: dict[str, Any]):
    uid = payload.get("user_id")
    tok = getattr(request.state, "session_token", None)
    if not uid:
        viewscope.clear_view_as()
        if tok:
            with _SESSIONS_LOCK:
                if tok in _SESSIONS:
                    _SESSIONS[tok]["view_as"] = None
        return {"view_as": None}
    info = viewscope.set_view_as(int(uid))
    if tok:
        with _SESSIONS_LOCK:
            if tok in _SESSIONS:
                _SESSIONS[tok]["view_as"] = int(uid)
    return {"view_as": info}


# ---------------------------------------------------------------- Dashboard & Notifications
@app.get("/api/dashboard")
def api_dashboard(
    kind: str = "",
    seen: str = "",
    text: str = "",
    date_from: str | None = None,
    date_to: str | None = None,
    year: int | None = None,
    branch_id: int | None = None,
    origin_entity_id: int | None = None,
    intended_entity_id: int | None = None,
    recipient_entity_id: int | None = None,
):
    base_f = reports.Filters(
        kind=kind or "",
        text=text or "",
        date_from=_parse_date(date_from),
        date_to=_parse_date(date_to),
        year=year,
        branch_id=branch_id,
        origin_entity_id=origin_entity_id,
        intended_entity_id=intended_entity_id,
        recipient_entity_id=recipient_entity_id,
        scoped=True,
    )
    seen_counts = {"unseen": 0, "seen": 0, "all": 0}
    for k in ([kind] if kind in ("correspondence", "signal") else ["correspondence", "signal"]):
        c = reports.seen_counts(base_f, k)
        for sk in seen_counts:
            seen_counts[sk] += c.get(sk, 0)
    f = reports.Filters(
        kind=base_f.kind,
        text=base_f.text,
        seen=seen or "",
        date_from=base_f.date_from,
        date_to=base_f.date_to,
        year=base_f.year,
        branch_id=base_f.branch_id,
        origin_entity_id=base_f.origin_entity_id,
        intended_entity_id=base_f.intended_entity_id,
        recipient_entity_id=base_f.recipient_entity_id,
        scoped=True,
    )
    dash = reports.dashboard(f)
    vsumm = visits.summary(scoped=True)
    voy_life = voyages.statistics("all", scoped=True)["lifetime"]
    dist_pending = len(distribution.group_followup(distribution.pending_followup()))
    return _clean({
        "dashboard": dash,
        "seen_counts": seen_counts,
        "dist_pending": dist_pending,
        "visits_summary": {
            "total": len(vsumm["upcoming"]) + len(vsumm["ongoing"]) + len(vsumm["needs_report"]) + len(vsumm["completed"]),
            "upcoming": len(vsumm["upcoming"]),
            "ongoing": len(vsumm["ongoing"]),
            "needs_report": len(vsumm["needs_report"]),
            "completed": len(vsumm["completed"]),
            "followup": len(vsumm["followup"]),
            "nearest": vsumm["nearest"],
        },
        "voyages_summary": {
            "count": voy_life["count"],
            "hours": voy_life["hours"],
            "miles": voy_life["miles"],
            "needs_completion": voy_life["by_state"].get(voyages.NEEDS_COMPLETION, 0),
            "ongoing": voy_life["by_state"].get(voyages.ONGOING, 0),
        },
        "unread_notifications": sv.notification_count(),
    })


@app.get("/api/dashboard/export-excel")
def api_dashboard_export_excel(
    request: Request,
    kind: str = "",
    seen: str = "",
    text: str = "",
    date_from: str | None = None,
    date_to: str | None = None,
    branch_id: int | None = None,
    origin_entity_id: int | None = None,
):
    security.require("export")
    f = reports.Filters(
        kind=kind or "",
        seen=seen or "",
        text=text or "",
        date_from=_parse_date(date_from),
        date_to=_parse_date(date_to),
        branch_id=branch_id,
        origin_entity_id=origin_entity_id,
        scoped=True,
    )
    dash = reports.dashboard(f)
    path = reports.export_dashboard(dash)
    sv.log_security_event("export_dashboard", "dashboard", None, {"ip": _client_ip(request)})
    return FileResponse(path=str(path), filename=path.name, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.get("/api/notifications")
def api_notifications(limit: int = Query(100, ge=1, le=500)):
    items = sv.notifications(limit=limit)
    return _clean({"items": items, "unread": sv.notification_count(), "is_commander": sv.is_current_commander()})


@app.post("/api/notifications/{audit_id}/read")
def api_mark_notification_read(audit_id: int):
    sv.mark_notification_read(audit_id)
    return {"ok": True, "unread": sv.notification_count()}


@app.post("/api/notifications/read-all")
def api_mark_all_notifications_read():
    sv.mark_notifications_read()
    return {"ok": True, "unread": 0}


# ---------------------------------------------------------------- Records (Correspondence & Signals)
def _build_filters(
    text: str = "",
    ctype: str = "",
    status: str = "",
    seen: str = "",
    overdue: bool = False,
    favorites_only: bool = False,
    origin_entity_id: int | None = None,
    recipient_entity_id: int | None = None,
    intended_entity_id: int | None = None,
    directed_entity_id: int | None = None,
    branch_id: int | None = None,
    department_id: int | None = None,
    person_id: int | None = None,
    position_id: int | None = None,
    is_copy: str | bool | None = None,
    response_required: str | bool | None = None,
    response_status: str = "",
    presentation_state: str = "",
    has_attachments: str | bool | None = None,
    has_links: str | bool | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    year: int | None = None,
    scoped: bool = True,
) -> reports.Filters:
    eff_intended = intended_entity_id if intended_entity_id is not None else directed_entity_id
    return reports.Filters(
        text=text or "",
        ctype=ctype or "",
        status=status or "",
        seen=seen or "",
        overdue=bool(overdue),
        favorites_only=bool(favorites_only),
        origin_entity_id=origin_entity_id,
        recipient_entity_id=recipient_entity_id,
        intended_entity_id=eff_intended,
        branch_id=branch_id,
        department_id=department_id,
        person_id=person_id,
        position_id=position_id,
        is_copy=_parse_bool(is_copy),
        response_required=_parse_bool(response_required),
        response_status=response_status or "",
        presentation_state=presentation_state or "",
        has_attachments=_parse_bool(has_attachments),
        has_links=_parse_bool(has_links),
        date_from=_parse_date(date_from),
        date_to=_parse_date(date_to),
        year=year,
        scoped=scoped,
    )


def _related_brief(rec) -> dict[str, Any]:
    return {
        "id": rec.id,
        "type": rec.type or "",
        "number": rec.number or "",
        "title": rec.title or "",
        "date": _iso(getattr(rec, "date", None)),
        "status": rec.status or "",
    }


@app.get("/api/records/{kind}")
def api_list_records(
    kind: str,
    text: str = "",
    ctype: str = "",
    status: str = "",
    seen: str = "",
    overdue: bool = False,
    favorites_only: bool = False,
    origin_entity_id: int | None = None,
    recipient_entity_id: int | None = None,
    intended_entity_id: int | None = None,
    directed_entity_id: int | None = None,
    branch_id: int | None = None,
    department_id: int | None = None,
    person_id: int | None = None,
    position_id: int | None = None,
    is_copy: str | None = None,
    response_required: str | None = None,
    response_status: str = "",
    presentation_state: str = "",
    has_attachments: str | None = None,
    has_links: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    year: int | None = None,
    sort: str = "date_desc",
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    f = _build_filters(
        text=text,
        ctype=ctype,
        status=status,
        seen=seen,
        overdue=overdue,
        favorites_only=favorites_only,
        origin_entity_id=origin_entity_id,
        recipient_entity_id=recipient_entity_id,
        intended_entity_id=intended_entity_id,
        directed_entity_id=directed_entity_id,
        branch_id=branch_id,
        department_id=department_id,
        person_id=person_id,
        position_id=position_id,
        is_copy=is_copy,
        response_required=response_required,
        response_status=response_status,
        presentation_state=presentation_state,
        has_attachments=has_attachments,
        has_links=has_links,
        date_from=date_from,
        date_to=date_to,
        year=year,
        scoped=True,
    )
    res = reports.search_records(f, kind=kind, sort=sort, limit=limit, offset=offset)
    ids = [r.id for r in res.rows]
    favs = favorites.marks_for(kind, ids) if ids else {}
    lcounts = sv.link_counts(ids, kind=kind) if ids else {}
    rows = []
    for r in res.rows:
        d = _record_dict(r, res.wf.get(r.id), favs.get(r.id))
        d["related_count"] = lcounts.get(r.id, 0)
        rows.append(d)
    return {
        "total": res.total,
        "approx": res.approx,
        "rows": rows,
    }


@app.get("/api/records/{kind}/export-excel")
def api_export_records_excel(
    kind: str,
    text: str = "",
    ctype: str = "",
    status: str = "",
    seen: str = "",
    overdue: bool = False,
    favorites_only: bool = False,
    origin_entity_id: int | None = None,
    recipient_entity_id: int | None = None,
    intended_entity_id: int | None = None,
    directed_entity_id: int | None = None,
    branch_id: int | None = None,
    department_id: int | None = None,
    person_id: int | None = None,
    position_id: int | None = None,
    is_copy: str | None = None,
    response_required: str | None = None,
    response_status: str = "",
    presentation_state: str = "",
    has_attachments: str | None = None,
    has_links: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
):
    f = _build_filters(
        text=text,
        ctype=ctype,
        status=status,
        seen=seen,
        overdue=overdue,
        favorites_only=favorites_only,
        origin_entity_id=origin_entity_id,
        recipient_entity_id=recipient_entity_id,
        intended_entity_id=intended_entity_id,
        directed_entity_id=directed_entity_id,
        branch_id=branch_id,
        department_id=department_id,
        person_id=person_id,
        position_id=position_id,
        is_copy=is_copy,
        response_required=response_required,
        response_status=response_status,
        presentation_state=presentation_state,
        has_attachments=has_attachments,
        has_links=has_links,
        date_from=date_from,
        date_to=date_to,
        scoped=True,
    )
    res = reports.search_records(f, kind=kind, limit=None, offset=0)
    path = sv.export_excel(res.rows, kind=kind)
    return FileResponse(path=str(path), filename=path.name, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.get("/api/records/{kind}/check-duplicate")
def api_check_record_duplicate(
    kind: str,
    ctype: str = "وارد",
    number: str = "",
    exclude_id: int | None = None,
    date: str | None = None,
    party_id: int | None = None,
    title: str = "",
):
    if not (number or "").strip():
        return {"duplicates": []}
    dups = sv.find_duplicates(
        ctype=ctype or "وارد",
        number=number.strip(),
        exclude_id=exclude_id,
        kind=kind,
        rec_date=_parse_date(date),
        party_id=party_id,
        title=title or "",
    )
    return {"duplicates": [_related_brief(r) for r in dups]}


@app.get("/api/records/{kind}/{cid}/visits-voyages")
def api_record_visits_voyages(kind: str, cid: int):
    security.require("view")
    return _clean({
        "visits": visits.visits_of_record(kind, cid),
        "voyages": voyages.voyages_of_record(kind, cid),
    })


@app.get("/api/records/{kind}/{cid}")
def api_get_record(kind: str, cid: int):
    rec = sv.get(cid, kind=kind)
    if rec is None:
        raise HTTPException(status_code=404, detail="السجل غير موجود.")
    with db.Session() as s:
        wf_map = reports.load_workflow(s, kind, [rec])
    favs = favorites.marks_for(kind, [cid])
    out = _record_dict(rec, wf_map.get(cid), favs.get(cid))
    out["target_ids"] = sv.get_targets(cid, kind=kind)
    out["entity_ids"] = sv.record_entity_ids(kind, cid)
    out["presentations"] = _clean(sv.list_presentations(cid, kind=kind, purpose="present"))
    out["resp_tasks"] = _clean(sv.list_presentations(cid, kind=kind, purpose="response"))
    out["task_selection_present"] = _clean(sv.get_task_selection(cid, kind=kind, purpose="present"))
    out["task_selection_response"] = _clean(sv.get_task_selection(cid, kind=kind, purpose="response"))
    out["related"] = [_related_brief(r) for r in sv.related_records(cid, kind=kind)]
    try:
        out["review"] = _clean(distribution.record_review(kind, cid))
    except Exception:
        out["review"] = None
    return out


def _prepare_record_payload(payload: dict[str, Any]) -> tuple[dict, list[dict], list[int], dict | None, dict | None]:
    data = {
        "type": str(payload.get("type") or "وارد"),
        "number": str(payload.get("number") or "").strip(),
        "code": str(payload.get("code") or "").strip(),
        "title": str(payload.get("title") or "").strip(),
        "date": _parse_date(payload.get("date") or payload.get("correspondence_date")),
        "status": str(payload.get("status") or "قيد المتابعة"),
        "notes": str(payload.get("notes") or "").strip(),
        "is_copy": bool(payload.get("is_copy", False)),
        "received_at": _parse_date(payload.get("received_at")),
        "received_time": _parse_time(payload.get("received_time")),
        "origin_entity_id": payload.get("origin_entity_id") or None,
        "recipient_entity_id": payload.get("recipient_entity_id") or None,
        "receiving_entity_id": payload.get("receiving_entity_id") or None,
        "intended_entity_id": payload.get("intended_entity_id") or None,
        "department_id": payload.get("department_id") or None,
        "response_required": bool(payload.get("response_required", False)),
        "response_immediate": bool(payload.get("response_immediate", False)),
        "response_deadline": _parse_dt(payload.get("response_deadline")),
        "presentation_required": bool(payload.get("presentation_required", False)),
        "presentation_immediate": bool(payload.get("presentation_immediate", False)),
        "presentation_deadline": _parse_dt(payload.get("presentation_deadline")),
    }
    if payload.get("directed_entity_ids") is not None:
        data["directed_entity_ids"] = [int(x) for x in payload["directed_entity_ids"] if x]
    if payload.get("recipient_entity_ids") is not None:
        data["recipient_entity_ids"] = [int(x) for x in payload["recipient_entity_ids"] if x]
    new_links = payload.get("new_links") or []
    removed_ids = [int(x) for x in (payload.get("removed_ids") or [])]
    targets = payload.get("targets")
    tasks = payload.get("tasks")
    return data, new_links, removed_ids, targets, tasks


@app.post("/api/records/{kind}")
def api_create_record(kind: str, payload: dict[str, Any]):
    data, new_links, removed_ids, targets, tasks = _prepare_record_payload(payload)
    cid = sv.save(data, None, new_links, removed_ids, kind=kind, targets=targets, tasks=tasks)
    return {"id": cid}


@app.put("/api/records/{kind}/{cid}")
def api_update_record(kind: str, cid: int, payload: dict[str, Any]):
    data, new_links, removed_ids, targets, tasks = _prepare_record_payload(payload)
    sv.save(data, cid, new_links, removed_ids, kind=kind, targets=targets, tasks=tasks)
    return {"id": cid}


@app.delete("/api/records/{kind}/{cid}")
def api_delete_record(kind: str, cid: int):
    sv.soft_delete(cid, kind=kind)
    return {"ok": True}


@app.post("/api/records/{kind}/{cid}/favorite")
def api_toggle_favorite(kind: str, cid: int):
    on = favorites.toggle(kind, cid)
    return {"favorite": on}


@app.post("/api/records/{kind}/mark-seen")
def api_mark_seen(kind: str, payload: dict[str, Any]):
    ids = [int(x) for x in (payload.get("ids") or [])]
    res = sv.mark_seen(ids, kind=kind)
    return _clean(res)


@app.post("/api/records/{kind}/{cid}/unmark-seen")
def api_unmark_seen(kind: str, cid: int):
    sv.unmark_seen(cid, kind=kind)
    return {"ok": True}


@app.get("/api/records/{kind}/{cid}/related")
def api_get_related(kind: str, cid: int):
    return {"items": [_related_brief(r) for r in sv.related_records(cid, kind=kind)]}


@app.post("/api/records/{kind}/{cid}/related")
def api_link_related(kind: str, cid: int, payload: dict[str, Any]):
    other_id = int(payload["other_id"])
    sv.link_records(cid, other_id, kind=kind)
    return {"ok": True, "items": [_related_brief(r) for r in sv.related_records(cid, kind=kind)]}


@app.delete("/api/records/{kind}/{cid}/related/{other_id}")
def api_unlink_related(kind: str, cid: int, other_id: int):
    sv.unlink_records(cid, other_id, kind=kind)
    return {"ok": True, "items": [_related_brief(r) for r in sv.related_records(cid, kind=kind)]}


@app.get("/api/records/{kind}/{cid}/history")
def api_record_history(kind: str, cid: int):
    logs = sv.record_history(cid, kind=kind)
    return {
        "items": [
            {
                "id": a.id,
                "at": _iso(a.timestamp),
                "username": a.username or "",
                "action": a.action or "",
                "details": a.details or "",
            }
            for a in logs
        ]
    }


@app.post("/api/records/{kind}/{cid}/presentations")
def api_assign_presentation(kind: str, cid: int, payload: dict[str, Any]):
    target_type = str(payload.get("target_type") or "person")
    target_ids = [int(x) for x in (payload.get("target_ids") or []) if x]
    purpose = str(payload.get("purpose") or "present")
    added = sv.assign_presentation(cid, target_type, target_ids, kind=kind, purpose=purpose)
    return {"added": added}


@app.post("/api/records/{kind}/{cid}/reply")
def api_create_reply_record(kind: str, cid: int, payload: dict[str, Any]):
    number = str(payload.get("number") or "").strip()
    attachments = payload.get("attachments") or None
    reply_id = sv.create_reply_record(cid, number, kind=kind, attachments=attachments)
    if payload.get("link", True):
        sv.link_records(cid, reply_id, kind=kind)
    return {"id": reply_id}


# ---------------------------------------------------------------- Attachments
@app.post("/api/attachments/upload")
async def api_upload_attachment(kind: str = Query("correspondence"), file: UploadFile = File(...)):
    security.require("create")
    if kind not in db.KINDS:
        raise AppError("نوع السجل غير معروف.")
    orig_name = _safe_filename(file.filename or "attachment")
    links.check_safe_launch(orig_name)
    target_dir = db.ATTACH_DIR / kind / datetime.now().strftime("%Y-%m")
    target_dir.mkdir(parents=True, exist_ok=True)
    dest = target_dir / f"{secrets.token_hex(4)}_{orig_name}"
    with dest.open("wb") as out:
        shutil.copyfileobj(file.file, out)
    return {"name": orig_name, "link": str(dest.resolve())}


@app.post("/api/records/{kind}/{cid}/attachments")
def api_add_attachment(kind: str, cid: int, payload: dict[str, Any]):
    att_id = sv.add_attachment(
        cid,
        str(payload.get("name") or "").strip(),
        str(payload.get("link") or "").strip(),
        str(payload.get("description") or "").strip(),
        kind=kind,
    )
    return {"id": att_id}


@app.put("/api/attachments/{kind}/{att_id}")
def api_update_attachment(kind: str, att_id: int, payload: dict[str, Any]):
    link = payload.get("link")
    sv.update_attachment(
        att_id,
        str(payload.get("name") or "").strip(),
        str(payload.get("description") or "").strip(),
        str(link).strip() if link is not None else None,
        kind=kind,
    )
    return {"ok": True}


@app.delete("/api/attachments/{kind}/{att_id}")
def api_remove_attachment(kind: str, att_id: int):
    sv.remove_attachment(att_id, kind=kind)
    return {"ok": True}


def _load_attachment(kind: str, att_id: int):
    security.require("view")
    if kind not in db.KINDS:
        raise AppError("نوع السجل غير معروف.")
    A = db.KINDS[kind]["attachment"]
    with db.Session() as s:
        att = s.get(A, att_id)
        if att is None:
            raise HTTPException(status_code=404, detail="المرفق غير موجود.")
        return att


@app.get("/api/attachments/{kind}/{att_id}/file")
def api_serve_attachment(request: Request, kind: str, att_id: int, download: bool = False):
    att = _load_attachment(kind, att_id)
    target = sv.attachment_target(att)
    links.check_safe_launch(target)
    rec_id = getattr(att, "correspondence_id", None) or getattr(att, "signal_id", None)
    sv.log_security_event(
        "attachment_download" if download else "attachment_view",
        kind,
        rec_id,
        {"attachment_id": att_id, "file_name": att.file_name or "", "ip": _client_ip(request)},
    )
    if links.is_url(target):
        sv._note_attachment_opened(att, record_dist_open=sv.is_current_commander())
        return JSONResponse({"url": target})
    p = Path(target)
    if not p.exists() or not p.is_file():
        raise AppError(f"تعذّر فتح المرفق: الملف غير موجود على هذا الجهاز.\n{target}")
    sv._note_attachment_opened(att, record_dist_open=sv.is_current_commander())
    mime, _ = mimetypes.guess_type(str(p))
    disposition = "attachment" if download else "inline"
    return FileResponse(
        path=str(p),
        filename=att.file_name or p.name,
        media_type=mime or "application/octet-stream",
        content_disposition_type=disposition,
    )


@app.post("/api/attachments/{kind}/{att_id}/open-local")
def api_open_attachment_local(kind: str, att_id: int):
    att = _load_attachment(kind, att_id)
    sv.open_attachment(att)
    return {"ok": True}


# ---------------------------------------------------------------- Follow-up & Distribution
@app.get("/api/followup")
def api_followup():
    pending, done = reports.follow_up(reports.Filters(scoped=True), honor_view_as=True)
    return _clean({"pending": pending, "done": done, "view_as": viewscope.view_as_info()})


@app.get("/api/followup/export-excel")
def api_followup_export_excel(tab: str = "all", kind: str = "", text: str = ""):
    security.require("export")
    if viewscope.view_as_info() is not None:
        raise HTTPException(status_code=403, detail="تصدير مركز المتابعة معطّل أثناء وضع عرض حساب شخص.")
    if tab == "dist":
        path = distribution.export_follow_up("pending")
        return FileResponse(path=str(path), filename=path.name, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    f = reports.Filters(kind=kind or "", text=text or "", scoped=True)
    pending, done = reports.follow_up(f, honor_view_as=False)
    if tab == "done":
        path = reports.export_done_items(done)
        return FileResponse(path=str(path), filename=path.name, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    if tab == "response":
        items = [p for p in pending if p.get("purpose") == "response"]
        title = "الردود المعلّقة"
    elif tab == "late_reply":
        items = [p for p in pending if p.get("purpose") == "response" and (p.get("overdue") or p.get("state") == "overdue")]
        title = "ردود متأخرة"
    elif tab == "present":
        items = [p for p in pending if p.get("purpose") == "present"]
        title = "مهام العرض"
    elif tab == "unassigned":
        items = [p for p in pending if not p.get("presentation_id") and not p.get("pid")]
        title = "مهام لم تُسند"
    else:
        items = pending
        title = "مركز المتابعة"
    path = reports.export_items(items, title=title)
    return FileResponse(path=str(path), filename=path.name, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.post("/api/presentations/{pid}/complete")
def api_complete_presentation(pid: int, payload: dict[str, Any]):
    reply_id = payload.get("reply_id")
    no_outgoing_note = str(payload.get("no_outgoing_note") or "").strip()
    sv.complete_presentation(pid, int(reply_id) if reply_id else None, no_outgoing_note)
    return {"ok": True}


@app.post("/api/presentations/{pid}/reopen")
def api_reopen_presentation(pid: int, payload: dict[str, Any]):
    reason = str(payload.get("reason") or "").strip()
    sv.reopen_presentation(pid, reason)
    return {"ok": True}


@app.delete("/api/presentations/{pid}")
def api_remove_presentation(pid: int):
    sv.remove_presentation(pid)
    return {"ok": True}


@app.put("/api/presentations/{pid}/deadline")
def api_set_presentation_deadline(pid: int, payload: dict[str, Any]):
    dl = _parse_dt(payload.get("deadline"))
    sv.set_presentation_deadline(pid, dl)
    return {"ok": True}


@app.get("/api/followup/report-html", response_class=HTMLResponse)
def api_followup_report_html(types: str = "", party: str = "", date_from: str | None = None, date_to: str | None = None):
    if viewscope.view_as_info() is not None:
        raise HTTPException(status_code=403, detail="تقرير المتابعة معطّل أثناء وضع عرض حساب شخص.")
    sel = [t.strip() for t in types.split(",") if t.strip()] if types else None
    data = follow_report.collect(sel, _parse_date(date_from), _parse_date(date_to), party)
    html = follow_report.build_html(data["grouped"], data["meta"], word=False)
    return HTMLResponse(_printable_html(html, data["meta"]["title"]))


@app.get("/api/followup/report-word")
def api_followup_report_word(types: str = "", party: str = "", date_from: str | None = None, date_to: str | None = None):
    if viewscope.view_as_info() is not None:
        raise HTTPException(status_code=403, detail="تقرير المتابعة معطّل أثناء وضع عرض حساب شخص.")
    sel = [t.strip() for t in types.split(",") if t.strip()] if types else None
    data = follow_report.collect(sel, _parse_date(date_from), _parse_date(date_to), party)
    path = follow_report.export_word(data)
    return FileResponse(path=str(path), filename=path.name, media_type="application/msword")


@app.get("/api/distribution")
def api_distribution(status: str = "all", kind: str = "", text: str = ""):
    res = distribution.electronic_page({"status": status, "kind": kind, "text": text}, honor_view_as=True)
    return _clean(res)


@app.post("/api/distribution/confirm")
def api_distribution_confirm(payload: dict[str, Any]):
    res = distribution.confirm_distribution(
        str(payload.get("kind") or "correspondence"),
        int(payload["record_id"]),
        str(payload["target_type"]),
        int(payload["target_id"]),
    )
    return _clean(res)


@app.get("/api/distribution/timeline")
def api_distribution_timeline(kind: str, record_id: int, target_type: str, target_id: int):
    events = distribution.target_timeline(kind, record_id, target_type, target_id, honor_view_as=True)
    return _clean({"events": events})


@app.get("/api/distribution/fixed-targets")
def api_get_fixed_targets():
    security.require("manage_lists")
    return _clean(sv.get_fixed_targets(active_only=False))


@app.put("/api/distribution/fixed-targets")
def api_set_fixed_targets(payload: dict[str, Any]):
    targets = {
        "branch": [int(x) for x in (payload.get("branch") or []) if x],
        "person": [int(x) for x in (payload.get("person") or []) if x],
        "position": [int(x) for x in (payload.get("position") or []) if x],
    }
    sv.set_fixed_targets(targets)
    return {"ok": True, "targets": sv.get_fixed_targets(active_only=False)}


@app.get("/api/distribution/export-excel")
def api_export_distribution_excel(status: str = "all"):
    path = distribution.export_follow_up(status=status, honor_view_as=True)
    return FileResponse(path=str(path), filename=path.name, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ---------------------------------------------------------------- Visits
@app.get("/api/visits")
def api_list_visits(
    text: str = "",
    company_id: int | None = None,
    visit_type_id: int | None = None,
    responsible_id: int | None = None,
    branch_id: int | None = None,
    department_id: int | None = None,
    scope: str = "",
    report: str = "",
    date_from: str | None = None,
    date_to: str | None = None,
):
    rows = visits.list_visits(text=text, scoped=True)
    rows = visits.filter_visits(
        rows,
        company_id=company_id,
        visit_type_id=visit_type_id,
        responsible_id=responsible_id,
        branch_id=branch_id,
        department_id=department_id,
        scope=scope or "",
        report=report or "",
        date_from=_parse_date(date_from),
        date_to=_parse_date(date_to),
    )
    return _clean({"rows": rows})


@app.get("/api/visits/{vid}")
def api_get_visit(vid: int):
    return _clean(visits.get_visit(vid))


@app.post("/api/visits")
def api_create_visit(payload: dict[str, Any]):
    data = {
        "company_id": payload.get("company_id"),
        "visit_type_id": payload.get("visit_type_id"),
        "subject": str(payload.get("subject") or "").strip(),
        "is_general": bool(payload.get("is_general", False)),
        "start_date": _parse_date(payload.get("start_date")),
        "end_date": _parse_date(payload.get("end_date")),
        "responsible_person_id": payload.get("responsible_person_id") or None,
        "report_owner_type": payload.get("report_owner_type") or None,
        "report_owner_id": payload.get("report_owner_id") or None,
        "notes": str(payload.get("notes") or "").strip(),
    }
    vid = visits.save_visit(data, None, targets=payload.get("targets"))
    return {"id": vid}


@app.put("/api/visits/{vid}")
def api_update_visit(vid: int, payload: dict[str, Any]):
    data = {
        "company_id": payload.get("company_id"),
        "visit_type_id": payload.get("visit_type_id"),
        "subject": str(payload.get("subject") or "").strip(),
        "is_general": bool(payload.get("is_general", False)),
        "start_date": _parse_date(payload.get("start_date")),
        "end_date": _parse_date(payload.get("end_date")),
        "responsible_person_id": payload.get("responsible_person_id") or None,
        "report_owner_type": payload.get("report_owner_type") or None,
        "report_owner_id": payload.get("report_owner_id") or None,
        "notes": str(payload.get("notes") or "").strip(),
    }
    visits.save_visit(data, vid, targets=payload.get("targets"))
    return {"id": vid}


@app.delete("/api/visits/{vid}")
def api_delete_visit(vid: int):
    visits.delete_visit(vid)
    return {"ok": True}


@app.post("/api/visits/{vid}/links")
def api_visit_link_record(vid: int, payload: dict[str, Any]):
    kind = str(payload.get("kind") or "correspondence")
    record_id = int(payload["record_id"])
    role = str(payload.get("role") or "related")
    lid = visits.link_record(vid, kind, record_id, role=role)
    return {"id": lid}


@app.delete("/api/visits/{vid}/links")
def api_visit_unlink_record(vid: int, kind: str = "correspondence", record_id: int = Query(...), role: str = "related"):
    visits.unlink_record(vid, kind, record_id, role=role)
    return {"ok": True}


# ---------------------------------------------------------------- Voyages & Crew Reports
def _attach_voyage_warnings(v: dict) -> dict:
    try:
        st = v.get("start_at")
        en = v.get("end_at")
        if st and en:
            v["warnings"] = voyages.data_warnings(st, en, v.get("hours"), v.get("miles"))
        else:
            v["warnings"] = []
    except Exception:
        v["warnings"] = []
    return v


@app.get("/api/voyages")
def api_list_voyages(
    text: str = "",
    state: str = "",
    category_id: int | None = None,
    person_id: int | None = None,
    report: str = "",
    crew: str = "",
    data_state: str = "",
    date_from: str | None = None,
    date_to: str | None = None,
):
    rows = voyages.list_voyages(
        text=text,
        category_id=category_id,
        state=state or None,
        date_from=_parse_date(date_from),
        date_to=_parse_date(date_to),
        with_links=bool(person_id),
        scoped=True,
    )
    if person_id or report or crew or data_state:
        rows = voyages.filter_voyages(rows, person_id=person_id, report=report, crew=crew, data=data_state)
    for r in rows:
        _attach_voyage_warnings(r)
    return _clean({"rows": rows, "summary": voyages.summarize(rows)})


@app.get("/api/voyages/stats")
def api_voyages_stats(
    period: str = "all",
    sort_by: str = "voyages",
    branch_id: int | None = None,
    text: str = "",
    include_zero: bool = False,
    include_upcoming: bool = False,
):
    st = voyages.statistics(period=period, scoped=True)
    pst = voyages.person_statistics(
        period=period,
        sort_by=sort_by,
        branch_id=branch_id,
        text=text,
        include_zero=include_zero,
        include_upcoming=include_upcoming,
        scoped=True,
    )
    return _clean({"ship": st, "persons": pst})


@app.get("/api/voyages/stats/export-excel")
def api_voyages_stats_export(
    period: str = "all",
    sort_by: str = "hours",
    branch_id: int | None = None,
    text: str = "",
    include_zero: bool = False,
    include_upcoming: bool = False,
):
    path = voyages.export_person_statistics(
        period=period,
        sort_by=sort_by,
        branch_id=branch_id,
        text=text,
        include_zero=include_zero,
        include_upcoming=include_upcoming,
        scoped=True,
    )
    return FileResponse(path=str(path), filename=path.name, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.get("/api/voyages/{vid}")
def api_get_voyage(vid: int):
    out = voyages.get_voyage(vid)
    out["links"] = voyages.get_voyage_links(vid)
    out["members"] = voyages.get_members(vid)
    _attach_voyage_warnings(out)
    return _clean(out)


@app.post("/api/voyages")
def api_create_voyage(payload: dict[str, Any]):
    data = {
        "name": payload.get("name"),
        "topic": payload.get("topic"),
        "item_number": payload.get("item_number") or "",
        "category_id": payload.get("category_id"),
        "start_at": _parse_dt(payload.get("start_at")),
        "end_at": _parse_dt(payload.get("end_at")),
        "sea_hours": payload.get("sea_hours"),
        "nautical_miles": payload.get("nautical_miles"),
        "notes": str(payload.get("notes") or "").strip(),
    }
    if "crew_list_link" in payload:
        data["crew_list_link"] = payload.get("crew_list_link") or ""
    vid = voyages.save_voyage(data, None)
    return {"id": vid}


@app.put("/api/voyages/{vid}")
def api_update_voyage(vid: int, payload: dict[str, Any]):
    data = {
        "name": payload.get("name"),
        "topic": payload.get("topic"),
        "item_number": payload.get("item_number") or "",
        "category_id": payload.get("category_id"),
        "start_at": _parse_dt(payload.get("start_at")),
        "end_at": _parse_dt(payload.get("end_at")),
        "sea_hours": payload.get("sea_hours"),
        "nautical_miles": payload.get("nautical_miles"),
        "notes": str(payload.get("notes") or "").strip(),
    }
    if "crew_list_link" in payload:
        data["crew_list_link"] = payload.get("crew_list_link") or ""
    voyages.save_voyage(data, vid)
    return {"id": vid}


@app.delete("/api/voyages/{vid}")
def api_delete_voyage(vid: int):
    voyages.delete_voyage(vid)
    return {"ok": True}


@app.put("/api/voyages/{vid}/sea-data")
def api_voyage_sea_data(vid: int, payload: dict[str, Any]):
    voyages.set_sea_data(vid, payload.get("sea_hours"), payload.get("nautical_miles"))
    return {"ok": True}


@app.put("/api/voyages/{vid}/members")
def api_voyage_members(vid: int, payload: dict[str, Any]):
    person_ids = [int(x) for x in (payload.get("person_ids") or []) if x]
    res = voyages.set_members(vid, person_ids)
    return _clean(res)


@app.put("/api/voyages/{vid}/crew-list")
def api_voyage_crew_list(vid: int, payload: dict[str, Any]):
    raw = str(payload.get("link") or "").strip()
    if raw:
        voyages.set_crew_list(vid, raw)
    else:
        voyages.clear_crew_list(vid)
    return {"ok": True}


@app.put("/api/voyages/{vid}/report")
def api_voyage_report(vid: int, payload: dict[str, Any]):
    rid = payload.get("record_id")
    if rid:
        voyages.set_success_report(vid, int(rid))
    else:
        voyages.clear_success_report(vid)
    return {"ok": True}


@app.post("/api/voyages/{vid}/links")
def api_voyage_link_record(vid: int, payload: dict[str, Any]):
    lid = voyages.link_record(vid, str(payload.get("kind") or "correspondence"), int(payload["record_id"]))
    return {"id": lid}


@app.delete("/api/voyages/{vid}/links")
def api_voyage_unlink_record(vid: int, kind: str = "correspondence", record_id: int = Query(...)):
    voyages.unlink_record(vid, kind, record_id)
    return {"ok": True}


@app.get("/api/crew-report/html", response_class=HTMLResponse)
def api_crew_report_html(kind: str = "totals", period: str = "all", person_id: int | None = None, voyage_id: int | None = None):
    data = crew_report.collect(kind=kind, period=period, person_id=person_id, voyage_id=voyage_id)
    html = crew_report.build_html(data, word=False)
    return HTMLResponse(_printable_html(html, data["title"]))


@app.get("/api/crew-report/word")
def api_crew_report_word(kind: str = "totals", period: str = "all", person_id: int | None = None, voyage_id: int | None = None):
    data = crew_report.collect(kind=kind, period=period, person_id=person_id, voyage_id=voyage_id)
    path = crew_report.export_word(data)
    return FileResponse(path=str(path), filename=path.name, media_type="application/msword")


# ---------------------------------------------------------------- Lookups
@app.get("/api/lookups/{kind}")
def api_list_lookups(kind: str, active_only: bool = True, text: str = ""):
    rows = sv.lookup_list(kind, active_only=active_only, text=text)
    out = []
    for r in rows:
        item = {
            "id": r.id,
            "name": getattr(r, "name", "") or "",
            "is_active": bool(getattr(r, "is_active", True)),
            "sort_order": getattr(r, "sort_order", 0),
        }
        for extra in ("label", "rank", "crew_category", "branch_id", "department_id", "pool"):
            if hasattr(r, extra):
                item[extra] = getattr(r, extra)
        out.append(item)
    return {"rows": out}


@app.post("/api/lookups/{kind}")
def api_add_lookup(kind: str, payload: dict[str, Any]):
    kwargs: dict[str, Any] = {}
    for k in ("branch_id", "department_id", "rank", "crew_category", "pool", "in_both"):
        if k in payload and payload[k] not in ("", None):
            kwargs[k] = payload[k]
    item_id = sv.lookup_add(kind, str(payload.get("name") or "").strip(), **kwargs)
    return {"id": item_id}


@app.put("/api/lookups/{kind}/{item_id}")
def api_update_lookup(kind: str, item_id: int, payload: dict[str, Any]):
    kwargs: dict[str, Any] = {}
    for k in ("branch_id", "department_id", "rank", "crew_category", "pool", "in_both"):
        if k in payload:
            kwargs[k] = payload[k] if payload[k] != "" else None
    sv.lookup_update(kind, item_id, str(payload.get("name") or "").strip(), **kwargs)
    return {"ok": True}


@app.get("/api/lookups/{kind}/{item_id}/usage")
def api_lookup_usage(kind: str, item_id: int):
    security.require("view")
    return {"usage": sv.lookup_usage(kind, item_id)}


@app.post("/api/lookups/{kind}/{item_id}/active")
def api_toggle_lookup_active(kind: str, item_id: int, payload: dict[str, Any]):
    sv.lookup_set_active(kind, item_id, bool(payload.get("active", True)))
    return {"ok": True}


@app.delete("/api/lookups/{kind}/{item_id}")
def api_delete_lookup(kind: str, item_id: int):
    sv.lookup_delete(kind, item_id)
    return {"ok": True}


@app.post("/api/lookups/{kind}/{item_id}/move")
def api_move_lookup(kind: str, item_id: int, payload: dict[str, Any]):
    direction = -1 if int(payload.get("direction", 1)) < 0 else 1
    sv.lookup_move(kind, item_id, direction)
    return {"ok": True}


@app.get("/api/lookups/position/{pos_id}/holders")
def api_position_holders(pos_id: int):
    return _clean({"holders": sv.position_holders(pos_id)})


@app.get("/api/lookups/position/{pos_id}/history")
def api_position_history(pos_id: int):
    return _clean({"history": sv.position_history(pos_id)})


@app.put("/api/lookups/position/{pos_id}/holders")
def api_set_position_holders(pos_id: int, payload: dict[str, Any]):
    pids = [int(x) for x in (payload.get("person_ids") or []) if x]
    return _clean(sv.set_position_holders(pos_id, pids))


@app.get("/api/lookups/person/{person_id}/positions")
def api_person_positions(person_id: int):
    return {"position_ids": sv.person_position_ids(person_id)}


@app.put("/api/lookups/person/{person_id}/positions")
def api_set_person_positions(person_id: int, payload: dict[str, Any]):
    pids = [int(x) for x in (payload.get("position_ids") or []) if x]
    sv.set_person_positions(person_id, pids)
    return {"ok": True}


# ---------------------------------------------------------------- Admin: Users, Audit, Backup
@app.get("/api/users")
def api_list_users():
    users = sv.list_users()
    co_id = sv.commander_user_id()
    person_objs = {p.id: p for p in sv.lookup_list("person", active_only=False, pool="all")}
    branches = {b.id: b.name for b in sv.lookup_list("branch", active_only=False)}
    rows = []
    for u in users:
        p_obj = person_objs.get(u.person_id) if u.person_id else None
        p_bid = getattr(p_obj, "branch_id", None) if p_obj is not None else None
        rows.append({
            "id": u.id,
            "username": u.username,
            "full_name": u.full_name or "",
            "role": u.role,
            "role_label": security.ROLES.get(u.role, u.role),
            "is_active": bool(u.is_active),
            "is_commander": bool(u.id == co_id),
            "person_id": u.person_id,
            "branch_id": u.branch_id,
            "person_name": p_obj.label if p_obj is not None else "",
            "branch_name": branches.get(u.branch_id, "") if u.branch_id else "",
            "person_branch_name": branches.get(p_bid, "") if p_bid else "",
            "last_login": _iso(getattr(u, "last_login", None)),
        })
    return {"commander_user_id": co_id, "rows": rows}


@app.post("/api/users")
def api_create_user(payload: dict[str, Any]):
    sv.create_user(
        str(payload.get("username") or "").strip(),
        str(payload.get("full_name") or "").strip(),
        str(payload.get("password") or ""),
        str(payload.get("role") or "viewer"),
        person_id=payload.get("person_id") or None,
        branch_id=payload.get("branch_id") or None,
    )
    return {"ok": True}


@app.put("/api/users/{uid}")
def api_update_user(uid: int, payload: dict[str, Any]):
    if "username" in payload or "full_name" in payload:
        sv.update_user(uid, str(payload.get("username") or "").strip(), str(payload.get("full_name") or "").strip())
    if "role" in payload and payload["role"]:
        sv.set_user_role(uid, str(payload["role"]))
    if "is_active" in payload:
        sv.set_user_active(uid, bool(payload["is_active"]))
    if "person_id" in payload or "branch_id" in payload:
        sv.set_user_link(uid, payload.get("person_id") or None, payload.get("branch_id") or None)
    if payload.get("new_password"):
        sv.reset_password(uid, str(payload["new_password"]))
    if "is_commander" in payload:
        if payload["is_commander"]:
            sv.set_commander(uid)
        elif sv.commander_user_id() == uid:
            sv.set_commander(None)
    return {"ok": True}


@app.get("/api/audit")
def api_list_audit(
    text: str = "",
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = Query(200, ge=1, le=1000),
):
    rows = sv.list_audit(text=text, limit=limit, date_from=_parse_date(date_from), date_to=_parse_date(date_to))
    return _clean({
        "rows": [
            {
                "id": a.id,
                "timestamp": a.timestamp,
                "username": a.username,
                "action": a.action,
                "entity": a.entity,
                "entity_id": a.entity_id,
                "details": a.details or "",
            }
            for a in rows
        ]
    })


@app.get("/api/audit/verify")
def api_verify_audit():
    security.require("view_audit")
    return _clean(crypto_utils.verify_audit_chain())


@app.get("/api/audit/export-excel")
def api_export_audit_excel(
    request: Request,
    text: str = "",
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = Query(1000, ge=1, le=5000),
):
    security.require("view_audit")
    rows = sv.list_audit(text=text, limit=limit, date_from=_parse_date(date_from), date_to=_parse_date(date_to))
    sv.log_security_event("export_audit", "audit", None, {"count": len(rows), "ip": _client_ip(request)})
    path = reports.export_audit(rows, {}, lambda d: d or "")
    return FileResponse(path=str(path), filename=path.name, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.get("/api/backup/info")
def api_backup_info():
    security.require("backup")
    sinfo = sv.storage_info()
    bstat = sv.backup_status()
    db_sessions = sv.active_sessions(include_me=True)
    with _SESSIONS_LOCK:
        web_count = len(_SESSIONS)
    return _clean({
        "storage": sinfo,
        "backup_status": bstat,
        "paths": {
            "database": str(db.DB_PATH),
            "attachments": str(db.ATTACH_DIR),
            "backups": str(sv.default_backup_dir()),
            "auto_backup_dir": str(sv.auto_backup_dir()),
            "exports": str(db.EXPORT_DIR),
            "logs": str(getattr(db, "LOG_DIR", getattr(db, "LOGS_DIR", db.DATA_DIR / "logs"))),
        },
        "active_sessions": [
            {
                "username": getattr(x, "username", ""),
                "machine": getattr(x, "machine", ""),
                "started_at": _iso(getattr(x, "started_at", None)),
                "last_seen": _iso(getattr(x, "last_seen", None)),
            }
            for x in db_sessions
        ],
        "active_web_sessions": web_count,
    })


@app.put("/api/backup/auto-dir")
def api_set_auto_backup_dir(payload: dict[str, Any]):
    security.require("backup")
    raw = str(payload.get("path") or "").strip()
    new_dir = sv.set_auto_backup_dir(raw or None)
    return {"ok": True, "auto_backup_dir": str(new_dir)}


@app.post("/api/backup/inspect")
async def api_inspect_backup(file: UploadFile = File(...), password: str = Form("")):
    if sv.has_users():
        security.require("restore")
    raw = await file.read()
    encrypted = crypto_utils.is_encrypted_backup(raw)
    if encrypted:
        if not password.strip():
            return {"encrypted": True, "requires_password": True}
        raw = crypto_utils.decrypt_backup_bytes(raw, password)
    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
        tmp.write(raw)
        tmp_path = Path(tmp.name)
    try:
        info = sv.inspect_backup_archive(tmp_path)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
    info_out = dict(info) if isinstance(info, dict) else {"info": info}
    info_out["encrypted"] = encrypted
    return _clean(info_out)


@app.post("/api/backup/weekly-now")
def api_weekly_backup_now(request: Request):
    security.require("backup")
    path = sv.weekly_backup(keep=8, force=True)
    sv.log_security_event(
        "backup_weekly_manual",
        "system",
        None,
        {"filename": path.name if path else "", "ip": _client_ip(request)},
    )
    return _clean({"ok": True, "path": str(path) if path else "", "filename": path.name if path else ""})


@app.post("/api/backup/quick")
def api_quick_backup(request: Request, include_files: bool = True):
    security.require("backup")
    pwd = (request.headers.get("x-backup-password") or "").strip()
    path = sv.quick_backup(include_files=include_files)
    sv.log_security_event(
        "backup_download",
        "system",
        None,
        {"include_files": include_files, "encrypted": bool(pwd), "ip": _client_ip(request)},
    )
    if pwd:
        enc_bytes = crypto_utils.encrypt_backup_bytes(path.read_bytes(), pwd)
        enc_name = path.stem + ".csbak"
        return Response(
            content=enc_bytes,
            media_type="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{enc_name}"'},
        )
    return FileResponse(path=str(path), filename=path.name, media_type="application/zip")


@app.post("/api/backup/restore")
async def api_restore_backup(request: Request, file: UploadFile = File(...), password: str = Form("")):
    fresh = not sv.has_users()
    if not fresh:
        security.require("restore")
    raw = await file.read()
    encrypted = crypto_utils.is_encrypted_backup(raw)
    if encrypted:
        raw = crypto_utils.decrypt_backup_bytes(raw, password)
    with _RESTORE_LOCK:
        with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
            tmp.write(raw)
            tmp_path = Path(tmp.name)
        try:
            res = sv.restore_from_archive(tmp_path)
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    if not fresh:
        sv.log_security_event("backup_restore", "system", None, {"encrypted": encrypted, "ip": _client_ip(request)})
    return _clean({"ok": True, "result": res, "encrypted": encrypted})


# ---------------------------------------------------------------- Morning Report (التقرير الصباحي)
@app.get("/api/morning-report")
def api_morning_report(scoped: bool = False):
    from app import morning_report as mr
    return _clean(mr.collect(scoped=scoped))


@app.post("/api/morning-report/html")
def api_morning_report_html(payload: dict[str, Any]):
    from app import morning_report as mr
    data = mr.collect(scoped=bool(payload.get("scoped", False)))
    sel = payload.get("selected_only")
    selected_only = (str(sel[0]), int(sel[1])) if isinstance(sel, list) and len(sel) == 2 else None
    html = mr.build_html(
        data,
        only_with_delays=bool(payload.get("only_with_delays", True)),
        groups=payload.get("groups") or None,
        types=payload.get("types") or None,
        show_kpis=bool(payload.get("show_kpis", True)),
        include_details=bool(payload.get("include_details", False)),
        selected_only=selected_only,
        custom_title=str(payload.get("custom_title") or ""),
        show_signature=bool(payload.get("show_signature", True)),
        for_browser=True,
    )
    html = _printable_html(html, str(payload.get("title") or "التقرير الصباحي — بيان متأخرات المركب"))
    return HTMLResponse(content=html)


@app.post("/api/morning-report/export-excel")
def api_morning_report_excel(payload: dict[str, Any]):
    from app import morning_report as mr
    data = mr.collect(scoped=bool(payload.get("scoped", False)))
    path = mr.export_excel(data, only_with_delays=bool(payload.get("only_with_delays", True)))
    return FileResponse(path=str(path), filename=path.name, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ---------------------------------------------------------------- Years, Security Settings & Daily Backup
@app.get("/api/years")
def api_available_years(kind: str | None = None):
    return {"years": sv.available_years(kind or None)}


@app.post("/api/auth/verify-password")
def api_verify_password(payload: dict[str, Any]):
    ok = sv.verify_current_password(str(payload.get("password") or ""))
    return {"ok": ok}


@app.get("/api/settings/security")
def api_get_security_settings():
    security.require("view")
    return {
        "auto_backup_keep": sv.get_auto_backup_keep(),
        "auto_backup_keep_options": list(sv.AUTO_BACKUP_KEEP_OPTIONS),
        "idle_lock_minutes": sv.get_idle_lock_minutes(),
        "idle_lock_options": [{"minutes": m, "label": lbl} for m, lbl in sv.IDLE_LOCK_OPTIONS],
    }


@app.post("/api/settings/security")
def api_set_security_settings(payload: dict[str, Any]):
    if "auto_backup_keep" in payload and payload["auto_backup_keep"] is not None:
        sv.set_auto_backup_keep(int(payload["auto_backup_keep"]))
    if "idle_lock_minutes" in payload and payload["idle_lock_minutes"] is not None:
        sv.set_idle_lock_minutes(int(payload["idle_lock_minutes"]))
    return api_get_security_settings()


@app.post("/api/backup/daily-now")
def api_daily_backup_now(request: Request):
    security.require("backup")
    path = sv.auto_backup(force=True)
    sv.log_security_event("backup_daily_manual", "system", None, {"path": str(path) if path else "", "ip": _client_ip(request)})
    return _clean({"ok": True, "path": str(path) if path else "", "status": sv.backup_status()})


# ---------------------------------------------------------------- Attachment Maintenance Pro
@app.get("/api/attachments/health")
def api_attachments_health():
    return _clean(sv.check_attachments_health())


@app.post("/api/attachments/convert-relative")
def api_attachments_convert_relative():
    return _clean(sv.convert_attachments_to_relative())


@app.post("/api/attachments/relink-prefix")
def api_attachments_relink_prefix(payload: dict[str, Any]):
    return _clean(sv.relink_attachments_prefix(str(payload.get("old_prefix") or ""), str(payload.get("new_prefix") or "")))


@app.post("/api/attachments/smart-relink")
def api_attachments_smart_relink(payload: dict[str, Any]):
    return _clean(sv.smart_relink_in_folder(str(payload.get("folder") or "")))


@app.post("/api/attachments/collect-external")
def api_attachments_collect_external():
    return _clean(sv.collect_external_attachments())


@app.get("/api/attachments/export-health")
def api_attachments_export_health():
    path = sv.export_attachments_health()
    return FileResponse(path=str(path), filename=path.name, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


# ---------------------------------------------------------------- Quick Lookup Move-To
@app.post("/api/lookups/{kind}/{item_id}/move-to")
def api_lookup_move_to(kind: str, item_id: int, payload: dict[str, Any]):
    sv.lookup_move_to(kind, item_id, int(payload.get("position") or 1))
    return {"ok": True}
