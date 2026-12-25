"""المفضلة («مهم للغاية») للمكاتبات والإشارات.
- كل حساب يضع/يزيل علامته هو فقط؛ العلاقات مستقلة (جدول record_favorites) ولا تغيّر بيانات السجل ولا صلاحياته.
- من يرى علامة من؟ (المرئي لحساب ما = علامته هو + ما تحدده القواعد التالية)
  * علامة حساب القائد (users.is_commander): تظهر لكل الحسابات عند «عرض جميع البيانات» دون اشتراط فرع/عمل إضافي مشترك.
  * علامة أي حساب آخر (وعلامة القائد في «ما يخص حسابي فقط»): تظهر للحسابات المشتركة معه في نفس الفرع أو نفس العمل الإضافي (بنفس قواعد ربط الحسابات في viewscope).
  * غير ذلك لا تظهر (ليست عامة تلقائيًا).
- تُعرض للمستخدم باسم صاحب العلامة وتاريخ ووقت وضعها."""
from __future__ import annotations

from sqlalchemy import select

from . import clock, security, viewscope
from .database import RecordFavorite, Session, User
from .security import AppError

KINDS = ("correspondence", "signal")


def _record_model(kind: str):
    from . import services as sv
    return sv._spec(kind)["record"]


def _shared_keys(scope) -> frozenset:
    """ما يُحسب «اشتراكًا» بين حسابين: نفس الفرع أو نفس العمل الإضافي."""
    return frozenset(x for x in scope if x[0] in ("branch", "position"))


class _Viewer:
    """سياق من يشاهد: نطاقه ووضع عرضه، مع تخزين مؤقت لنطاقات أصحاب العلامات (استعلام واحد لكل حساب)."""

    def __init__(self, s, me):
        self.s = s
        self.user = s.get(User, me.id)
        self.mode = self.user.view_mode if self.user is not None and self.user.view_mode in (viewscope.MINE, viewscope.ALL) else viewscope.MINE
        self.keys = _shared_keys(viewscope.account_scope(s, self.user)) if self.user is not None else frozenset()
        self._owners: dict[int, tuple] = {}

    def owner(self, user_id: int):
        if user_id not in self._owners:
            u = self.s.get(User, user_id)
            self._owners[user_id] = (u, _shared_keys(viewscope.account_scope(self.s, u)) if u is not None else frozenset())
        return self._owners[user_id]

    def sees(self, fav: RecordFavorite) -> bool:
        if self.user is None:
            return False
        if fav.user_id == self.user.id:
            return True
        owner, keys = self.owner(fav.user_id)
        if owner is None:
            return False
        if owner.is_commander and self.mode == viewscope.ALL:
            return True
        return bool(keys & self.keys)


def _label(u: User | None, fallback: str) -> str:
    return (u.full_name or u.username) if u is not None else fallback


def _chunks(items, n=500):
    items = list(items)
    for i in range(0, len(items), n):
        yield items[i:i + n]


def marks_for(kind: str, record_ids) -> dict[int, list[dict]]:
    """العلامات المرئية للحساب الحالي لكل سجل: {record_id: [{user_id, label, at, own, commander}]} (السجل بلا علامة مرئية لا يظهر في الناتج)."""
    me = security.require("view")
    ids = list(dict.fromkeys(record_ids))
    out: dict[int, list[dict]] = {}
    if not ids:
        return out
    with Session() as s:
        viewer = _Viewer(s, me)
        for chunk in _chunks(ids):
            for fav in s.scalars(select(RecordFavorite).where(RecordFavorite.kind == kind, RecordFavorite.record_id.in_(chunk))
                                 .order_by(RecordFavorite.created_at, RecordFavorite.id)):
                if viewer.sees(fav):
                    owner, _k = viewer.owner(fav.user_id)
                    out.setdefault(fav.record_id, []).append({
                        "user_id": fav.user_id, "label": _label(owner, fav.user_label), "at": fav.created_at,
                        "own": fav.user_id == me.id, "commander": bool(owner is not None and owner.is_commander)})
    return out


def visible_record_ids(kind: str) -> set[int]:
    """معرّفات السجلات التي عليها علامة مرئية للحساب الحالي (لفلتر «المهمة للغاية فقط»)."""
    me = security.require("view")
    with Session() as s:
        viewer = _Viewer(s, me)
        return {fav.record_id for fav in s.scalars(select(RecordFavorite).where(RecordFavorite.kind == kind)) if viewer.sees(fav)}


def is_marked_by_me(kind: str, record_id: int) -> bool:
    me = security.require("view")
    with Session() as s:
        return s.scalars(select(RecordFavorite.id).where(RecordFavorite.kind == kind, RecordFavorite.record_id == record_id,
                                                         RecordFavorite.user_id == me.id)).first() is not None


def set_favorite(kind: str, record_id: int, on: bool) -> bool:
    """يضع أو يزيل علامة الحساب الحالي فقط (لا تأثير على علامات غيره). يرجع الحالة الجديدة."""
    me = security.require("view")
    if kind not in KINDS:
        raise AppError("نوع غير معروف.")
    R = _record_model(kind)
    with Session() as s, s.begin():
        rec = s.get(R, record_id)
        if rec is None or rec.is_deleted:
            raise AppError("السجل غير موجود.")
        user = s.get(User, me.id)
        if user is None or not user.is_active:
            raise security.PermissionDenied("الحساب غير مفعّل.")
        existing = s.scalars(select(RecordFavorite).where(RecordFavorite.kind == kind, RecordFavorite.record_id == record_id,
                                                          RecordFavorite.user_id == me.id)).first()
        if on and existing is None:
            s.add(RecordFavorite(kind=kind, record_id=record_id, user_id=me.id, user_label=user.full_name or user.username, created_at=clock.now()))
        elif not on and existing is not None:
            s.delete(existing)
    return on


def toggle(kind: str, record_id: int) -> bool:
    return set_favorite(kind, record_id, not is_marked_by_me(kind, record_id))


def describe(marks: list[dict]) -> str:
    """نص تلميح: «⭐ مهم للغاية — وضعها: الاسم (يوم/شهر/سنة ساعة:دقيقة) …»."""
    if not marks:
        return ""
    lines = [f"• {m['label']}{' (أنت)' if m['own'] else ''}{' — القائد' if m['commander'] else ''}  {m['at']:%d/%m/%Y %H:%M}" for m in marks]
    return "⭐ مهم للغاية — وضعها:\n" + "\n".join(lines)
