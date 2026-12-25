"""التقرير الصباحي (موقف متأخرات المركب للقائد):
تجميع شامل ومُقسّم حسب:
1) الأفرع   2) الأقسام   3) الضباط   4) الأعمال الإضافية
مع تمييز واضح بالألوان لنوع كل بند متأخر: رد / عرض / توزيعة إلكترونية / زيارة تحتاج متابعة أو تقرير.
البيانات مأخوذة مباشرة من أنظمة المتابعة الرسمية (reports.follow_up + distribution.pending_followup + visits)."""
from __future__ import annotations

from html import escape
from pathlib import Path

from . import clock, distribution, reports, security, services as sv, visits as vs, workflow

GROUPS = (
    ("branch", "🏢  الأفرع", "الفرع"),
    ("department", "🗂  الأقسام", "القسم"),
    ("person", "👤  الضباط", "الضابط"),
    ("position", "⭐  الأعمال الإضافية", "العمل الإضافي"),
)

# ألوان متناسقة ومميزة لكل نوع متأخر (نص + خلفية فاتحة + إطار للجدول والـ PDF)
TYPE_META = {
    "reply":   {"label": "ردود",    "short": "رد",     "icon": "↩", "fg": "#c2410c", "bg": "#fff7ed", "border": "#fdba74", "accent": "#ea580c"},
    "present": {"label": "عرض",     "short": "عرض",    "icon": "👁", "fg": "#5b21b6", "bg": "#f5f3ff", "border": "#c4b5fd", "accent": "#7c3aed"},
    "dist":    {"label": "توزيعات", "short": "توزيعة", "icon": "📬", "fg": "#0369a1", "bg": "#f0f9ff", "border": "#7dd3fc", "accent": "#0284c7"},
    "visit":   {"label": "زيارات",  "short": "زيارة",  "icon": "🏢", "fg": "#0f766e", "bg": "#f0fdfa", "border": "#5eead4", "accent": "#0d9488"},
}
ALL_TYPES = ("reply", "present", "dist", "visit")

KIND_LABELS = {"correspondence": "مكاتبة", "signal": "إشارة", "visit": "زيارة"}


def collect(scoped: bool = False) -> dict:
    """يجمع متأخرات المركب مقسّمة إلى 4 جداول (الأفرع / الأقسام / الضباط / الأعمال الإضافية) بنفس ترتيب إدارة القوائم."""
    security.require("view")
    now = clock.now()

    # تجهيز القوائم المرجعية بالترتيب الرسمي من إدارة القوائم
    branches_map = {b.id: b.name for b in sv.lookup_list("branch", active_only=False)}
    tables: dict[str, dict[int, dict]] = {}
    ordered_ids: dict[str, list[int]] = {}
    for gtype, _title, _one in GROUPS:
        objs = sv.lookup_list(gtype, active_only=False)
        ordered_ids[gtype] = [o.id for o in objs]
        tmap: dict[int, dict] = {}
        for o in objs:
            extra = ""
            if gtype in ("department", "person") and getattr(o, "branch_id", None):
                extra = branches_map.get(o.branch_id, "")
            tmap[o.id] = {
                "id": o.id, "name": getattr(o, "label", o.name), "extra": extra,
                "active": bool(getattr(o, "is_active", True)),
                "reply": 0, "present": 0, "dist": 0, "visit": 0, "total": 0,
                "items": [], "_seen": set(),
            }
        tables[gtype] = tmap

    def _add(gtype: str, tid: int | None, item_type: str, dedup_key: tuple, item: dict) -> None:
        if gtype not in tables or not tid:
            return
        row = tables[gtype].get(tid)
        if row is None:
            return
        full_key = (item_type, dedup_key)
        if full_key in row["_seen"]:
            return
        row["_seen"].add(full_key)
        row[item_type] += 1
        row["total"] += 1
        row["items"].append(item)

    # 1) الردود وحالات العرض المفتوحة (من مركز المتابعة)
    open_items, _done = reports.follow_up(reports.Filters(scoped=scoped), honor_view_as=scoped)
    for it in open_items:
        tt, tid = it.get("target_type"), it.get("target_id")
        if tt not in tables or not tid:
            continue
        is_reply = (it.get("purpose") == "response" or it.get("category") == "الرد" or str(it.get("category", "")).startswith("رد من"))
        itype = "reply" if is_reply else "present"
        since = it.get("since")
        age_sec = max((now - since).total_seconds(), 0.0) if since else 0.0
        _add(tt, tid, itype, (it["kind"], it["record_id"]), {
            "type": itype,
            "type_label": TYPE_META[itype]["label"],
            "kind": it["kind"],
            "kind_label": KIND_LABELS.get(it["kind"], it["kind"]),
            "record_id": it["record_id"],
            "number": str(it.get("number") or ""),
            "title": it.get("title") or "",
            "wait_text": it.get("overdue") or (workflow.fmt_duration(now - since) if since else ""),
            "age_sec": age_sec,
            "state_label": it.get("state_label") or "",
        })

    # 2) التوزيعات الإلكترونية غير المؤكّدة
    dist_pending = distribution.pending_followup(honor_view_as=scoped) if scoped else _all_pending_dist()
    for r in dist_pending:
        tt, tid = r.get("target_type"), r.get("target_id")
        if tt not in tables or not tid:
            continue
        wt = r.get("waiting_for")
        age_sec = max(wt.total_seconds(), 0.0) if wt else 0.0
        _add(tt, tid, "dist", (r["kind"], r["record_id"]), {
            "type": "dist",
            "type_label": TYPE_META["dist"]["label"],
            "kind": r["kind"],
            "kind_label": r.get("kind_label") or KIND_LABELS.get(r["kind"], ""),
            "record_id": r["record_id"],
            "number": str(r.get("number") or ""),
            "title": r.get("title") or "",
            "wait_text": workflow.fmt_duration(wt) if wt else "لحظات",
            "age_sec": age_sec,
            "state_label": r.get("reason") or r.get("state_label") or "لم يؤكّد الاطلاع",
        })

    # 3) الزيارات التي تحتاج تقرير نجاح / متابعة
    all_visits = vs.list_visits()
    if scoped:
        all_visits = vs.in_view_scope(all_visits, honor_view_as=True)
    for v in all_visits:
        if not vs.needs_followup(v):
            continue
        targets: list[tuple[str, int]] = []
        owner = v.get("report_owner")
        if owner and owner.get("type") in tables and owner.get("id"):
            targets.append((owner["type"], owner["id"]))
        for t in v.get("targets", []):
            if t.get("type") in tables and t.get("id"):
                targets.append((t["type"], t["id"]))
        if v.get("responsible_person_id"):
            targets.append(("person", v["responsible_person_id"]))
        if not targets:
            continue
        days_late = max((now.date() - v["end_date"]).days, 0) if v["state"]["key"] == vs.NEEDS_REPORT else 0
        wait_txt = f"متأخر {days_late} يوم" if days_late else v["state"]["label"]
        item = {
            "type": "visit",
            "type_label": TYPE_META["visit"]["label"],
            "kind": "visit",
            "kind_label": "زيارة",
            "record_id": v["id"],
            "number": str(v["id"]),
            "title": f"{v['company']} — {v['subject']}",
            "wait_text": wait_txt,
            "age_sec": float(days_late * 86400),
            "state_label": v["state"]["label"],
        }
        for tt, tid in targets:
            _add(tt, tid, "visit", ("visit", v["id"]), item)

    # تجهيز الجداول الأربعة النهائية بنفس ترتيب إدارة القوائم
    sections: dict[str, list[dict]] = {}
    totals = {"reply": 0, "present": 0, "dist": 0, "visit": 0, "total": 0}
    for gtype, _title, _one in GROUPS:
        rows = []
        for oid in ordered_ids[gtype]:
            r = tables[gtype][oid]
            r.pop("_seen", None)
            if not r["active"] and r["total"] == 0:
                continue
            r["items"].sort(key=lambda x: -x["age_sec"])
            rows.append(r)
        sections[gtype] = rows

    # إجمالي عام للمركب (بلا تكرار عبر السجلات)
    totals["reply"] = sum(1 for it in open_items if (it.get("purpose") == "response" or it.get("category") == "الرد" or str(it.get("category", "")).startswith("رد من")))
    totals["present"] = len(open_items) - totals["reply"]
    totals["dist"] = len(dist_pending)
    totals["visit"] = sum(1 for v in all_visits if vs.needs_followup(v))
    totals["total"] = totals["reply"] + totals["present"] + totals["dist"] + totals["visit"]

    me = security.current()
    return {
        "generated_at": now,
        "by": (me.full_name or me.username) if me else "",
        "scoped": scoped,
        "totals": totals,
        "sections": sections,
    }


def _all_pending_dist() -> list[dict]:
    """كل التوزيعات الإلكترونية غير المؤكدة على مستوى المركب (بغض النظر عن وضع «ما يخص حسابي» الحالي)."""
    from . import viewscope
    me = security.current()
    if me is None:
        return []
    old_mode = viewscope.get_mode()
    if old_mode == viewscope.ALL:
        return distribution.pending_followup(honor_view_as=False)
    # لو الحساب غير مدير يرى نطاقه؛ لو مدير في وضع mine نعيد الاستدعاء على وضع ALL لعرض كامل المركب
    return distribution.pending_followup(honor_view_as=False) if me.role != "admin" else _admin_all_pending_dist()


def _admin_all_pending_dist() -> list[dict]:
    from . import viewscope
    with viewscope.request_view_as(None):
        orig = viewscope.get_mode
        viewscope.get_mode = lambda: viewscope.ALL
        try:
            return distribution.pending_followup(honor_view_as=False)
        finally:
            viewscope.get_mode = orig


def export_excel(data: dict, only_with_delays: bool = True) -> Path:
    """تصدير التقرير الصباحي إلى Excel (ملخص المركب + 4 أوراق: الأفرع، الأقسام، الضباط، الأعمال الإضافية)."""
    security.require("view")
    pd = reports._pd()
    t = data["totals"]
    summary = pd.DataFrame([
        {"البيان": "تاريخ ووقت البيان", "القيمة": data["generated_at"].strftime("%d/%m/%Y %H:%M")},
        {"البيان": "إجمالي المتأخرات على المركب", "القيمة": t["total"]},
        {"البيان": "↩ ردود مفتوحة", "القيمة": t["reply"]},
        {"البيان": "👁 حالات عرض مفتوحة", "القيمة": t["present"]},
        {"البيان": "📬 توزيعات إلكترونية لم يُؤكَّد اطلاعها", "القيمة": t["dist"]},
        {"البيان": "🏢 زيارات تحتاج تقرير/متابعة", "القيمة": t["visit"]},
    ])
    sheets = {"ملخص المركب": summary}
    sheet_names = {"branch": "الأفرع", "department": "الأقسام", "person": "الضباط", "position": "الأعمال الإضافية"}
    for gtype, _title, one in GROUPS:
        rows = data["sections"].get(gtype, [])
        if only_with_delays:
            rows = [r for r in rows if r["total"] > 0]
        recs = []
        for idx, r in enumerate(rows, 1):
            row_d = {
                "#": idx,
                one: r["name"],
                "الإجمالي": r["total"],
                "↩ ردود": r["reply"],
                "👁 عرض": r["present"],
                "📬 توزيعات": r["dist"],
                "🏢 زيارات": r["visit"],
            }
            if gtype in ("department", "person"):
                row_d["الفرع"] = r["extra"] or "—"
            recs.append(row_d)
        cols = ["#", one] + (["الفرع"] if gtype in ("department", "person") else []) + ["الإجمالي", "↩ ردود", "👁 عرض", "📬 توزيعات", "🏢 زيارات"]
        sheets[sheet_names[gtype]] = pd.DataFrame(recs, columns=cols) if recs else pd.DataFrame(columns=cols)
    path = reports._unique_path("التقرير_الصباحي_موقف_المركب")
    reports._write(path, sheets)
    reports._audit_export("morning_report", t["total"], path)
    return path


def build_html(
    data: dict,
    *,
    only_with_delays: bool = True,
    groups: list[str] | None = None,
    types: list[str] | None = None,
    show_kpis: bool = True,
    include_details: bool = False,
    selected_only: tuple[str, int] | None = None,
    custom_title: str = "",
    show_signature: bool = True,
    selected_group: str | None = None,
    for_browser: bool = False,
) -> str:
    """HTML عربي RTL متوافق 100% مع QTextDocument + QPdfWriter (وعند for_browser=True للمتصفح والطباعة المباشرة)."""
    active_types = [t for t in ALL_TYPES if (types is None or t in types)] or list(ALL_TYPES)
    if selected_only is not None:
        chosen_groups = [g for g in GROUPS if g[0] == selected_only[0]]
    elif groups is not None:
        chosen_groups = [g for g in GROUPS if g[0] in groups]
    elif selected_group is not None:
        chosen_groups = [g for g in GROUPS if g[0] == selected_group]
    else:
        chosen_groups = list(GROUPS)
    if not chosen_groups:
        chosen_groups = list(GROUPS)

    t = data["totals"]
    dt = data["generated_at"].strftime("%d/%m/%Y — %H:%M")
    sub_note = custom_title.strip() or "بيان متأخرات المركب مقسّم حسب الجهات والأنواع"
    filtered_total = sum(t.get(k, 0) for k in active_types)

    css = (
        "body { font-family: 'Cairo', 'Segoe UI', Tahoma, Arial; direction: rtl; color: #0f172a; font-size: 10pt; margin: 16px; }"
        "h1 { color: #ffd27a; font-size: 15pt; margin: 0; }"
        "h2 { color: #0f2547; font-size: 12pt; margin-top: 12pt; margin-bottom: 4pt; }"
        "p { margin: 2pt 0; }"
        "table { border-collapse: collapse; }"
        "th { color: #ffffff; font-size: 9.5pt; font-weight: bold; }"
        "td { font-size: 9.5pt; }"
        ".det-head { color: #0f2547; font-size: 10pt; font-weight: bold; margin-top: 6pt; margin-bottom: 3pt; }"
        ".zero { color: #94a3b8; }"
        "@media print { .no-print { display: none !important; } body { margin: 8px; } }"
    )

    parts = [
        f"<html dir='rtl' lang='ar'><head><meta charset='utf-8'><title>التقرير الصباحي — موقف متأخرات المركب</title><style>{css}</style></head><body dir='rtl'>",
        ("<div class='no-print' style='text-align:left;margin-bottom:10px;'>"
         "<button onclick='window.print()' style='background:#0f2547;color:#ffd27a;border:1px solid #d4a017;border-radius:8px;padding:7px 16px;font-weight:bold;cursor:pointer;'>🖨 طباعة / حفظ PDF</button>"
         "</div>" if for_browser else ""),
        # شريط الرأس القيادي (جدول بـ bgcolor مضمون في QTextDocument والمتصفح)
        "<table width='100%' cellspacing='0' cellpadding='8' border='0' bgcolor='#0f2547'>"
        "<tr><td align='center'>"
        "<div style='font-size:15pt; font-weight:bold; color:#ffd27a;'>☀ التقرير الصباحي — موقف متأخرات المركب</div>"
        f"<div style='font-size:10pt; color:#e2e8f0; margin-top:2pt;'>{escape(sub_note)}</div>"
        f"<div style='font-size:9pt; color:#cbd5e1; margin-top:2pt;'>سجم القدير &nbsp;|&nbsp; تاريخ ووقت البيان: {escape(dt)}</div>"
        "</td></tr></table><br>",
    ]

    def _rtl_row(cells: list[str]) -> str:
        """المتصفح يعرض dir='rtl' طبيعيًا، بينما QTextDocument يرسم الخلايا من اليسار لليمين فنُعكسها له فقط."""
        return "".join(cells) if for_browser else "".join(reversed(cells))

    if show_kpis:
        kpi_cells = [
            f"<td align='center' bgcolor='#fef2f2' style='color:#b91c1c; padding:6pt;'>"
            f"<div style='font-size:14pt; font-weight:bold;'>{filtered_total}</div>"
            f"<div style='font-size:9pt; font-weight:bold;'>إجمالي المتأخرات</div></td>"
        ]
        for tk in active_types:
            m = TYPE_META[tk]
            kpi_cells.append(
                f"<td align='center' bgcolor='{m['bg']}' style='color:{m['fg']}; padding:6pt;'>"
                f"<div style='font-size:14pt; font-weight:bold;'>{t.get(tk, 0)}</div>"
                f"<div style='font-size:9pt; font-weight:bold;'>{m['icon']} {m['label']}</div></td>"
            )
        parts.append("<table width='100%' border='1' cellspacing='0' cellpadding='5' style='border-color:#cbd5e1;'><tr>"
                     + _rtl_row(kpi_cells) + "</tr></table><br>")

    for gtype, title, one in chosen_groups:
        raw_rows = data["sections"].get(gtype, [])
        if selected_only is not None and selected_only[0] == gtype:
            raw_rows = [r for r in raw_rows if r["id"] == selected_only[1]]

        rows = []
        for r in raw_rows:
            row_tot = sum(r.get(tk, 0) for tk in active_types)
            if only_with_delays and selected_only is None and row_tot == 0:
                continue
            rows.append((r, row_tot))

        parts.append(
            f"<table width='100%' cellspacing='0' cellpadding='4' border='0' bgcolor='#eef2f7'>"
            f"<tr><td align='right' style='color:#0f2547; font-size:11.5pt; font-weight:bold;'>{escape(title)} ({len(rows)})</td></tr></table>"
        )
        if not rows:
            parts.append("<p style='color:#15803d; font-weight:bold;'>✔ لا توجد متأخرات مطابقة للخيارات المحددة في هذا القسم.</p><br>")
            continue

        has_branch = gtype in ("department", "person")
        head_cells = ["<th align='center' width='5%'>#</th>", f"<th align='right'>{escape(one)}</th>"]
        if has_branch:
            head_cells.append("<th align='right'>الفرع</th>")
        head_cells.append("<th align='center' width='10%'>الإجمالي</th>")
        for tk in active_types:
            head_cells.append(f"<th align='center'>{TYPE_META[tk]['icon']} {TYPE_META[tk]['label']}</th>")

        parts.append(
            "<table width='100%' border='1' cellspacing='0' cellpadding='5'>"
            "<tr bgcolor='#16315c'>" + _rtl_row(head_cells) + "</tr>"
        )
        for idx, (r, row_tot) in enumerate(rows, 1):
            row_bg = "#ffffff" if idx % 2 else "#f8fafc"
            tot_bg, tot_fg = ("#fef2f2", "#b91c1c") if row_tot else ("#f0fdf4", "#15803d")
            row_cells = [
                f"<td align='center'>{idx}</td>",
                f"<td align='right'><b>{escape(r['name'])}</b></td>",
            ]
            if has_branch:
                row_cells.append(f"<td align='right'>{escape(r['extra'] or '—')}</td>")
            row_cells.append(f"<td align='center' bgcolor='{tot_bg}' style='color:{tot_fg}; font-weight:bold;'>{row_tot}</td>")
            for tk in active_types:
                v = r.get(tk, 0)
                if v:
                    m = TYPE_META[tk]
                    row_cells.append(f"<td align='center' bgcolor='{m['bg']}' style='color:{m['fg']}; font-weight:bold;'>{v}</td>")
                else:
                    row_cells.append("<td align='center' class='zero'>—</td>")
            parts.append(f"<tr bgcolor='{row_bg}'>" + _rtl_row(row_cells) + "</tr>")
        parts.append("</table><br>")

        if include_details:
            for r, _row_tot in rows:
                det_items = [it for it in r.get("items", []) if it["type"] in active_types]
                if not det_items:
                    continue
                parts.append(f"<p class='det-head' align='right'>▸ تفاصيل متأخرات «{escape(r['name'])}» ({len(det_items)} بند):</p>")
                det_heads = [
                    "<th align='center' width='11%'>النوع</th>",
                    "<th align='center' width='9%'>الوحدة</th>",
                    "<th align='center' width='10%'>الرقم</th>",
                    "<th align='right'>الموضوع / العنوان</th>",
                    "<th align='center' width='14%'>مدة الانتظار</th>",
                    "<th align='right' width='16%'>الحالة</th>",
                ]
                parts.append(
                    "<table width='100%' border='1' cellspacing='0' cellpadding='4'>"
                    "<tr bgcolor='#334155'>" + _rtl_row(det_heads) + "</tr>"
                )
                for it in det_items:
                    m = TYPE_META[it["type"]]
                    det_cells = [
                        f"<td align='center' style='color:{m['fg']}; font-weight:bold;'>{m['icon']} {m['short']}</td>",
                        f"<td align='center'>{escape(it['kind_label'])}</td>",
                        f"<td align='center'>{escape(it['number'])}</td>",
                        f"<td align='right'>{escape(it['title'])}</td>",
                        f"<td align='center'>{escape(it['wait_text'] or '—')}</td>",
                        f"<td align='right'>{escape(it['state_label'])}</td>",
                    ]
                    parts.append(f"<tr bgcolor='{m['bg']}'>" + _rtl_row(det_cells) + "</tr>")
                parts.append("</table><br>")

    if show_signature:
        by_txt = escape(data.get("by") or "—")
        sig_cells = [
            f"<td align='right' style='font-size:9.5pt;'><b>أُعدّ بمعرفة:</b> {by_txt}</td>",
            f"<td align='center' style='font-size:9.5pt;'><b>التاريخ:</b> {escape(data['generated_at'].strftime('%d/%m/%Y'))}</td>",
            "<td align='left' style='font-size:9.5pt;'><b>يعتمد / القائد:</b> ______________________</td>",
        ]
        parts.append(
            "<br><table width='100%' border='0' cellspacing='0' cellpadding='6' bgcolor='#f8fafc'>"
            "<tr>" + _rtl_row(sig_cells) + "</tr></table>"
        )

    parts.append("</body></html>")
    return "".join(parts)


def export_pdf(
    data: dict,
    *,
    only_with_delays: bool = True,
    groups: list[str] | None = None,
    types: list[str] | None = None,
    show_kpis: bool = True,
    include_details: bool = False,
    selected_only: tuple[str, int] | None = None,
    custom_title: str = "",
    show_signature: bool = True,
    selected_group: str | None = None,
) -> Path:
    """تصدير التقرير الصباحي إلى PDF عربي RTL عبر QPdfWriter (يعمل بدون طابعة افتراضية وبخطوط واضحة)."""
    security.require("view")
    from PySide6.QtCore import QMarginsF, Qt
    from PySide6.QtGui import QFont, QPageLayout, QPageSize, QPdfWriter, QTextDocument

    path = reports._unique_path("التقرير_الصباحي_موقف_المركب").with_suffix(".pdf")
    if path.exists():
        path = path.with_name(f"التقرير_الصباحي_موقف_المركب_{clock.now():%Y-%m-%d_%H%M%S}.pdf")

    writer = QPdfWriter(str(path))
    writer.setPageSize(QPageSize(QPageSize.PageSizeId.A4))
    writer.setPageOrientation(
        QPageLayout.Orientation.Landscape if include_details else QPageLayout.Orientation.Portrait
    )
    writer.setPageMargins(QMarginsF(12, 12, 12, 12), QPageLayout.Unit.Millimeter)
    writer.setTitle("التقرير الصباحي — موقف متأخرات المركب")

    doc = QTextDocument()
    doc.setDefaultFont(QFont(sv.get_app_font(), 10))
    opt = doc.defaultTextOption()
    opt.setTextDirection(Qt.LayoutDirection.RightToLeft)
    doc.setDefaultTextOption(opt)
    doc.setHtml(build_html(
        data,
        only_with_delays=only_with_delays,
        groups=groups,
        types=types,
        show_kpis=show_kpis,
        include_details=include_details,
        selected_only=selected_only,
        custom_title=custom_title,
        show_signature=show_signature,
        selected_group=selected_group,
    ))
    doc.print_(writer)
    reports._audit_export("morning_report_pdf", data["totals"]["total"], path)
    return path
