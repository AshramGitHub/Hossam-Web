"""الأمان: تشفير كلمات السر، الأدوار والصلاحيات، والمستخدم الحالي (بدون أي مكتبات خارجية)."""
from __future__ import annotations

import hashlib
import hmac
import secrets
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

ROLES = {"admin": "مدير النظام", "editor": "محرر", "viewer": "مشاهد"}
MIN_PASSWORD_LEN = 8
_SCHEME = "pbkdf2_sha256"
_ITERATIONS = 200_000

# الصلاحية -> الأدوار المسموح لها. تُفحص داخل طبقة الخدمات وليس بإخفاء الأزرار فقط.
PERMISSIONS: dict[str, frozenset[str]] = {
    "view": frozenset({"admin", "editor", "viewer"}),
    "create": frozenset({"admin", "editor"}),
    "edit": frozenset({"admin", "editor"}),
    "add_list_item": frozenset({"admin", "editor"}),   # إضافة قسم/جهة جديدة أثناء تسجيل مكاتبة
    "export": frozenset({"admin", "editor"}),
    "delete": frozenset({"admin"}),
    "manage_lists": frozenset({"admin", "editor"}),     # إدارة القوائم (الجهات/الأفرع/الأقسام/الأشخاص): المدير والمحرر
    "manage_users": frozenset({"admin"}),
    "view_audit": frozenset({"admin"}),
    "backup": frozenset({"admin"}),                     # أخذ النسخ الاحتياطية: المدير فقط (منع تسريب القاعدة الكاملة)
    "restore": frozenset({"admin"}),                    # استعادة نسخة (تستبدل كل البيانات): المدير فقط
    "mark_seen": frozenset({"admin"}),                  # تعليم «Seen by CO»: من حساب المدير (القائد)
    "complete_workflow": frozenset({"admin"}),          # اعتماد إنجاز العرض + إعادة فتح أي مهمة (عرض/رد): للمدير فقط
    "complete_response": frozenset({"admin", "editor"}),  # تعليم «تم الرد» (مع رقم الصادر): للمدير والمحرر
    # التوزيع الإلكتروني: الدور وحده لا يمنح حق الاطلاع على توزيعة؛ الحق يأتي من ربط الحساب بفرد و/أو فرع (distribution.py).
    # المدير يرى كل التوزيعات، والمحرر والمشاهد داخل نطاق ارتباطهما فقط. الربط لا يمنح أي صلاحية إدارية.
    "distribution_receive": frozenset({"admin", "editor", "viewer"}),
    "visits_manage": frozenset({"admin", "editor", "viewer"}),
    "voyages_manage": frozenset({"admin", "editor", "viewer"}),
    "self_service": frozenset({"admin", "editor", "viewer"}),                # تغيير كلمة مرور حسابه
}


class AppError(Exception):
    """خطأ متوقع برسالة عربية جاهزة للعرض على المستخدم."""


class PermissionDenied(AppError):
    def __init__(self, message: str = "ليس لديك صلاحية لتنفيذ هذا الإجراء."):
        super().__init__(message)


@dataclass(frozen=True)
class CurrentUser:
    id: int
    username: str
    full_name: str
    role: str
    person_id: int | None = None      # حساب فرد: الفرد المرتبط به
    branch_id: int | None = None      # حساب فرع: الفرع المرتبط به


_current: CurrentUser | None = None
_ctx_user: ContextVar[CurrentUser | None] = ContextVar("_ctx_user", default=None)
_ctx_active: ContextVar[bool] = ContextVar("_ctx_active", default=False)


def login(user: CurrentUser) -> None:
    global _current
    if _ctx_active.get():
        _ctx_user.set(user)
    else:
        _current = user


def logout() -> None:
    global _current
    if _ctx_active.get():
        _ctx_user.set(None)
    else:
        _current = None


def current() -> CurrentUser | None:
    return _ctx_user.get() if _ctx_active.get() else _current


@contextmanager
def request_user(user: CurrentUser | None):
    """عزل جلسة المستخدم لكل طلب HTTP في نسخة الويب دون التأثير على نسخة سطح المكتب."""
    t_active = _ctx_active.set(True)
    t_user = _ctx_user.set(user)
    try:
        yield
    finally:
        _ctx_user.reset(t_user)
        _ctx_active.reset(t_active)


def can(permission: str) -> bool:
    user = current()
    return user is not None and user.role in PERMISSIONS.get(permission, frozenset())


def require(permission: str) -> CurrentUser:
    user = current()
    if user is None:
        raise PermissionDenied("يجب تسجيل الدخول أولًا.")
    if not can(permission):
        raise PermissionDenied()
    return user


# ---------------------------------------------------------------- كلمات السر
def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _ITERATIONS)
    return f"{_SCHEME}${_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, iterations, salt_hex, hash_hex = stored.split("$")
        if scheme != _SCHEME:
            return False
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iterations))
        return hmac.compare_digest(digest, bytes.fromhex(hash_hex))
    except (ValueError, AttributeError):
        return False


def validate_password(password: str) -> str | None:
    """يرجع رسالة الخطأ أو None لو كلمة المرور مقبولة."""
    if len(password) < MIN_PASSWORD_LEN:
        return f"كلمة المرور يجب ألا تقل عن {MIN_PASSWORD_LEN} أحرف."
    if password != password.strip():
        return "كلمة المرور يجب ألا تبدأ أو تنتهي بمسافة."
    if not any(c.isalpha() for c in password) or not any(c.isdigit() for c in password):
        return "كلمة المرور يجب أن تحتوي على حروف وأرقام معاً."
    return None
