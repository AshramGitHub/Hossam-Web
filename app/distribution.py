"""التوزيع الإلكتروني: صندوق «توزيعاتي»، فتح المرفق من داخل البرنامج، وتأكيد الاطلاع بالشخص الفعلي.
- التفويض في هذه الطبقة (وليس بإخفاء الأزرار): نطاق الحساب من ربطه بفرد/فرع (dist_rules.build_scope). لا استثناء للمدير: لا يؤكد نيابة عن أحد.
- لا يُفعَّل التأكيد إلا بعد أن يفتح الحساب نفسه مرفق السجل من داخل البرنامج (حدث opened)، ويُسجَّل من أكد فعلًا ومتى.
- سجل الأحداث للإضافة فقط (حارس الجلسة في database + تريغر UPDATE)."""
from __future__ import annotations

import logging
from collections import defaultdict

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError

from . import clock, dist_rules, security
from . import services as _services
from .database import (Branch, Department, DistributionEvent, Person, Position, PositionPerson, RecordTarget, RecordTargetLog, Session, User)
from .security import AppError, PermissionDenied, require
from .services import _audit, _open_target, _spec

log = logging.getLogger(__name__)
_NAME_MODELS = {"branch": Branch, "department": Department, "person": Person, "position": Position}
_SESSION_OPENED_ATTS: dict[tuple[int, str, int], set[int]] = {}


def has_pending_mine(kind: str, record_id: int) -> bool:
    """هل للحساب الحالي توزيعة إلكترونية معلّقة (غير مؤكَّدة) على هذا السجل، وخارج وضع «عرض حساب شخص»؟"""
    me = security.current()
    if me is None or not (me.person_id or me.branch_id):
        return False
    try:
        with Session() as s:
            user = s.get(User, me.id)
            if user is None or not user.is_active or viewscope_active(s, me):
                return False
            mine = _mine_on_record(s, user, kind, record_id)
            if not mine:
                return False
            done = set(s.scalars(select(DistributionEvent.token).where(
                DistributionEvent.token.in_([t.dist_token for t in mine]),
                DistributionEvent.event == "confirmed")))
            return any(t.dist_token not in done for t in mine)
    except Exception:                                    # noqa: BLE001
        return False


def note_attachment_opened_ui(kind: str, record_id: int, attachment_id: int) -> dict | None:
    """تُستدعى من الواجهة بعد فتح مرفق واحد من السجل: تتتبّع المرفقات التي فتحها هذا الحساب، وعندما تُفتح **جميع** مرفقات السجل
    تؤكّد الاطلاع تلقائيًا على توزيعاته المعلّقة. ترجع None لو لا توجد توزيعة معلّقة للحساب على هذا السجل."""
    me = security.current()
    if me is None or not (me.person_id or me.branch_id):
        return None
    spec = _spec(kind)
    A, fk = spec["attachment"], spec["fk"]
    with Session() as s:
        user = s.get(User, me.id)
        if user is None or not user.is_active or viewscope_active(s, me):
            return None
        mine = _mine_on_record(s, user, kind, record_id)
        if not mine:
            return None
        done = set(s.scalars(select(DistributionEvent.token).where(
            DistributionEvent.token.in_([t.dist_token for t in mine]),
            DistributionEvent.event == "confirmed")))
        pending = [(t.target_type, t.target_id) for t in mine if t.dist_token not in done]
        if not pending:
            return None
        all_ids = set(s.scalars(select(A.id).where(getattr(A, fk) == record_id)).all())
        if not all_ids:
            return None
        uid = user.id
    key = (uid, kind, record_id)
    opened = _SESSION_OPENED_ATTS.setdefault(key, set())
    if attachment_id in all_ids:
        opened.add(attachment_id)
    remaining = all_ids - opened
    if remaining:
        return {"confirmed": [], "opened_count": len(opened & all_ids), "total_count": len(all_ids), "remaining": len(remaining)}
    confirmed = []
    for tt, tid in pending:
        try:
            confirm_distribution(kind, record_id, tt, tid)
        except AppError:
            continue
        with Session() as s:
            obj = s.get(_NAME_MODELS[tt], tid)
            confirmed.append(getattr(obj, "label", None) or (obj.name if obj else "(محذوف)"))
    _SESSION_OPENED_ATTS.pop(key, None)
    return {"confirmed": confirmed, "opened_count": len(all_ids), "total_count": len(all_ids), "remaining": 0}


def opened_attachment_ids_ui(kind: str, record_id: int) -> set[int]:
    """معرّفات المرفقات التي فتحها الحساب الحالي في هذه الجلسة لهذا السجل (لتمييزها في نافذة اختيار المرفقات)."""
    me = security.current()
    if me is None:
        return set()
    return set(_SESSION_OPENED_ATTS.get((me.id, kind, record_id), ()))


def _actor(s, me) -> User:
    """صف المستخدم الحالي من القاعدة (فعّال). يمنع الاستمرار بحساب عُطّل أثناء الجلسة."""
    user = s.get(User, me.id)
    if user is None or not user.is_active:
        raise PermissionDenied("الحساب غير مفعّل.")
    return user


def _scope(s, user: User) -> frozenset:
    """الأهداف التي يحق لهذا الحساب التصرف فيها. الفرد المعطّل لا صلاحية له. الأعمال = التعيينات المفتوحة الحالية فقط."""
    person_id, held = None, []
    if user.person_id:
        person = s.get(Person, user.person_id)
        if person is not None and person.is_active:
            person_id = person.id
            held = list(s.scalars(select(PositionPerson.position_id).where(
                PositionPerson.person_id == person.id, PositionPerson.valid_to.is_(None))))
    departments = list(s.scalars(select(Department.id).where(Department.branch_id == user.branch_id))) if user.branch_id else []
    return dist_rules.build_scope(person_id, user.branch_id, held, departments)


def _visible_scope(s, me, honor_view_as: bool = False) -> frozenset | None:
    """نطاق ما يراه الحساب من التوزيعات بحسب «نطاق العرض» المحفوظ للحساب (viewscope): None = كل البيانات، وإلا نطاق ربطه بالفرد والفرع
    والأعمال الإضافية (لكل الأدوار). رؤية فقط: التأكيد والتصرف يبقيان على `_scope` (نطاق الحساب الفعلي). يُطبَّق في الاستعلامات نفسها."""
    from . import viewscope
    return viewscope.visible_scope(s, me, honor_view_as)


def _actor_name(s, user: User) -> str:
    """اسم الشخص الفعلي: حساب الفرد باسم الفرد، وإلا الاسم الكامل أو اسم المستخدم."""
    if user.person_id:
        person = s.get(Person, user.person_id)
        if person is not None:
            return person.label
    return user.full_name or user.username


def _record_targets(s, kind: str, record_id: int) -> list[RecordTarget]:
    return list(s.scalars(select(RecordTarget).where(
        RecordTarget.kind == kind, RecordTarget.record_id == record_id, RecordTarget.electronic.is_(True),
        RecordTarget.dist_token != "")).all())


def _mine_on_record(s, user: User, kind: str, record_id: int) -> list[RecordTarget]:
    scope = _scope(s, user)
    return [t for t in _record_targets(s, kind, record_id) if dist_rules.in_scope(scope, t.target_type, t.target_id)]


def _event(s, user: User, t: RecordTarget, kind: str, attachment_name: str = "") -> DistributionEvent:
    return DistributionEvent(token=t.dist_token, kind=t.kind, record_id=t.record_id, target_type=t.target_type,
                             target_id=t.target_id, event=kind, user_id=user.id, username=user.username,
                             actor_name=_actor_name(s, user), person_id=user.person_id, branch_id=user.branch_id,
                             attachment_name=(attachment_name or "")[:300], at=clock.now())


def note_open(kind: str, record_id: int, attachment_name: str = "") -> None:
    """يُستدعى من services.note_opened بعد نجاح فتح مرفق من داخل البرنامج: يسجّل «فتح المرفق» لكل توزيعة إلكترونية
    موجهة لهذا الحساب على السجل (مرة لكل توزيعة وحساب). لا يعطّل الفتح عند أي خطأ (والتأكيد حينها يبقى ممنوعًا)."""
    me = security.current()
    if me is None or not (me.person_id or me.branch_id):
        return
    try:
        with Session() as s, s.begin():
            user = s.get(User, me.id)
            if user is None or not user.is_active:
                return
            for t in _mine_on_record(s, user, kind, record_id):
                done = s.scalars(select(DistributionEvent.id).where(
                    DistributionEvent.token == t.dist_token, DistributionEvent.event == "opened",
                    DistributionEvent.user_id == user.id)).first()
                if done is None:
                    s.add(_event(s, user, t, "opened", attachment_name))
    except Exception:                                    # noqa: BLE001
        log.exception("تعذّر تسجيل فتح مرفق التوزيعة")


def record_attachments(kind: str, record_id: int) -> list[dict]:
    """مرفقات السجل لمن وُجّهت إليه توزيعة إلكترونية عليه (للاختيار قبل الفتح). غير المصرّح: PermissionDenied."""
    me = require("distribution_receive")
    spec = _spec(kind)
    A, fk = spec["attachment"], spec["fk"]
    with Session() as s:
        user = _actor(s, me)
        if not _mine_on_record(s, user, kind, record_id):
            raise PermissionDenied("هذا السجل غير موجَّه إليك إلكترونيًا.")
        return [{"id": a.id, "name": a.file_name} for a in s.scalars(select(A).where(getattr(A, fk) == record_id).order_by(A.id))]


def open_distribution_attachment(kind: str, record_id: int, attachment_id: int) -> None:
    """فتح مرفق من «توزيعاتي»: يتحقق أن السجل موجَّه لهذا الحساب إلكترونيًا ثم يفتحه ويسجّل الفتح."""
    me = require("distribution_receive")
    spec = _spec(kind)
    with Session() as s:
        user = _actor(s, me)
        if not _mine_on_record(s, user, kind, record_id):
            raise PermissionDenied("هذا السجل غير موجَّه إليك إلكترونيًا.")
        att = s.get(spec["attachment"], attachment_id)
        if att is None or getattr(att, spec["fk"]) != record_id:
            raise AppError("المرفق غير موجود.")
    _open_target(att)


def open_and_confirm(kind: str, record_id: int) -> dict:
    """ضغطة واحدة على كارت التوزيع: يفتح **جميع** مرفقات السجل، وإن نجح فتحها كلها فقط يسجَّل الاطلاع تلقائيًا لهذا الحساب
    على كل مستلم له في السجل لم يُؤكَّد بعد. لا يسجَّل شيء لو لا يوجد مرفق أو فشل فتح أي مرفق (الاستثناء يخرج قبل التأكيد).
    لا تأكيد نيابةً عن غيره، ولا في وضع «عرض حساب شخص».
    يرجع {"opened": أسماء المرفقات، "opened_count": عددها، "confirmed": [أسماء المستلمين التي أُكِّدت الآن]، "already": True لو كان كله مؤكَّدًا من قبل}."""
    me = require("distribution_receive")
    spec = _spec(kind)
    A, fk = spec["attachment"], spec["fk"]
    with Session() as s:
        user = _actor(s, me)
        if viewscope_active(s, me):
            raise AppError("وضع «عرض حساب شخص» للمشاهدة فقط: لا يُسجَّل اطلاع.")
        mine = _mine_on_record(s, user, kind, record_id)
        if not mine:
            raise PermissionDenied("هذا السجل غير موجَّه إليك إلكترونيًا.")
        atts = list(s.scalars(select(A).where(getattr(A, fk) == record_id).order_by(A.id)).all())
        if not atts:
            raise AppError(dist_rules.MESSAGES[dist_rules.NO_ATTACHMENT])
        done_tokens = set(s.scalars(select(DistributionEvent.token).where(
            DistributionEvent.token.in_([t.dist_token for t in mine]), DistributionEvent.event == "confirmed")))
        pending = [(t.target_type, t.target_id) for t in mine if t.dist_token not in done_tokens]
        names = [a.file_name for a in atts]
    # فتح كل مرفقات السجل؛ لو تعذّر فتح أي مرفق يخرج الاستثناء قبل تأكيد الاطلاع
    for att in atts:
        _open_target(att)
    confirmed = []
    for tt, tid in pending:
        try:
            confirm_distribution(kind, record_id, tt, tid)
        except AppError:                      # أُكِّد للتو من حساب آخر (نفس الفرع/العمل الإضافي): المتابعة مكتملة بأي حال
            continue
        with Session() as s:
            obj = s.get(_NAME_MODELS[tt], tid)
            confirmed.append(getattr(obj, "label", None) or (obj.name if obj else "(محذوف)"))
    _SESSION_OPENED_ATTS.pop((me.id, kind, record_id), None)
    return {"opened": names[0] if len(names) == 1 else "، ".join(names), "opened_count": len(names),
            "confirmed": confirmed, "already": not pending}


def confirm_distribution(kind: str, record_id: int, target_type: str, target_id: int) -> dict:
    """تأكيد الاطلاع على هدف توزيعة إلكترونية. شروطه (dist_rules.confirm_block_reason): مصرّح له، لم يُؤكَّد من قبل،
    وهو نفسه فتح المرفق من داخل البرنامج، وللسجل مرفق. يُسجَّل الشخص الفعلي ووقت التأكيد."""
    me = require("distribution_receive")
    spec = _spec(kind)
    A, fk = spec["attachment"], spec["fk"]
    with Session() as s, s.begin():
        if viewscope_active(s, me):
            raise AppError("وضع «عرض حساب شخص» للقراءة فقط؛ لا يمكن تأكيد الاطلاع أثناءه.")
        user = _actor(s, me)
        t = s.scalars(select(RecordTarget).where(
            RecordTarget.kind == kind, RecordTarget.record_id == record_id, RecordTarget.target_type == target_type,
            RecordTarget.target_id == target_id, RecordTarget.electronic.is_(True), RecordTarget.dist_token != "")).first()
        record = s.get(spec["record"], record_id)
        if t is None or record is None or record.is_deleted:
            raise AppError("هذه التوزيعة غير موجودة أو ليست إلكترونية.")
        events = list(s.scalars(select(DistributionEvent).where(DistributionEvent.token == t.dist_token)).all())
        confirmed = next((e for e in events if e.event == "confirmed"), None)
        opened_by_me = any(e.event == "opened" and e.user_id == user.id for e in events)
        has_files = bool(s.scalar(select(func.count()).select_from(A).where(getattr(A, fk) == record_id)))
        reason = dist_rules.confirm_block_reason(dist_rules.in_scope(_scope(s, user), target_type, target_id),
                                                 confirmed is not None, opened_by_me, has_files)
        if reason == dist_rules.UNAUTHORIZED:
            raise PermissionDenied(dist_rules.MESSAGES[reason])
        if reason:
            raise AppError(dist_rules.MESSAGES[reason].format(by=confirmed.actor_name if confirmed else ""))
        ev = _event(s, user, t, "confirmed")
        s.add(ev)
        try:
            s.flush()
        except IntegrityError:                          # تأكيد متزامن من حساب آخر لنفس التوزيعة (فهرس التأكيد الفريد)
            raise AppError("تم تأكيد الاطلاع على هذه التوزيعة للتو من حساب آخر.") from None
        name = s.get(_NAME_MODELS[target_type], target_id)
        _audit(s, "distribution_confirm", kind, record_id,
               {"الرقم": record.number, dist_rules.TARGET_LABELS[target_type]: name.name if name else "(محذوف)", "أكّد": ev.actor_name})
        return {"event_id": ev.id, "by": ev.actor_name, "at": ev.at}


def my_distributions(status: str = "") -> list[dict]:
    """صندوق «توزيعاتي»: توزيعات الحساب الإلكترونية (الأحدث أولًا) بحالتها. status: "" الكل | pending غير المؤكدة | confirmed المؤكدة.
    can_confirm = مصرّح، لم يؤكَّد، وفتح هذا الحساب المرفق، وللسجل مرفق. استعلامات ثابتة العدد (لا N+1)."""
    me = require("distribution_receive")
    with Session() as s:
        user = _actor(s, me)
        scope = _scope(s, user)
        if not scope:
            return []
        by_type: dict[str, list[int]] = defaultdict(list)
        for tt, tid in scope:
            by_type[tt].append(tid)
        targets = list(s.scalars(select(RecordTarget).where(
            RecordTarget.electronic.is_(True), RecordTarget.dist_token != "",
            or_(*[and_(RecordTarget.target_type == tt, RecordTarget.target_id.in_(ids)) for tt, ids in by_type.items()]))).all())
        if not targets:
            return []
        tokens = [t.dist_token for t in targets]
        events: dict[str, list[DistributionEvent]] = defaultdict(list)
        for i in range(0, len(tokens), 500):
            for e in s.scalars(select(DistributionEvent).where(DistributionEvent.token.in_(tokens[i:i + 500])).order_by(DistributionEvent.id)):
                events[e.token].append(e)
        names = {tt: {o.id: getattr(o, "label", o.name) for o in s.scalars(select(model))} for tt, model in _NAME_MODELS.items()}
        records: dict[tuple[str, int], object] = {}
        has_files: dict[tuple[str, int], bool] = {}
        for kind in {t.kind for t in targets}:
            spec = _spec(kind)
            ids = {t.record_id for t in targets if t.kind == kind}
            for r in s.scalars(select(spec["record"]).where(spec["record"].id.in_(ids), spec["record"].is_deleted.is_(False))):
                records[(kind, r.id)] = r
            A, fk = spec["attachment"], spec["fk"]
            for rid, n in s.execute(select(getattr(A, fk), func.count()).where(getattr(A, fk).in_(ids)).group_by(getattr(A, fk))):
                has_files[(kind, rid)] = n > 0
        out = []
        for t in targets:
            r = records.get((t.kind, t.record_id))
            if r is None:
                continue
            evs = events.get(t.dist_token, [])
            state = dist_rules.target_status(e.event for e in evs)
            if (status == "pending" and state == dist_rules.CONFIRMED) or (status == "confirmed" and state != dist_rules.CONFIRMED):
                continue
            conf = next((e for e in evs if e.event == "confirmed"), None)
            mine = next((e for e in evs if e.event == "opened" and e.user_id == user.id), None)
            files = has_files.get((t.kind, t.record_id), False)
            out.append({
                "kind": t.kind, "record_id": t.record_id, "number": r.number, "title": r.title, "rtype": r.type, "date": r.date,
                "target_type": t.target_type, "target_id": t.target_id, "target_label": dist_rules.TARGET_LABELS[t.target_type],
                "target_name": names[t.target_type].get(t.target_id, "(محذوف)"), "distributed_at": t.electronic_at,
                "status": state, "status_label": dist_rules.STATUS_LABELS[state], "has_attachments": files,
                "opened_by": "، ".join(dict.fromkeys(e.actor_name for e in evs if e.event == "opened")),
                "my_opened_at": mine.at if mine else None,
                "confirmed_by": conf.actor_name if conf else "", "confirmed_at": conf.at if conf else None,
                "can_confirm": state != dist_rules.CONFIRMED and mine is not None and files})
        out.sort(key=lambda d: (d["distributed_at"] or clock.now()), reverse=True)
        return out


def list_events(kind: str, record_id: int) -> list[dict]:
    """أحداث التوزيع الإلكتروني لسجل (للعاملين بصلاحية العرض: مدير/محرر/مشاهد). للقراءة فقط."""
    me = require("view")
    _spec(kind)
    with Session() as s:
        scope = _visible_scope(s, me)
        return [{"target_type": e.target_type, "target_id": e.target_id, "event": e.event, "actor_name": e.actor_name,
                 "username": e.username, "at": e.at, "attachment_name": e.attachment_name}
                for e in s.scalars(select(DistributionEvent).where(DistributionEvent.kind == kind, DistributionEvent.record_id == record_id)
                                   .order_by(DistributionEvent.id))
                if scope is None or dist_rules.in_scope(scope, e.target_type, e.target_id)]


# ---------------------------------------------------------------- مركز المتابعة: التوزيعات الإلكترونية (كل المستلمين)
def due_days() -> int:
    """مهلة تأكيد الاطلاع بالأيام من تاريخ التوزيع: المفتاح distribution_due_days في data/settings.json (الافتراضي 2)."""
    return dist_rules.parse_due_days(_services._settings_read().get("distribution_due_days"))


def follow_up(status: str = "pending", now=None, honor_view_as: bool = False) -> dict:
    """كل أهداف التوزيع الإلكتروني للعاملين بصلاحية العرض: {"rows": [...], "summary": {...}}.
    rows بحسب مرشّح الحالة (dist_rules.FOLLOW_STATUSES) والمؤشرات على الكل دون المرشّح. الحالات: لم يُطّلع / فُتح المرفق / تم التأكيد /
    متأخر (مفصولة: فتح المرفق ≠ تأكيد الاطلاع). السجلات المحذوفة لا تظهر. استعلامات ثابتة العدد (لا N+1)."""
    me = require("view")
    if status not in dist_rules.FOLLOW_STATUSES:
        raise AppError("حالة غير معروفة.")
    now, days = now or clock.now(), due_days()
    with Session() as s:
        scope = _visible_scope(s, me, honor_view_as)
        targets = [t for t in s.scalars(select(RecordTarget).where(
            RecordTarget.electronic.is_(True), RecordTarget.dist_token != "").order_by(RecordTarget.id)).all()
                   if scope is None or dist_rules.in_scope(scope, t.target_type, t.target_id)]       # غير المدير: نطاقه فقط (المؤشرات أيضًا)
        events: dict[str, list] = defaultdict(list)
        tokens = [t.dist_token for t in targets]
        for i in range(0, len(tokens), 500):
            for e in s.scalars(select(DistributionEvent).where(DistributionEvent.token.in_(tokens[i:i + 500])).order_by(DistributionEvent.id)):
                events[e.token].append((e.event, e.actor_name, e.at))
        names = {tt: {o.id: getattr(o, "label", o.name) for o in s.scalars(select(model))} for tt, model in _NAME_MODELS.items()}
        records = {}
        for kind in {t.kind for t in targets}:
            spec = _spec(kind)
            ids = {t.record_id for t in targets if t.kind == kind}
            for r in s.scalars(select(spec["record"]).where(spec["record"].id.in_(ids), spec["record"].is_deleted.is_(False))):
                records[(kind, r.id)] = r
    rows = []
    for t in targets:
        r = records.get((t.kind, t.record_id))
        if r is None:
            continue
        row = dist_rules.evaluate_target(t.electronic_at, events.get(t.dist_token, []), now, days)
        row.update({"kind": t.kind, "record_id": t.record_id, "number": r.number, "title": r.title, "rtype": r.type,
                    "target_type": t.target_type, "target_id": t.target_id, "target_label": dist_rules.TARGET_LABELS[t.target_type],
                    "target_name": names[t.target_type].get(t.target_id, "(محذوف)"), "distributed_at": t.electronic_at,
                    "distributed_by": t.electronic_by})
        rows.append(row)
    return {"rows": dist_rules.sort_rows(r for r in rows if dist_rules.matches(status, r)),
            "summary": {**dist_rules.summarize(rows), "due_days": days}}


REASONS = {"new": ("never_opened", "لم يُفتح المرفق ولم يُؤكَّد الاطلاع"),
           "opened": ("opened_unconfirmed", "فُتح المرفق ولم يُؤكَّد الاطلاع (فتح المرفق ليس تأكيدًا)")}


def pending_followup(now=None, honor_view_as: bool = False) -> list[dict]:
    """بنود مركز المتابعة من التوزيعات الإلكترونية: كل مستلم لم يؤكد الاطلاع بعد، فور إضافته (لا مهلة). يُحسب لكل مستلم من وقت إضافته هو.
    كل بند يحمل سبب ظهوره: reason_key = never_opened (لم يُفتح المرفق) أو opened_unconfirmed (فُتح ولم يُؤكَّد). الأطول انتظارًا أولًا، ضمن نطاق العرض.
    يتحدّث تلقائيًا: بمجرد التأكيد أو إزالة المستلم أو حذف السجل يختفي البند في الاستدعاء التالي."""
    rows = follow_up("pending", now, honor_view_as)["rows"]
    for r in rows:
        r["reason_key"], r["reason"] = REASONS.get(r["state"], ("never_opened", REASONS["new"][1]))
        r["kind_label"] = "مكاتبة" if r["kind"] == "correspondence" else "إشارة"
    return rows


def group_followup(rows: list[dict]) -> list[dict]:
    """يجمّع بنود pending_followup بحسب السجل (مكاتبة/إشارة): السجل مرة واحدة مهما تعدد مستلموه المرتبطون بالحساب (فرد + فرع + عمل إضافي)،
    ومعه كل مستلميه وسبب ظهوره. الأطول انتظارًا أولًا."""
    groups: dict[tuple, dict] = {}
    for r in rows:
        g = groups.setdefault((r["kind"], r["record_id"]), {"kind": r["kind"], "record_id": r["record_id"], "number": r["number"], "title": r["title"],
                                                             "kind_label": r["kind_label"], "recipients": [], "waiting_for": None, "distributed_at": None})
        g["recipients"].append(r)
        if r.get("waiting_for") and (g["waiting_for"] is None or r["waiting_for"] > g["waiting_for"]):
            g["waiting_for"] = r["waiting_for"]
        if r["distributed_at"] and (g["distributed_at"] is None or r["distributed_at"] < g["distributed_at"]):
            g["distributed_at"] = r["distributed_at"]
    out = list(groups.values())
    for g in out:
        n_new = sum(1 for r in g["recipients"] if r["reason_key"] == "never_opened")
        n_open = len(g["recipients"]) - n_new
        g["reason"] = " — ".join(x for x in ((f"لم يُفتح المرفق ولم يُؤكَّد الاطلاع: {n_new}" if n_new else ""),
                                              (f"تم فتح المرفق ولم يتم تأكيد الاطلاع: {n_open}" if n_open else "")) if x)
    out.sort(key=lambda g: -(g["waiting_for"].total_seconds() if g["waiting_for"] else 0))
    return out


def export_follow_up(status: str = "all", now=None, honor_view_as: bool = False):
    """تقرير Excel بالتوزيعات الإلكترونية (بحسب الحالة المختارة) مع التواريخ ومن فتح ومن أكد."""
    require("export")
    data = follow_up(status, now, honor_view_as)
    if not data["rows"]:
        raise AppError("لا توجد توزيعات إلكترونية لتصديرها بهذا الاختيار.")
    from . import reports, workflow                                  # استيراد متأخر
    fmt = reports._fmt_dt
    df = reports.pd.DataFrame([{
        "الوحدة": "مكاتبة" if r["kind"] == "correspondence" else "إشارة", "نوع السجل": r["rtype"], "الرقم": r["number"], "العنوان": r["title"],
        "الموجَّهة إلى": f"{r['target_label']}: {r['target_name']}", "تاريخ التوزيع": fmt(r["distributed_at"]),
        "الحالة": r["state_label"], "مدة الانتظار": workflow.fmt_duration(r["waiting_for"]) if r.get("waiting_for") else "",
        "تاريخ فتح المرفق": fmt(r["opened_at"]) if r["opened_at"] else "", "فتح المرفق": r["opened_by"],
        "تاريخ تأكيد الاطلاع": fmt(r["confirmed_at"]) if r["confirmed_at"] else "", "أكّد الاطلاع": r["confirmed_by"]}
        for r in data["rows"]])
    path = reports._unique_path("التوزيعات_الإلكترونية")
    reports._write(path, {"التوزيعات الإلكترونية": df})
    reports._audit_export("distribution_follow_up", len(df), path)
    return path


def record_review(kind: str, record_id: int) -> dict:
    """حالة تأكيد الاطلاع على التوزيعة الإلكترونية لسجل واحد (لنموذج السجل): {"confirmed", "total", "targets": [...]}.
    الأهداف الورقية لا تُحسب. فتح المرفق وحده لا يُحسب تأكيدًا. صلاحية العرض."""
    me = require("view")
    _spec(kind)
    with Session() as s:
        scope = _visible_scope(s, me)
        targets = [t for t in _record_targets(s, kind, record_id) if scope is None or dist_rules.in_scope(scope, t.target_type, t.target_id)]
        events: dict[str, list] = defaultdict(list)
        if targets:
            for e in s.scalars(select(DistributionEvent).where(DistributionEvent.token.in_([t.dist_token for t in targets])).order_by(DistributionEvent.id)):
                events[e.token].append(e)
        names = {tt: {o.id: getattr(o, "label", o.name) for o in s.scalars(select(model))} for tt, model in _NAME_MODELS.items()} if targets else {}
    out = []
    for t in targets:
        evs = events.get(t.dist_token, [])
        state = dist_rules.target_status(e.event for e in evs)
        done = next((e for e in evs if e.event == "confirmed"), None)
        out.append({"label": dist_rules.TARGET_LABELS[t.target_type], "name": names[t.target_type].get(t.target_id, "(محذوف)"),
                    "state": state, "state_label": dist_rules.STATUS_LABELS[state],
                    "opened_by": "، ".join(dict.fromkeys(e.actor_name for e in evs if e.event == "opened")),
                    "confirmed_by": done.actor_name if done else ""})
    return {"confirmed": sum(1 for r in out if r["state"] == dist_rules.CONFIRMED), "total": len(out), "targets": out}



# ---------------------------------------------------------------- صفحة «التوزيعات الإلكترونية» (المرحلة 3)
def _in_date_range(d, date_from, date_to) -> bool:
    day = d.date() if hasattr(d, "date") else d
    return not ((date_from and (day is None or day < date_from)) or (date_to and (day is None or day > date_to)))


def electronic_page(filters: dict | None = None, now=None, honor_view_as: bool = False) -> dict:
    """بيانات صفحة «التوزيعات الإلكترونية» مجمّعة بحسب السجل (مكاتبة/إشارة): {"groups", "summary", "counts"}.
    المدير يرى الكل؛ المحرر والمشاهد نطاق ربطهما فقط، ويُطبَّق في الاستعلام نفسه (الفعّالة والملغاة معًا) لا في الواجهة.
    فلاتر (filters): kind, number, text, date_from, date_to (تاريخ التوزيع), branch_id, department_id, person_id, position_id, status
    (dist_rules.PAGE_STATUSES؛ الافتراضي active). مؤشرات السجل على مستلميه بعد فلاتر السجل والهدف وقبل مرشّح الحالة؛ الملغاة لا تدخل النسبة.
    فتح المرفق ≠ تأكيد الاطلاع. استعلامات ثابتة العدد (لا N+1)."""
    from . import textutil
    me = require("view")
    f = dict(filters or {})
    status = f.get("status") or "active"
    if status not in dist_rules.PAGE_STATUSES:
        raise AppError("حالة غير معروفة.")
    if f.get("kind") and f["kind"] not in ("correspondence", "signal"):
        raise AppError("نوع سجل غير معروف.")
    now, days = now or clock.now(), due_days()
    with Session() as s:
        scope = _visible_scope(s, me, honor_view_as)
        viewing_as = honor_view_as and viewscope_active(s, me)        # «عرض حساب شخص»: رؤية فقط، لا تأكيد ولا تصرف باسم صاحبه
        visible = lambda t, i: scope is None or dist_rules.in_scope(scope, t, i)       # noqa: E731
        own = _scope(s, _actor(s, me))                      # نطاق الحساب الفعلي: للتصرف (فتح المرفق/التأكيد) لا للرؤية
        active = [t for t in s.scalars(select(RecordTarget).where(RecordTarget.electronic.is_(True), RecordTarget.dist_token != "")
                                       .order_by(RecordTarget.id)).all() if visible(t.target_type, t.target_id)]
        active_tokens = {t.dist_token for t in active}
        log = list(s.scalars(select(RecordTargetLog).where(RecordTargetLog.electronic.is_(True), RecordTargetLog.token != "")
                             .order_by(RecordTargetLog.id)).all())
        added_at = {l.token: l for l in log if l.action == "added"}
        removed = [l for l in log if l.action == "removed" and l.token not in active_tokens and visible(l.target_type, l.target_id)]
        tokens = [t.dist_token for t in active] + [l.token for l in removed]
        events: dict[str, list] = defaultdict(list)
        for i in range(0, len(tokens), 500):
            for e in s.scalars(select(DistributionEvent).where(DistributionEvent.token.in_(tokens[i:i + 500])).order_by(DistributionEvent.id)):
                events[e.token].append(e)
        names = {tt: {o.id: getattr(o, "label", o.name) for o in s.scalars(select(model))} for tt, model in _NAME_MODELS.items()}
        dept_branch = {d.id: d.branch_id for d in s.scalars(select(Department))}
        person_branch = {p.id: p.branch_id for p in s.scalars(select(Person))}
        user_full_names = {u.id: (u.full_name or "").strip() for u in s.scalars(select(User))}
        kinds = {t.kind for t in active} | {l.kind for l in removed}
        has_files: set[tuple[str, int]] = set()
        for kind in kinds:
            spec = _spec(kind)
            ids = {t.record_id for t in active if t.kind == kind}
            for i in range(0, len(ids), 500):
                part = list(ids)[i:i + 500]
                has_files.update((kind, r) for r in s.scalars(select(getattr(spec["attachment"], spec["fk"])).where(
                    getattr(spec["attachment"], spec["fk"]).in_(part)).distinct()))
        records = {}
        for kind in kinds:
            spec = _spec(kind)
            ids = {t.record_id for t in active if t.kind == kind} | {l.record_id for l in removed if l.kind == kind}
            for r in s.scalars(select(spec["record"]).where(spec["record"].id.in_(ids), spec["record"].is_deleted.is_(False))):
                records[(kind, r.id)] = r
    words = textutil.normalize(f.get("text") or "").split()
    number = textutil.normalize(f.get("number") or "")

    def record_ok(kind, rid):
        r = records.get((kind, rid))
        if r is None or (f.get("kind") and f["kind"] != kind):
            return False
        if number and number not in textutil.normalize(str(r.number or "")):
            return False
        title = textutil.normalize(r.title or "")
        return all(w in title for w in words)

    def target_ok(tt, tid):
        if f.get("branch_id") and not ((tt == "branch" and tid == f["branch_id"]) or (tt == "department" and dept_branch.get(tid) == f["branch_id"])
                                       or (tt == "person" and person_branch.get(tid) == f["branch_id"])):
            return False
        for key, kind_ in (("department_id", "department"), ("person_id", "person"), ("position_id", "position")):
            if f.get(key) and not (tt == kind_ and tid == f[key]):
                return False
        return True

    rows = []
    for t in active:
        if not record_ok(t.kind, t.record_id) or not target_ok(t.target_type, t.target_id) \
                or not _in_date_range(t.electronic_at, f.get("date_from"), f.get("date_to")):
            continue
        evs = events.get(t.dist_token, [])
        row = dist_rules.evaluate_target(t.electronic_at, [(e.event, e.actor_name, e.at) for e in evs], now, days)
        conf = next((e for e in evs if e.event == "confirmed"), None)
        mine = dist_rules.in_scope(own, t.target_type, t.target_id)
        files = (t.kind, t.record_id) in has_files
        opened_by_me = any(e.event == "opened" and e.user_id == me.id for e in evs)
        row.update({"confirmed_account": conf.username if conf else "",
                    "confirmed_account_name": (user_full_names.get(conf.user_id) or conf.actor_name or conf.username) if conf else "",
                    "distributed_at": t.electronic_at, "token": t.dist_token,
                    "cancelled_at": None, "cancelled_by": "", "mine": mine, "has_attachments": files,
                    "can_confirm": (not viewing_as) and dist_rules.confirm_block_reason(mine, conf is not None, opened_by_me, files) is None})
        rows.append((t.kind, t.record_id, t.target_type, t.target_id, row))
    for l in removed:
        if not record_ok(l.kind, l.record_id) or not target_ok(l.target_type, l.target_id):
            continue
        added = added_at.get(l.token)
        start = added.at if added else None
        if not _in_date_range(start, f.get("date_from"), f.get("date_to")):
            continue
        evs = events.get(l.token, [])
        opens = [e for e in evs if e.event == "opened"]
        conf = next((e for e in evs if e.event == "confirmed"), None)
        rows.append((l.kind, l.record_id, l.target_type, l.target_id, {
            "state": dist_rules.CANCELLED, "state_label": dist_rules.CANCELLED_LABEL, "due_at": None, "late": False, "overdue_by": None,
            "opened_at": opens[0].at if opens else None, "opened_by": "، ".join(dict.fromkeys(e.actor_name for e in opens)),
            "opened_count": len(opens), "confirmed_at": conf.at if conf else None, "confirmed_by": conf.actor_name if conf else "",
            "confirmed_account": conf.username if conf else "",
            "confirmed_account_name": (user_full_names.get(conf.user_id) or conf.actor_name or conf.username) if conf else "",
            "distributed_at": start, "token": l.token,
            "cancelled_at": l.at, "cancelled_by": l.by_user, "mine": False, "has_attachments": False, "can_confirm": False,
            "waiting_for": None}))
    by_record: dict[tuple, list] = defaultdict(list)
    for kind, rid, tt, tid, row in rows:
        row.update({"kind": kind, "record_id": rid, "target_type": tt, "target_id": tid, "target_label": dist_rules.TARGET_LABELS[tt],
                    "target_name": names[tt].get(tid, "(محذوف)")})
        by_record[(kind, rid)].append(row)
    groups = []
    for (kind, rid), items in by_record.items():
        shown = dist_rules.sort_rows([r for r in items if r["state"] != dist_rules.CANCELLED and dist_rules.page_matches(status, r)])
        shown += [r for r in items if r["state"] == dist_rules.CANCELLED and dist_rules.page_matches(status, r)]
        if not shown:
            continue
        r = records[(kind, rid)]
        groups.append({"kind": kind, "record_id": rid, "number": r.number, "title": r.title, "rtype": r.type, "date": r.date,
                       "stats": dist_rules.group_stats(items), "rows": shown,
                       "latest": max((x["distributed_at"] for x in items if x["distributed_at"]), default=None)})
    # الأحدث توزيعًا أولًا (ثم الأحدث رقمًا في السجل) — لا يظهر الأقدم فوق الأحدث
    groups.sort(key=lambda g: (-(g["latest"].timestamp() if g["latest"] else 0), -g["record_id"]))
    all_rows = [row for items in by_record.values() for row in items]
    counts = {k: sum(1 for r in all_rows if dist_rules.page_matches(k, r)) for k in dist_rules.PAGE_STATUSES}
    return {"groups": groups, "summary": {**dist_rules.group_stats(all_rows), "records": len(by_record), "due_days": days}, "counts": counts,
            "view_as": viewing_as}


def viewscope_active(s, me) -> bool:
    """هل المدير الحالي في وضع «عرض حساب شخص»؟ (للقراءة فقط في صفحة التوزيعات)."""
    from . import viewscope
    return viewscope._viewing_target(s, me) is not None


def target_timeline(kind: str, record_id: int, target_type: str, target_id: int, honor_view_as: bool = False) -> list[dict]:
    """السجل الزمني لمستلم واحد (للقراءة فقط): الإضافة، فتح المرفق، تأكيد الاطلاع (الحساب والشخص الفعلي)، والإزالة/التعديل.
    يشمل كل توزيعاته التاريخية (لو أُزيل ثم أُعيد). المستلم خارج نطاق الحساب: PermissionDenied."""
    me = require("view")
    _spec(kind)
    if target_type not in _NAME_MODELS:
        raise AppError("نوع مستلم غير معروف.")
    with Session() as s:
        scope = _visible_scope(s, me, honor_view_as)
        if scope is not None and not dist_rules.in_scope(scope, target_type, target_id):
            raise PermissionDenied("هذه التوزيعة خارج نطاق صلاحياتك.")
        key = (kind, record_id, target_type, target_id)
        out = [{"event": l.action, "label": dist_rules.EVENT_LABELS[l.action], "at": l.at, "account": l.by_user, "actor": "",
                "attachment": "", "token": l.token, "_id": l.id, "_o": 0}
               for l in s.scalars(select(RecordTargetLog).where(
                   RecordTargetLog.kind == kind, RecordTargetLog.record_id == record_id, RecordTargetLog.target_type == target_type,
                   RecordTargetLog.target_id == target_id, RecordTargetLog.electronic.is_(True)))]
        out += [{"event": e.event, "label": dist_rules.EVENT_LABELS[e.event], "at": e.at, "account": e.username, "actor": e.actor_name,
                 "attachment": e.attachment_name, "token": e.token, "_id": e.id, "_o": 1}
                for e in s.scalars(select(DistributionEvent).where(
                    DistributionEvent.kind == kind, DistributionEvent.record_id == record_id,
                    DistributionEvent.target_type == target_type, DistributionEvent.target_id == target_id))]
    out.sort(key=lambda x: (x["at"], x["_o"], x["_id"]))
    for x in out:
        x.pop("_id"); x.pop("_o")
    return out
