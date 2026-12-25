"""منطق البرنامج: بحث، حفظ، مرفقات، تصدير، نسخ احتياطي، مستخدمون وصلاحيات، وسجل العمليات.
كل عملية تفحص صلاحية المستخدم الحالي هنا (وليس في الواجهة فقط)."""
from __future__ import annotations

import getpass
import hashlib
import json
import logging
import os
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import time
import uuid
import webbrowser
import zipfile
from datetime import date, datetime, timedelta
from datetime import time as dtime
from pathlib import Path

from sqlalchemy import and_, func, or_, select, text, update
from sqlalchemy.orm import selectinload

from . import attachment_store as astore, clock, database as _db, dist_rules, links, migrations, security, textutil, workflow
from .database import (STORAGE_IS_NETWORK, AppSession, FixedDistributionTarget, RecordOpen, db_lock, ATTACH_DIR, BACKUP_DIR, DATA_DIR, DB_PATH, EXPORT_DIR, LOG_DIR, SETTINGS_PATH,
                       KINDS, Attachment, AuditLog, Base, Branch, Company, Correspondence, Department, Entity, RecordEntity, Visit, VisitType, VoyageCategory,
                       DistributionEvent, Person, Position, PositionPerson, Presentation, RecordTargetLog, NotificationRead, RecordLink, RecordTarget, Session, Signal, User, engine)
from .security import AppError, CurrentUser, PermissionDenied, require

log = logging.getLogger(__name__)

TYPES = ["وارد", "صادر"]
STATUSES = ["جديدة", "قيد الإجراء", "تم الرد", "مغلقة", "مؤجلة", "ملغاة"]
IMPORTANCE = ["عادية", "مهمة", "عاجلة"]
CONFIDENTIALITY = ["عادية", "سرية", "سرية جدًا"]

FIELD_LABELS = {"type": "النوع", "number": "الرقم", "code": "الكود", "date": "التاريخ", "title": "العنوان",
                "subject": "الموضوع", "department_id": "القسم", "origin_entity_id": "الجهة المرسلة", "directed_entity_id": "الجهة الوارد إليها",
                "recipient_entity_id": "الجهة الموجهة إليها", "receiving_entity_id": "الجهة المستلمة فعليًا",
                "is_copy": "نسخة للعلم", "received_at": "وقت الاستلام", "received_time": "وقت الاستلام المسجَّل", "status": "الحالة",
                "importance": "الأهمية", "confidentiality": "السرية", "employee": "الضابط المسؤول", "notes": "ملاحظات",
                "response_required": "يتطلب ردًا", "response_immediate": "الرد فورًا", "response_deadline": "موعد الرد",
                "presentation_required": "العرض مطلوب", "presentation_immediate": "العرض فورًا",
                "presentation_deadline": "موعد العرض"}

# حقول الربط بالقوائم: الحقل -> (جدول القائمة، الاسم المعروض في الرسائل)
REF_FIELDS = {"department_id": (Department, "القسم"), "origin_entity_id": (Entity, "الجهة المرسلة"),
              "recipient_entity_id": (Entity, "الجهة الموجهة إليها"),
              "receiving_entity_id": (Entity, "الجهة المستلمة فعليًا"),
              "directed_entity_id": (Entity, "الجهة الوارد إليها")}
LOOKUPS = {"entity": (Entity, "الجهات"), "branch": (Branch, "القيادة/الأفرع"),
           "department": (Department, "الأقسام"), "person": (Person, "الأشخاص"),
           "company": (Company, "الشركات"), "visit_type": (VisitType, "توصيفات الزيارات"),
           "voyage_category": (VoyageCategory, "بنود طلعات الإبحار"), "position": (Position, "الأعمال الإضافية"),
           "voyage_crew": (Person, "طاقم السفينة أثناء طلعات الإبحار")}
# قائمتان على جدول الأشخاص نفسه (persons.pool): «person» = طاقم السفينة (التوزيعات والاختيارات العامة)، «voyage_crew» = المشاركون في طلعات الإبحار.
PERSON_KINDS = ("person", "voyage_crew")
POOLS_OF = {"person": ("main", "both"), "voyage_crew": ("voyage", "both")}


def init_app() -> None:
    """إنشاء المجلدات وقاعدة البيانات والجداول (مع ترحيل آمن للقاعدة القديمة)."""
    for folder in (BACKUP_DIR, EXPORT_DIR, LOG_DIR):
        folder.mkdir(parents=True, exist_ok=True)
    try:
        who = "".join(c for c in getpass.getuser() if c.isalnum() or c in "-_") or "user"
    except Exception:
        who = "user"
    logging.basicConfig(filename=LOG_DIR / f"application_{who}.log", level=logging.INFO, encoding="utf-8",
                        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")      # سجل لكل مستخدم ويندوز (تعدد الجلسات)
    logging.raiseExceptions = False
    with db_lock():
        migrations.run(DB_PATH, BACKUP_DIR)  # نسخة احتياطية موثّقة ثم ترحيل (أو تراجع كامل عند الفشل)
        Base.metadata.create_all(engine)
        migrations.stamp(DB_PATH)
    from . import crypto_utils
    crypto_utils.ensure_audit_chain_table()
    astore.try_config()                        # ينشئ storage.json بالقيم المثال لو غير موجود (ولا يمنع التشغيل لو غير صالح)
    from . import visits                       # توصيفات الزيارة الأساسية (تُزرع مرة واحدة لو القائمة فارغة)
    visits.seed_defaults()


# ---------------------------------------------------------------- سجل العمليات
def _audit(s, action: str, entity: str = "", entity_id: int | None = None, details: dict | None = None,
           user=None) -> None:
    """يضيف سطرًا في سجل العمليات داخل نفس المعاملة مع توقيعه في سلسلة السلامة. لا يُسجَّل أي كلمة سر أبدًا."""
    actor = user or security.current()
    row = AuditLog(user_id=actor.id if actor else None, username=actor.username if actor else "",
                   action=action, entity=entity, entity_id=entity_id,
                   details=json.dumps(details, ensure_ascii=False, default=str) if details else "")
    s.add(row)
    from . import crypto_utils
    crypto_utils.sign_audit_row(s, row)


def log_security_event(action: str, entity: str = "auth", entity_id: int | None = None,
                       details: dict | None = None, user=None) -> None:
    """تسجيل حدث أمني أو حدث وصول/تصدير بيانات (DLP) في معاملة مستقلة."""
    with Session() as s:
        _audit(s, action, entity, entity_id, details, user=user)
        s.commit()


def list_audit(text: str = "", limit: int | None = 500, date_from: date | None = None,
               date_to: date | None = None) -> list[AuditLog]:
    """سجل الأحداث (للمدير): بحث نصي ونطاق تاريخ. limit=None لكل النتائج (للتصدير)."""
    require("view_audit")
    query = select(AuditLog)
    if date_from:
        query = query.where(AuditLog.timestamp >= datetime.combine(date_from, datetime.min.time()))
    if date_to:
        query = query.where(AuditLog.timestamp <= datetime.combine(date_to, datetime.max.time()))
    for word in text.split():
        like = f"%{word}%"
        query = query.where(or_(AuditLog.username.like(like), AuditLog.action.like(like),
                                AuditLog.entity.like(like), AuditLog.details.like(like)))
    with Session() as s:
        query = query.order_by(AuditLog.id.desc())
        if limit:
            query = query.limit(limit)
        return list(s.scalars(query).all())


# ---------------------------------------------------------------- المستخدمون
def has_users() -> bool:
    with Session() as s:
        return s.scalars(select(User.id)).first() is not None


def _validate_username(name: str) -> str:
    name = name.strip()
    if not 3 <= len(name) <= 60 or any(c.isspace() for c in name):
        raise AppError("اسم المستخدم يجب أن يكون من 3 إلى 60 حرفًا بدون مسافات.")
    return name


def _check_links(s, person_id: int | None, branch_id: int | None) -> None:
    """ربط الحساب بفرد و/أو بفرع (اختيار أحدهما لا يمنع الآخر): الفرد والفرع موجودان والفرد فعّال. نطاق الرؤية يعتمد على هذا الربط لا على الدور."""
    if person_id:
        person = s.get(Person, person_id)
        if person is None:
            raise AppError("الفرد المرتبط غير موجود.")
        if not person.is_active:
            raise AppError(f"الفرد «{person.name}» معطّل ولا يمكن ربط حساب به.")
    if branch_id and s.get(Branch, branch_id) is None:
        raise AppError("الفرع المرتبط غير موجود.")


def _insert_user(s, username: str, full_name: str, password: str, role: str,
                 person_id: int | None = None, branch_id: int | None = None) -> User:
    if role not in security.ROLES:
        raise AppError("الدور غير صحيح.")
    _check_links(s, person_id, branch_id)
    error = security.validate_password(password)
    if error:
        raise AppError(error)
    username = _validate_username(username)
    if s.scalars(select(User.id).where(func.lower(User.username) == username.lower())).first():
        raise AppError("اسم المستخدم مستخدم من قبل.")
    user = User(username=username, full_name=full_name.strip()[:120],
                password_hash=security.hash_password(password), role=role,
                person_id=person_id or None, branch_id=branch_id or None)
    s.add(user)
    s.flush()
    return user


def create_first_admin(username: str, full_name: str, password: str) -> None:
    """إنشاء حساب المدير في أول تشغيل فقط (لا يعمل لو يوجد أي مستخدم)."""
    with Session() as s, s.begin():
        if s.scalars(select(User.id)).first() is not None:
            raise PermissionDenied("يوجد مستخدمون بالفعل.")
        user = _insert_user(s, username, full_name, password, "admin")
        _audit(s, "first_admin", "user", user.id, {"المستخدم": user.username}, user=user)


def create_user(username: str, full_name: str, password: str, role: str,
                person_id: int | None = None, branch_id: int | None = None) -> None:
    require("manage_users")
    with Session() as s, s.begin():
        user = _insert_user(s, username, full_name, password, role, person_id, branch_id)
        details = {"المستخدم": user.username, "الدور": role}
        if person_id:
            details["الفرد المرتبط"] = s.get(Person, person_id).label
        if branch_id:
            details["الفرع المرتبط"] = s.get(Branch, branch_id).name
        _audit(s, "user_create", "user", user.id, details)


_LOGIN_LOCKOUTS: dict[str, dict[str, float]] = {}


def _desktop_max_attempts() -> int:
    try:
        return max(3, int(os.environ.get("CORRESPONDENCE_MAX_LOGIN_ATTEMPTS", "5")))
    except ValueError:
        return 5


def _desktop_lockout_seconds() -> int:
    try:
        return max(60, int(os.environ.get("CORRESPONDENCE_LOCKOUT_MINUTES", "15")) * 60)
    except ValueError:
        return 900


def reset_login_lockout(username: str | None = None) -> None:
    """مسح عداد المحاولات الفاشلة (للاختبارات أو بعد إعادة التعيين)."""
    if username is None:
        _LOGIN_LOCKOUTS.clear()
    else:
        _LOGIN_LOCKOUTS.pop(username.strip().lower(), None)


def authenticate(username: str, password: str, *, enforce_lockout: bool = False) -> tuple[bool, str]:
    """تسجيل الدخول. يرجع (نجح؟، رسالة). الرسالة عامة حتى لا تكشف وجود الحساب."""
    failed = "اسم المستخدم أو كلمة المرور غير صحيحة، أو الحساب غير مفعّل."
    username = username.strip()
    key = username.lower()
    now_ts = time.monotonic()
    if enforce_lockout and key:
        entry = _LOGIN_LOCKOUTS.get(key)
        if entry and entry.get("until", 0.0) > now_ts:
            rem = max(1, int((entry["until"] - now_ts + 59) // 60))
            return False, f"تم قفل تسجيل الدخول مؤقتًا لكثرة المحاولات الفاشلة. أعد المحاولة بعد {rem} دقيقة."
    with Session() as s, s.begin():
        user = s.scalars(select(User).where(func.lower(User.username) == key)).first()
        if user is None or not user.is_active or not security.verify_password(password, user.password_hash):
            _audit(s, "login_failed", "user", user.id if user else None, {"المستخدم": username[:60]},
                   user=CurrentUser(user.id, user.username, "", user.role) if user else None)
            if enforce_lockout and key:
                entry = _LOGIN_LOCKOUTS.get(key) or {"count": 0, "until": 0.0}
                if entry.get("until", 0.0) <= now_ts and entry.get("count", 0) >= _desktop_max_attempts():
                    entry = {"count": 0, "until": 0.0}
                entry["count"] = int(entry.get("count", 0)) + 1
                if entry["count"] >= _desktop_max_attempts():
                    entry["until"] = now_ts + _desktop_lockout_seconds()
                    _LOGIN_LOCKOUTS[key] = entry
                    mins = max(1, _desktop_lockout_seconds() // 60)
                    return False, f"تم قفل تسجيل الدخول مؤقتًا لمدة {mins} دقيقة بعد عدة محاولات فاشلة."
                _LOGIN_LOCKOUTS[key] = entry
            return False, failed
        if enforce_lockout and key:
            _LOGIN_LOCKOUTS.pop(key, None)
        user.last_login = clock.now()
        security.login(CurrentUser(user.id, user.username, user.full_name, user.role, user.person_id, user.branch_id))
        _audit(s, "login", "user", user.id)
    return True, ""


def logout() -> None:
    if security.current():
        with Session() as s, s.begin():
            _audit(s, "logout", "user", security.current().id)
    from . import viewscope
    viewscope.clear_view_as()
    security.logout()


def user_sort_key(s, user: User) -> tuple:
    """مفتاح ترتيب موحّد للمستخدمين و«عرض حساب شخص»:
    1) الحسابات المرتبطة بفرع (مباشرة أو عبر الشخص) حسب ترتيب الفرع (Branch.sort_order ثم الاسم).
    2) الحسابات بدون فرع في الأواخر، مرتّبة حسب ترتيب العمل الإضافي للشخص صاحب الحساب (Position.sort_order ثم الاسم).
    3) الحسابات بلا فرع وبلا عمل إضافي في النهاية أبجديًا."""
    person = s.get(Person, user.person_id) if user.person_id else None
    branch_id = user.branch_id or (person.branch_id if person is not None else None)
    branch = s.get(Branch, branch_id) if branch_id else None
    name_key = (user.full_name or user.username or "", user.username or "")
    if branch is not None:
        bo = branch.sort_order or 0
        return (0, 1 if bo == 0 else 0, bo, branch.name or "", *name_key)
    if person is not None:
        pos = s.scalars(select(Position).join(PositionPerson, PositionPerson.position_id == Position.id).where(
            PositionPerson.person_id == person.id, PositionPerson.valid_to.is_(None)
        ).order_by(Position.sort_order == 0, Position.sort_order, Position.name)).first()
        if pos is not None:
            po = pos.sort_order or 0
            return (1, 1 if po == 0 else 0, po, pos.name or "", *name_key)
    return (2, 0, 0, "", *name_key)


def list_users() -> list[User]:
    require("manage_users")
    with Session() as s:
        users = list(s.scalars(select(User)).all())
        users.sort(key=lambda u: user_sort_key(s, u))
        return users


def commander_user_id() -> int | None:
    """معرّف حساب القائد (واحد فقط) أو None لو لم يُعيَّن."""
    with Session() as s:
        return s.scalars(select(User.id).where(User.is_commander.is_(True))).first()


def is_current_commander() -> bool:
    me = security.current()
    if me is None:
        return False
    with Session() as s:
        user = s.get(User, me.id)
        return bool(user is not None and user.is_active and user.is_commander)


def set_commander(uid: int | None) -> None:
    """تعيين «القائد» (حساب واحد فقط، المدير وحده يعيّنه). uid=None يلغي التعيين. لا يغيّر دور أي حساب ولا يمنح القائد صلاحيات إدارية:
    الدور (مدير/محرر/مشاهد) يبقى كما هو؛ القائد مجرد حساب تُسجَّل له «Seen by CO» تلقائيًا عند فتح تفاصيل السجل."""
    require("manage_users")
    with Session() as s, s.begin():
        old = s.scalars(select(User).where(User.is_commander.is_(True))).all()
        if uid is None:
            if not old:
                return
            for u in old:
                u.is_commander = False
            _audit(s, "commander_set", "user", old[0].id, {"المستخدم": old[0].username, "الإجراء": "إلغاء تعيين القائد"})
            return
        user = _get_user(s, uid)
        if not user.is_active:
            raise AppError("لا يمكن تعيين حساب معطّل قائدًا. فعّل الحساب أولًا.")
        if user.is_commander and len(old) == 1:
            return
        for u in old:
            u.is_commander = False
        user.is_commander = True
        _audit(s, "commander_set", "user", user.id, {"المستخدم": user.username, "الإجراء": "تعيين القائد",
                                                      "السابق": "، ".join(u.username for u in old) or "—"})


def _active_admins(s) -> int:
    return s.scalar(select(func.count()).select_from(User).where(User.role == "admin", User.is_active.is_(True))) or 0


def _get_user(s, uid: int) -> User:
    user = s.get(User, uid)
    if user is None:
        raise AppError("المستخدم غير موجود.")
    return user


def set_user_role(uid: int, role: str) -> None:
    me = require("manage_users")
    if role not in security.ROLES:
        raise AppError("الدور غير صحيح.")
    with Session() as s, s.begin():
        user = _get_user(s, uid)
        if user.id == me.id:
            raise AppError("لا يمكنك تغيير دورك بنفسك.")
        if user.role == "admin" and role != "admin" and user.is_active and _active_admins(s) <= 1:
            raise AppError("لا يمكن تغيير دور آخر مدير فعّال في النظام.")
        old, user.role = user.role, role
        _audit(s, "user_role", "user", user.id, {"المستخدم": user.username, "من": old, "إلى": role})


def update_user(uid: int, username: str, full_name: str) -> None:
    """تعديل اسم المستخدم والاسم الكامل (للمدير). لا يمس كلمة السر ولا الدور ولا الربط ولا الصلاحيات. اسم المستخدم فريد (بلا اعتبار لحالة الأحرف).
    سجل العمليات يحتفظ بالحساب عبر رقمه (والأسماء القديمة ظاهرة في الأحداث القديمة)، وأحداث «فتح المرفق» (Seen by CO) تتبع الاسم الجديد.
    من يعدّل حسابه بنفسه تتحدث جلسته فورًا."""
    me = require("manage_users")
    new_name, full = _validate_username(username), " ".join((full_name or "").split())[:120]
    with Session() as s, s.begin():
        user = _get_user(s, uid)
        if s.scalars(select(User.id).where(func.lower(User.username) == new_name.lower(), User.id != user.id)).first():
            raise AppError("اسم المستخدم مستخدم من قبل.")
        old_name, old_full = user.username, user.full_name
        if (old_name, old_full) == (new_name, full):
            return
        user.username, user.full_name = new_name, full
        if old_name != new_name:                                           # من فتح المرفقات يبقى هو نفسه بعد تغيير الاسم
            s.execute(RecordOpen.__table__.update().where(RecordOpen.username == old_name).values(username=new_name))
        details = {"المستخدم": new_name}
        if old_name != new_name:
            details["اسم المستخدم"] = {"من": old_name, "إلى": new_name}
        if old_full != full:
            details["الاسم الكامل"] = {"من": old_full, "إلى": full}
        _audit(s, "user_update", "user", user.id, details)
        if user.id == me.id:
            security.login(CurrentUser(user.id, user.username, user.full_name, user.role, user.person_id, user.branch_id))


def set_user_link(uid: int, person_id: int | None, branch_id: int | None) -> None:
    """ربط حساب بفرد و/أو فرع (أحدهما أو كليهما) أو فك الربط. يسري على الجلسة التالية للمستخدم."""
    require("manage_users")
    with Session() as s, s.begin():
        user = _get_user(s, uid)
        _check_links(s, person_id, branch_id)
        old = (user.person_id, user.branch_id)
        user.person_id, user.branch_id = person_id or None, branch_id or None
        names = lambda p, b: ("فرد: " + s.get(Person, p).label) if p else (("فرع: " + s.get(Branch, b).name) if b else "بلا ربط")   # noqa: E731
        _audit(s, "user_link", "user", user.id, {"المستخدم": user.username, "من": names(*old), "إلى": names(user.person_id, user.branch_id)})


def set_user_active(uid: int, active: bool) -> None:
    me = require("manage_users")
    with Session() as s, s.begin():
        user = _get_user(s, uid)
        if not active and user.id == me.id:
            raise AppError("لا يمكنك تعطيل حسابك بنفسك.")
        if not active and user.role == "admin" and user.is_active and _active_admins(s) <= 1:
            raise AppError("لا يمكن تعطيل آخر مدير فعّال في النظام.")
        user.is_active = active
        _audit(s, "user_active", "user", user.id, {"المستخدم": user.username, "مفعّل": active})


def reset_password(uid: int, new_password: str) -> None:
    require("manage_users")
    error = security.validate_password(new_password)
    if error:
        raise AppError(error)
    with Session() as s, s.begin():
        user = _get_user(s, uid)
        user.password_hash = security.hash_password(new_password)
        _audit(s, "password_reset", "user", user.id, {"المستخدم": user.username})


def change_own_password(old_password: str, new_password: str) -> None:
    me = require("self_service")
    error = security.validate_password(new_password)
    if error:
        raise AppError(error)
    with Session() as s, s.begin():
        user = _get_user(s, me.id)
        if not security.verify_password(old_password, user.password_hash):
            raise AppError("كلمة المرور الحالية غير صحيحة.")
        user.password_hash = security.hash_password(new_password)
        _audit(s, "password_change", "user", user.id)


# ---------------------------------------------------------------- البحث
def _spec(kind: str) -> dict:
    if kind not in KINDS:
        raise AppError("نوع السجل غير معروف.")
    return KINDS[kind]


def search(text: str = "", ctype: str = "", status: str = "", department: str = "",
           date_from: date | None = None, date_to: date | None = None,
           limit: int = 500, kind: str = "correspondence") -> list:
    """بحث مبسّط (للنوافذ المساعدة). البحث المتقدم في reports.search_records."""
    from . import reports
    f = reports.Filters(text=text, ctype=ctype, status=status, department=department,
                        date_from=date_from, date_to=date_to)
    return reports.search_records(f, kind, limit=limit).rows


def get(cid: int, kind: str = "correspondence"):
    require("view")
    R = _spec(kind)["record"]
    with Session() as s:
        return s.scalars(select(R).options(selectinload(R.attachments)).where(R.id == cid)).first()


def departments(kind: str = "correspondence") -> list[str]:
    """أسماء الأقسام للفلتر: كل أقسام القائمة مرتبة حسب الترتيب اليدوي للأفرع ثم الاسم، يليها أي قسم قديم غير مدرج."""
    require("view")
    R = _spec(kind)["record"]
    with Session() as s:
        listed = list(s.scalars(
            select(Department.name)
            .outerjoin(Branch, Branch.id == Department.branch_id)
            .order_by(Branch.id.is_(None), Branch.sort_order, Branch.name, Department.name)
        ).all())
        listed_set = set(listed)
        used = sorted(n for n in set(s.scalars(select(R.department).where(R.is_deleted.is_(False), R.department != "")).all())
                      if n not in listed_set)
    return listed + used


def find_duplicates(ctype: str, number: str, exclude_id: int | None = None, kind: str = "correspondence",
                    rec_date: date | None = None, party_id: int | None = None, title: str = "") -> list:
    """سجلات يُحتمل أنها مكررة: نفس النوع والرقم، أو نفس النوع والتاريخ والجهة والعنوان. تحذير فقط ولا يرفض الحفظ."""
    require("view")
    R = _spec(kind)["record"]
    party_col = R.origin_entity_id if ctype == "وارد" else R.recipient_entity_id
    same_number = func.ar_norm(R.number) == textutil.normalize(number.strip())
    cond = same_number
    if rec_date and party_id and title.strip():
        cond = or_(same_number, (R.date == rec_date) & (party_col == party_id)
                   & (func.ar_norm(R.title) == textutil.normalize(title.strip())))
    query = select(R).where(R.is_deleted.is_(False), R.type == ctype, cond)
    if exclude_id:
        query = query.where(R.id != exclude_id)
    with Session() as s:
        return list(s.scalars(query.limit(5)).all())


def find_duplicate(ctype: str, number: str, exclude_id: int | None = None, kind: str = "correspondence") -> bool:
    return bool(find_duplicates(ctype, number, exclude_id, kind))


# ---------------------------------------------------------------- القوائم (جهات / أفرع / أقسام / أشخاص)
def _model(kind: str):
    if kind not in LOOKUPS:
        raise AppError("نوع القائمة غير معروف.")
    return LOOKUPS[kind][0]


def _clean_name(name: str) -> str:
    name = " ".join((name or "").split())
    if not name:
        raise AppError("اكتب الاسم.")
    if len(name) > 200:
        raise AppError("الاسم أطول من 200 حرف.")
    return name


def _ensure_unique(s, model, name: str, exclude_id: int | None = None) -> None:
    query = select(model.id).where(func.lower(model.name) == name.lower())
    if exclude_id:
        query = query.where(model.id != exclude_id)
    if s.scalars(query).first() is not None:
        raise AppError(f"«{name}» موجود بالفعل في القائمة.")


def _ref_id(s, model, ref_id, label: str, current_id=None):
    """يتحقق أن العنصر موجود، ومفعّل (إلا لو كان هو القيمة الحالية للمكاتبة)."""
    if not ref_id:
        return None
    obj = s.get(model, ref_id)
    if obj is None:
        raise AppError(f"{label} غير موجود في القائمة.")
    if not obj.is_active and ref_id != current_id:
        raise AppError(f"{label} «{obj.name}» معطّل ولا يمكن اختياره.")
    return ref_id


def lookup_list(kind: str, active_only: bool = True, text: str = "", pool: str | None = None) -> list:
    """قائمة اختيار. «person» تعرض قائمة طاقم السفينة فقط (main/both) و«voyage_crew» قائمة طاقم الطلعات (voyage/both)؛
    pool="all" يعرض كل الأشخاص من القائمتين (لخرائط الأسماء والسجلات التاريخية لا للاختيار)."""
    require("view")
    model = _model(kind)
    query = select(model)
    if kind in PERSON_KINDS and pool != "all":
        query = query.where(model.pool.in_(POOLS_OF[kind]))
    if active_only:
        query = query.where(model.is_active.is_(True))
    for word in textutil.normalize(text).split():
        query = query.where(func.ar_norm(model.name).like(f"%{word}%"))
    with Session() as s:
        return list(s.scalars(_ordered(query, kind, model)).all())


MANUAL_ORDER_KINDS = ("entity", "branch", "position")


def _ordered(query, kind: str, model):
    """ترتيب القوائم:
    - الجهات / القيادة والأفرع / الأعمال الإضافية: بالترتيب اليدوي (sort_order ثم الاسم، وغير المرتّب 0 في الآخر).
    - الأقسام والأشخاص (وطاقم الطلعات): حسب ترتيب الفرع (الفرع الأول بأقسامه/ضباطه، ثم الثاني...) ومن بلا فرع في الآخر."""
    if kind in MANUAL_ORDER_KINDS:
        return query.order_by(model.sort_order == 0, model.sort_order, model.name)
    if kind == "department" or kind in PERSON_KINDS:
        return (query.outerjoin(Branch, Branch.id == model.branch_id)
                .order_by(Branch.id.is_(None), Branch.sort_order == 0, Branch.sort_order, Branch.name, model.name))
    return query.order_by(model.name)


def lookup_set_order(kind: str, ordered_ids: list[int]) -> None:
    """يحفظ الترتيب اليدوي (الجهات أو القيادة/الأفرع أو الأعمال الإضافية): ordered_ids بالترتيب المطلوب؛ ما لم يُذكر يلحق بالآخر بترتيبه الحالي. يُسنَد 1..n لكل العناصر."""
    require("manage_lists")
    if kind not in MANUAL_ORDER_KINDS:
        raise AppError("هذه القائمة لا تدعم الترتيب اليدوي.")
    model = _model(kind)
    with Session() as s, s.begin():
        current = list(s.scalars(select(model).order_by(model.sort_order == 0, model.sort_order, model.name)).all())
        by_id = {o.id: o for o in current}
        wanted = [i for i in dict.fromkeys(ordered_ids) if i in by_id]
        final = [by_id[i] for i in wanted] + [o for o in current if o.id not in set(wanted)]
        for n, obj in enumerate(final, 1):
            obj.sort_order = n
        _audit(s, "list_order", kind, None, {"الترتيب": "، ".join(o.name for o in final)})


def lookup_move(kind: str, item_id: int, direction: int) -> None:
    """تحريك عنصر خطوة لأعلى (direction=-1) أو لأسفل (+1) في الترتيب اليدوي."""
    require("manage_lists")
    if kind not in MANUAL_ORDER_KINDS:
        raise AppError("هذه القائمة لا تدعم الترتيب اليدوي.")
    model = _model(kind)
    with Session() as s:
        ids = [o.id for o in s.scalars(select(model).order_by(model.sort_order == 0, model.sort_order, model.name)).all()]
    if item_id not in ids:
        raise AppError("العنصر غير موجود.")
    i = ids.index(item_id)
    j = i + (1 if direction > 0 else -1)
    if 0 <= j < len(ids):
        ids[i], ids[j] = ids[j], ids[i]
    lookup_set_order(kind, ids)


def lookup_move_to(kind: str, item_id: int, target_index: int) -> None:
    """نقل عنصر مباشرة إلى موضع محدد (0 = الأول، len-1 = الآخر) في الترتيب اليدوي."""
    require("manage_lists")
    if kind not in MANUAL_ORDER_KINDS:
        raise AppError("هذه القائمة لا تدعم الترتيب اليدوي.")
    model = _model(kind)
    with Session() as s:
        ids = [o.id for o in s.scalars(select(model).order_by(model.sort_order == 0, model.sort_order, model.name)).all()]
    if item_id not in ids:
        raise AppError("العنصر غير موجود.")
    ids.remove(item_id)
    pos = max(0, min(int(target_index), len(ids)))
    ids.insert(pos, item_id)
    lookup_set_order(kind, ids)


# ---------------------------------------------------------------- الحذف الآمن للقوائم
_RECORD_REF_COLS = {
    "entity": [("correspondence", "origin_entity_id"), ("correspondence", "recipient_entity_id"), ("correspondence", "receiving_entity_id"),
               ("correspondence", "directed_entity_id"), ("signals", "origin_entity_id"), ("signals", "recipient_entity_id"),
               ("signals", "receiving_entity_id"), ("signals", "directed_entity_id"), ("record_entities", "entity_id")],
    "branch": [("departments", "branch_id"), ("persons", "branch_id"), ("users", "branch_id"), ("distribution_events", "branch_id")],
    "department": [("correspondence", "department_id"), ("signals", "department_id"), ("persons", "department_id")],
    "person": [("users", "person_id"), ("visits", "responsible_person_id"), ("voyage_members", "person_id"), ("position_persons", "person_id"),
               ("distribution_events", "person_id")],
    "company": [("visits", "company_id")], "visit_type": [("visits", "visit_type_id")], "voyage_category": [("voyages", "category_id")],
    "position": [("position_persons", "position_id")],
}
_TARGET_TABLES = ("record_targets", "record_target_log", "visit_targets", "presentations", "distribution_events")
_TARGET_TYPE_OF = {"branch": "branch", "department": "department", "person": "person", "voyage_crew": "person", "position": "position"}
_USAGE_TEXT = {"correspondence": "مكاتبات", "signals": "إشارات", "record_entities": "جهات سجلات", "departments": "أقسام", "persons": "أشخاص",
               "users": "حسابات مستخدمين", "visits": "زيارات", "voyage_members": "مشاركات طلعات إبحار", "position_persons": "تعيينات أعمال إضافية",
               "voyages": "طلعات إبحار", "record_targets": "توزيعات/توجيهات سجلات", "record_target_log": "سجل تعديلات التوزيع",
               "visit_targets": "مسؤوليات زيارات", "presentations": "عروض/ردود", "distribution_events": "أحداث توزيع إلكتروني"}


def lookup_usage(kind: str, item_id: int) -> list[str]:
    """أين يُستخدم العنصر («الجدول[.العمود]: العدد»)؛ فارغة = لا استخدام فيمكن حذفه. تشمل السجلات المحذوفة ناعمًا لأنها ما زالت تحمل العلاقة."""
    require("view")
    key = "person" if kind in PERSON_KINDS else kind
    out: list[str] = []
    with Session() as s:
        for table, col in _RECORD_REF_COLS.get(key, []):
            n = s.execute(text(f"SELECT COUNT(*) FROM {table} WHERE {col} = :i"), {"i": item_id}).scalar() or 0
            if n:
                out.append(f"{table}.{col}: {n}")
        ttype = _TARGET_TYPE_OF.get(kind)
        if ttype:
            for table in _TARGET_TABLES:
                n = s.execute(text(f"SELECT COUNT(*) FROM {table} WHERE target_type = :t AND target_id = :i"), {"t": ttype, "i": item_id}).scalar() or 0
                if n:
                    out.append(f"{table}: {n}")
    return out


def lookup_delete(kind: str, item_id: int) -> None:
    """حذف عنصر قائمة نهائيًا — للمدير فقط وبعد التأكد أنه غير مستخدم في أي سجل أو علاقة؛ وإلا يُمنع مع بيان السبب ويُنصح بالتعطيل.
    العنصر الذي حُدِّد كثابت في التوزيعات يُزال من الثوابت تلقائيًا (إعداد وليس سجلًا تاريخيًا)."""
    require("delete")
    model = _model(kind)
    usage = lookup_usage(kind, item_id)
    if usage:
        parts = []
        for line in usage:
            name, _, count = line.partition(": ")
            parts.append(f"{_USAGE_TEXT.get(name.split('.')[0], name.split('.')[0])} ({count})")
        with Session() as s:
            obj = s.get(model, item_id)
            label = obj.name if obj else "العنصر"
        raise AppError(f"لا يمكن حذف «{label}» لأنه مستخدم في: " + "، ".join(dict.fromkeys(parts)) + ".\nاستخدم «تعطيل» بدلًا من الحذف فيختفي من الاختيارات الجديدة وتبقى البيانات القديمة سليمة.")
    with Session() as s, s.begin():
        obj = s.get(model, item_id)
        if obj is None:
            raise AppError("العنصر غير موجود.")
        if kind in PERSON_KINDS and getattr(obj, "pool", "") == "both":
            raise AppError("هذا الفرد متاح في القائمتين (طاقم السفينة وطاقم الطلعات). ألغِ إتاحته في القائمة الأخرى من «تعديل» أولًا ثم احذفه.")
        if kind in PERSON_KINDS and getattr(obj, "pool", "") != POOLS_OF[kind][0]:
            raise AppError("هذا الفرد ليس من هذه القائمة.")
        name = obj.name
        ftype = {"branch": "branch", "position": "position", "person": "person", "voyage_crew": "person"}.get(kind)
        if ftype:
            for row in s.scalars(select(FixedDistributionTarget).where(FixedDistributionTarget.target_type == ftype,
                                                                       FixedDistributionTarget.target_id == item_id)).all():
                s.delete(row)
        s.delete(obj)
        _audit(s, "list_delete", kind, item_id, {"الاسم": name})


def _short_text(value, limit: int) -> str:
    return " ".join((value or "").split())[:limit]


def _crew_category(value, default: str | None = None) -> str:
    """تصنيف طاقم السفينة: officer/enlisted/other (الفراغ = الافتراضي)."""
    value = (value or default or "").strip()
    if value not in textutil.CREW_CATEGORIES:
        raise AppError("اختر تصنيف الطاقم: الضباط أو الأفراد أو الدرجات الأخرى.")
    return value


def _ensure_unique_person(s, kind: str, name: str, exclude_id: int | None = None) -> None:
    """الاسم فريد في جدول الأشخاص كله؛ لو كان موجودًا في القائمة الأخرى فقط ننبّه إلى خيار إتاحته في القائمتين بدل تكراره."""
    query = select(Person).where(func.lower(Person.name) == name.lower())
    if exclude_id:
        query = query.where(Person.id != exclude_id)
    found = s.scalars(query).first()
    if found is None:
        return
    if found.pool not in POOLS_OF[kind]:
        other = "طاقم السفينة" if kind == "voyage_crew" else "طاقم السفينة أثناء طلعات الإبحار"
        raise AppError(f"«{name}» موجود في قائمة «{other}». لإتاحته في هذه القائمة أيضًا عدّل بياناته هناك وفعّل خيار إتاحته في القائمة الأخرى.")
    raise AppError(f"«{name}» موجود بالفعل في القائمة.")


def _pool_value(kind: str, in_both: bool) -> str:
    return "both" if in_both else ("main" if kind == "person" else "voyage")


def _apply_person_positions(s, me, person, position_ids) -> None:
    """ضبط الأعمال الإضافية للشخص من جهته على جدول position_persons نفسه (لا جدول موازٍ): تُفتح تعيينات الجديد (بتاريخ اليوم)
    ويُغلق تعيين ما أُزيل (valid_to) دون حذفه، فيبقى التاريخ ويظهر الشخص في العمل الإضافي ويظهر العمل في الشخص."""
    ids = list(dict.fromkeys(int(i) for i in (position_ids or [])))
    positions = {p.id: p for p in s.scalars(select(Position).where(Position.id.in_(ids))).all()} if ids else {}
    if any(i not in positions for i in ids):
        raise AppError("أحد الأعمال الإضافية المحددة غير موجود.")
    open_rows = {a.position_id: a for a in s.scalars(select(PositionPerson).where(
        PositionPerson.person_id == person.id, PositionPerson.valid_to.is_(None))).all()}
    add = [i for i in ids if i not in open_rows]
    for i in add:
        if not positions[i].is_active:
            raise AppError(f"العمل الإضافي «{positions[i].name}» معطّل ولا يمكن إسناده.")
        if not person.is_active:
            raise AppError(f"الفرد «{person.name}» معطّل. فعّله من إدارة القوائم أولًا.")
    remove = [pid for pid in open_rows if pid not in set(ids)]
    names = {p.id: p.name for p in s.scalars(select(Position).where(Position.id.in_(remove))).all()} if remove else {}
    now = clock.now()
    for i in add:
        s.add(PositionPerson(position_id=i, person_id=person.id, valid_from=now, assigned_by=me.username))
    for pid in remove:
        open_rows[pid].valid_to, open_rows[pid].ended_by = now, me.username
    if add or remove:
        _audit(s, "person_positions_set", "person", person.id,
               {"الفرد": person.name, "أُضيف": "، ".join(positions[i].name for i in add),
                "أُزيل": "، ".join(names.get(pid, f"#{pid}") for pid in remove), "أعماله الإضافية الآن": len(ids)})


def person_position_ids(person_id: int) -> list[int]:
    """أرقام الأعمال الإضافية الحالية للشخص (التعيينات المفتوحة)."""
    require("view")
    with Session() as s:
        return list(s.scalars(select(PositionPerson.position_id).where(
            PositionPerson.person_id == person_id, PositionPerson.valid_to.is_(None))).all())


def person_positions_map() -> dict[int, list[str]]:
    """الشخص ← أسماء أعماله الإضافية الحالية، لعرضها في قوائم الأشخاص (استعلام واحد)."""
    require("view")
    with Session() as s:
        rows = s.execute(select(PositionPerson.person_id, Position.name).join(Position, Position.id == PositionPerson.position_id)
                         .where(PositionPerson.valid_to.is_(None)).order_by(Position.sort_order, Position.name)).all()
    out: dict[int, list[str]] = {}
    for pid, name in rows:
        out.setdefault(pid, []).append(name)
    return out


def set_person_positions(person_id: int, position_ids) -> None:
    """تحديد الأعمال الإضافية لشخص (مدير/محرر). التغيير ينعكس في «الأعمال الإضافية» لأنهما الجدول نفسه."""
    me = require("manage_lists")
    with Session() as s, s.begin():
        person = s.get(Person, person_id)
        if person is None:
            raise AppError("العنصر غير موجود.")
        _apply_person_positions(s, me, person, position_ids)


def lookup_add(kind: str, name: str, branch_id: int | None = None, department_id: int | None = None,
               rank: str = "", specialty: str = "", crew_category: str = "", position_ids=None, in_both: bool = False) -> int:
    """إضافة عنصر. المحرر يقدر يضيف جهة/قسم أثناء تسجيل مكاتبة، وباقي القوائم للمدير.
    للأشخاص: position_ids = أعمالهم الإضافية (None = بلا)، وin_both = إتاحة الشخص في القائمتين (طاقم السفينة وطاقم الطلعات)."""
    perm = ("visits_manage" if kind in ("company", "visit_type")
            else "voyages_manage" if kind == "voyage_category"
            else "add_list_item" if kind in ("entity", "department")
            else "manage_lists")
    me = require(perm)
    model, name = _model(kind), _clean_name(name)
    with Session() as s, s.begin():
        if kind in PERSON_KINDS:
            _ensure_unique_person(s, kind, name)
        else:
            _ensure_unique(s, model, name)
        obj = model(name=name)
        details = {"الاسم": name}
        if kind in PERSON_KINDS:
            obj.pool = _pool_value(kind, in_both)
            details["القائمة"] = {"main": "طاقم السفينة", "voyage": "طاقم السفينة أثناء طلعات الإبحار", "both": "القائمتان"}[obj.pool]
            obj.branch_id = _ref_id(s, Branch, branch_id, "الفرع")
            obj.department_id = _ref_id(s, Department, department_id, "القسم")
            obj.rank, obj.specialty = _short_text(rank, 80), _short_text(specialty, 120)
            obj.crew_category = _crew_category(crew_category, textutil.CREW_DEFAULT)
            details.update({k: v for k, v in (("الرتبة", obj.rank), ("الاختصاص", obj.specialty),
                                              ("التصنيف", textutil.CREW_CATEGORIES[obj.crew_category])) if v})
        elif kind == "department":
            obj.branch_id = _ref_id(s, Branch, branch_id, "الفرع")
        s.add(obj)
        s.flush()
        if kind in PERSON_KINDS and position_ids is not None:
            _apply_person_positions(s, me, obj, position_ids)
        _audit(s, "list_add", kind, obj.id, details)
        return obj.id


def lookup_update(kind: str, item_id: int, name: str, branch_id: int | None = None,
                  department_id: int | None = None, rank: str | None = None, specialty: str | None = None,
                  crew_category: str | None = None, position_ids=None, in_both: bool | None = None) -> None:
    """تعديل الاسم (وفرع/قسم الشخص). تصحيح الاسم يتحدّث في المكاتبات المرتبطة به.
    للأشخاص: position_ids وin_both بقيمة None = بلا تغيير."""
    me = require("manage_lists")
    model, name = _model(kind), _clean_name(name)
    with Session() as s, s.begin():
        obj = s.get(model, item_id)
        if obj is None:
            raise AppError("العنصر غير موجود.")
        if kind in PERSON_KINDS:
            if obj.pool not in POOLS_OF[kind]:
                raise AppError("هذا الشخص ليس في هذه القائمة.")
            _ensure_unique_person(s, kind, name, item_id)
        else:
            _ensure_unique(s, model, name, item_id)
        old, obj.name = obj.name, name
        extra: dict = {}
        if kind in PERSON_KINDS and in_both is not None and _pool_value(kind, in_both) != obj.pool:
            extra["إتاحته في القائمتين"] = {"من": obj.pool, "إلى": _pool_value(kind, in_both)}
            obj.pool = _pool_value(kind, in_both)
        if kind in PERSON_KINDS and position_ids is not None:
            _apply_person_positions(s, me, obj, position_ids)
        if kind in PERSON_KINDS:
            obj.branch_id = _ref_id(s, Branch, branch_id, "الفرع", obj.branch_id)
            obj.department_id = _ref_id(s, Department, department_id, "القسم", obj.department_id)
            for label, attr, value, limit in (("الرتبة", "rank", rank, 80), ("الاختصاص", "specialty", specialty, 120)):
                if value is not None and _short_text(value, limit) != (getattr(obj, attr) or ""):     # None = بلا تغيير
                    extra[label] = {"من": getattr(obj, attr) or "", "إلى": _short_text(value, limit)}
                    setattr(obj, attr, _short_text(value, limit))
            if crew_category is not None and _crew_category(crew_category) != obj.crew_category:     # None = بلا تغيير
                extra["التصنيف"] = {"من": textutil.CREW_CATEGORIES.get(obj.crew_category, ""), "إلى": textutil.CREW_CATEGORIES[_crew_category(crew_category)]}
                obj.crew_category = _crew_category(crew_category)
        if kind == "department":
            obj.branch_id = _ref_id(s, Branch, branch_id, "الفرع", obj.branch_id)
            s.flush()
            if old != name:
                _refresh_departments_text_for(s, item_id)
        elif old != name and kind == "entity":
            for R in (Correspondence, Signal):
                s.execute(update(R).where(R.type == "وارد", R.origin_entity_id == item_id).values(party=name))
                s.execute(update(R).where(R.type == "صادر", R.recipient_entity_id == item_id).values(party=name))
            s.flush()
            for rec_kind, R in (("correspondence", Correspondence), ("signal", Signal)):      # صادر إلى عدة جهات: يُعاد تركيب الاسم المعروض
                for rid in s.scalars(select(RecordEntity.record_id).where(RecordEntity.kind == rec_kind, RecordEntity.role == "recipient",
                                                                          RecordEntity.entity_id == item_id)).all():
                    s.execute(update(R).where(R.id == rid, R.type == "صادر").values(
                        party="، ".join(_entity_name_list(s, _record_entity_ids(s, rec_kind, rid, "recipient")))))
        _audit(s, "list_update", kind, item_id, {"من": old, "إلى": name, **extra})


def _refresh_departments_text_for(s, department_id: int) -> None:
    """بعد تغيير اسم قسم: تحديث نص الأقسام المعروض في كل سجل مرتبط به."""
    for kind, R in (("correspondence", Correspondence), ("signal", Signal)):
        ids = s.scalars(select(RecordTarget.record_id).where(
            RecordTarget.kind == kind, RecordTarget.target_type == "department",
            RecordTarget.target_id == department_id)).all()
        for rid in ids:
            rec = s.get(R, rid)
            if rec:
                _refresh_record_departments(s, kind, rec)


def lookup_set_active(kind: str, item_id: int, active: bool) -> None:
    """تعطيل / تفعيل بدل الحذف: المكاتبات القديمة تحتفظ بالاسم والعلاقة."""
    require("manage_lists")
    model = _model(kind)
    with Session() as s, s.begin():
        obj = s.get(model, item_id)
        if obj is None:
            raise AppError("العنصر غير موجود.")
        obj.is_active = active
        _audit(s, "list_active", kind, item_id, {"الاسم": obj.name, "مفعّل": active})


# ---------------------------------------------------------------- الحفظ والحذف
def _name_of(s, key: str, value):
    if key in REF_FIELDS and value:
        obj = s.get(REF_FIELDS[key][0], value)
        return obj.name if obj else value
    return value


def _has_links(s, kind: str, record_id: int) -> bool:
    return s.scalars(select(RecordLink.id).where(
        RecordLink.kind == kind, or_(RecordLink.incoming_id == record_id, RecordLink.outgoing_id == record_id))
    ).first() is not None


# ---------------------------------------------------------------- تعدد الجهات (الوارد إليها / الصادر إليها)
def _record_entity_ids(s, kind: str, record_id: int, role: str) -> list[int]:
    return list(s.scalars(select(RecordEntity.entity_id).where(
        RecordEntity.kind == kind, RecordEntity.record_id == record_id, RecordEntity.role == role).order_by(RecordEntity.id)).all())


def _entity_name_list(s, ids: list[int]) -> list[str]:
    names = {e.id: e.name for e in s.scalars(select(Entity).where(Entity.id.in_(list(ids)))).all()} if ids else {}
    return [names.get(i, "؟") for i in ids]


def _write_record_entities(s, kind: str, record_id: int, role: str, ids: list[int]) -> None:
    """يستبدل جهات السجل لهذا الدور بالترتيب المطلوب (لا تُحذف أي جهة من القائمة المرجعية)."""
    for row in s.scalars(select(RecordEntity).where(RecordEntity.kind == kind, RecordEntity.record_id == record_id,
                                                    RecordEntity.role == role)).all():
        s.delete(row)
    s.flush()
    for i in ids:
        s.add(RecordEntity(kind=kind, record_id=record_id, role=role, entity_id=i))


def _read_multi_entities(s, data: dict, ctype: str, kind: str, cid: int | None) -> dict[str, list[int]]:
    """يقرأ ويتحقق من قوائم الجهات في data ويحدّث العمودين القديمين بأول جهة (للتوافق). الدور غير الممرَّر لا يُمس.
    مفاتيح القوائم: directed_entity_ids (للوارد) و recipient_entity_ids (للصادر)؛ والمفتاحان المفردان القديمان مقبولان."""
    multi: dict[str, list[int]] = {}
    for role, col, key, label, kind_ok in (("directed", "directed_entity_id", "directed_entity_ids", "الجهة الوارد إليها", ctype == "وارد"),
                                           ("recipient", "recipient_entity_id", "recipient_entity_ids", "الجهة الصادر إليها", ctype == "صادر")):
        if key in data:
            raw = data.pop(key) or []
        elif col in data:
            raw = [data[col]] if data[col] else []
        else:
            continue
        if not kind_ok:                      # دور لا ينطبق على نوع السجل (مثل «الوارد إليها» في الصادر): لا يُمس ما هو محفوظ
            continue
        ids = [int(i) for i in dict.fromkeys(raw)]
        existing = set(_record_entity_ids(s, kind, cid, role)) if cid else set()
        for i in ids:
            _ref_id(s, Entity, i, label, i if i in existing else None)
        multi[role] = ids
        data[col] = ids[0] if ids else None
    return multi


def record_entity_ids(kind: str, record_id: int) -> dict[str, list[int]]:
    """جهات السجل الحالية: {"directed": [...], "recipient": [...]} (للنماذج)."""
    require("view")
    _spec(kind)
    with Session() as s:
        return {role: _record_entity_ids(s, kind, record_id, role) for role in ("directed", "recipient")}


def _check_not_future(obj, data: dict, spec: dict) -> None:
    """المرحلة 6: لا تُسجَّل مكاتبة أو إشارة بتاريخ أو وقت مستقبلي (المواعيد النهائية للرد والعرض مستثناة).
    يُفحص فقط ما هو جديد أو تغيّر قيمته، فتبقى السجلات القديمة (ولو بتاريخ مستقبلي سابق) قابلة للتعديل دون تغيير تاريخها."""
    now = clock.now()
    value = data.get("date")
    if isinstance(value, datetime):
        value = value.date()
    if value is not None and value > now.date() and value != getattr(obj, "date", None):
        raise AppError(f"لا يمكن تسجيل {spec['one']} بتاريخ مستقبلي. اختر تاريخ اليوم أو تاريخًا سابقًا.")
    received = data.get("received_at")
    if received is not None and received > now and received != getattr(obj, "received_at", None):
        raise AppError(f"لا يمكن تسجيل وقت استلام مستقبلي لل{spec['one']}. اختر الوقت الحالي أو وقتًا سابقًا.")


def save(data: dict, cid: int | None, new_links: list[dict], removed_ids: list[int],
         kind: str = "correspondence", link_with: list[int] | None = None,
         assign: list[tuple[str, int]] | None = None, targets: dict | None = None,
         tasks: dict | None = None, expected_updated_at: datetime | None = None) -> int:
    """إضافة أو تعديل سجل في معاملة واحدة. حذف المرفق يحذف الرابط فقط. link_with: سجلات يُربط بها عند الحفظ.
    targets: {"branch": [ids], "department": [ids], "person": [ids]} الأفرع والأقسام والضباط المختصون بالسجل.
    tasks: {"present": {...نفس الشكل}, "response": {...}} مهام العرض والرد (None = بدون تغيير)."""
    require("edit" if cid else "create")
    spec = _spec(kind)
    R, A, fk = spec["record"], spec["attachment"], spec["fk"]
    data = dict(data)
    prepared = [_clean_attachment(l.get("name", ""), l.get("link", ""), l.get("description", "")) for l in new_links]
    if not cid and not prepared:      # المرفق إلزامي عند إنشاء سجل جديد فقط (السجلات القديمة تُعدَّل بدونه)
        raise AppError(f"لا يمكن حفظ {spec['one']} جديدة بدون مرفق. أضف مرفقًا واحدًا على الأقل (مسار ملف أو رابط).")
    with Session() as s, s.begin():
        obj = s.get(R, cid) if cid else R()
        if obj is None:
            raise AppError(f"{spec['one']} غير موجودة.")
        if cid and expected_updated_at is not None and obj.updated_at != expected_updated_at:
            raise AppError(f"تم تعديل هذه ال{spec['one']} بواسطة مستخدم آخر بعد أن فتحتها. "
                           "أغلق النافذة وافتحها من جديد لرؤية آخر تعديل ثم أعد تعديلك.")
        ctype = data["type"]
        if cid and obj.type != ctype and _has_links(s, kind, cid):
            raise AppError(f"لا يمكن تغيير نوع {spec['one']} مرتبطة بسجلات أخرى. افصل الروابط أولًا.")
        if cid and obj.type == "وارد" and ctype != "وارد" and _has_presentations(s, kind, cid):
            raise AppError(f"لا يمكن تحويل {spec['one']} إلى صادر وهي مُسندة للعرض. أزل مهام العرض أولًا.")
        if assign and ctype != "وارد":
            raise AppError("العرض على الأفرع والأشخاص للوارد فقط.")
        data.pop("response_status", None)          # حالة الرد تُحسب من مهام الرد، ولا تُكتب من النموذج
        if ctype != "وارد":   # حقول الوارد فقط
            if tasks and any(tasks.get(p) and any(tasks[p].values()) for p in tasks):
                raise AppError("العرض والرد على الأفرع والأقسام والضباط والأعمال الإضافية للوارد فقط.")
            data.update(origin_entity_id=None, receiving_entity_id=None, is_copy=False, received_at=None, received_time=None,
                        response_required=False, response_immediate=False, response_deadline=None,
                        presentation_required=False, presentation_immediate=False, presentation_deadline=None)
        else:
            data.setdefault("response_required", False)
            data.setdefault("presentation_required", False)
            if not data["response_required"]:
                data.update(response_immediate=False, response_deadline=None)
            if tasks is not None and "present" in tasks:
                data["presentation_required"] = any(tasks["present"].values())
            elif assign or (cid and _has_presentations(s, kind, cid)):
                data["presentation_required"] = True        # وجود مهام عرض يعني أن العرض مطلوب
            if not data["presentation_required"]:
                data.update(presentation_immediate=False, presentation_deadline=None)
        if targets is not None:
            data.pop("department_id", None)                # يُحسب من الأقسام المختارة
        for key in ("response_deadline", "presentation_deadline"):
            if data.get(key) is not None and not isinstance(data[key], datetime):
                data[key] = workflow.end_of_day(data[key])
        for key, (model, label) in REF_FIELDS.items():
            if key in data:
                data[key] = _ref_id(s, model, data[key], label, getattr(obj, key, None))
        multi = _read_multi_entities(s, data, ctype, kind, cid)          # الجهات الوارد إليها / الصادر إليها (قوائم)
        if data.get("received_time") is not None and not isinstance(data["received_time"], dtime):
            raise AppError("وقت الاستلام غير صحيح.")
        party_id = data.get("origin_entity_id") if ctype == "وارد" else data.get("recipient_entity_id")
        party = s.get(Entity, party_id) if party_id else None
        data["party"] = party.name if party else ""
        if "recipient" in multi:                                         # الصادر إلى عدة جهات: الاسم المعروض = أسماؤها كلها
            data["party"] = "، ".join(_entity_name_list(s, multi["recipient"]))
        if targets is None:      # طريقة قديمة: قسم واحد
            dept = s.get(Department, data["department_id"]) if data.get("department_id") else None
            data["department"] = dept.name if dept else ""
        _check_not_future(obj, data, spec)
        before = {k: getattr(obj, k) for k in data} if cid else {}
        for key, value in data.items():
            setattr(obj, key, value)
        old_resp = getattr(obj, "response_status", None) or "pending"
        if ctype != "وارد":
            obj.response_status, obj.response_completed_at, obj.response_completed_by = "pending", None, ""
        elif not getattr(obj, "response_status", None):
            obj.response_status = "pending"
        old_targets = _targets_text(s, kind, obj.id) if cid else {}
        if not cid:
            s.add(obj)
            s.flush()
        for att_id in removed_ids:
            att = s.get(A, att_id)
            if att and getattr(att, fk) == obj.id:
                s.delete(att)
        for item in prepared:
            s.add(A(**{fk: obj.id}, kind="link", **item))
        linked = 0
        for other_id in link_with or []:
            linked += 1 if _link_in_session(s, kind, obj, other_id) else 0
        assigned = _assign_in_session(s, kind, obj, assign or []) if assign else 0
        entity_changes = {}
        for role, ids in multi.items():
            old_ids = _record_entity_ids(s, kind, obj.id, role) if cid else []
            if old_ids != ids:
                entity_changes["الجهات الوارد إليها" if role == "directed" else "الجهات الصادر إليها"] = {
                    "من": "، ".join(_entity_name_list(s, old_ids)), "إلى": "، ".join(_entity_name_list(s, ids))}
                _write_record_entities(s, kind, obj.id, role, ids)
        target_changes = {}
        if targets is not None:
            _set_record_targets(s, kind, obj, targets)
            new_targets = _targets_text(s, kind, obj.id)
            target_changes = {label: {"من": old_targets.get(label, ""), "إلى": new_targets.get(label, "")}
                              for label in ("الأفرع", "الأقسام", "الضباط المختصون", "الأعمال الإضافية")
                              if old_targets.get(label, "") != new_targets.get(label, "")}
        task_notes: list[str] = []
        if tasks is not None and ctype == "وارد":
            for purpose in ("present", "response"):
                if purpose in tasks:
                    sel = tasks[purpose]
                    if purpose == "response" and not obj.response_required:
                        if s.scalars(select(Presentation.id).where(
                                Presentation.kind == kind, Presentation.record_id == obj.id,
                                Presentation.purpose == "response", Presentation.status == "completed")).first():
                            raise AppError("لا يمكن إلغاء «يحتاج رد» لوجود رد معتمد. يعيد المدير فتحه أولًا.")
                        sel = {}
                    added, removed = _sync_tasks_in_session(s, kind, obj, purpose, sel)
                    if added or removed:
                        task_notes.append(f"{'العرض' if purpose == 'present' else 'الرد'}: +{added} / -{removed}")
            _sync_response(s, kind, obj)
        if cid:
            changes = {FIELD_LABELS[k]: {"من": _name_of(s, k, before[k]), "إلى": _name_of(s, k, v)}
                       for k, v in data.items() if k in FIELD_LABELS and before[k] != v}
            changes.update(target_changes)
            changes.update(entity_changes)
            if old_resp != obj.response_status:
                changes["حالة الرد"] = {"من": workflow.RESPONSE_STATUS.get(old_resp, old_resp),
                                        "إلى": workflow.RESPONSE_STATUS.get(obj.response_status, obj.response_status)}
            if task_notes:
                changes["المهام"] = {"من": "", "إلى": " | ".join(task_notes)}
            details = {"الرقم": obj.number, "التغييرات": changes,
                       "روابط مضافة": len(prepared), "روابط محذوفة": len(removed_ids)}
        else:
            details = {"النوع": obj.type, "الرقم": obj.number, "العنوان": obj.title, "الروابط": len(prepared),
                       "مهام عرض": assigned, **({"المهام": " | ".join(task_notes)} if task_notes else {})}
        _audit(s, "update" if cid else "create", kind, obj.id, details)
        logging.getLogger(__name__).info("حفظ %s id=%s", kind, obj.id)
        return obj.id


def soft_delete(cid: int, kind: str = "correspondence") -> None:
    """حذف ناعم: السجل يختفي من البحث. روابط الوارد/الصادر تبقى محفوظة لكنها لا تظهر."""
    require("delete")
    R = _spec(kind)["record"]
    with Session() as s, s.begin():
        obj = s.get(R, cid)
        if obj:
            obj.is_deleted = True
            _audit(s, "delete", kind, obj.id, {"النوع": obj.type, "الرقم": obj.number, "العنوان": obj.title,
                                               "مرتبط بسجلات": _has_links(s, kind, obj.id)})


# ---------------------------------------------------------------- الأفرع والأقسام والضباط + مهام العرض والرد
PRESENT_STATUS = {"pending": "بانتظار العرض", "completed": "تم العرض"}
RESPONSE_TASK_STATUS = {"pending": "لم يرد بعد", "completed": "تم الرد"}
PURPOSES = {"present": "العرض", "response": "الرد"}
TARGETS = {"branch": (Branch, "الفرع"), "department": (Department, "القسم"), "person": (Person, "الضابط")}
TARGET_GROUPS = {"branch": "الأفرع", "department": "الأقسام", "person": "الضباط المختصون"}
# التوزيعة (record_targets) تضيف «العمل الإضافي». أهداف العرض والرد والزيارات تبقى TARGETS (فرع/قسم/ضابط) دون تغيير.
DIST_TARGETS = {**TARGETS, "position": (Position, "العمل الإضافي")}
DIST_GROUPS = {**TARGET_GROUPS, "position": "الأعمال الإضافية"}
TASK_TARGETS = DIST_TARGETS      # العرض والرد يقبلان الفرع والقسم والضابط **والعمل الإضافي** (الزيارات تبقى TARGETS)


def _validate_target(s, target_type: str, target_id: int, already: bool, allowed: dict | None = None):
    allowed = allowed or TARGETS
    if target_type not in allowed:
        raise AppError("نوع الجهة غير صحيح.")
    model, label = allowed[target_type]
    obj = s.get(model, target_id)
    if obj is None:
        raise AppError(f"{label} غير موجود في القائمة.")
    if not obj.is_active and not already:
        raise AppError(f"{label} «{obj.name}» معطّل ولا يمكن اختياره.")
    return obj


def _refresh_record_departments(s, kind: str, record) -> None:
    """نص الأقسام (للعرض والبحث) وأول قسم (للتوافق مع القديم) يُشتقّان من الأقسام المختارة."""
    rows = s.execute(select(Department.id, Department.name).join(
        RecordTarget, (RecordTarget.target_id == Department.id) & (RecordTarget.target_type == "department"))
        .where(RecordTarget.kind == kind, RecordTarget.record_id == record.id).order_by(RecordTarget.id)).all()
    record.department = "، ".join(n for _i, n in rows)
    record.department_id = rows[0][0] if rows else None


def _targets_text(s, kind: str, record_id: int | None) -> dict[str, str]:
    out: dict[str, list[str]] = {label: [] for label in DIST_GROUPS.values()}
    if record_id is None:
        return {}
    for t in s.scalars(select(RecordTarget).where(RecordTarget.kind == kind, RecordTarget.record_id == record_id)
                       .order_by(RecordTarget.id)):
        obj = s.get(DIST_TARGETS[t.target_type][0], t.target_id)
        out[DIST_GROUPS[t.target_type]].append(obj.name if obj else "(محذوف)")
    return {k: "، ".join(v) for k, v in out.items()}


def _targets_electronic(s, kind: str, record_id: int | None) -> bool:
    """هل توزيعة السجل إلكترونية (له أهداف وكلها إلكترونية)؟"""
    if record_id is None:
        return False
    flags = s.scalars(select(RecordTarget.electronic).where(RecordTarget.kind == kind, RecordTarget.record_id == record_id)).all()
    return bool(flags) and all(flags)


def _set_record_targets(s, kind: str, record, targets: dict) -> None:
    """يزامن مستلمي التوزيعة (فرع/قسم/ضابط/عمل إضافي). **كل مستلم جديد يدخل التوزيع الإلكتروني تلقائيًا** بوقت دخول خاص به
    (= بداية مهلته، ورمز توزيعة خاص). المستلم الموجود لا يُعاد إنشاؤه ولا تتغير مهلته ولا يتأثر بتعديل السجل. الصفوف القديمة (الورقية)
    تبقى كما هي. إزالة مستلم تُسجَّل في record_target_log (للإضافة فقط) وأحداث فتحه/تأكيده في distribution_events لا تُحذف.
    المفتاح targets["electronic"] القديم يُتجاهل (لا اختيار يدوي). توزيع سجل بلا مرفق مرفوض (لا شيء يفتحه المستلم)."""
    current = {(t.target_type, t.target_id): t for t in s.scalars(
        select(RecordTarget).where(RecordTarget.kind == kind, RecordTarget.record_id == record.id))}
    wanted = [(tt, i) for tt in DIST_TARGETS for i in dict.fromkeys(targets.get(tt, []))]
    new_keys = [key for key in wanted if key not in current]
    me, now = security.current(), clock.now()
    who = me.username if me else ""
    if new_keys:
        spec = _spec(kind)
        A, fk = spec["attachment"], spec["fk"]
        s.flush()
        if not s.scalar(select(func.count()).select_from(A).where(getattr(A, fk) == record.id)):
            raise AppError(f"لا يمكن توزيع {spec['one']} بلا مرفق: أضف مرفقًا أولًا ليفتحه المستلمون من البرنامج.")
    for key in new_keys:
        _validate_target(s, key[0], key[1], False, DIST_TARGETS)
        token = uuid.uuid4().hex
        s.add(RecordTarget(kind=kind, record_id=record.id, target_type=key[0], target_id=key[1], electronic=True,
                           electronic_at=now, electronic_by=who, dist_token=token))
        s.add(RecordTargetLog(kind=kind, record_id=record.id, target_type=key[0], target_id=key[1], token=token, action="added",
                              electronic=True, at=now, by_user=who))
    for key, row in current.items():
        if key not in wanted:
            s.add(RecordTargetLog(kind=kind, record_id=record.id, target_type=key[0], target_id=key[1], token=row.dist_token,
                                  action="removed", electronic=bool(row.electronic), at=now, by_user=who))
            s.delete(row)
    s.flush()
    _refresh_record_departments(s, kind, record)


def get_targets(record_id: int, kind: str = "correspondence") -> dict[str, list[int]]:
    require("view")
    _spec(kind)
    out: dict[str, list[int]] = {t: [] for t in DIST_TARGETS}
    with Session() as s:
        for t in s.scalars(select(RecordTarget).where(RecordTarget.kind == kind, RecordTarget.record_id == record_id)
                           .order_by(RecordTarget.id)):
            out[t.target_type].append(t.target_id)
    return out


FIXED_TYPES = ("branch", "position", "person")


def get_fixed_targets(active_only: bool = True) -> dict[str, list[int]]:
    """المستلمون الثابتون في التوزيعات الإلكترونية: {"branch": [...], "position": [...], "person": [...]}. افتراضيًا النشطون فقط (المعطَّل لا يُحدَّد تلقائيًا)."""
    require("view")
    out: dict[str, list[int]] = {t: [] for t in FIXED_TYPES}
    with Session() as s:
        for row in s.scalars(select(FixedDistributionTarget).order_by(FixedDistributionTarget.id)):
            if row.target_type not in out:
                continue
            obj = s.get(DIST_TARGETS[row.target_type][0], row.target_id)
            if obj is None or (active_only and not obj.is_active):
                continue
            out[row.target_type].append(row.target_id)
    return out


def set_fixed_targets(targets: dict[str, list[int]]) -> None:
    """يحفظ قائمة المستلمين الثابتين (من إدارة القوائم، لمن لهم manage_lists). تُستبدل القائمة كاملة؛ لا يتأثر أي توزيع قائم ولا أي سجل."""
    me = require("manage_lists")
    wanted = {t: list(dict.fromkeys(targets.get(t, []))) for t in FIXED_TYPES}
    with Session() as s, s.begin():
        for t, ids in wanted.items():
            for i in ids:
                if s.get(DIST_TARGETS[t][0], i) is None:
                    raise AppError("عنصر غير موجود في قائمة التوزيعات الثابتة.")
        for row in s.scalars(select(FixedDistributionTarget)).all():
            s.delete(row)
        s.flush()
        for t, ids in wanted.items():
            for i in ids:
                s.add(FixedDistributionTarget(target_type=t, target_id=i, created_by=me.username))
        _audit(s, "fixed_targets_set", "list", None, {t: len(ids) for t, ids in wanted.items()})


def get_distribution_electronic(record_id: int, kind: str = "correspondence") -> bool:
    """هل توزيعة السجل إلكترونية؟ (للنموذج؛ الصفوف القديمة ورقية)."""
    require("view")
    _spec(kind)
    with Session() as s:
        return _targets_electronic(s, kind, record_id)


# ---------------------------------------------------------------- الأعمال الإضافية: الأفراد المصرّح لهم (بتاريخ)
def _position_or_error(s, position_id: int) -> Position:
    pos = s.get(Position, position_id)
    if pos is None:
        raise AppError("العمل الإضافي غير موجود.")
    return pos


def position_holders(position_id: int) -> list[dict]:
    """الأفراد المصرّح لهم حاليًا بالتعامل مع توزيعات العمل الإضافي (التعيينات المفتوحة)، مرتبون بالاسم."""
    require("view")
    with Session() as s:
        _position_or_error(s, position_id)
        rows = s.execute(select(PositionPerson, Person).join(Person, Person.id == PositionPerson.person_id)
                         .where(PositionPerson.position_id == position_id, PositionPerson.valid_to.is_(None))
                         .order_by(Person.name)).all()
        return [{"person_id": p.id, "name": p.label, "rank": p.rank or "", "is_active": p.is_active, "since": a.valid_from}
                for a, p in rows]


def position_history(position_id: int) -> list[dict]:
    """كل تعيينات العمل الإضافي (الحالية والسابقة) الأحدث أولًا: من تم تعيينه ومتى، ومتى انتهى ومن أنهاه."""
    require("view")
    with Session() as s:
        _position_or_error(s, position_id)
        rows = s.execute(select(PositionPerson, Person).join(Person, Person.id == PositionPerson.person_id)
                         .where(PositionPerson.position_id == position_id)
                         .order_by(PositionPerson.valid_from.desc(), PositionPerson.id.desc())).all()
        return [{"person_id": p.id, "name": p.label, "valid_from": a.valid_from, "valid_to": a.valid_to,
                 "assigned_by": a.assigned_by, "ended_by": a.ended_by} for a, p in rows]


def set_position_holders(position_id: int, person_ids) -> dict:
    """تحديد الأفراد المصرّح لهم بالعمل الإضافي: يُضاف الجدد (بتاريخ اليوم) ويُغلق تعيين من أُزيل (valid_to) دون حذفه، فيبقى التاريخ.
    لا يُضاف فرد معطّل. التكرار في القائمة يُتجاهل. صلاحية إدارة القوائم (مدير/محرر)."""
    me = require("manage_lists")
    ids = list(dict.fromkeys(int(i) for i in (person_ids or [])))
    with Session() as s, s.begin():
        pos = _position_or_error(s, position_id)
        persons = {p.id: p for p in s.scalars(select(Person).where(Person.id.in_(ids))).all()} if ids else {}
        if any(i not in persons for i in ids):
            raise AppError("أحد الأفراد المحددين غير موجود.")
        open_rows = {a.person_id: a for a in s.scalars(select(PositionPerson).where(
            PositionPerson.position_id == position_id, PositionPerson.valid_to.is_(None))).all()}
        add = [i for i in ids if i not in open_rows]
        for i in add:
            if not persons[i].is_active:
                raise AppError(f"الفرد «{persons[i].name}» معطّل. فعّله من إدارة القوائم أولًا.")
        keep = set(ids)
        remove = [pid for pid in open_rows if pid not in keep]
        names = {p.id: p.name for p in s.scalars(select(Person).where(Person.id.in_(remove))).all()} if remove else {}
        now = clock.now()
        for i in add:
            s.add(PositionPerson(position_id=position_id, person_id=i, valid_from=now, assigned_by=me.username))
        for pid in remove:
            open_rows[pid].valid_to, open_rows[pid].ended_by = now, me.username
        if add or remove:
            _audit(s, "position_holders_set", "position", position_id,
                   {"العمل الإضافي": pos.name, "أُضيف": "، ".join(persons[i].name for i in add),
                    "أُزيل": "، ".join(names.get(pid, f"#{pid}") for pid in remove), "المصرّح لهم الآن": len(ids)})
        return {"added": len(add), "removed": len(remove)}


def get_task_selection(record_id: int, kind: str = "correspondence", purpose: str = "present") -> dict[str, list]:
    """الأفرع/الأقسام/الضباط المُسندة لمهام العرض أو الرد: {النوع: [(id, status)]}."""
    require("view")
    out: dict[str, list] = {t: [] for t in TASK_TARGETS}
    with Session() as s:
        for t in s.scalars(select(Presentation).where(Presentation.kind == kind, Presentation.record_id == record_id,
                                                      Presentation.purpose == purpose).order_by(Presentation.id)):
            out[t.target_type].append((t.target_id, t.status))
    return out


def _has_presentations(s, kind: str, record_id: int) -> bool:
    return s.scalars(select(Presentation.id).where(Presentation.kind == kind,
                                                   Presentation.record_id == record_id)).first() is not None


def _action(purpose: str, name: str) -> str:
    return f"{'present' if purpose == 'present' else 'response'}_{name}"


def _assign_in_session(s, kind: str, record, targets: list[tuple[str, int]], purpose: str = "present") -> int:
    """يُسند أفرعًا/أقسامًا/ضباطًا لمهمة عرض أو رد على سجل وارد. المُسند من قبل يُتجاهل (لا تتغير حالته)،
    والمُسند الجديد يبدأ دائمًا (معلّقًا) حتى لو اكتملت مهام الآخرين."""
    if record.type != "وارد":
        raise AppError("العرض والرد على الأفرع والأقسام والضباط والأعمال الإضافية للوارد فقط.")
    actor, added = security.current(), 0
    for target_type, target_id in dict.fromkeys(targets):
        exists = s.scalars(select(Presentation.id).where(
            Presentation.kind == kind, Presentation.record_id == record.id, Presentation.purpose == purpose,
            Presentation.target_type == target_type, Presentation.target_id == target_id)).first()
        obj = _validate_target(s, target_type, target_id, bool(exists), TASK_TARGETS)
        if exists:
            continue
        s.add(Presentation(kind=kind, record_id=record.id, purpose=purpose, target_type=target_type,
                           target_id=target_id, assigned_by=actor.username if actor else ""))
        _audit(s, _action(purpose, "assign"), kind, record.id, {"الرقم": record.number, TASK_TARGETS[target_type][1]: obj.name})
        added += 1
    s.flush()
    return added


def _sync_tasks_in_session(s, kind: str, record, purpose: str, selection: dict) -> tuple[int, int]:
    """يجعل مهام (العرض أو الرد) مطابقة للاختيار: يضيف الجديد، ويزيل غير المنجز الذي أُلغي اختياره.
    المهمة المنجزة لا تُزال (تبقى محفوظة)."""
    wanted = [(tt, i) for tt in TASK_TARGETS for i in dict.fromkeys(selection.get(tt, []))]
    added = _assign_in_session(s, kind, record, wanted, purpose) if wanted else 0
    removed = 0
    for row in s.scalars(select(Presentation).where(Presentation.kind == kind, Presentation.record_id == record.id,
                                                    Presentation.purpose == purpose)).all():
        if (row.target_type, row.target_id) not in wanted and row.status != "completed":
            _audit(s, _action(purpose, "remove"), kind, record.id, {TASK_TARGETS[row.target_type][1]: _target_name(s, row)})
            s.delete(row)
            removed += 1
    s.flush()
    return added, removed


def _sync_response(s, kind: str, record) -> None:
    """حالة الرد المخزّنة تُشتقّ من مهام الرد: كلها «تم الرد» = تم، وإلا لم يُرد بعد."""
    if record.type != "وارد":
        return
    rows = s.scalars(select(Presentation).where(Presentation.kind == kind, Presentation.record_id == record.id,
                                                Presentation.purpose == "response")).all()
    if not rows:
        if record.response_status in ("issued", "closed") and not record.response_required:
            record.response_status, record.response_completed_at, record.response_completed_by = "pending", None, ""
        return
    if all(r.status == "completed" for r in rows):
        last = max(rows, key=lambda r: r.completed_at or datetime.min)
        record.response_status, record.response_completed_at, record.response_completed_by = (
            "issued", last.completed_at, last.completed_by)
    else:
        record.response_status, record.response_completed_at, record.response_completed_by = "pending", None, ""


def assign_presentation(record_id: int, target_type: str, target_ids: list[int], kind: str = "correspondence",
                        purpose: str = "present") -> int:
    """إسناد عرض (أو رد) لفرع/قسم/ضابط أو أكثر على سجل وارد محفوظ. يرجع عدد المهام الجديدة."""
    require("edit")
    R = _spec(kind)["record"]
    with Session() as s, s.begin():
        record = s.get(R, record_id)
        if record is None or record.is_deleted:
            raise AppError("السجل غير موجود.")
        if purpose == "response" and not record.response_required:
            raise AppError("هذا السجل لا يحتاج رداً؛ فعّل «يحتاج رد» أولًا.")
        n = _assign_in_session(s, kind, record, [(target_type, t) for t in target_ids], purpose)
        if purpose == "present" and n:
            record.presentation_required = True
        _sync_response(s, kind, record)
        return n


def _target_name(s, row: Presentation) -> str:
    obj = s.get(TASK_TARGETS[row.target_type][0], row.target_id)
    return obj.name if obj else "(محذوف)"


def list_presentations(record_id: int, kind: str = "correspondence", purpose: str = "present") -> list[dict]:
    """مهام العرض (أو الرد) لسجل: لكل مهمة الاسم وحالتها وتوقيتاتها ومدة الانتظار (بالأيام التقويمية)."""
    require("view")
    _spec(kind)
    now = clock.now()
    labels = PRESENT_STATUS if purpose == "present" else RESPONSE_TASK_STATUS
    with Session() as s:
        record = s.get(_spec(kind)["record"], record_id)
        rows = s.scalars(select(Presentation).where(Presentation.kind == kind, Presentation.record_id == record_id,
                                                    Presentation.purpose == purpose)
                         .order_by(Presentation.target_type, Presentation.id)).all()
        out = []
        for r in rows:
            end = r.completed_at or now
            imm, dl = ((record.presentation_immediate, record.presentation_deadline) if purpose == "present"
                       else (record.response_immediate, record.response_deadline))
            ev = workflow.task_eval(r.status, r.deadline, imm, dl, record.received_at, record.created_at, now)
            reply = s.get(_spec(kind)["record"], r.reply_id) if r.reply_id else None
            out.append({"id": r.id, "purpose": purpose, "reply_id": r.reply_id,
                        "reply_number": reply.number if reply else "", "reply_date": reply.date if reply else None, "target_type": r.target_type, "target_id": r.target_id,
                        "target_label": TASK_TARGETS[r.target_type][1], "name": _target_name(s, r),
                        "status": r.status, "status_label": labels.get(r.status, r.status),
                        "assigned_at": r.assigned_at, "assigned_by": r.assigned_by,
                        "completed_at": r.completed_at, "completed_by": r.completed_by,
                        "deadline": r.deadline, "notes": r.notes, "eval": ev,
                        "elapsed_days": max((end - r.assigned_at).days, 0)})
        return out


def complete_presentation(pid: int, reply_id: int | None = None, no_outgoing_note: str | None = None) -> None:
    """اعتماد إنجاز مهمة عرض (المدير فقط)، أو «تم الرد» لمهمة رد (المدير والمحرر).
    مهمة الرد تشترط **رقم الكتاب الصادر** الذي تم الرد به (reply_id)، ويُربط به الوارد تلقائيًا، فيكون الرد موثّقًا وليس مجرد علامة."""
    with Session() as s, s.begin():
        row = s.get(Presentation, pid)
        if row is None:
            raise AppError("المهمة غير موجودة.")
        # «تم الرد»: للمدير والمحرر. اعتماد إنجاز العرض: للمدير فقط.
        me = require("complete_response" if row.purpose == "response" else "complete_workflow")
        if row.status == "completed":
            raise AppError("هذه المهمة معتمدة بالفعل.")
        record = s.get(_spec(row.kind)["record"], row.record_id)
        reply_note = {}
        if row.purpose == "response":
            note = (no_outgoing_note or "").strip()
            if not reply_id and not note:
                raise AppError("اكتب رقم الكتاب الصادر الذي تم الرد به، أو اختر «تم الرد بدون صادر» واكتب طريقة الرد.")
            if reply_id:
                out = s.get(_spec(row.kind)["record"], reply_id)
                if out is None or out.is_deleted or out.type != "صادر":
                    raise AppError("الكتاب الصادر غير موجود أو ليس صادرًا.")
                _link_in_session(s, row.kind, record, out.id)        # يرجع False لو مرتبط من قبل (لا مشكلة)
                row.reply_id = out.id
                reply_note = {"الصادر": out.number}
            else:                                                     # رد بطريقة أخرى غير الكتاب الصادر (هاتف/شفهي/...)
                row.notes = note[:300]
                reply_note = {"بدون صادر": note[:300]}
        row.status, row.completed_at, row.completed_by = "completed", clock.now(), me.username
        _audit(s, _action(row.purpose, "complete"), row.kind, row.record_id,
               {TASK_TARGETS[row.target_type][1]: _target_name(s, row), "الحالة السابقة": "pending",
                "الحالة الجديدة": "completed", **reply_note})
        s.flush()
        if row.purpose == "response":
            _sync_response(s, row.kind, record)


def create_reply_record(incoming_id: int, number: str, kind: str = "correspondence",
                        attachments: list[dict] | None = None) -> int:
    """يسجّل كتابًا صادرًا جديدًا (برقمه) ردًا على وارد، بدون ربط (الربط يتم عند «تم الرد»). المرفق إلزامي."""
    require("create")
    number = (number or "").strip()
    if not number:
        raise AppError("اكتب رقم الكتاب الصادر.")
    inc = get(incoming_id, kind)
    data = {"type": "صادر", "number": number, "date": date.today(), "title": f"رد على {inc.number}",
            "subject": inc.title, "recipient_entity_id": inc.origin_entity_id}
    return save(data, None, list(attachments or []), [], kind)


def reopen_presentation(pid: int, reason: str) -> None:
    """إعادة فتح مهمة معتمدة: للمدير فقط وبسبب إلزامي يُحفظ في سجل العمليات."""
    require("complete_workflow")
    reason = (reason or "").strip()
    if not reason:
        raise AppError("اكتب سبب إعادة الفتح.")
    with Session() as s, s.begin():
        row = s.get(Presentation, pid)
        if row is None:
            raise AppError("المهمة غير موجودة.")
        if row.status != "completed":
            raise AppError("المهمة غير معتمدة أصلًا.")
        old_by, old_at, old_reply = row.completed_by, row.completed_at, row.reply_id
        row.status, row.completed_at, row.completed_by, row.reply_id = "pending", None, "", None
        _audit(s, _action(row.purpose, "reopen"), row.kind, row.record_id,
               {TASK_TARGETS[row.target_type][1]: _target_name(s, row), "الحالة السابقة": "completed",
                "الحالة الجديدة": "pending", "السبب": reason[:300], "اعتُمدت بواسطة": old_by,
                "وقت الاعتماد السابق": old_at, **({"كان الرد بصادر رقم": old_reply} if old_reply else {})})
        s.flush()
        if row.purpose == "response":
            _sync_response(s, row.kind, s.get(_spec(row.kind)["record"], row.record_id))


def remove_presentation(pid: int) -> None:
    """إزالة إسناد خاطئ. المهمة المعتمدة لا تُزال (تُعاد فتحها أولًا بواسطة المدير) حفاظًا على السجل."""
    require("edit")
    with Session() as s, s.begin():
        row = s.get(Presentation, pid)
        if row is None:
            return
        if row.status == "completed":
            raise AppError("لا يمكن إزالة مهمة معتمدة. يعيد المدير فتحها أولًا.")
        _audit(s, _action(row.purpose, "remove"), row.kind, row.record_id, {TASK_TARGETS[row.target_type][1]: _target_name(s, row)})
        kind, rid, purpose = row.kind, row.record_id, row.purpose
        s.delete(row)
        s.flush()
        if purpose == "response":
            _sync_response(s, kind, s.get(_spec(kind)["record"], rid))


# ---------------------------------------------------------------- ربط الوارد بالصادر
def _link_in_session(s, kind: str, record, other_id: int) -> bool:
    """يربط سجلًا بسجل آخر من الجهة المقابلة (وارد <-> صادر). يرجع False لو الربط موجود من قبل."""
    other = s.get(_spec(kind)["record"], other_id)
    if other is None or other.is_deleted:
        raise AppError("السجل المراد ربطه غير موجود.")
    if record.type == "وارد" and other.type == "صادر":
        incoming, outgoing = record, other
    elif record.type == "صادر" and other.type == "وارد":
        incoming, outgoing = other, record
    else:
        raise AppError("الربط يكون بين وارد وصادر فقط.")
    exists = s.scalars(select(RecordLink.id).where(RecordLink.kind == kind, RecordLink.incoming_id == incoming.id,
                                                   RecordLink.outgoing_id == outgoing.id)).first()
    if exists:
        return False
    actor = security.current()
    s.add(RecordLink(kind=kind, incoming_id=incoming.id, outgoing_id=outgoing.id,
                     created_by=actor.username if actor else ""))
    _audit(s, "link_add", kind, incoming.id, {"الوارد": incoming.number, "الصادر": outgoing.number,
                                              "رقم الوارد": incoming.id, "رقم الصادر": outgoing.id})
    return True


def link_records(record_id: int, other_id: int, kind: str = "correspondence") -> None:
    require("edit")
    R = _spec(kind)["record"]
    with Session() as s, s.begin():
        record = s.get(R, record_id)
        if record is None or record.is_deleted:
            raise AppError("السجل غير موجود.")
        if not _link_in_session(s, kind, record, other_id):
            raise AppError("هذا الربط موجود بالفعل.")


def unlink_records(record_id: int, other_id: int, kind: str = "correspondence") -> None:
    """يفصل الربط فقط؛ لا يُحذف أي من السجلين."""
    require("edit")
    R = _spec(kind)["record"]
    with Session() as s, s.begin():
        a, b = s.get(R, record_id), s.get(R, other_id)
        if a is None or b is None:
            raise AppError("السجل غير موجود.")
        incoming, outgoing = (a, b) if a.type == "وارد" else (b, a)
        link = s.scalars(select(RecordLink).where(RecordLink.kind == kind, RecordLink.incoming_id == incoming.id,
                                                  RecordLink.outgoing_id == outgoing.id)).first()
        if link is None:
            raise AppError("لا يوجد ربط بين السجلين.")
        s.delete(link)
        _audit(s, "link_remove", kind, incoming.id, {"الوارد": incoming.number, "الصادر": outgoing.number,
                                                     "رقم الوارد": incoming.id, "رقم الصادر": outgoing.id})



def related_records(record_id: int, kind: str = "correspondence") -> list:
    """السجلات المرتبطة من الجهة المقابلة: الوارد يعرض ردوده الصادرة، والصادر يعرض الواردات التي يرد عليها."""
    require("view")
    R = _spec(kind)["record"]
    with Session() as s:
        record = s.get(R, record_id)
        if record is None:
            return []
        if record.type == "وارد":
            ids = select(RecordLink.outgoing_id).where(RecordLink.kind == kind, RecordLink.incoming_id == record_id)
        else:
            ids = select(RecordLink.incoming_id).where(RecordLink.kind == kind, RecordLink.outgoing_id == record_id)
        return list(s.scalars(select(R).options(selectinload(R.attachments))
                              .where(R.id.in_(ids), R.is_deleted.is_(False))
                              .order_by(R.date.desc(), R.id.desc())).all())


def link_counts(ids: list[int], kind: str = "correspondence") -> dict[int, int]:
    """عدد السجلات المرتبطة (غير المحذوفة) لكل سجل من القائمة."""
    require("view")
    if not ids:
        return {}
    R = _spec(kind)["record"]
    counts: dict[int, int] = {}
    with Session() as s:
        for mine, theirs in ((RecordLink.incoming_id, RecordLink.outgoing_id),
                             (RecordLink.outgoing_id, RecordLink.incoming_id)):
            rows = s.execute(select(mine, func.count()).join(R, R.id == theirs)
                             .where(RecordLink.kind == kind, mine.in_(ids), R.is_deleted.is_(False))
                             .group_by(mine)).all()
            for rid, n in rows:
                counts[rid] = counts.get(rid, 0) + n
    return counts


# ---------------------------------------------------------------- مواعيد المهام وتاريخ السجل
def set_presentation_deadline(pid: int, deadline: datetime | date | None) -> None:
    """موعد خاص بمهمة عرض واحدة (يتغلّب على موعد السجل العام). None يزيل الموعد الخاص."""
    require("edit")
    deadline = workflow.end_of_day(deadline)
    with Session() as s, s.begin():
        row = s.get(Presentation, pid)
        if row is None:
            raise AppError("مهمة العرض غير موجودة.")
        if row.status == "completed":
            raise AppError("المهمة معتمدة ولا يُعدَّل موعدها.")
        old, row.deadline = row.deadline, deadline
        _audit(s, "present_deadline", row.kind, row.record_id,
               {TASK_TARGETS[row.target_type][1]: _target_name(s, row), "من": old, "إلى": deadline})


# ---------------------------------------------------------------- تاريخ السجل
def record_history(record_id: int, kind: str = "correspondence") -> list[AuditLog]:
    """كل ما جرى على سجل (إنشاء، تعديل، ربط، عرض، رد...). للقراءة فقط."""
    require("view")
    _spec(kind)
    link_tail = f'%"رقم الصادر": {int(record_id)}}}'
    cond = or_((AuditLog.entity == kind) & (AuditLog.entity_id == record_id),
               (AuditLog.entity == kind) & AuditLog.action.in_(("link_add", "link_remove"))
               & AuditLog.details.like(link_tail))
    with Session() as s:
        return list(s.scalars(select(AuditLog).where(cond).order_by(AuditLog.id.desc())).all())


# ---------------------------------------------------------------- المرفقات (روابط خارجية)
def _clean_attachment(name: str, link: str, description: str = "") -> dict:
    link = links.validate_link(link)
    tail = link.replace("\\", "/").rstrip("/").split("/")[-1]
    name = " ".join((name or "").split())[:300] or tail[:300]
    store, file_path = "", link
    hit = astore.classify_link(link)          # داخل أحد مجلدي التخزين في storage.json: يُحفظ نسبيًا ومعه المخزن، وإلا كما أُدخل
    if hit:
        store, file_path = hit
    return {"file_name": name, "file_path": file_path, "store": store, "description": (description or "").strip()[:500]}


def list_attachments(cid: int, kind: str = "correspondence") -> list:
    require("view")
    spec = _spec(kind)
    A, fk = spec["attachment"], spec["fk"]
    with Session() as s:
        return list(s.scalars(select(A).where(getattr(A, fk) == cid).order_by(A.id)).all())


def add_attachment(cid: int, name: str, link: str, description: str = "", kind: str = "correspondence") -> int:
    require("edit")
    spec = _spec(kind)
    item = _clean_attachment(name, link, description)
    with Session() as s, s.begin():
        record = s.get(spec["record"], cid)
        if record is None or record.is_deleted:
            raise AppError(f"{spec['one']} غير موجودة.")
        att = spec["attachment"](**{spec["fk"]: cid}, kind="link", **item)
        s.add(att)
        s.flush()
        _audit(s, "attachment_add", kind, cid, {"الاسم": item["file_name"],
                                                "الرابط": astore.display_for("link", item["store"], item["file_path"])})
        return att.id


def update_attachment(att_id: int, name: str, description: str, link: str | None = None,
                      kind: str = "correspondence") -> None:
    """تعديل مرفق. link=None يترك الرابط كما هو (دائمًا للمرفقات القديمة المنسوخة)."""
    require("edit")
    spec = _spec(kind)
    with Session() as s, s.begin():
        att = s.get(spec["attachment"], att_id)
        if att is None:
            raise AppError("المرفق غير موجود.")
        old_link = astore.display(att)
        name = " ".join((name or "").split())[:300]
        if not name:
            raise AppError("اكتب اسم المرفق.")
        att.file_name, att.description = name, (description or "").strip()[:500]
        if link is not None and att.kind == "link":
            clean = links.validate_link(link)
            att.store, att.file_path = astore.classify_link(clean) or ("", clean)
        new_link = astore.display(att)
        _audit(s, "attachment_update", kind, getattr(att, spec["fk"]),
               {"الاسم": att.file_name, "الرابط": new_link,
                "الرابط السابق": old_link if old_link != new_link else ""})


def remove_attachment(att_id: int, kind: str = "correspondence") -> None:
    """يحذف سجل المرفق فقط؛ الملف الأصلي على السيرفر لا يُمَسّ أبدًا."""
    require("edit")
    spec = _spec(kind)
    with Session() as s, s.begin():
        att = s.get(spec["attachment"], att_id)
        if att is None:
            return
        _audit(s, "attachment_remove", kind, getattr(att, spec["fk"]),
               {"الاسم": att.file_name, "الرابط": astore.display(att)})
        s.delete(att)


def attachment_target(att) -> str:
    """الرابط الفعلي للمرفق: الخارجي كما أُدخل، والمحلي النسبي يُحسب وقت التشغيل من storage.json، والمنسوخ القديم من data.
    يرفع AppError برسالة عربية لو المسار المخزّن أو الإعداد غير صالح."""
    return astore.target(att)


def attachment_display(att) -> str:
    """نفس attachment_target للعرض والتصدير لكن لا يرفع خطأ."""
    return astore.display(att)


def is_current_commander() -> bool:
    """هل الحساب المسجّل حاليًا هو حساب القائد (is_commander)؟"""
    me = security.current()
    if me is None:
        return False
    with Session() as s:
        user = s.get(User, me.id)
        return bool(user is not None and user.is_active and user.is_commander)


def open_attachment(att, *, record_dist_open: bool | None = None) -> None:
    """يفتح المرفق من مكانه الأصلي. لا يغيّر الرابط المخزّن أبدًا، ويرفع رسالة واضحة لو تعذّر الفتح.
    عند نجاح الفتح يُسجَّل أن هذا المستخدم فتح مرفقات السجل (شرط «Seen by CO»).
    لا يُسجّل فتح التوزيعة الإلكترونية من خارج صفحة التوزيعات إلا لحساب القائد (أو عند تمرير record_dist_open=True)."""
    require("view")
    if record_dist_open is None:
        record_dist_open = is_current_commander()
    _open_target(att, record_dist_open=record_dist_open)


def _open_target(att, *, record_dist_open: bool = True) -> None:
    """الفتح الفعلي للمرفق وتسجيله. لا يفحص صلاحية العرض: المستدعي مسؤول عن التفويض (open_attachment، أو distribution لحسابات المستلمين)."""
    target = attachment_target(att)
    links.check_safe_launch(target)
    if links.is_url(target):
        if not webbrowser.open(target):
            raise AppError(f"تعذّر فتح الرابط:\n{target}")
        _note_attachment_opened(att, record_dist_open=record_dist_open)
        return
    try:
        exists = Path(target).exists()
    except OSError:
        exists = False
    if not exists:
        raise AppError(f"تعذّر فتح المرفق: الملف غير موجود أو السيرفر غير متاح من هذا الجهاز.\n{target}")
    _launch(target)
    _note_attachment_opened(att, record_dist_open=record_dist_open)


def _launch(target: str) -> None:
    if os.name == "nt":
        os.startfile(target)  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", target])


def _note_attachment_opened(att, *, record_dist_open: bool = True) -> None:
    kind, rid = (("signal", att.signal_id) if hasattr(att, "signal_id") else ("correspondence", getattr(att, "correspondence_id", None)))
    if rid:
        note_opened(kind, rid, getattr(att, "file_name", "") or "", record_dist_open=record_dist_open)


def note_opened(kind: str, record_id: int, attachment_name: str = "", *, record_dist_open: bool = True) -> None:
    me = security.current()
    if me is None:
        return
    with Session() as s, s.begin():
        if s.scalars(select(RecordOpen.id).where(RecordOpen.kind == kind, RecordOpen.record_id == record_id,
                                                 RecordOpen.username == me.username)).first() is None:
            s.add(RecordOpen(kind=kind, record_id=record_id, username=me.username))
    if record_dist_open:
        from . import distribution                       # استيراد متأخر: يسجّل حدث «فتح المرفق» لمن وُجّهت إليه توزيعة إلكترونية
        distribution.note_open(kind, record_id, attachment_name)


# ---------------------------------------------------------------- Seen by CO (اطلاع القائد)
def mark_seen(record_ids: list[int], kind: str = "correspondence") -> dict:
    """تعليم سجلات «Seen by CO» (من حساب المدير فقط). السجل الذي له مرفقات لا يُعلَّم إلا بعد أن يفتح المدير مرفقاته.
    يرجع {"done": [ids], "skipped": [(الرقم, السبب)]}."""
    me = require("mark_seen")
    spec = _spec(kind)
    R, A, fk = spec["record"], spec["attachment"], spec["fk"]
    done, skipped = [], []
    with Session() as s, s.begin():
        for rid in dict.fromkeys(record_ids):
            rec = s.get(R, rid)
            if rec is None or rec.is_deleted or rec.seen_by_co:
                continue
            has_files = s.scalar(select(func.count()).select_from(A).where(getattr(A, fk) == rid)) or 0
            opened = s.scalars(select(RecordOpen.id).where(RecordOpen.kind == kind, RecordOpen.record_id == rid,
                                                           RecordOpen.username == me.username)).first()
            if has_files and not opened:
                skipped.append((rec.number, "لم تُفتح مرفقاتها بعد"))
                continue
            rec.seen_by_co, rec.seen_at, rec.seen_by = True, clock.now(), me.username
            _audit(s, "seen", kind, rec.id, {"الرقم": rec.number, "العنوان": rec.title})
            done.append(rid)
    return {"done": done, "skipped": skipped}


def record_commander_view(record_id: int, kind: str = "correspondence") -> bool:
    """اطلاع القائد التلقائي: تُستدعى عند ظهور تفاصيل السجل فعلًا على شاشة القائد. تعلّم السجل «Seen by CO» (بتاريخ ووقت) لو الحساب الحالي هو القائد
    والسجل لم يُعلَّم من قبل. لا تفعل شيئًا لأي حساب آخر (ولو مديرًا)، ولا تغيّر سجلات الاطلاع القديمة. ترجع True لو سُجّل الاطلاع الآن."""
    me = require("view")
    R = _spec(kind)["record"]
    with Session() as s, s.begin():
        user = s.get(User, me.id)
        if user is None or not user.is_active or not user.is_commander:
            return False
        rec = s.get(R, record_id)
        if rec is None or rec.is_deleted or rec.seen_by_co:
            return False
        rec.seen_by_co, rec.seen_at, rec.seen_by = True, clock.now(), user.username
        _audit(s, "seen", kind, rec.id, {"الرقم": rec.number, "العنوان": rec.title, "الطريقة": "فتح التفاصيل (القائد)"})
        return True


def unmark_seen(record_id: int, kind: str = "correspondence") -> None:
    """إلغاء تعليم «Seen by CO» (للمدير) فتعود المكاتبة «جديدة»."""
    me = require("mark_seen")
    with Session() as s, s.begin():
        rec = s.get(_spec(kind)["record"], record_id)
        if rec is None or not rec.seen_by_co:
            return
        rec.seen_by_co, rec.seen_at, rec.seen_by = False, None, ""
        _audit(s, "unseen", kind, rec.id, {"الرقم": rec.number})


# ---------------------------------------------------------------- الإشعارات
_NOTIFY = ("create",)                       # الردود لم تعد إشعارات: الجديد ثم Seen فقط
NOTIFY_RETENTION_DAYS = 30                  # المقروء الأقدم من ذلك يُحذف تلقائيًا


_VISIT_NOTICES = ("visit_soon", "visit_today", "visit_needs_report")      # تنبيهات الزيارات (من «النظام»)
_VOYAGE_NOTICES = ("voyage_soon", "voyage_needs_completion")                # تنبيهات الطلعات (من «النظام»)


def _notification_query(me_id: int, me_name: str, after: int | None):
    q = select(AuditLog).where(or_(and_(AuditLog.action.in_(_NOTIFY), AuditLog.entity.in_(tuple(KINDS))),
                                   and_(AuditLog.action.in_(_VISIT_NOTICES), AuditLog.entity == "visit"),
                                   and_(AuditLog.action.in_(_VOYAGE_NOTICES), AuditLog.entity == "voyage")),
                               AuditLog.username != me_name)
    if after is not None:
        q = q.where(AuditLog.id > after)
    return q


def _chunks(ids, size: int = 500):
    ids = list(ids)
    for i in range(0, len(ids), size):
        yield ids[i:i + size]


def _open_work_map(s, kind: str, recs: dict) -> dict[int, tuple[bool, bool]]:
    """{رقم السجل: (هل له مهام مطلوبة أصلًا؟، هل ما زال منها شيء مفتوحًا؟)} لعدة سجلات باستعلام واحد (رد وعرض لم يُسند ولم يُنجز)."""
    rows: dict[int, list] = {rid: [] for rid in recs}
    for part in _chunks(recs):
        for rid, purpose, status in s.execute(select(Presentation.record_id, Presentation.purpose, Presentation.status).where(
                Presentation.kind == kind, Presentation.record_id.in_(part))).all():
            rows[rid].append((purpose, status))
    out: dict[int, tuple[bool, bool]] = {}
    for rid, rec in recs.items():
        r, incoming = rows[rid], rec.type == "وارد"
        needs = bool(r) or (incoming and bool(rec.response_required or rec.presentation_required))
        is_open = (any(st != "completed" for _p, st in r)
                   or (incoming and rec.response_required and rec.response_status not in ("issued", "closed"))
                   or (incoming and rec.presentation_required and not any(p == "present" for p, _st in r)))
        out[rid] = (needs, is_open)
    return out


def _visible_events(s, me, after: int | None = None, limit: int | None = None) -> list[tuple]:
    """الإشعارات السارية (أحدث حدث لكل سجل ونوع) بعد فلترة المحذوف وما انتهت مهمته. القائمة والعدّاد يعتمدان عليها معًا.
    تُحمَّل السجلات والمهام والزيارات دفعة واحدة لكل نوع (بدون استعلام لكل إشعار) حتى لا تبطؤ على السيرفر/الشبكة.
    «جديدة» تزول بإنجاز مهام السجل، «تم الرد» تزول لو أُعيد فتح الرد، Seen تزول لو أُلغي التعليم؛
    وما لا يحتاج إجراءً يبقى إشعار وروده (معلومة)."""
    q = _notification_query(me.id, me.username, after).order_by(AuditLog.id.desc()).limit(600)
    events, seen_keys = [], set()
    for a in s.scalars(q).all():
        key = (a.entity, a.entity_id, a.action)
        if not a.entity_id or key in seen_keys:
            continue
        seen_keys.add(key)
        events.append(a)
    recs: dict[str, dict] = {}
    work: dict[str, dict] = {}
    for kind in KINDS:
        ids = {a.entity_id for a in events if a.entity == kind}
        if not ids:
            continue
        R = _spec(kind)["record"]
        found: dict[int, object] = {}
        for part in _chunks(ids):
            found.update({r.id: r for r in s.scalars(select(R).where(R.id.in_(part), R.is_deleted.is_(False))).all()})
        recs[kind] = found
        work[kind] = _open_work_map(s, kind, found)
    visit_events = [a for a in events if a.entity == "visit"]
    visit_rel = {}
    if visit_events:
        from . import visits
        visit_rel = visits.relevant_visit_events(s, visit_events)
    voyage_events = [a for a in events if a.entity == "voyage"]
    voyage_rel = {}
    if voyage_events:
        from . import voyages
        voyage_rel = {k: v[0] for k, v in voyages.relevant_voyage_events(s, voyage_events).items()}
    out: list[tuple] = []
    from . import viewscope
    related = viewscope.related_records(s, me)          # None = «عرض جميع البيانات»؛ وإلا ما يخص الحساب فقط (فرد/فرع/عمل إضافي) بلا تكرار
    for a in events:
        if a.entity in ("visit", "voyage"):
            rec = (visit_rel if a.entity == "visit" else voyage_rel).get(a.id)
            if rec is None:
                continue
        else:
            rec = recs.get(a.entity, {}).get(a.entity_id)
            if rec is None:
                continue
            if a.action == "seen":
                ok = bool(rec.seen_by_co)
            elif a.action == "response_complete":
                ok = rec.response_status in ("issued", "closed")
            else:
                needs, is_open = work[a.entity][a.entity_id]
                ok = (not needs) or is_open
            if not ok:
                continue
        if related is not None and rec.id not in related.get(a.entity, ()):
            continue
        out.append((a, rec))
        if limit and len(out) >= limit:
            break
    return out


def _individually_read(s, user_id: int) -> set[int]:
    return set(s.scalars(select(NotificationRead.audit_id).where(NotificationRead.user_id == user_id)).all())


def mark_notification_read(audit_id: int) -> None:
    """تعليم إشعار واحد كمقروء للمستخدم الحالي فقط (لا يؤثر على بقية الإشعارات ولا على غيره من المستخدمين)."""
    me = require("view")
    with Session() as s, s.begin():
        if not s.scalar(select(AuditLog.id).where(AuditLog.id == audit_id)):
            raise AppError("هذا الإشعار لم يعد موجودًا.")
        if not s.scalar(select(NotificationRead.id).where(NotificationRead.user_id == me.id, NotificationRead.audit_id == audit_id)):
            s.add(NotificationRead(user_id=me.id, audit_id=audit_id))


def notification_count() -> int:
    """عدد الإشعارات غير المقروءة السارية للحساب الحالي فقط (أحداث الآخرين: سجل جديد، تم الرد، تنبيهات الزيارات والطلعات)."""
    me = security.current()
    if me is None:
        return 0
    with Session() as s:
        user = s.get(User, me.id)
        read = _individually_read(s, me.id)
        return sum(1 for a, _rec in _visible_events(s, me, user.notif_read_id if user else 0) if a.id not in read)


def notifications(limit: int = 100) -> list[dict]:
    """آخر الإشعارات السارية (المقروء الأقدم من NOTIFY_RETENTION_DAYS يومًا لا يظهر = يُمسح تلقائيًا) مع نصها الجاهز للحساب الحالي فقط: مكاتبة/إشارة جديدة، تم الرد، وتنبيهات الزيارات والطلعات."""
    me = require("view")
    out: list[dict] = []
    cutoff = datetime.now() - timedelta(days=NOTIFY_RETENTION_DAYS)
    with Session() as s:
        user = s.get(User, me.id)
        read_id = user.notif_read_id if user else 0
        read = _individually_read(s, me.id)
        events = [(a, r) for a, r in _visible_events(s, me, None, None)
                  if a.id > read_id and a.id not in read or a.timestamp >= cutoff][: (limit or 10**9)]
        vrecs = [rec for a, rec in events if a.entity == "visit"]
        vdicts = {}
        if vrecs:
            from . import visits
            vdicts = {d["id"]: d for d in visits.visit_dicts(s, vrecs)}
        vo_events = [(a, rec) for a, rec in events if a.entity == "voyage"]
        vo_dicts = {}
        if vo_events:
            from . import voyages
            vo_dicts = {d["id"]: d for d in voyages.voyage_dicts(s, [rec for _a, rec in vo_events])}
        for a, rec in events:
            if a.entity == "voyage":
                icon, kind_, text = voyages.notice_view(vo_dicts[rec.id])
                out.append({"id": a.id, "kind": "voyage", "record_id": a.entity_id, "type": kind_, "icon": icon,
                            "text": text, "who": a.username, "when": a.timestamp,
                            "unread": a.id > read_id and a.id not in read})
                continue
            if a.entity == "visit":
                icon, kind_, text = visits.notice_view(vdicts[rec.id], rec)
                out.append({"id": a.id, "kind": "visit", "record_id": a.entity_id, "type": kind_, "icon": icon,
                            "text": text, "who": a.username, "when": a.timestamp,
                            "unread": a.id > read_id and a.id not in read})
                continue
            one = KINDS[a.entity]["one"]
            try:
                d = json.loads(a.details) if a.details else {}
            except ValueError:
                d = {}
            if a.action == "create":
                icon, kind_ = "🆕", "new"
                text = f"{one} {rec.type} جديدة رقم {rec.number}: {rec.title}"
            elif a.action == "seen":
                icon, kind_ = "👁", "seen"
                text = f"{one} رقم {rec.number} شاهدها القائد (Seen by CO)"
            else:
                icon, kind_ = "↩", "replied"
                who = next((v for k, v in d.items() if k in ("الفرع", "القسم", "الضابط")), "")
                how = f"بالصادر {d['الصادر']}" if d.get("الصادر") else f"بدون صادر ({d.get('بدون صادر', '')})"
                text = f"تم الرد على {one} رقم {rec.number}" + (f" من {who}" if who else "") + f" {how}"
            out.append({"id": a.id, "kind": a.entity, "record_id": a.entity_id, "type": kind_, "icon": icon,
                        "text": text, "who": a.username, "when": a.timestamp,
                        "unread": a.id > read_id and a.id not in read})
    return out


def mark_notifications_read() -> None:
    me = security.current()
    if me is None:
        return
    with Session() as s, s.begin():
        user = s.get(User, me.id)
        if user:
            user.notif_read_id = s.scalar(select(func.max(AuditLog.id))) or 0
        for row in s.scalars(select(NotificationRead).where(NotificationRead.user_id == me.id)).all():
            s.delete(row)                      # لم تعد هناك حاجة للتعليم الفردي بعد «تعليم الكل»


# ---------------------------------------------------------------- الإحصائيات
def stats(kind: str = "correspondence") -> dict[str, int]:
    require("view")
    spec = _spec(kind)
    R, many = spec["record"], spec["many"]
    with Session() as s:
        def count(*conds) -> int:
            return s.scalar(select(func.count()).select_from(R).where(R.is_deleted.is_(False), *conds)) or 0
        return {
            f"إجمالي {many}": count(),
            "إجمالي الوارد": count(R.type == "وارد"),
            "إجمالي الصادر": count(R.type == "صادر"),
            f"{many} الجديدة": count(R.status == "جديدة"),
            "قيد الإجراء": count(R.status == "قيد الإجراء"),
            "تم الرد": count(R.status == "تم الرد"),
            "المغلقة": count(R.status == "مغلقة"),
            "العاجلة": count(R.importance == "عاجلة"),
        }


# ---------------------------------------------------------------- التصدير (التفاصيل في reports)
def export_excel(rows: list, kind: str = "correspondence") -> Path:
    from . import reports
    return reports.export_rows(rows, kind)


# ---------------------------------------------------------------- النسخ الاحتياطي
def _backup_impl() -> Path:
    """نسخة جديدة بتاريخ ووقت (لا تستبدل نسخة قديمة أبدًا) ومتحقَّق من سلامتها."""
    target = migrations.unique_dir(BACKUP_DIR, "backup")
    with db_lock():
        migrations.backup_database(DB_PATH, target)
    if ATTACH_DIR.exists():
        shutil.copytree(ATTACH_DIR, target / "attachments")
    if SETTINGS_PATH.exists():
        shutil.copy2(SETTINGS_PATH, target / "settings.json")
    if _db.STORAGE_CONFIG_PATH.exists():
        shutil.copy2(_db.STORAGE_CONFIG_PATH, target / "storage.json")
    return target


def backup() -> Path:
    require("backup")
    target = _backup_impl()
    with Session() as s, s.begin():
        _audit(s, "backup", "database", None, {"المجلد": target.name})
    return target


def quick_backup(include_files: bool = True) -> Path:
    """نسخة سريعة بصيغة ZIP متحقَّق منها داخل مجلد النسخ الاحتياطية بالبرنامج (قابلة للاستعادة مباشرة)."""
    return export_backup_archive(BACKUP_DIR, include_files=include_files, prefix="QuickBackup", record_export_state=False)


def restore_backup(folder: Path) -> Path:
    """استعادة نسخة من مجلد؛ يتم فحص النسخة أولًا ثم أخذ نسخة من الوضع الحالي للأمان. للمدير فقط."""
    require("restore")
    if has_users():
        _ensure_no_other_sessions()
    db = folder / "correspondence.db"
    if not db.is_file() or db.stat().st_size == 0:
        raise AppError("المجلد المحدد ليس نسخة احتياطية صحيحة أو قاعدة البيانات فيه فارغة.")
    migrations.check_database(db)
    safety = _backup_impl()
    with db_lock():
        engine.dispose()
        for suffix in ("-wal", "-shm"):
            Path(str(DB_PATH) + suffix).unlink(missing_ok=True)
        staged = DB_PATH.with_name(DB_PATH.name + ".restoring")
        try:
            shutil.copy2(db, staged)
            os.replace(staged, DB_PATH)
        finally:
            staged.unlink(missing_ok=True)
        if (folder / "attachments").is_dir():
            shutil.copytree(folder / "attachments", ATTACH_DIR, dirs_exist_ok=True)
        if (folder / "settings.json").exists() and not SETTINGS_PATH.exists():
            shutil.copy2(folder / "settings.json", SETTINGS_PATH)
        if (folder / "storage.json").exists() and not _db.STORAGE_CONFIG_PATH.exists():
            shutil.copy2(folder / "storage.json", _db.STORAGE_CONFIG_PATH)
        migrations.run(DB_PATH, BACKUP_DIR)          # لو النسخة قديمة تُرحَّل لآخر نسخة
        Base.metadata.create_all(engine)
        migrations.stamp(DB_PATH)
    with Session() as s, s.begin():
        _audit(s, "restore", "database", None, {"من": folder.name, "نسخة الأمان": safety.name})
    return safety


# ---------------------------------------------------------------- الجلسات المفتوحة (تعدد المستخدمين)
_SESSION = {"token": None}
SESSION_TIMEOUT_SECONDS = 150          # الجلسة التي لم تُحدَّث منذ أكثر من ذلك تُعتبر مغلقة


def session_start() -> None:
    """يسجّل أن هذا المستخدم فتح البرنامج الآن (يُحدَّث كل 30 ثانية)."""
    me = security.current()
    token = uuid.uuid4().hex
    with Session() as s, s.begin():
        s.query(AppSession).filter(AppSession.last_seen < clock.now() - timedelta(days=1)).delete()   # جلسات قديمة منسية
        s.add(AppSession(token=token, username=me.username if me else "", host=socket.gethostname(), pid=os.getpid()))
    _SESSION["token"] = token


def session_ping() -> None:
    token = _SESSION["token"]
    if not token:
        return
    with Session() as s, s.begin():
        row = s.scalars(select(AppSession).where(AppSession.token == token)).first()
        if row is None:                       # مثلًا بعد استعادة نسخة احتياطية: نعيد التسجيل
            me = security.current()
            s.add(AppSession(token=token, username=me.username if me else "", host=socket.gethostname(), pid=os.getpid()))
        else:
            row.last_seen = clock.now()


def session_end() -> None:
    token, _SESSION["token"] = _SESSION["token"], None
    if token:
        with Session() as s, s.begin():
            s.query(AppSession).filter(AppSession.token == token).delete()


def active_sessions(include_me: bool = True) -> list[AppSession]:
    limit = clock.now() - timedelta(seconds=SESSION_TIMEOUT_SECONDS)
    with Session() as s:
        rows = list(s.scalars(select(AppSession).where(AppSession.last_seen >= limit).order_by(AppSession.started_at)).all())
    return rows if include_me else [r for r in rows if r.token != _SESSION["token"]]


def _ensure_no_other_sessions() -> None:
    others = active_sessions(include_me=False)
    if others:
        names = "، ".join(f"{r.username or '؟'} ({r.host})" for r in others[:5])
        raise AppError(f"لا يمكن الاستعادة الآن لأن مستخدمين آخرين متصلين: {names}. اطلب منهم إغلاق البرنامج ثم أعد المحاولة.")


def storage_info() -> dict:
    """مكان التخزين ووضعه (محلي/شبكة) لعرضه في صفحة النسخ الاحتياطي وللتحذير."""
    with engine.connect() as conn:
        mode = conn.exec_driver_sql("PRAGMA journal_mode").scalar()
    return {"db": DB_PATH, "network": STORAGE_IS_NETWORK, "journal_mode": mode,
            "size": DB_PATH.stat().st_size if DB_PATH.exists() else 0}


# ---------------------------------------------------------------- نسخة احتياطية كاملة قابلة للنقل (zip)
_STATE_FILE = DATA_DIR / "backup_state.json"


def _state_read() -> dict:
    try:
        return json.loads(_STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _state_write(**values) -> None:
    state = _state_read()
    state.update({k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in values.items()})
    try:
        _STATE_FILE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    except OSError:
        log.warning("تعذّر حفظ حالة النسخ الاحتياطي")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _counts(db: Path) -> dict:
    conn = sqlite3.connect(db)
    try:
        def n(table):
            try:
                return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            except sqlite3.DatabaseError:
                return 0
        return {"correspondence": n("correspondence"), "signals": n("signals"), "attachments_links": n("attachments") + n("signal_attachments"),
                "users": n("users"), "audit_log": n("audit_log")}
    finally:
        conn.close()


def export_backup_archive(destination, include_files: bool = True, prefix: str = "CorrespondenceBackup",
                          record_export_state: bool = True) -> Path:
    """نسخة احتياطية **كاملة** في ملف zip واحد تُحفظ في أي مكان (فلاشة/سيرفر آخر أو مجلد النسخ السريعة): كل البيانات
    (سجلات، إشارات، مرفقات وروابطها «الهايبر لينك»، جهات، أفرع، أقسام، أشخاص، مستخدمون، سجل العمليات) + الإعدادات +
    storage.json + الملفات المنسوخة داخل البرنامج. تُستعاد من «استعادة من ملف»."""
    me = require("backup")
    dest = Path(destination)
    stamp = clock.now()
    if dest.is_dir():
        base_name = f"{prefix}_{stamp:%Y-%m-%d_%H%M%S}"
        dest = dest / f"{base_name}.zip"
        counter = 1
        while dest.exists():
            dest = dest.parent / f"{base_name}_{counter}.zip"
            counter += 1
    elif dest.suffix.lower() != ".zip":
        dest = dest.with_suffix(".zip")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="corr_backup_"))
    tmp_dest = dest.with_name(dest.name + ".tmp")
    try:
        with db_lock():
            db_copy = migrations.backup_database(DB_PATH, tmp)
        if not db_copy.is_file() or db_copy.stat().st_size == 0:
            raise AppError("فشل إنشاء نسخة قاعدة البيانات (الملف فارغ).")
        index_csv, index_xlsx = _attachments_index(db_copy, tmp)
        manifest = {"format": 1, "app": "CorrespondenceSystem", "schema_version": migrations.LATEST,
                    "created_at": stamp.isoformat(timespec="seconds"), "created_by": me.username,
                    "computer": socket.gethostname(), "includes_files": bool(include_files),
                    "records": _counts(db_copy), "db_sha256": _sha256(db_copy),
                    "db_size": db_copy.stat().st_size}
        tmp_zip = tmp / "backup.zip"
        with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED) as z:
            z.write(db_copy, "correspondence.db")
            z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            z.writestr("README.txt", "نسخة احتياطية من نظام إدارة ومتابعة المكاتبات والإشارات.\n"
                                     "للاستعادة: افتح البرنامج ← النسخ الاحتياطي ← استعادة من ملف نسخة احتياطية (أو من شاشة أول تشغيل).\n")
            z.write(index_csv, "attachments_links.csv")          # فهرس مقروء بكل مرفق ومساره (يعمل حتى بدون البرنامج)
            z.write(index_xlsx, "attachments_links.xlsx")
            if SETTINGS_PATH.exists():
                z.write(SETTINGS_PATH, "settings.json")
            if _db.STORAGE_CONFIG_PATH.exists():
                z.write(_db.STORAGE_CONFIG_PATH, "storage.json")
            if include_files and ATTACH_DIR.exists():
                for f in ATTACH_DIR.rglob("*"):
                    if f.is_file():
                        z.write(f, "attachments/" + f.relative_to(ATTACH_DIR).as_posix())
        if not tmp_zip.is_file() or tmp_zip.stat().st_size == 0:
            raise AppError("فشل إنشاء ملف النسخة الاحتياطية (الملف فارغ).")
        with zipfile.ZipFile(tmp_zip) as z:
            names = set(z.namelist())
            if (z.testzip() is not None or "correspondence.db" not in names or "manifest.json" not in names
                    or z.getinfo("correspondence.db").file_size == 0):
                raise AppError("فشل التحقق من ملف النسخة الاحتياطية، لم يتم حفظ شيء.")
        shutil.copy2(tmp_zip, tmp_dest)
        os.replace(tmp_dest, dest)
    except BaseException:
        tmp_dest.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if record_export_state:
        _state_write(last_export=stamp, last_export_path=str(dest))
    with Session() as s, s.begin():
        _audit(s, "backup_export", "database", None, {"الملف": dest.name, "يشمل الملفات": bool(include_files),
                                                       "عدد المكاتبات": manifest["records"]["correspondence"]})
    return dest


def _attachments_index(db: Path, tmp: Path) -> tuple[Path, Path]:
    """فهرس بكل المرفقات: نوع السجل، رقمه، عنوانه، اسم المرفق، **المسار/الرابط الكامل وقت النسخ**. يُحفظ داخل النسخة الاحتياطية."""
    conn = sqlite3.connect(db)
    try:
        def query(store_expr: str):
            return (f"SELECT 'مكاتبة', r.type, r.number, r.date, r.title, a.file_name, a.file_path, a.kind, {store_expr} "
                    "FROM attachments a JOIN correspondence r ON r.id = a.correspondence_id WHERE r.is_deleted = 0 "
                    "UNION ALL "
                    f"SELECT 'إشارة', r.type, r.number, r.date, r.title, a.file_name, a.file_path, a.kind, {store_expr} "
                    "FROM signal_attachments a JOIN signals r ON r.id = a.signal_id WHERE r.is_deleted = 0")
        try:
            rows = conn.execute(query("a.store")).fetchall()
        except sqlite3.DatabaseError:
            try:
                rows = conn.execute(query("''")).fetchall()          # قاعدة بلا عمود store (إصدار أقدم)
            except sqlite3.DatabaseError:
                rows = []
    finally:
        conn.close()
    rows = [(*r[:6], astore.display_for(r[7] or "link", r[8] or "", r[6]), r[7]) for r in rows]
    import pandas as pd
    df = pd.DataFrame(rows, columns=["الوحدة", "النوع", "الرقم", "التاريخ", "العنوان", "اسم المرفق", "المسار / الرابط", "نوع المرفق"])
    df["نوع المرفق"] = df["نوع المرفق"].map({"link": "رابط/مسار", "file": "ملف منسوخ داخل البرنامج"}).fillna("")
    safe_df = df.copy()
    for col in safe_df.columns:
        safe_df[col] = safe_df[col].map(textutil.sanitize_spreadsheet_cell)
    csv_path, xlsx_path = tmp / "attachments_links.csv", tmp / "attachments_links.xlsx"
    safe_df.to_csv(csv_path, index=False, encoding="utf-8-sig")
    safe_df.to_excel(xlsx_path, index=False, sheet_name="المرفقات")
    return csv_path, xlsx_path


def is_encrypted_backup_file(path) -> bool:
    """هل الملف المحدد نسخة احتياطية مشفّرة بـ AES-256-GCM (.csbak)؟"""
    p = Path(path)
    if not p.is_file() or p.stat().st_size == 0:
        return False
    from . import crypto_utils
    try:
        with open(p, "rb") as f:
            head = f.read(len(crypto_utils.BACKUP_MAGIC))
        return crypto_utils.is_encrypted_backup(head)
    except OSError:
        return False


def export_encrypted_backup_archive(destination, password: str, include_files: bool = True,
                                    prefix: str = "CorrespondenceBackup", record_export_state: bool = True) -> Path:
    """إنشاء نسخة احتياطية كاملة مشفّرة بـ AES-256-GCM (.csbak)."""
    from . import crypto_utils
    require("backup")
    pwd = (password or "").strip()
    if len(pwd) < 8:
        raise AppError("كلمة مرور تشفير النسخة الاحتياطية يجب ألا تقل عن 8 أحرف.")
    dest = Path(destination)
    stamp = clock.now()
    if dest.is_dir():
        dest = dest / f"{prefix}_{stamp:%Y-%m-%d_%H%M%S}.csbak"
    elif dest.suffix.lower() != ".csbak":
        dest = dest.with_suffix(".csbak")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="corr_enc_bak_"))
    tmp_dest = dest.with_name(dest.name + ".tmp")
    try:
        plain_zip = export_backup_archive(tmp, include_files=include_files, prefix=prefix, record_export_state=False)
        enc_bytes = crypto_utils.encrypt_backup_bytes(plain_zip.read_bytes(), pwd)
        tmp_dest.write_bytes(enc_bytes)
        os.replace(tmp_dest, dest)
    except BaseException:
        tmp_dest.unlink(missing_ok=True)
        raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if record_export_state:
        _state_write(last_export=stamp, last_export_path=str(dest))
    with Session() as s, s.begin():
        _audit(s, "backup_export", "database", None, {"الملف": dest.name, "مشفّرة": True,
                                                       "يشمل الملفات": bool(include_files)})
    return dest


def inspect_backup_archive(path, password: str = "") -> dict:
    """يقرأ بيانات النسخة (تاريخ، عدد السجلات...) بدون استعادتها، ويدعم كلاً من ZIP و.csbak المشفّرة."""
    path = Path(path)
    if not path.is_file() or path.stat().st_size == 0:
        raise AppError("ملف النسخة الاحتياطية غير موجود أو فارغ.")
    tmp_dec: Path | None = None
    try:
        target = path
        if is_encrypted_backup_file(path):
            from . import crypto_utils
            plain = crypto_utils.decrypt_backup_bytes(path.read_bytes(), password)
            tmp_dec = Path(tempfile.mkdtemp(prefix="corr_inspect_"))
            target = tmp_dec / "decrypted.zip"
            target.write_bytes(plain)
        if not zipfile.is_zipfile(target):
            raise AppError("الملف المحدد ليس ملف نسخة احتياطية (ZIP / CSBAK) صالحًا.")
        try:
            with zipfile.ZipFile(target) as z:
                if z.testzip() is not None:
                    raise AppError("ملف النسخة الاحتياطية تالف أو غير مكتمل.")
                names = set(z.namelist())
                if not names or "correspondence.db" not in names or "manifest.json" not in names:
                    raise AppError("ملف النسخة الاحتياطية غير مكتمل (لا يحتوي على قاعدة البيانات أو بيانات التعريف).")
                if z.getinfo("correspondence.db").file_size == 0:
                    raise AppError("قاعدة البيانات داخل ملف النسخة الاحتياطية فارغة.")
                try:
                    manifest = json.loads(z.read("manifest.json").decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    raise AppError("بيانات التعريف داخل النسخة الاحتياطية تالفة.") from None
        except zipfile.BadZipFile:
            raise AppError("ملف النسخة الاحتياطية تالف أو غير صالح.") from None
        if not isinstance(manifest, dict) or manifest.get("app") != "CorrespondenceSystem":
            raise AppError("الملف المحدد ليس نسخة احتياطية من هذا البرنامج.")
        return manifest
    finally:
        if tmp_dec is not None:
            shutil.rmtree(tmp_dec, ignore_errors=True)


def restore_from_archive(path, password: str = "") -> dict:
    """استعادة نسخة zip أو csbak مشفّرة. مسموحة للمدير، أو بدون تسجيل دخول لو البرنامج جديد (لا يوجد مستخدمون) كي تُستعاد البيانات بعد إعادة التنزيل.
    تُفحص النسخة وتُؤخذ نسخة أمان من الوضع الحالي، وتُرفض لو يوجد مستخدمون آخرون متصلون."""
    path = Path(path)
    fresh = not has_users()
    if not fresh:
        require("restore")
        _ensure_no_other_sessions()
    manifest = inspect_backup_archive(path, password=password)
    tmp = Path(tempfile.mkdtemp(prefix="corr_restore_"))
    try:
        zip_path = path
        if is_encrypted_backup_file(path):
            from . import crypto_utils
            zip_path = tmp / "_decrypted.zip"
            zip_path.write_bytes(crypto_utils.decrypt_backup_bytes(path.read_bytes(), password))
        with zipfile.ZipFile(zip_path) as z:
            if z.testzip() is not None:
                raise AppError("ملف النسخة الاحتياطية تالف.")
            root = tmp.resolve()
            for member in z.namelist():                       # حماية من مسارات خبيثة داخل الملف
                if not (tmp / member).resolve().is_relative_to(root):
                    raise AppError("ملف النسخة الاحتياطية يحتوي مسارات غير آمنة.")
            z.extractall(tmp)
        db = tmp / "correspondence.db"
        if not db.is_file() or db.stat().st_size == 0:
            raise AppError("قاعدة البيانات داخل النسخة الاحتياطية فارغة أو مفقودة.")
        if manifest.get("db_sha256") and _sha256(db) != manifest["db_sha256"]:
            raise AppError("ملف النسخة الاحتياطية تالف (فشل فحص السلامة).")
        migrations.check_database(db)
        safety = None
        if DB_PATH.exists():
            try:
                safety = _backup_impl()
            except Exception:
                log.exception("تعذّر أخذ نسخة أمان قبل الاستعادة")
        with db_lock():
            engine.dispose()
            for suffix in ("-wal", "-shm"):
                Path(str(DB_PATH) + suffix).unlink(missing_ok=True)
            staged = DB_PATH.with_name(DB_PATH.name + ".restoring")
            try:
                shutil.copy2(db, staged)
                os.replace(staged, DB_PATH)
            finally:
                staged.unlink(missing_ok=True)
            if (tmp / "attachments").is_dir():
                shutil.copytree(tmp / "attachments", ATTACH_DIR, dirs_exist_ok=True)
            if (tmp / "settings.json").exists() and not SETTINGS_PATH.exists():
                shutil.copy2(tmp / "settings.json", SETTINGS_PATH)
            if (tmp / "storage.json").exists() and not _db.STORAGE_CONFIG_PATH.exists():
                shutil.copy2(tmp / "storage.json", _db.STORAGE_CONFIG_PATH)
            migrations.run(DB_PATH, BACKUP_DIR)                    # لو النسخة من إصدار أقدم تُرحَّل لآخر إصدار
            Base.metadata.create_all(engine)
            migrations.stamp(DB_PATH)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    with Session() as s, s.begin():
        _audit(s, "restore", "database", None, {"من ملف": path.name, "تاريخ النسخة": manifest.get("created_at"),
                                                "نسخة الأمان": safety.name if safety else ""})
    return {"manifest": manifest, "safety": safety}


AUTO_BACKUP_KEEP_OPTIONS: tuple[int, ...] = (7, 14, 30)
IDLE_LOCK_OPTIONS: tuple[tuple[int, str], ...] = (
    (5, "بعد 5 دقائق"),
    (10, "بعد 10 دقائق"),
    (15, "بعد 15 دقيقة (موصى به)"),
    (30, "بعد 30 دقيقة"),
    (60, "بعد 60 دقيقة"),
    (0, "معطّل (لا يقفل تلقائيًا)"),
)


def get_auto_backup_keep() -> int:
    """عدد النسخ اليومية التلقائية التي يُحتفظ بها في data/backups/auto (الافتراضي 14 يومًا)."""
    try:
        val = int(_settings_read().get("auto_backup_keep", 14))
        return val if val in AUTO_BACKUP_KEEP_OPTIONS else 14
    except (TypeError, ValueError):
        return 14


def set_auto_backup_keep(keep: int) -> int:
    require("backup")
    val = int(keep)
    if val not in AUTO_BACKUP_KEEP_OPTIONS:
        raise AppError("عدد الأيام المختار غير مدعوم.")
    _settings_write(auto_backup_keep=val)
    with Session() as s, s.begin():
        _audit(s, "settings", "app", None, {"الاحتفاظ بالنسخ اليومية": val})
    return val


def get_idle_lock_minutes() -> int:
    """مهلة قفل الشاشة التلقائي عند الخمول بالدقائق (الافتراضي 15 دقيقة؛ 0 = معطّل)."""
    env_val = os.environ.get("CORRESPONDENCE_SESSION_IDLE_MINUTES")
    if env_val is not None and str(env_val).strip() != "":
        try:
            return max(0, int(env_val))
        except ValueError:
            pass
    raw = _settings_read().get("idle_lock_minutes")
    if raw is None:
        return 15
    try:
        val = int(raw)
        return val if val in {m for m, _ in IDLE_LOCK_OPTIONS} else 15
    except (TypeError, ValueError):
        return 15


def set_idle_lock_minutes(minutes: int) -> int:
    require("manage_users")
    val = int(minutes)
    if val not in {m for m, _ in IDLE_LOCK_OPTIONS}:
        raise AppError("مهلة القفل المختارة غير مدعومة.")
    _settings_write(idle_lock_minutes=val)
    with Session() as s, s.begin():
        _audit(s, "settings", "app", None, {"قفل الخمول (دقائق)": val})
    return val


def verify_current_password(password: str) -> bool:
    """التحقق من كلمة مرور الحساب الحالي لفتح شاشة القفل دون إنهاء الجلسة."""
    me = security.current()
    if me is None or not password:
        return False
    with Session() as s:
        u = s.get(User, me.id)
        if u is None or not u.is_active:
            return False
        return bool(security.verify_password(password, u.password_hash))


def auto_backup(keep: int | None = None, *, force: bool = False, silent_any_user: bool = False) -> Path | None:
    """نسخة يومية تلقائية صامتة (قاعدة البيانات + الإعدادات) عند أول فتح يوميًا، ويُحتفظ بآخر `keep` يوم فقط.
    آمنة للعمل على مجلد مشترك (تتحقق مرة ثانية داخل db_lock حتى لا تتكرر لو فتح جهازان في نفس اللحظة)."""
    if silent_any_user:
        if security.current() is None:
            return None
    else:
        require("backup")
    keep_n = int(keep) if keep is not None else get_auto_backup_keep()
    folder = BACKUP_DIR / "auto"
    folder.mkdir(parents=True, exist_ok=True)
    if not force:
        existing = sorted((p for p in folder.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime)
        if existing and (datetime.now().timestamp() - existing[-1].stat().st_mtime) < 20 * 3600:
            return None
    with db_lock():
        if not force:
            existing = sorted((p for p in folder.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime)
            if existing and (datetime.now().timestamp() - existing[-1].stat().st_mtime) < 20 * 3600:
                return None
        target = migrations.unique_dir(folder, "auto")
        migrations.backup_database(DB_PATH, target)
    if SETTINGS_PATH.exists():
        shutil.copy2(SETTINGS_PATH, target / "settings.json")
    _state_write(last_auto=clock.now())
    for old in sorted((p for p in folder.iterdir() if p.is_dir()), key=lambda p: p.stat().st_mtime)[:-keep_n]:
        shutil.rmtree(old, ignore_errors=True)
    return target


def _settings_read() -> dict:
    try:
        return json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _settings_write(**values) -> None:
    data = _settings_read()
    data.update(values)
    SETTINGS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# الخطوط المعتمدة للبرنامج (عربي وإنجليزي، مضمونة 100% بدون إنترنت)
APP_FONTS: tuple[tuple[str, str], ...] = (
    ("Cairo", "Cairo — خط حديث وأنيق (مدمج مع البرنامج)"),
    ("Segoe UI", "Segoe UI — الخط السابق الافتراضي لويندوز"),
    ("Tahoma", "Tahoma — خط رسمي واضح ومثالي للجداول"),
    ("Arial", "Arial — خط رسمي قياسي للمكاتبات والتقارير"),
    ("Calibri", "Calibri — خط رسمي حديث وواضح في الطباعة"),
)
_VALID_FONTS = {f for f, _label in APP_FONTS}


def get_app_font() -> str:
    """الخط المختار للبرنامج من data/settings.json (الافتراضي Cairo)."""
    val = str(_settings_read().get("font_family") or "Cairo").strip()
    return val if val in _VALID_FONTS else "Cairo"


def set_app_font(family: str) -> str:
    """تغيير خط البرنامج (للمدير فقط). يُحفظ في data/settings.json ويسري على الواجهة والتقارير."""
    require("manage_users")
    fam = (family or "").strip()
    if fam not in _VALID_FONTS:
        raise AppError("الخط المختار غير مدعوم.")
    _settings_write(font_family=fam)
    with Session() as s, s.begin():
        _audit(s, "settings", "app", None, {"الخط": fam})
    return fam


def default_backup_dir() -> Path:
    """مكان النسخ الأسبوعية التلقائية: **خارج مجلد البرنامج** (C:\\CorrespondenceSystem_Backups) كي تبقى لو حُذف البرنامج بمحتوياته."""
    return Path("C:/CorrespondenceSystem_Backups") if os.name == "nt" else Path.home() / "CorrespondenceSystem_Backups"


def auto_backup_dir() -> Path:
    value = _settings_read().get("auto_backup_dir")
    return Path(value) if value else default_backup_dir()


def set_auto_backup_dir(path) -> Path:
    """تغيير مكان النسخ الأسبوعية التلقائية (يُتحقق أن المجلد قابل للكتابة)."""
    require("backup")
    folder = Path(path)
    try:
        folder.mkdir(parents=True, exist_ok=True)
        probe = folder / ".write_test"
        probe.write_text("ok"); probe.unlink()
    except OSError as e:
        raise AppError(f"لا يمكن الكتابة في هذا المجلد:\n{folder}\n{e}")
    if DATA_DIR in folder.resolve().parents or folder.resolve() == DATA_DIR.resolve():
        raise AppError("اختر مكانًا خارج مجلد data الخاص بالبرنامج (فالهدف حفظ النسخة بعيدًا عنه).")
    _settings_write(auto_backup_dir=str(folder))
    return folder


def weekly_backup(keep: int = 8, force: bool = False) -> Path | None:
    """نسخة كاملة (zip) تلقائيًا **كل أسبوع** في مجلد خارج البرنامج، ويُحتفظ بآخر `keep` نسخ. تعمل عند دخول من له صلاحية النسخ."""
    require("backup")
    last = backup_status()["last_weekly"]
    if not force and last is not None and (clock.now() - last) < timedelta(days=7):
        return None
    folder = auto_backup_dir()
    folder.mkdir(parents=True, exist_ok=True)
    out = export_backup_archive(folder, include_files=True, prefix="Weekly")
    _state_write(last_weekly=clock.now(), last_weekly_path=str(out))
    old = sorted(folder.glob("Weekly_*.zip"), key=lambda p: p.stat().st_mtime)
    for p in old[:-keep]:
        p.unlink(missing_ok=True)
    return out


def backup_status() -> dict:
    """آخر نسخة خارجية (zip) وآخر نسخة تلقائية وآخر نسخة أسبوعية، وكم يومًا مرّ."""
    st = _state_read()

    def parse(key):
        try:
            return datetime.fromisoformat(st[key])
        except Exception:
            return None
    last_export, last_auto, last_weekly = parse("last_export"), parse("last_auto"), parse("last_weekly")
    auto_folder = BACKUP_DIR / "auto"
    auto_count = sum(1 for p in auto_folder.iterdir() if p.is_dir()) if auto_folder.exists() else 0
    return {"last_export": last_export, "last_export_path": st.get("last_export_path", ""), "last_auto": last_auto,
            "auto_count": auto_count, "auto_keep": get_auto_backup_keep(),
            "last_weekly": last_weekly, "last_weekly_path": st.get("last_weekly_path", ""),
            "weekly_dir": auto_backup_dir(),
            "days_since_export": (clock.now() - last_export).days if last_export else None}


# ---------------------------------------------------------------- صيانة المرفقات (فحص الصحة + ترحيل المسارات + التحويل لمسار نسبي)
def _path_exists(target: str) -> bool:
    try:
        return Path(target).exists()
    except OSError:
        return False


def _match_prefix_replace(raw_path: str, old_prefix: str, new_prefix: str) -> str | None:
    """يستبدل بادئة المسار القديم بالجديد مع تجاهل فروق / و \\ وحالة الأحرف على ويندوز. يرجع None لو لم يطابق."""
    raw = (raw_path or "").strip()
    old_p = (old_prefix or "").strip()
    if not raw or not old_p or links.is_url(raw):
        return None
    is_win_old = os.name == "nt" or (len(old_p) >= 2 and old_p[1] == ":") or old_p.startswith("\\\\") or (len(raw) >= 2 and raw[1] == ":") or raw.startswith("\\\\")
    old_sep = "\\" if is_win_old else "/"
    raw_n = raw.replace("/", "\\") if is_win_old else raw.replace("\\", "/")
    old_n = (old_p.replace("/", "\\") if is_win_old else old_p.replace("\\", "/")).rstrip(old_sep)
    cmp_raw = raw_n.lower() if is_win_old else raw_n
    cmp_old = old_n.lower() if is_win_old else old_n
    if cmp_raw == cmp_old:
        tail = ""
    elif cmp_raw.startswith(cmp_old + old_sep):
        tail = raw_n[len(old_n):]
    else:
        return None
    new_s = (new_prefix or "").strip()
    is_win_new = os.name == "nt" or (len(new_s) >= 2 and new_s[1] == ":") or new_s.startswith("\\\\")
    new_sep = "\\" if is_win_new else "/"
    new_n = (new_s.replace("/", "\\") if is_win_new else new_s.replace("\\", "/")).rstrip(new_sep)
    tail_n = tail.replace("\\", new_sep).replace("/", new_sep)
    return new_n + tail_n


def check_attachments_health() -> dict:
    """يفحص جميع مرفقات المكاتبات والإشارات وكشوف طاقم الطلعات ويرجع السليم والمفقود والروابط الخارجية (للمدير)."""
    require("backup")
    items: list[dict] = []
    ok_cnt = broken_cnt = url_cnt = 0
    with Session() as s:
        for kind in KINDS:
            spec = _spec(kind)
            R, A, fk_name = spec["record"], spec["attachment"], spec["fk"]
            fk_col = getattr(A, fk_name)
            rows = s.execute(select(A, R.number, R.title).join(R, R.id == fk_col).where(R.is_deleted.is_(False)).order_by(A.id.desc())).all()
            for att, rec_num, rec_title in rows:
                att_kind = getattr(att, "kind", "link") or "link"
                store = getattr(att, "store", "") or ""
                try:
                    resolved = astore.target_for(att_kind, store, att.file_path, allow_fallback=False)
                    err = ""
                except AppError as e:
                    resolved, err = att.file_path, str(e)
                if links.is_url(resolved):
                    status, exists = "url", True
                    url_cnt += 1
                elif err:
                    status, exists = "broken", False
                    broken_cnt += 1
                else:
                    exists = _path_exists(resolved)
                    status = "ok" if exists else "broken"
                    if exists:
                        ok_cnt += 1
                    else:
                        broken_cnt += 1
                mode = ("منسوخ" if att_kind != "link" else "نسبي للبرنامج" if store == astore.STORE_RELATIVE
                        else f"مخزن ({store})" if store else "رابط ويب" if status == "url" else "مسار مطلق")
                is_external = (status == "ok" and mode == "مسار مطلق" and astore.to_relative_to_app(resolved) is None)
                items.append({
                    "kind": kind, "unit": spec["one"], "att_id": att.id, "record_id": getattr(att, fk_name),
                    "number": rec_num or "", "title": rec_title or "", "file_name": att.file_name or "",
                    "mode": mode, "stored": att.file_path or "", "resolved": resolved,
                    "status": status, "exists": exists, "external": is_external, "error": err,
                })
        # كشوف طاقم الطلعات
        from .database import Voyage
        for v in s.scalars(select(Voyage).where(Voyage.is_deleted.is_(False), Voyage.crew_list_link != "")).all():
            raw = (v.crew_list_link or "").strip()
            resolved = astore.resolve_relative(raw) if raw.startswith(("./", "../", ".\\", "..\\")) else raw
            if links.is_url(resolved):
                status, exists = "url", True; url_cnt += 1
            else:
                exists = _path_exists(resolved)
                status = "ok" if exists else "broken"
                ok_cnt += int(exists); broken_cnt += int(not exists)
            mode = "نسبي للبرنامج" if raw.startswith(("./", "../", ".\\", "..\\")) else "مسار مطلق"
            is_external = (status == "ok" and mode == "مسار مطلق" and astore.to_relative_to_app(resolved) is None)
            items.append({
                "kind": "voyage", "unit": "طلعة إبحار", "att_id": v.id, "record_id": v.id,
                "number": v.item_number or str(v.id), "title": v.name or "", "file_name": "كشف الطاقم",
                "mode": mode, "stored": raw, "resolved": resolved,
                "status": status, "exists": exists, "external": is_external, "error": "",
            })
    rel_cnt = sum(1 for x in items if x["mode"] in ("نسبي للبرنامج", "منسوخ") or x["mode"].startswith("مخزن"))
    ext_cnt = sum(1 for x in items if x.get("external"))
    conv_cnt = sum(1 for x in items if x["status"] == "ok" and x["mode"] == "مسار مطلق" and not x.get("external"))
    return {
        "total": len(items), "ok": ok_cnt, "broken": broken_cnt, "urls": url_cnt, "items": items,
        "readiness": {"ready": rel_cnt + url_cnt, "convertible": conv_cnt, "external": ext_cnt, "broken": broken_cnt},
    }


def convert_attachments_to_relative(apply: bool = False) -> dict:
    """يحوّل المرفقات ذات المسار المطلق الواقعة داخل مجلد البرنامج أو بجانبه (المجلد الأب) إلى مسار نسبي (store='relative')
    بحيث تعمل تلقائيًا عند نقل البرنامج ومجلد المرفقات معًا إلى السيرفر أو أي مكان آخر."""
    require("backup")
    changes: list[tuple] = []
    skipped = 0
    with Session() as s:
        for kind in KINDS:
            spec = _spec(kind)
            A = spec["attachment"]
            for att in s.scalars(select(A).where(A.kind == "link")).all():
                if att.store == astore.STORE_RELATIVE:
                    continue
                resolved = astore.display(att)
                rel = astore.to_relative_to_app(resolved)
                if rel is not None:
                    changes.append((kind, att.id, att.file_path, astore.STORE_RELATIVE, rel, astore.resolve_relative(rel)))
                else:
                    skipped += 1
        from .database import Voyage
        for v in s.scalars(select(Voyage).where(Voyage.is_deleted.is_(False), Voyage.crew_list_link != "")).all():
            raw = (v.crew_list_link or "").strip()
            if raw.startswith(("./", "../", ".\\", "..\\")):
                continue
            rel = astore.to_relative_to_app(raw)
            if rel is not None:
                rel_s = rel if rel.startswith("../") else "./" + rel
                changes.append(("voyage", v.id, raw, "", rel_s, astore.resolve_relative(rel_s)))
    exists_after = sum(1 for c in changes if _path_exists(c[5]))
    backup = None
    if apply and changes:
        backup = quick_backup()
        with Session() as s, s.begin():
            for kind, row_id, _old, new_store, new_path, _res in changes:
                if kind == "voyage":
                    from .database import Voyage
                    v = s.get(Voyage, row_id)
                    if v is not None:
                        v.crew_list_link = new_path
                else:
                    att = s.get(_spec(kind)["attachment"], row_id)
                    if att is not None:
                        att.store = new_store
                        att.file_path = new_path
            _audit(s, "attachments_to_relative", "maintenance", None, {"المحول": len(changes), "موجود": exists_after})
    return {"applied": apply, "matched": len(changes), "exists_after": exists_after, "skipped": skipped, "backup": backup}


def relink_attachments_prefix(old_prefix: str, new_prefix: str, *, to_relative: bool = False, apply: bool = False) -> dict:
    """يستبدل بادئة المسار القديم بالجديد في جميع المرفقات (المكاتبات والإشارات وكشوف الطلعات).
    مع to_relative=True يحوّل المسار الناتج إلى مسار نسبي بجانب مجلد البرنامج (store='relative') متى أمكن."""
    require("backup")
    old_p = (old_prefix or "").strip()
    new_p = (new_prefix or "").strip()
    if not old_p:
        raise AppError("اكتب بداية المسار القديم أولًا (مثل G:\\Work\\المرفقات).")
    if not new_p:
        raise AppError("اكتب المسار الجديد أو اختر المجلد الجديد.")
    changes: list[tuple] = []
    with Session() as s:
        for kind in KINDS:
            spec = _spec(kind)
            A = spec["attachment"]
            for att in s.scalars(select(A).where(A.kind == "link")).all():
                current_full = astore.display(att)
                replaced = _match_prefix_replace(current_full, old_p, new_p)
                if replaced is None:
                    replaced = _match_prefix_replace(att.file_path, old_p, new_p)
                if replaced is None:
                    continue
                new_store, new_val = "", replaced
                if to_relative:
                    rel = astore.to_relative_to_app(replaced)
                    if rel is not None:
                        new_store, new_val = astore.STORE_RELATIVE, rel
                    elif replaced.replace("\\", "/").startswith(("./", "../")):
                        new_store, new_val = astore.STORE_RELATIVE, replaced.replace("\\", "/")
                else:
                    hit = astore.classify_link(replaced)
                    if hit is not None:
                        new_store, new_val = hit
                resolved = astore.display_for("link", new_store, new_val)
                changes.append((kind, att.id, current_full, new_store, new_val, resolved))
        from .database import Voyage
        for v in s.scalars(select(Voyage).where(Voyage.is_deleted.is_(False), Voyage.crew_list_link != "")).all():
            replaced = _match_prefix_replace(v.crew_list_link, old_p, new_p)
            if replaced is None:
                continue
            new_val = replaced
            if to_relative:
                rel = astore.to_relative_to_app(replaced)
                if rel is not None:
                    new_val = rel if rel.startswith("../") else "./" + rel
            resolved = astore.resolve_relative(new_val) if new_val.startswith(("./", "../", ".\\", "..\\")) else new_val
            changes.append(("voyage", v.id, v.crew_list_link, "", new_val, resolved))
    exists_after = sum(1 for c in changes if _path_exists(c[5]))
    backup = None
    if apply and changes:
        backup = quick_backup()
        with Session() as s, s.begin():
            for kind, row_id, _old, new_store, new_val, _res in changes:
                if kind == "voyage":
                    from .database import Voyage
                    v = s.get(Voyage, row_id)
                    if v is not None:
                        v.crew_list_link = new_val
                else:
                    att = s.get(_spec(kind)["attachment"], row_id)
                    if att is not None:
                        att.store = new_store
                        att.file_path = new_val
            _audit(s, "attachments_relink", "maintenance", None,
                   {"القديم": old_p, "الجديد": new_p, "نسبي": to_relative, "المعدل": len(changes), "موجود": exists_after})
    return {"applied": apply, "matched": len(changes), "exists_after": exists_after, "missing_after": len(changes) - exists_after,
            "backup": backup, "sample": [(c[2], c[5], _path_exists(c[5])) for c in changes[:8]]}


def export_attachments_health(health: dict | None = None) -> Path:
    """تصدير تقرير فحص صحة المرفقات إلى Excel منسّق (ملخص + المفقودة + كل المرفقات) للمراجعة السهلة."""
    require("backup")
    from . import reports
    data = health or check_attachments_health()
    items = data["items"]
    pd = reports._pd()

    def _rows(src: list[dict]) -> list[dict]:
        return [{
            "الوحدة": x["unit"],
            "الرقم": x["number"],
            "العنوان": x["title"],
            "اسم المرفق": x["file_name"],
            "نوع المسار": x["mode"],
            "الحالة": "سليم" if x["status"] == "ok" else "رابط ويب" if x["status"] == "url" else "مفقود / مكسور",
            "المسار المخزّن": x["stored"],
            "المسار المحسوب": x["resolved"],
            "ملاحظة": x.get("error", ""),
        } for x in src]

    broken = [x for x in items if x["status"] == "broken"]
    rel_cnt = sum(1 for x in items if x["mode"] == "نسبي للبرنامج")
    abs_cnt = sum(1 for x in items if x["mode"] == "مسار مطلق")
    summary = pd.DataFrame([
        {"البيان": "إجمالي المرفقات", "العدد": data["total"]},
        {"البيان": "السليمة (تفتح بنجاح)", "العدد": data["ok"]},
        {"البيان": "المفقودة / المكسورة", "العدد": data["broken"]},
        {"البيان": "روابط الإنترنت", "العدد": data["urls"]},
        {"البيان": "مسارات نسبية للبرنامج (جاهزة للنقل)", "العدد": rel_cnt},
        {"البيان": "مسارات مطلقة (تحتاج تحويل قبل النقل)", "العدد": abs_cnt},
        {"البيان": "وقت الفحص", "العدد": clock.now().strftime("%d/%m/%Y %H:%M")},
    ])
    sheets = {"ملخص الفحص": summary}
    if broken:
        sheets["المرفقات المفقودة"] = pd.DataFrame(_rows(broken))
    sheets["كل المرفقات"] = pd.DataFrame(_rows(items)) if items else pd.DataFrame(columns=["الوحدة", "الرقم", "العنوان", "اسم المرفق", "نوع المسار", "الحالة", "المسار المخزّن", "المسار المحسوب", "ملاحظة"])
    path = reports._unique_path("صيانة_المرفقات")
    reports._write(path, sheets)
    reports._audit_export("attachments_health", len(items), path)
    return path


def detect_broken_prefixes(health: dict | None = None) -> list[tuple[str, int]]:
    """يحلّل المرفقات المفقودة ويقترح بدايات المجلدات القديمة الأكثر تكرارًا (مثل G:\\Work\\المرفقات) لتسهيل النقل بدون كتابة يدوية."""
    require("backup")
    from collections import Counter
    data = health or check_attachments_health()
    counts: Counter = Counter()
    for x in data["items"]:
        if x["status"] != "broken":
            continue
        raw = (x["resolved"] or x["stored"] or "").strip()
        if not raw or links.is_url(raw):
            continue
        is_win = (len(raw) >= 2 and raw[1] == ":") or raw.startswith("\\\\")
        if is_win:
            import ntpath
            parent = ntpath.dirname(raw.replace("/", "\\"))
            if not parent:
                continue
            drive, rest = ntpath.splitdrive(parent)
            parts = [p for p in rest.split("\\") if p]
            # نضيف المجلد المباشر، وكذلك أول مستويين بعد القرص/الشير لتسهيل اختيار الجذر المشترك
            cands = {parent}
            if drive and len(parts) >= 2:
                cands.add(drive + "\\" + "\\".join(parts[:2]))
            if drive and len(parts) >= 1:
                cands.add(drive + "\\" + parts[0])
            for c in cands:
                counts[c] += 1
        else:
            parent = str(Path(raw).parent)
            if parent and parent != "/":
                counts[parent] += 1
    return sorted(counts.items(), key=lambda kv: (-kv[1], -len(kv[0])))[:15]


def _disambiguate_by_tail(raw_old: str, hits: list[Path]) -> Path | None:
    """عند وجود أكثر من ملف بنفس الاسم، يقارن آخر 3 ثم آخر مجلدين من المسار القديم لحسم الملف الصحيح بيقين 100%."""
    if len(hits) == 1:
        return hits[0]
    old_parts = [p.lower() for p in (raw_old or "").replace("\\", "/").split("/") if p and not p.endswith(":")]
    for depth in (4, 3, 2):
        if len(old_parts) < depth:
            continue
        tail = old_parts[-depth:]
        matched = []
        for h in hits:
            hp = [p.lower() for p in h.as_posix().split("/") if p]
            if len(hp) >= depth and hp[-depth:] == tail:
                matched.append(h)
        if len(matched) == 1:
            return matched[0]
    return None


def smart_relink_in_folder(search_folder: str | Path, *, to_relative: bool = True, apply: bool = False) -> dict:
    """يبحث تلقائيًا عن المرفقات المفقودة داخل مجلد تختاره (وكل مجلداته الفرعية) بالمطابقة الدقيقة لاسم الملف والامتداد،
    وعند تكرار الاسم يحسم المطابقة بمقارنة المجلدات الأب في المسار القديم. لا يربط إلا المطابقة المؤكدة 100%."""
    require("backup")
    root = Path(str(search_folder or "").strip())
    if not root.is_dir():
        raise AppError("المجلد المختار غير موجود.")
    index: dict[str, list[Path]] = {}
    scanned = 0
    for dirpath, _dirs, files in os.walk(root):
        for fn in files:
            scanned += 1
            ext = os.path.splitext(fn)[1].lower()
            if ext not in links.ALLOWED_EXTENSIONS:
                continue
            index.setdefault(fn.lower(), []).append(Path(dirpath) / fn)

    health = check_attachments_health()
    broken = [x for x in health["items"] if x["status"] == "broken"]
    matched: list[tuple] = []
    ambiguous = 0
    not_found = 0
    for x in broken:
        raw = (x["resolved"] or x["stored"] or "").strip()
        base_name = os.path.basename(raw.replace("\\", "/")) or (x["file_name"] or "").strip()
        if not base_name:
            not_found += 1
            continue
        hits = index.get(base_name.lower(), [])
        chosen = _disambiguate_by_tail(raw, hits) if hits else None
        if chosen is not None:
            found_str = str(chosen.resolve())
            new_store, new_val = "", found_str
            if x["kind"] == "voyage":
                if to_relative:
                    rel = astore.to_relative_to_app(found_str)
                    if rel is not None:
                        new_val = rel if rel.startswith("../") else "./" + rel
            else:
                if to_relative:
                    rel = astore.to_relative_to_app(found_str)
                    if rel is not None:
                        new_store, new_val = astore.STORE_RELATIVE, rel
                if not new_store:
                    hit = astore.classify_link(found_str)
                    if hit is not None:
                        new_store, new_val = hit
            matched.append((x["kind"], x["att_id"], raw, new_store, new_val, found_str))
        elif len(hits) > 1:
            ambiguous += 1
        else:
            not_found += 1

    backup = None
    if apply and matched:
        backup = quick_backup()
        with Session() as s, s.begin():
            for kind, row_id, _old, new_store, new_val, _found in matched:
                if kind == "voyage":
                    from .database import Voyage
                    v = s.get(Voyage, row_id)
                    if v is not None:
                        v.crew_list_link = new_val
                else:
                    att = s.get(_spec(kind)["attachment"], row_id)
                    if att is not None:
                        att.store = new_store
                        att.file_path = new_val
            _audit(s, "attachments_smart_relink", "maintenance", None,
                   {"المجلد": str(root), "المصلح": len(matched), "ملتبس": ambiguous, "غير موجود": not_found})
    return {
        "applied": apply, "scanned_files": scanned, "broken_total": len(broken),
        "matched": len(matched), "ambiguous": ambiguous, "not_found": not_found,
        "backup": backup, "sample": [(m[2], m[5]) for m in matched[:8]],
    }


def collect_external_attachments(dest_folder: str | Path, *, apply: bool = False) -> dict:
    """ينسخ المرفقات السليمة الموجودة خارج مجلد البرنامج/المرفقات (مثل Desktop أو Downloads) بأمان دون حذف الأصل
    إلى مجلد تجميع تختاره داخل مجلد المرفقات، ثم يحوّل روابطها في القاعدة إلى مسار نسبي بجانب البرنامج."""
    require("backup")
    dest = Path(str(dest_folder or "").strip())
    health = check_attachments_health()
    externals = [x for x in health["items"] if x.get("external") and Path(x["resolved"]).is_file()]
    if not apply:
        total_bytes = 0
        for x in externals:
            try:
                total_bytes += Path(x["resolved"]).stat().st_size
            except OSError:
                pass
        return {"applied": False, "matched": len(externals), "total_mb": round(total_bytes / (1024 * 1024), 2),
                "sample": [(x["number"], x["file_name"], x["resolved"]) for x in externals[:8]]}

    if not externals:
        return {"applied": True, "matched": 0, "copied": 0, "backup": None}
    dest.mkdir(parents=True, exist_ok=True)
    backup = quick_backup()
    copied = 0
    with Session() as s, s.begin():
        for x in externals:
            src = Path(x["resolved"])
            if not src.is_file():
                continue
            target = dest / src.name
            idx = 1
            while target.exists():
                target = dest / f"{src.stem}_{idx}{src.suffix}"
                idx += 1
            shutil.copy2(src, target)
            copied += 1
            target_str = str(target.resolve())
            rel = astore.to_relative_to_app(target_str)
            if x["kind"] == "voyage":
                from .database import Voyage
                v = s.get(Voyage, x["att_id"])
                if v is not None:
                    v.crew_list_link = (rel if rel.startswith("../") else "./" + rel) if rel else target_str
            else:
                att = s.get(_spec(x["kind"])["attachment"], x["att_id"])
                if att is not None:
                    if rel is not None:
                        att.store, att.file_path = astore.STORE_RELATIVE, rel
                    else:
                        att.store, att.file_path = "", target_str
        _audit(s, "attachments_collect_external", "maintenance", None, {"الوجهة": str(dest), "المنسوخ": copied})
    return {"applied": True, "matched": len(externals), "copied": copied, "backup": backup}


def available_years(kind: str | None = None) -> list[int]:
    """السنوات الموجودة فعليًا في المكاتبات/الإشارات (مرتبة تنازليًا) لفلتر السنة السريع."""
    require("view")
    years: set[int] = {clock.now().year}
    kinds = [kind] if kind in KINDS else list(KINDS)
    with Session() as s:
        for k in kinds:
            R = _spec(k)["record"]
            for d in s.scalars(select(R.date).where(R.is_deleted.is_(False), R.date.is_not(None))).all():
                if d is not None:
                    years.add(d.year)
    return sorted(years, reverse=True)


