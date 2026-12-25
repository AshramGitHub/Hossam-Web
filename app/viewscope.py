"""نطاق العرض الموحّد: اختيار واحد لكل حساب (زر واحد في الشريط العلوي) يحكم كل شاشات البيانات: المكاتبات والإشارات والزيارات والطلعات ومركز المتابعة والتوزيعات
والإشعارات والتقارير/لوحة المؤشرات. القوائم المرجعية (إدارة القوائم) والنسخ الاحتياطي لا تخضع له.
- mine (الافتراضي): ما يخص الحساب فقط = الفرد المرتبط + الفرع المرتبط (وأقسامه) + أعماله الإضافية الحالية.
- all: كل بيانات البرنامج.
الاختيار للرؤية فقط: لا يمنح تعديلًا ولا حذفًا ولا إدارة ولا تأكيد اطلاع نيابة عن غيره (التأكيد يبقى على نطاق الحساب الفعلي دائمًا).
يُحفظ لكل حساب في users.view_mode ويُطبَّق في الاستعلامات نفسها (Filters.scoped في reports، وscoped= في visits/voyages)."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy import and_, or_, select

from . import dist_rules, security
from .database import (Branch, Department, Person, Position, PositionPerson, Presentation, RecordTarget, Session, User, Visit, VisitTarget, VoyageMember)

MINE, ALL = "mine", "all"
LABELS = {MINE: "ما يخص حسابي فقط", ALL: "عرض جميع البيانات"}


def get_mode() -> str:
    """آخر اختيار للحساب الحالي (الافتراضي mine، ولا حساب = mine)."""
    me = security.current()
    if me is None:
        return MINE
    with Session() as s:
        user = s.get(User, me.id)
        return user.view_mode if user is not None and user.view_mode in LABELS else MINE


def set_mode(mode: str) -> str:
    """يحفظ اختيار الحساب الحالي. متاح لكل الأدوار (مدير/محرر/مشاهد) ولا يغيّر أي صلاحية، ولا يُسجَّل في سجل العمليات (لا إشعار)."""
    me = security.require("view")
    if mode not in LABELS:
        raise security.AppError("نطاق عرض غير معروف.")
    with Session() as s, s.begin():
        user = s.get(User, me.id)
        if user is None:
            raise security.PermissionDenied("الحساب غير موجود.")
        user.view_mode = mode
    return mode


def account_scope(s, user: User) -> frozenset:
    """أهداف الحساب: الفرد (إن كان نشطًا) وأعماله الإضافية الحالية، والفرع وأقسامه."""
    person_id, held = None, []
    if user.person_id:
        person = s.get(Person, user.person_id)
        if person is not None and person.is_active:
            person_id = person.id
            held = list(s.scalars(select(PositionPerson.position_id).where(
                PositionPerson.person_id == person.id, PositionPerson.valid_to.is_(None))))
    departments = list(s.scalars(select(Department.id).where(Department.branch_id == user.branch_id))) if user.branch_id else []
    return dist_rules.build_scope(person_id, user.branch_id, held, departments)


def account_info() -> dict:
    """بيانات الحساب الحالي كما يراها هو في الشريط العلوي: الشخص (الرتبة / الاسم) والفرع وأعماله الإضافية الحالية، وتنبيهات الارتباط الناقص.
    للقراءة فقط: لا يعدّل الحساب ولا ربطه (الربط للمدير من «المستخدمون»). التنبيهات هي ما يجعل نطاق «ما يخص حسابي فقط» ناقصًا أو فارغًا."""
    me = security.require("view")
    with Session() as s:
        user = s.get(User, me.id)
        if user is None:
            raise security.PermissionDenied("الحساب غير موجود.")
        person = s.get(Person, user.person_id) if user.person_id else None
        branch = s.get(Branch, user.branch_id) if user.branch_id else None
        positions = list(s.scalars(select(Position.name).join(PositionPerson, PositionPerson.position_id == Position.id).where(
            PositionPerson.person_id == person.id, PositionPerson.valid_to.is_(None)).order_by(Position.sort_order, Position.name))) if person is not None else []
        warnings = []
        if person is None and branch is None:
            warnings.append("حسابك غير مرتبط بشخص ولا بفرع، فلن يظهر لك شيء في وضع «ما يخص حسابي فقط». راجع المسؤول لربط حسابك.")
        if person is not None and not person.is_active:
            warnings.append("الشخص المرتبط بحسابك معطّل، فلا تدخل أعماله الإضافية في نطاقك. راجع المسؤول.")
        if branch is not None and not branch.is_active:
            warnings.append("الفرع المرتبط بحسابك معطّل. راجع المسؤول.")
        if person is None and branch is not None:
            warnings.append("حسابك مرتبط بفرع فقط، فلا تشمل «الأعمال الإضافية» نطاقك حتى يُربط بشخص. راجع المسؤول إن لزم.")
        return {"username": user.username, "full_name": user.full_name or "", "role": user.role,
                "person": person.label if person is not None else "", "branch": branch.name if branch is not None else "",
                "positions": positions, "warnings": warnings}


# ---------------------------------------------------------------- «عرض حساب شخص» (للمدير فقط، رؤية فقط)
# حساب مختار يعرض المدير متأخراته في مركز المتابعة والتوزيعات الإلكترونية فقط. يُحفظ في ذاكرة الجلسة (لا قاعدة بيانات ولا Migration) ويزول بإعادة
# التشغيل أو بالرجوع إلى «ما يخص حسابي»/«عرض جميع البيانات». لا يغيّر الحساب المسجَّل دخوله ولا view_mode ولا أي صلاحية، ولا ينفّذ شيئًا باسم صاحبه:
# لا يؤثر إلا على الاستدعاءات التي تمرّر honor_view_as=True صراحةً (مركز المتابعة وصفحة التوزيعات)، فباقي الشاشات تبقى على نطاقها المحفوظ.
_VIEW_AS: dict[int, tuple[object, int]] = {}         # id المدير ← (كائن جلسة الدخول الحالية، id الحساب المختار): يبطل تلقائيًا بأي تسجيل دخول جديد
_CTX_VIEW_AS: ContextVar[int | None] = ContextVar("_ctx_view_as", default=None)
_CTX_VIEW_AS_ACTIVE: ContextVar[bool] = ContextVar("_ctx_view_as_active", default=False)


@contextmanager
def request_view_as(user_id: int | None):
    """عزل وضع «عرض حساب شخص» لكل طلب HTTP في نسخة الويب."""
    t_active = _CTX_VIEW_AS_ACTIVE.set(True)
    t_val = _CTX_VIEW_AS.set(user_id)
    try:
        yield
    finally:
        _CTX_VIEW_AS.reset(t_val)
        _CTX_VIEW_AS_ACTIVE.reset(t_active)


def _account_row(s, user: User) -> dict:
    person = s.get(Person, user.person_id) if user.person_id else None
    branch = s.get(Branch, user.branch_id) if user.branch_id else None
    positions = list(s.scalars(select(Position.name).join(PositionPerson, PositionPerson.position_id == Position.id).where(
        PositionPerson.person_id == person.id, PositionPerson.valid_to.is_(None)).order_by(Position.sort_order, Position.name))) if person is not None else []
    return {"id": user.id, "username": user.username, "full_name": user.full_name or "", "role": user.role,
            "role_label": security.ROLES.get(user.role, user.role), "person": person.label if person is not None else "",
            "branch": branch.name if branch is not None else "", "positions": positions,
            "label": user.full_name or user.username}


def list_accounts() -> list[dict]:
    """الحسابات النشطة فقط (لاختيار «عرض حساب شخص»): الحساب المعطّل لا يستقبل مهامًا ولا يؤكد اطلاعًا فلا متأخرات تُتابَع باسمه. للمدير فقط."""
    security.require("manage_users")
    with Session() as s:
        return [_account_row(s, u) for u in s.scalars(select(User).where(User.is_active.is_(True)).order_by(User.full_name, User.username))]


def set_view_as(user_id: int) -> dict:
    """يفعّل «عرض حساب شخص» للمدير الحالي (في الذاكرة فقط). المدير فقط والحساب المختار نشط."""
    me = security.require("manage_users")
    with Session() as s:
        target = s.get(User, user_id)
        if target is None or not target.is_active:
            raise security.AppError("الحساب المختار غير موجود أو غير مفعّل.")
        info = _account_row(s, target)
    if _CTX_VIEW_AS_ACTIVE.get():
        _CTX_VIEW_AS.set(user_id)
    else:
        _VIEW_AS[me.id] = (me, user_id)
    return info


def clear_view_as(everyone: bool = False) -> None:
    """يلغي وضع عرض الحساب المختار (للمدير الحالي، أو لكل الجلسات عند تسجيل دخول جديد)."""
    if _CTX_VIEW_AS_ACTIVE.get():
        _CTX_VIEW_AS.set(None)
        return
    if everyone:
        _VIEW_AS.clear()
        return
    me = security.current()
    if me is not None:
        _VIEW_AS.pop(me.id, None)


def view_as_info() -> dict | None:
    """بيانات الحساب المختار حاليًا للمدير الحالي، أو None لو الوضع غير مفعّل (أو الحساب المختار عُطّل/حُذف)."""
    me = security.current()
    if me is None or not security.can("manage_users"):
        return None
    if _CTX_VIEW_AS_ACTIVE.get():
        if _CTX_VIEW_AS.get() is None:
            return None
    elif me.id not in _VIEW_AS:
        return None
    with Session() as s:
        target = _viewing_target(s, me)
        return _account_row(s, target) if target is not None else None


def _viewing_target(s, me) -> User | None:
    if not security.can("manage_users"):
        return None
    if _CTX_VIEW_AS_ACTIVE.get():
        target_id = _CTX_VIEW_AS.get()
        if target_id is None:
            return None
        target = s.get(User, target_id)
        if target is None or not target.is_active:
            _CTX_VIEW_AS.set(None)
            return None
        return target
    entry = _VIEW_AS.get(me.id)
    if entry is None or entry[0] is not me:              # اختيار من جلسة دخول سابقة لا يُستعاد
        return None
    target = s.get(User, entry[1])
    if target is None or not target.is_active:
        _VIEW_AS.pop(me.id, None)
        return None
    return target


def visible_scope(s, me, honor_view_as: bool = False) -> frozenset | None:
    """None = كل البيانات (وضع all)، وإلا نطاق الحساب (لكل الأدوار حتى المدير). يُستعمل في استعلامات الأماكن الثلاثة.
    honor_view_as=True (مركز المتابعة والتوزيعات فقط): لو اختار المدير «عرض حساب شخص» فنطاق ذلك الحساب بقواعد الربط نفسها (فرد/فرع/أعمال إضافية)."""
    user = s.get(User, me.id)
    if user is None or not user.is_active:
        raise security.PermissionDenied("الحساب غير مفعّل.")
    if honor_view_as:
        target = _viewing_target(s, me)
        if target is not None:
            return account_scope(s, target)
    if user.view_mode == ALL:
        return None
    return account_scope(s, user)


def _target_match(col_type, col_id, scope: frozenset):
    by_type: dict[str, list[int]] = {}
    for t, i in scope:
        by_type.setdefault(t, []).append(i)
    return or_(*[and_(col_type == t, col_id.in_(ids)) for t, ids in by_type.items()]) if by_type else None


def related_records(s, me, honor_view_as: bool = False) -> dict[str, set[int]] | None:
    """السجلات المرتبطة بالحساب لكل نوع (correspondence/signal/visit/voyage) أو None لو وضع «كل البيانات».
    مجموعات (sets) فلا يتكرر عنصر ارتبط بالحساب من أكثر من طريق (فرد + فرع + عمل إضافي).
    honor_view_as: انظر visible_scope (الحساب المختار يحل محل حساب المدير في الشخص والفرع والأعمال الإضافية)."""
    scope = visible_scope(s, me, honor_view_as)
    if scope is None:
        return None
    out: dict[str, set[int]] = {"correspondence": set(), "signal": set(), "visit": set(), "voyage": set()}
    user = (_viewing_target(s, me) if honor_view_as else None) or s.get(User, me.id)
    cond = _target_match(RecordTarget.target_type, RecordTarget.target_id, scope)
    if cond is not None:
        for kind, rid in s.execute(select(RecordTarget.kind, RecordTarget.record_id).where(cond)).all():
            out.setdefault(kind, set()).add(rid)
        pcond = _target_match(Presentation.target_type, Presentation.target_id, scope)
        for kind, rid in s.execute(select(Presentation.kind, Presentation.record_id).where(pcond)).all():
            out.setdefault(kind, set()).add(rid)
        vcond = _target_match(VisitTarget.target_type, VisitTarget.target_id, scope)
        out["visit"].update(s.scalars(select(VisitTarget.visit_id).where(vcond)).all())
        ocond = _target_match(Visit.report_owner_type, Visit.report_owner_id, scope)               # المرحلة 8: مسؤول تقرير النجاح
        out["visit"].update(s.scalars(select(Visit.id).where(ocond, Visit.is_deleted.is_(False))).all())
    if user.person_id:
        out["visit"].update(s.scalars(select(Visit.id).where(Visit.responsible_person_id == user.person_id)).all())
        out["voyage"].update(s.scalars(select(VoyageMember.voyage_id).where(VoyageMember.person_id == user.person_id)).all())
    return out


def related_for_current(honor_view_as: bool = False) -> dict[str, set[int]] | None:
    me = security.require("view")
    with Session() as s:
        return related_records(s, me, honor_view_as)
