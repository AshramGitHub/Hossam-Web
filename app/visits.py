"""نظام الزيارات: شركات تزور المكان (إصلاح / صيانة / استكمال بنود) وترتبط بمكاتبات وإشارات واردة وصادرة.

قواعد النظام:
- الحذف ناعم: الزيارة تختفي من العرض الطبيعي فقط، ولا يُمس أي سجل مرتبط بها (مكاتبات/إشارات/روابط).
- الحالة تُحسب ولا تُخزَّن: لا تكون الزيارة «مكتملة» إلا بوجود تقرير نجاح (مكاتبة/إشارة صادرة غير محذوفة مرتبطة
  بدور success_report). لو حُذف التقرير أو فُكّ ربطه تعود الزيارة (لو انتهت) إلى «تحتاج تقريرًا» تلقائيًا.
- لا يتكرر نفس السجل على نفس الزيارة بنفس الدور.
"""
from __future__ import annotations

import time
from datetime import date, datetime

from sqlalchemy import func, select

from . import clock, security, textutil
from .database import (KINDS, AuditLog, Branch, Company, Department, Person, Session, Visit, VisitRecord, VisitTarget,
                       VisitType)
from .security import AppError, CurrentUser, require
from .services import DIST_TARGETS as TARGETS, _audit, _ref_id, _spec, _validate_target     # المرحلة 8: أهداف الزيارة تقبل «العمل الإضافي» أيضًا

ROLE_RELATED, ROLE_REPORT = "related", "success_report"
ROLES = {ROLE_RELATED: "مكاتبة/إشارة تخص الزيارة", ROLE_REPORT: "تقرير نجاح الزيارة"}
DEFAULT_TYPES = ("إتمام بنود معلقة", "زيارة عامة")

# حالات الزيارة (تُحسب من التواريخ ووجود تقرير النجاح)
UPCOMING, TODAY, ONGOING, NEEDS_REPORT, COMPLETED = "upcoming", "today", "ongoing", "needs_report", "completed"
STATE_LABELS = {UPCOMING: "قادمة", TODAY: "موعدها اليوم", ONGOING: "جارية",
                NEEDS_REPORT: "انتهت — تحتاج تقريرًا", COMPLETED: "مكتملة"}


SYSTEM = CurrentUser(0, "النظام", "النظام", "system")           # صاحب تنبيهات الزيارات التلقائية في سجل الأحداث
NOTICES = ("visit_soon", "visit_today", "visit_needs_report")
SOON_DAYS = 3                                                    # تنبيه قبل موعد الزيارة بثلاثة أيام


def seed_defaults() -> None:
    """يزرع توصيفات الزيارة الأساسية مرة واحدة فقط (لو القائمة فارغة تمامًا)."""
    with Session() as s, s.begin():
        if s.scalar(select(func.count()).select_from(VisitType)):
            return
        for name in DEFAULT_TYPES:
            s.add(VisitType(name=name))


def visit_state(start: date, end: date, has_report: bool, today: date | None = None) -> dict:
    """حالة الزيارة: key + label + days (قادمة: الأيام المتبقية للبدء، جارية: المتبقية للانتهاء، انتهت: منذ كم يوم)."""
    today = today or clock.now().date()
    if has_report:
        key, days = COMPLETED, None
    elif today < start:
        key, days = UPCOMING, (start - today).days
    elif today == start:
        key, days = TODAY, 0
    elif today <= end:
        key, days = ONGOING, (end - today).days
    else:
        key, days = NEEDS_REPORT, (today - end).days
    return {"key": key, "label": STATE_LABELS[key], "days": days}


# ---------------------------------------------------------------- الحفظ والحذف
def _parse_date(value, label: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raise AppError(f"{label} غير صحيح.")


def _normalize_targets(targets: dict | None) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    for ttype, ids in (targets or {}).items():
        if ttype not in TARGETS:
            raise AppError("نوع الجهة غير صحيح.")
        for tid in dict.fromkeys(int(i) for i in ids or []):
            out.append((ttype, tid))
    return out


def _check_owner(s, otype, oid, wanted: list, responsible_id, existing: bool = False) -> tuple[str | None, int | None]:
    """مسؤول تقرير النجاح: واحد من جهات الزيارة (فرع/قسم/ضابط/عمل إضافي) أو المسؤول عن الزيارة. فارغ = غير محدد.
    existing=True: فحص مسؤول محفوظ سابقًا؛ لو لم يعد من جهات الزيارة (حُذف هدفه) يُرفض التعديل برسالة تطلب اختيار مسؤول جديد أو إزالته."""
    if not otype or not oid:
        return None, None
    key = (otype, int(oid))
    if key not in set(wanted) and key != ("person", responsible_id):
        if existing:
            raise AppError("مسؤول تقرير النجاح لم يعد من جهات الزيارة. اختر مسؤولًا جديدًا أو أزِله.")
        raise AppError("مسؤول تقرير النجاح يجب أن يكون من جهات الزيارة أو المسؤول عنها.")
    _validate_target(s, otype, int(oid), True, allowed=TARGETS)
    return otype, int(oid)


def save_visit(data: dict, visit_id: int | None = None, targets: dict | None = None) -> int:
    """إضافة/تعديل زيارة. targets = {"branch": [..], "department": [..], "person": [..]} أو زيارة عامة (is_general)."""
    require("visits_manage")
    subject = " ".join((data.get("subject") or "").split())
    if not subject:
        raise AppError("اكتب موضوع الزيارة أو وصفها.")
    start = _parse_date(data.get("start_date"), "تاريخ بداية الزيارة")
    end = _parse_date(data.get("end_date") or start, "تاريخ نهاية الزيارة")
    if end < start:
        raise AppError("تاريخ نهاية الزيارة قبل بدايتها.")
    general = bool(data.get("is_general"))
    wanted = [] if general else _normalize_targets(targets)
    if not general and not wanted:
        raise AppError("حدّد فرعًا أو قسمًا أو ضابطًا تخصه الزيارة، أو اجعلها زيارة عامة.")
    with Session() as s, s.begin():
        v = s.get(Visit, visit_id) if visit_id else Visit(created_by=security.current().username)
        if visit_id and (v is None or v.is_deleted):
            raise AppError("الزيارة غير موجودة.")
        if not data.get("company_id"):
            raise AppError("اختر الشركة.")
        v.company_id = _ref_id(s, Company, data.get("company_id"), "الشركة", v.company_id)
        v.visit_type_id = _ref_id(s, VisitType, data.get("visit_type_id"), "توصيف الزيارة", v.visit_type_id)
        v.responsible_person_id = _ref_id(s, Person, data.get("responsible_person_id"), "المسؤول عن الزيارة",
                                          v.responsible_person_id)
        v.subject, v.start_date, v.end_date, v.is_general = subject, start, end, general
        v.notes = (data.get("notes") or "").strip()
        if "report_owner_type" in data:                       # غياب المفتاح = بلا تغيير (الاستدعاءات القديمة)
            v.report_owner_type, v.report_owner_id = _check_owner(s, data.get("report_owner_type"), data.get("report_owner_id"),
                                                                  wanted, v.responsible_person_id)
        else:
            _check_owner(s, v.report_owner_type, v.report_owner_id, wanted, v.responsible_person_id, existing=True)
        s.add(v)
        s.flush()
        current = {(t.target_type, t.target_id): t for t in s.scalars(
            select(VisitTarget).where(VisitTarget.visit_id == v.id)).all()}
        for key, row in current.items():
            if key not in wanted:
                s.delete(row)
        for ttype, tid in wanted:
            _validate_target(s, ttype, tid, (ttype, tid) in current, allowed=TARGETS)
            if (ttype, tid) not in current:
                s.add(VisitTarget(visit_id=v.id, target_type=ttype, target_id=tid))
        _audit(s, "visit_update" if visit_id else "visit_add", "visit", v.id,
               {"الشركة": s.get(Company, v.company_id).name, "من": str(start), "إلى": str(end), "عامة": general})
        invalidate_notices()
        return v.id


def delete_visit(visit_id: int) -> None:
    """حذف ناعم: تختفي الزيارة من العرض الطبيعي ولا يتأثر أي سجل مرتبط بها (روابطها تبقى محفوظة)."""
    me = require("visits_manage")
    with Session() as s, s.begin():
        v = s.get(Visit, visit_id)
        if v is None or v.is_deleted:
            raise AppError("الزيارة غير موجودة.")
        v.is_deleted, v.deleted_at, v.deleted_by = True, clock.now(), me.username
        linked = s.scalar(select(func.count()).select_from(VisitRecord).where(VisitRecord.visit_id == visit_id)) or 0
        _audit(s, "visit_delete", "visit", v.id, {"الشركة": s.get(Company, v.company_id).name, "سجلات مرتبطة": linked})
        invalidate_notices()


# ---------------------------------------------------------------- الربط بالمكاتبات والإشارات
def link_record(visit_id: int, kind: str, record_id: int, role: str = ROLE_RELATED) -> int:
    """يربط مكاتبة/إشارة بزيارة. تقرير النجاح لا يكون إلا صادرًا. التكرار بنفس الدور مرفوض."""
    me = require("visits_manage")
    if role not in ROLES:
        raise AppError("نوع الربط غير صحيح.")
    R = _spec(kind)["record"]
    with Session() as s, s.begin():
        v = s.get(Visit, visit_id)
        if v is None or v.is_deleted:
            raise AppError("الزيارة غير موجودة.")
        rec = s.get(R, record_id)
        if rec is None or rec.is_deleted:
            raise AppError("السجل غير موجود.")
        if role == ROLE_REPORT and rec.type != "صادر":
            raise AppError("تقرير نجاح الزيارة يجب أن يكون مكاتبة أو إشارة صادرة.")
        if s.scalar(select(VisitRecord.id).where(VisitRecord.visit_id == visit_id, VisitRecord.kind == kind,
                                                 VisitRecord.record_id == record_id, VisitRecord.role == role)):
            raise AppError("هذا السجل مرتبط بالزيارة بنفس النوع بالفعل.")
        link = VisitRecord(visit_id=visit_id, kind=kind, record_id=record_id, role=role, linked_by=me.username)
        s.add(link)
        s.flush()
        _audit(s, "visit_link", "visit", visit_id, {"السجل": f"{rec.type} {rec.number}", "الدور": ROLES[role]})
        invalidate_notices()
        return link.id


def unlink_record(visit_id: int, kind: str, record_id: int, role: str = ROLE_RELATED) -> None:
    """يفك الربط فقط (لا يحذف السجل نفسه). فك ربط تقرير النجاح يُرجع الزيارة المنتهية إلى «تحتاج تقريرًا»."""
    require("visits_manage")
    with Session() as s, s.begin():
        link = s.scalars(select(VisitRecord).where(VisitRecord.visit_id == visit_id, VisitRecord.kind == kind,
                                                   VisitRecord.record_id == record_id, VisitRecord.role == role)).first()
        if link is None:
            raise AppError("هذا الربط غير موجود.")
        s.delete(link)
        _audit(s, "visit_unlink", "visit", visit_id, {"النوع": kind, "رقم السجل": record_id, "الدور": ROLES[role]})
        invalidate_notices()


# ---------------------------------------------------------------- تنبيهات الزيارات
_last_notice_run = 0.0
NOTICE_THROTTLE_SECONDS = 60          # التوليد التلقائي مرة كل دقيقة على الأكثر (يُستدعى بعد كل تحديث للعدادات)


def invalidate_notices() -> None:
    """بعد أي تغيير في زيارة أو ربطها: يُسمح للتوليد التالي بالعمل فورًا."""
    global _last_notice_run
    _last_notice_run = 0.0


def _in_chunks(s, make_query, ids) -> list:
    out: list = []
    ids = list(ids)
    for i in range(0, len(ids), 500):
        out += s.scalars(make_query(ids[i:i + 500])).all()
    return out


def _report_map(s, visit_ids) -> set[int]:
    """أرقام الزيارات التي لها تقرير نجاح فعلي (صادر غير محذوف)، لعدة زيارات بأقل عدد استعلامات."""
    links = _in_chunks(s, lambda part: select(VisitRecord).where(VisitRecord.visit_id.in_(part),
                                                                 VisitRecord.role == ROLE_REPORT), visit_ids)
    live: set[tuple] = set()
    for kind in KINDS:
        ids = {l.record_id for l in links if l.kind == kind}
        if ids:
            R = KINDS[kind]["record"]
            live |= {(kind, r) for r in _in_chunks(s, lambda part: select(R.id).where(
                R.id.in_(part), R.type == "صادر", R.is_deleted.is_(False)), ids)}
    return {l.visit_id for l in links if (l.kind, l.record_id) in live}


def _notice_for(state: dict) -> str | None:
    key, days = state["key"], state["days"]
    if key == UPCOMING and days is not None and days <= SOON_DAYS:
        return "visit_soon"
    if key in (TODAY, ONGOING):
        return "visit_today"
    if key == NEEDS_REPORT:
        return "visit_needs_report"
    return None


def generate_notices(today: date | None = None) -> int:
    """ينشئ تنبيهات الزيارات الناقصة في سجل الأحداث باسم «النظام» (مرة واحدة لكل زيارة ونوع): اقتراب الموعد
    (قبله بـ 3 أيام)، حلول الموعد، وانتهاء الزيارة بلا تقرير نجاح. تُستدعى عند التشغيل والتحديث التلقائي
    (بحد أدنى دقيقة بين تشغيلين إلا لو مُرِّر today أو تغيّرت الزيارات). تظهر في الإشعارات ما دامت الحالة تستوجبها.
    ترجع عدد ما أُنشئ."""
    global _last_notice_run
    if today is None:
        now = time.monotonic()
        if now - _last_notice_run < NOTICE_THROTTLE_SECONDS:
            return 0
        _last_notice_run = now
    today = today or clock.now().date()
    created = 0
    with Session() as s, s.begin():
        vlist = s.scalars(select(Visit).where(Visit.is_deleted.is_(False))).all()
        if not vlist:
            return 0
        reported = _report_map(s, [v.id for v in vlist])
        existing = {(r[0], r[1]) for r in s.execute(select(AuditLog.entity_id, AuditLog.action).where(
            AuditLog.entity == "visit", AuditLog.action.in_(NOTICES))).all()}
        companies = {c.id: c.name for c in s.scalars(select(Company)).all()}
        for v in vlist:
            action = _notice_for(visit_state(v.start_date, v.end_date, v.id in reported, today))
            if action and (v.id, action) not in existing:
                _audit(s, action, "visit", v.id, {"الشركة": companies.get(v.company_id, "؟"),
                                                   "من": str(v.start_date), "إلى": str(v.end_date)}, user=SYSTEM)
                created += 1
    return created


def relevant_visit_events(s, events: list) -> dict:
    """{رقم الحدث: الزيارة} للتنبيهات التي ما زالت حالة زيارتها تستوجبها (تُحمَّل الزيارات دفعة واحدة)."""
    visits_by_id = {v.id: v for v in _in_chunks(s, lambda part: select(Visit).where(
        Visit.id.in_(part), Visit.is_deleted.is_(False)), {a.entity_id for a in events})}
    reported = _report_map(s, list(visits_by_id))
    out = {}
    for a in events:
        v = visits_by_id.get(a.entity_id)
        if v is not None and _notice_for(visit_state(v.start_date, v.end_date, v.id in reported)) == a.action:
            out[a.id] = v
    return out


def notice_view(d: dict, v: Visit) -> tuple[str, str, str]:
    """(أيقونة، نوع، نص) التنبيه الحالي لزيارة، من بياناتها الجاهزة (visit_dicts)."""
    tail = ((f" — {d['scope']}" if d["scope"] else "") + (f" — المسؤول: {d['responsible']}" if d["responsible"] else "")
            + (f" — مسؤول التقرير: {d['report_owner_text']}" if d.get("report_owner") else ""))
    day = lambda x: x.strftime("%d/%m/%Y")                                              # noqa: E731
    key, days = d["state"]["key"], d["state"]["days"]
    if key == UPCOMING:
        when = "غدًا" if days == 1 else f"بعد {days} أيام"
        return "📅", "visit_soon", f"زيارة شركة {d['company']} {when} ({day(v.start_date)}){tail}"
    if key in (TODAY, ONGOING):
        return "🏢", "visit_today", f"زيارة شركة {d['company']} " + ("موعدها اليوم" if key == TODAY else "جارية الآن") + tail
    return "⚠", "visit_needs_report", (f"زيارة شركة {d['company']} انتهت ({day(v.end_date)}) "
                                      f"ولم يُسجَّل تقرير نجاحها{tail}")


def in_view_scope(rows: list[dict], honor_view_as: bool = False) -> list[dict]:
    """يقصر زيارات مركز المتابعة على نطاق العرض الموحّد للحساب (viewscope): أهداف الزيارة أو المسؤول عنها يخص الحساب. كل البيانات = بلا قصر.
    honor_view_as: «عرض حساب شخص» للمدير (مركز المتابعة فقط)."""
    from . import viewscope
    related = viewscope.related_for_current(honor_view_as)
    return rows if related is None else [v for v in rows if v["id"] in related["visit"]]


def needs_followup(v: dict) -> bool:
    """زيارة تحتاج متابعة: لم تكتمل وهي (اليوم، أو جارية، أو انتهت بلا تقرير، أو قادمة خلال 3 أيام)."""
    st = v["state"]
    return st["key"] in (TODAY, ONGOING, NEEDS_REPORT) or (st["key"] == UPCOMING and st["days"] <= SOON_DAYS)


def summary(today: date | None = None, scoped: bool = False) -> dict:
    """مؤشرات الزيارات للوحة المعلومات: قوائم الزيارات لكل مؤشر + أقرب زيارة قادمة (بنفس تصنيف تبويبات صفحة الزيارات)."""
    rows = list_visits(today=today, scoped=scoped)
    key = lambda v: v["state"]["key"]                                                  # noqa: E731
    upcoming = [v for v in rows if key(v) in (UPCOMING, TODAY)]
    upcoming.sort(key=lambda v: v["start_date"])
    return {"upcoming": upcoming, "ongoing": [v for v in rows if key(v) == ONGOING],
            "needs_report": [v for v in rows if key(v) == NEEDS_REPORT],
            "completed": [v for v in rows if key(v) == COMPLETED],
            "followup": [v for v in rows if needs_followup(v)],
            "nearest": upcoming[0] if upcoming else None}


# ---------------------------------------------------------------- القراءة
def _live_records(s, links: list) -> dict[tuple, object]:
    """السجلات المرتبطة غير المحذوفة فقط: {(kind, id): record} (استعلام واحد لكل نوع)."""
    out: dict[tuple, object] = {}
    for kind in KINDS:
        ids = {l.record_id for l in links if l.kind == kind}
        if ids:
            R = KINDS[kind]["record"]
            for rec in _in_chunks(s, lambda part: select(R).where(R.id.in_(part), R.is_deleted.is_(False)), ids):
                out[(kind, rec.id)] = rec
    return out


def visit_dicts(s, vlist: list, today: date | None = None) -> list[dict]:
    """بيانات عدة زيارات كاملة (سجلاتها، نطاقها، حالتها) بعدد ثابت من الاستعلامات مهما كان عددها."""
    if not vlist:
        return []
    ids = [v.id for v in vlist]
    links = _in_chunks(s, lambda part: select(VisitRecord).where(VisitRecord.visit_id.in_(part)).order_by(VisitRecord.id), ids)
    tgts = _in_chunks(s, lambda part: select(VisitTarget).where(VisitTarget.visit_id.in_(part)).order_by(VisitTarget.id), ids)
    live = _live_records(s, links)
    companies = {c.id: c.name for c in s.scalars(select(Company)).all()}
    types = {t.id: t.name for t in s.scalars(select(VisitType)).all()}
    persons = {p.id: p.label for p in s.scalars(select(Person)).all()}
    names = {ttype: {o.id: getattr(o, "label", o.name) for o in s.scalars(select(model)).all()} for ttype, (model, _l) in TARGETS.items()}
    links_by: dict[int, list] = {}
    for l in links:
        links_by.setdefault(l.visit_id, []).append(l)
    tgts_by: dict[int, list] = {}
    for t in tgts:
        tgts_by.setdefault(t.visit_id, []).append(t)
    out = []
    for v in vlist:
        records: dict[tuple, dict] = {}
        for l in links_by.get(v.id, []):
            rec = live.get((l.kind, l.record_id))
            if rec is None:
                continue
            item = records.setdefault((l.kind, l.record_id), {
                "kind": l.kind, "record_id": rec.id, "type": rec.type, "number": rec.number, "title": rec.title,
                "date": rec.date, "roles": []})
            item["roles"].append(l.role)
        has_report = any(ROLE_REPORT in r["roles"] and r["type"] == "صادر" for r in records.values())
        owner = None
        if v.report_owner_type in TARGETS and v.report_owner_id:
            o_name = names[v.report_owner_type].get(v.report_owner_id, "؟")
            owner = {"type": v.report_owner_type, "id": v.report_owner_id, "name": o_name,
                     "text": f"{TARGETS[v.report_owner_type][1]}: {o_name}"}
        targets = [{"type": t.target_type, "id": t.target_id, "label": TARGETS[t.target_type][1],
                    "name": names[t.target_type].get(t.target_id, "؟")} for t in tgts_by.get(v.id, [])]
        out.append({"id": v.id, "company_id": v.company_id, "company": companies.get(v.company_id, "؟"),
                    "visit_type_id": v.visit_type_id, "visit_type": types.get(v.visit_type_id, ""), "subject": v.subject,
                    "start_date": v.start_date, "end_date": v.end_date, "is_general": v.is_general,
                    "responsible_person_id": v.responsible_person_id,
                    "responsible": persons.get(v.responsible_person_id, ""),
                    "notes": v.notes, "is_deleted": v.is_deleted, "targets": targets,
                    "scope": "زيارة عامة" if v.is_general else "، ".join(f"{t['label']}: {t['name']}" for t in targets),
                    "report_owner": owner, "report_owner_text": owner["text"] if owner else "غير محدد",
                    "records": list(records.values()), "has_report": has_report,
                    "state": visit_state(v.start_date, v.end_date, has_report, today)})
    return out


def get_visit(visit_id: int) -> dict:
    require("view")
    with Session() as s:
        v = s.get(Visit, visit_id)
        if v is None:
            raise AppError("الزيارة غير موجودة.")
        return visit_dicts(s, [v])[0]


def list_visits(text: str = "", include_deleted: bool = False, today: date | None = None, scoped: bool = False) -> list[dict]:
    """الزيارات (غير المحذوفة افتراضيًا) بحالتها المحسوبة وسجلاتها. الأحدث بداية أولًا.
    scoped=True: بنطاق العرض الموحّد (ما يخص الحساب لو اختار «ما يخص حسابي فقط»)؛ الافتراضي بلا قصر لأن الاختيارات والتنبيهات الداخلية تحتاج الكل."""
    require("view")
    query = select(Visit)
    if not include_deleted:
        query = query.where(Visit.is_deleted.is_(False))
    with Session() as s:
        rows = visit_dicts(s, s.scalars(query.order_by(Visit.start_date.desc(), Visit.id.desc())).all(), today)
    if scoped:
        rows = in_view_scope(rows)
    words = textutil.normalize(text).split()
    if words:
        rows = [r for r in rows if all(w in textutil.normalize(" ".join(
            [r["company"], r["subject"], r["responsible"], r["scope"], r["visit_type"]]
            + [f"{x['number']} {x['title']}" for x in r["records"]])) for w in words)]
    return rows


def filter_visits(rows: list[dict], company_id: int | None = None, visit_type_id: int | None = None, responsible_id: int | None = None,
                  branch_id: int | None = None, scope: str = "", report: str = "",
                  date_from: date | None = None, date_to: date | None = None, department_id: int | None = None) -> list[dict]:
    """فلاتر صفحة الزيارات على نتيجة list_visits (تعمل مع البحث والحالات): الشركة، التوصيف، الشخص (المسؤول عن الزيارة أو أحد أهدافها)، الفرع والقسم (من أهداف الزيارة)،
    النطاق (general عامة / specific محددة)، التقرير (with بتقرير / without بلا تقرير)، والفترة (أي زيارة تتقاطع فترتها مع المحددة)."""
    out = []
    for v in rows:
        if company_id and v["company_id"] != company_id:
            continue
        if visit_type_id and v["visit_type_id"] != visit_type_id:
            continue
        if responsible_id and v["responsible_person_id"] != responsible_id and not any(
                t["type"] == "person" and t["id"] == responsible_id for t in v["targets"]):
            continue
        if department_id and not any(t["type"] == "department" and t["id"] == department_id for t in v["targets"]):
            continue
        if branch_id and not any(t["type"] == "branch" and t["id"] == branch_id for t in v["targets"]):
            continue
        if scope == "general" and not v["is_general"] or scope == "specific" and v["is_general"]:
            continue
        if report == "with" and not v["has_report"] or report == "without" and v["has_report"]:
            continue
        if date_from and v["end_date"] < date_from or date_to and v["start_date"] > date_to:
            continue
        out.append(v)
    return out


def visits_of_record(kind: str, record_id: int) -> list[dict]:
    """زيارات (غير محذوفة) مرتبطة بمكاتبة/إشارة، مع دور السجل فيها."""
    require("view")
    _spec(kind)
    with Session() as s:
        out = []
        for l in s.scalars(select(VisitRecord).where(VisitRecord.kind == kind, VisitRecord.record_id == record_id)
                           .order_by(VisitRecord.id)).all():
            v = s.get(Visit, l.visit_id)
            if v is None or v.is_deleted:
                continue
            company = s.get(Company, v.company_id)
            out.append({"visit_id": v.id, "company": company.name if company else "؟", "start_date": v.start_date,
                        "end_date": v.end_date, "role": l.role, "role_label": ROLES.get(l.role, l.role)})
        return out
