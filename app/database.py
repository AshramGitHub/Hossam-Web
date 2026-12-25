"""قاعدة البيانات والنماذج (SQLAlchemy + SQLite)."""
from __future__ import annotations

import os
import sys
import threading
import time
from datetime import date, datetime
from datetime import time as dtime
from pathlib import Path

from sqlalchemy import DDL, Index, UniqueConstraint, event, text, Boolean, Date, DateTime, Float, ForeignKey, Integer, String, Text, Time, create_engine
from . import clock, textutil
from .migrations import DIST_EVENTS_NO_UPDATE_SQL, LOG_NO_UPDATE_SQL
from .security import AppError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session as OrmSession, mapped_column, relationship, sessionmaker

# مجلد البرنامج (يعمل أيضًا بعد تحويله إلى EXE)
BASE_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent.parent
# CORRESPONDENCE_DATA_DIR: لتغيير مكان البيانات (يُستخدم في الاختبارات). الافتراضي: بجانب البرنامج.
DATA_DIR = Path(os.environ["CORRESPONDENCE_DATA_DIR"]) if os.environ.get("CORRESPONDENCE_DATA_DIR") else BASE_DIR / "data"
ATTACH_DIR = DATA_DIR / "attachments"
BACKUP_DIR = DATA_DIR / "backups"
EXPORT_DIR = DATA_DIR / "exports"
LOG_DIR = (DATA_DIR.parent / "logs") if os.environ.get("CORRESPONDENCE_DATA_DIR") else BASE_DIR / "logs"
SETTINGS_PATH = DATA_DIR / "settings.json"
# storage.json: مكان مجلدي مرفقات المكاتبات والإشارات (مسارات نسبية)، بجانب البرنامج. في الاختبارات يتبع مجلد البيانات المؤقت.
STORAGE_CONFIG_PATH = (DATA_DIR.parent / "storage.json") if os.environ.get("CORRESPONDENCE_DATA_DIR") else BASE_DIR / "storage.json"
DB_PATH = DATA_DIR / "correspondence.db"

DATA_DIR.mkdir(parents=True, exist_ok=True)


def is_network_path(path: Path) -> bool:
    """هل مجلد البيانات على مسار شبكة (\\\\server\\share أو قرص شبكة)؟ SQLite لا يُوصى به هناك لأكثر من مستخدم."""
    text = str(path)
    if text.startswith("\\\\"):
        return True
    if os.name == "nt":
        try:
            import ctypes
            drive = os.path.splitdrive(os.path.abspath(text))[0] + "\\"
            return ctypes.windll.kernel32.GetDriveTypeW(drive) == 4      # DRIVE_REMOTE
        except Exception:
            return False
    return False


STORAGE_IS_NETWORK = is_network_path(DATA_DIR) or os.environ.get("CORRESPONDENCE_FORCE_NETWORK") == "1"


class _NetworkLock:
    """قفل بين الأجهزة عبر ملف (إنشاؤه ذرّي حتى على مشاركات الشبكة): يجعل الوصول لقاعدة البيانات **بالدور** عندما يكون مجلد
    البيانات على مسار شبكة، فلا يكتب جهازان معًا أبدًا. يُعاد دخوله داخل نفس الخيط، ويُكسر القفل المتروك بعد 120 ثانية."""
    STALE_SECONDS, TIMEOUT_SECONDS = 120, 90

    def __init__(self) -> None:
        self.path = DATA_DIR / ".db.lock"
        self.local = threading.local()

    def _take(self) -> None:
        deadline = time.time() + self.TIMEOUT_SECONDS
        while True:
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                os.write(fd, f"{os.environ.get('COMPUTERNAME', '')}|{os.getpid()}".encode())
                os.close(fd)
                return
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > self.STALE_SECONDS:
                        self.path.unlink()
                        continue
                except OSError:
                    pass
                if time.time() > deadline:
                    raise TimeoutError("قاعدة البيانات مشغولة بمستخدم آخر لفترة طويلة. أعد المحاولة بعد لحظات.")
                time.sleep(0.03)

    def acquire(self) -> None:
        depth = getattr(self.local, "depth", 0)
        if depth == 0:
            self._take()
        self.local.depth = depth + 1

    def release(self) -> None:
        depth = getattr(self.local, "depth", 0) - 1
        self.local.depth = max(depth, 0)
        if depth == 0:
            try:
                self.path.unlink()
            except OSError:
                pass


_net_lock = _NetworkLock()


class db_lock:
    """with db_lock(): ... — لا يفعل شيئًا على القرص المحلي، وعلى مسار الشبكة يحجز القاعدة لهذا الجهاز أثناء الكتلة."""
    def __enter__(self):
        if STORAGE_IS_NETWORK:
            _net_lock.acquire()
        return self

    def __exit__(self, *exc):
        if STORAGE_IS_NETWORK:
            _net_lock.release()
        return False


_engine_kwargs = {"connect_args": {"timeout": 30, "check_same_thread": False}}
if STORAGE_IS_NETWORK:
    from sqlalchemy.pool import NullPool
    _engine_kwargs["poolclass"] = NullPool          # لا اتصالات مفتوحة محفوظة: كل عملية تفتح القاعدة من جديد (أأمن على الشبكة)
engine = create_engine(f"sqlite:///{DB_PATH}", **_engine_kwargs)
clock.configure(SETTINGS_PATH)


@event.listens_for(engine, "connect")
def _on_connect(dbapi_connection, _record):
    """دالة بحث عربي: تتجاهل التشكيل وتوحّد الألف والياء والتاء المربوطة والأرقام. + مفاتيح خارجية."""
    dbapi_connection.create_function("ar_norm", 1, textutil.normalize, deterministic=True)
    dbapi_connection.create_function("ar_nat", 1, textutil.nat_key, deterministic=True)
    with db_lock():
        _setup_connection(dbapi_connection)


@event.listens_for(engine, "checkout")
def _on_checkout(_dbapi_connection, _record, _proxy):
    if STORAGE_IS_NETWORK:
        _net_lock.acquire()


@event.listens_for(engine, "checkin")
def _on_checkin(_dbapi_connection, _record):
    if STORAGE_IS_NETWORK:
        _net_lock.release()


_journal_initialized = False


def _setup_connection(dbapi_connection) -> None:
    global _journal_initialized
    cur = dbapi_connection.cursor()
    cur.execute("PRAGMA busy_timeout = 30000")          # الانتظار عند انشغال القاعدة بدل خطأ «database is locked»
    cur.execute("PRAGMA cache_size = -32000")           # كاش 32 ميجابايت في الذاكرة لتسريع الاستعلامات
    cur.execute("PRAGMA temp_store = MEMORY")           # الجداول المؤقتة والفرز في الذاكرة بدل القرص/الشبكة
    if STORAGE_IS_NETWORK:                               # مسار شبكة: ضبط journal_mode مرة واحدة فقط (محفوظ في ترويسة القاعدة) لتجنب ضرب الشبكة في كل اتصال
        if not _journal_initialized:
            cur.execute("PRAGMA journal_mode = DELETE")
            _journal_initialized = True
        cur.execute("PRAGMA synchronous = FULL")
    else:                                                # قرص محلي: WAL يسمح بقراءة وكتابة متزامنة من عدة نوافذ/جلسات
        if not _journal_initialized:
            cur.execute("PRAGMA journal_mode = WAL")
            _journal_initialized = True
        cur.execute("PRAGMA synchronous = NORMAL")
        cur.execute("PRAGMA wal_autocheckpoint = 1000")
    cur.close()


def db_signature() -> tuple:
    """بصمة خفيفة جدًا لملف قاعدة البيانات (بدون فتح اتصال ولا قفل شبكة) لمعرفة هل تغيّرت البيانات من مستخدم آخر."""
    sig = []
    for p in (DB_PATH, DB_PATH.with_name(DB_PATH.name + "-wal")):
        try:
            st = p.stat()
            sig.append((st.st_mtime_ns, st.st_size))
        except OSError:
            sig.append((0, 0))
    return tuple(sig)


Session = sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class Correspondence(Base):
    __tablename__ = "correspondence"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    type: Mapped[str] = mapped_column(String(10), index=True)          # وارد / صادر
    number: Mapped[str] = mapped_column(String(50), index=True)        # رقم المكاتبة
    code: Mapped[str] = mapped_column(String(50), default="", index=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    title: Mapped[str] = mapped_column(String(300))
    subject: Mapped[str] = mapped_column(Text, default="")
    department: Mapped[str] = mapped_column(String(120), default="", index=True)
    party: Mapped[str] = mapped_column(String(200), default="", index=True)  # الجهة (من / إلى)
    status: Mapped[str] = mapped_column(String(30), default="جديدة", index=True)
    importance: Mapped[str] = mapped_column(String(30), default="عادية")
    confidentiality: Mapped[str] = mapped_column(String(30), default="عادية")
    employee: Mapped[str] = mapped_column(String(120), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    # --- المرحلة 2: ربط بالقوائم (department / party تبقى كاسم محفوظ وقت التسجيل للعرض والبحث)
    department_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    origin_entity_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)     # الجهة المرسلة (وارد)
    recipient_entity_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)  # الموجهة إليها / المرسل إليها
    receiving_entity_id: Mapped[int | None] = mapped_column(Integer, nullable=True)              # المستلمة فعليًا (وارد)
    directed_entity_id: Mapped[int | None] = mapped_column(Integer, nullable=True)               # الجهة الموجه إليها (مستقلة تمامًا عن الصادر إليها)
    is_copy: Mapped[bool] = mapped_column(Boolean, default=False)                                # نسخة للعلم وليست الأصل
    received_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)                # وقت الاستلام الفعلي
    received_time: Mapped[dtime | None] = mapped_column(Time, nullable=True)                     # وقت الاستلام المسجَّل صراحةً (NULL = غير معلوم)
    # --- المرحلة 5: الرد والمواعيد (للوارد). التأخر يُحسب ديناميكيًا ولا يُخزَّن.
    response_required: Mapped[bool] = mapped_column(Boolean, default=False, index=True)       # يتطلب ردًا؟
    response_status: Mapped[str] = mapped_column(String(12), default="pending")               # pending/in_progress/issued/closed
    response_immediate: Mapped[bool] = mapped_column(Boolean, default=False)                  # الرد مطلوب فورًا
    response_deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    response_completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    response_completed_by: Mapped[str] = mapped_column(String(60), default="")
    presentation_required: Mapped[bool] = mapped_column(Boolean, default=False)              # العرض مطلوب؟
    presentation_immediate: Mapped[bool] = mapped_column(Boolean, default=False)              # العرض مطلوب فورًا
    presentation_deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # --- المرحلة 9: «Seen by CO» (اطلاع القائد من حساب المدير)
    seen_by_co: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    seen_by: Mapped[str] = mapped_column(String(60), default="")
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now, onupdate=clock.now)

    attachments: Mapped[list["Attachment"]] = relationship(
        back_populates="correspondence", cascade="all, delete-orphan", order_by="Attachment.id"
    )


class Attachment(Base):
    __tablename__ = "attachments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    correspondence_id: Mapped[int] = mapped_column(ForeignKey("correspondence.id"), index=True)
    file_name: Mapped[str] = mapped_column(String(300))
    file_path: Mapped[str] = mapped_column(String(500))  # kind=file: مسار نسبي داخل data | kind=link: الرابط كما أُدخل، أو مسار نسبي داخل المخزن لو store غير فارغ
    kind: Mapped[str] = mapped_column(String(10), default="link")      # file (قديم منسوخ) / link (رابط خارجي)
    store: Mapped[str] = mapped_column(String(20), default="", server_default="")   # "" = file_path كما هو | correspondence/signals = نسبي داخل ذلك المجلد (storage.json)
    description: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)

    correspondence: Mapped[Correspondence] = relationship(back_populates="attachments")


class Option(Base):
    """قوائم الاختيار التي يضيفها المستخدم (الأقسام / الجهات)."""
    __tablename__ = "options"
    __table_args__ = (UniqueConstraint("kind", "value"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(20), index=True)   # department / party
    value: Mapped[str] = mapped_column(String(200))


class User(Base):
    """حسابات المستخدمين. كلمة السر تُخزَّن مشفّرة (PBKDF2 مع salt) ولا تُخزَّن كنص."""
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(60), unique=True, index=True)
    full_name: Mapped[str] = mapped_column(String(120), default="")
    password_hash: Mapped[str] = mapped_column(String(300))
    role: Mapped[str] = mapped_column(String(20))          # admin / editor / viewer
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    last_login: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    notif_read_id: Mapped[int] = mapped_column(Integer, default=0)       # آخر حدث قرأ إشعاراته حتى رقمه
    person_id: Mapped[int | None] = mapped_column(Integer, nullable=True)    # حساب فرد: الفرد المرتبط به (توزيعاته الشخصية وأعماله الإضافية)
    branch_id: Mapped[int | None] = mapped_column(Integer, nullable=True)    # حساب فرع: الفرع المرتبط به (توزيعات الفرع وأقسامه)
    view_mode: Mapped[str] = mapped_column(String(5), default="mine", server_default="mine")   # نطاق العرض المحفوظ: mine / all (رؤية فقط، لا صلاحيات)
    is_commander: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")     # حساب القائد (واحد فقط): تظهر مفضلته لكل الحسابات في «عرض جميع البيانات». لا يمنح صلاحيات.


class AuditLog(Base):
    """سجل العمليات (للإضافة فقط). لا يحتوي أي كلمات سر."""
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime, default=clock.now, index=True)
    user_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    username: Mapped[str] = mapped_column(String(60), default="")
    action: Mapped[str] = mapped_column(String(40), index=True)
    entity: Mapped[str] = mapped_column(String(40), default="")
    entity_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    details: Mapped[str] = mapped_column(Text, default="")


class Entity(Base):
    """الجهات (مرسلة / موجهة إليها / مستلمة / مرسل إليها). sort_order: الترتيب اليدوي (0 للكل = أبجدي)."""
    __tablename__ = "entities"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)   # تعطيل بدل الحذف
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)


class Branch(Base):
    """القيادة / الأفرع (الاسم الظاهر؛ الجدول والعلاقات كما هي). sort_order: الترتيب اليدوي (0 للكل = أبجدي حتى يحدّد المدير الترتيب)."""
    __tablename__ = "branches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)   # تعطيل بدل الحذف
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)


class Department(Base):
    """الأقسام. كل قسم يتبع فرعًا (اختياري للأقسام القديمة)."""
    __tablename__ = "departments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)   # تعطيل بدل الحذف
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    branch_id: Mapped[int | None] = mapped_column(Integer, nullable=True)        # الفرع التابع له القسم


class Person(Base):
    """الأشخاص."""
    __tablename__ = "persons"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)   # تعطيل بدل الحذف
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    branch_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    department_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rank: Mapped[str] = mapped_column(String(80), default="", server_default="")                 # الرتبة (اختياري)
    specialty: Mapped[str] = mapped_column(String(120), default="", server_default="")           # العمل الإضافي / الاختصاص (اختياري)
    crew_category: Mapped[str] = mapped_column(String(10), default="other", server_default="other")   # طاقم السفينة: officer/enlisted/other
    # القائمة التي يظهر فيها الشخص: main = «طاقم السفينة» (التوزيعات والاختيارات العامة)، voyage = «طاقم السفينة أثناء طلعات الإبحار»، both = القائمتان.
    pool: Mapped[str] = mapped_column(String(6), default="main", server_default="main")

    @property
    def label(self) -> str:
        """الرتبة / الاسم للعرض (المرجع: textutil.person_label)."""
        return textutil.person_label(self.rank, self.name)


class Signal(Base):
    """الإشارات (وارد / صادر): نفس بنية المكاتبات لكن في جدول وسجلات منفصلة."""
    __tablename__ = "signals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    type: Mapped[str] = mapped_column(String(10), index=True)          # وارد / صادر
    number: Mapped[str] = mapped_column(String(50), index=True)
    code: Mapped[str] = mapped_column(String(50), default="", index=True)
    date: Mapped[date] = mapped_column(Date, index=True)
    title: Mapped[str] = mapped_column(String(300))
    subject: Mapped[str] = mapped_column(Text, default="")
    department: Mapped[str] = mapped_column(String(120), default="", index=True)
    party: Mapped[str] = mapped_column(String(200), default="", index=True)
    status: Mapped[str] = mapped_column(String(30), default="جديدة", index=True)
    importance: Mapped[str] = mapped_column(String(30), default="عادية")
    confidentiality: Mapped[str] = mapped_column(String(30), default="عادية")
    employee: Mapped[str] = mapped_column(String(120), default="")
    notes: Mapped[str] = mapped_column(Text, default="")
    department_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    origin_entity_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    recipient_entity_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    receiving_entity_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    directed_entity_id: Mapped[int | None] = mapped_column(Integer, nullable=True)               # الجهة الموجه إليها (مستقلة تمامًا عن الصادر إليها)
    is_copy: Mapped[bool] = mapped_column(Boolean, default=False)
    received_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    received_time: Mapped[dtime | None] = mapped_column(Time, nullable=True)
    # --- المرحلة 5: الرد والمواعيد (للوارد). التأخر يُحسب ديناميكيًا ولا يُخزَّن.
    response_required: Mapped[bool] = mapped_column(Boolean, default=False, index=True)       # يتطلب ردًا؟
    response_status: Mapped[str] = mapped_column(String(12), default="pending")               # pending/in_progress/issued/closed
    response_immediate: Mapped[bool] = mapped_column(Boolean, default=False)                  # الرد مطلوب فورًا
    response_deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    response_completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    response_completed_by: Mapped[str] = mapped_column(String(60), default="")
    presentation_required: Mapped[bool] = mapped_column(Boolean, default=False)              # العرض مطلوب؟
    presentation_immediate: Mapped[bool] = mapped_column(Boolean, default=False)              # العرض مطلوب فورًا
    presentation_deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # --- المرحلة 9: «Seen by CO» (اطلاع القائد من حساب المدير)
    seen_by_co: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    seen_by: Mapped[str] = mapped_column(String(60), default="")
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now, onupdate=clock.now)

    attachments: Mapped[list["SignalAttachment"]] = relationship(
        back_populates="signal", cascade="all, delete-orphan", order_by="SignalAttachment.id"
    )


class SignalAttachment(Base):
    __tablename__ = "signal_attachments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    signal_id: Mapped[int] = mapped_column(ForeignKey("signals.id"), index=True)
    file_name: Mapped[str] = mapped_column(String(300))
    file_path: Mapped[str] = mapped_column(String(500))   # رابط خارجي كما أُدخل، أو مسار نسبي داخل المخزن لو store غير فارغ
    kind: Mapped[str] = mapped_column(String(10), default="link")
    store: Mapped[str] = mapped_column(String(20), default="", server_default="")
    description: Mapped[str] = mapped_column(String(500), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)

    signal: Mapped[Signal] = relationship(back_populates="attachments")


class RecordLink(Base):
    """ربط وارد بصادر (علاقة متعددة الأطراف): صادر واحد قد يرد على عدة واردات والعكس. kind = correspondence / signal."""
    __tablename__ = "record_links"
    __table_args__ = (UniqueConstraint("kind", "incoming_id", "outgoing_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(20), index=True)
    incoming_id: Mapped[int] = mapped_column(Integer, index=True)
    outgoing_id: Mapped[int] = mapped_column(Integer, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    created_by: Mapped[str] = mapped_column(String(60), default="")


class FixedDistributionTarget(Base):
    """مستلمون ثابتون في التوزيعات الإلكترونية (فرع/عمل إضافي/ضابط): يُحدَّدون مرة واحدة من إدارة القوائم، فيظهرون محددين مسبقًا عند تسجيل توزيعة
    جديدة (واجهة فقط؛ يمكن تعديل الاختيار). لا يمسّون الردود ولا العروض ولا المتابعة. target_type = branch / position / person."""
    __tablename__ = "fixed_distribution_targets"
    __table_args__ = (UniqueConstraint("target_type", "target_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    target_type: Mapped[str] = mapped_column(String(12))
    target_id: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    created_by: Mapped[str] = mapped_column(String(60), default="")


class RecordFavorite(Base):
    """علامة «مهم للغاية» (مفضلة) على مكاتبة/إشارة: علاقة مستقلة لكل حساب (لا تغيّر بيانات السجل ولا صلاحياته ولا تلغي علامة حساب آخر).
    تحتفظ باسم الحساب وتاريخ ووقت وضع العلامة. kind = correspondence / signal."""
    __tablename__ = "record_favorites"
    __table_args__ = (UniqueConstraint("kind", "record_id", "user_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(20), index=True)
    record_id: Mapped[int] = mapped_column(Integer, index=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    user_label: Mapped[str] = mapped_column(String(160), default="")        # اسم الحساب وقت وضع العلامة (يبقى ظاهرًا لو تغيّر الاسم لاحقًا)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)


class Presentation(Base):
    """مهمة (عرض أو رد) لسجل وارد على فرع أو قسم أو ضابط. purpose=present للعرض، response للرد. لكل (سجل، فرع/شخص) مهمة مستقلة بحالتها وتوقيتاتها.
    status: pending / completed. الاعتماد للمدير فقط (صلاحية complete_workflow). التأخر يُحسب ديناميكيًا في المرحلة 5."""
    __tablename__ = "presentations"
    __table_args__ = (
        UniqueConstraint("kind", "record_id", "purpose", "target_type", "target_id"),
        Index("ix_presentations_target", "kind", "target_type", "target_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(20), index=True)          # correspondence / signal
    record_id: Mapped[int] = mapped_column(Integer, index=True)
    purpose: Mapped[str] = mapped_column(String(10), default="present", index=True)   # present = عرض / response = رد
    target_type: Mapped[str] = mapped_column(String(12))               # branch / department / person (الضابط)
    target_id: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(12), default="pending", index=True)
    assigned_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    assigned_by: Mapped[str] = mapped_column(String(60), default="")
    deadline: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)   # موعد خاص بالمهمة (المرحلة 5)
    reply_id: Mapped[int | None] = mapped_column(Integer, nullable=True)      # الصادر الذي تم به الرد (لمهام الرد)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_by: Mapped[str] = mapped_column(String(60), default="")
    notes: Mapped[str] = mapped_column(Text, default="")


class RecordOpen(Base):
    """من فتح مرفقات أي سجل (شرط تعليم «Seen by CO»: لازم يكون فتح المرفقات)."""
    __tablename__ = "record_opens"
    __table_args__ = (UniqueConstraint("kind", "record_id", "username"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(20), index=True)
    record_id: Mapped[int] = mapped_column(Integer, index=True)
    username: Mapped[str] = mapped_column(String(60))
    opened_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)


class Company(Base):
    """الشركات التي تزور المكان (قائمة مستقلة عن «الجهات»، تُدار من إدارة القوائم)."""
    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)   # تعطيل بدل الحذف
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)


class VisitType(Base):
    """توصيف الزيارة (إتمام بنود معلقة، زيارة عامة، ...) قابل للإضافة مستقبلًا."""
    __tablename__ = "visit_types"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)


class Visit(Base):
    """زيارة شركة للمكان (من تاريخ إلى تاريخ). الحالة تُحسب من التواريخ ووجود تقرير النجاح ولا تُخزَّن.
    الحذف ناعم دائمًا: لا يُمس أي سجل مرتبط بها."""
    __tablename__ = "visits"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    company_id: Mapped[int] = mapped_column(Integer, index=True)
    visit_type_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    subject: Mapped[str] = mapped_column(Text, default="")
    start_date: Mapped[date] = mapped_column(Date, index=True)
    end_date: Mapped[date] = mapped_column(Date)
    is_general: Mapped[bool] = mapped_column(Boolean, default=False)       # زيارة عامة للمكان (بلا فرع/قسم محدد)
    responsible_person_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)   # المسؤول داخل المكان
    notes: Mapped[str] = mapped_column(Text, default="")
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    created_by: Mapped[str] = mapped_column(String(60), default="")
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    deleted_by: Mapped[str] = mapped_column(String(60), default="")
    report_owner_type: Mapped[str | None] = mapped_column(String(12), nullable=True)   # مسؤول تقرير النجاح: branch/department/person/position (NULL = غير محدد)
    report_owner_id: Mapped[int | None] = mapped_column(Integer, nullable=True)


class VisitTarget(Base):
    """الأفرع والأقسام والضباط الذين تخصهم الزيارة (يمكن اختيار أكثر من واحد)."""
    __tablename__ = "visit_targets"
    __table_args__ = (UniqueConstraint("visit_id", "target_type", "target_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    visit_id: Mapped[int] = mapped_column(Integer, index=True)
    target_type: Mapped[str] = mapped_column(String(12))               # branch / department / person / position (العمل الإضافي)
    target_id: Mapped[int] = mapped_column(Integer)


class VisitRecord(Base):
    """ربط زيارة بمكاتبة أو إشارة (وارد/صادر). role: related = تخص الزيارة، success_report = تقرير نجاح الزيارة (صادر).
    لا يتكرر نفس السجل على نفس الزيارة بنفس الدور."""
    __tablename__ = "visit_records"
    __table_args__ = (UniqueConstraint("visit_id", "kind", "record_id", "role"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    visit_id: Mapped[int] = mapped_column(Integer, index=True)
    kind: Mapped[str] = mapped_column(String(20), index=True)          # correspondence / signal
    record_id: Mapped[int] = mapped_column(Integer, index=True)
    role: Mapped[str] = mapped_column(String(16), default="related")
    linked_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    linked_by: Mapped[str] = mapped_column(String(60), default="")


class VoyageCategory(Base):
    """بنود طلعات الإبحار (تدريب، اختبار، مهمة، ...). تُعطَّل بدل الحذف فتبقى ظاهرة في الطلعات القديمة."""
    __tablename__ = "voyage_categories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)


class Voyage(Base):
    """طلعة إبحار (مستقلة تمامًا عن الزيارات). الحالة تُحسب ولا تُخزَّن. الحذف ناعم.
    ساعات الإبحار والأميال الفعلية: NULL = لم تُدخَل، و0 = أُدخلت صفرًا (لا تُحسب من فرق التواريخ).
    كشف الطاقم ملف خارجي: يُخزَّن مساره/رابطه فقط. تقرير النجاح = مكاتبة صادرة مُعيَّنة صراحةً (success_report_id)."""
    __tablename__ = "voyages"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(200), index=True)
    category_id: Mapped[int] = mapped_column(Integer, index=True)
    item_number: Mapped[str] = mapped_column(String(60), default="", server_default="")      # رقم البند (للطلعة مع البند الذي اختير من القائمة)
    topic: Mapped[str] = mapped_column(Text, default="")
    start_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    end_at: Mapped[datetime] = mapped_column(DateTime)
    sea_hours: Mapped[float | None] = mapped_column(Float, nullable=True)
    nautical_miles: Mapped[float | None] = mapped_column(Float, nullable=True)
    notes: Mapped[str] = mapped_column(Text, default="")
    crew_list_link: Mapped[str] = mapped_column(String(1000), default="")     # فارغ = لا يوجد كشف طاقم
    success_report_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)   # correspondence.id (صادر)
    is_deleted: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    created_by: Mapped[str] = mapped_column(String(60), default="")
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    deleted_by: Mapped[str] = mapped_column(String(60), default="")


class VoyageRecord(Base):
    """ربط طلعة بمكاتبة أو إشارة (كثير ← كثير)، منفصل تمامًا عن visit_records. لا يتكرر نفس السجل على نفس الطلعة."""
    __tablename__ = "voyage_records"
    __table_args__ = (UniqueConstraint("voyage_id", "kind", "record_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    voyage_id: Mapped[int] = mapped_column(Integer, index=True)
    kind: Mapped[str] = mapped_column(String(20), index=True)          # correspondence / signal
    record_id: Mapped[int] = mapped_column(Integer, index=True)
    linked_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    linked_by: Mapped[str] = mapped_column(String(60), default="")


class VoyageMember(Base):
    """أفراد الطاقم المشاركون في طلعة (كثير ← كثير مع الأشخاص). حذف الفرد من الكشف = حذف هذا الصف فقط؛ الشخص نفسه لا يُحذف.
    لا يتكرر الفرد في الطلعة نفسها. بيانات الفرد (الاسم/الرتبة/الفرع) تُقرأ من جدول الأشخاص دون نسخ."""
    __tablename__ = "voyage_members"
    __table_args__ = (UniqueConstraint("voyage_id", "person_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    voyage_id: Mapped[int] = mapped_column(Integer, index=True)
    person_id: Mapped[int] = mapped_column(Integer, index=True)
    added_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    added_by: Mapped[str] = mapped_column(String(60), default="")


class RecordEntity(Base):
    """الجهات المتعددة لمكاتبة/إشارة: role = directed (الجهات الوارد إليها، للوارد) أو recipient (الجهات الصادر إليها، للصادر).
    الأعمدة القديمة directed_entity_id / recipient_entity_id تحتفظ بأول جهة للتوافق، وهذا الجدول هو المرجع."""
    __tablename__ = "record_entities"
    __table_args__ = (UniqueConstraint("kind", "record_id", "role", "entity_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(20), index=True)           # correspondence / signal
    record_id: Mapped[int] = mapped_column(Integer, index=True)
    role: Mapped[str] = mapped_column(String(12))
    entity_id: Mapped[int] = mapped_column(Integer, index=True)


class NotificationRead(Base):
    """إشعارات علّمها مستخدم بعينه كمقروءة فرديًا (بجانب علامة «تعليم الكل» في users.notif_read_id)."""
    __tablename__ = "notification_reads"
    __table_args__ = (UniqueConstraint("user_id", "audit_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(Integer, index=True)
    audit_id: Mapped[int] = mapped_column(Integer, index=True)       # رقم الحدث في سجل العمليات (هو رقم الإشعار)
    read_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)


class AppSession(Base):
    """الجلسات المفتوحة الآن (لمعرفة من يستخدم البرنامج ومنع الاستعادة أثناء وجود مستخدمين آخرين)."""
    __tablename__ = "app_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    token: Mapped[str] = mapped_column(String(40), unique=True, index=True)
    username: Mapped[str] = mapped_column(String(60), default="")
    host: Mapped[str] = mapped_column(String(120), default="")
    pid: Mapped[int] = mapped_column(Integer, default=0)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    last_seen: Mapped[datetime] = mapped_column(DateTime, default=clock.now)


class RecordTarget(Base):
    """الأفرع والأقسام والضباط المختصون بسجل (يمكن اختيار أكثر من واحد من كل نوع)."""
    __tablename__ = "record_targets"
    __table_args__ = (UniqueConstraint("kind", "record_id", "target_type", "target_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(20), index=True)
    record_id: Mapped[int] = mapped_column(Integer, index=True)
    target_type: Mapped[str] = mapped_column(String(12))               # branch / department / person / position (عمل إضافي)
    target_id: Mapped[int] = mapped_column(Integer)
    # توزيع إلكتروني بدل النسخة الورقية: المستلم يفتح المرفق من البرنامج ثم يؤكد الاطلاع (التتبع في المرحلة التالية).
    # الصفوف القديمة electronic=0 أي ورقية وتبقى كما هي.
    electronic: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")
    electronic_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)     # وقت جعل هذا الهدف إلكترونيًا (تاريخ التوزيع)
    electronic_by: Mapped[str] = mapped_column(String(60), default="", server_default="")
    dist_token: Mapped[str] = mapped_column(String(32), default="", server_default="")   # معرّف هذه التوزيعة الإلكترونية (ترتبط به أحداثها)


class DistributionEvent(Base):
    """سجل أحداث التوزيع الإلكتروني (للإضافة فقط): من فتح المرفق ومتى، ومن أكد الاطلاع ومتى (الشخص الفعلي وليس اسم العمل الإضافي).
    لا يُعدَّل ولا يُحذف بالاستخدام العادي: حارس الجلسة (أسفل الملف) وتريغر قاعدة البيانات يمنعان التعديل.
    فتح واحد لكل (توزيعة، حساب) وتأكيد واحد لكل توزيعة (فهرسان فريدان جزئيان)."""
    __tablename__ = "distribution_events"
    __table_args__ = (
        Index("ux_dist_open_once", "token", "user_id", unique=True, sqlite_where=text("event = 'opened'")),
        Index("ux_dist_confirm_once", "token", unique=True, sqlite_where=text("event = 'confirmed'")),
        Index("ix_distribution_events_record", "kind", "record_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    token: Mapped[str] = mapped_column(String(32), index=True)           # = record_targets.dist_token وقت الحدث
    kind: Mapped[str] = mapped_column(String(20))
    record_id: Mapped[int] = mapped_column(Integer)
    target_type: Mapped[str] = mapped_column(String(12))                 # branch / department / person / position
    target_id: Mapped[int] = mapped_column(Integer)
    event: Mapped[str] = mapped_column(String(12))                       # opened / confirmed
    user_id: Mapped[int] = mapped_column(Integer)
    username: Mapped[str] = mapped_column(String(60))
    actor_name: Mapped[str] = mapped_column(String(120), default="")     # اسم الشخص الفعلي (لحساب فرد: اسم الفرد؛ وإلا الاسم الكامل)
    person_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    branch_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    attachment_name: Mapped[str] = mapped_column(String(300), default="")
    at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)


class RecordTargetLog(Base):
    """سجل تعديلات توزيعة السجل (للإضافة فقط): إضافة مستلم أو حذفه، بتاريخ ومن قام به ورمز التوزيعة (لربط أحداثها).
    يبقى تاريخ دخول كل مستلم (بداية مهلته) وتاريخ إزالته حتى بعد حذفه من التوزيعة الحالية؛ وأحداث فتحه/تأكيده في distribution_events لا تُحذف."""
    __tablename__ = "record_target_log"
    __table_args__ = (Index("ix_record_target_log_record", "kind", "record_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(20))
    record_id: Mapped[int] = mapped_column(Integer)
    target_type: Mapped[str] = mapped_column(String(12))
    target_id: Mapped[int] = mapped_column(Integer)
    token: Mapped[str] = mapped_column(String(32), default="", index=True)
    action: Mapped[str] = mapped_column(String(10))                      # added / removed
    electronic: Mapped[bool] = mapped_column(Boolean, default=False)
    at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    by_user: Mapped[str] = mapped_column(String(60), default="")


event.listen(DistributionEvent.__table__, "after_create", DDL(DIST_EVENTS_NO_UPDATE_SQL).execute_if(dialect="sqlite"))
event.listen(RecordTargetLog.__table__, "after_create", DDL(LOG_NO_UPDATE_SQL).execute_if(dialect="sqlite"))


@event.listens_for(OrmSession, "before_flush")
def _guard_distribution_events(session, _ctx, _instances) -> None:
    """حماية خلف الخدمات: أي تعديل أو حذف لحدث توزيعة عبر الجلسة مرفوض (السجل للإضافة فقط)."""
    for obj in session.deleted:
        if isinstance(obj, (DistributionEvent, RecordTargetLog)):
            raise AppError("سجل التوزيعات الإلكترونية للإضافة فقط ولا يُحذف.")
    for obj in session.dirty:
        if isinstance(obj, (DistributionEvent, RecordTargetLog)) and session.is_modified(obj):
            raise AppError("سجل التوزيعات الإلكترونية للإضافة فقط ولا يُعدَّل.")


class Position(Base):
    """الأعمال الإضافية (يُوجَّه إليها التوزيع الإلكتروني مثل الفرع والقسم والفرد). تُعطَّل بدل الحذف فتبقى ظاهرة في التوزيعات القديمة."""
    __tablename__ = "positions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(200), unique=True, index=True)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, server_default="0")      # الترتيب اليدوي (0 للكل = أبجدي)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=clock.now)


class PositionPerson(Base):
    """الأفراد المصرّح لهم بالتعامل مع توزيعات عمل إضافي، مع التاريخ: تغيير الأشخاص يُغلق التعيين (valid_to) ولا يحذفه،
    فيُعرف من كان مصرَّحًا له في أي وقت. التعيين المفتوح (valid_to فارغ) واحد فقط لكل (عمل إضافي، فرد)."""
    __tablename__ = "position_persons"
    __table_args__ = (Index("ux_position_person_open", "position_id", "person_id", unique=True, sqlite_where=text("valid_to IS NULL")),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    position_id: Mapped[int] = mapped_column(Integer, index=True)
    person_id: Mapped[int] = mapped_column(Integer, index=True)
    valid_from: Mapped[datetime] = mapped_column(DateTime, default=clock.now)
    valid_to: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    assigned_by: Mapped[str] = mapped_column(String(60), default="")
    ended_by: Mapped[str] = mapped_column(String(60), default="")


# نوع السجل -> (جدول السجل، جدول مرفقاته، اسم عمود الربط، الاسم المفرد والجمع للعرض)
KINDS = {
    "correspondence": {"record": Correspondence, "attachment": Attachment, "fk": "correspondence_id",
                       "one": "مكاتبة", "many": "المكاتبات"},
    "signal": {"record": Signal, "attachment": SignalAttachment, "fk": "signal_id",
               "one": "إشارة", "many": "الإشارات"},
}
