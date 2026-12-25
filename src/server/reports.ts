import * as XLSX from 'xlsx';
import type { RecordKind, User } from './store.ts';
import { store } from './store.ts';
import { escapeHtml, nowIso, sanitizeSpreadsheetCell, todayIso } from './textutil.ts';

export interface DashQuery {
  kind?: string;
  seen?: string;
  text?: string;
  date_from?: string;
  date_to?: string;
  branch_id?: number | null;
  origin_entity_id?: number | null;
  intended_entity_id?: number | null;
  recipient_entity_id?: number | null;
}

export function buildDashboard(user: User, kindFilter = '', q: DashQuery = {}) {
  store.require(user, 'view');
  const scopeUser = store.effectiveTargetUser(user, null, false);
  const effKind = q.kind || kindFilter || '';
  const textQ = (q.text || '').trim().toLowerCase();

  const baseRecs = store.data.records.filter((r) => {
    if (r.is_deleted) return false;
    if (effKind && r.kind !== effKind) return false;
    if (!store.recordMatchesScope(r, scopeUser)) return false;
    if (textQ && !`${r.number} ${r.title} ${r.party} ${r.notes}`.toLowerCase().includes(textQ)) return false;
    if (q.date_from && r.date && r.date < q.date_from) return false;
    if (q.date_to && r.date && r.date > q.date_to) return false;
    if (q.branch_id && !(r.targets?.branch || []).includes(q.branch_id)) return false;
    if (q.origin_entity_id && r.origin_entity_id !== q.origin_entity_id) return false;
    if (q.intended_entity_id && !(r.directed_entity_ids || []).includes(q.intended_entity_id) && r.intended_entity_id !== q.intended_entity_id) return false;
    if (q.recipient_entity_id && r.recipient_entity_id !== q.recipient_entity_id && !(r.recipient_entity_ids || []).includes(q.recipient_entity_id)) return false;
    return true;
  });

  const seenCounts = {
    all: baseRecs.length,
    seen: baseRecs.filter((r) => r.seen_by_co).length,
    unseen: baseRecs.filter((r) => !r.seen_by_co).length,
  };

  const recs = baseRecs.filter((r) => {
    if (q.seen === 'seen') return r.seen_by_co;
    if (q.seen === 'unseen') return !r.seen_by_co;
    return true;
  });

  const brief = (r: (typeof recs)[number]) => ({
    id: r.id,
    record_id: r.id,
    kind: r.kind,
    type: r.type,
    number: r.number,
    title: r.title,
    party: r.party,
    date: r.date,
    status: r.status,
  });

  const openPres = store.data.presentations.filter((p) => !p.completed_at && p.purpose !== 'response');
  const donePres = store.data.presentations.filter((p) => Boolean(p.completed_at) && p.purpose !== 'response');
  const openResp = store.data.presentations.filter((p) => !p.completed_at && p.purpose === 'response');
  const doneResp = store.data.presentations.filter((p) => Boolean(p.completed_at) && p.purpose === 'response');
  const recIds = new Set(recs.map((r) => `${r.kind}:${r.id}`));
  const recMap = new Map(recs.map((r) => [`${r.kind}:${r.id}`, r]));

  const mkInd = (key: string, label: string, color: string, list: typeof recs) => ({
    key,
    label,
    color,
    items: list.map(brief),
  });

  const corrIn = recs.filter((r) => r.kind === 'correspondence' && r.type === 'وارد');
  const corrOut = recs.filter((r) => r.kind === 'correspondence' && r.type === 'صادر');
  const sigIn = recs.filter((r) => r.kind === 'signal' && r.type === 'وارد');
  const sigOut = recs.filter((r) => r.kind === 'signal' && r.type === 'صادر');
  const respReq = recs.filter((r) => r.response_required);
  const respDone = respReq.filter((r) => r.response_status === 'done' || r.response_status === 'issued' || r.status === 'مغلق');
  const respPend = respReq.filter((r) => !respDone.includes(r));
  const withAtts = recs.filter((r) => store.data.attachments.some((a) => a.kind === r.kind && a.record_id === r.id));

  const taskPendItems = openPres
    .filter((p) => recIds.has(`${p.kind}:${p.record_id}`))
    .map((p) => ({ ...brief(recMap.get(`${p.kind}:${p.record_id}`)!), target: p.target_name }));
  const taskDoneItems = donePres
    .filter((p) => recIds.has(`${p.kind}:${p.record_id}`))
    .map((p) => ({ ...brief(recMap.get(`${p.kind}:${p.record_id}`)!), target: p.target_name }));
  const rtaskPendItems = openResp
    .filter((p) => recIds.has(`${p.kind}:${p.record_id}`))
    .map((p) => ({ ...brief(recMap.get(`${p.kind}:${p.record_id}`)!), target: p.target_name }));
  const rtaskDoneItems = doneResp
    .filter((p) => recIds.has(`${p.kind}:${p.record_id}`))
    .map((p) => ({ ...brief(recMap.get(`${p.kind}:${p.record_id}`)!), target: p.target_name }));

  const indicators: Record<string, { key: string; label: string; color: string; items: unknown[] }> = {
    correspondence_وارد: mkInd('correspondence_وارد', 'مكاتبات واردة', '#1d4ed8', corrIn),
    correspondence_صادر: mkInd('correspondence_صادر', 'مكاتبات صادرة', '#0369a1', corrOut),
    signal_وارد: mkInd('signal_وارد', 'إشارات واردة', '#6d28d9', sigIn),
    signal_صادر: mkInd('signal_صادر', 'إشارات صادرة', '#7c3aed', sigOut),
    resp_required: mkInd('resp_required', 'تتطلب رداً', '#2563eb', respReq),
    resp_done: mkInd('resp_done', 'تم الرد عليها', '#15803d', respDone),
    resp_pending: mkInd('resp_pending', 'بانتظار الرد', '#d97706', respPend),
    with_attachments: mkInd('with_attachments', 'بها مرفقات', '#0f766e', withAtts),
    task_done: { key: 'task_done', label: 'عروض مكتملة', color: '#15803d', items: taskDoneItems },
    task_pending: { key: 'task_pending', label: 'عروض معلّقة', color: '#d97706', items: taskPendItems },
    rtask_done: { key: 'rtask_done', label: 'مهام رد مكتملة', color: '#15803d', items: rtaskDoneItems },
    rtask_pending: { key: 'rtask_pending', label: 'مهام رد معلّقة', color: '#c62828', items: rtaskPendItems },
  };

  // Charts
  const groupCount = (items: typeof recs, labelFn: (r: (typeof recs)[number]) => string, color: string) => {
    const map = new Map<string, typeof recs>();
    for (const r of items) {
      const lbl = labelFn(r);
      if (!lbl) continue;
      if (!map.has(lbl)) map.set(lbl, []);
      map.get(lbl)!.push(r);
    }
    return Array.from(map.entries())
      .sort((a, b) => b[1].length - a[1].length)
      .slice(0, 8)
      .map(([label, arr]) => ({ label, series: [['العدد', color, arr.length, arr.map(brief)]] }));
  };

  const monthlyMap = new Map<string, { inArr: typeof recs; outArr: typeof recs }>();
  for (const r of recs) {
    const ym = (r.date || '').slice(0, 7);
    if (!ym) continue;
    if (!monthlyMap.has(ym)) monthlyMap.set(ym, { inArr: [], outArr: [] });
    if (r.type === 'وارد') monthlyMap.get(ym)!.inArr.push(r);
    else monthlyMap.get(ym)!.outArr.push(r);
  }
  const monthlyChart = Array.from(monthlyMap.entries())
    .sort((a, b) => b[0].localeCompare(a[0]))
    .slice(0, 6)
    .reverse()
    .map(([label, v]) => ({
      label,
      series: [
        ['وارد', '#1d4ed8', v.inArr.length, v.inArr.map(brief)],
        ['صادر', '#0f766e', v.outArr.length, v.outArr.map(brief)],
      ],
    }));

  const charts = {
    monthly: monthlyChart,
    origin: groupCount(recs.filter((r) => r.type === 'وارد'), (r) => r.party, '#1d4ed8'),
    recipient: groupCount(recs.filter((r) => r.type === 'صادر'), (r) => r.party, '#0f766e'),
    branch: [] as unknown[],
    department: groupCount(recs, (r) => r.department, '#6d28d9'),
    person: [] as unknown[],
  };

  const visits = store.data.visits
    .filter((v) => !v.is_deleted && store.visitMatchesScope(v, scopeUser))
    .map((v) => ({ ...v, company: store.getLookupName('company', v.company_id) || '', state: store.visitState(v) }));

  const upcomingVisits = visits.filter((v) => v.state.key === 'upcoming');
  const nearestVisit = upcomingVisits.sort((a, b) => (a.start_date || '').localeCompare(b.start_date || ''))[0] || null;

  const voyages = store.data.voyages
    .filter((v) => !v.is_deleted && store.voyageMatchesScope(v, scopeUser))
    .map((v) => ({ ...v, state: store.voyageState(v) }));

  const totalHours = Number(
    voyages.reduce((acc, v) => acc + (typeof v.sea_hours === 'number' ? v.sea_hours : 0), 0).toFixed(1)
  );
  const totalMiles = Number(
    voyages.reduce((acc, v) => acc + (typeof v.nautical_miles === 'number' ? v.nautical_miles : 0), 0).toFixed(1)
  );

  // Pending electronic distributions count
  const distPending = store.data.distributions.filter((d) => {
    if (d.confirmed_at) return false;
    const rec = store.data.records.find((r) => r.kind === d.kind && r.id === d.record_id && !r.is_deleted);
    if (!rec) return false;
    if (scopeUser && !store.userMatchesTarget(scopeUser, d.target_type, d.target_id)) return false;
    return true;
  }).length;

  return {
    dashboard: {
      total: recs.length,
      incoming: recs.filter((r) => r.type === 'وارد').length,
      outgoing: recs.filter((r) => r.type === 'صادر').length,
      overdue: recs.filter((r) => store.isRecordOverdue(r)).length,
      pending_responses: respPend.length,
      response_pending: respPend.length,
      indicators,
      charts,
    },
    seen_counts: seenCounts,
    dist_pending: distPending,
    visits_summary: {
      total: visits.length,
      needs_report: visits.filter((v) => v.state.key === 'needs_report').length,
      ongoing: visits.filter((v) => v.state.key === 'today' || v.state.key === 'ongoing').length,
      upcoming: upcomingVisits.length,
      completed: visits.filter((v) => v.state.key === 'completed').length,
      followup: visits.filter((v) => v.state.key === 'needs_report' || v.state.key === 'ongoing').length,
      nearest: nearestVisit,
    },
    voyages_summary: {
      count: voyages.length,
      hours: totalHours,
      miles: totalMiles,
      needs_completion: voyages.filter((v) => v.state.key === 'needs_completion').length,
      ongoing: voyages.filter((v) => v.state.key === 'ongoing').length,
    },
    unread_notifications: store.notificationCount(user),
  };
}

export function exportDashboardExcel(user: User, q: DashQuery = {}): Buffer {
  store.require(user, 'export');
  const res = buildDashboard(user, q.kind || '', q);
  const rows = Object.values(res.dashboard.indicators).map((ind) => ({
    'المؤشر': sanitizeSpreadsheetCell(ind.label),
    'العدد': ind.items.length,
  }));
  rows.push({ 'المؤشر': 'زيارات تحتاج تقرير نجاح', 'العدد': res.visits_summary.needs_report });
  rows.push({ 'المؤشر': 'طلعات تحتاج استكمال', 'العدد': res.voyages_summary.needs_completion });
  rows.push({ 'المؤشر': 'توزيعات بانتظار التأكيد', 'العدد': res.dist_pending });
  const ws = XLSX.utils.json_to_sheet(rows);
  const wb = XLSX.utils.book_new();
  XLSX.utils.book_append_sheet(wb, ws, 'ملخص اللوحة');
  return XLSX.write(wb, { type: 'buffer', bookType: 'xlsx' }) as Buffer;
}

export function buildFollowupData(user: User, viewAsId: number | null) {
  store.require(user, 'view');
  const scopeUser = store.effectiveTargetUser(user, viewAsId, true);
  const now = nowIso();

  const pending: Record<string, unknown>[] = [];
  const done: Record<string, unknown>[] = [];

  for (const p of store.data.presentations) {
    const rec = store.data.records.find((r) => r.kind === p.kind && r.id === p.record_id && !r.is_deleted);
    if (!rec) continue;
    if (scopeUser && !store.recordMatchesScope(rec, scopeUser) && !store.userMatchesTarget(scopeUser, p.target_type, p.target_id)) {
      continue;
    }
    const isOverdue = !p.completed_at && (p.immediate || (p.deadline ? p.deadline < now : false));
    const item = {
      presentation_id: p.id,
      kind: rec.kind,
      record_id: rec.id,
      type: rec.type,
      number: rec.number,
      title: rec.title,
      party: rec.party,
      purpose: p.purpose,
      task_label: p.purpose === 'response' ? `رد مطلوب (${p.target_name || rec.party || '—'})` : `عرض (${p.target_name || '—'})`,
      label: p.completed_at ? `مكتمل — ${p.no_outgoing_note || 'تم الإنجاز'}` : p.purpose === 'response' ? 'رد مطلوب' : 'عرض مطلوب',
      deadline: p.immediate ? 'فوراً' : p.deadline || '—',
      overdue: isOverdue,
      completed_at: p.completed_at,
    };
    if (p.completed_at) done.push(item);
    else pending.push(item);
  }

  // Also include open records with status === 'قيد المتابعة' that have response_required without an explicit presentation row
  for (const rec of store.data.records) {
    if (rec.is_deleted || !store.recordMatchesScope(rec, scopeUser)) continue;
    if (rec.status === 'قيد المتابعة' && (rec.response_required || rec.presentation_required)) {
      const exists = store.data.presentations.some((p) => p.kind === rec.kind && p.record_id === rec.id);
      if (!exists) {
        pending.push({
          presentation_id: null,
          kind: rec.kind,
          record_id: rec.id,
          type: rec.type,
          number: rec.number,
          title: rec.title,
          party: rec.party,
          purpose: rec.response_required ? 'response' : 'present',
          task_label: rec.response_required ? 'مطلوب الرد' : 'مطلوب العرض',
          label: rec.response_required ? 'مطلوب الرد' : 'مطلوب العرض',
          deadline: rec.response_deadline || rec.presentation_deadline || '—',
          overdue: store.isRecordOverdue(rec),
          completed_at: null,
        });
      }
    }
  }

  return { pending, done };
}

export function printableHtmlWrapper(innerHtml: string, title: string, forWord = false, issuer = ''): string {
  const stampText = `سري — للاستخدام الداخلي فقط | أصدره: ${issuer || 'النظام'} | ${todayIso()}`;
  const toolbar = forWord
    ? ''
    : `<div class="no-print" style="position:sticky;top:0;z-index:99;background:#0f172a;color:#fff;padding:10px 18px;display:flex;gap:10px;align-items:center;justify-content:space-between;font-family:Cairo,Tahoma,sans-serif;direction:rtl">
        <strong>${escapeHtml(title)}</strong>
        <div style="display:flex;gap:8px">
          <button onclick="window.print()" style="background:#2563eb;color:#fff;border:0;border-radius:8px;padding:8px 16px;font-weight:700;cursor:pointer;font-family:inherit">🖨️ طباعة / حفظ PDF</button>
          <button onclick="window.close()" style="background:#334155;color:#fff;border:0;border-radius:8px;padding:8px 14px;cursor:pointer;font-family:inherit">إغلاق</button>
        </div>
      </div>`;
  const watermark = forWord
    ? ''
    : `<div class="dlp-watermark" aria-hidden="true">${escapeHtml(stampText)}</div>`;

  return `<!doctype html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8" />
<title>${escapeHtml(title)}</title>
<style>
  body { font-family: "Cairo", "Segoe UI", Tahoma, sans-serif; direction: rtl; color: #0f172a; margin: 0; background: #fff; }
  .sheet { padding: 24px; max-width: 1050px; margin: 0 auto; position: relative; z-index: 1; }
  h1 { margin: 0 0 6px; font-size: 20px; color: #0f2942; }
  .meta { color: #64748b; font-size: 13px; margin-bottom: 18px; }
  table { width: 100%; border-collapse: collapse; margin-bottom: 20px; font-size: 13px; }
  th, td { border: 1px solid #cbd5e1; padding: 8px 10px; text-align: right; }
  th { background: #f1f5f9; color: #0f2942; font-weight: 700; }
  h2 { font-size: 15px; color: #1e3a5f; margin: 18px 0 8px; }
  .dlp-watermark { position: fixed; inset: 0; display: flex; align-items: center; justify-content: center; pointer-events: none; z-index: 0; font-size: 28px; font-weight: 700; color: rgba(15, 41, 66, 0.06); transform: rotate(-28deg); white-space: nowrap; }
  .dlp-stamp { margin-top: 24px; padding-top: 8px; border-top: 1px dashed #cbd5e1; color: #64748b; font-size: 11px; text-align: center; }
  @media print { .no-print { display: none !important; } }
</style>
</head>
<body>
${toolbar}
${watermark}
<div class="sheet">${innerHtml}<div class="dlp-stamp">${escapeHtml(stampText)}</div></div>
</body>
</html>`;
}

export function buildFollowupReportHtml(user: User, viewAsId: number | null, forWord = false): string {
  const { pending } = buildFollowupData(user, viewAsId);
  const scopeUser = store.effectiveTargetUser(user, viewAsId, true);

  const overdueVisits = store.data.visits
    .filter((v) => !v.is_deleted && store.visitMatchesScope(v, scopeUser))
    .map((v) => ({ ...v, state: store.visitState(v) }))
    .filter((v) => v.state.key === 'needs_report');

  const incompleteVoyages = store.data.voyages
    .filter((v) => !v.is_deleted && store.voyageMatchesScope(v, scopeUser))
    .map((v) => ({ ...v, state: store.voyageState(v) }))
    .filter((v) => v.state.key === 'needs_completion');

  const pendingDists = store.data.distributions.filter((d) => !d.confirmed_at);

  const sections: string[] = [
    `<h1>تقرير المتابعة الشامل</h1>`,
    `<div class="meta">تاريخ الإصدار: ${escapeHtml(nowIso())} • المستخدم: ${escapeHtml(user.full_name || user.username)}</div>`,
  ];

  sections.push(`<h2>1. المكاتبات والإشارات المعلّقة (${pending.length})</h2>`);
  if (pending.length) {
    sections.push(`<table><thead><tr><th>م</th><th>النوع</th><th>الرقم</th><th>الموضوع</th><th>الجهة</th><th>المطلوب</th><th>الموعد</th></tr></thead><tbody>
      ${pending
        .map(
          (p, i) => `<tr>
          <td>${i + 1}</td>
          <td>${p.kind === 'signal' ? 'إشارة' : 'مكاتبة'}</td>
          <td>${escapeHtml(p.number)}</td>
          <td>${escapeHtml(p.title)}</td>
          <td>${escapeHtml(p.party || '—')}</td>
          <td>${escapeHtml(p.task_label)}</td>
          <td>${escapeHtml(p.deadline)}</td>
        </tr>`
        )
        .join('')}
    </tbody></table>`);
  } else {
    sections.push(`<p>لا توجد مكاتبات أو إشارات معلّقة.</p>`);
  }

  sections.push(`<h2>2. التوزيعات بانتظار تأكيد الاطلاع (${pendingDists.length})</h2>`);
  if (pendingDists.length) {
    sections.push(`<table><thead><tr><th>م</th><th>السجل</th><th>الجهة المستلمة</th><th>تاريخ التوزيع</th></tr></thead><tbody>
      ${pendingDists
        .map((d, i) => {
          const rec = store.data.records.find((r) => r.kind === d.kind && r.id === d.record_id);
          return `<tr><td>${i + 1}</td><td>${escapeHtml(rec ? `${rec.number} — ${rec.title}` : `#${d.record_id}`)}</td><td>${escapeHtml(d.target_name)}</td><td>${escapeHtml(d.distributed_at)}</td></tr>`;
        })
        .join('')}
    </tbody></table>`);
  } else {
    sections.push(`<p>لا توجد توزيعات متأخرة.</p>`);
  }

  sections.push(`<h2>3. الزيارات التي تحتاج تقرير نجاح (${overdueVisits.length})</h2>`);
  if (overdueVisits.length) {
    sections.push(`<table><thead><tr><th>م</th><th>الشركة</th><th>نوع الزيارة</th><th>من</th><th>إلى</th><th>الحالة</th></tr></thead><tbody>
      ${overdueVisits
        .map(
          (v, i) => `<tr><td>${i + 1}</td><td>${escapeHtml(store.getLookupName('company', v.company_id) || '—')}</td><td>${escapeHtml(store.getLookupName('visit_type', v.visit_type_id) || v.subject)}</td><td>${escapeHtml(v.start_date)}</td><td>${escapeHtml(v.end_date)}</td><td>${escapeHtml(v.state.label)}</td></tr>`
        )
        .join('')}
    </tbody></table>`);
  } else {
    sections.push(`<p>لا توجد زيارات تنتظر تقريراً.</p>`);
  }

  sections.push(`<h2>4. طلعات الإبحار غير المكتملة (${incompleteVoyages.length})</h2>`);
  if (incompleteVoyages.length) {
    sections.push(`<table><thead><tr><th>م</th><th>اسم الطلعة</th><th>البند</th><th>البداية</th><th>النهاية</th><th>الحالة</th></tr></thead><tbody>
      ${incompleteVoyages
        .map(
          (v, i) => `<tr><td>${i + 1}</td><td>${escapeHtml(v.name)}</td><td>${escapeHtml(store.getLookupName('voyage_category', v.category_id) || '—')}</td><td>${escapeHtml(v.start_at)}</td><td>${escapeHtml(v.end_at)}</td><td>${escapeHtml(v.state.label)}</td></tr>`
        )
        .join('')}
    </tbody></table>`);
  } else {
    sections.push(`<p>لا توجد طلعات غير مكتملة.</p>`);
  }

  return printableHtmlWrapper(sections.join('\n'), 'تقرير المتابعة الشامل', forWord, user.full_name || user.username);
}

export function buildCrewReportHtml(user: User, period = 'all', forWord = false): string {
  store.require(user, 'view');
  const voyages = store.data.voyages.filter((v) => !v.is_deleted);
  const totalHours = Number(
    voyages.reduce((acc, v) => acc + (typeof v.sea_hours === 'number' ? v.sea_hours : 0), 0).toFixed(1)
  );
  const totalMiles = Number(
    voyages.reduce((acc, v) => acc + (typeof v.nautical_miles === 'number' ? v.nautical_miles : 0), 0).toFixed(1)
  );

  const persons = store.data.lookups.filter((l) => l.kind === 'person' && l.is_active);
  const personRows = persons.map((p) => {
    const participated = voyages.filter((v) => (v.member_ids || []).includes(p.id));
    const hrs = Number(
      participated.reduce((acc, v) => acc + (typeof v.sea_hours === 'number' ? v.sea_hours : 0), 0).toFixed(1)
    );
    const miles = Number(
      participated.reduce((acc, v) => acc + (typeof v.nautical_miles === 'number' ? v.nautical_miles : 0), 0).toFixed(1)
    );
    return {
      label: store.getLookupName('person', p.id) || p.name,
      voyages: participated.length,
      hours: hrs,
      miles,
    };
  });

  const inner = `
    <h1>تقرير إحصائيات طلعات الإبحار والطاقم</h1>
    <div class="meta">الفترة: ${escapeHtml(period)} • تاريخ الإصدار: ${escapeHtml(todayIso())}</div>
    <table>
      <thead><tr><th>إجمالي الطلعات</th><th>إجمالي ساعات الإبحار</th><th>إجمالي الأميال البحرية</th></tr></thead>
      <tbody><tr><td><strong>${voyages.length}</strong></td><td><strong>${totalHours}</strong></td><td><strong>${totalMiles}</strong></td></tr></tbody>
    </table>
    <h2>تفاصيل الطلعات (${voyages.length})</h2>
    <table>
      <thead><tr><th>م</th><th>اسم الطلعة</th><th>البند</th><th>الموضوع</th><th>البداية</th><th>النهاية</th><th>الساعات</th><th>الأميال</th></tr></thead>
      <tbody>
        ${
          voyages.length
            ? voyages
                .map(
                  (v, i) => `<tr>
              <td>${i + 1}</td>
              <td>${escapeHtml(v.name)}</td>
              <td>${escapeHtml(store.getLookupName('voyage_category', v.category_id) || '—')}</td>
              <td>${escapeHtml(v.topic)}</td>
              <td>${escapeHtml(v.start_at)}</td>
              <td>${escapeHtml(v.end_at)}</td>
              <td>${escapeHtml(v.sea_hours ?? '—')}</td>
              <td>${escapeHtml(v.nautical_miles ?? '—')}</td>
            </tr>`
                )
                .join('')
            : `<tr><td colspan="8" style="text-align:center">لا توجد طلعات مسجلة.</td></tr>`
        }
      </tbody>
    </table>
    <h2>إحصائيات الأفراد والضباط (${personRows.length})</h2>
    <table>
      <thead><tr><th>م</th><th>الاسم</th><th>عدد الطلعات</th><th>الساعات</th><th>الأميال</th></tr></thead>
      <tbody>
        ${
          personRows.length
            ? personRows
                .map(
                  (r, i) => `<tr><td>${i + 1}</td><td>${escapeHtml(r.label)}</td><td>${r.voyages}</td><td>${r.hours}</td><td>${r.miles}</td></tr>`
                )
                .join('')
            : `<tr><td colspan="5" style="text-align:center">لا يوجد أفراد مسجلون في القائمة.</td></tr>`
        }
      </tbody>
    </table>
  `;

  return printableHtmlWrapper(inner, 'تقرير إحصائيات طلعات الإبحار والطاقم', forWord, user.full_name || user.username);
}

export function buildRecordsExcelBuffer(rows: Record<string, unknown>[], kind: RecordKind): Buffer {
  const sheetRows = rows.map((r) => ({
    النوع: sanitizeSpreadsheetCell(r.type),
    الرقم: sanitizeSpreadsheetCell(r.number),
    العنوان: sanitizeSpreadsheetCell(r.title),
    التاريخ: sanitizeSpreadsheetCell(r.correspondence_date || ''),
    الجهة: sanitizeSpreadsheetCell(r.party || ''),
    الحالة: sanitizeSpreadsheetCell(r.status || ''),
    'شاهدها القائد': r.seen_by_co ? 'نعم' : 'لا',
    ملاحظات: sanitizeSpreadsheetCell(r.notes || ''),
  }));
  const ws = XLSX.utils.json_to_sheet(sheetRows.length ? sheetRows : [{ ملاحظة: 'لا توجد سجلات' }]);
  const wb = XLSX.utils.book_new();
  XLSX.utils.book_append_sheet(wb, ws, kind === 'signal' ? 'الإشارات' : 'المكاتبات');
  return XLSX.write(wb, { type: 'buffer', bookType: 'xlsx' }) as Buffer;
}
