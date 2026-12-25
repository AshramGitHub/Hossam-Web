"""تقارير طاقم السفينة (Word وPDF) من البيانات الفعلية المسجلة (طلعات + مشاركون)، لا من مرفقات كشوف الطاقم القديمة.
الأنواع: أكثر الأفراد مشاركة (عدد الطلعات)، أكثر الأفراد ساعات إبحار، أكثر الأفراد أميالًا بحرية، تقرير تفصيلي عن فرد،
تقرير تفصيلي عن طلعة، وإحصائيات إجمالية للطاقم. كل التقارير عربية RTL بنفس أسلوب تقرير المتابعة (HTML → .doc لـ Word، و PDF عبر Qt).
الحساب كله من vo.person_statistics (crew_stats.aggregate_persons) فتتطابق أرقام التقارير مع شاشة الإحصائيات.
بنية التقرير: {"kind","title","meta","sections":[{"heading","columns","rows","note"}]}؛ بناء HTML نقي بلا قاعدة بيانات."""
from __future__ import annotations

import html as _html
from datetime import date, datetime
from pathlib import Path

from . import textutil

TYPES = {"top_voyages": "أكثر الأفراد مشاركة من حيث عدد الطلعات",
         "top_hours": "أكثر الأفراد من حيث ساعات الإبحار",
         "top_miles": "أكثر الأفراد من حيث الأميال البحرية",
         "person": "تقرير تفصيلي عن فرد محدد",
         "voyage": "تقرير تفصيلي عن طلعة محددة",
         "totals": "تقرير شامل للمشاركين وإحصائياتهم"}
_SORT_OF = {"top_voyages": "voyages", "top_hours": "hours", "top_miles": "miles"}
_GUI = None
NOT_RECORDED = "غير مسجل"
SHARE_NOTE = ("تُحتسب ساعات ومسافة الطلعة كاملة لكل فرد شارك فيها دون تقسيم، فلا يصح جمع الأفراد للحصول على إجمالي السفينة. "
              "القيم غير المسجلة تظهر «غير مسجل» ولا تُحتسب صفرًا.")


def _fmt(value) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, datetime):
        return f"{value:%Y-%m-%d %H:%M}"
    if isinstance(value, date):
        return f"{value:%Y-%m-%d}"
    return str(value)


def _num(value) -> str:
    if value is None:
        return NOT_RECORDED
    return f"{value:g}"


def _hours(e: dict) -> str:
    return "—" if not e["count"] else (NOT_RECORDED if not e["hours_known"] else _num(e["hours"]))


def _miles(e: dict) -> str:
    return "—" if not e["count"] else (NOT_RECORDED if not e["miles_known"] else _num(e["miles"]))


def _range_text(rng) -> str:
    a, b = rng
    if not a and not b:
        return "كل الفترات"
    return f"من {_fmt(a) if a else 'البداية'} إلى {_fmt(b) if b else 'اليوم'}"


# ---------------------------------------------------------------- بناء التقارير (يقرأ القاعدة عبر الخدمات الحالية بصلاحياتها)
def collect(kind: str, period: str = "all", custom_from: date | None = None, custom_to: date | None = None, branch_id: int | None = None,
            person_id: int | None = None, voyage_id: int | None = None, include_upcoming: bool = False, now: datetime | None = None) -> dict:
    from . import clock, security, voyages as vo
    from .security import AppError
    security.require("view")
    if kind not in TYPES:
        raise AppError("نوع تقرير غير معروف.")
    now = now or clock.now()
    me = security.current()
    meta = {"generated_at": now, "by": (me.full_name or me.username) if me else "", "filters": ""}
    sections: list[dict] = []
    if kind in _SORT_OF:
        st = vo.person_statistics(period, custom_from, custom_to, _SORT_OF[kind], branch_id, "", False, include_upcoming, now)
        persons = st["persons"]
        meta["filters"] = f"الفترة: {_range_text(st['range'])}" + (" — بتضمين الطلعات القادمة" if include_upcoming else "")
        rows = [[str(i), e["label"], textutil.CREW_CATEGORIES.get(e["crew_category"], ""), e["branch"], str(e["count"]), _hours(e), _miles(e)]
                for i, e in enumerate(persons, 1)]
        sections.append({"heading": f"{TYPES[kind]} ({len(persons)})", "columns": ["م", "الفرد (الرتبة والاسم)", "التصنيف", "الفرع", "عدد الطلعات",
                                                                          "ساعات الإبحار", "الأميال البحرية"], "rows": rows, "note": SHARE_NOTE})
    elif kind == "person":
        if not person_id:
            raise AppError("اختر الفرد.")
        st = vo.person_statistics(period, custom_from, custom_to, "voyages", None, "", True, include_upcoming, now)
        e = next((x for x in st["persons"] if x["person_id"] == person_id), None)
        if e is None:
            raise AppError("الفرد غير موجود أو معطّل.")
        meta["filters"] = f"الفترة: {_range_text(st['range'])}"
        sections.append({"heading": f"بيانات الفرد: {e['label']}", "columns": ["البيان", "القيمة"], "note": "",
                         "rows": [["الرتبة والاسم", e["label"]], ["التصنيف", textutil.CREW_CATEGORIES.get(e["crew_category"], "")],
                                  ["الفرع", e["branch"] or "—"], ["عدد الطلعات", str(e["count"])], ["إجمالي ساعات الإبحار", _hours(e)],
                                  ["إجمالي الأميال البحرية", _miles(e)]]})
        rows = [[str(i), v["name"], v["category"], _fmt(v["start_at"]), _fmt(v["end_at"]), _num(v["sea_hours"]), _num(v["nautical_miles"]), v["state_label"]]
                for i, v in enumerate(e["voyages"], 1)]
        sections.append({"heading": f"طلعات الفرد ({len(rows)}) — بيانات مشاركته في كل طلعة", "note": SHARE_NOTE, "rows": rows,
                         "columns": ["م", "الطلعة", "البند", "البداية", "النهاية", "ساعات الإبحار", "الأميال البحرية", "الحالة"]})
        meta["subject"] = e["label"]
    elif kind == "voyage":
        if not voyage_id:
            raise AppError("اختر الطلعة.")
        v = vo.get_voyage(voyage_id, now)
        members = vo.get_members(voyage_id)
        crew = v["crew"]
        meta["subject"] = v["name"]
        sections.append({"heading": f"بيانات الطلعة: {v['name']}", "columns": ["البيان", "القيمة"], "note": "",
                         "rows": [["البند", v["category"]], ["الموضوع", v.get("topic") or "—"], ["البداية", _fmt(v["start_at"])], ["النهاية", _fmt(v["end_at"])],
                                  ["الحالة", v["state"]["label"]], ["ساعات الإبحار", _num(v["sea_hours"])], ["الأميال البحرية", _num(v["nautical_miles"])],
                                  ["عدد الضباط", str(crew["officer"])], ["عدد الأفراد", str(crew["enlisted"])],
                                  ["عدد الدرجات الأخرى", str(crew["other"])], ["إجمالي المشاركين", str(crew["total"])]]})
        rows = [[str(i), m["label"], m["category_label"], m["branch"] or "—"] for i, m in enumerate(members, 1)]
        sections.append({"heading": f"كشف المشاركين ({len(rows)})", "columns": ["م", "الفرد (الرتبة والاسم)", "التصنيف", "الفرع"], "rows": rows, "note": ""})
    else:                                                                           # totals
        st = vo.person_statistics(period, custom_from, custom_to, "voyages", branch_id, "", True, include_upcoming, now)
        persons, (d_from, d_to) = st["persons"], st["range"]
        meta["filters"] = f"الفترة: {_range_text(st['range'])}"
        voyages = [v for v in vo.list_voyages("", None, None, d_from, d_to, now=now) if include_upcoming or v["state"]["key"] != vo.UPCOMING]
        known_h = [v["sea_hours"] for v in voyages if v["sea_hours"] is not None]
        known_m = [v["nautical_miles"] for v in voyages if v["nautical_miles"] is not None]
        cats = []
        for key, label in textutil.CREW_CATEGORIES.items():
            group = [e for e in persons if e["crew_category"] == key]
            cats.append([label, str(len(group)), str(sum(1 for e in group if e["count"])), str(sum(e["count"] for e in group))])
        sections.append({"heading": "إحصائيات الطلعات", "columns": ["البيان", "القيمة"], "note": "",
                         "rows": [["عدد الطلعات", str(len(voyages))], ["إجمالي ساعات الإبحار (الطلعات المسجلة)", _num(round(sum(known_h), 2)) if known_h else NOT_RECORDED],
                                  ["إجمالي الأميال البحرية (الطلعات المسجلة)", _num(round(sum(known_m), 2)) if known_m else NOT_RECORDED],
                                  ["طلعات بلا ساعات مسجلة", str(len(voyages) - len(known_h))], ["طلعات بلا أميال مسجلة", str(len(voyages) - len(known_m))]]})
        sections.append({"heading": "إحصائيات الطاقم بحسب التصنيف", "columns": ["التصنيف", "عدد الأفراد المسجلين", "شاركوا في طلعات", "إجمالي مرات المشاركة"],
                         "rows": cats + [["الإجمالي", str(len(persons)), str(sum(1 for e in persons if e["count"])), str(sum(e["count"] for e in persons))]],
                         "note": "إجمالي مرات المشاركة = مجموع طلعات كل فرد (الفرد في أكثر من طلعة يُعدّ لكل طلعة)."})
        everyone = sorted(persons, key=lambda e: (-e["count"], textutil.nat_key(e["name"])))
        sections.append({"heading": f"المشاركون وإحصائياتهم ({len(everyone)})", "note": SHARE_NOTE,
                         "columns": ["م", "الفرد (الرتبة والاسم)", "التصنيف", "الفرع", "عدد الطلعات", "ساعات الإبحار", "الأميال البحرية"],
                         "rows": [[str(i), e["label"], textutil.CREW_CATEGORIES.get(e["crew_category"], ""), e["branch"], str(e["count"]), _hours(e), _miles(e)]
                                  for i, e in enumerate(everyone, 1)]})
    meta["title"] = TYPES[kind] + (f" — {meta['subject']}" if meta.get("subject") else "")
    return {"kind": kind, "title": meta["title"], "meta": meta, "sections": sections}


def total_rows(data: dict) -> int:
    return sum(len(s["rows"]) for s in data["sections"])


# ---------------------------------------------------------------- HTML (RTL) و Word و PDF
_CSS = ("body { font-family: 'Cairo', 'Segoe UI', Tahoma, Arial; direction: rtl; } h1 { color: #14284b; font-size: 17pt; } "
        "h2 { color: #14284b; font-size: 13pt; } p.meta { color: #475569; } p.note { color: #64748b; font-size: 9pt; } "
        "th { color: #ffffff; font-size: 10pt; } td { font-size: 10pt; } "
        ".dlp-stamp { color: #64748b; font-size: 8pt; border-top: 1px dashed #cbd5e1; padding-top: 4pt; margin-top: 10pt; text-align: center; }")
_WORD_CSS = ("@page WordSection1 { size: 595.3pt 841.9pt; mso-page-orientation: portrait; margin: 40pt; } "
             "div.WordSection1 { page: WordSection1; } table { border-collapse: collapse; } td, th { border: 1px solid #94a3b8; padding: 3pt; }")


def _width(i: int, name: str, columns: list[str]) -> str:
    """عمود الترقيم ضيّق وعمود الفرد/الطلعة أعرض؛ البقية بالتساوي."""
    if name == "م":
        return " width='5%'"
    if i == 1 and columns[0] == "م":
        return " width='26%'"
    return ""


def build_html(data: dict, word: bool = False) -> str:
    esc = _html.escape
    meta = data["meta"]
    by_label = esc(meta.get("by") or "—")
    gen_str = _fmt(meta["generated_at"])
    dlp_line = f"سري — للاستخدام الداخلي فقط | أصدره: {by_label} | {gen_str}"
    body = [f"<h1>{esc(data['title'])}</h1>",
            f"<p class='meta'>تاريخ الإصدار: {gen_str} — أصدره: {by_label}"
            + (f"<br>{esc(meta['filters'])}" if meta.get("filters") else "") + "</p>"]
    for sec in data["sections"]:
        body.append(f"<h2>{esc(sec['heading'])}</h2>")
        if not sec["rows"]:
            body.append("<p><b>لا توجد بيانات مسجلة بهذا الاختيار.</b></p>")
        else:
            body.append("<table border='1' cellspacing='0' cellpadding='5' width='100%'><tr bgcolor='#14284b'>"
                        + "".join(f"<th{_width(i, c, sec['columns'])}>{esc(c)}</th>" for i, c in enumerate(sec["columns"])) + "</tr>")
            for r in sec["rows"]:
                body.append("<tr>" + "".join(f"<td>{esc(str(c))}</td>" for c in r) + "</tr>")
            body.append("</table>")
        if sec.get("note"):
            body.append(f"<p class='note'>{esc(sec['note'])}</p>")
    body.append(f"<p class='dlp-stamp'>{dlp_line}</p>")
    if word:
        head = ("<meta charset='utf-8'><!--[if gte mso 9]><xml><w:WordDocument><w:View>Print</w:View><w:Zoom>100</w:Zoom></w:WordDocument></xml><![endif]-->"
                f"<style>{_CSS}{_WORD_CSS}</style>")
        return ("<html xmlns:o='urn:schemas-microsoft-com:office:office' xmlns:w='urn:schemas-microsoft-com:office:word' "
                f"xmlns='http://www.w3.org/TR/REC-html40' dir='rtl'><head>{head}</head><body dir='rtl'>"
                f"<div class='WordSection1'>{''.join(body)}</div></body></html>")
    return f"<html dir='rtl'><head><meta charset='utf-8'><style>{_CSS}</style></head><body dir='rtl'>{''.join(body)}</body></html>"


def _check_exportable(data: dict) -> None:
    from . import security
    from .security import AppError
    security.require("voyages_manage")
    if not any(s["rows"] for s in data["sections"]):
        raise AppError("لا توجد بيانات مسجلة لتصديرها بهذا الاختيار.")


def export_word(data: dict) -> Path:
    """ملف Word (.doc بصيغة HTML يفتحه Word باتجاهه العربي) من بيانات التقرير. صلاحية التصدير، ومسجَّل في سجل العمليات."""
    from .follow_report import audit_export, unique_path
    _check_exportable(data)
    path = unique_path(f"تقرير_الطاقم_{data['kind']}", "doc")
    path.write_text(build_html(data, word=True), encoding="utf-8-sig")
    audit_export("crew_report_word", total_rows(data), path)
    return path


def export_pdf(data: dict) -> Path:
    """ملف PDF عربي RTL (QTextDocument → QPdfWriter، بلا مكتبة إضافية). صلاحية التصدير، ومسجَّل في سجل العمليات."""
    from PySide6.QtCore import QMarginsF, Qt
    from PySide6.QtGui import QFont, QPageLayout, QPageSize, QPdfWriter, QTextDocument
    from PySide6.QtGui import QGuiApplication
    from .follow_report import audit_export, unique_path
    _check_exportable(data)
    global _GUI
    if QGuiApplication.instance() is None:             # التشغيل داخل البرنامج فيه تطبيق؛ هذا لتشغيل الخدمة بلا واجهة (اختبارات/سكربت)
        _GUI = QGuiApplication([])
    path = unique_path(f"تقرير_الطاقم_{data['kind']}", "pdf")
    writer = QPdfWriter(str(path))
    writer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
    writer.setPageMargins(QMarginsF(14, 14, 14, 14), QPageLayout.Unit.Millimeter)
    writer.setTitle(data["title"])
    doc = QTextDocument()
    from . import services as sv
    doc.setDefaultFont(QFont(sv.get_app_font(), 10))
    option = doc.defaultTextOption()
    option.setTextDirection(Qt.LayoutDirection.RightToLeft)
    doc.setDefaultTextOption(option)
    doc.setHtml(build_html(data))
    doc.print_(writer)
    audit_export("crew_report_pdf", total_rows(data), path)
    return path
