"""البحث المتقدم، حساب حالات سير العمل، لوحة المعلومات، مركز المتابعة، وتصدير Excel.
كل الأرقام (اللوحة، مركز المتابعة، البحث) تخرج من نفس الدوال، فيتطابق العدد مع القائمة التي تفتحها بالضغط عليه."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path

def __getattr__(name: str):
    if name == "pd":
        import pandas as _pd
        globals()["pd"] = _pd
        return _pd
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _pd():
    return __getattr__("pd")
from sqlalchemy import case, exists, func, or_, select
from sqlalchemy.orm import selectinload

from . import attachment_store as astore, clock, textutil, workflow
from .database import (EXPORT_DIR, KINDS, Branch, Department, Entity, Person, Presentation, RecordEntity, RecordLink,
                       RecordOpen, RecordTarget, Session, Position)
from .security import AppError, require
from .workflow import COMPLETED, MISSING, NOT_REQUIRED, OVERDUE, Eval


@dataclass
class Filters:
    kind: str = ""                 # للوحة المعلومات: "" = الاثنان
    text: str = ""
    ctype: str = ""                # وارد / صادر
    status: str = ""
    department: str = ""
    origin_entity_id: int | None = None
    recipient_entity_id: int | None = None
    receiving_entity_id: int | None = None
    seen: str = ""                              # "" الكل / unseen الجديد (لم يشاهده القائد) / seen شاهدها القائد
    intended_entity_id: int | None = None      # الجهة الموجهة إليها (للوارد)
    outgoing_entity_id: int | None = None      # الجهة الصادر لها (للصادر)
    is_copy: bool | None = None
    branch_id: int | None = None
    department_id: int | None = None
    person_id: int | None = None
    position_id: int | None = None                  # العمل الإضافي (توزيعة أو عرض أو رد)
    date_from: date | None = None
    date_to: date | None = None
    year: int | None = None                     # فلتر سريع بالسنة (مثلاً 2026)
    received_from: date | None = None
    received_to: date | None = None
    response_required: bool | None = None
    response_status: str = ""       # pending/in_progress/issued/closed/overdue/due_soon/missing_deadline
    presentation_state: str = ""    # none/pending/completed/overdue/missing_deadline (أي مهمة)
    branch_state: str = ""          # pending/completed/overdue
    person_state: str = ""
    overdue: bool = False
    has_attachments: bool | None = None
    has_links: bool | None = None
    response_deadline_from: date | None = None
    response_deadline_to: date | None = None
    presentation_deadline_from: date | None = None
    presentation_deadline_to: date | None = None
    favorites_only: bool = False    # المهمة للغاية فقط (المفضلة المرئية للحساب الحالي، favorites)
    view_as: bool = False           # داخلي: مركز المتابعة يطبّق «عرض حساب شخص» (viewscope) بدل نطاق المدير نفسه؛ ليس فلترًا يختاره المستخدم
    scoped: bool = False            # نطاق العرض الموحّد (viewscope): True = قصر النتائج على ما يخص الحساب لو اختار «ما يخص حسابي فقط»؛ ليس فلترًا يختاره المستخدم
    followup_only: bool = False     # داخلي: قصر استعلام SQL في مركز المتابعة على السجلات التي تحتاج رد/عرض أو لها مهام فقط (تسريع كبير)


@dataclass
class WF:
    response: Eval
    tasks: list[dict] = field(default_factory=list)        # مهام العرض
    links: int = 0
    resp_tasks: list[dict] = field(default_factory=list)   # مهام الرد (من المسؤول عن الرد)
    targets: dict = field(default_factory=dict)            # الأفرع/الأقسام/الضباط المختصون: {"branch": [names]...}
    intended: str = ""                                      # الجهة الموجهة إليها (للوارد)
    link_items: list[dict] = field(default_factory=list)   # السجلات المرتبطة: [{"id","number","type"}]
    directed: str = ""                                      # الجهات الوارد إليها (للوارد، أسماؤها مفصولة بـ «،»)
    recipients: list = field(default_factory=list)          # الجهات الصادر إليها (للصادر): قائمة أسماء

    @property
    def responsible_with_replies(self) -> str:
        """المسؤولون عن الرد، ومن رد منهم يظهر رقم الصادر الذي رد به: «فرع 1 ✔ (صادر 55)»."""
        out = []
        for t in self.resp_tasks:
            if t["status"] == "completed":
                tail = (f" (صادر {t['reply_number']})" if t.get("reply_number")
                        else (f" (بدون صادر: {t['notes']})" if t.get("notes") else ""))
                out.append(f"{t['name']} ✔{tail}")
            else:
                out.append(f"{t['name']} ⏳")
        return "، ".join(out)

    @property
    def responsible(self) -> str:
        """المسؤولون عن الرد مع علامة: ✔ تم الرد / ⏳ لم يرد بعد."""
        return "، ".join(f"{t['name']} {'✔' if t['status'] == 'completed' else '⏳'}" for t in self.resp_tasks)


@dataclass
class SearchResult:
    rows: list
    total: int
    wf: dict
    approx: int = 0          # عدد النتائج التقريبية (تحتمل خطأ في الكتابة) من إجمالي النتائج


SORTS = {"date_desc": "التاريخ (الأحدث)", "date_asc": "التاريخ (الأقدم)", "number": "رقم السجل",
         "title": "العنوان", "status": "الحالة"}


def _spec(kind: str) -> dict:
    if kind not in KINDS:
        raise AppError("نوع السجل غير معروف.")
    return KINDS[kind]


def _target_filters(f: "Filters") -> list[tuple[str, int]]:
    """مرشّحات المستلم/المسؤول المحددة: فرع، قسم، ضابط، عمل إضافي (يطابق التوزيعة أو العرض أو الرد)."""
    return [(tt, tid) for tt, tid in (("branch", f.branch_id), ("department", f.department_id), ("person", f.person_id),
                                      ("position", f.position_id)) if tid]


def _day_start(d: date) -> datetime:
    return datetime.combine(d, time.min)


def _day_end(d: date) -> datetime:
    return datetime.combine(d, time(23, 59, 59))


# ---------------------------------------------------------------- فلاتر SQL
def _scope_clause(R, kind: str, honor_view_as: bool = False):
    """شرط نطاق العرض على معرّفات السجلات (مجموعات بلا تكرار من viewscope.related_records) أو None لو «عرض جميع البيانات»."""
    from . import viewscope
    related = viewscope.related_for_current(honor_view_as)
    if related is None:
        return None
    ids = sorted(related.get(kind, ()))
    return or_(*[R.id.in_(chunk) for chunk in _chunks(ids)]) if ids else R.id.in_([])


def _apply_sql(query, R, A, fk: str, kind: str, f: Filters):
    if f.scoped:
        clause = _scope_clause(R, kind, f.view_as)
        if clause is not None:
            query = query.where(clause)
    columns = [R.number, R.title, R.subject, R.department, R.party, R.employee, R.notes]
    for word in textutil.normalize(f.text).split():
        like = f"%{word}%"
        ent_ids = select(Entity.id).where(func.ar_norm(Entity.name).like(like))
        linked = select(RecordEntity.record_id).where(RecordEntity.kind == kind, RecordEntity.entity_id.in_(ent_ids))
        query = query.where(or_(*[func.ar_norm(c).like(like) for c in columns],
                                R.origin_entity_id.in_(ent_ids), R.recipient_entity_id.in_(ent_ids),
                                R.receiving_entity_id.in_(ent_ids), R.id.in_(linked)))
    if f.favorites_only:
        from . import favorites
        fav_ids = sorted(favorites.visible_record_ids(kind))
        query = query.where(or_(*[R.id.in_(chunk) for chunk in _chunks(fav_ids)]) if fav_ids else R.id.in_([]))
    if f.ctype:
        query = query.where(R.type == f.ctype)
    if f.status:
        query = query.where(R.status == f.status)
    if f.department:
        query = query.where(R.department == f.department)
    for col, val in ((R.origin_entity_id, f.origin_entity_id), (R.receiving_entity_id, f.receiving_entity_id)):
        if val:
            query = query.where(col == val)
    if f.recipient_entity_id:                                    # جهات متعددة: المطابقة عبر جدول الربط
        query = query.where(R.id.in_(select(RecordEntity.record_id).where(
            RecordEntity.kind == kind, RecordEntity.role == "recipient", RecordEntity.entity_id == f.recipient_entity_id)))
    if f.seen == "unseen":
        query = query.where(~_seen_predicate(R, kind))
    elif f.seen == "seen":
        query = query.where(_seen_predicate(R, kind))
    if f.intended_entity_id:                                     # الجهة الوارد إليها: جهات متعددة عبر جدول الربط (+ الحقلان القديمان)
        query = query.where(R.type == "وارد", or_(
            R.id.in_(select(RecordEntity.record_id).where(
                RecordEntity.kind == kind, RecordEntity.role == "directed", RecordEntity.entity_id == f.intended_entity_id)),
            R.directed_entity_id == f.intended_entity_id, R.recipient_entity_id == f.intended_entity_id))
    if f.outgoing_entity_id:
        query = query.where(R.type == "صادر", R.id.in_(select(RecordEntity.record_id).where(
            RecordEntity.kind == kind, RecordEntity.role == "recipient", RecordEntity.entity_id == f.outgoing_entity_id)))
    if f.is_copy is not None:
        query = query.where(R.type == "وارد", R.is_copy.is_(f.is_copy))
    if f.date_from:
        query = query.where(R.date >= f.date_from)
    if f.date_to:
        query = query.where(R.date <= f.date_to)
    if f.year:
        query = query.where(R.date >= date(f.year, 1, 1), R.date <= date(f.year, 12, 31))
    if f.received_from:
        query = query.where(R.received_at >= _day_start(f.received_from))
    if f.received_to:
        query = query.where(R.received_at <= _day_end(f.received_to))
    if f.response_required is not None:
        query = query.where(R.type == "وارد", R.response_required.is_(f.response_required))
    if f.response_deadline_from:
        query = query.where(R.response_deadline >= _day_start(f.response_deadline_from))
    if f.response_deadline_to:
        query = query.where(R.response_deadline <= _day_end(f.response_deadline_to))
    if f.presentation_deadline_from:
        query = query.where(R.presentation_deadline >= _day_start(f.presentation_deadline_from))
    if f.presentation_deadline_to:
        query = query.where(R.presentation_deadline <= _day_end(f.presentation_deadline_to))
    if f.has_attachments is not None:
        has = exists().where(getattr(A, fk) == R.id)
        query = query.where(has if f.has_attachments else ~has)
    if f.has_links is not None:
        has = exists().where(RecordLink.kind == kind, or_(RecordLink.incoming_id == R.id, RecordLink.outgoing_id == R.id))
        query = query.where(has if f.has_links else ~has)
    targets = []
    for ttype, tid in _target_filters(f):
        if tid:
            targets.append(or_(
                exists().where(RecordTarget.kind == kind, RecordTarget.record_id == R.id,
                               RecordTarget.target_type == ttype, RecordTarget.target_id == tid),
                exists().where(Presentation.kind == kind, Presentation.record_id == R.id,
                               Presentation.target_type == ttype, Presentation.target_id == tid)))
    if targets:
        query = query.where(or_(*targets))
    if f.followup_only:
        has_task = exists().where(Presentation.kind == kind, Presentation.record_id == R.id)
        query = query.where(or_(R.response_required.is_(True), R.presentation_required.is_(True), has_task))
    return query


def _needs_python(f: Filters) -> bool:
    return bool(f.response_status or f.presentation_state or f.branch_state or f.person_state or f.overdue)


SQL_SORTS = {"id", "type", "number", "date", "received", "seen", "title", "department", "from", "to", "importance", "attachments", "links"}
PY_SORTS = {"branches", "intended", "directed", "present", "response"}


def _split_sort(sort: str) -> tuple[str, bool]:
    """«date_desc» ← (date, نزولي). الافتراضي: التاريخ الأحدث أولًا."""
    key, _, direction = (sort or "date_desc").rpartition("_")
    if direction not in ("asc", "desc") or not key:
        key, direction = (sort or "date"), "desc"
    return (key if key in SQL_SORTS | PY_SORTS else "date"), direction == "desc"


def _sql_order(R, A, fk: str, kind: str, key: str, desc: bool):
    if key == "date":
        return (R.date.desc(), R.created_at.desc(), R.id.desc()) if desc else (R.date.asc(), R.created_at.asc(), R.id.asc())
    if key == "received":
        return ((R.received_at.desc(), R.received_time.desc(), R.created_at.desc(), R.id.desc()) if desc
                else (R.received_at.asc(), R.received_time.asc(), R.created_at.asc(), R.id.asc()))
    importance = case((R.importance == "عاجلة", 0), (R.importance == "مهمة", 1), else_=2)
    expr = {"id": R.id, "type": R.type, "number": func.ar_nat(R.number), "date": R.date,
            "received": R.received_at, "seen": R.seen_by_co, "title": func.ar_norm(R.title),
            "department": func.ar_norm(R.department),
            "from": case((R.type == "وارد", func.ar_norm(R.party)), else_=""),
            "to": case((R.type == "صادر", func.ar_norm(R.party)), else_=""), "importance": importance,
            "attachments": select(func.count()).where(getattr(A, fk) == R.id).scalar_subquery(),
            "links": select(func.count()).where(RecordLink.kind == kind, or_(RecordLink.incoming_id == R.id,
                                                                            RecordLink.outgoing_id == R.id)).scalar_subquery(),
            }[key]
    return (expr.desc(), R.id.desc()) if desc else (expr.asc(), R.id.asc())


def _py_sort_key(r, wf: WF, key: str):
    n = textutil.normalize
    if key == "id":
        return r.id
    if key == "type":
        return r.type
    if key == "number":
        return textutil.nat_key(r.number)
    if key == "date":
        return (r.date or date.min, r.created_at or datetime.min)
    if key == "received":
        return (r.received_at or datetime.min, r.received_time or time.min, r.created_at or datetime.min)
    if key == "seen":
        return bool(r.seen_by_co)
    if key == "title":
        return n(r.title)
    if key == "department":
        return n(r.department)
    if key == "from":
        return n(r.party) if r.type == "وارد" else ""
    if key == "to":
        return n(r.party) if r.type == "صادر" else ""
    if key == "importance":
        return {"عاجلة": 0, "مهمة": 1}.get(r.importance, 2)
    if key == "attachments":
        return len(r.attachments)
    if key == "links":
        return wf.links
    if key == "branches":
        return n("، ".join(wf.targets.get("branch", [])))
    if key == "intended":
        return n(wf.intended)
    if key == "directed":
        return n(wf.directed)
    if key == "present":
        return (sum(t["status"] == "completed" for t in wf.tasks) / len(wf.tasks)) if wf.tasks else -1
    if key == "response":    # بدون رد < لم يرد < تم الرد
        return {workflow.NOT_REQUIRED: -1, workflow.COMPLETED: 2}.get(wf.response.state, 1) if r.type == "وارد" else -2
    return r.id


# ---------------------------------------------------------------- حساب سير العمل
def _chunks(items: list, n: int = 500):
    for i in range(0, len(items), n):
        yield items[i:i + n]


def load_workflow(s, kind: str, rows: list, now: datetime | None = None) -> dict[int, WF]:
    """لكل سجل: حالة الرد، ومهام العرض بحالاتها المحسوبة الآن، وعدد الروابط."""
    now = now or clock.now()
    ids = [r.id for r in rows]
    tasks_by: dict[int, list[Presentation]] = defaultdict(list)
    targets_by: dict[int, list[RecordTarget]] = defaultdict(list)
    links: dict[int, int] = defaultdict(int)
    R = _spec(kind)["record"]
    for chunk in _chunks(ids):
        for t in s.scalars(select(Presentation).where(Presentation.kind == kind, Presentation.record_id.in_(chunk))
                           .order_by(Presentation.target_type, Presentation.id)):
            tasks_by[t.record_id].append(t)
        for t in s.scalars(select(RecordTarget).where(RecordTarget.kind == kind, RecordTarget.record_id.in_(chunk))
                           .order_by(RecordTarget.id)):
            targets_by[t.record_id].append(t)
        for mine, theirs in ((RecordLink.incoming_id, RecordLink.outgoing_id),
                             (RecordLink.outgoing_id, RecordLink.incoming_id)):
            for rid, n in s.execute(select(mine, func.count()).join(R, R.id == theirs)
                                    .where(RecordLink.kind == kind, mine.in_(chunk), R.is_deleted.is_(False))
                                    .group_by(mine)):
                links[rid] += n
    link_items: dict[int, list[dict]] = defaultdict(list)
    pairs = []
    for chunk in _chunks(ids):
        pairs += s.execute(select(RecordLink.incoming_id, RecordLink.outgoing_id)
                           .where(RecordLink.kind == kind, or_(RecordLink.incoming_id.in_(chunk), RecordLink.outgoing_id.in_(chunk)))).all()
    other_ids = {o for a, b in pairs for o in (a, b)} - set(ids) | {o for a, b in pairs for o in (a, b)}
    others = {o.id: o for o in s.scalars(select(R).where(R.id.in_(other_ids), R.is_deleted.is_(False)))} if other_ids else {}
    idset = set(ids)
    for a, b in pairs:
        for mine, theirs in ((a, b), (b, a)):
            if mine in idset and theirs in others:
                link_items[mine].append({"id": theirs, "number": others[theirs].number, "type": others[theirs].type})
    names = {"branch": {b.id: b.name for b in s.scalars(select(Branch))},
             "department": {d.id: d.name for d in s.scalars(select(Department))},
             "person": {p.id: p.label for p in s.scalars(select(Person))},
             "position": {p.id: p.name for p in s.scalars(select(Position))}}
    labels = {"branch": "فرع", "department": "قسم", "person": "ضابط", "position": "عمل إضافي"}
    ent_names = {e.id: e.name for e in s.scalars(select(Entity))}
    ent_links: dict[tuple, list[str]] = defaultdict(list)          # جهات السجلات المتعددة (استعلام واحد للنوع)
    for e in s.scalars(select(RecordEntity).where(RecordEntity.kind == kind).order_by(RecordEntity.id)):
        ent_links[(e.record_id, e.role)].append(ent_names.get(e.entity_id, "؟"))
    reply_ids = {t.reply_id for ts in tasks_by.values() for t in ts if t.reply_id}
    reply_numbers = {o.id: o.number for o in s.scalars(select(R).where(R.id.in_(reply_ids)))} if reply_ids else {}
    out: dict[int, WF] = {}
    for r in rows:
        tg = {tt: [names[tt].get(t.target_id, "(محذوف)") for t in targets_by.get(r.id, []) if t.target_type == tt]
              for tt in names}
        tg["electronic"] = {(t.target_type, names[t.target_type].get(t.target_id, "(محذوف)"))      # أهداف التوزيع الإلكتروني (للتصدير)
                            for t in targets_by.get(r.id, []) if t.electronic}
        if r.type != "وارد":
            out[r.id] = WF(Eval(NOT_REQUIRED), [], links.get(r.id, 0), [], tg, "", link_items.get(r.id, []), "",
                           recipients=ent_links.get((r.id, "recipient"), []))
            continue
        resp = workflow.response_eval(r.response_required, r.response_status, r.response_immediate,
                                      r.response_deadline, r.received_at, r.created_at, now)
        tasks, resp_tasks = [], []
        for t in tasks_by.get(r.id, []):
            present = t.purpose != "response"
            imm, dl = ((r.presentation_immediate, r.presentation_deadline) if present
                       else (r.response_immediate, r.response_deadline))
            ev = workflow.task_eval(t.status, t.deadline, imm, dl, r.received_at, r.created_at, now)
            if not present and not r.response_required:
                continue
            item = {"id": t.id, "purpose": t.purpose, "target_type": t.target_type, "target_id": t.target_id,
                    "target_label": labels[t.target_type], "name": names[t.target_type].get(t.target_id, "(محذوف)"),
                    "status": t.status, "eval": ev, "assigned_at": t.assigned_at, "assigned_by": t.assigned_by,
                    "completed_at": t.completed_at, "completed_by": t.completed_by, "deadline": t.deadline,
                    "reply_number": reply_numbers.get(t.reply_id, "") if t.reply_id else "", "notes": t.notes}
            (tasks if present else resp_tasks).append(item)
        out[r.id] = WF(resp, tasks, links.get(r.id, 0), resp_tasks, tg, ent_names.get(r.recipient_entity_id, ""), link_items.get(r.id, []),
                       "، ".join(ent_links.get((r.id, "directed"), [])) or ent_names.get(r.directed_entity_id, ""))
    return out


def _task_state_match(tasks: list[dict], state: str) -> bool:
    if state == "completed":
        return bool(tasks) and all(t["status"] == "completed" for t in tasks)
    if state == "pending":
        return any(t["status"] != "completed" for t in tasks)
    if state == "overdue":
        return any(t["eval"].state == OVERDUE for t in tasks)
    if state == "missing_deadline":
        return any(t["eval"].state == MISSING for t in tasks)
    return True


def _python_match(f: Filters, r, wf: WF) -> bool:
    if f.response_status:
        v = f.response_status
        if v in ("overdue", "due_soon", "missing_deadline"):
            ok = wf.response.state == v
        else:
            ok = r.type == "وارد" and r.response_required and r.response_status == v
        if not ok:
            return False
    if f.presentation_state:
        if r.type != "وارد":
            return False
        if f.presentation_state == "none":
            if wf.tasks:
                return False
        elif not _task_state_match(wf.tasks, f.presentation_state):
            return False
    for state, ttype in ((f.branch_state, "branch"), (f.person_state, "person")):
        if state and not _task_state_match([t for t in wf.tasks if t["target_type"] == ttype], state):
            return False
    if f.overdue and not (wf.response.state == OVERDUE or any(t["eval"].state == OVERDUE for t in wf.tasks + wf.resp_tasks)):
        return False
    return True


def _text_match(s, kind: str, R, base, text: str) -> tuple[list[int], set[int]]:
    """بحث نصي دقيق ثم تقريبي. يرجع (أرقام السجلات مرتبة: الدقيق أولًا ثم التقريبي، مجموعة التقريبي).
    الدقيق: كل كلمات البحث موجودة (بعد توحيد الحروف). التقريبي: تحمّل خطأً في الكتابة أو كلمة غير مكتملة.
    لا يُجرى التقريبي إلا لو الدقيق قليل (أقل من 15) حتى يبقى سريعًا على الأرشيف الكبير."""
    tokens = textutil.normalize(text).split()
    if not tokens:
        return [], set()
    ent = {e.id: e.name for e in s.scalars(select(Entity))}
    names = {"branch": {b.id: b.name for b in s.scalars(select(Branch))},
             "department": {d.id: d.name for d in s.scalars(select(Department))},
             "person": {p.id: p.label for p in s.scalars(select(Person))},
             "position": {p.id: p.name for p in s.scalars(select(Position))}}
    extra: dict[int, list[str]] = defaultdict(list)
    for t in s.scalars(select(RecordTarget).where(RecordTarget.kind == kind)):
        extra[t.record_id].append(names[t.target_type].get(t.target_id, ""))
    cols = (R.id, R.number, R.title, R.subject, R.department, R.party, R.employee, R.notes,
            R.origin_entity_id, R.recipient_entity_id)
    light = base.with_only_columns(*cols).order_by(None)
    ent_links: dict[int, list[str]] = defaultdict(list)
    for e in s.scalars(select(RecordEntity).where(RecordEntity.kind == kind)):
        ent_links[e.record_id].append(ent.get(e.entity_id, ""))
    blobs: dict[int, str] = {}
    for rid, number, title, subject, dept, party, emp, notes, oe, re_ in s.execute(light):
        parts = [number, title, subject, dept, party, emp, notes, ent.get(oe, ""), ent.get(re_, ""), *ent_links.get(rid, []), *extra.get(rid, [])]
        blobs[rid] = textutil.normalize(" ".join(p or "" for p in parts))
    exact = [rid for rid, blob in blobs.items() if all(t in blob for t in tokens)]
    approx: list[int] = []
    if len(exact) < 15:
        done = set(exact)
        for rid, blob in blobs.items():
            if rid in done:
                continue
            bw = textutil.words(blob)
            if all(t in blob or textutil.fuzzy_token_in(t, bw) for t in tokens):
                approx.append(rid)
    return exact + approx, set(approx)


def search_records(f: Filters, kind: str = "correspondence", sort: str = "date_desc",
                   limit: int | None = 100, offset: int = 0) -> SearchResult:
    """بحث متقدم بفلاتر متعددة تُدمج معًا + بحث نصي دقيق/تقريبي + ترتيب تصاعدي/نزولي على أي عمود.
    بدون نص ولا فلاتر سير عمل ولا ترتيب حسابي يتم الترقيم داخل قاعدة البيانات (لا يُحمَّل الأرشيف كله)."""
    require("view")
    spec = _spec(kind)
    R, A, fk = spec["record"], spec["attachment"], spec["fk"]
    key, desc = _split_sort(sort)
    f_sql = replace(f, text="")
    base = _apply_sql(select(R).where(R.is_deleted.is_(False)), R, A, fk, kind, f_sql)
    text = (f.text or "").strip()
    with Session() as s:
        if not text and not _needs_python(f) and key in SQL_SORTS:
            total = s.scalar(select(func.count()).select_from(base.order_by(None).subquery())) or 0
            q = base.options(selectinload(R.attachments)).order_by(*_sql_order(R, A, fk, kind, key, desc)).offset(offset)
            if limit:
                q = q.limit(limit)
            rows = list(s.scalars(q).all())
            return SearchResult(rows, total, load_workflow(s, kind, rows))
        rank: dict[int, int] = {}
        approx: set[int] = set()
        if text:
            ids, approx = _text_match(s, kind, R, base, text)
            rank = {rid: i for i, rid in enumerate(ids)}
            objs = []
            for chunk in _chunks(ids):
                objs += list(s.scalars(select(R).where(R.id.in_(chunk)).options(selectinload(R.attachments))).all())
        else:
            objs = list(s.scalars(base.options(selectinload(R.attachments))).all())
        wf_all = load_workflow(s, kind, objs)
        matched = [r for r in objs if _python_match(f, r, wf_all[r.id])]
        matched.sort(key=lambda r: (_py_sort_key(r, wf_all[r.id], key), r.id), reverse=desc)
        if text:       # الدقيق قبل التقريبي، ثم الترتيب المختار داخل كل مجموعة
            matched.sort(key=lambda r: r.id in approx)
        page = matched[offset: offset + limit] if limit else matched[offset:]
        return SearchResult(page, len(matched), {r.id: wf_all[r.id] for r in page},
                            sum(1 for r in matched if r.id in approx))


def _use_co_seen() -> bool:
    """هل يعتمد شريط الجديد/Seen على اطلاع القائد (seen_by_co)؟
    - نعم لحساب القائد دائمًا، ونعم عند فتح نطاق «عرض جميع البيانات».
    - لا (اطلاع شخصي لكل حساب عبر RecordOpen) في نطاق «ما يخص حسابي فقط» لبقية الحسابات."""
    from . import security as sec, services as sv, viewscope
    me = sec.current()
    if me is None or sv.is_current_commander():
        return True
    return viewscope.get_mode() == viewscope.ALL


def _seen_predicate(R, kind: str):
    """شرط «تم الاطلاع» في شريط الجديد / Seen / الكل."""
    if _use_co_seen():
        return R.seen_by_co.is_(True)
    from . import security as sec
    me = sec.current()
    return exists(select(RecordOpen.id).where(
        RecordOpen.kind == kind, RecordOpen.record_id == R.id, RecordOpen.username == me.username))


def seen_counts(f: Filters, kind: str) -> dict:
    """أعداد «الجديد / Seen (أو Seen by CO للقائد) / الكل» بنفس الفلاتر الحالية (بدون فلتر الاطلاع نفسه) لشريط الاطلاع."""
    require("view")
    spec = _spec(kind)
    R, A, fk = spec["record"], spec["attachment"], spec["fk"]
    base = _apply_sql(select(R.id).where(R.is_deleted.is_(False)), R, A, fk, kind, replace(f, seen="", text=""))
    with Session() as s:
        total = s.scalar(select(func.count()).select_from(base.subquery())) or 0
        unseen = s.scalar(select(func.count()).select_from(base.where(~_seen_predicate(R, kind)).subquery())) or 0
    return {"unseen": unseen, "seen": total - unseen, "all": total}


def record_workflow(record_id: int, kind: str):
    """سجل واحد مع حالة ردّه ومهام عرضه المحسوبة الآن."""
    require("view")
    with Session() as s:
        r = s.get(_spec(kind)["record"], record_id)
        if r is None:
            raise AppError("السجل غير موجود.")
        return r, load_workflow(s, kind, [r])[r.id]


# ---------------------------------------------------------------- عناصر اللوحة ومركز المتابعة
def _kinds(f: Filters) -> list[str]:
    return [f.kind] if f.kind else list(KINDS)


def _entries(f: Filters) -> list[tuple[str, object, WF]]:
    out = []
    for kind in _kinds(f):
        res = search_records(f, kind, limit=None)
        out.extend((kind, r, res.wf[r.id]) for r in res.rows)
    return out


def _task_allowed(f: Filters, t: dict) -> bool:
    if _target_filters(f):
        if not any(t["target_type"] == tt and t["target_id"] == tid for tt, tid in _target_filters(f)):
            return False
    if f.presentation_state in ("pending", "overdue", "missing_deadline", "completed"):
        s = f.presentation_state
        ok = (t["status"] == "completed") if s == "completed" else (
            t["status"] != "completed" if s == "pending" else t["eval"].state == s)
        if not ok:
            return False
    for state, ttype in ((f.branch_state, "branch"), (f.person_state, "person")):
        if state and t["target_type"] == ttype and not _task_state_match([t], state):
            return False
    if f.overdue and t["eval"].state != OVERDUE:
        return False
    return True


def _item(kind: str, r, **extra) -> dict:
    return {"kind": kind, "record_id": r.id, "number": r.number, "type": r.type, "date": r.date, "title": r.title,
            "party": r.party, "department": r.department, "attachments": len(r.attachments),
            "target": "", "category": "", "state": "", "state_label": "", "deadline": None, "overdue": "",
            "since": None, "reply": "", **extra}


def _task_item(kind: str, r, t: dict) -> dict:
    ev = t["eval"]
    verb = "رد من" if t.get("purpose") == "response" else "عرض على"
    return _item(kind, r, target=f"{t['target_label']}: {t['name']}", category=f"{verb} {t['target_label']}",
                 state=ev.state, state_label=ev.label, deadline=ev.deadline, overdue=workflow.fmt_duration(ev.overdue_by),
                 since=t["assigned_at"], reply=t.get("reply", ""),
                 task_id=t["id"], target_type=t["target_type"], target_id=t["target_id"],
                 task_status=t["status"], purpose=t.get("purpose", "present"))


def _response_item(kind: str, r, ev: Eval) -> dict:
    return _item(kind, r, category="الرد", state=ev.state, state_label=ev.label, deadline=ev.deadline,
                 overdue=workflow.fmt_duration(ev.overdue_by), purpose="response",
                 since=r.received_at or r.created_at)


def dashboard(f: Filters) -> dict:
    """كل مؤشر = قائمة عناصر (سجلات أو مهام). العدد = طول القائمة، فيتطابق دائمًا مع ما يفتحه الضغط عليه.
    فصل واضح: مؤشرات «سجلات» و«مهام عرض» (سجل واحد على 5 أفرع = سجل واحد و5 مهام)."""
    require("view")
    entries = _entries(f)
    ind: dict[str, dict] = {}

    def add(key: str, label: str, group: str, items: list, color: str = "#1e88e5") -> None:
        ind[key] = {"key": key, "label": label, "group": group, "items": items, "color": color}

    def recs(pred) -> list:
        return [_item(k, r) for k, r, wf in entries if pred(k, r, wf)]

    names = {"correspondence": "المكاتبات", "signal": "الإشارات"}
    for kind in KINDS:
        for ctype in ("وارد", "صادر"):
            add(f"{kind}_{ctype}", f"{ctype} {names[kind]}", "records", recs(lambda k, r, wf, kk=kind, ct=ctype: k == kk and r.type == ct),
                "#00897b" if ctype == "وارد" else "#5e35b1")
    req = [(k, r, wf) for k, r, wf in entries if r.type == "وارد" and r.response_required]
    add("resp_required", "واردات تحتاج رد", "records", [_item(k, r) for k, r, wf in req], "#1d4ed8")
    add("resp_done", "تم الرد عليها", "records", [_item(k, r) for k, r, wf in req if wf.response.state == COMPLETED], "#15803d")
    add("resp_pending", "بانتظار الرد", "records", [_item(k, r) for k, r, wf in req if wf.response.active], "#d97706")

    tasks = [(k, r, t) for k, r, wf in entries for t in wf.tasks if _task_allowed(f, t)]
    add("task_done", "مهام عرض تمت", "tasks", [_task_item(k, r, t) for k, r, t in tasks if t["status"] == "completed"], "#15803d")
    add("task_pending", "مهام عرض بانتظار الإنجاز", "tasks", [_task_item(k, r, t) for k, r, t in tasks if t["status"] != "completed"], "#d97706")
    rtasks = [(k, r, t) for k, r, wf in entries for t in wf.resp_tasks if _task_allowed(f, t)]
    add("rtask_done", "ردود تمت (تم الرد)", "rtasks", [_task_item(k, r, t) for k, r, t in rtasks if t["status"] == "completed"], "#15803d")
    add("rtask_pending", "ردود لم تتم بعد", "rtasks", [_task_item(k, r, t) for k, r, t in rtasks if t["status"] != "completed"], "#d97706")
    for ttype, key, label in (("branch", "rec_wait_branch", "فرع"), ("department", "rec_wait_dept", "قسم"),
                              ("person", "rec_wait_person", "ضابط")):
        add(key, f"بانتظار العرض على {label}", "records",
            recs(lambda k, r, wf, tt=ttype: any(t["target_type"] == tt and t["status"] != "completed" and _task_allowed(f, t)
                                                for t in wf.tasks)), "#d97706")
    add("with_attachments", "سجلات لها مرفقات", "records", recs(lambda k, r, wf: len(r.attachments) > 0), "#475569")

    # ---------- رسوم بيانية: كل شريحة تحمل عناصرها
    charts: dict[str, list] = {}
    month: dict[str, dict[str, list]] = defaultdict(lambda: {"وارد": [], "صادر": []})
    by_origin: dict[str, list] = defaultdict(list)
    by_recipient: dict[str, list] = defaultdict(list)
    for k, r, wf in entries:
        month[f"{r.date:%Y-%m}"][r.type].append(_item(k, r))
        if r.type == "وارد" and r.party:
            by_origin[r.party].append(_item(k, r))
        elif r.type == "صادر" and r.party:
            for name in (wf.recipients or [r.party]):            # كل جهة مستلمة تُحسب (الصادر لعدة جهات)
                by_recipient[name].append(_item(k, r))
    months = sorted(month)[-12:]
    charts["monthly"] = [{"label": f"{m[5:]}/{m[:4]}", "series": [("وارد", "#0f766e", len(month[m]["وارد"]), month[m]["وارد"]),
                                                                  ("صادر", "#6d28d9", len(month[m]["صادر"]), month[m]["صادر"])]} for m in months]
    for key, src in (("origin", by_origin), ("recipient", by_recipient)):
        top = sorted(src.items(), key=lambda kv: -len(kv[1]))[:8]
        charts[key] = [{"label": name, "series": [("سجلات", "#1d4ed8", len(items), items)]} for name, items in top]
    for key, ttype in (("branch", "branch"), ("department", "department"), ("person", "person")):
        groups: dict[str, dict[str, list]] = defaultdict(lambda: {"done": [], "pending": []})
        for k, r, t in tasks:
            if t["target_type"] == ttype:
                groups[t["name"]]["done" if t["status"] == "completed" else "pending"].append(_task_item(k, r, t))
        top = sorted(groups.items(), key=lambda kv: -sum(len(v) for v in kv[1].values()))[:10]
        charts[key] = [{"label": n, "series": [("تم", "#15803d", len(g["done"]), g["done"]),
                                               ("بانتظار", "#d97706", len(g["pending"]), g["pending"])]} for n, g in top]
    return {"indicators": ind, "charts": charts, "generated_at": clock.now()}


def _pending_rows(entries: list, f: Filters) -> list[dict]:
    """كل ما هو مطلوب ولم يكتمل: ردود (لكل مسؤول عن الرد)، عرض على فروع/أقسام/ضباط، وعرض لم يُسند. الأخطر أولًا."""
    rows: list[dict] = []
    filtered_targets = bool(_target_filters(f))
    for kind, r, wf in entries:
        if wf.resp_tasks:
            rows += [_task_item(kind, r, t) for t in wf.resp_tasks if t["eval"].active and _task_allowed(f, t)]
        elif wf.response.active and not filtered_targets:
            row = _response_item(kind, r, wf.response)
            row["target"] = "لم يُحدَّد المسؤول عن الرد"
            rows.append(row)
        for t in wf.tasks:
            if t["eval"].active and _task_allowed(f, t):
                rows.append(_task_item(kind, r, t))
        if r.type == "وارد" and r.presentation_required and not wf.tasks and not filtered_targets:
            rows.append(_item(kind, r, category="العرض لم يُسند", state=MISSING, state_label="❓ لم يُسند لأحد", purpose="present",
                              since=r.received_at or r.created_at))
    now = clock.now()
    for x in rows:                      # مدة الانتظار منذ الإسناد/الاستلام
        x["overdue"] = workflow.fmt_duration(now - x["since"]) if x["since"] else ""
    rows.sort(key=lambda x: (x["state"] != MISSING, x["since"] or datetime.max))     # «لم يُسند» أولًا ثم الأقدم انتظارًا
    return rows


def _done_item(kind: str, r, t: dict) -> dict:
    verb = "رد من" if t.get("purpose") == "response" else "عرض على"
    if t.get("reply_number"):
        how = f"بالصادر رقم {t['reply_number']}"
    elif t.get("purpose") == "response":
        how = f"بدون صادر ({t['notes']})" if t.get("notes") else "بدون صادر"
    else:
        how = ""
    return _item(kind, r, target=f"{t['target_label']}: {t['name']}", category=f"{verb} {t['target_label']}",
                 state="done", state_label="✔ أُنجزت", since=t["completed_at"], task_id=t["id"],
                 target_type=t["target_type"], target_id=t["target_id"], task_status=t["status"],
                 purpose=t.get("purpose", "present"), completed_at=t["completed_at"], completed_by=t["completed_by"], how=how)


def _done_rows(entries: list, f: Filters) -> list[dict]:
    """المهام التي انتهت فعلًا (رد أو عرض أو استكمال إجراء) وسُجّلت منجزة. تبقى هنا للمراجعة، الأحدث إنجازًا أولًا."""
    rows: list[dict] = []
    filtered_targets = bool(_target_filters(f))
    for kind, r, wf in entries:
        for t in list(wf.resp_tasks) + list(wf.tasks):
            if t["status"] == "completed" and _task_allowed(f, t):
                rows.append(_done_item(kind, r, t))
        if (r.type == "وارد" and r.response_required and not wf.resp_tasks and not filtered_targets
                and r.response_status in ("issued", "closed")):          # رد سُجّل بدون تحديد مسؤول عن الرد
            rows.append(_item(kind, r, category="الرد", state="done", state_label="✔ أُنجزت", purpose="response",
                              completed_at=None, completed_by="", how=""))
    rows.sort(key=lambda x: x["completed_at"] or datetime.min, reverse=True)
    return rows


def pending_actions(f: Filters, category: str = "") -> list[dict]:
    require("view")
    f = replace(f, followup_only=True)
    rows = _pending_rows(_entries(f), f)
    return [x for x in rows if _category_match(x, category)] if category else rows


def follow_up(f: Filters, honor_view_as: bool = False) -> tuple[list[dict], list[dict]]:
    """مركز المتابعة بتبويباته: (البنود المفتوحة، المهام المنجزة) من مرور واحد على السجلات.
    honor_view_as=True (شاشة مركز المتابعة فقط): لو اختار المدير «عرض حساب شخص» فالقصر بنطاق ذلك الحساب في الاستعلام وفي التصفية معًا."""
    require("view")
    f = replace(f, view_as=honor_view_as, followup_only=True)
    entries = _entries(f)
    pending, done = _pending_rows(entries, f), _done_rows(entries, f)
    from . import viewscope
    related = viewscope.related_for_current(honor_view_as)           # نطاق العرض الموحّد: None = كل البيانات
    if related is not None:
        keep = lambda r: r["record_id"] in related.get(r["kind"], ())             # noqa: E731
        pending, done = [r for r in pending if keep(r)], [r for r in done if keep(r)]
    return pending, done


def _category_match(x: dict, category: str) -> bool:
    c = x["category"]
    return {"response": c == "الرد" or c.startswith("رد من"), "branch": c == "عرض على فرع",
            "department": c == "عرض على قسم", "person": c == "عرض على ضابط", "unassigned": c == "العرض لم يُسند",
            "overdue": x["state"] == OVERDUE, "missing": x["state"] == MISSING}.get(category, True)


# ---------------------------------------------------------------- تصدير Excel
def _fmt_dt(d) -> str:
    return d.strftime("%d/%m/%Y %H:%M") if isinstance(d, datetime) else (d.strftime("%d/%m/%Y") if d else "")


def _write(path: Path, sheets: dict[str, pd.DataFrame], hyperlinks: dict | None = None) -> None:
    """ملف Excel من اليمين لليسار، برأس مميز وأعمدة مناسبة، والتاريخ نصًا ثابتًا (لا يتأثر بإعدادات الجهاز)."""
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    with _pd().ExcelWriter(path, engine="openpyxl") as writer:
        for name, df in sheets.items():
            safe_df = df.copy()
            for col in safe_df.columns:
                safe_df[col] = safe_df[col].map(textutil.sanitize_spreadsheet_cell)
            safe_df.to_excel(writer, sheet_name=name[:31], index=False)
            ws = writer.sheets[name[:31]]
            ws.sheet_view.rightToLeft = True
            ws.freeze_panes = "A2"
            from . import services as _sv
            font_name = _sv.get_app_font()
            body_font = Font(name=font_name, size=11)
            for i, col in enumerate(df.columns, 1):
                width = max([len(str(col))] + [len(str(v)) for v in safe_df[col].head(200)]) + 3
                ws.column_dimensions[get_column_letter(i)].width = min(width, 60)
                head = ws.cell(row=1, column=i)
                head.font, head.fill = Font(name=font_name, bold=True, color="FFFFFF"), PatternFill("solid", fgColor="14284B")
                head.alignment = Alignment(horizontal="center")
                for row in range(2, ws.max_row + 1):
                    ws.cell(row=row, column=i).font = body_font
                if hyperlinks and col in hyperlinks.get(name, []):      # روابط قابلة للضغط في Excel
                    raw_col = list(df[col])
                    for row in range(2, ws.max_row + 1):
                        cell = ws.cell(row=row, column=i)
                        v = str(raw_col[row - 2] or "") if row - 2 < len(raw_col) else ""
                        if v:
                            cell.hyperlink = v if v.lower().startswith(("http://", "https://")) else "file:///" + v.replace("\\", "/")
                            cell.font = Font(name=font_name, color="0563C1", underline="single")
                if str(col) in ("أسماء المرفقات", "روابط المرفقات", "روابط مرفقات الصادر", "التوزيعة", "المسؤول عن الرد"):
                    for row in range(2, ws.max_row + 1):
                        ws.cell(row=row, column=i).alignment = Alignment(wrap_text=True, vertical="top")


def _unique_path(prefix: str) -> Path:
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    path = EXPORT_DIR / f"{prefix}_{date.today():%Y-%m-%d}.xlsx"
    if path.exists():
        path = EXPORT_DIR / f"{prefix}_{clock.now():%Y-%m-%d_%H%M%S}.xlsx"
    return path


def _audit_export(kind: str, count: int, path: Path) -> None:
    from . import services
    with Session() as s, s.begin():
        services._audit(s, "export", kind, None, {"عدد السجلات": count, "الملف": path.name})


def _describe_filters(f: Filters) -> str:
    parts = []
    if f.text:
        parts.append(f"بحث: {f.text}")
    if f.ctype:
        parts.append(f"النوع: {f.ctype}")
    if f.seen:
        parts.append("الاطلاع: " + {"unseen": "الجديد (لم يشاهده القائد)", "seen": "Seen by CO"}[f.seen])
    for label, v in (("من تاريخ", f.date_from), ("إلى تاريخ", f.date_to), ("استلام من", f.received_from),
                     ("استلام إلى", f.received_to)):
        if v:
            parts.append(f"{label}: {v:%d/%m/%Y}")
    if f.response_required is not None:
        parts.append("تحتاج رد" if f.response_required else "لا تحتاج رد")
    if f.response_status:
        parts.append(f"حالة الرد: {f.response_status}")
    if f.presentation_state:
        parts.append(f"حالة العرض: {f.presentation_state}")
    ids = [("فرع", Branch, f.branch_id), ("قسم", Department, f.department_id), ("ضابط", Person, f.person_id),
           ("عمل إضافي", Position, f.position_id),
           ("الجهة الوارد منها", Entity, f.origin_entity_id), ("الجهة الوارد إليها", Entity, f.intended_entity_id),
           ("الجهة الصادر إليها", Entity, f.outgoing_entity_id)]
    with Session() as s:
        for label, model, v in ids:
            if v:
                obj = s.get(model, v)
                parts.append(f"{label}: {obj.name if obj else v}")
    if f.scoped:
        from . import viewscope
        if viewscope.get_mode() == viewscope.MINE:
            parts.append("النطاق: ما يخص حسابي فقط")
    return " | ".join(parts) or "بدون فلاتر (كل السجلات)"


def export_records(f: Filters, kind: str, sort: str = "date_desc") -> Path:
    """يصدّر كل نتائج الفلاتر الحالية (وليس الصفحة المعروضة فقط) بكل البيانات في عدة أوراق."""
    require("export")
    res = search_records(f, kind, sort, limit=None)
    return export_rows(res.rows, kind, res.wf, f)


FIXED_DISTRIBUTION = "القائد، ض.أ، ض.ع"


def export_rows(rows: list, kind: str, wf: dict | None = None, filters: Filters | None = None) -> Path:
    """مصنف Excel كامل: «ملخص» + «السجلات» (كل البيانات) + «المرفقات» (روابط قابلة للضغط) + «المراسلات المرتبطة» +
    «التوزيعة» + «مهام العرض والرد»."""
    me = require("export")
    spec = _spec(kind)
    one, R, A, fk = spec["one"], spec["record"], spec["attachment"], spec["fk"]
    with Session() as s:
        if wf is None:
            wf = load_workflow(s, kind, rows)
        names = {e.id: e.name for e in s.scalars(select(Entity))}
        link_ids = {li["id"] for r in rows for li in wf[r.id].link_items}
        linked = {o.id: o for o in s.scalars(select(R).where(R.id.in_(link_ids)).options(selectinload(R.attachments)))} if link_ids else {}
    main, atts, pairs, dist, tasks = [], [], [], [], []
    for r in rows:
        w = wf[r.id]
        inc = r.type == "وارد"
        done = sum(1 for t in w.tasks if t["status"] == "completed")
        links_txt = "، ".join(f"{li['type']} {li['number']}" for li in w.link_items)
        att_names = "\n".join(a.file_name for a in r.attachments)
        att_links = "\n".join(astore.display(a) for a in r.attachments)
        dist_names = "، ".join([FIXED_DISTRIBUTION] + w.targets.get("branch", []) + w.targets.get("department", [])
                               + w.targets.get("person", []) + w.targets.get("position", []))
        main.append({f"نوع ال{one}": r.type, f"رقم ال{one}": r.number, f"تاريخ ال{one}": _fmt_dt(r.date),
                     f"تاريخ استلام ال{one}": (_fmt_dt(r.received_at.date()) + (f" {r.received_time:%H:%M}" if r.received_time else "")) if (inc and r.received_at) else "",
                     "العنوان": r.title, "الملاحظات": r.notes,
                     "الجهة الوارد منها": r.party if inc else "",
                     "الجهة الوارد إليها": w.directed if inc else "",
                     "الجهة الصادر إليها": r.party if not inc else "",
                     "التوزيعة": dist_names,
                     "حالة الاطلاع": ("✔ Seen by CO" if r.seen_by_co else "جديدة"), "تاريخ الاطلاع": _fmt_dt(r.seen_at),
                     "علّمها": r.seen_by,
                     "يحتاج رد": ("نعم" if r.response_required else "لا") if inc else "",
                     "موقف الرد": ("✔ تم الرد" if w.response.state == COMPLETED else ("⏳ بانتظار الرد" if r.response_required else "—")) if inc else "",
                     "المسؤول عن الرد": w.responsible_with_replies if inc and r.response_required else "",
                     "العرض (تم/إجمالي)": f"{done}/{len(w.tasks)}" if inc and w.tasks else "",
                     "عدد المرفقات": len(r.attachments), "أسماء المرفقات": att_names, "روابط المرفقات": att_links,
                     "المراسلات المرتبطة": links_txt, "تاريخ الإنشاء": _fmt_dt(r.created_at), "آخر تعديل": _fmt_dt(r.updated_at)})
        for a in r.attachments:
            atts.append({"الوحدة": one, "النوع": r.type, "الرقم": r.number, "العنوان": r.title,
                         "اسم المرفق": a.file_name, "الرابط / المسار": astore.display(a)})
        for li in w.link_items:
            o = linked.get(li["id"])
            if o is None or (inc and o.type != "صادر") or (not inc and o.type != "وارد"):
                continue
            inc_rec, out_rec = (r, o) if inc else (o, r)
            pairs.append({"رقم الوارد": inc_rec.number, "تاريخ الوارد": _fmt_dt(inc_rec.date), "عنوان الوارد": inc_rec.title,
                          "رقم الصادر": out_rec.number, "تاريخ الصادر": _fmt_dt(out_rec.date), "عنوان الصادر": out_rec.title,
                          "روابط مرفقات الصادر": "\n".join(astore.display(a) for a in out_rec.attachments)})
        electronic = w.targets.get("electronic", set())
        for label, key in (("فرع", "branch"), ("قسم", "department"), ("ضابط", "person"), ("عمل إضافي", "position")):
            for name in w.targets.get(key, []):
                dist.append({"الرقم": r.number, "العنوان": r.title, "النوع": label, "الاسم": name,
                             "نوع التوزيع": "إلكتروني" if (key, name) in electronic else "ورقي"})
        for name in FIXED_DISTRIBUTION.split("، "):
            dist.append({"الرقم": r.number, "العنوان": r.title, "النوع": "ثابت", "الاسم": name, "نوع التوزيع": "ورقي"})
        for purpose, group in (("عرض", w.tasks), ("رد", w.resp_tasks)):
            for t in group:
                tasks.append({"الرقم": r.number, "العنوان": r.title, "المهمة": purpose, "الجهة": t["target_label"],
                              "الاسم": t["name"], "الحالة": "✔ تم" if t["status"] == "completed" else "⏳ بانتظار",
                              "رقم الصادر": t.get("reply_number", ""), "بدون صادر (طريقة الرد)": t.get("notes", ""),
                              "تاريخ الإسناد": _fmt_dt(t["assigned_at"]), "تاريخ الإنجاز": _fmt_dt(t["completed_at"]),
                              "اعتمده": t["completed_by"]})
    unseen = sum(1 for r in rows if not r.seen_by_co)
    summary = _pd().DataFrame([
        {"البند": "الوحدة", "القيمة": spec["many"]}, {"البند": "تاريخ التصدير", "القيمة": clock.now().strftime("%d/%m/%Y %H:%M")},
        {"البند": "المستخدم", "القيمة": me.username}, {"البند": "الفلاتر المطبّقة", "القيمة": _describe_filters(filters or Filters())},
        {"البند": "عدد السجلات", "القيمة": len(rows)}, {"البند": "الجديد (لم يشاهده القائد)", "القيمة": unseen},
        {"البند": "Seen by CO", "القيمة": len(rows) - unseen},
        {"البند": "واردات تحتاج رد", "القيمة": sum(1 for r in rows if r.type == "وارد" and r.response_required)},
        {"البند": "تم الرد عليها", "القيمة": sum(1 for r in rows if r.type == "وارد" and r.response_required and wf[r.id].response.state == COMPLETED)},
        {"البند": "عدد المرفقات", "القيمة": len(atts)}])
    sheets = {"ملخص": summary, spec["many"]: _pd().DataFrame(main)}
    for name, data in (("المرفقات", atts), ("المراسلات المرتبطة", pairs), ("التوزيعة", dist), ("مهام العرض والرد", tasks)):
        if data:
            sheets[name] = _pd().DataFrame(data)
    path = _unique_path("correspondence_export" if kind == "correspondence" else "signals_export")
    _write(path, sheets, hyperlinks={"المرفقات": ["الرابط / المسار"]})
    _audit_export(kind, len(rows), path)
    return path


def export_audit(rows: list, labels: dict, formatter) -> Path:
    """تصدير سجل الأحداث (المعروض بعد الفلاتر) إلى Excel."""
    require("view_audit")
    require("export")
    df = _pd().DataFrame([{"الوقت": a.timestamp.strftime("%d/%m/%Y %H:%M:%S"), "المستخدم": a.username or "—",
                        "الحدث": labels.get(a.action, a.action), "النوع": a.entity, "رقم السجل": a.entity_id or "",
                        "التفاصيل": formatter(a.details)} for a in rows])
    path = _unique_path("event_log")
    _write(path, {"سجل الأحداث": df})
    _audit_export("audit", len(rows), path)
    return path


def export_items(items: list[dict], title: str = "تقرير") -> Path:
    """تصدير قائمة (مركز المتابعة أو تفاصيل مؤشر في اللوحة)."""
    require("export")
    names = {"correspondence": "مكاتبة", "signal": "إشارة"}
    df = _pd().DataFrame([{"الوحدة": names[i["kind"]], "النوع": i["type"], "الرقم": i["number"], "التاريخ": _fmt_dt(i["date"]),
                        "العنوان": i["title"], "الجهة": i["party"], "القسم": i["department"], "البند": i["category"],
                        "المعروض عليه": i["target"], "الحالة": i["state_label"], "منذ": _fmt_dt(i["since"]),
                        "مدة الانتظار": i["overdue"]} for i in items])
    path = _unique_path("report")
    _write(path, {title[:31]: df})
    _audit_export("report", len(items), path)
    return path


def export_done_items(items: list[dict]) -> Path:
    """تصدير «مهام أنجزت» من مركز المتابعة."""
    require("export")
    names = {"correspondence": "مكاتبة", "signal": "إشارة"}
    df = _pd().DataFrame([{"الوحدة": names[i["kind"]], "النوع": i["type"], "الرقم": i["number"], "التاريخ": _fmt_dt(i["date"]),
                        "العنوان": i["title"], "الجهة": i["party"], "البند": i["category"], "المسؤول": i["target"],
                        "كيفية الإنجاز": i.get("how", ""), "تاريخ الإنجاز": _fmt_dt(i.get("completed_at")),
                        "بواسطة": i.get("completed_by", "")} for i in items])
    path = _unique_path("report")
    _write(path, {"مهام أنجزت": df})
    _audit_export("report", len(items), path)
    return path


def export_dashboard(dash: dict) -> Path:
    require("export")
    summary = [{"المجموعة": "سجلات" if v["group"] == "records" else "مهام عرض", "المؤشر": v["label"], "العدد": len(v["items"])}
               for v in dash["indicators"].values()]
    path = _unique_path("dashboard")
    _write(path, {"ملخص اللوحة": _pd().DataFrame(summary)})
    _audit_export("dashboard", len(summary), path)
    return path
