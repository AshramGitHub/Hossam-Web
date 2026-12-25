"""قواعد المواعيد والتأخر (دوال نقية بلا قاعدة بيانات، سهلة الاختبار).
- الحساب بالأيام التقويمية (تشمل الجمعة والسبت والإجازات).
- «فورًا» = متأخر من لحظة الاستلام المسجّلة (وقت الاستلام، وإن لم يُسجَّل فوقت تسجيل السجل).
- الموعد المحدد = متأخر بعد انتهائه فقط. الموعد المُدخل كتاريخ يُعتبر نهاية ذلك اليوم (23:59:59).
- لو الإجراء مطلوب بلا موعد: يبقى معلّقًا ويُعلَّم «بلا موعد» ولا يُخترع له موعد."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

DUE_SOON_DAYS = 2

NOT_REQUIRED, COMPLETED, MISSING, OVERDUE, DUE_SOON, PENDING = (
    "not_required", "completed", "missing_deadline", "overdue", "due_soon", "pending")

# الرمز النصي مع الاسم حتى لا نعتمد على اللون وحده
STATE_LABELS = {NOT_REQUIRED: "— غير مطلوب", COMPLETED: "✔ مكتمل", MISSING: "❓ بلا موعد محدد",
                OVERDUE: "⛔ متأخر", DUE_SOON: "⚠ يقترب موعده", PENDING: "⏳ بانتظار"}
STATE_COLORS = {NOT_REQUIRED: "#78909c", COMPLETED: "#2e7d32", MISSING: "#6a1b9a",
                OVERDUE: "#c62828", DUE_SOON: "#ef6c00", PENDING: "#1565c0"}

RESPONSE_STATUS = {"pending": "لم يُرد بعد", "in_progress": "جاري إعداد الرد", "issued": "تم إصدار الرد",
                   "closed": "مغلق إداريًا"}
RESPONSE_DONE = ("issued", "closed")


@dataclass(frozen=True)
class Eval:
    state: str
    deadline: datetime | None = None
    overdue_by: timedelta | None = None     # للمتأخر فقط
    source: str = ""                         # task / immediate / record

    @property
    def label(self) -> str:
        return STATE_LABELS[self.state]

    @property
    def active(self) -> bool:
        """إجراء مطلوب وغير مكتمل (معلّق بأي شكل)."""
        return self.state in (MISSING, OVERDUE, DUE_SOON, PENDING)


def end_of_day(d: date | datetime | None) -> datetime | None:
    if d is None:
        return None
    if isinstance(d, datetime):
        return d
    return datetime.combine(d, time(23, 59, 59))


def immediate_start(received_at: datetime | None, created_at: datetime | None) -> datetime | None:
    return received_at or created_at


def evaluate(required: bool, completed: bool, deadline: datetime | None, now: datetime,
             source: str = "") -> Eval:
    if not required:
        return Eval(NOT_REQUIRED)
    if completed:
        return Eval(COMPLETED, deadline, source=source)
    if deadline is None:
        return Eval(PENDING, source=source)      # بلا موعد: معلّق فقط (لا نخترع موعدًا ولا نعدّه تأخرًا)
    if now > deadline:
        return Eval(OVERDUE, deadline, now - deadline, source)
    if deadline - now <= timedelta(days=DUE_SOON_DAYS):
        return Eval(DUE_SOON, deadline, source=source)
    return Eval(PENDING, deadline, source=source)


def response_eval(required: bool, status: str, immediate: bool, deadline: datetime | None,
                  received_at: datetime | None, created_at: datetime | None, now: datetime) -> Eval:
    if not required:
        return Eval(NOT_REQUIRED)
    done = status in RESPONSE_DONE
    if immediate:
        return evaluate(True, done, immediate_start(received_at, created_at), now, "immediate")
    return evaluate(True, done, deadline, now, "record")


def task_eval(task_status: str, task_deadline: datetime | None, rec_immediate: bool, rec_deadline: datetime | None,
              received_at: datetime | None, created_at: datetime | None, now: datetime) -> Eval:
    """موعد مهمة العرض: موعد المهمة الخاص يتغلّب على العام؛ ثم «فورًا»؛ ثم موعد السجل."""
    done = task_status == "completed"
    if task_deadline is not None:
        return evaluate(True, done, task_deadline, now, "task")
    if rec_immediate:
        return evaluate(True, done, immediate_start(received_at, created_at), now, "immediate")
    return evaluate(True, done, rec_deadline, now, "record")


def fmt_duration(delta: timedelta | None) -> str:
    """مدة بالأيام التقويمية والساعات، مثل: 3 يوم و5 ساعة."""
    if delta is None:
        return ""
    total_hours = int(max(delta.total_seconds(), 0) // 3600)
    days, hours = divmod(total_hours, 24)
    if days and hours:
        return f"{days} يوم و{hours} ساعة"
    if days:
        return f"{days} يوم"
    return f"{hours} ساعة"
