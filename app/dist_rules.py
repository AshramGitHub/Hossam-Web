"""قواعد التوزيع الإلكتروني (دوال نقية بلا قاعدة بيانات، سهلة الاختبار).
- من يحق له التصرف في هدف توزيعة (نطاق الحساب): الفرد لنفسه ولأعماله الإضافية الحالية، والفرع لنفسه ولأقسامه، ولا نيابة عن فرد.
- حالة الهدف تُشتق من أحداثه: لم يُطّلع عليه / فُتح المرفق / تم تأكيد الاطلاع (فتح المرفق ≠ تأكيد الاطلاع).
- شروط التأكيد: مصرَّح له، لم يؤكَّد من قبل، وهو نفسه فتح المرفق من داخل البرنامج، وللسجل مرفق."""
from __future__ import annotations

from datetime import datetime, timedelta

from . import workflow

NEW, OPENED, CONFIRMED = "new", "opened", "confirmed"
STATUS_LABELS = {NEW: "لم يُفتح المرفق ولم يُؤكَّد الاطلاع", OPENED: "تم فتح المرفق ولم يتم تأكيد الاطلاع", CONFIRMED: "تم تأكيد الاطلاع"}
TARGET_LABELS = {"branch": "فرع", "department": "قسم", "person": "فرد", "position": "عمل إضافي"}

UNAUTHORIZED, ALREADY, NOT_OPENED, NO_ATTACHMENT = "unauthorized", "already", "not_opened", "no_attachment"
MESSAGES = {
    UNAUTHORIZED: "ليس لديك صلاحية تأكيد الاطلاع على هذه التوزيعة.",
    ALREADY: "تم تأكيد الاطلاع عليها مسبقًا بواسطة {by}.",
    NOT_OPENED: "افتح المرفق من داخل البرنامج أولًا ثم أكّد الاطلاع.",
    NO_ATTACHMENT: "لا يوجد مرفق لهذا السجل ليُفتح، فلا يمكن تأكيد الاطلاع. يضيف المسؤول مرفقًا أولًا.",
}


def build_scope(person_id: int | None, branch_id: int | None, position_ids=(), department_ids=()) -> frozenset:
    """الأهداف التي يحق للحساب التصرف فيها: حساب الفرد (فرده + أعماله الإضافية الحالية)، وحساب الفرع (فرعه + أقسام فرعه).
    لا يشمل حساب الفرع الأفراد ولو تبعوا الفرع، ولا حساب الفرد عملًا إضافيًا لم يعد معيّنًا به."""
    scope: set[tuple[str, int]] = set()
    if person_id:
        scope.add(("person", person_id))
        scope.update(("position", p) for p in position_ids)
    if branch_id:
        scope.add(("branch", branch_id))
        scope.update(("department", d) for d in department_ids)
    return frozenset(scope)


def in_scope(scope, target_type: str, target_id: int) -> bool:
    return (target_type, target_id) in scope


def target_status(event_kinds) -> str:
    kinds = set(event_kinds)
    if CONFIRMED in kinds:
        return CONFIRMED
    return OPENED if "opened" in kinds else NEW


def confirm_block_reason(authorized: bool, already_confirmed: bool, opened_by_me: bool, has_attachment: bool) -> str | None:
    """رمز سبب منع التأكيد، أو None لو مسموح. الترتيب مقصود: التفويض أولًا ثم التأكيد المسبق ثم فتح المرفق."""
    if not authorized:
        return UNAUTHORIZED
    if already_confirmed:
        return ALREADY
    if not has_attachment:
        return NO_ATTACHMENT
    if not opened_by_me:
        return NOT_OPENED
    return None



# ---------------------------------------------------------------- متابعة التوزيعات (مركز المتابعة)
DEFAULT_DUE_DAYS = 0          # لا مهلة: المتابعة تبدأ فور إضافة المستلم (أُلغيت مهلة اليومين)
FOLLOW_STATUSES = {"pending": "تحتاج تأكيد اطلاع", "new": "لم يُفتح مرفقها", "opened": "فُتح مرفقها ولم يُؤكَّد",
                   "confirmed": "المؤكَّد اطلاعها", "all": "الكل"}


def parse_due_days(raw) -> int:
    """لا توجد مهلة تأكيد بعد الآن (أُلغيت مهلة اليومين): تُرجع 0 دائمًا، ويُتجاهل الإعداد القديم distribution_due_days."""
    return DEFAULT_DUE_DAYS


def evaluate_target(distributed_at: datetime | None, events, now: datetime, due_days: int) -> dict:
    """حالة هدف توزيعة إلكترونية من أحداثه. events: (حدث، اسم الشخص الفعلي، الوقت) بترتيب الوقوع.
    لا مهلة ولا تأخر: بمجرد إضافة المستلم تبدأ متابعته من وقت إضافته هو (distributed_at)، ويبقى «يحتاج تأكيد اطلاع» حتى يؤكّد.
    فتح المرفق وحده لا ينهيه. waiting_for = المدة منذ الإضافة لغير المؤكَّد. (due_days مُهمَل للتوافق.)"""
    events = list(events)
    state = target_status(e[0] for e in events)
    due, late = None, False
    waiting = (now - distributed_at) if (distributed_at and state != CONFIRMED and now >= distributed_at) else None
    opens = [e for e in events if e[0] == "opened"]
    done = next((e for e in events if e[0] == "confirmed"), None)
    return {"state": state, "state_label": STATUS_LABELS[state], "due_at": due, "late": late, "waiting_for": waiting,
            "overdue_by": None,
            "opened_at": opens[0][2] if opens else None, "opened_by": "، ".join(dict.fromkeys(e[1] for e in opens)),
            "opened_count": len(opens), "confirmed_at": done[2] if done else None, "confirmed_by": done[1] if done else ""}


def matches(status: str, row: dict) -> bool:
    """هل يطابق الصف مرشّح الحالة؟ pending: غير مؤكَّد (جديد أو فُتح)، late: غير مؤكَّد وتجاوز الاستحقاق."""
    if status == "all":
        return True
    if status == "pending":
        return row["state"] != CONFIRMED
    if status == "late":
        return row["late"]
    return row["state"] == status


def summarize(rows) -> dict:
    """مؤشرات بسيطة: الإجمالي وتوزيعه على الحالات، والمتأخر (من غير المؤكَّد)، ونسبة الإنجاز = المؤكَّد ÷ الإجمالي."""
    rows = list(rows)
    count = lambda state: sum(1 for r in rows if r["state"] == state)      # noqa: E731
    total, confirmed = len(rows), count(CONFIRMED)
    return {"total": total, "new": count(NEW), "opened": count(OPENED), "confirmed": confirmed,
            "late": sum(1 for r in rows if r["late"]), "pending": total - confirmed,
            "rate": round(100 * confirmed / total) if total else 0}


def sort_rows(rows) -> list[dict]:
    """غير المؤكَّد الأقدم إضافةً أولًا (الأطول انتظارًا)، ثم المؤكَّد الأحدث تأكيدًا."""
    rows = list(rows)            # قد يصل مُولِّدًا: يُمرَّر عليه أكثر من مرة
    far = datetime.max
    late = sorted((r for r in rows if r["late"]), key=lambda r: (-(r["overdue_by"].total_seconds() if r["overdue_by"] else 0), r["distributed_at"] or far))
    waiting = sorted((r for r in rows if not r["late"] and r["state"] != CONFIRMED), key=lambda r: r["distributed_at"] or far)
    done = sorted((r for r in rows if r["state"] == CONFIRMED), key=lambda r: r["confirmed_at"] or datetime.min, reverse=True)
    return late + waiting + done


# ---------------------------------------------------------------- صفحة «التوزيعات الإلكترونية» (المرحلة 3)
CANCELLED = "cancelled"          # الحالة الخامسة: أُزيل المستلم أو عُدّلت التوزيعة، ويبقى سجله التاريخي
CANCELLED_LABEL = "أُلغيت / عُدّلت (محفوظة في السجل)"
PAGE_STATUSES = {"active": "كل الفعّالة", "pending": "لم يُؤكَّد بعد", "new": "لم يُفتح المرفق",
                 "opened": "فُتح ولم يُؤكَّد", "confirmed": "تم التأكيد",
                 "cancelled": "ملغاة / معدّلة", "all": "الكل مع الملغاة"}
EVENT_LABELS = {"added": "أُضيف إلى التوزيعة الإلكترونية", "opened": "فتح المرفق", "confirmed": "أكّد الاطلاع",
                "removed": "أُزيل من التوزيعة (أُلغيت/عُدّلت)"}


def page_matches(status: str, row: dict) -> bool:
    """مرشّح حالة الصفحة. الملغاة لا تدخل في أي مرشّح فعّال، وتظهر في «ملغاة» و«الكل» فقط."""
    cancelled = row["state"] == CANCELLED
    if status == "all":
        return True
    if status == "cancelled":
        return cancelled
    if cancelled:
        return False
    return True if status in ("", "active") else matches(status, row)


def group_stats(rows) -> dict:
    """مؤشرات سجل واحد من مستلميه الفعّالين (الملغاة لا تُحسب في النسبة): المؤكَّدون، فتحوا ولم يؤكدوا، لم يفتحوا، المتأخرون، النسبة."""
    rows = list(rows)
    active = [r for r in rows if r["state"] != CANCELLED]
    out = summarize(active)
    out["cancelled"] = len(rows) - len(active)
    return out
