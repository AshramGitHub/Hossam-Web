"""تقرير المتابعة القابل للطباعة: الأعمال المتأخرة وغير المكتملة من أنظمة المتابعة الحالية (لا نظام موازٍ).
المصادر: التوزيعات الإلكترونية المتأخرة (distribution.follow_up)، الردود المتأخرة وحالات العرض المتأخرة (reports.follow_up)،
الزيارات التي تحتاج تقريرًا (visits)، وطلعات الإبحار التي تحتاج استكمالًا (voyages).
الجزء النقي (التحويل لصفوف موحّدة، التصفية، منع التكرار، التجميع، بناء HTML) بلا قاعدة بيانات، وcollect وحدها تقرأ القاعدة."""
from __future__ import annotations

import html as _html
from datetime import date, datetime, timedelta
from pathlib import Path

from . import textutil, workflow

TYPES = {"dist": "التوزيعات الإلكترونية المتأخرة في تأكيد الاطلاع",
         "reply": "الردود المتأخرة على المكاتبات والإشارات",
         "present": "حالات العرض المتأخرة",
         "visits": "الزيارات غير المكتملة (تحتاج تقريرًا)",
         "voyages": "طلعات الإبحار غير المكتملة"}
COLUMNS = ["م", "نوع السجل", "الموضوع / الاسم", "الرقم / الكود", "الجهة / الشخص المعني", "تاريخ التسجيل", "تاريخ الاستحقاق",
           "مدة التأخير", "المطلوب استكماله", "الحالة"]


def _record_kind(kind: str, rtype: str) -> str:
    return ("مكاتبة" if kind == "correspondence" else "إشارة") + (f" {rtype}" if rtype else "")


def _delay(due, now: datetime) -> timedelta | None:
    if due is None:
        return None
    due_dt = due if isinstance(due, datetime) else datetime.combine(due, datetime.min.time())
    return (now - due_dt) if now > due_dt else None


def _day(value) -> date | None:
    return value.date() if isinstance(value, datetime) else value


def _row(key, rtype_key: str, **kw) -> dict:
    row = {"key": key, "type": rtype_key, "record_kind": "", "subject": "", "number": "", "party": "", "party_search": "",
           "registered_at": None, "due_at": None, "delay": None, "required": "", "status": ""}
    row.update(kw)
    return row


# ---------------------------------------------------------------- تحويل مخرجات الأنظمة الحالية إلى صفوف موحّدة
def item_rows(items: list[dict], now: datetime) -> list[dict]:
    """صفوف مركز المتابعة (reports.follow_up): الردود المتأخرة وحالات العرض المتأخرة فقط (المتأخر = تجاوز الموعد أو «فورًا»)."""
    rows = []
    for it in items:
        if it.get("state") != workflow.OVERDUE or not it.get("deadline"):
            continue
        reply = (it.get("purpose") or "present") == "response"
        noun = "المكاتبة" if it["kind"] == "correspondence" else "الإشارة"
        rows.append(_row(
            ("reply" if reply else "present", it["kind"], it["record_id"], it.get("target_type"), it.get("target_id"), it.get("target", ""),
             it.get("category", "")),
            "reply" if reply else "present",
            record_kind=_record_kind(it["kind"], it.get("type", "")), subject=it.get("title", ""), number=it.get("number", ""),
            party=it.get("target") or it.get("party", ""), party_search=" ".join([it.get("target", ""), it.get("party", ""), it.get("department", "")]),
            registered_at=it.get("since"), due_at=it["deadline"], delay=_delay(it["deadline"], now),
            required=f"الرد على {noun}" if reply else "إنجاز العرض واعتماده", status=it.get("state_label", "")))
    return rows


def dist_row(r: dict) -> dict:
    """صف من distribution.follow_up (هدف توزيعة إلكترونية يحتاج تأكيد اطلاع؛ لا مهلة: المدة منذ إضافته)."""
    party = f"{r['target_label']}: {r['target_name']}"
    return _row(("dist", r["kind"], r["record_id"], r["target_type"], r["target_id"]), "dist",
                record_kind=_record_kind(r["kind"], r.get("rtype", "")), subject=r["title"], number=r["number"], party=party, party_search=party,
                registered_at=r["distributed_at"], due_at=None, delay=r.get("waiting_for"),
                required="تأكيد الاطلاع" if r["state"] == "opened" else "فتح المرفق من البرنامج ثم تأكيد الاطلاع",
                status=r["state_label"])


def visit_row(v: dict, today: date) -> dict:
    """زيارة انتهت ولا تقرير نجاح لها: الاستحقاق تاريخ نهايتها."""
    late_days = (today - v["end_date"]).days
    party = v.get("responsible") or v.get("scope") or v["company"]
    return _row(("visits", v["id"]), "visits", record_kind="زيارة", subject=" — ".join(x for x in (v["company"], v.get("subject") or v.get("visit_type")) if x),
                number="—", party=party, party_search=" ".join([v["company"], v.get("responsible", ""), v.get("scope", "")]),
                registered_at=v["start_date"], due_at=v["end_date"], delay=timedelta(days=late_days) if late_days > 0 else None,
                required="تقرير نجاح: مكاتبة صادرة مرتبطة بالزيارة", status=v["state"]["label"])


def voyage_row(d: dict, now: datetime, requirements) -> dict:
    """طلعة انتهت ولم تكتمل متطلباتها: الاستحقاق نهايتها، والمطلوب هو المتطلبات الناقصة."""
    missing = [label for key, label in requirements if not d["requirements"].get(key)]
    return _row(("voyages", d["id"]), "voyages", record_kind="طلعة إبحار", subject=d["name"] + (f" ({d['category']})" if d.get("category") else ""),
                number="—", party=d.get("category", ""), party_search=" ".join([d["name"], d.get("category", ""), d.get("topic", "")]),
                registered_at=d["start_at"], due_at=d["end_at"], delay=_delay(d["end_at"], now),
                required="استكمال: " + "، ".join(missing) if missing else "—", status=d["state"]["label"])


# ---------------------------------------------------------------- التصفية ومنع التكرار والتجميع
def apply_filters(rows: list[dict], types=None, date_from: date | None = None, date_to: date | None = None, party: str = "") -> list[dict]:
    """types: أنواع المتابعة المضمَّنة (None = كلها). الفترة بتاريخ الاستحقاق (شاملة الطرفين؛ الصف بلا استحقاق يُستبعد عند تحديد فترة).
    الجهة: كل كلمات البحث (بعد توحيد النص العربي) داخل الجهة/الشخص المعني أو جهة السجل."""
    out = []
    words = textutil.normalize(party).split()
    for r in rows:
        if types is not None and r["type"] not in types:
            continue
        if date_from or date_to:
            due = _day(r["due_at"] or (r["registered_at"] if r["type"] == "dist" else None))      # التوزيع الإلكتروني بلا مهلة: يُصفّى بتاريخ إضافته
            if due is None or (date_from and due < date_from) or (date_to and due > date_to):
                continue
        if words:
            blob = textutil.normalize(r["party"] + " " + r["party_search"])
            if not all(w in blob for w in words):
                continue
        out.append(r)
    return out


def dedupe(rows: list[dict]) -> list[dict]:
    """يمنع تكرار السجل نفسه لنفس الهدف والنوع (يبقى أول ظهور)."""
    seen, out = set(), []
    for r in rows:
        if r["key"] not in seen:
            seen.add(r["key"])
            out.append(r)
    return out


def group(rows: list[dict]) -> dict[str, list[dict]]:
    """الصفوف مجمّعة بنوع المتابعة (بترتيب TYPES)، والأكثر تأخرًا أولًا ثم الأقدم استحقاقًا."""
    out: dict[str, list[dict]] = {k: [] for k in TYPES}
    for r in rows:
        out[r["type"]].append(r)
    far = datetime.max
    for k, items in out.items():
        items.sort(key=lambda r: (-(r["delay"].total_seconds()) if r["delay"] else 0, _as_dt(r["due_at"]) or far))
    return out


def _as_dt(value):
    return value if isinstance(value, datetime) else (datetime.combine(value, datetime.min.time()) if value else None)


def summary(grouped: dict) -> dict[str, int]:
    return {k: len(v) for k, v in grouped.items()}


# ---------------------------------------------------------------- HTML (للمعاينة والطباعة وPDF وWord)
def _fmt(value) -> str:
    if isinstance(value, datetime):
        return value.strftime("%d/%m/%Y %H:%M")
    return value.strftime("%d/%m/%Y") if value else "—"


def describe_filters(types, date_from, date_to, party, selected_all: bool) -> str:
    parts = ["الأنواع: " + ("كل أنواع المتابعة" if selected_all else "، ".join(TYPES[t] for t in TYPES if t in types))]
    if date_from or date_to:
        parts.append("الاستحقاق: " + (f"من {date_from:%d/%m/%Y} " if date_from else "") + (f"إلى {date_to:%d/%m/%Y}" if date_to else ""))
    if party.strip():
        parts.append(f"الجهة/الشخص: {party.strip()}")
    return " — ".join(parts)


_CSS = ("body { font-family: 'Cairo', 'Segoe UI', Tahoma, Arial; font-size: 10pt; color: #111827; } h1 { color: #14284b; font-size: 17pt; } "
        "h2 { color: #14284b; font-size: 13pt; } p.meta { color: #475569; } th { color: #ffffff; font-size: 9pt; } td { font-size: 9pt; } "
        ".late { color: #c62828; font-weight: bold; } "
        ".dlp-stamp { color: #64748b; font-size: 8pt; border-top: 1px dashed #cbd5e1; padding-top: 4pt; margin-top: 10pt; text-align: center; }")
_WORD_CSS = ("@page WordSection1 { size: 841.9pt 595.3pt; mso-page-orientation: landscape; margin: 36pt; } "
             "div.WordSection1 { page: WordSection1; } table { border-collapse: collapse; } td, th { border: 1px solid #94a3b8; padding: 3pt; }")


def build_html(grouped: dict, meta: dict, word: bool = False) -> str:
    """مستند HTML عربي (RTL). meta: title, generated_at, by, filters, types (المضمَّنة). word=True يضيف ترويسة Word (اتجاه أفقي)."""
    esc = _html.escape
    selected = [k for k in TYPES if k in meta["types"]]
    counts = summary(grouped)
    total = sum(counts[k] for k in selected)
    by_label = esc(meta.get("by") or "—")
    gen_str = _fmt(meta["generated_at"])
    dlp_line = f"سري — للاستخدام الداخلي فقط | أصدره: {by_label} | {gen_str}"
    body = [f"<h1>{esc(meta['title'])}</h1>",
            f"<p class='meta'>تاريخ الإصدار: {gen_str} — أصدره: {by_label}<br>{esc(meta['filters'])}</p>",
            "<table border='1' cellspacing='0' cellpadding='5' width='60%'><tr bgcolor='#14284b'><th>نوع المتابعة</th><th>العدد</th></tr>"]
    body += [f"<tr><td>{esc(TYPES[k])}</td><td align='center'>{counts[k]}</td></tr>" for k in selected]
    body.append(f"<tr bgcolor='#e2e8f0'><td><b>الإجمالي</b></td><td align='center'><b>{total}</b></td></tr></table>")
    if not total:
        body.append("<p><b>لا توجد أعمال متأخرة أو غير مكتملة بهذا الاختيار.</b></p>")
    for k in selected:
        rows = grouped[k]
        if not rows:
            continue
        body.append(f"<h2>{esc(TYPES[k])} ({len(rows)})</h2>")
        body.append("<table border='1' cellspacing='0' cellpadding='4' width='100%'><tr bgcolor='#14284b'>"
                    + "".join(f"<th>{esc(c)}</th>" for c in COLUMNS) + "</tr>")
        for i, r in enumerate(rows, 1):
            delay = workflow.fmt_duration(r["delay"]) if r["delay"] else "—"
            plain = [str(i), r["record_kind"], r["subject"], r["number"], r["party"], _fmt(r["registered_at"]), _fmt(r["due_at"])]
            delay_cell = f"<td><span class='late'>{esc(delay)}</span></td>" if r["delay"] else f"<td>{esc(delay)}</td>"
            body.append("<tr>" + "".join(f"<td>{esc(str(c))}</td>" for c in plain) + delay_cell
                        + f"<td>{esc(r['required'])}</td><td>{esc(r['status'])}</td></tr>")
        body.append("</table>")
    body.append(f"<p class='dlp-stamp'>{dlp_line}</p>")
    if word:
        head = ("<meta charset='utf-8'><!--[if gte mso 9]><xml><w:WordDocument><w:View>Print</w:View><w:Zoom>100</w:Zoom></w:WordDocument></xml><![endif]-->"
                f"<style>{_CSS}{_WORD_CSS}</style>")
        return ("<html xmlns:o='urn:schemas-microsoft-com:office:office' xmlns:w='urn:schemas-microsoft-com:office:word' "
                f"xmlns='http://www.w3.org/TR/REC-html40' dir='rtl'><head>{head}</head><body dir='rtl'>"
                f"<div class='WordSection1'>{''.join(body)}</div></body></html>")
    return f"<html dir='rtl'><head><meta charset='utf-8'><style>{_CSS}</style></head><body dir='rtl'>{''.join(body)}</body></html>"


# ---------------------------------------------------------------- الجمع من القاعدة والتصدير (هنا فقط يُستعمل SQLAlchemy)
def collect(types=None, date_from: date | None = None, date_to: date | None = None, party: str = "", now: datetime | None = None) -> dict:
    """يجمع الأعمال المتأخرة/غير المكتملة من أنظمة المتابعة الحالية بصلاحية العرض، يصفّيها ويمنع تكرارها ويجمّعها بنوع المتابعة.
    يرجع {"grouped", "meta"}. الأنواع غير المحددة لا تُقرأ مصادرها أصلًا (أخف)."""
    from . import clock, distribution, reports, security, visits as vs, voyages as vo
    security.require("view")
    now = now or clock.now()
    selected = set(types) if types is not None else set(TYPES)
    rows: list[dict] = []
    if selected & {"reply", "present"}:
        pending, _done = reports.follow_up(reports.Filters(scoped=True))
        rows += item_rows(pending, now)
    if "dist" in selected:
        rows += [dist_row(r) for r in distribution.follow_up("pending", now)["rows"]]
    if "visits" in selected:
        rows += [visit_row(v, now.date()) for v in vs.list_visits(today=now.date(), scoped=True) if v["state"]["key"] == vs.NEEDS_REPORT]
    if "voyages" in selected:
        rows += [voyage_row(d, now, vo.REQUIREMENTS) for d in vo.list_voyages(now=now, scoped=True) if d["state"]["key"] == vo.NEEDS_COMPLETION]
    grouped = group(dedupe(apply_filters(rows, selected, date_from, date_to, party)))
    me = security.current()
    meta = {"title": "تقرير المتابعة — الأعمال المتأخرة وغير المكتملة", "generated_at": now, "by": (me.full_name or me.username) if me else "",
            "types": selected, "filters": describe_filters(selected, date_from, date_to, party, selected == set(TYPES))}
    return {"grouped": grouped, "meta": meta}


def unique_path(prefix: str, ext: str) -> Path:
    from . import clock
    from .database import EXPORT_DIR
    EXPORT_DIR.mkdir(parents=True, exist_ok=True)
    path = EXPORT_DIR / f"{prefix}_{date.today():%Y-%m-%d}.{ext}"
    return path if not path.exists() else EXPORT_DIR / f"{prefix}_{clock.now():%Y-%m-%d_%H%M%S}.{ext}"


def audit_export(kind: str, count: int, path: Path) -> None:
    from . import reports
    reports._audit_export(kind, count, path)


def export_word(data: dict) -> Path:
    """ملف Word (.doc بصيغة HTML يفتحه Word بتنسيقه واتجاهه الأفقي): لا مكتبة إضافية. صلاحية التصدير، ومسجَّل في سجل العمليات."""
    from . import security
    from .security import AppError
    security.require("export")
    total = sum(summary(data["grouped"])[k] for k in TYPES if k in data["meta"]["types"])
    if not total:
        raise AppError("لا توجد أعمال لتصديرها بهذا الاختيار.")
    path = unique_path("تقرير_المتابعة", "doc")
    path.write_text(build_html(data["grouped"], data["meta"], word=True), encoding="utf-8-sig")
    audit_export("follow_report_word", total, path)
    return path
