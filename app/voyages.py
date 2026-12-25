"""طلعات الإبحار: وحدة مستقلة عن الزيارات (بنود، طلعات، حالة تُحسب تلقائيًا).

قواعد الوحدة:
- الحالة تُحسب ولا تُخزَّن ولا تُختار يدويًا: قادمة / جارية / تحتاج استكمال / مكتملة.
- مكتملة فقط بعد انتهاء الطلعة واكتمال 4 متطلبات: تقرير النجاح (مكاتبة صادرة مُعيَّنة صراحةً وغير محذوفة)،
  رابط كشف الطاقم، ساعات الإبحار الفعلية، الأميال البحرية الفعلية.
- NULL = لم تُدخَل، و0 = أُدخلت صفرًا (تُحسب مُدخَلة). لا تُحسب الساعات من فرق التاريخين أبدًا.
- الحذف ناعم وللمدير فقط (يُفحص هنا في طبقة الخدمات)، ولا يمس أي مكاتبة أو إشارة أو ملف خارجي.
"""
from __future__ import annotations

import calendar
import os
import subprocess
import time
import webbrowser
from datetime import date, datetime, timedelta
from pathlib import Path

from sqlalchemy import event, func, inspect, select
from sqlalchemy.orm import Session as OrmSession

from . import clock, links, security, textutil
from .crew_stats import PERSON_SORTS, aggregate_persons
from .database import KINDS, AuditLog, Branch, Correspondence, Person, Session, Voyage, VoyageCategory, VoyageMember, VoyageRecord
from .security import AppError, CurrentUser, require
from .services import _audit, _ref_id, _spec

UPCOMING, ONGOING, NEEDS_COMPLETION, COMPLETED = "upcoming", "ongoing", "needs_completion", "completed"
STATE_LABELS = {UPCOMING: "قادمة", ONGOING: "جارية", NEEDS_COMPLETION: "تحتاج استكمال", COMPLETED: "مكتملة"}
REQUIREMENTS = (("success_report", "تقرير النجاح"), ("crew_list", "كشف الطاقم"),
                ("sea_hours", "ساعات الإبحار"), ("nautical_miles", "الأميال البحرية"))


def completion(reqs: dict) -> dict:
    """عدد المتطلبات المكتملة من 4 ونسبتها."""
    done = sum(1 for key, _l in REQUIREMENTS if reqs.get(key))
    total = len(REQUIREMENTS)
    return {"done": done, "total": total, "percent": round(done * 100 / total)}


def voyage_state(start: datetime, end: datetime, reqs: dict, now: datetime | None = None) -> dict:
    """قادمة قبل البداية، جارية بين البداية والنهاية، وبعد النهاية: مكتملة لو اكتملت المتطلبات الأربعة وإلا تحتاج استكمال."""
    now = now or clock.now()
    if now < start:
        key = UPCOMING
    elif now <= end:
        key = ONGOING
    else:
        key = COMPLETED if completion(reqs)["done"] == len(REQUIREMENTS) else NEEDS_COMPLETION
    return {"key": key, "label": STATE_LABELS[key]}


# ---------------------------------------------------------------- الحفظ والحذف
def _number(value, label: str) -> float | None:
    """فارغ = لم تُدخَل (NULL)، وإلا رقم غير سالب (الصفر مقبول ويُعدّ مُدخَلًا)."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        number = float(str(value).strip().replace(",", ".").replace("،", "."))
    except ValueError:
        raise AppError(f"{label}: أدخل رقمًا صحيحًا.")
    if number < 0 or number != number or number in (float("inf"),):
        raise AppError(f"{label}: لا يمكن أن تكون القيمة سالبة.")
    return number


def _dt(value, label: str) -> datetime:
    if isinstance(value, datetime):
        return value.replace(second=0, microsecond=0)
    raise AppError(f"{label} غير صحيح.")


def save_voyage(data: dict, voyage_id: int | None = None) -> int:
    """إضافة/تعديل طلعة. الحقول غير الموجودة في data (كشف الطاقم، تقرير النجاح) لا تُمس عند التعديل."""
    require("voyages_manage")
    name = " ".join((data.get("name") or "").split())
    if not name:
        raise AppError("اكتب اسم الطلعة.")
    topic = " ".join((data.get("topic") or "").split())
    if not topic:
        raise AppError("اكتب موضوع الطلعة.")
    item_number = " ".join(str(data.get("item_number") or "").split())
    if len(item_number) > 60:
        raise AppError("رقم البند طويل (الحد 60 حرفًا).")
    if not data.get("category_id"):
        raise AppError("اختر بند الطلعة.")
    start, end = _dt(data.get("start_at"), "تاريخ ووقت البداية"), _dt(data.get("end_at"), "تاريخ ووقت النهاية")
    if end <= start:
        raise AppError("تاريخ ووقت النهاية يجب أن يكون بعد تاريخ ووقت البداية.")
    hours, miles = _number(data.get("sea_hours"), "ساعات الإبحار"), _number(data.get("nautical_miles"), "الأميال البحرية")
    member_ids = data.get("member_ids")          # None = لا تُمس المشاركون؛ قائمة (حتى الفارغة) = تُضبط كاملة بعد الحفظ
    with Session() as s, s.begin():
        v = s.get(Voyage, voyage_id) if voyage_id else Voyage(created_by=security.current().username)
        if voyage_id and (v is None or v.is_deleted):
            raise AppError("الطلعة غير موجودة.")
        category_id = _ref_id(s, VoyageCategory, data.get("category_id"), "البند", v.category_id)
        before = {"اسم الطلعة": v.name, "البند": v.category_id, "رقم البند": v.item_number, "الموضوع": v.topic, "البداية": v.start_at, "النهاية": v.end_at,
                  "ساعات الإبحار": v.sea_hours, "الأميال البحرية": v.nautical_miles, "ملاحظات": v.notes} if voyage_id else {}
        v.name, v.category_id, v.topic, v.start_at, v.end_at = name, category_id, topic, start, end
        if "item_number" in data:                               # غياب المفتاح = بلا تغيير (الاستدعاءات القديمة)
            v.item_number = item_number
        v.sea_hours, v.nautical_miles, v.notes = hours, miles, (data.get("notes") or "").strip()
        s.add(v)
        s.flush()
        after = {"اسم الطلعة": v.name, "البند": v.category_id, "رقم البند": v.item_number, "الموضوع": v.topic, "البداية": v.start_at, "النهاية": v.end_at,
                 "ساعات الإبحار": v.sea_hours, "الأميال البحرية": v.nautical_miles, "ملاحظات": v.notes}
        if not voyage_id:
            _audit(s, "voyage_add", "voyage", v.id, {"الاسم": name, "من": str(start), "إلى": str(end)})
            invalidate_notices()
        else:
            changed = {k: f"{_show(before[k])} ← {_show(after[k])}" for k in after if before[k] != after[k]}
            if changed:
                _audit(s, "voyage_update", "voyage", v.id, changed)
                invalidate_notices()
        new_id = v.id
    if member_ids is not None:
        set_members(new_id, member_ids)
    return new_id


def set_sea_data(voyage_id: int, hours, miles) -> None:
    """يسجّل/يعدّل ساعات الإبحار والأميال الفعلية فقط (بعد انتهاء الطلعة عادةً) دون المساس ببقية بيانات الطلعة.
    الفراغ = لم تُدخَل (NULL)، والصفر مُدخَل. الحالة تُعاد حسابها تلقائيًا."""
    require("voyages_manage")
    h, m = _number(hours, "ساعات الإبحار"), _number(miles, "الأميال البحرية")
    with Session() as s, s.begin():
        v = _live_voyage(s, voyage_id)
        changed = {}
        if v.sea_hours != h:
            changed["ساعات الإبحار"] = f"{_show(v.sea_hours)} ← {_show(h)}"
        if v.nautical_miles != m:
            changed["الأميال البحرية"] = f"{_show(v.nautical_miles)} ← {_show(m)}"
        v.sea_hours, v.nautical_miles = h, m
        if changed:
            _audit(s, "voyage_update", "voyage", voyage_id, changed)
            invalidate_notices()


def _show(value) -> str:
    return "—" if value is None or value == "" else str(value)


def delete_voyage(voyage_id: int) -> None:
    """حذف ناعم للمدير فقط. لا يمس أي مكاتبة أو إشارة أو تقرير نجاح أو ملف كشف طاقم."""
    me = require("voyages_manage")
    with Session() as s, s.begin():
        v = s.get(Voyage, voyage_id)
        if v is None or v.is_deleted:
            raise AppError("الطلعة غير موجودة.")
        v.is_deleted, v.deleted_at, v.deleted_by = True, clock.now(), me.username
        _audit(s, "voyage_delete", "voyage", v.id, {"الاسم": v.name})
        invalidate_notices()


# ---------------------------------------------------------------- القراءة (تحميل دفعي)
def _in_chunks_ids(s, make_query, ids) -> list:
    ids, out = list(ids), []
    for i in range(0, len(ids), 500):
        out += s.scalars(make_query(ids[i:i + 500])).all()
    return out


def _live_reports(s, ids: set[int]) -> set[int]:
    """تقارير النجاح السارية: مكاتبات صادرة غير محذوفة (استعلام واحد لكل دفعة)."""
    if not ids:
        return set()
    return set(_in_chunks_ids(s, lambda part: select(Correspondence.id).where(
        Correspondence.id.in_(part), Correspondence.type == "صادر", Correspondence.is_deleted.is_(False)), ids))


def voyage_dicts(s, vlist: list, now: datetime | None = None) -> list[dict]:
    """بيانات عدة طلعات كاملة (البند، المتطلبات، الاستكمال، الحالة) بعدد ثابت من الاستعلامات مهما كان عددها."""
    if not vlist:
        return []
    categories = {c.id: c for c in s.scalars(select(VoyageCategory)).all()}
    reports = _live_reports(s, {v.success_report_id for v in vlist if v.success_report_id})
    out = []
    for v in vlist:
        reqs = {"success_report": bool(v.success_report_id and v.success_report_id in reports),
                "crew_list": bool((v.crew_list_link or "").strip()),
                "sea_hours": v.sea_hours is not None, "nautical_miles": v.nautical_miles is not None}
        cat = categories.get(v.category_id)
        out.append({"id": v.id, "name": v.name, "category_id": v.category_id, "category": cat.name if cat else "؟", "item_number": v.item_number or "",
                    "category_active": bool(cat and cat.is_active), "topic": v.topic, "start_at": v.start_at, "end_at": v.end_at,
                    "sea_hours": v.sea_hours, "nautical_miles": v.nautical_miles, "notes": v.notes,
                    "crew_list_link": v.crew_list_link or "", "success_report_id": v.success_report_id,
                    "requirements": reqs, "completion": completion(reqs), "state": voyage_state(v.start_at, v.end_at, reqs, now),
                    "warnings": data_warnings(v.start_at, v.end_at, v.sea_hours, v.nautical_miles),
                    "is_deleted": v.is_deleted})
    return out


def get_voyage(voyage_id: int, now: datetime | None = None) -> dict:
    require("view")
    with Session() as s:
        v = s.get(Voyage, voyage_id)
        if v is None or v.is_deleted:
            raise AppError("الطلعة غير موجودة.")
        row = voyage_dicts(s, [v], now)[0]
        links = list(s.scalars(select(VoyageMember).where(VoyageMember.voyage_id == voyage_id).order_by(VoyageMember.id)).all())
        row["crew"] = crew_counts(_member_dicts(s, links).get(voyage_id, []))        # إحصائية الطاقم (ضباط/أفراد/درجات أخرى/إجمالي)
        return row


def _attach_links(s, rows: list[dict]) -> None:
    """يضيف لكل طلعة مكاتباتها وإشاراتها المرتبطة (غير المحذوفة) وتقرير النجاح، بعدد ثابت من الاستعلامات."""
    if not rows:
        return
    members = _member_dicts(s, _in_chunks_ids(
        s, lambda part: select(VoyageMember).where(VoyageMember.voyage_id.in_(part)).order_by(VoyageMember.id), [r["id"] for r in rows]))
    for r in rows:
        r["members"] = members.get(r["id"], [])
        r["crew"] = crew_counts(r["members"])
    links = _in_chunks_ids(s, lambda part: select(VoyageRecord).where(VoyageRecord.voyage_id.in_(part)).order_by(VoyageRecord.id),
                           [r["id"] for r in rows])
    live: dict[tuple, object] = {}
    for kind in KINDS:
        ids = {l.record_id for l in links if l.kind == kind}
        if ids:
            R = KINDS[kind]["record"]
            for rec in _in_chunks_ids(s, lambda part: select(R).where(R.id.in_(part), R.is_deleted.is_(False)), ids):
                live[(kind, rec.id)] = rec
    report_ids = {r["success_report_id"] for r in rows if r["success_report_id"]}
    reports = {c.id: c for c in _in_chunks_ids(s, lambda part: select(Correspondence).where(Correspondence.id.in_(part)), report_ids)}
    by_voyage: dict[int, list] = {}
    for l in links:
        by_voyage.setdefault(l.voyage_id, []).append(l)
    for r in rows:
        for kind in KINDS:
            r[kind] = [{"kind": kind, "record_id": rec.id, "type": rec.type, "number": rec.number, "title": rec.title, "date": rec.date}
                       for rec in (live.get((l.kind, l.record_id)) for l in by_voyage.get(r["id"], []) if l.kind == kind) if rec is not None]
        rid = r["success_report_id"]
        rec = reports.get(rid) if rid else None
        ok = rec is not None and not rec.is_deleted and rec.type == "صادر"
        r["report"] = None if not rid else {
            "record_id": rid, "valid": ok, "number": rec.number if rec else "", "title": rec.title if rec else "",
            "date": rec.date if rec else None, "problem": "" if ok else ("محذوفة" if rec is None or rec.is_deleted else "ليست صادرة")}


def in_view_scope(rows: list[dict], honor_view_as: bool = False) -> list[dict]:
    """يقصر طلعات مركز المتابعة على نطاق العرض الموحّد للحساب: الطلعات التي يشارك فيها الفرد المرتبط بالحساب. كل البيانات = بلا قصر.
    honor_view_as: «عرض حساب شخص» للمدير (مركز المتابعة فقط)."""
    from . import viewscope
    related = viewscope.related_for_current(honor_view_as)
    return rows if related is None else [v for v in rows if v["id"] in related["voyage"]]


def needs_followup(d: dict, now: datetime | None = None) -> bool:
    """طلعة تستحق المتابعة: قريبة البدء (خلال 3 أيام) أو انتهت وتحتاج استكمال (بنفس قاعدة التنبيهات)."""
    return _notice_for(d, now or clock.now()) is not None


def list_voyages(text: str = "", category_id: int | None = None, state: str | None = None,
                 date_from: date | None = None, date_to: date | None = None, now: datetime | None = None,
                 with_links: bool = False, scoped: bool = False) -> list[dict]:
    """الطلعات غير المحذوفة بحالتها المحسوبة (تُحسب عند كل استدعاء فتتحدث تلقائيًا). الأحدث بداية أولًا.
    الفلتر الزمني على تاريخ بداية الطلعة. scoped=True: بنطاق العرض الموحّد (الطلعات التي يشارك فيها شخص الحساب لو اختار «ما يخص حسابي فقط»)."""
    require("view")
    query = select(Voyage).where(Voyage.is_deleted.is_(False))
    if category_id:
        query = query.where(Voyage.category_id == category_id)
    if date_from:
        query = query.where(Voyage.start_at >= datetime.combine(date_from, datetime.min.time()))
    if date_to:
        query = query.where(Voyage.start_at < datetime.combine(date_to + timedelta(days=1), datetime.min.time()))
    with Session() as s:
        rows = voyage_dicts(s, s.scalars(query.order_by(Voyage.start_at.desc(), Voyage.id.desc())).all(), now)
        if scoped:
            rows = in_view_scope(rows)
        if state:
            rows = [r for r in rows if r["state"]["key"] == state]
        words = textutil.normalize(text).split()
        if words:
            rows = [r for r in rows if all(w in textutil.normalize(" ".join([r["name"], r["topic"], r["category"], r["item_number"], r["notes"]]))
                                           for w in words)]
        if with_links:
            _attach_links(s, rows)
    return rows


def filter_voyages(rows: list[dict], person_id: int | None = None, report: str = "", crew: str = "", data: str = "") -> list[dict]:
    """فلاتر صفحة الطلعات على نتيجة list_voyages(with_links=True) (تعمل مع البحث والبند والفترة والحالات):
    المشارك (أي فرد في كشف الطاقم)، تقرير النجاح (with/without)، كشف المشاركين (with/without)، وبيانات الإبحار (complete/missing: الساعات والأميال)."""
    out = []
    for r in rows:
        if person_id and not any(m["person_id"] == person_id for m in r.get("members", [])):
            continue
        has_report = r["requirements"]["success_report"]
        if report == "with" and not has_report or report == "without" and has_report:
            continue
        if crew == "with" and not r.get("members") or crew == "without" and r.get("members"):
            continue
        complete = r["requirements"]["sea_hours"] and r["requirements"]["nautical_miles"]
        if data == "complete" and not complete or data == "missing" and complete:
            continue
        out.append(r)
    return out


# ---------------------------------------------------------------- الربط بالمكاتبات والإشارات وتقرير النجاح
def _live_voyage(s, voyage_id: int) -> Voyage:
    v = s.get(Voyage, voyage_id)
    if v is None or v.is_deleted:
        raise AppError("الطلعة غير موجودة.")
    return v


def link_record(voyage_id: int, kind: str, record_id: int) -> int:
    """يربط مكاتبة أو إشارة (واردة/صادرة) بطلعة. علاقة كثير ← كثير، والتكرار مرفوض. لا علاقة لها بربط الزيارات."""
    me = require("voyages_manage")
    R = _spec(kind)["record"]
    with Session() as s, s.begin():
        _live_voyage(s, voyage_id)
        rec = s.get(R, record_id)
        if rec is None or rec.is_deleted:
            raise AppError("السجل غير موجود.")
        if s.scalar(select(VoyageRecord.id).where(VoyageRecord.voyage_id == voyage_id, VoyageRecord.kind == kind,
                                                  VoyageRecord.record_id == record_id)):
            raise AppError("هذا السجل مرتبط بالطلعة بالفعل.")
        link = VoyageRecord(voyage_id=voyage_id, kind=kind, record_id=record_id, linked_by=me.username)
        s.add(link)
        s.flush()
        _audit(s, "voyage_link", "voyage", voyage_id, {"السجل": f"{KINDS[kind]['one']} {rec.type} {rec.number}"})
        return link.id


def unlink_record(voyage_id: int, kind: str, record_id: int) -> None:
    """يفك الربط فقط؛ المكاتبة أو الإشارة نفسها لا تُحذف ولا تتغير."""
    require("voyages_manage")
    _spec(kind)
    with Session() as s, s.begin():
        link = s.scalars(select(VoyageRecord).where(VoyageRecord.voyage_id == voyage_id, VoyageRecord.kind == kind,
                                                    VoyageRecord.record_id == record_id)).first()
        if link is None:
            raise AppError("هذا الربط غير موجود.")
        rec = s.get(KINDS[kind]["record"], record_id)
        s.delete(link)
        _audit(s, "voyage_unlink", "voyage", voyage_id,
               {"السجل": f"{KINDS[kind]['one']} {rec.type} {rec.number}" if rec else f"{KINDS[kind]['one']} #{record_id}"})


def set_success_report(voyage_id: int, record_id: int) -> None:
    """يعيّن مكاتبة **صادرة** موجودة تقريرًا لنجاح الطلعة (تعيين صريح؛ لا يكفي أنها مرتبطة بها). يستبدل أي تقرير سابق."""
    require("voyages_manage")
    with Session() as s, s.begin():
        v = _live_voyage(s, voyage_id)
        rec = s.get(Correspondence, record_id)
        if rec is None or rec.is_deleted:
            raise AppError("المكاتبة غير موجودة.")
        if rec.type != "صادر":
            raise AppError("تقرير النجاح يجب أن يكون مكاتبة صادرة.")
        if v.success_report_id == record_id:
            raise AppError("هذه المكاتبة معيَّنة تقريرًا للنجاح بالفعل.")
        old = s.get(Correspondence, v.success_report_id) if v.success_report_id else None
        v.success_report_id = record_id
        _audit(s, "voyage_report_change" if old else "voyage_report_set", "voyage", voyage_id,
               {"التقرير": f"رقم {rec.number}", **({"السابق": f"رقم {old.number}"} if old else {})})


def clear_success_report(voyage_id: int) -> None:
    """يزيل تعيين تقرير النجاح فقط (المكاتبة نفسها لا تُحذف)."""
    require("voyages_manage")
    with Session() as s, s.begin():
        v = _live_voyage(s, voyage_id)
        if not v.success_report_id:
            raise AppError("لا يوجد تقرير نجاح معيَّن.")
        old = s.get(Correspondence, v.success_report_id)
        v.success_report_id = None
        _audit(s, "voyage_report_clear", "voyage", voyage_id, {"التقرير": f"رقم {old.number}" if old else "—"})


def get_voyage_links(voyage_id: int) -> dict:
    """سجلات الطلعة الظاهرة: تقرير النجاح (مع حالته) والمكاتبات والإشارات المرتبطة (غير المحذوفة فقط)، بأقل استعلامات."""
    require("view")
    with Session() as s:
        v = _live_voyage(s, voyage_id)
        links = s.scalars(select(VoyageRecord).where(VoyageRecord.voyage_id == voyage_id).order_by(VoyageRecord.id)).all()
        out: dict = {"correspondence": [], "signal": [], "report": None}
        for kind in KINDS:
            ids = {l.record_id for l in links if l.kind == kind}
            if ids:
                R = KINDS[kind]["record"]
                live = {r.id: r for r in _in_chunks_ids(s, lambda part: select(R).where(R.id.in_(part), R.is_deleted.is_(False)), ids)}
                out[kind] = [{"kind": kind, "record_id": r.id, "type": r.type, "number": r.number, "title": r.title, "date": r.date}
                             for r in (live.get(l.record_id) for l in links if l.kind == kind) if r is not None]
        if v.success_report_id:
            rec = s.get(Correspondence, v.success_report_id)
            ok = rec is not None and not rec.is_deleted and rec.type == "صادر"
            out["report"] = {"record_id": v.success_report_id, "valid": ok,
                             "number": rec.number if rec else "", "title": rec.title if rec else "", "date": rec.date if rec else None,
                             "problem": "" if ok else ("محذوفة" if rec is None or rec.is_deleted else "ليست صادرة")}
        return out


def voyages_of_record(kind: str, record_id: int) -> list[dict]:
    """طلعات (غير محذوفة) مرتبطة بمكاتبة/إشارة، بأقل استعلامات."""
    require("view")
    _spec(kind)
    with Session() as s:
        ids = s.scalars(select(VoyageRecord.voyage_id).where(VoyageRecord.kind == kind, VoyageRecord.record_id == record_id)
                        .order_by(VoyageRecord.id)).all()
        vmap = {v.id: v for v in _in_chunks_ids(s, lambda part: select(Voyage).where(Voyage.id.in_(part), Voyage.is_deleted.is_(False)), ids)}
        return [{"voyage_id": vid, "name": vmap[vid].name, "start_at": vmap[vid].start_at, "end_at": vmap[vid].end_at}
                for vid in ids if vid in vmap]


def voyage_choices() -> list[dict]:
    """قائمة خفيفة بالطلعات غير المحذوفة لاختيار الربط من نماذج المكاتبات والإشارات (الأحدث بداية أولًا)."""
    require("view")
    with Session() as s:
        return [{"id": v.id, "name": v.name, "start_at": v.start_at, "end_at": v.end_at}
                for v in s.scalars(select(Voyage).where(Voyage.is_deleted.is_(False))
                                   .order_by(Voyage.start_at.desc(), Voyage.id.desc())).all()]


# ---------------------------------------------------------------- كشف الطاقم (ملف خارجي: يُخزَّن رابطه فقط)
def set_crew_list(voyage_id: int, raw_link: str) -> None:
    """يضيف أو يستبدل رابط/مسار كشف الطاقم (Word/PDF خارجي). لا يُنسخ الملف ولا يُنقل ولا يُعدَّل أبدًا."""
    require("voyages_manage")
    link = links.validate_link(raw_link)
    with Session() as s, s.begin():
        v = _live_voyage(s, voyage_id)
        old = (v.crew_list_link or "").strip()
        if old == link:
            return
        v.crew_list_link = link
        _audit(s, "voyage_crew_change" if old else "voyage_crew_set", "voyage", voyage_id,
               {"الرابط": link, **({"السابق": old} if old else {})})


def clear_crew_list(voyage_id: int) -> None:
    """يزيل رابط كشف الطاقم فقط (الملف الخارجي لا يُمس)."""
    require("voyages_manage")
    with Session() as s, s.begin():
        v = _live_voyage(s, voyage_id)
        old = (v.crew_list_link or "").strip()
        if not old:
            raise AppError("لا يوجد كشف طاقم مُضاف.")
        v.crew_list_link = ""
        _audit(s, "voyage_crew_clear", "voyage", voyage_id, {"الرابط": old})


def crew_link_problem(link: str) -> str:
    """رسالة عربية لو تعذّر الوصول لملف كشف الطاقم من هذا الجهاز، وإلا نص فارغ. روابط الإنترنت لا تُفحص."""
    link = (link or "").strip()
    if not link or links.is_url(link):
        return ""
    try:
        exists = Path(link).exists()
    except OSError:
        exists = False
    return "" if exists else "الملف غير موجود أو السيرفر غير متاح من هذا الجهاز."


def open_crew_list(voyage_id: int) -> None:
    """يفتح كشف الطاقم من مكانه الأصلي (لا نسخ ولا تغيير)، وبرسالة عربية واضحة لو تعذّر."""
    require("view")
    with Session() as s:
        v = _live_voyage(s, voyage_id)
        target = (v.crew_list_link or "").strip()
    if not target:
        raise AppError("لا يوجد كشف طاقم مُضاف لهذه الطلعة.")
    links.check_safe_launch(target)
    if links.is_url(target):
        if not webbrowser.open(target):
            raise AppError(f"تعذّر فتح رابط كشف الطاقم:\n{target}")
        return
    problem = crew_link_problem(target)
    if problem:
        raise AppError(f"تعذّر فتح كشف الطاقم: {problem}\n{target}")
    if os.name == "nt":
        os.startfile(target)  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", target])


def data_warnings(start: datetime, end: datetime, hours, miles) -> list[str]:
    """تنبيهات (لا تمنع الحفظ) عند قيم غير معتادة: صفر، أو تعارض بين الساعات والأميال، أو ساعات أكبر من مدة الطلعة.
    الفراغ (NULL) ليس صفرًا ولا يُنبَّه عليه هنا (يظهر كمتطلب ناقص)."""
    out = []
    if hours is not None and hours == 0:
        out.append("ساعات الإبحار المُدخَلة تساوي صفرًا.")
    if miles is not None and miles == 0:
        out.append("الأميال البحرية المُدخَلة تساوي صفرًا.")
    if hours is not None and miles is not None and (hours == 0) != (miles == 0):
        out.append("أحد الرقمين صفر والآخر أكبر من صفر (الساعات والأميال غير متسقة).")
    if hours is not None and start and end and end > start and hours > (end - start).total_seconds() / 3600 + 0.01:
        out.append("ساعات الإبحار أكبر من مدة الطلعة بين البداية والنهاية.")
    return out


# ---------------------------------------------------------------- الإحصاءات
PERIODS = {"all": "كل التاريخ", "this_year": "السنة الحالية", "last_year": "السنة السابقة", "last_30": "آخر 30 يومًا",
           "last_90": "آخر 90 يومًا", "last_6m": "آخر 6 أشهر", "custom": "فترة مخصصة"}
MONTHS = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"]


def _months_ago(d: date, n: int) -> date:
    year, month = d.year, d.month - n
    while month < 1:
        month, year = month + 12, year - 1
    return date(year, month, min(d.day, calendar.monthrange(year, month)[1]))


def period_range(period: str, today: date, custom_from: date | None = None, custom_to: date | None = None):
    """(من، إلى) شاملة لتاريخ **بداية** الطلعة؛ (None, None) = كل التاريخ."""
    if period == "all":
        return None, None
    if period == "this_year":
        return date(today.year, 1, 1), date(today.year, 12, 31)
    if period == "last_year":
        return date(today.year - 1, 1, 1), date(today.year - 1, 12, 31)
    if period == "last_30":
        return today - timedelta(days=29), today
    if period == "last_90":
        return today - timedelta(days=89), today
    if period == "last_6m":
        return _months_ago(today, 6), today
    if period == "custom":
        if custom_from and custom_to and custom_to < custom_from:
            raise AppError("تاريخ نهاية الفترة قبل بدايتها.")
        return custom_from, custom_to
    raise AppError("فترة غير معروفة.")


def _summarize(rows: list[dict]) -> dict:
    """عدد وساعات وأميال وحالات. الساعات والأميال لا تُحسب صفرًا لو لم تُدخَل؛ والناقص يُعدّ صراحةً للطلعات التي بدأت."""
    started = [r for r in rows if r["state"]["key"] != UPCOMING]
    return {"count": len(rows),
            "hours": round(sum(r["sea_hours"] for r in rows if r["sea_hours"] is not None), 2),
            "miles": round(sum(r["nautical_miles"] for r in rows if r["nautical_miles"] is not None), 2),
            "missing_hours": sum(1 for r in started if r["sea_hours"] is None),
            "missing_miles": sum(1 for r in started if r["nautical_miles"] is None),
            "by_state": {key: sum(1 for r in rows if r["state"]["key"] == key) for key in STATE_LABELS}}


def summarize(rows: list[dict]) -> dict:
    """ملخص (عدد/ساعات/أميال/ناقص) لقائمة طلعات معروضة — يُستعمل لعدّادات صفحة الطلعات بعد الفلاتر."""
    return _summarize(rows)


def statistics(period: str = "all", custom_from: date | None = None, custom_to: date | None = None,
               now: datetime | None = None, scoped: bool = False, voyage_ids: set | None = None) -> dict:
    """إحصاءات الطلعات (voyage_ids: تقييدها بطلعات بعينها، مثل نتائج فلاتر الصفحة): إجماليات كل التاريخ (`lifetime`، لا تتأثر بالفترة) وإحصاءات الفترة المختارة (`period`) ومنحنياتها.
    المرجع الزمني تاريخ بداية الطلعة، فلا تُعدّ طلعة ممتدة عبر شهرين إلا مرة واحدة (في شهر بدايتها).
    استعلامات ثابتة العدد (تحميل واحد لكل الطلعات)."""
    require("view")
    now = now or clock.now()
    d_from, d_to = period_range(period, now.date(), custom_from, custom_to)
    with Session() as s:
        rows = voyage_dicts(s, s.scalars(select(Voyage).where(Voyage.is_deleted.is_(False))).all(), now)
        if scoped:
            rows = in_view_scope(rows)
        if voyage_ids is not None:
            rows = [r for r in rows if r["id"] in voyage_ids]
        member_counts = dict(s.execute(select(VoyageMember.voyage_id, func.count()).group_by(VoyageMember.voyage_id)).all())
    chosen = [r for r in rows if (d_from is None or r["start_at"].date() >= d_from) and (d_to is None or r["start_at"].date() <= d_to)]
    detail = [{"id": r["id"], "name": r["name"], "category": r["category"], "item_number": r["item_number"], "start_at": r["start_at"], "end_at": r["end_at"],
               "sea_hours": r["sea_hours"], "nautical_miles": r["nautical_miles"], "state": r["state"]["key"],
               "state_label": r["state"]["label"], "members": member_counts.get(r["id"], 0)}
              for r in sorted(chosen, key=lambda r: (r["start_at"], r["id"]), reverse=True)]       # تفاصيل طلعات الفترة (الأحدث أولًا)
    months: dict[tuple, dict] = {}
    for r in chosen:
        m = months.setdefault((r["start_at"].year, r["start_at"].month), {"count": 0, "hours": 0.0, "miles": 0.0})
        m["count"] += 1
        m["hours"] += r["sea_hours"] or 0.0
        m["miles"] += r["nautical_miles"] or 0.0
    keys = sorted(months)
    if keys and (keys[-1][0] - keys[0][0]) * 12 + keys[-1][1] - keys[0][1] <= 36:        # تعبئة الأشهر الفارغة لمنحنى متصل
        y, mo = keys[0]
        keys = []
        while (y, mo) <= max(months):
            keys.append((y, mo))
            y, mo = (y + 1, 1) if mo == 12 else (y, mo + 1)
    monthly = [{"key": f"{y}-{mo:02d}", "label": f"{MONTHS[mo - 1]} {y}", **months.get((y, mo), {"count": 0, "hours": 0.0, "miles": 0.0})}
               for y, mo in keys]
    cats: dict[str, int] = {}
    for r in chosen:
        cats[r["category"]] = cats.get(r["category"], 0) + 1
    in_period = _summarize(chosen)
    return {"lifetime": _summarize(rows), "period": in_period, "range": (d_from, d_to), "monthly": monthly,
            "by_category": sorted(cats.items(), key=lambda kv: (-kv[1], kv[0])),
            "by_state": [(STATE_LABELS[k], n) for k, n in in_period["by_state"].items()], "voyages": detail}


# ---------------------------------------------------------------- منع الحذف لغير المدير على مستوى الجلسة (طبقة قاعدة البيانات)
# ---------------------------------------------------------------- إحصائيات الأفراد (من voyage_members)
def person_statistics(period: str = "all", custom_from: date | None = None, custom_to: date | None = None,
                      sort_by: str = "voyages", branch_id: int | None = None, text: str = "",
                      include_zero: bool = False, include_upcoming: bool = False, now: datetime | None = None, scoped: bool = False,
                      voyage_ids: set | None = None) -> dict:
    """إحصائيات كل فرد: عدد الطلعات وإجمالي الساعات والمسافة وتفاصيل طلعاته (الأحدث أولًا). الحساب في crew_stats.aggregate_persons:
    ساعات ومسافة الطلعة كاملة لكل فرد دون تقسيم (فلا يصح جمع الأفراد)، وغير المسجل لا يُحتسب صفرًا، والفترة بتاريخ البداية،
    والطلعات القادمة لا تُحتسب افتراضيًا. استعلامات ثابتة العدد (تحميل واحد للطلعات والروابط والأشخاص)."""
    require("view")
    if sort_by not in PERSON_SORTS:
        raise AppError("ترتيب غير معروف.")
    now = now or clock.now()
    d_from, d_to = period_range(period, now.date(), custom_from, custom_to)
    with Session() as s:
        rows = voyage_dicts(s, s.scalars(select(Voyage).where(Voyage.is_deleted.is_(False))).all(), now)
        if scoped:
            rows = in_view_scope(rows)
        if voyage_ids is not None:
            rows = [r for r in rows if r["id"] in voyage_ids]
        links = [(m.voyage_id, m.person_id) for m in s.scalars(select(VoyageMember)).all()]
        persons = list(s.scalars(select(Person)).all())
        all_b = list(s.scalars(select(Branch)).all())
        branches = {b.id: b.name for b in all_b}
        branch_rank = {b.id: (0, 1 if not b.sort_order else 0, b.sort_order or 0, b.name or "") for b in all_b}
    out = aggregate_persons(rows, links, persons, branches, d_from, d_to, sort_by, branch_id, text, include_zero, include_upcoming,
                            branch_rank=branch_rank)
    return {"persons": out, "range": (d_from, d_to), "sort": sort_by, "count_persons": len(out)}


def export_person_statistics(period: str = "all", custom_from: date | None = None, custom_to: date | None = None,
                             sort_by: str = "hours", branch_id: int | None = None, text: str = "",
                             include_zero: bool = False, include_upcoming: bool = False, now: datetime | None = None, scoped: bool = False,
                             voyage_ids: set | None = None):
    """تقرير Excel بإحصائيات الأفراد: ورقة ملخص (إجمالي الطلعات والساعات والمسافة لكل فرد) وورقة تفاصيل طلعات كل فرد."""
    require("voyages_manage")
    st = person_statistics(period, custom_from, custom_to, sort_by, branch_id, text, include_zero, include_upcoming, now, scoped, voyage_ids)
    from . import reports                                           # استيراد متأخر
    pd = reports.pd

    def num(value):
        return "غير مسجل" if value is None else value

    summary = pd.DataFrame([{
        "الترتيب": i, "الفرد": e["label"], "الرتبة": e["rank"], "التصنيف": textutil.CREW_CATEGORIES.get(e["crew_category"], ""), "الفرع": e["branch"], "العمل الإضافي / الاختصاص": e["specialty"],
        "عدد الطلعات": e["count"],
        "إجمالي ساعات الإبحار": e["hours"] if e["hours_known"] else "غير مسجل",
        "إجمالي المسافة (ميل بحري)": e["miles"] if e["miles_known"] else "غير مسجل",
        "طلعات بلا ساعات مسجلة": e["missing_hours"], "طلعات بلا مسافة مسجلة": e["missing_miles"]}
        for i, e in enumerate(st["persons"], 1)])
    details = pd.DataFrame([{
        "الفرد": e["label"], "الرتبة": e["rank"], "الطلعة": v["name"], "البند": v["category"],
        "البداية": reports._fmt_dt(v["start_at"]), "النهاية": reports._fmt_dt(v["end_at"]),
        "ساعات الإبحار": num(v["sea_hours"]), "المسافة (ميل بحري)": num(v["nautical_miles"]), "الحالة": v["state_label"]}
        for e in st["persons"] for v in e["voyages"]])
    if summary.empty:
        raise AppError("لا توجد بيانات أفراد لتصديرها في هذه الفترة.")
    d_from, d_to = st["range"]
    note = pd.DataFrame([{"ملاحظة": "تُحتسب ساعات ومسافة الطلعة كاملة لكل فرد شارك فيها دون تقسيم، فلا يصح جمع الأفراد للحصول على إجمالي السفينة. "
                                    "القيم غير المسجلة تظهر «غير مسجل» ولا تُحتسب صفرًا."},
                         {"ملاحظة": f"الفترة: {PERIODS[period]}" + (f" ({d_from:%d/%m/%Y} - {d_to:%d/%m/%Y})" if d_from and d_to else "")
                                    + f"، الترتيب: {PERSON_SORTS[sort_by]}"}])
    path = reports._unique_path("إحصائيات_أفراد_الطلعات")
    reports._write(path, {"ملخص الأفراد": summary, "تفاصيل الطلعات": details, "ملاحظات": note})
    reports._audit_export("voyage_person_stats", len(summary), path)
    return path


# ---------------------------------------------------------------- أفراد الطاقم المشاركون (كثير ← كثير مع الأشخاص)
def _member_dicts(s, member_links: list) -> dict[int, list[dict]]:
    """أفراد كل طلعة مرتبين بالاسم، بعدد ثابت من الاستعلامات. بيانات الفرد من جدول الأشخاص مباشرة (لا نسخ)."""
    out: dict[int, list[dict]] = {}
    if not member_links:
        return out
    persons = {p.id: p for p in _in_chunks_ids(s, lambda part: select(Person).where(Person.id.in_(part)),
                                               {m.person_id for m in member_links})}
    branches = {b.id: b.name for b in s.scalars(select(Branch)).all()}
    for m in member_links:
        p = persons.get(m.person_id)
        if p is not None:
            out.setdefault(m.voyage_id, []).append({
                "person_id": p.id, "name": p.name, "rank": p.rank or "", "specialty": p.specialty or "", "label": p.label,
                "crew_category": p.crew_category or textutil.CREW_DEFAULT,
                "category_label": textutil.CREW_CATEGORIES.get(p.crew_category or textutil.CREW_DEFAULT, ""),
                "branch": branches.get(p.branch_id, ""), "is_active": p.is_active,
                "added_at": m.added_at, "added_by": m.added_by})
    for rows in out.values():
        rows.sort(key=lambda m: textutil.nat_key(m["name"]))
    return out


def crew_counts(members: list[dict]) -> dict:
    """إحصائية طاقم طلعة من قائمة مشاركيها: عدد الضباط والأفراد والدرجات الأخرى والإجمالي (من الأشخاص الحاليين مباشرة)."""
    out = {key: 0 for key in textutil.CREW_CATEGORIES}
    for m in members:
        out[m.get("crew_category") if m.get("crew_category") in out else textutil.CREW_DEFAULT] += 1
    out["total"] = len(members)
    return out


def crew_text(crew: dict) -> str:
    return (f"ضباط: {crew['officer']} — أفراد: {crew['enlisted']} — درجات أخرى: {crew['other']} — الإجمالي: {crew['total']}")


def get_members(voyage_id: int) -> list[dict]:
    """الأفراد المشاركون في الطلعة (مرتبون بالاسم)."""
    require("view")
    with Session() as s:
        _live_voyage(s, voyage_id)
        links = list(s.scalars(select(VoyageMember).where(VoyageMember.voyage_id == voyage_id).order_by(VoyageMember.id)).all())
        return _member_dicts(s, links).get(voyage_id, [])


def _check_voyage_pool(person) -> None:
    """المشاركون الجدد يُختارون من «طاقم السفينة أثناء طلعات الإبحار» فقط (voyage/both)؛ من شارك سابقًا يبقى في كشفه دون إعادة فحص."""
    if person.pool not in ("voyage", "both"):
        raise AppError(f"الفرد «{person.name}» ليس في قائمة «طاقم السفينة أثناء طلعات الإبحار». أضفه إليها من إدارة القوائم أولًا.")


def add_member(voyage_id: int, person_id: int) -> int:
    """يضيف فردًا إلى كشف مشاركي الطلعة. المكرر مرفوض، والفرد المعطّل لا يُضاف."""
    me = require("voyages_manage")
    with Session() as s, s.begin():
        _live_voyage(s, voyage_id)
        p = s.get(Person, person_id)
        if p is None:
            raise AppError("الفرد غير موجود.")
        if not p.is_active:
            raise AppError("الفرد معطّل. فعّله من إدارة القوائم أولًا.")
        _check_voyage_pool(p)
        if s.scalar(select(VoyageMember.id).where(VoyageMember.voyage_id == voyage_id, VoyageMember.person_id == person_id)):
            raise AppError("هذا الفرد مضاف إلى الطلعة بالفعل.")
        m = VoyageMember(voyage_id=voyage_id, person_id=person_id, added_by=me.username)
        s.add(m)
        s.flush()
        _audit(s, "voyage_member_add", "voyage", voyage_id, {"الفرد": p.label, "الرتبة": p.rank or ""})
        return m.id


def remove_member(voyage_id: int, person_id: int) -> None:
    """يزيل الفرد من كشف الطلعة فقط؛ الشخص نفسه وبقية طلعاته لا تتغير."""
    require("voyages_manage")
    with Session() as s, s.begin():
        _live_voyage(s, voyage_id)
        m = s.scalars(select(VoyageMember).where(VoyageMember.voyage_id == voyage_id, VoyageMember.person_id == person_id)).first()
        if m is None:
            raise AppError("هذا الفرد غير مضاف إلى الطلعة.")
        p = s.get(Person, person_id)
        s.delete(m)
        _audit(s, "voyage_member_remove", "voyage", voyage_id, {"الفرد": p.label if p else f"#{person_id}"})


def set_members(voyage_id: int, person_ids) -> dict:
    """تعديل كشف المشاركين دفعة واحدة: يضيف الجدد ويزيل غير المحددين (التكرار في القائمة يُتجاهل).
    من أُضيف سابقًا ثم عُطّل يبقى إن لم يُزَل صراحةً، ولا يُضاف معطّل جديد."""
    me = require("voyages_manage")
    ids = list(dict.fromkeys(int(i) for i in (person_ids or [])))
    with Session() as s, s.begin():
        _live_voyage(s, voyage_id)
        current = {m.person_id: m for m in s.scalars(select(VoyageMember).where(VoyageMember.voyage_id == voyage_id)).all()}
        persons = {p.id: p for p in s.scalars(select(Person).where(Person.id.in_(ids))).all()} if ids else {}
        if any(i not in persons for i in ids):
            raise AppError("أحد الأفراد المحددين غير موجود.")
        add = [i for i in ids if i not in current]
        for i in add:
            if not persons[i].is_active:
                raise AppError(f"الفرد «{persons[i].name}» معطّل. فعّله من إدارة القوائم أولًا.")
            _check_voyage_pool(persons[i])
        keep = set(ids)
        remove = [pid for pid in current if pid not in keep]
        names = {p.id: p.label for p in s.scalars(select(Person).where(Person.id.in_(remove))).all()} if remove else {}
        for i in add:
            s.add(VoyageMember(voyage_id=voyage_id, person_id=i, added_by=me.username))
        for pid in remove:
            s.delete(current[pid])
        if add or remove:
            _audit(s, "voyage_members_set", "voyage", voyage_id,
                   {"أُضيف": "، ".join(persons[i].label for i in add), "أُزيل": "، ".join(names.get(pid, f"#{pid}") for pid in remove),
                    "الإجمالي": len(ids)})
        return {"added": len(add), "removed": len(remove)}


@event.listens_for(OrmSession, "before_flush")
def _guard_voyage_delete(session, _ctx, _instances) -> None:
    """حماية إضافية خلف الخدمة: أي حذف فعلي لطلعة أو تحويلها إلى «محذوفة» عبر الجلسة يتطلب صلاحية المدير،
    حتى لو استُدعي كود آخر بدون المرور بـ delete_voyage."""
    for obj in session.deleted:
        if isinstance(obj, Voyage):
            require("voyages_manage")
    for obj in session.dirty:
        if isinstance(obj, Voyage) and obj.is_deleted and inspect(obj).attrs.is_deleted.history.has_changes():
            require("voyages_manage")


# ---------------------------------------------------------------- تنبيهات الطلعات (بنفس آلية تنبيهات الزيارات: باسم «النظام» مرة لكل طلعة ونوع)
SYSTEM = CurrentUser(0, "النظام", "النظام", "system")
NOTICES = ("voyage_soon", "voyage_needs_completion")
SOON_DAYS = 3
NOTICE_THROTTLE_SECONDS = 60
_last_notice_run = 0.0


def invalidate_notices() -> None:
    """بعد أي تغيير في طلعة أو متطلباتها: يُسمح للتوليد التالي بالعمل فورًا."""
    global _last_notice_run
    _last_notice_run = 0.0


def _notice_for(d: dict, now: datetime) -> str | None:
    key = d["state"]["key"]
    if key == UPCOMING and d["start_at"] - now <= timedelta(days=SOON_DAYS):
        return "voyage_soon"
    if key == NEEDS_COMPLETION:
        return "voyage_needs_completion"
    return None


def generate_notices(now: datetime | None = None) -> int:
    """ينشئ تنبيهات الطلعات الناقصة (مرة لكل طلعة ونوع): قبل البدء بثلاثة أيام، وانتهت وتحتاج استكمال. محدودة بدقيقة
    بين تشغيلين (إلا لو مُرِّر now). تظهر في الإشعارات ما دامت الحالة تستوجبها ثم تختفي تلقائيًا. ترجع عدد ما أُنشئ."""
    global _last_notice_run
    if now is None:
        t = time.monotonic()
        if t - _last_notice_run < NOTICE_THROTTLE_SECONDS:
            return 0
        _last_notice_run = t
    now = now or clock.now()
    created = 0
    with Session() as s, s.begin():
        rows = voyage_dicts(s, s.scalars(select(Voyage).where(Voyage.is_deleted.is_(False))).all(), now)
        if not rows:
            return 0
        existing = {(r[0], r[1]) for r in s.execute(select(AuditLog.entity_id, AuditLog.action).where(
            AuditLog.entity == "voyage", AuditLog.action.in_(NOTICES))).all()}
        for d in rows:
            action = _notice_for(d, now)
            if action and (d["id"], action) not in existing:
                _audit(s, action, "voyage", d["id"], {"الطلعة": d["name"], "من": str(d["start_at"]), "إلى": str(d["end_at"])}, user=SYSTEM)
                created += 1
    return created


def relevant_voyage_events(s, events: list, now: datetime | None = None) -> dict:
    """{رقم الحدث: (الطلعة، بياناتها)} للتنبيهات التي ما زالت حالة الطلعة تستوجبها (تحميل دفعي)."""
    now = now or clock.now()
    voyages_by_id = {v.id: v for v in _in_chunks_ids(s, lambda part: select(Voyage).where(
        Voyage.id.in_(part), Voyage.is_deleted.is_(False)), {a.entity_id for a in events})}
    dicts = {d["id"]: d for d in voyage_dicts(s, list(voyages_by_id.values()), now)}
    return {a.id: (voyages_by_id[a.entity_id], dicts[a.entity_id]) for a in events
            if a.entity_id in dicts and _notice_for(dicts[a.entity_id], now) == a.action}


def notice_view(d: dict, now: datetime | None = None) -> tuple[str, str, str]:
    """(أيقونة، نوع، نص) تنبيه طلعة من بياناتها."""
    now = now or clock.now()
    if d["state"]["key"] == UPCOMING:
        days = (d["start_at"] - now).days
        when = "اليوم" if d["start_at"].date() == now.date() else ("غدًا" if days <= 1 else f"بعد {days} أيام")
        return "⚓", "voyage_soon", f"طلعة «{d['name']}» تبدأ {when} ({d['start_at']:%d/%m/%Y %H:%M})"
    missing = "، ".join(label for key, label in REQUIREMENTS if not d["requirements"][key])
    return "⚠", "voyage_needs_completion", f"طلعة «{d['name']}» انتهت وتحتاج استكمال — الناقص: {missing}"
