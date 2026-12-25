"""حساب إحصائيات أفراد الطلعات (دوال نقية بلا قاعدة بيانات، سهلة الاختبار).
- تُحتسب ساعات ومسافة الطلعة **كاملة** لكل فرد شارك فيها دون تقسيم على المشاركين.
- القيمة غير المسجلة (None) غير معلومة ولا تُحتسب صفرًا: تُعدّ في missing_* (للطلعات التي بدأت)، ويبقى hours_known/miles_known
  لمعرفة هل للمجموع أساس (فرد كل طلعاته بلا ساعات يظهر «غير مسجل» لا صفرًا).
- الفترة بتاريخ بداية الطلعة، والطلعات القادمة لا تُحتسب افتراضيًا."""
from __future__ import annotations

from datetime import date

from . import textutil

UPCOMING = "upcoming"          # نفس مفتاح حالة «قادمة» في voyages.py
PERSON_SORTS = {"branch": "ترتيب الفروع", "voyages": "عدد الطلعات", "hours": "إجمالي ساعات الإبحار", "miles": "إجمالي المسافة البحرية", "name": "الاسم"}


def aggregate_persons(voyages: list[dict], links, persons, branches: dict[int, str], d_from: date | None = None,
                      d_to: date | None = None, sort_by: str = "voyages", branch_id: int | None = None, text: str = "",
                      include_zero: bool = False, include_upcoming: bool = False,
                      branch_rank: dict | None = None) -> list[dict]:
    """voyages: قواميس الطلعات (id, name, category, start_at, end_at, sea_hours, nautical_miles, state{key,label}).
    links: أزواج (voyage_id, person_id). persons: كائنات بها id, name, rank, specialty, branch_id, is_active."""
    persons = {p.id: p for p in persons}
    chosen = {v["id"]: v for v in voyages
              if (d_from is None or v["start_at"].date() >= d_from) and (d_to is None or v["start_at"].date() <= d_to)
              and (include_upcoming or v["state"]["key"] != UPCOMING)}
    stats: dict[int, dict] = {}

    def entry(p) -> dict:
        return stats.setdefault(p.id, {
            "person_id": p.id, "name": p.name, "rank": p.rank or "", "specialty": p.specialty or "", "label": textutil.person_label(p.rank, p.name),
            "crew_category": getattr(p, "crew_category", "other") or "other",
            "branch_id": p.branch_id, "branch": branches.get(p.branch_id, ""), "is_active": p.is_active,
            "voyages": [], "count": 0, "hours": 0.0, "miles": 0.0, "hours_known": 0, "miles_known": 0,
            "missing_hours": 0, "missing_miles": 0})

    for voyage_id, person_id in dict.fromkeys(links):                 # لا يُعدّ الربط نفسه مرتين
        v, p = chosen.get(voyage_id), persons.get(person_id)
        if v is None or p is None:
            continue
        e = entry(p)
        e["voyages"].append({"voyage_id": v["id"], "name": v["name"], "category": v["category"], "start_at": v["start_at"],
                             "end_at": v["end_at"], "sea_hours": v["sea_hours"], "nautical_miles": v["nautical_miles"],
                             "state": v["state"]["key"], "state_label": v["state"]["label"]})
        e["count"] += 1
        started = v["state"]["key"] != UPCOMING
        for field, total, known, missing in (("sea_hours", "hours", "hours_known", "missing_hours"),
                                             ("nautical_miles", "miles", "miles_known", "missing_miles")):
            if v[field] is None:
                e[missing] += 1 if started else 0
            else:
                e[total] += v[field]
                e[known] += 1
    if include_zero:
        for p in persons.values():
            if p.is_active:
                entry(p)
    out = list(stats.values())
    if branch_id:
        out = [e for e in out if e["branch_id"] == branch_id]
    words = textutil.normalize(text).split()
    if words:
        out = [e for e in out if all(w in textutil.normalize(" ".join([e["name"], e["rank"], e["specialty"], e["branch"]])) for w in words)]
    for e in out:
        e["hours"], e["miles"] = round(e["hours"], 2), round(e["miles"], 2)
        e["voyages"].sort(key=lambda x: (x["start_at"], x["voyage_id"]), reverse=True)

    def name_key(e):
        return textutil.nat_key(e["name"])

    def brank(e):
        return (branch_rank or {}).get(e["branch_id"], (1, 1, 0, ""))

    if sort_by == "branch":
        out.sort(key=lambda e: (brank(e), name_key(e)))
    elif sort_by == "voyages":
        out.sort(key=lambda e: (-e["count"], e["hours_known"] == 0, -e["hours"], name_key(e)))
    elif sort_by == "hours":
        out.sort(key=lambda e: (e["hours_known"] == 0, -e["hours"], -e["count"], name_key(e)))
    elif sort_by == "miles":
        out.sort(key=lambda e: (e["miles_known"] == 0, -e["miles"], -e["count"], name_key(e)))
    else:
        out.sort(key=name_key)
    return out
