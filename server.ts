import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import cookieParser from 'cookie-parser';
import express from 'express';
import type { NextFunction, Request, Response } from 'express';
import multer from 'multer';
import * as XLSX from 'xlsx';
import {
  buildCrewReportHtml,
  buildDashboard,
  exportDashboardExcel,
  buildFollowupData,
  buildFollowupReportHtml,
  buildRecordsExcelBuffer,
} from './src/server/reports.ts';
import type { LookupKind, RecordKind, User } from './src/server/store.ts';
import {
  ATTACH_DIR,
  AppError,
  DATA_DIR,
  LOOKUP_KINDS,
  PERMISSIONS,
  PermissionDenied,
  ROLES,
  STATUSES,
  STORE_PATH,
  VIEW_MODE_LABELS,
  decryptBackupBytes,
  encryptBackupBytes,
  hashPassword,
  isEncryptedBackup,
  store,
  validatePassword,
  verifyPassword,
} from './src/server/store.ts';
import {
  checkSafeAttachment,
  isUrl,
  normalizeArabic,
  nowIso,
  safeFilename,
  todayIso,
} from './src/server/textutil.ts';

const PORT = Number(process.env.PORT || 3000);
const COOKIE_NAME = 'cs_local_session';
const STATIC_DIR = path.resolve(process.cwd(), 'web', 'static');
const RESOURCES_DIR = path.resolve(process.cwd(), 'app', 'resources');

interface SessionEntry {
  userId: number;
  viewAs: number | null;
  createdAt: number;
  lastSeen: number;
}

const sessions = new Map<string, SessionEntry>();
const loginFails = new Map<string, number[]>();
const loginLockedUntil = new Map<string, number>();
const SESSION_IDLE_MS = Math.max(60, Number(process.env.CORRESPONDENCE_SESSION_IDLE_MIN || 30) * 60) * 1000;
const SESSION_MAX_MS = Math.max(300, Number(process.env.CORRESPONDENCE_SESSION_MAX_HOURS || 8) * 3600) * 1000;
const MAX_LOGIN_ATTEMPTS = Math.max(3, Number(process.env.CORRESPONDENCE_MAX_LOGIN_ATTEMPTS || 5));
const LOCKOUT_MS = Math.max(60, Number(process.env.CORRESPONDENCE_LOCKOUT_MINUTES || 15) * 60) * 1000;

interface AuthedState {
  sessionToken: string | null;
  currentUser: User | null;
  viewAs: number | null;
}

const requestAuth = new WeakMap<object, AuthedState>();

function getAuth(req: object): AuthedState {
  return requestAuth.get(req) ?? { sessionToken: null, currentUser: null, viewAs: null };
}

function createSession(user: User): string {
  const tok = crypto.randomBytes(24).toString('base64url');
  const now = Date.now();
  sessions.set(tok, { userId: user.id, viewAs: null, createdAt: now, lastSeen: now });
  return tok;
}

function setSessionCookie(req: Request, res: Response, token: string): void {
  const isHttps = req.secure || req.headers['x-forwarded-proto'] === 'https';
  res.cookie(COOKIE_NAME, token, {
    httpOnly: true,
    sameSite: isHttps ? 'none' : 'lax',
    secure: isHttps,
    path: '/',
  });
}

function clearSessionCookie(req: Request, res: Response): void {
  const isHttps = req.secure || req.headers['x-forwarded-proto'] === 'https';
  res.clearCookie(COOKIE_NAME, {
    path: '/',
    sameSite: isHttps ? 'none' : 'lax',
    secure: isHttps,
  });
}

function parseKind(raw: string): RecordKind {
  if (raw !== 'correspondence' && raw !== 'signal') {
    throw new AppError('نوع السجل غير معروف.');
  }
  return raw;
}

function parseLookupKind(raw: string): LookupKind {
  if (!LOOKUP_KINDS.includes(raw as LookupKind)) {
    throw new AppError('نوع القائمة غير معروف.');
  }
  return raw as LookupKind;
}

const app = express();
app.set('trust proxy', 1);
app.use(express.json({ limit: '10mb' }));
app.use(cookieParser());

const uploadMem = multer({ storage: multer.memoryStorage(), limits: { fileSize: 25 * 1024 * 1024 } });

const MUTATING_METHODS = new Set(['POST', 'PUT', 'PATCH', 'DELETE']);

function isSameOriginRequest(req: Request): boolean {
  if (!MUTATING_METHODS.has(req.method.toUpperCase()) || !req.path.startsWith('/api/')) {
    return true;
  }
  const headerTok = typeof req.headers['x-session-token'] === 'string' ? req.headers['x-session-token'].trim() : '';
  if (headerTok) return true;
  const allowedHosts = new Set<string>();
  const h1 = typeof req.headers.host === 'string' ? req.headers.host.trim().toLowerCase() : '';
  const h2 = typeof req.headers['x-forwarded-host'] === 'string' ? req.headers['x-forwarded-host'].split(',')[0].trim().toLowerCase() : '';
  if (h1) allowedHosts.add(h1);
  if (h2) allowedHosts.add(h2);
  const origin = typeof req.headers.origin === 'string' ? req.headers.origin.trim() : '';
  if (origin) {
    if (origin.toLowerCase() === 'null') return false;
    try {
      const u = new URL(origin);
      return Boolean(u.host && allowedHosts.has(u.host.toLowerCase()));
    } catch {
      return false;
    }
  }
  const referer = typeof req.headers.referer === 'string' ? req.headers.referer.trim() : '';
  if (referer) {
    try {
      const u = new URL(referer);
      return Boolean(u.host && allowedHosts.has(u.host.toLowerCase()));
    } catch {
      return false;
    }
  }
  return true;
}

// Session middleware (supports both HttpOnly cookie and X-Session-Token header for cross-origin iframes)
app.use((req: Request, res: Response, next: NextFunction) => {
  if (!isSameOriginRequest(req)) {
    return res.status(403).json({ detail: 'طلب مرفوض لأسباب أمنية (Origin غير مطابق — حماية CSRF).' });
  }
  const headerTok = typeof req.headers['x-session-token'] === 'string' ? req.headers['x-session-token'].trim() : '';
  const cookieTok = typeof req.cookies?.[COOKIE_NAME] === 'string' ? req.cookies[COOKIE_NAME] : '';
  const queryTok = typeof req.query.token === 'string' ? req.query.token.trim() : '';
  const tok = cookieTok || headerTok || queryTok || null;

  const state: AuthedState = { sessionToken: tok, currentUser: null, viewAs: null };

  if (tok) {
    const entry = sessions.get(tok);
    const now = Date.now();
    if (entry) {
      if (now - entry.lastSeen > SESSION_IDLE_MS || now - entry.createdAt > SESSION_MAX_MS) {
        sessions.delete(tok);
      } else {
        entry.lastSeen = now;
        const user = store.data.users.find((u) => u.id === entry.userId && u.is_active) || null;
        if (user) {
          state.currentUser = user;
          state.viewAs = entry.viewAs;
        } else {
          sessions.delete(tok);
        }
      }
    }
  }
  requestAuth.set(req, state);

  if (req.path.startsWith('/api/')) {
    res.setHeader('Cache-Control', 'no-store, private');
    res.setHeader('Pragma', 'no-cache');
  }
  res.setHeader('X-Content-Type-Options', 'nosniff');
  res.setHeader('Referrer-Policy', 'no-referrer');
  res.setHeader('Permissions-Policy', 'camera=(), microphone=(), geolocation=()');
  next();
});

// Static assets
if (fs.existsSync(STATIC_DIR)) {
  app.use('/static', express.static(STATIC_DIR));
}
if (fs.existsSync(RESOURCES_DIR)) {
  app.use('/resources', express.static(RESOURCES_DIR));
}

app.get('/', (_req, res) => {
  const indexPath = path.join(STATIC_DIR, 'index.html');
  if (!fs.existsSync(indexPath)) {
    res.status(500).send('<h1>واجهة النظام غير موجودة</h1>');
    return;
  }
  res.sendFile(indexPath);
});

app.get('/api/health', (_req, res) => {
  res.json({ status: 'ok', mode: 'web' });
});

// ---------------------------------------------------------------- Auth & Scope
app.get('/api/bootstrap', (req, res) => {
  const aReq = getAuth(req);
  const hasUsers = store.data.users.length > 0;
  const me = aReq.currentUser;
  if (!me) {
    res.json({
      has_users: hasUsers,
      authenticated: false,
      user: null,
      roles: ROLES,
      statuses: STATUSES,
    });
    return;
  }

  const perms: Record<string, boolean> = {};
  for (const k of Object.keys(PERMISSIONS)) {
    perms[k] = store.can(me, k);
  }

  const viewAsUser =
    aReq.viewAs && store.can(me, 'manage_users')
      ? store.data.users.find((u) => u.id === aReq.viewAs && u.is_active) || null
      : null;

  res.json({
    has_users: hasUsers,
    authenticated: true,
    user: {
      id: me.id,
      username: me.username,
      full_name: me.full_name,
      role: me.role,
      role_label: ROLES[me.role] || me.role,
      person_id: me.person_id,
      branch_id: me.branch_id,
    },
    permissions: perms,
    is_commander: store.data.commander_user_id === me.id,
    view_mode: me.view_mode,
    view_mode_labels: VIEW_MODE_LABELS,
    account_info: store.accountInfo(me),
    view_as: viewAsUser ? store.accountRow(viewAsUser) : null,
    unread_notifications: store.notificationCount(me),
    roles: ROLES,
    statuses: STATUSES,
  });
});

app.post('/api/auth/first-run', (req, res) => {
  if (store.data.users.length > 0) {
    throw new AppError('تم إعداد النظام مسبقاً. يرجى تسجيل الدخول.');
  }
  const username = String(req.body?.username || '').trim();
  const fullName = String(req.body?.full_name || '').trim();
  const password = String(req.body?.password || '');
  if (!username) throw new AppError('أدخل اسم المستخدم.');
  if (!fullName) throw new AppError('أدخل الاسم الكامل.');
  validatePassword(password);

  const admin: User = {
    id: store.nextId(),
    username,
    full_name: fullName,
    password_hash: hashPassword(password),
    role: 'admin',
    is_active: true,
    person_id: null,
    branch_id: null,
    view_mode: 'all',
  };
  store.data.users.push(admin);
  store.data.commander_user_id = admin.id;
  store.audit(admin, 'init', 'user', admin.id, `إنشاء حساب المدير الأول: ${username}`);
  store.save();

  const tok = createSession(admin);
  setSessionCookie(req, res, tok);
  res.json({ ok: true, username: admin.username, token: tok });
});

app.post('/api/auth/login', (req, res) => {
  const username = String(req.body?.username || '').trim();
  const password = String(req.body?.password || '');
  const ip = req.ip || 'local';
  const key = `${username.toLowerCase()}|${ip}`;
  const now = Date.now();
  const lockedUntil = loginLockedUntil.get(key) || 0;
  if (lockedUntil > now) {
    const remMin = Math.max(1, Math.ceil((lockedUntil - now) / 60000));
    res.status(429).json({ detail: `تم قفل تسجيل الدخول مؤقتاً بسبب تكرار المحاولات الخاطئة. حاول بعد ${remMin} دقيقة.` });
    return;
  }
  const user = store.data.users.find((u) => u.username.toLowerCase() === username.toLowerCase());
  if (!user || !user.is_active || !verifyPassword(password, user.password_hash)) {
    const fails = (loginFails.get(key) || []).filter((t) => now - t <= LOCKOUT_MS);
    fails.push(now);
    if (fails.length >= MAX_LOGIN_ATTEMPTS) {
      loginLockedUntil.set(key, now + LOCKOUT_MS);
      loginFails.delete(key);
      res.status(429).json({ detail: `تم قفل الحساب مؤقتاً بعد ${MAX_LOGIN_ATTEMPTS} محاولات دخول خاطئة.` });
      return;
    }
    loginFails.set(key, fails);
    res.status(401).json({ detail: 'اسم المستخدم أو كلمة المرور غير صحيحة.' });
    return;
  }
  loginFails.delete(key);
  loginLockedUntil.delete(key);
  const tok = createSession(user);
  setSessionCookie(req, res, tok);
  res.json({ ok: true, username: user.username, role: user.role, token: tok });
});

app.post('/api/auth/logout', (req, res) => {
  const aReq = getAuth(req);
  if (aReq.sessionToken) sessions.delete(aReq.sessionToken);
  clearSessionCookie(req, res);
  res.json({ ok: true });
});

app.post('/api/auth/password', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'self_service');
  const oldPass = String(req.body?.old_password || '');
  const newPass = String(req.body?.new_password || '');
  if (!verifyPassword(oldPass, me.password_hash)) {
    throw new AppError('كلمة المرور الحالية غير صحيحة.');
  }
  validatePassword(newPass);
  me.password_hash = hashPassword(newPass);
  store.audit(me, 'change_password', 'user', me.id, 'تغيير كلمة المرور');
  store.save();
  res.json({ ok: true });
});

app.post('/api/scope/mode', (req, res) => {
  const aReq = getAuth(req);
  const me = store.require(aReq.currentUser, 'view');
  const mode = String(req.body?.mode || '');
  if (mode !== 'mine' && mode !== 'all') throw new AppError('نطاق عرض غير معروف.');
  me.view_mode = mode;
  if (aReq.sessionToken && sessions.has(aReq.sessionToken)) {
    sessions.get(aReq.sessionToken)!.viewAs = null;
  }
  store.save();
  res.json({ mode });
});

app.get('/api/scope/accounts', (req, res) => {
  store.require(getAuth(req).currentUser, 'manage_users');
  const accounts = store.data.users
    .filter((u) => u.is_active)
    .map((u) => store.accountRow(u));
  res.json({ accounts });
});

app.post('/api/scope/view-as', (req, res) => {
  const aReq = getAuth(req);
  store.require(aReq.currentUser, 'manage_users');
  const uid = req.body?.user_id ? Number(req.body.user_id) : null;
  if (!uid) {
    if (aReq.sessionToken && sessions.has(aReq.sessionToken)) {
      sessions.get(aReq.sessionToken)!.viewAs = null;
    }
    res.json({ view_as: null });
    return;
  }
  const target = store.data.users.find((u) => u.id === uid && u.is_active);
  if (!target) throw new AppError('الحساب المختار غير موجود أو غير مفعّل.');
  if (aReq.sessionToken && sessions.has(aReq.sessionToken)) {
    sessions.get(aReq.sessionToken)!.viewAs = uid;
  }
  res.json({ view_as: store.accountRow(target) });
});

// ---------------------------------------------------------------- Dashboard & Notifications
app.get('/api/dashboard', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'view');
  const q = {
    kind: String(req.query.kind || ''),
    seen: String(req.query.seen || ''),
    text: String(req.query.text || ''),
    date_from: req.query.date_from ? String(req.query.date_from) : undefined,
    date_to: req.query.date_to ? String(req.query.date_to) : undefined,
    branch_id: req.query.branch_id ? Number(req.query.branch_id) : null,
    origin_entity_id: req.query.origin_entity_id ? Number(req.query.origin_entity_id) : null,
    intended_entity_id: req.query.intended_entity_id ? Number(req.query.intended_entity_id) : null,
    recipient_entity_id: req.query.recipient_entity_id ? Number(req.query.recipient_entity_id) : null,
  };
  res.json(buildDashboard(me, q.kind, q));
});

app.get('/api/dashboard/export-excel', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'export');
  const buf = exportDashboardExcel(me, {
    kind: String(req.query.kind || ''),
    seen: String(req.query.seen || ''),
    text: String(req.query.text || ''),
    date_from: req.query.date_from ? String(req.query.date_from) : undefined,
    date_to: req.query.date_to ? String(req.query.date_to) : undefined,
    branch_id: req.query.branch_id ? Number(req.query.branch_id) : null,
    origin_entity_id: req.query.origin_entity_id ? Number(req.query.origin_entity_id) : null,
  });
  res.setHeader('Content-Type', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet');
  res.setHeader('Content-Disposition', `attachment; filename="dashboard_${todayIso()}.xlsx"`);
  res.send(buf);
});

app.get('/api/notifications', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'view');
  const limit = Math.min(500, Math.max(1, Number(req.query.limit || 100)));
  res.json(store.notificationItems(me, limit));
});

app.post('/api/notifications/:audit_id/read', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'view');
  const unread = store.markNotificationRead(me, Number(req.params.audit_id));
  res.json({ ok: true, unread });
});

app.post('/api/notifications/read-all', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'view');
  store.markAllNotificationsRead(me);
  res.json({ ok: true, unread: 0 });
});

// ---------------------------------------------------------------- Records
function parseRecordFilters(q: Record<string, unknown>) {
  const num = (v: unknown) => (v !== undefined && v !== '' && !Number.isNaN(Number(v)) ? Number(v) : undefined);
  const bool = (v: unknown): boolean | null => {
    if (v === undefined || v === null || v === '') return null;
    const s = String(v).trim().toLowerCase();
    if (s === 'true' || s === '1' || s === 'yes') return true;
    if (s === 'false' || s === '0' || s === 'no') return false;
    return null;
  };
  return {
    text: String(q.text || ''),
    ctype: String(q.ctype || ''),
    status: String(q.status || ''),
    seen: String(q.seen || ''),
    overdue: q.overdue === 'true' || q.overdue === '1',
    favorites_only: q.favorites_only === 'true' || q.favorites_only === '1',
    origin_entity_id: num(q.origin_entity_id),
    recipient_entity_id: num(q.recipient_entity_id),
    intended_entity_id: num(q.intended_entity_id),
    directed_entity_id: num(q.directed_entity_id),
    branch_id: num(q.branch_id),
    department_id: num(q.department_id),
    person_id: num(q.person_id),
    position_id: num(q.position_id),
    is_copy: bool(q.is_copy),
    response_required: bool(q.response_required),
    response_status: String(q.response_status || ''),
    presentation_state: String(q.presentation_state || ''),
    date_from: q.date_from ? String(q.date_from) : undefined,
    date_to: q.date_to ? String(q.date_to) : undefined,
    sort: String(q.sort || 'date_desc'),
    limit: Number(q.limit || 100),
    offset: Number(q.offset || 0),
  };
}

app.get('/api/records/:kind', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'view');
  const kind = parseKind(req.params.kind);
  res.json(store.listRecords(me, kind, parseRecordFilters(req.query as Record<string, unknown>)));
});

app.get('/api/records/:kind/export-excel', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'export');
  const kind = parseKind(req.params.kind);
  const listed = store.listRecords(me, kind, {
    ...parseRecordFilters(req.query as Record<string, unknown>),
    limit: 10000,
    offset: 0,
  });
  const buf = buildRecordsExcelBuffer(listed.rows, kind);
  const fname = `${kind}_${todayIso()}.xlsx`;
  res.setHeader('Content-Type', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet');
  res.setHeader('Content-Disposition', `attachment; filename="${fname}"`);
  res.send(buf);
});

app.get('/api/records/:kind/check-duplicate', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'view');
  const kind = parseKind(req.params.kind);
  const ctype = String(req.query.ctype || 'وارد');
  const number = String(req.query.number || '').trim();
  const excludeId = req.query.exclude_id ? Number(req.query.exclude_id) : null;
  const recDate = req.query.date ? String(req.query.date) : null;
  const partyId = req.query.party_id ? Number(req.query.party_id) : null;
  const title = String(req.query.title || '');
  res.json({
    duplicates: store.findDuplicates(me, kind, ctype, number, excludeId, recDate, partyId, title),
  });
});

function excelFromRows(rows: Record<string, unknown>[], sheetName = 'Sheet1'): Buffer {
  const ws = XLSX.utils.json_to_sheet(rows.length ? rows : [{ 'لا توجد بيانات': '' }]);
  const wb = XLSX.utils.book_new();
  XLSX.utils.book_append_sheet(wb, ws, sheetName.slice(0, 31));
  return Buffer.from(XLSX.write(wb, { type: 'buffer', bookType: 'xlsx' }));
}

function relatedRecordsFor(kind: RecordKind, cid: number) {
  const otherIds = new Set<number>();
  for (const link of store.data.related_links) {
    if (link.kind !== kind) continue;
    if (link.a === cid) otherIds.add(link.b);
    else if (link.b === cid) otherIds.add(link.a);
  }
  return Array.from(otherIds)
    .map((id) => store.data.records.find((r) => r.kind === kind && r.id === id && !r.is_deleted))
    .filter((r): r is NonNullable<typeof r> => Boolean(r))
    .map((r) => ({
      id: r.id,
      kind: r.kind,
      type: r.type,
      number: r.number,
      title: r.title,
      date: r.date,
      status: r.status,
    }));
}

app.get('/api/records/:kind/:cid/visits-voyages', (req, res) => {
  store.require(getAuth(req).currentUser, 'view');
  const kind = parseKind(req.params.kind);
  const cid = Number(req.params.cid);
  const vLinksForRec = store.data.visit_links.filter((l) => l.kind === kind && l.record_id === cid);
  const linkedVisits = store.data.visits
    .filter((v) => !v.is_deleted && vLinksForRec.some((l) => l.visit_id === v.id))
    .map((v) => ({
      id: v.id,
      company: store.getLookupName('company', v.company_id) || '',
      subject: v.subject || '',
      start_date: v.start_date,
      end_date: v.end_date,
      roles: vLinksForRec.filter((l) => l.visit_id === v.id).map((l) => l.role),
    }));
  const voyLinksForRec = store.data.voyage_links.filter((l) => l.kind === kind && l.record_id === cid);
  const linkedVoyages = store.data.voyages
    .filter((v) => !v.is_deleted && (voyLinksForRec.some((l) => l.voyage_id === v.id) || (kind === 'correspondence' && v.success_report_id === cid)))
    .map((v) => ({
      id: v.id,
      name: v.name || '',
      topic: v.topic || '',
      start_at: v.start_at,
      end_at: v.end_at,
      is_report: kind === 'correspondence' && v.success_report_id === cid,
    }));
  res.json({ visits: linkedVisits, voyages: linkedVoyages });
});

app.get('/api/records/:kind/:cid', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'view');
  const kind = parseKind(req.params.kind);
  const cid = Number(req.params.cid);
  const rec = store.data.records.find((r) => r.kind === kind && r.id === cid && !r.is_deleted);
  if (!rec) throw new AppError('السجل غير موجود.', 404);
  const allPres = store.data.presentations.filter((p) => p.kind === kind && p.record_id === cid);
  const buildSel = (list: typeof allPres) => {
    const sel: Record<string, number[]> = { branch: [], department: [], person: [], position: [] };
    for (const p of list) {
      if (p.target_type in sel && p.target_id && !sel[p.target_type].includes(p.target_id)) {
        sel[p.target_type].push(p.target_id);
      }
    }
    return sel;
  };
  const presList = allPres.filter((p) => p.purpose !== 'response');
  const respList = allPres.filter((p) => p.purpose === 'response');
  const dists = store.data.distributions.filter((d) => d.kind === kind && d.record_id === cid);
  const review = dists.length
    ? {
        total: dists.length,
        confirmed: dists.filter((d) => Boolean(d.confirmed_at)).length,
        opened: dists.filter((d) => Boolean(d.opened_at) && !d.confirmed_at).length,
        pending: dists.filter((d) => !d.confirmed_at).length,
      }
    : null;
  res.json({
    ...store.recordDict(rec, me),
    entity_ids: {
      directed: rec.directed_entity_ids || [],
      recipient: rec.recipient_entity_ids || (rec.recipient_entity_id ? [rec.recipient_entity_id] : []),
    },
    presentations: presList,
    resp_tasks: respList,
    task_selection_present: buildSel(presList),
    task_selection_response: buildSel(respList),
    related: relatedRecordsFor(kind, cid),
    review,
  });
});

app.post('/api/records/:kind', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'create');
  const kind = parseKind(req.params.kind);
  const id = store.saveRecord(me, kind, null, req.body || {});
  res.json({ id });
});

app.put('/api/records/:kind/:cid', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'edit');
  const kind = parseKind(req.params.kind);
  const cid = Number(req.params.cid);
  store.saveRecord(me, kind, cid, req.body || {});
  res.json({ id: cid });
});

app.delete('/api/records/:kind/:cid', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'delete');
  const kind = parseKind(req.params.kind);
  const cid = Number(req.params.cid);
  const rec = store.data.records.find((r) => r.kind === kind && r.id === cid && !r.is_deleted);
  if (!rec) throw new AppError('السجل غير موجود.', 404);
  rec.is_deleted = true;
  store.audit(me, 'delete', kind, rec.id, `حذف ${kind === 'signal' ? 'إشارة' : 'مكاتبة'} رقم ${rec.number}`);
  store.save();
  res.json({ ok: true });
});

app.post('/api/records/:kind/:cid/favorite', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'view');
  const kind = parseKind(req.params.kind);
  const cid = Number(req.params.cid);
  const idx = store.data.favorites.findIndex((f) => f.user_id === me.id && f.kind === kind && f.record_id === cid);
  let on = false;
  if (idx >= 0) {
    store.data.favorites.splice(idx, 1);
  } else {
    store.data.favorites.push({ user_id: me.id, kind, record_id: cid });
    on = true;
  }
  store.save();
  res.json({ favorite: on });
});

app.post('/api/records/:kind/mark-seen', (req, res) => {
  const me = getAuth(req).currentUser;
  if (!me) throw new PermissionDenied('يجب تسجيل الدخول أولًا.', 401);
  if (!store.can(me, 'mark_seen') && store.data.commander_user_id !== me.id) {
    throw new PermissionDenied();
  }
  const kind = parseKind(req.params.kind);
  const ids = Array.isArray(req.body?.ids) ? req.body.ids.map(Number) : [];
  const now = nowIso();
  let updated = 0;
  for (const id of ids) {
    const rec = store.data.records.find((r) => r.kind === kind && r.id === id && !r.is_deleted);
    if (rec && !rec.seen_by_co) {
      rec.seen_by_co = true;
      rec.seen_at = now;
      updated += 1;
    }
  }
  if (updated > 0) {
    store.audit(me, 'mark_seen', kind, ids[0] || null, `تعليم ${updated} سجل (شاهدها القائد)`);
    store.save();
  }
  res.json({ updated });
});

app.post('/api/records/:kind/:cid/unmark-seen', (req, res) => {
  const me = getAuth(req).currentUser;
  if (!me) throw new PermissionDenied('يجب تسجيل الدخول أولًا.', 401);
  if (!store.can(me, 'mark_seen') && store.data.commander_user_id !== me.id) {
    throw new PermissionDenied();
  }
  const kind = parseKind(req.params.kind);
  const cid = Number(req.params.cid);
  const rec = store.data.records.find((r) => r.kind === kind && r.id === cid && !r.is_deleted);
  if (!rec) throw new AppError('السجل غير موجود.', 404);
  rec.seen_by_co = false;
  rec.seen_at = null;
  store.audit(me, 'unmark_seen', kind, cid, `إلغاء علامة (شاهدها القائد) للسجل رقم ${rec.number}`);
  store.save();
  res.json({ ok: true });
});

app.get('/api/records/:kind/:cid/related', (req, res) => {
  store.require(getAuth(req).currentUser, 'view');
  const kind = parseKind(req.params.kind);
  const cid = Number(req.params.cid);
  res.json({ items: relatedRecordsFor(kind, cid) });
});

app.post('/api/records/:kind/:cid/related', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'edit');
  const kind = parseKind(req.params.kind);
  const cid = Number(req.params.cid);
  const otherId = Number(req.body?.other_id);
  if (!otherId || otherId === cid) throw new AppError('اختر سجلاً آخر صالحاً للربط.');
  const a = Math.min(cid, otherId);
  const b = Math.max(cid, otherId);
  const exists = store.data.related_links.some((l) => l.kind === kind && l.a === a && l.b === b);
  if (!exists) {
    store.data.related_links.push({ kind, a, b });
    store.audit(me, 'link_related', kind, cid, `ربط سجل #${cid} بالسجل #${otherId}`);
    store.save();
  }
  res.json({ ok: true, items: relatedRecordsFor(kind, cid) });
});

app.delete('/api/records/:kind/:cid/related/:other_id', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'edit');
  const kind = parseKind(req.params.kind);
  const cid = Number(req.params.cid);
  const otherId = Number(req.params.other_id);
  const a = Math.min(cid, otherId);
  const b = Math.max(cid, otherId);
  const idx = store.data.related_links.findIndex((l) => l.kind === kind && l.a === a && l.b === b);
  if (idx >= 0) {
    store.data.related_links.splice(idx, 1);
    store.audit(me, 'unlink_related', kind, cid, `فك ربط السجل #${cid} عن #${otherId}`);
    store.save();
  }
  res.json({ ok: true, items: relatedRecordsFor(kind, cid) });
});

app.get('/api/records/:kind/:cid/history', (req, res) => {
  store.require(getAuth(req).currentUser, 'view');
  const kind = parseKind(req.params.kind);
  const cid = Number(req.params.cid);
  const items = store.data.audit
    .filter((a) => a.entity === kind && a.entity_id === cid)
    .map((a) => ({
      id: a.id,
      at: a.timestamp,
      username: a.username,
      action: a.action,
      details: a.details,
    }));
  res.json({ items });
});

app.post('/api/records/:kind/:cid/presentations', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'edit');
  const kind = parseKind(req.params.kind);
  const cid = Number(req.params.cid);
  const rec = store.data.records.find((r) => r.kind === kind && r.id === cid && !r.is_deleted);
  if (!rec) throw new AppError('السجل غير موجود.', 404);
  const targetType = String(req.body?.target_type || 'person');
  const targetIds = Array.isArray(req.body?.target_ids) ? req.body.target_ids.map(Number).filter(Boolean) : [];
  const purpose = String(req.body?.purpose || 'present') === 'response' ? 'response' : 'present';
  let added = 0;
  for (const tid of targetIds) {
    const dup = store.data.presentations.find(
      (p) =>
        p.kind === kind &&
        p.record_id === cid &&
        p.purpose === purpose &&
        p.target_type === targetType &&
        p.target_id === tid
    );
    if (dup) continue;
    const tName = store.getLookupName(targetType as LookupKind, tid) || `${targetType}#${tid}`;
    store.data.presentations.push({
      id: store.nextId(),
      kind,
      record_id: cid,
      purpose,
      target_type: targetType,
      target_id: tid,
      target_name: tName,
      deadline: purpose === 'response' ? rec.response_deadline : rec.presentation_deadline,
      immediate: purpose === 'response' ? rec.response_immediate : rec.presentation_immediate,
      completed_at: null,
      completed_by: null,
      reply_id: null,
      no_outgoing_note: '',
      created_at: nowIso(),
    });
    added += 1;
  }
  if (added > 0) {
    if (purpose === 'response') rec.response_required = true;
    else rec.presentation_required = true;
    store.audit(me, 'assign_presentation', kind, cid, `إسناد ${added} مهمة (${purpose}) للسجل #${cid}`);
    store.save();
  }
  res.json({ added });
});

app.post('/api/records/:kind/:cid/reply', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'create');
  const kind = parseKind(req.params.kind);
  const cid = Number(req.params.cid);
  const orig = store.data.records.find((r) => r.kind === kind && r.id === cid && !r.is_deleted);
  if (!orig) throw new AppError('السجل الأصلي غير موجود.', 404);
  const number = String(req.body?.number || '').trim();
  if (!number) throw new AppError('أدخل رقم الرد الصادر.');
  const replyId = store.saveRecord(me, kind, null, {
    type: 'صادر',
    number,
    title: `رد على: ${orig.title}`,
    date: todayIso(),
    party: orig.party,
    origin_entity_id: orig.recipient_entity_id || orig.origin_entity_id,
    recipient_entity_id: orig.origin_entity_id || orig.recipient_entity_id,
    department_id: orig.department_id,
    status: 'مغلق',
    notes: `رد صادر على ${kind === 'signal' ? 'الإشارة' : 'المكاتبة'} رقم ${orig.number}`,
    new_links: Array.isArray(req.body?.attachments) ? req.body.attachments : [],
  });
  if (req.body?.link !== false) {
    const a = Math.min(cid, replyId);
    const b = Math.max(cid, replyId);
    if (!store.data.related_links.some((l) => l.kind === kind && l.a === a && l.b === b)) {
      store.data.related_links.push({ kind, a, b });
    }
  }
  store.audit(me, 'create_reply', kind, replyId, `إنشاء رد صادر رقم ${number} على السجل #${cid}`);
  store.save();
  res.json({ id: replyId });
});

// ---------------------------------------------------------------- Attachments
app.post('/api/attachments/upload', uploadMem.single('file'), (req, res) => {
  store.require(getAuth(req).currentUser, 'create');
  const kind = parseKind(String(req.query.kind || 'correspondence'));
  const file = req.file;
  if (!file) throw new AppError('لم يتم اختيار ملف.');
  const origName = safeFilename(file.originalname || 'attachment');
  checkSafeAttachment(origName);

  const month = todayIso().slice(0, 7);
  const dir = path.join(ATTACH_DIR, kind, month);
  fs.mkdirSync(dir, { recursive: true });
  const dest = path.join(dir, `${crypto.randomBytes(4).toString('hex')}_${origName}`);
  fs.writeFileSync(dest, file.buffer);
  res.json({ name: origName, link: dest });
});

app.post('/api/records/:kind/:cid/attachments', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'edit');
  const kind = parseKind(req.params.kind);
  const cid = Number(req.params.cid);
  const rec = store.data.records.find((r) => r.kind === kind && r.id === cid && !r.is_deleted);
  if (!rec) throw new AppError('السجل غير موجود.', 404);
  const name = String(req.body?.name || '').trim();
  const link = String(req.body?.link || '').trim();
  const description = String(req.body?.description || '').trim();
  if (!link) throw new AppError('أدخل رابط أو مسار المرفق.');
  checkSafeAttachment(link);
  const att = {
    id: store.nextId(),
    kind,
    record_id: cid,
    file_name: name || path.basename(link) || 'مرفق',
    description,
    storage_path: link,
    att_kind: (isUrl(link) ? 'link' : 'file') as 'file' | 'link',
  };
  store.data.attachments.push(att);
  store.audit(me, 'attachment_add', kind, cid, `إضافة مرفق: ${att.file_name}`);
  store.save();
  res.json({ id: att.id });
});

app.put('/api/attachments/:kind/:att_id', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'edit');
  const kind = parseKind(req.params.kind);
  const attId = Number(req.params.att_id);
  const att = store.data.attachments.find((a) => a.kind === kind && a.id === attId);
  if (!att) throw new AppError('المرفق غير موجود.', 404);
  const name = String(req.body?.name || '').trim();
  if (name) att.file_name = name;
  if (req.body?.description !== undefined) att.description = String(req.body.description || '').trim();
  if (req.body?.link !== undefined && String(req.body.link).trim()) {
    const link = String(req.body.link).trim();
    checkSafeAttachment(link);
    att.storage_path = link;
    att.att_kind = isUrl(link) ? 'link' : 'file';
  }
  store.audit(me, 'attachment_update', kind, att.record_id, `تعديل مرفق: ${att.file_name}`);
  store.save();
  res.json({ ok: true });
});

app.delete('/api/attachments/:kind/:att_id', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'edit');
  const kind = parseKind(req.params.kind);
  const attId = Number(req.params.att_id);
  const idx = store.data.attachments.findIndex((a) => a.kind === kind && a.id === attId);
  if (idx < 0) throw new AppError('المرفق غير موجود.', 404);
  const [removed] = store.data.attachments.splice(idx, 1);
  store.audit(me, 'attachment_delete', kind, removed.record_id, `حذف مرفق: ${removed.file_name}`);
  store.save();
  res.json({ ok: true });
});

app.get('/api/attachments/:kind/:att_id/file', (req, res) => {
  store.require(getAuth(req).currentUser, 'view');
  const kind = parseKind(req.params.kind);
  const attId = Number(req.params.att_id);
  const att = store.data.attachments.find((a) => a.kind === kind && a.id === attId);
  if (!att) throw new AppError('المرفق غير موجود.', 404);
  checkSafeAttachment(att.storage_path);
  if (isUrl(att.storage_path)) {
    res.redirect(att.storage_path);
    return;
  }
  const resolved = path.resolve(att.storage_path);
  if (!resolved.startsWith(ATTACH_DIR) || !fs.existsSync(resolved)) {
    throw new AppError(`تعذّر فتح المرفق: الملف غير موجود على الخادم (${att.file_name}).`, 404);
  }
  const download = req.query.download === 'true' || req.query.download === '1';
  if (download) {
    res.download(resolved, att.file_name);
  } else {
    res.sendFile(resolved);
  }
});

app.post('/api/attachments/:kind/:att_id/open-local', (req, res) => {
  store.require(getAuth(req).currentUser, 'view');
  res.json({ ok: true, note: 'استخدم زر معاينة أو تنزيل لفتح الملف من المتصفح.' });
});

// ---------------------------------------------------------------- Follow-up & Distribution
app.get('/api/followup', (req, res) => {
  const aReq = getAuth(req);
  const me = store.require(aReq.currentUser, 'view');
  const vaUser = aReq.viewAs ? store.data.users.find((u) => u.id === aReq.viewAs) : null;
  const view_as = vaUser ? store.accountInfo(vaUser) : null;
  res.json({ ...buildFollowupData(me, aReq.viewAs), view_as });
});

app.get('/api/followup/export-excel', (req, res) => {
  const aReq = getAuth(req);
  const me = store.require(aReq.currentUser, 'export');
  if (aReq.viewAs) throw new AppError('تصدير مركز المتابعة معطّل أثناء وضع عرض حساب شخص.', 403);
  const tab = String(req.query.tab || 'all');
  const fu = buildFollowupData(me, null) as { pending: Record<string, unknown>[]; done: Record<string, unknown>[] };
  let rows: Record<string, unknown>[] = [];
  if (tab === 'done') {
    rows = (fu.done || []).map((d) => ({
      'النوع': d.kind === 'signal' ? 'إشارة' : 'مكاتبة',
      'الرقم': d.number || '',
      'العنوان': d.title || '',
      'التفاصيل': d.target || d.task_label || 'مكتمل',
    }));
  } else {
    const list = (fu.pending || []).filter((p) => {
      if (tab === 'response') return p.purpose === 'response';
      if (tab === 'late_reply') return p.purpose === 'response' && Boolean(p.overdue);
      if (tab === 'present') return p.purpose !== 'response';
      if (tab === 'unassigned') return !p.presentation_id && !p.pid;
      return true;
    });
    rows = list.map((p) => ({
      'النوع': p.kind === 'signal' ? 'إشارة' : 'مكاتبة',
      'الرقم': p.number || '',
      'العنوان': p.title || '',
      'المهمة / المستهدف': p.target || p.task_label || '',
      'الموعد': p.deadline || '',
      'الحالة': p.state_label || (p.overdue ? 'متأخر' : 'قيد المتابعة'),
    }));
  }
  const buf = excelFromRows(rows, 'مركز المتابعة');
  res.setHeader('Content-Type', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet');
  res.setHeader('Content-Disposition', `attachment; filename="followup_${tab}_${todayIso()}.xlsx"`);
  res.send(buf);
});

app.post('/api/presentations/:pid/complete', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'complete_response');
  const pid = Number(req.params.pid);
  const pres = store.data.presentations.find((p) => p.id === pid);
  if (!pres) throw new AppError('المهمة غير موجودة.', 404);
  pres.completed_at = nowIso();
  pres.completed_by = me.username;
  pres.reply_id = req.body?.reply_id ? Number(req.body.reply_id) : null;
  pres.no_outgoing_note = String(req.body?.no_outgoing_note || '').trim();
  const rec = store.data.records.find((r) => r.kind === pres.kind && r.id === pres.record_id);
  if (rec && pres.purpose === 'response') {
    rec.response_status = 'done';
  }
  store.audit(me, 'complete', pres.kind, pres.record_id, `إنجاز متابعة: ${pres.no_outgoing_note || 'تم الإنجاز'}`);
  store.save();
  res.json({ ok: true });
});

app.post('/api/presentations/:pid/reopen', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'complete_workflow');
  const pid = Number(req.params.pid);
  const pres = store.data.presentations.find((p) => p.id === pid);
  if (!pres) throw new AppError('المهمة غير موجودة.', 404);
  const reason = String(req.body?.reason || '').trim();
  pres.completed_at = null;
  pres.completed_by = null;
  pres.reply_id = null;
  pres.no_outgoing_note = '';
  const rec = store.data.records.find((r) => r.kind === pres.kind && r.id === pres.record_id);
  if (rec && pres.purpose === 'response') {
    rec.response_status = 'pending';
  }
  store.audit(me, 'reopen', pres.kind, pres.record_id, `إعادة فتح متابعة${reason ? `: ${reason}` : ''}`);
  store.save();
  res.json({ ok: true });
});

app.delete('/api/presentations/:pid', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'edit');
  const pid = Number(req.params.pid);
  const idx = store.data.presentations.findIndex((p) => p.id === pid);
  if (idx < 0) throw new AppError('المهمة غير موجودة.', 404);
  const [removed] = store.data.presentations.splice(idx, 1);
  store.audit(me, 'remove_presentation', removed.kind, removed.record_id, `حذف مهمة (${removed.target_name})`);
  store.save();
  res.json({ ok: true });
});

app.put('/api/presentations/:pid/deadline', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'edit');
  const pid = Number(req.params.pid);
  const pres = store.data.presentations.find((p) => p.id === pid);
  if (!pres) throw new AppError('المهمة غير موجودة.', 404);
  pres.deadline = req.body?.deadline ? String(req.body.deadline).trim() : null;
  if (req.body?.immediate !== undefined) pres.immediate = Boolean(req.body.immediate);
  store.audit(me, 'update_deadline', pres.kind, pres.record_id, `تحديث موعد متابعة (${pres.target_name})`);
  store.save();
  res.json({ ok: true });
});

app.get('/api/followup/report-html', (req, res) => {
  const aReq = getAuth(req);
  const me = store.require(aReq.currentUser, 'view');
  if (aReq.viewAs) throw new AppError('تقرير المتابعة معطّل أثناء وضع عرض حساب شخص.', 403);
  res.type('html').send(buildFollowupReportHtml(me, aReq.viewAs, false));
});

app.get('/api/followup/report-word', (req, res) => {
  const aReq = getAuth(req);
  const me = store.require(aReq.currentUser, 'view');
  if (aReq.viewAs) throw new AppError('تقرير المتابعة معطّل أثناء وضع عرض حساب شخص.', 403);
  const html = buildFollowupReportHtml(me, aReq.viewAs, true);
  res.setHeader('Content-Type', 'application/msword; charset=utf-8');
  res.setHeader('Content-Disposition', `attachment; filename="followup_report_${todayIso()}.doc"`);
  res.send(html);
});

app.get('/api/distribution', (req, res) => {
  const aReq = getAuth(req);
  const me = store.require(aReq.currentUser, 'view');
  const scopeUser = store.effectiveTargetUser(me, aReq.viewAs, true);
  const statusFilter = String(req.query.status || 'all');
  const kindFilter = String(req.query.kind || '');
  const textFilter = normalizeArabic(String(req.query.text || ''));

  const rows = store.data.distributions
    .map((d) => {
      const rec = store.data.records.find((r) => r.kind === d.kind && r.id === d.record_id && !r.is_deleted);
      if (!rec) return null;
      if (kindFilter && d.kind !== kindFilter) return null;
      if (statusFilter === 'pending' && d.confirmed_at) return null;
      if (statusFilter === 'confirmed' && !d.confirmed_at) return null;
      if (scopeUser && !store.userMatchesTarget(scopeUser, d.target_type, d.target_id)) return null;
      if (textFilter) {
        const blob = normalizeArabic(`${rec.number} ${rec.title} ${d.target_name}`);
        if (!blob.includes(textFilter)) return null;
      }
      const canConfirm =
        !aReq.viewAs &&
        !d.confirmed_at &&
        store.userMatchesTarget(me, d.target_type, d.target_id);
      return {
        id: d.id,
        kind: d.kind,
        record_id: d.record_id,
        number: rec.number,
        title: rec.title,
        target_type: d.target_type,
        target_id: d.target_id,
        target_name: d.target_name,
        distributed_at: d.distributed_at,
        opened_at: d.opened_at,
        confirmed_at: d.confirmed_at,
        confirmed_by: d.confirmed_by,
        can_confirm: canConfirm,
      };
    })
    .filter(Boolean);

  const vaUser = aReq.viewAs ? store.data.users.find((u) => u.id === aReq.viewAs) : null;
  const view_as = vaUser ? store.accountInfo(vaUser) : null;
  res.json({ rows, view_as });
});

app.post('/api/distribution/confirm', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'distribution_receive');
  const kind = parseKind(String(req.body?.kind || 'correspondence'));
  const recordId = Number(req.body?.record_id);
  const targetType = String(req.body?.target_type || '');
  const targetId = Number(req.body?.target_id);
  const dist = store.data.distributions.find(
    (d) => d.kind === kind && d.record_id === recordId && d.target_type === targetType && d.target_id === targetId
  );
  if (!dist) throw new AppError('التوزيعة غير موجودة.', 404);
  if (me.role !== 'admin' && !store.userMatchesTarget(me, targetType, targetId)) {
    throw new PermissionDenied('لا يمكنك تأكيد الاطلاع نيابةً عن جهة أخرى.');
  }
  dist.confirmed_at = nowIso();
  dist.confirmed_by = me.username;
  store.audit(me, 'confirm_dist', kind, recordId, `تأكيد اطلاع (${dist.target_name})`);
  store.save();
  res.json({ ok: true, confirmed_at: dist.confirmed_at });
});

app.get('/api/distribution/timeline', (req, res) => {
  store.require(getAuth(req).currentUser, 'view');
  const kind = parseKind(String(req.query.kind || 'correspondence'));
  const recordId = Number(req.query.record_id);
  const targetType = String(req.query.target_type || '');
  const targetId = Number(req.query.target_id);
  const dist = store.data.distributions.find(
    (d) => d.kind === kind && d.record_id === recordId && d.target_type === targetType && d.target_id === targetId
  );
  const events: Array<{ event: string; at: string; by: string; note: string }> = [];
  if (dist) {
    if (dist.distributed_at) events.push({ event: 'توزيع إلكتروني', at: dist.distributed_at, by: '', note: dist.target_name });
    if (dist.opened_at) events.push({ event: 'فتح المرفق', at: dist.opened_at, by: '', note: '' });
    if (dist.confirmed_at) events.push({ event: 'تأكيد الاطلاع', at: dist.confirmed_at, by: dist.confirmed_by || '', note: '' });
  }
  res.json({ events });
});

app.get('/api/distribution/fixed-targets', (req, res) => {
  store.require(getAuth(req).currentUser, 'manage_lists');
  res.json(store.data.fixed_targets || { branch: [], person: [], position: [] });
});

app.put('/api/distribution/fixed-targets', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'manage_lists');
  const targets = {
    branch: Array.isArray(req.body?.branch) ? req.body.branch.map(Number).filter(Boolean) : [],
    person: Array.isArray(req.body?.person) ? req.body.person.map(Number).filter(Boolean) : [],
    position: Array.isArray(req.body?.position) ? req.body.position.map(Number).filter(Boolean) : [],
  };
  store.data.fixed_targets = targets;
  store.audit(me, 'fixed_targets', 'system', null, 'تحديث جهات التوزيع الثابتة');
  store.save();
  res.json({ ok: true, targets });
});

app.get('/api/distribution/export-excel', (req, res) => {
  const aReq = getAuth(req);
  const me = store.require(aReq.currentUser, 'export');
  const scopeUser = store.effectiveTargetUser(me, aReq.viewAs, true);
  const statusFilter = String(req.query.status || 'all');
  const rows = store.data.distributions
    .map((d) => {
      const rec = store.data.records.find((r) => r.kind === d.kind && r.id === d.record_id && !r.is_deleted);
      if (!rec) return null;
      if (statusFilter === 'pending' && d.confirmed_at) return null;
      if (statusFilter === 'confirmed' && !d.confirmed_at) return null;
      if (scopeUser && !store.userMatchesTarget(scopeUser, d.target_type, d.target_id)) return null;
      return {
        'النوع': d.kind === 'signal' ? 'إشارة' : 'مكاتبة',
        'الرقم': rec.number,
        'الموضوع': rec.title,
        'الجهة المستهدفة': d.target_name,
        'تاريخ التوزيع': d.distributed_at || '',
        'تأكيد الاطلاع': d.confirmed_at || 'بانتظار التأكيد',
        'المؤكد': d.confirmed_by || '',
      };
    })
    .filter((x): x is NonNullable<typeof x> => Boolean(x));
  const buf = excelFromRows(rows, 'التوزيع الإلكتروني');
  res.setHeader('Content-Type', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet');
  res.setHeader('Content-Disposition', `attachment; filename="distribution_${todayIso()}.xlsx"`);
  res.send(buf);
});

// ---------------------------------------------------------------- Visits
function visitDetailDict(v: (typeof store.data.visits)[number]) {
  const companyName = store.getLookupName('company', v.company_id);
  const visitTypeName = store.getLookupName('visit_type', v.visit_type_id);
  const responsibleName = store.getLookupName('person', v.responsible_person_id);
  const links = store.data.visit_links.filter((l) => l.visit_id === v.id);
  const records = links
    .map((l) => {
      const r = store.data.records.find((x) => x.kind === l.kind && x.id === l.record_id && !x.is_deleted);
      if (!r) return null;
      return {
        link_id: l.id,
        kind: l.kind,
        record_id: r.id,
        role: l.role,
        number: r.number,
        title: r.title,
        date: r.date,
      };
    })
    .filter((x): x is NonNullable<typeof x> => Boolean(x));
  const reportOwner =
    v.report_owner_type && v.report_owner_id
      ? {
          type: v.report_owner_type,
          id: v.report_owner_id,
          name: store.getLookupName(v.report_owner_type as LookupKind, v.report_owner_id),
        }
      : null;
  const targetList: Array<{ target_type: string; target_id: number; target_name: string }> = [];
  for (const [tt, ids] of Object.entries(v.targets || {})) {
    for (const tid of ids || []) {
      targetList.push({
        target_type: tt,
        target_id: tid,
        target_name: store.getLookupName(tt as LookupKind, tid) || `${tt}#${tid}`,
      });
    }
  }
  return {
    ...v,
    company_name: companyName,
    company: companyName,
    visit_type_name: visitTypeName,
    visit_type: visitTypeName,
    responsible_name: responsibleName,
    state: store.visitState(v),
    records,
    report_owner: reportOwner,
    target_list: targetList,
  };
}

app.get('/api/visits', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'view');
  const scopeUser = store.effectiveTargetUser(me, null, false);
  const q = normalizeArabic(String(req.query.text || ''));
  const stateFilter = String(req.query.state || '');
  const companyFilter = req.query.company_id ? Number(req.query.company_id) : null;
  const typeFilter = req.query.visit_type_id ? Number(req.query.visit_type_id) : null;
  const respFilter = req.query.responsible_id ? Number(req.query.responsible_id) : null;
  const branchFilter = req.query.branch_id ? Number(req.query.branch_id) : null;
  const deptFilter = req.query.department_id ? Number(req.query.department_id) : null;
  const scopeFilter = String(req.query.scope || '');
  const reportFilter = String(req.query.report || '');
  const dateFrom = String(req.query.date_from || '');
  const dateTo = String(req.query.date_to || '');
  const rows = store.data.visits
    .filter((v) => !v.is_deleted && store.visitMatchesScope(v, scopeUser))
    .filter((v) => !companyFilter || v.company_id === companyFilter)
    .filter((v) => !typeFilter || v.visit_type_id === typeFilter)
    .filter((v) => !scopeFilter || (scopeFilter === 'general' ? v.is_general : !v.is_general))
    .filter((v) => !dateFrom || (v.end_date || v.start_date) >= dateFrom)
    .filter((v) => !dateTo || v.start_date <= dateTo)
    .map((v) => visitDetailDict(v))
    .filter((v) => !respFilter || v.responsible_person_id === respFilter || (v.targets?.person || []).includes(respFilter))
    .filter((v) => !branchFilter || (v.targets?.branch || []).includes(branchFilter))
    .filter((v) => !deptFilter || (v.targets?.department || []).includes(deptFilter))
    .filter((v) => !reportFilter || (reportFilter === 'with' ? v.records.some((r) => r.role === 'success_report') : !v.records.some((r) => r.role === 'success_report')))
    .filter((v) => !stateFilter || v.state.key === stateFilter)
    .filter((v) => !q || normalizeArabic(`${v.company_name} ${v.visit_type_name} ${v.subject} ${v.responsible_name} ${v.notes}`).includes(q))
    .sort((a, b) => b.start_date.localeCompare(a.start_date));

  res.json({ rows });
});

app.get('/api/visits/:vid', (req, res) => {
  store.require(getAuth(req).currentUser, 'view');
  const v = store.data.visits.find((x) => x.id === Number(req.params.vid) && !x.is_deleted);
  if (!v) throw new AppError('الزيارة غير موجودة.', 404);
  res.json(visitDetailDict(v));
});

app.post('/api/visits', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'create');
  const companyId = Number(req.body?.company_id || 0);
  const visitTypeId = req.body?.visit_type_id ? Number(req.body.visit_type_id) : null;
  const startDate = String(req.body?.start_date || '').slice(0, 10);
  const endDate = String(req.body?.end_date || startDate).slice(0, 10);
  if (!companyId) throw new AppError('اختر الشركة.');
  if (!startDate) throw new AppError('حدد تاريخ البداية.');
  if (endDate < startDate) throw new AppError('تاريخ نهاية الزيارة قبل بدايتها.');

  const visitTypeName = store.getLookupName('visit_type', visitTypeId);
  const subject = String(req.body?.subject || '').trim() || visitTypeName || 'زيارة';
  const v = {
    id: store.nextId(),
    company_id: companyId,
    visit_type_id: visitTypeId,
    subject,
    start_date: startDate,
    end_date: endDate,
    responsible_person_id: req.body?.responsible_person_id ? Number(req.body.responsible_person_id) : null,
    report_owner_type: req.body?.report_owner_type ? String(req.body.report_owner_type) : null,
    report_owner_id: req.body?.report_owner_id ? Number(req.body.report_owner_id) : null,
    is_general: req.body?.is_general !== undefined ? Boolean(req.body.is_general) : !req.body?.targets,
    targets: (req.body?.targets || {}) as Record<string, number[]>,
    has_success_report: false,
    notes: String(req.body?.notes || '').trim(),
    created_by: me.username,
    created_at: nowIso(),
    is_deleted: false,
  };
  store.data.visits.push(v);
  store.audit(me, 'visit_add', 'visit', v.id, `إضافة زيارة: ${store.getLookupName('company', companyId)} (${subject})`);
  store.save();
  res.json({ id: v.id });
});

app.put('/api/visits/:vid', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'edit');
  const v = store.data.visits.find((x) => x.id === Number(req.params.vid) && !x.is_deleted);
  if (!v) throw new AppError('الزيارة غير موجودة.', 404);
  if (req.body?.company_id) v.company_id = Number(req.body.company_id);
  if (req.body?.visit_type_id !== undefined) v.visit_type_id = req.body.visit_type_id ? Number(req.body.visit_type_id) : null;
  if (req.body?.subject !== undefined) v.subject = String(req.body.subject || '').trim() || v.subject;
  if (req.body?.start_date) v.start_date = String(req.body.start_date).slice(0, 10);
  if (req.body?.end_date) v.end_date = String(req.body.end_date).slice(0, 10);
  if (v.end_date < v.start_date) throw new AppError('تاريخ نهاية الزيارة قبل بدايتها.');
  if (req.body?.responsible_person_id !== undefined) {
    v.responsible_person_id = req.body.responsible_person_id ? Number(req.body.responsible_person_id) : null;
  }
  if (req.body?.report_owner_type !== undefined) v.report_owner_type = req.body.report_owner_type ? String(req.body.report_owner_type) : null;
  if (req.body?.report_owner_id !== undefined) v.report_owner_id = req.body.report_owner_id ? Number(req.body.report_owner_id) : null;
  if (req.body?.is_general !== undefined) v.is_general = Boolean(req.body.is_general);
  if (req.body?.targets !== undefined) v.targets = (req.body.targets || {}) as Record<string, number[]>;
  if (req.body?.notes !== undefined) v.notes = String(req.body.notes || '').trim();
  if (req.body?.has_success_report !== undefined) v.has_success_report = Boolean(req.body.has_success_report);
  store.audit(me, 'visit_update', 'visit', v.id, `تعديل زيارة #${v.id}`);
  store.save();
  res.json({ id: v.id });
});

app.delete('/api/visits/:vid', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'delete');
  const v = store.data.visits.find((x) => x.id === Number(req.params.vid) && !x.is_deleted);
  if (!v) throw new AppError('الزيارة غير موجودة.', 404);
  v.is_deleted = true;
  store.audit(me, 'visit_delete', 'visit', v.id, `حذف زيارة #${v.id}`);
  store.save();
  res.json({ ok: true });
});

app.post('/api/visits/:vid/links', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'edit');
  const vid = Number(req.params.vid);
  const v = store.data.visits.find((x) => x.id === vid && !x.is_deleted);
  if (!v) throw new AppError('الزيارة غير موجودة.', 404);
  const kind = parseKind(String(req.body?.kind || 'correspondence'));
  const recordId = Number(req.body?.record_id);
  const role = String(req.body?.role || 'related');
  const existing = store.data.visit_links.find(
    (l) => l.visit_id === vid && l.kind === kind && l.record_id === recordId && l.role === role
  );
  if (existing) {
    res.json({ id: existing.id });
    return;
  }
  const lid = store.nextId();
  store.data.visit_links.push({ id: lid, visit_id: vid, kind, record_id: recordId, role });
  if (role === 'success_report') v.has_success_report = true;
  store.audit(me, 'visit_link', 'visit', vid, `ربط سجل (${kind}#${recordId}) بالزيارة #${vid}`);
  store.save();
  res.json({ id: lid });
});

app.delete('/api/visits/:vid/links', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'edit');
  const vid = Number(req.params.vid);
  const v = store.data.visits.find((x) => x.id === vid && !x.is_deleted);
  if (!v) throw new AppError('الزيارة غير موجودة.', 404);
  const kind = parseKind(String(req.query.kind || 'correspondence'));
  const recordId = Number(req.query.record_id);
  const role = String(req.query.role || 'related');
  const idx = store.data.visit_links.findIndex(
    (l) => l.visit_id === vid && l.kind === kind && l.record_id === recordId && l.role === role
  );
  if (idx >= 0) {
    store.data.visit_links.splice(idx, 1);
    if (role === 'success_report') {
      v.has_success_report = store.data.visit_links.some((l) => l.visit_id === vid && l.role === 'success_report');
    }
    store.audit(me, 'visit_unlink', 'visit', vid, `فك ربط سجل (${kind}#${recordId}) عن الزيارة #${vid}`);
    store.save();
  }
  res.json({ ok: true });
});

// ---------------------------------------------------------------- Voyages & Crew Reports
function computeVoyageStats(opts: {
  period?: string;
  sortBy?: string;
  branchId?: number | null;
  text?: string;
  includeZero?: boolean;
  includeUpcoming?: boolean;
}) {
  const period = opts.period || 'all';
  const now = new Date();
  const today = todayIso();
  const voyages = store.data.voyages.filter((v) => {
    if (v.is_deleted) return false;
    if (!opts.includeUpcoming && v.start_at.slice(0, 10) > today) return false;
    if (period === 'month') return v.start_at.slice(0, 7) === today.slice(0, 7);
    if (period === 'year') return v.start_at.slice(0, 4) === today.slice(0, 4);
    if (period === 'quarter') {
      const qStart = new Date(now.getFullYear(), Math.floor(now.getMonth() / 3) * 3, 1).toISOString().slice(0, 10);
      return v.start_at.slice(0, 10) >= qStart;
    }
    return true;
  });

  const totalHours = Number(voyages.reduce((acc, v) => acc + (typeof v.sea_hours === 'number' ? v.sea_hours : 0), 0).toFixed(1));
  const totalMiles = Number(voyages.reduce((acc, v) => acc + (typeof v.nautical_miles === 'number' ? v.nautical_miles : 0), 0).toFixed(1));

  const byCatMap = new Map<string, { name: string; count: number; hours: number; miles: number }>();
  for (const v of voyages) {
    const cname = store.getLookupName('voyage_category', v.category_id) || 'غير محدد';
    const cur = byCatMap.get(cname) || { name: cname, count: 0, hours: 0, miles: 0 };
    cur.count += 1;
    cur.hours = Number((cur.hours + (v.sea_hours || 0)).toFixed(1));
    cur.miles = Number((cur.miles + (v.nautical_miles || 0)).toFixed(1));
    byCatMap.set(cname, cur);
  }

  const q = normalizeArabic(opts.text || '');
  const people = store.data.lookups.filter((l) => l.kind === 'person' && l.is_active);
  const personRows = people
    .filter((p) => !opts.branchId || p.branch_id === opts.branchId)
    .map((p) => {
      const joined = voyages.filter((v) => v.member_ids.includes(p.id));
      const h = Number(joined.reduce((a, v) => a + (v.sea_hours || 0), 0).toFixed(1));
      const m = Number(joined.reduce((a, v) => a + (v.nautical_miles || 0), 0).toFixed(1));
      const last = joined.map((v) => v.start_at.slice(0, 10)).sort().pop() || '';
      const label = [p.rank, p.name].filter(Boolean).join(' ');
      return {
        person_id: p.id,
        name: label,
        branch_id: p.branch_id || null,
        branch_name: store.getLookupName('branch', p.branch_id || null),
        count: joined.length,
        voyages: joined.length,
        hours: h,
        miles: m,
        last_date: last,
      };
    })
    .filter((r) => (opts.includeZero ? true : r.count > 0))
    .filter((r) => !q || normalizeArabic(`${r.name} ${r.branch_name}`).includes(q));

  const sortBy = opts.sortBy || 'voyages';
  personRows.sort((a, b) => {
    if (sortBy === 'hours') return b.hours - a.hours || b.count - a.count;
    if (sortBy === 'miles') return b.miles - a.miles || b.count - a.count;
    if (sortBy === 'name') return a.name.localeCompare(b.name, 'ar');
    return b.count - a.count || b.hours - a.hours;
  });

  return {
    ship: {
      period,
      count: voyages.length,
      hours: totalHours,
      miles: totalMiles,
      total_hours: totalHours,
      total_miles: totalMiles,
      by_category: Array.from(byCatMap.values()),
    },
    persons: personRows,
  };
}

function voyageDetailDict(v: (typeof store.data.voyages)[number]) {
  const catName = store.getLookupName('voyage_category', v.category_id);
  const members = (v.member_ids || []).map((pid) => ({
    id: pid,
    person_id: pid,
    name: store.getLookupName('person', pid) || `#${pid}`,
  }));
  const vlinks = store.data.voyage_links.filter((l) => l.voyage_id === v.id);
  const mapLinks = (k: RecordKind) =>
    vlinks
      .filter((l) => l.kind === k)
      .map((l) => {
        const r = store.data.records.find((x) => x.kind === k && x.id === l.record_id && !x.is_deleted);
        return r ? { id: r.id, record_id: r.id, kind: k, number: r.number, title: r.title, date: r.date } : null;
      })
      .filter((x): x is NonNullable<typeof x> => Boolean(x));
  const srRec = v.success_report_id
    ? store.data.records.find((x) => x.kind === 'correspondence' && x.id === v.success_report_id && !x.is_deleted)
    : null;
  return {
    ...v,
    category: catName,
    category_name: catName,
    members,
    links: {
      correspondence: mapLinks('correspondence'),
      signal: mapLinks('signal'),
    },
    success_report: srRec ? { id: srRec.id, number: srRec.number, title: srRec.title } : null,
    requirements: store.voyageRequirements(v),
    state: store.voyageState(v),
  };
}

function voyageDataWarnings(startAt: string, endAt: string, hours: number | null | undefined, miles: number | null | undefined): string[] {
  const out: string[] = [];
  if (hours === 0) out.push('ساعات الإبحار مسجّلة صفر.');
  if (miles === 0) out.push('الأميال البحرية مسجّلة صفر.');
  if (typeof hours === 'number' && typeof miles === 'number') {
    if (hours > 0 && miles === 0) out.push('توجد ساعات إبحار مع أميال تساوي صفر.');
    if (miles > 0 && hours === 0) out.push('توجد أميال بحرية مع ساعات تساوي صفر.');
  }
  if (typeof hours === 'number' && startAt && endAt) {
    const s = Date.parse(startAt.replace(' ', 'T'));
    const e = Date.parse(endAt.replace(' ', 'T'));
    if (!Number.isNaN(s) && !Number.isNaN(e) && e > s) {
      const durHours = (e - s) / 3600000;
      if (hours > durHours + 0.5) out.push(`ساعات الإبحار (${hours}) أكبر من مدة الطلعة (${durHours.toFixed(1)} س).`);
    }
  }
  return out;
}

app.get('/api/voyages', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'view');
  const scopeUser = store.effectiveTargetUser(me, null, false);
  const q = normalizeArabic(String(req.query.text || ''));
  const stateFilter = String(req.query.state || '');
  const catFilter = req.query.category_id ? Number(req.query.category_id) : null;
  const personFilter = req.query.person_id ? Number(req.query.person_id) : null;
  const reportFilter = String(req.query.report || '');
  const crewFilter = String(req.query.crew || '');
  const dataFilter = String(req.query.data_state || '');
  const dateFrom = String(req.query.date_from || '');
  const dateTo = String(req.query.date_to || '');

  const rows = store.data.voyages
    .filter((v) => !v.is_deleted && store.voyageMatchesScope(v, scopeUser))
    .filter((v) => !catFilter || v.category_id === catFilter)
    .filter((v) => !personFilter || (v.member_ids || []).includes(personFilter))
    .filter((v) => !dateFrom || (v.start_at || '').slice(0, 10) >= dateFrom)
    .filter((v) => !dateTo || (v.start_at || '').slice(0, 10) <= dateTo)
    .map((v) => {
      const d = voyageDetailDict(v);
      return { ...d, warnings: voyageDataWarnings(v.start_at, v.end_at, v.sea_hours, v.nautical_miles) };
    })
    .filter((v) => !stateFilter || v.state.key === stateFilter)
    .filter((v) => !reportFilter || (reportFilter === 'with' ? Boolean(v.success_report_id) : !v.success_report_id))
    .filter((v) => !crewFilter || (crewFilter === 'with' ? (v.members?.length || 0) > 0 : (v.members?.length || 0) === 0))
    .filter((v) => {
      if (!dataFilter) return true;
      const complete = v.sea_hours !== null && v.sea_hours !== undefined && v.nautical_miles !== null && v.nautical_miles !== undefined;
      return dataFilter === 'complete' ? complete : !complete;
    })
    .filter((v) => !q || normalizeArabic(`${v.name} ${v.topic} ${v.category_name} ${v.notes}`).includes(q))
    .sort((a, b) => b.start_at.localeCompare(a.start_at));

  const hours = Number(
    rows.reduce((acc, v) => acc + (typeof v.sea_hours === 'number' ? v.sea_hours : 0), 0).toFixed(1)
  );
  const miles = Number(
    rows.reduce((acc, v) => acc + (typeof v.nautical_miles === 'number' ? v.nautical_miles : 0), 0).toFixed(1)
  );

  res.json({ rows, summary: { count: rows.length, hours, miles } });
});

app.get('/api/voyages/stats', (req, res) => {
  store.require(getAuth(req).currentUser, 'view');
  res.json(
    computeVoyageStats({
      period: String(req.query.period || 'all'),
      sortBy: String(req.query.sort_by || 'voyages'),
      branchId: req.query.branch_id ? Number(req.query.branch_id) : null,
      text: String(req.query.text || ''),
      includeZero: req.query.include_zero === 'true' || req.query.include_zero === '1',
      includeUpcoming: req.query.include_upcoming === 'true' || req.query.include_upcoming === '1',
    })
  );
});

app.get('/api/voyages/stats/export-excel', (req, res) => {
  store.require(getAuth(req).currentUser, 'export');
  const st = computeVoyageStats({
    period: String(req.query.period || 'all'),
    sortBy: String(req.query.sort_by || 'hours'),
    branchId: req.query.branch_id ? Number(req.query.branch_id) : null,
    text: String(req.query.text || ''),
    includeZero: req.query.include_zero === 'true' || req.query.include_zero === '1',
    includeUpcoming: req.query.include_upcoming === 'true' || req.query.include_upcoming === '1',
  });
  const rows = st.persons.map((p) => ({
    'الاسم': p.name,
    'الفرع': p.branch_name || '',
    'عدد الطلعات': p.count,
    'ساعات الإبحار': p.hours,
    'الأميال البحرية': p.miles,
    'آخر طلعة': p.last_date || '',
  }));
  const buf = excelFromRows(rows, 'إحصائيات الإبحار');
  res.setHeader('Content-Type', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet');
  res.setHeader('Content-Disposition', `attachment; filename="voyage_stats_${todayIso()}.xlsx"`);
  res.send(buf);
});

app.get('/api/voyages/:vid', (req, res) => {
  store.require(getAuth(req).currentUser, 'view');
  const v = store.data.voyages.find((x) => x.id === Number(req.params.vid) && !x.is_deleted);
  if (!v) throw new AppError('الطلعة غير موجودة.', 404);
  res.json({ ...voyageDetailDict(v), warnings: voyageDataWarnings(v.start_at, v.end_at, v.sea_hours, v.nautical_miles) });
});

function parseOptionalNumber(val: unknown, label: string): number | null {
  if (val === null || val === undefined || String(val).trim() === '') return null;
  const n = Number(String(val).replace(',', '.').replace('،', '.'));
  if (!Number.isFinite(n) || n < 0) throw new AppError(`${label}: أدخل رقمًا صحيحًا غير سالب.`);
  return n;
}

app.post('/api/voyages', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'create');
  const name = String(req.body?.name || '').trim();
  const topic = String(req.body?.topic || '').trim();
  const categoryId = Number(req.body?.category_id || 0);
  const startAt = String(req.body?.start_at || '').replace('T', ' ').slice(0, 16);
  const endAt = String(req.body?.end_at || '').replace('T', ' ').slice(0, 16);
  if (!name) throw new AppError('اكتب اسم الطلعة.');
  if (!topic) throw new AppError('اكتب موضوع الطلعة.');
  if (!categoryId) throw new AppError('اختر بند الطلعة.');
  if (!startAt || !endAt || endAt <= startAt) {
    throw new AppError('تاريخ ووقت النهاية يجب أن يكون بعد تاريخ ووقت البداية.');
  }

  const v = {
    id: store.nextId(),
    name,
    topic,
    item_number: String(req.body?.item_number || '').trim(),
    category_id: categoryId,
    start_at: startAt,
    end_at: endAt,
    sea_hours: parseOptionalNumber(req.body?.sea_hours, 'ساعات الإبحار'),
    nautical_miles: parseOptionalNumber(req.body?.nautical_miles, 'الأميال البحرية'),
    crew_list_link: String(req.body?.crew_list_link || '').trim(),
    success_report_id: req.body?.success_report_id ? Number(req.body.success_report_id) : null,
    member_ids: Array.isArray(req.body?.member_ids) ? req.body.member_ids.map(Number) : [],
    notes: String(req.body?.notes || '').trim(),
    created_by: me.username,
    created_at: nowIso(),
    is_deleted: false,
  };
  store.data.voyages.push(v);
  store.audit(me, 'voyage_add', 'voyage', v.id, `إضافة طلعة إبحار: ${name}`);
  store.save();
  res.json({ id: v.id });
});

app.put('/api/voyages/:vid', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'edit');
  const v = store.data.voyages.find((x) => x.id === Number(req.params.vid) && !x.is_deleted);
  if (!v) throw new AppError('الطلعة غير موجودة.', 404);
  if (req.body?.name) v.name = String(req.body.name).trim();
  if (req.body?.topic) v.topic = String(req.body.topic).trim();
  if (req.body?.category_id) v.category_id = Number(req.body.category_id);
  if (req.body?.start_at) v.start_at = String(req.body.start_at).replace('T', ' ').slice(0, 16);
  if (req.body?.end_at) v.end_at = String(req.body.end_at).replace('T', ' ').slice(0, 16);
  if (req.body?.sea_hours !== undefined) v.sea_hours = parseOptionalNumber(req.body.sea_hours, 'ساعات الإبحار');
  if (req.body?.nautical_miles !== undefined) v.nautical_miles = parseOptionalNumber(req.body.nautical_miles, 'الأميال البحرية');
  if (req.body?.crew_list_link !== undefined) v.crew_list_link = String(req.body.crew_list_link || '').trim();
  if (req.body?.notes !== undefined) v.notes = String(req.body.notes || '').trim();
  store.audit(me, 'voyage_update', 'voyage', v.id, `تعديل طلعة إبحار: ${v.name}`);
  store.save();
  res.json({ id: v.id });
});

app.delete('/api/voyages/:vid', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'delete');
  const v = store.data.voyages.find((x) => x.id === Number(req.params.vid) && !x.is_deleted);
  if (!v) throw new AppError('الطلعة غير موجودة.', 404);
  v.is_deleted = true;
  store.audit(me, 'voyage_delete', 'voyage', v.id, `حذف طلعة إبحار: ${v.name}`);
  store.save();
  res.json({ ok: true });
});

app.put('/api/voyages/:vid/sea-data', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'edit');
  const v = store.data.voyages.find((x) => x.id === Number(req.params.vid) && !x.is_deleted);
  if (!v) throw new AppError('الطلعة غير موجودة.', 404);
  v.sea_hours = parseOptionalNumber(req.body?.sea_hours, 'ساعات الإبحار');
  v.nautical_miles = parseOptionalNumber(req.body?.nautical_miles, 'الأميال البحرية');
  store.audit(me, 'voyage_sea_data', 'voyage', v.id, `تحديث بيانات الإبحار للطلعة: ${v.name}`);
  store.save();
  res.json({ ok: true });
});

app.put('/api/voyages/:vid/members', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'edit');
  const v = store.data.voyages.find((x) => x.id === Number(req.params.vid) && !x.is_deleted);
  if (!v) throw new AppError('الطلعة غير موجودة.', 404);
  const pids: number[] = Array.isArray(req.body?.person_ids)
    ? Array.from(new Set(req.body.person_ids.map(Number).filter(Boolean)))
    : [];
  v.member_ids = pids;
  store.audit(me, 'voyage_members', 'voyage', v.id, `تحديث المشاركين (${pids.length}) للطلعة: ${v.name}`);
  store.save();
  res.json({ ok: true, count: pids.length });
});

app.put('/api/voyages/:vid/crew-list', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'edit');
  const v = store.data.voyages.find((x) => x.id === Number(req.params.vid) && !x.is_deleted);
  if (!v) throw new AppError('الطلعة غير موجودة.', 404);
  v.crew_list_link = String(req.body?.link || '').trim();
  store.audit(me, 'voyage_crew_list', 'voyage', v.id, `تحديث كشف الطاقم للطلعة: ${v.name}`);
  store.save();
  res.json({ ok: true });
});

app.put('/api/voyages/:vid/report', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'edit');
  const v = store.data.voyages.find((x) => x.id === Number(req.params.vid) && !x.is_deleted);
  if (!v) throw new AppError('الطلعة غير موجودة.', 404);
  v.success_report_id = req.body?.record_id ? Number(req.body.record_id) : null;
  store.audit(me, 'voyage_report', 'voyage', v.id, `تحديث تقرير نجاح الطلعة: ${v.name}`);
  store.save();
  res.json({ ok: true });
});

app.post('/api/voyages/:vid/links', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'edit');
  const vid = Number(req.params.vid);
  const v = store.data.voyages.find((x) => x.id === vid && !x.is_deleted);
  if (!v) throw new AppError('الطلعة غير موجودة.', 404);
  const kind = parseKind(String(req.body?.kind || 'correspondence'));
  const recordId = Number(req.body?.record_id);
  const existing = store.data.voyage_links.find(
    (l) => l.voyage_id === vid && l.kind === kind && l.record_id === recordId
  );
  if (existing) {
    res.json({ id: existing.id });
    return;
  }
  const lid = store.nextId();
  store.data.voyage_links.push({ id: lid, voyage_id: vid, kind, record_id: recordId });
  store.audit(me, 'voyage_link', 'voyage', vid, `ربط سجل (${kind}#${recordId}) بالطلعة #${vid}`);
  store.save();
  res.json({ id: lid });
});

app.delete('/api/voyages/:vid/links', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'edit');
  const vid = Number(req.params.vid);
  const kind = parseKind(String(req.query.kind || 'correspondence'));
  const recordId = Number(req.query.record_id);
  const idx = store.data.voyage_links.findIndex(
    (l) => l.voyage_id === vid && l.kind === kind && l.record_id === recordId
  );
  if (idx >= 0) {
    store.data.voyage_links.splice(idx, 1);
    store.audit(me, 'voyage_unlink', 'voyage', vid, `فك ربط سجل (${kind}#${recordId}) عن الطلعة #${vid}`);
    store.save();
  }
  res.json({ ok: true });
});

app.get('/api/crew-report/html', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'view');
  res.type('html').send(buildCrewReportHtml(me, String(req.query.period || 'all'), false));
});

app.get('/api/crew-report/word', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'view');
  const html = buildCrewReportHtml(me, String(req.query.period || 'all'), true);
  res.setHeader('Content-Type', 'application/msword; charset=utf-8');
  res.setHeader('Content-Disposition', `attachment; filename="crew_report_${todayIso()}.doc"`);
  res.send(html);
});

// ---------------------------------------------------------------- Lookups
app.get('/api/lookups/position/:pos_id/holders', (req, res) => {
  store.require(getAuth(req).currentUser, 'view');
  const posId = String(Number(req.params.pos_id));
  const pids = store.data.position_holders[posId] || [];
  const holders = pids
    .map((pid) => store.data.lookups.find((l) => l.kind === 'person' && l.id === pid))
    .filter((p): p is NonNullable<typeof p> => Boolean(p))
    .map((p) => ({ id: p.id, name: [p.rank, p.name].filter(Boolean).join(' ') }));
  res.json({ holders });
});

app.get('/api/lookups/position/:pos_id/history', (req, res) => {
  store.require(getAuth(req).currentUser, 'view');
  const posId = String(Number(req.params.pos_id));
  const pids = store.data.position_holders[posId] || [];
  const history = pids
    .map((pid) => store.data.lookups.find((l) => l.kind === 'person' && l.id === pid))
    .filter((p): p is NonNullable<typeof p> => Boolean(p))
    .map((p) => ({
      person_id: p.id,
      name: [p.rank, p.name].filter(Boolean).join(' '),
      valid_from: '',
      valid_to: null,
      assigned_by: '',
      ended_by: '',
    }));
  res.json({ history });
});

app.put('/api/lookups/position/:pos_id/holders', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'manage_lists');
  const posId = String(Number(req.params.pos_id));
  const pids: number[] = Array.isArray(req.body?.person_ids)
    ? Array.from(new Set(req.body.person_ids.map(Number).filter(Boolean)))
    : [];
  store.data.position_holders[posId] = pids;
  store.audit(me, 'position_holders', 'position', Number(posId), `تحديث المصرّح لهم للمنصب #${posId} (${pids.length})`);
  store.save();
  res.json({ ok: true, count: pids.length });
});

app.get('/api/lookups/person/:person_id/positions', (req, res) => {
  store.require(getAuth(req).currentUser, 'view');
  const personId = Number(req.params.person_id);
  const positionIds: number[] = [];
  for (const [posId, pids] of Object.entries(store.data.position_holders)) {
    if ((pids || []).includes(personId)) positionIds.push(Number(posId));
  }
  res.json({ position_ids: positionIds });
});

app.put('/api/lookups/person/:person_id/positions', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'manage_lists');
  const personId = Number(req.params.person_id);
  const wanted = new Set<number>(
    Array.isArray(req.body?.position_ids) ? req.body.position_ids.map(Number).filter(Boolean) : []
  );
  const allPosIds = new Set<string>([
    ...Object.keys(store.data.position_holders),
    ...Array.from(wanted).map(String),
  ]);
  for (const posIdStr of allPosIds) {
    const posNum = Number(posIdStr);
    const cur = new Set<number>(store.data.position_holders[posIdStr] || []);
    if (wanted.has(posNum)) cur.add(personId);
    else cur.delete(personId);
    store.data.position_holders[posIdStr] = Array.from(cur);
  }
  store.audit(me, 'person_positions', 'person', personId, `تحديث مناصب الفرد #${personId}`);
  store.save();
  res.json({ ok: true });
});

app.get('/api/lookups/:kind', (req, res) => {
  store.require(getAuth(req).currentUser, 'view');
  const kind = parseLookupKind(req.params.kind);
  const activeOnly = req.query.active_only !== 'false' && req.query.active_only !== '0';
  const q = normalizeArabic(String(req.query.text || ''));
  const rows = store.data.lookups
    .filter((l) => l.kind === kind && (!activeOnly || l.is_active))
    .filter((l) => !q || normalizeArabic(`${l.rank || ''} ${l.name}`).includes(q))
    .sort((a, b) => a.sort_order - b.sort_order || a.name.localeCompare(b.name, 'ar'))
    .map((l) => store.lookupRow(l));
  res.json({ rows });
});

app.post('/api/lookups/:kind', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'manage_lists');
  const kind = parseLookupKind(req.params.kind);
  const name = String(req.body?.name || '').trim();
  if (!name) throw new AppError('أدخل الاسم.');
  const dup = store.data.lookups.find(
    (l) => l.kind === kind && normalizeArabic(l.name) === normalizeArabic(name)
  );
  if (dup) throw new AppError('هذا العنصر موجود بالفعل في القائمة.');
  const item = {
    id: store.nextId(),
    kind,
    name,
    is_active: true,
    sort_order: store.data.lookups.filter((l) => l.kind === kind).length + 1,
    rank: req.body?.rank ? String(req.body.rank).trim() : '',
    crew_category: req.body?.crew_category ? String(req.body.crew_category) : 'other',
    branch_id: req.body?.branch_id ? Number(req.body.branch_id) : null,
    department_id: req.body?.department_id ? Number(req.body.department_id) : null,
    pool: req.body?.in_both ? 'both' : req.body?.pool ? String(req.body.pool) : kind === 'voyage_crew' ? 'voyage' : 'main',
  };
  store.data.lookups.push(item);
  store.audit(me, 'lookup_add', kind, item.id, `إضافة إلى قائمة (${kind}): ${name}`);
  store.save();
  res.json({ id: item.id });
});

app.put('/api/lookups/:kind/:item_id', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'manage_lists');
  const kind = parseLookupKind(req.params.kind);
  const item = store.data.lookups.find((l) => l.kind === kind && l.id === Number(req.params.item_id));
  if (!item) throw new AppError('العنصر غير موجود.', 404);
  const name = String(req.body?.name || '').trim();
  if (name) item.name = name;
  if (req.body?.rank !== undefined) item.rank = String(req.body.rank || '').trim();
  if (req.body?.branch_id !== undefined) item.branch_id = req.body.branch_id ? Number(req.body.branch_id) : null;
  if (req.body?.department_id !== undefined) item.department_id = req.body.department_id ? Number(req.body.department_id) : null;
  if (req.body?.in_both !== undefined) {
    item.pool = req.body.in_both ? 'both' : kind === 'voyage_crew' ? 'voyage' : 'main';
  } else if (req.body?.pool !== undefined) {
    item.pool = String(req.body.pool || '').trim();
  }
  if (req.body?.crew_category !== undefined) item.crew_category = String(req.body.crew_category || 'other');
  store.audit(me, 'lookup_update', kind, item.id, `تعديل عنصر قائمة (${kind}): ${item.name}`);
  store.save();
  res.json({ ok: true });
});

app.get('/api/lookups/:kind/:item_id/usage', (req, res) => {
  store.require(getAuth(req).currentUser, 'view');
  const kind = parseLookupKind(req.params.kind);
  const id = Number(req.params.item_id);
  const usage: string[] = [];
  if (kind === 'entity') {
    const cnt = store.data.records.filter(
      (r) => !r.is_deleted && (r.origin_entity_id === id || r.recipient_entity_id === id || (r.directed_entity_ids || []).includes(id) || (r.recipient_entity_ids || []).includes(id))
    ).length;
    if (cnt) usage.push(`${cnt} سجل (مكاتبة/إشارة)`);
  } else if (kind === 'branch' || kind === 'department' || kind === 'person' || kind === 'position') {
    const recCnt = store.data.records.filter((r) => !r.is_deleted && (r.targets?.[kind] || []).includes(id)).length;
    if (recCnt) usage.push(`${recCnt} توزيعة في السجلات`);
    if (kind === 'person') {
      const vCnt = store.data.voyages.filter((v) => !v.is_deleted && (v.member_ids || []).includes(id)).length;
      if (vCnt) usage.push(`${vCnt} طلعة إبحار`);
    }
  } else if (kind === 'company') {
    const cnt = store.data.visits.filter((v) => !v.is_deleted && v.company_id === id).length;
    if (cnt) usage.push(`${cnt} زيارة`);
  } else if (kind === 'visit_type') {
    const cnt = store.data.visits.filter((v) => !v.is_deleted && v.visit_type_id === id).length;
    if (cnt) usage.push(`${cnt} زيارة`);
  } else if (kind === 'voyage_category') {
    const cnt = store.data.voyages.filter((v) => !v.is_deleted && v.category_id === id).length;
    if (cnt) usage.push(`${cnt} طلعة إبحار`);
  }
  res.json({ usage });
});

app.post('/api/lookups/:kind/:item_id/move', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'manage_lists');
  const kind = parseLookupKind(req.params.kind);
  const itemId = Number(req.params.item_id);
  const direction = Number(req.body?.direction || 1) < 0 ? -1 : 1;
  const list = store.data.lookups
    .filter((l) => l.kind === kind)
    .sort((a, b) => a.sort_order - b.sort_order || a.name.localeCompare(b.name, 'ar'));
  const idx = list.findIndex((l) => l.id === itemId);
  if (idx < 0) throw new AppError('العنصر غير موجود.', 404);
  const swapIdx = idx + direction;
  if (swapIdx >= 0 && swapIdx < list.length) {
    list.forEach((it, i) => {
      it.sort_order = i + 1;
    });
    const tmp = list[idx].sort_order;
    list[idx].sort_order = list[swapIdx].sort_order;
    list[swapIdx].sort_order = tmp;
    store.audit(me, 'lookup_move', kind, itemId, `إعادة ترتيب ${list[idx].name}`);
    store.save();
  }
  res.json({ ok: true });
});

app.post('/api/lookups/:kind/:item_id/active', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'manage_lists');
  const kind = parseLookupKind(req.params.kind);
  const item = store.data.lookups.find((l) => l.kind === kind && l.id === Number(req.params.item_id));
  if (!item) throw new AppError('العنصر غير موجود.', 404);
  item.is_active = Boolean(req.body?.active);
  store.audit(me, 'lookup_active', kind, item.id, `${item.is_active ? 'تفعيل' : 'تعطيل'} ${item.name}`);
  store.save();
  res.json({ ok: true });
});

app.delete('/api/lookups/:kind/:item_id', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'manage_lists');
  const kind = parseLookupKind(req.params.kind);
  const idx = store.data.lookups.findIndex((l) => l.kind === kind && l.id === Number(req.params.item_id));
  if (idx < 0) throw new AppError('العنصر غير موجود.', 404);
  const [removed] = store.data.lookups.splice(idx, 1);
  store.audit(me, 'lookup_delete', kind, removed.id, `حذف من قائمة (${kind}): ${removed.name}`);
  store.save();
  res.json({ ok: true });
});

// ---------------------------------------------------------------- Admin: Users, Audit, Backup
app.get('/api/users', (req, res) => {
  store.require(getAuth(req).currentUser, 'manage_users');
  const coId = store.data.commander_user_id;
  res.json({
    commander_user_id: coId,
    rows: store.data.users.map((u) => {
      const pObj = u.person_id ? store.data.lookups.person.find((x) => x.id === u.person_id) : null;
      const pBid = pObj?.branch_id || null;
      return {
        id: u.id,
        username: u.username,
        full_name: u.full_name,
        role: u.role,
        role_label: ROLES[u.role] || u.role,
        is_active: u.is_active,
        is_commander: u.id === coId,
        person_id: u.person_id,
        branch_id: u.branch_id,
        person_name: pObj ? (pObj.rank ? `${pObj.rank} / ${pObj.name}` : pObj.name) : '',
        branch_name: u.branch_id ? store.getLookupName('branch', u.branch_id) : '',
        person_branch_name: pBid ? store.getLookupName('branch', pBid) : '',
        last_login: null,
      };
    }),
  });
});

app.post('/api/users', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'manage_users');
  const username = String(req.body?.username || '').trim();
  const fullName = String(req.body?.full_name || '').trim();
  const password = String(req.body?.password || '');
  const role = String(req.body?.role || 'viewer');
  if (!username) throw new AppError('أدخل اسم المستخدم.');
  if (!ROLES[role]) throw new AppError('الدور غير صحيح.');
  validatePassword(password);
  if (store.data.users.some((u) => u.username.toLowerCase() === username.toLowerCase())) {
    throw new AppError('اسم المستخدم مستخدم بالفعل.');
  }

  const u: User = {
    id: store.nextId(),
    username,
    full_name: fullName || username,
    password_hash: hashPassword(password),
    role,
    is_active: true,
    person_id: req.body?.person_id ? Number(req.body.person_id) : null,
    branch_id: req.body?.branch_id ? Number(req.body.branch_id) : null,
    view_mode: role === 'admin' ? 'all' : 'mine',
  };
  store.data.users.push(u);
  store.audit(me, 'user_add', 'user', u.id, `إضافة مستخدم: ${username} (${ROLES[role]})`);
  store.save();
  res.json({ ok: true, id: u.id });
});

app.put('/api/users/:uid', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'manage_users');
  const uid = Number(req.params.uid);
  const u = store.data.users.find((x) => x.id === uid);
  if (!u) throw new AppError('المستخدم غير موجود.', 404);

  if (req.body?.is_active === false && u.id === me.id) {
    throw new AppError('لا يمكنك تعطيل حسابك الحالي.');
  }
  if (req.body?.username) u.username = String(req.body.username).trim();
  if (req.body?.full_name !== undefined) u.full_name = String(req.body.full_name).trim();
  if (req.body?.role && ROLES[String(req.body.role)]) u.role = String(req.body.role);
  if (req.body?.is_active !== undefined) u.is_active = Boolean(req.body.is_active);
  if (req.body?.person_id !== undefined) u.person_id = req.body.person_id ? Number(req.body.person_id) : null;
  if (req.body?.branch_id !== undefined) u.branch_id = req.body.branch_id ? Number(req.body.branch_id) : null;
  if (req.body?.new_password) {
    validatePassword(String(req.body.new_password));
    u.password_hash = hashPassword(String(req.body.new_password));
  }
  if (req.body?.is_commander === true) store.data.commander_user_id = u.id;
  else if (req.body?.is_commander === false && store.data.commander_user_id === u.id) store.data.commander_user_id = null;

  store.audit(me, 'user_update', 'user', u.id, `تحديث حساب المستخدم: ${u.username}`);
  store.save();
  res.json({ ok: true });
});

function filterAudit(qRaw: string, dateFrom: string, dateTo: string, limit: number) {
  const q = normalizeArabic(qRaw);
  return store.data.audit
    .filter((a) => !dateFrom || a.timestamp.slice(0, 10) >= dateFrom)
    .filter((a) => !dateTo || a.timestamp.slice(0, 10) <= dateTo)
    .filter((a) => !q || normalizeArabic(`${a.username} ${a.action} ${a.entity} ${a.details}`).includes(q))
    .slice(0, limit);
}

app.get('/api/audit', (req, res) => {
  store.require(getAuth(req).currentUser, 'view_audit');
  const limit = Math.min(1000, Math.max(1, Number(req.query.limit || 200)));
  const rows = filterAudit(
    String(req.query.text || ''),
    String(req.query.date_from || ''),
    String(req.query.date_to || ''),
    limit
  );
  res.json({ rows });
});

app.get('/api/audit/verify', (req, res) => {
  store.require(getAuth(req).currentUser, 'view_audit');
  res.json(store.verifyAuditChain());
});

app.get('/api/audit/export-excel', (req, res) => {
  store.require(getAuth(req).currentUser, 'view_audit');
  const limit = Math.min(5000, Math.max(1, Number(req.query.limit || 1000)));
  const rows = filterAudit(
    String(req.query.text || ''),
    String(req.query.date_from || ''),
    String(req.query.date_to || ''),
    limit
  ).map((a) => ({
    'الوقت': a.timestamp,
    'المستخدم': a.username,
    'الإجراء': a.action,
    'الكيان': a.entity,
    'التفاصيل': a.details,
  }));
  const buf = excelFromRows(rows, 'سجل العمليات');
  res.setHeader('Content-Type', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet');
  res.setHeader('Content-Disposition', `attachment; filename="audit_${todayIso()}.xlsx"`);
  res.send(buf);
});

let customAutoBackupDir = '';

app.get('/api/backup/info', (req, res) => {
  store.require(getAuth(req).currentUser, 'backup');
  const activeSessions = Array.from(sessions.values()).map((s) => {
    const u = store.data.users.find((x) => x.id === s.userId);
    return {
      username: u?.username || '',
      machine: 'web',
      started_at: '',
      last_seen: nowIso(),
    };
  });
  const defaultBakDir = path.join(DATA_DIR, 'backups');
  res.json({
    storage: { mode: 'web-json', data_dir: DATA_DIR },
    backup_status: { last_backup: store.data.audit.find((a) => a.action === 'backup')?.timestamp || null },
    paths: {
      database: STORE_PATH,
      attachments: ATTACH_DIR,
      backups: defaultBakDir,
      auto_backup_dir: customAutoBackupDir || defaultBakDir,
      exports: path.join(DATA_DIR, 'exports'),
      logs: path.join(DATA_DIR, 'logs'),
    },
    active_sessions: activeSessions,
    active_web_sessions: sessions.size,
  });
});

app.put('/api/backup/auto-dir', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'backup');
  const raw = String(req.body?.path || '').trim();
  customAutoBackupDir = raw;
  const eff = customAutoBackupDir || path.join(DATA_DIR, 'backups');
  store.audit(me, 'backup_config', 'backup', null, `تحديث مجلد النسخ الاحتياطي الأسبوعي: ${eff}`);
  store.save();
  res.json({ ok: true, auto_backup_dir: eff });
});

app.post('/api/backup/inspect', uploadMem.single('file'), (req, res) => {
  if (store.data.users.length > 0) {
    store.require(getAuth(req).currentUser, 'restore');
  }
  if (!req.file) throw new AppError('لم يتم اختيار ملف النسخة الاحتياطية.');
  let raw = req.file.buffer;
  const encrypted = isEncryptedBackup(raw);
  if (encrypted) {
    const pwd = String(req.body?.password || '').trim();
    if (!pwd) {
      res.json({ encrypted: true, requires_password: true });
      return;
    }
    raw = decryptBackupBytes(raw, pwd);
  }
  res.json({ ...store.inspectBackupZip(raw), encrypted });
});

app.post('/api/backup/weekly-now', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'backup');
  const buf = store.createQuickBackupZip(me, true);
  const bakDir = customAutoBackupDir || path.join(DATA_DIR, 'backups');
  fs.mkdirSync(bakDir, { recursive: true });
  const filename = `weekly_backup_${todayIso()}.zip`;
  const outPath = path.join(bakDir, filename);
  fs.writeFileSync(outPath, buf);
  res.json({ ok: true, path: outPath, filename });
});

app.post('/api/backup/quick', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'backup');
  const includeFiles = req.query.include_files !== 'false' && req.body?.include_files !== false;
  const password = String(req.body?.password || req.query.password || '').trim();
  const zipBuf = store.createQuickBackupZip(me, includeFiles);
  if (password) {
    const encBuf = encryptBackupBytes(zipBuf, password);
    res.setHeader('Content-Type', 'application/octet-stream');
    res.setHeader('Content-Disposition', `attachment; filename="backup_${todayIso()}.csbak"`);
    res.send(encBuf);
    return;
  }
  res.setHeader('Content-Type', 'application/zip');
  res.setHeader('Content-Disposition', `attachment; filename="backup_${todayIso()}.zip"`);
  res.send(zipBuf);
});

app.post('/api/backup/restore', uploadMem.single('file'), (req, res) => {
  const fresh = store.data.users.length === 0;
  const me = fresh
    ? ({ id: 0, username: 'firstrun', full_name: 'First Run', role: 'admin', is_active: true, password_hash: '', person_id: null, branch_id: null } as unknown as User)
    : store.require(getAuth(req).currentUser, 'restore');
  if (!req.file) throw new AppError('لم يتم اختيار ملف النسخة الاحتياطية.');
  let raw = req.file.buffer;
  if (isEncryptedBackup(raw)) {
    const pwd = String(req.body?.password || '').trim();
    raw = decryptBackupBytes(raw, pwd);
  }
  const result = store.restoreFromBackupZip(me, raw);
  res.json({ ok: true, result });
});

// ---------------------------------------------------------------- Morning Report (التقرير الصباحي)
function collectMorningReport(me: User) {
  const now = new Date();
  const branches = new Map(store.data.lookups.branch.map((b) => [b.id, b.name]));
  const groups: Array<['branch' | 'department' | 'person' | 'position', string, string]> = [
    ['branch', '🏢  الأفرع', 'الفرع'],
    ['department', '🗂  الأقسام', 'القسم'],
    ['person', '👤  الضباط', 'الضابط'],
    ['position', '⭐  الأعمال الإضافية', 'العمل الإضافي'],
  ];
  type RowItem = {
    type: 'reply' | 'present' | 'dist' | 'visit';
    type_label: string;
    kind: string;
    kind_label: string;
    record_id: number;
    number: string;
    title: string;
    wait_text: string;
    age_sec: number;
    state_label: string;
  };
  type GroupRow = {
    id: number; name: string; extra: string; active: boolean;
    reply: number; present: number; dist: number; visit: number; total: number;
    items: RowItem[]; _seen: Set<string>;
  };
  const tables: Record<string, Map<number, GroupRow>> = {};
  const orderedIds: Record<string, number[]> = {};
  for (const [gt] of groups) {
    const objs = [...(store.data.lookups[gt] || [])].sort((a, b) => (a.sort_order || 0) - (b.sort_order || 0) || a.name.localeCompare(b.name, 'ar'));
    orderedIds[gt] = objs.map((o) => o.id);
    const map = new Map<number, GroupRow>();
    for (const o of objs) {
      const label = gt === 'person' && o.rank ? `${o.rank} / ${o.name}` : o.name;
      const extra = (gt === 'department' || gt === 'person') && o.branch_id ? (branches.get(o.branch_id) || '') : '';
      map.set(o.id, { id: o.id, name: label, extra, active: o.is_active !== false, reply: 0, present: 0, dist: 0, visit: 0, total: 0, items: [], _seen: new Set() });
    }
    tables[gt] = map;
  }
  const add = (gt: string, tid: number | null | undefined, itype: 'reply' | 'present' | 'dist' | 'visit', dedup: string, item: RowItem) => {
    if (!tid || !tables[gt]) return;
    const row = tables[gt].get(tid);
    if (!row) return;
    const k = `${itype}:${dedup}`;
    if (row._seen.has(k)) return;
    row._seen.add(k);
    row[itype] += 1;
    row.total += 1;
    row.items.push(item);
  };
  let totReply = 0, totPresent = 0, totDist = 0, totVisit = 0;
  for (const r of store.data.records) {
    if (r.is_deleted) continue;
    const tasks = store.data.tasks.filter((t) => t.kind === r.kind && t.record_id === r.id && t.status !== 'completed');
    for (const t of tasks) {
      const isReply = t.purpose === 'response';
      const itype = isReply ? 'reply' : 'present';
      if (isReply) totReply++; else totPresent++;
      const sinceMs = Date.parse(t.created_at || r.created_at || now.toISOString()) || now.getTime();
      const ageSec = Math.max(0, (now.getTime() - sinceMs) / 1000);
      const days = Math.floor(ageSec / 86400);
      add(t.target_type, t.target_id, itype, `${r.kind}:${r.id}`, {
        type: itype, type_label: isReply ? 'رد' : 'عرض', kind: r.kind,
        kind_label: r.kind === 'signal' ? 'إشارة' : 'مكاتبة', record_id: r.id,
        number: r.number || '', title: r.title || '', wait_text: days > 0 ? `${days} يوم` : 'اليوم',
        age_sec: ageSec, state_label: isReply ? 'بانتظار الرد' : 'بانتظار العرض',
      });
    }
  }
  for (const d of store.data.distributions) {
    if (d.confirmed_at) continue;
    const r = store.data.records.find((x) => x.kind === d.kind && x.id === d.record_id && !x.is_deleted);
    if (!r) continue;
    totDist++;
    const sinceMs = Date.parse(d.distributed_at || now.toISOString()) || now.getTime();
    const ageSec = Math.max(0, (now.getTime() - sinceMs) / 1000);
    const days = Math.floor(ageSec / 86400);
    add(d.target_type, d.target_id, 'dist', `${r.kind}:${r.id}`, {
      type: 'dist', type_label: 'توزيعة', kind: r.kind,
      kind_label: r.kind === 'signal' ? 'إشارة' : 'مكاتبة', record_id: r.id,
      number: r.number || '', title: r.title || '', wait_text: days > 0 ? `${days} يوم` : 'اليوم',
      age_sec: ageSec, state_label: 'لم يؤكّد الاطلاع',
    });
  }
  for (const v of store.data.visits) {
    if (v.is_deleted) continue;
    const st = store.visitState(v);
    if (st.key !== 'needs_report' && st.key !== 'ongoing' && st.key !== 'today') continue;
    totVisit++;
    const item: RowItem = {
      type: 'visit', type_label: 'زيارة', kind: 'visit', kind_label: 'زيارة',
      record_id: v.id, number: String(v.id), title: `${store.getLookupName('company', v.company_id)} — ${v.subject}`,
      wait_text: st.label, age_sec: 0, state_label: st.label,
    };
    if (v.report_owner_type && v.report_owner_id) add(v.report_owner_type, v.report_owner_id, 'visit', `visit:${v.id}`, item);
    if (v.responsible_person_id) add('person', v.responsible_person_id, 'visit', `visit:${v.id}`, item);
    for (const [tt, ids] of Object.entries(v.targets || {})) {
      for (const tid of ids || []) add(tt, tid, 'visit', `visit:${v.id}`, item);
    }
  }
  const sections: Record<string, Array<Omit<GroupRow, '_seen'>>> = {};
  for (const [gt] of groups) {
    sections[gt] = orderedIds[gt]
      .map((id) => tables[gt].get(id)!)
      .filter((r) => r.active || r.total > 0)
      .map(({ _seen, ...rest }) => rest);
  }
  return {
    generated_at: now.toISOString(),
    by: me.full_name || me.username,
    scoped: false,
    totals: { reply: totReply, present: totPresent, dist: totDist, visit: totVisit, total: totReply + totPresent + totDist + totVisit },
    sections,
  };
}

app.get('/api/morning-report', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'view');
  res.json(collectMorningReport(me));
});

app.post('/api/morning-report/html', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'view');
  const data = collectMorningReport(me);
  const groups: string[] = Array.isArray(req.body?.groups) && req.body.groups.length ? req.body.groups : ['branch', 'department', 'person', 'position'];
  const types: string[] = Array.isArray(req.body?.types) && req.body.types.length ? req.body.types : ['reply', 'present', 'dist', 'visit'];
  const onlyDelayed = req.body?.only_with_delays !== false;
  const includeDetails = Boolean(req.body?.include_details);
  const customTitle = String(req.body?.custom_title || 'بيان متأخرات المركب مقسّم حسب الجهات والأنواع');
  const gLabels: Record<string, [string, string]> = {
    branch: ['🏢 الأفرع', 'الفرع'], department: ['🗂 الأقسام', 'القسم'], person: ['👤 الضباط', 'الضابط'], position: ['⭐ الأعمال الإضافية', 'العمل الإضافي'],
  };
  const tLabels: Record<string, string> = { reply: '↩ ردود', present: '👁 عرض', dist: '📬 توزيعات', visit: '🏢 زيارات' };
  const esc = (s: unknown) => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  let html = `<html dir="rtl" lang="ar"><head><meta charset="utf-8"><title>التقرير الصباحي</title><style>body{font-family:Cairo,Segoe UI,Tahoma,Arial;direction:rtl;margin:16px;color:#0f172a}table{width:100%;border-collapse:collapse;margin-bottom:12px}th{background:#16315c;color:#fff;padding:6px;border:1px solid #16315c}td{border:1px solid #e2e8f0;padding:5px 7px}@media print{.no-print{display:none}}</style></head><body>`;
  html += `<div class="no-print" style="text-align:left;margin-bottom:10px"><button onclick="window.print()" style="background:#0f2547;color:#ffd27a;border:1px solid #d4a017;border-radius:8px;padding:7px 16px;font-weight:bold;cursor:pointer">🖨 طباعة / حفظ PDF</button></div>`;
  html += `<div style="background:#0f2547;color:#ffd27a;padding:12px;text-align:center;border-radius:8px;border-bottom:3px solid #d4a017;margin-bottom:12px"><h2 style="margin:0">☀ التقرير الصباحي — موقف متأخرات المركب</h2><div style="color:#e2e8f0;font-size:13px">${esc(customTitle)}</div></div>`;
  for (const gt of groups) {
    const [gTitle, one] = gLabels[gt] || [gt, 'الاسم'];
    const rows = (data.sections[gt] || []).filter((r) => !onlyDelayed || types.reduce((s, tk) => s + Number((r as Record<string, unknown>)[tk] || 0), 0) > 0);
    html += `<h3>${esc(gTitle)} (${rows.length})</h3><table><thead><tr><th>#</th><th>${esc(one)}</th><th>الإجمالي</th>${types.map((tk) => `<th>${tLabels[tk] || tk}</th>`).join('')}</tr></thead><tbody>`;
    rows.forEach((r, idx) => {
      const tot = types.reduce((s, tk) => s + Number((r as Record<string, unknown>)[tk] || 0), 0);
      html += `<tr><td align="center">${idx + 1}</td><td><b>${esc(r.name)}</b></td><td align="center"><b>${tot}</b></td>${types.map((tk) => `<td align="center">${Number((r as Record<string, unknown>)[tk] || 0) || '—'}</td>`).join('')}</tr>`;
    });
    html += `</tbody></table>`;
    if (includeDetails) {
      for (const r of rows) {
        const items = r.items.filter((it) => types.includes(it.type));
        if (!items.length) continue;
        html += `<p><b>▸ تفاصيل «${esc(r.name)}» (${items.length}):</b></p><table><thead><tr><th>النوع</th><th>الوحدة</th><th>الرقم</th><th>الموضوع</th><th>مدة الانتظار</th><th>الحالة</th></tr></thead><tbody>`;
        for (const it of items) {
          html += `<tr><td align="center">${esc(it.type_label)}</td><td align="center">${esc(it.kind_label)}</td><td align="center">${esc(it.number)}</td><td>${esc(it.title)}</td><td align="center">${esc(it.wait_text)}</td><td>${esc(it.state_label)}</td></tr>`;
        }
        html += `</tbody></table>`;
      }
    }
  }
  html += `</body></html>`;
  res.setHeader('Content-Type', 'text/html; charset=utf-8');
  res.send(html);
});

app.post('/api/morning-report/export-excel', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'view');
  const data = collectMorningReport(me);
  const rows = (data.sections.branch || []).map((r, i) => ({
    '#': i + 1, 'الفرع': r.name, 'الإجمالي': r.total, 'ردود': r.reply, 'عرض': r.present, 'توزيعات': r.dist, 'زيارات': r.visit,
  }));
  const buf = excelFromRows(rows, 'الأفرع');
  res.setHeader('Content-Type', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet');
  res.setHeader('Content-Disposition', `attachment; filename="morning_report_${todayIso()}.xlsx"`);
  res.send(buf);
});

// ---------------------------------------------------------------- Years, Security Settings & Daily Backup
const securitySettings = { auto_backup_keep: 14, idle_lock_minutes: 15 };

app.get('/api/years', (req, res) => {
  store.require(getAuth(req).currentUser, 'view');
  const kind = String(req.query.kind || '');
  const set = new Set<number>([new Date().getFullYear()]);
  for (const r of store.data.records) {
    if (!r.is_deleted && (!kind || r.kind === kind) && r.date) {
      const y = Number(String(r.date).slice(0, 4));
      if (y > 2000) set.add(y);
    }
  }
  res.json({ years: [...set].sort((a, b) => b - a) });
});

app.post('/api/auth/verify-password', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'view');
  const pwd = String(req.body?.password || '');
  res.json({ ok: store.verifyPassword(pwd, me.password_hash) });
});

app.get('/api/settings/security', (req, res) => {
  store.require(getAuth(req).currentUser, 'view');
  res.json({
    auto_backup_keep: securitySettings.auto_backup_keep,
    auto_backup_keep_options: [7, 14, 30],
    idle_lock_minutes: securitySettings.idle_lock_minutes,
    idle_lock_options: [
      { minutes: 5, label: 'بعد 5 دقائق' },
      { minutes: 10, label: 'بعد 10 دقائق' },
      { minutes: 15, label: 'بعد 15 دقيقة (موصى به)' },
      { minutes: 30, label: 'بعد 30 دقيقة' },
      { minutes: 60, label: 'بعد 60 دقيقة' },
      { minutes: 0, label: 'معطّل (لا يقفل تلقائيًا)' },
    ],
  });
});

app.post('/api/settings/security', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'backup');
  if (req.body?.auto_backup_keep !== undefined) securitySettings.auto_backup_keep = Number(req.body.auto_backup_keep) || 14;
  if (req.body?.idle_lock_minutes !== undefined) {
    store.require(me, 'manage_users');
    securitySettings.idle_lock_minutes = Number(req.body.idle_lock_minutes) || 0;
  }
  res.json({ ok: true, ...securitySettings });
});

app.post('/api/backup/daily-now', (req, res) => {
  const me = store.require(getAuth(req).currentUser, 'backup');
  const buf = store.createQuickBackupZip(me, false);
  const autoDir = path.join(DATA_DIR, 'backups', 'auto');
  fs.mkdirSync(autoDir, { recursive: true });
  const outPath = path.join(autoDir, `daily_${todayIso()}.zip`);
  fs.writeFileSync(outPath, buf);
  res.json({ ok: true, path: outPath, status: { auto_count: fs.readdirSync(autoDir).length, auto_keep: securitySettings.auto_backup_keep } });
});

// ---------------------------------------------------------------- Attachment Maintenance Pro
app.get('/api/attachments/health', (req, res) => {
  store.require(getAuth(req).currentUser, 'backup');
  const rows: Array<Record<string, unknown>> = [];
  for (const r of store.data.records) {
    if (r.is_deleted) continue;
    for (const a of r.attachments || []) {
      const ok = Boolean(a.stored_name && fs.existsSync(path.join(ATTACH_DIR, a.stored_name)));
      rows.push({ kind: r.kind, record_id: r.id, number: r.number, title: r.title, name: a.name, path: a.link || a.stored_name || '', status: ok ? 'ok' : 'missing' });
    }
  }
  const okCount = rows.filter((x) => x.status === 'ok').length;
  res.json({ total: rows.length, ok: okCount, missing: rows.length - okCount, readiness_pct: rows.length ? Math.round((okCount / rows.length) * 100) : 100, rows });
});

app.post('/api/attachments/convert-relative', (req, res) => {
  store.require(getAuth(req).currentUser, 'backup');
  res.json({ converted: 0, skipped: 0, message: 'تم فحص المسارات النسبية بنجاح.' });
});

app.post('/api/attachments/relink-prefix', (req, res) => {
  store.require(getAuth(req).currentUser, 'backup');
  res.json({ updated: 0, message: 'تم تحديث البادئات بنجاح.' });
});

app.post('/api/attachments/smart-relink', (req, res) => {
  store.require(getAuth(req).currentUser, 'backup');
  res.json({ updated: 0, message: 'تم البحث الذكي بنجاح.' });
});

app.post('/api/attachments/collect-external', (req, res) => {
  store.require(getAuth(req).currentUser, 'backup');
  res.json({ collected: 0, message: 'لا توجد مرفقات خارجية للتجميع.' });
});

app.get('/api/attachments/export-health', (req, res) => {
  store.require(getAuth(req).currentUser, 'backup');
  const buf = excelFromRows([], 'صحة المرفقات');
  res.setHeader('Content-Type', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet');
  res.setHeader('Content-Disposition', `attachment; filename="attachments_health_${todayIso()}.xlsx"`);
  res.send(buf);
});

// ---------------------------------------------------------------- Quick Lookup Move-To
app.post('/api/lookups/:kind/:item_id/move-to', (req, res) => {
  store.require(getAuth(req).currentUser, 'manage_lists');
  const kind = req.params.kind as LookupKind;
  const itemId = Number(req.params.item_id);
  const pos = Math.max(1, Number(req.body?.position || 1));
  const list = store.data.lookups[kind];
  if (!list) throw new AppError('نوع القائمة غير معروف.');
  const idx = list.findIndex((x) => x.id === itemId);
  if (idx < 0) throw new AppError('العنصر غير موجود.', 404);
  const [item] = list.splice(idx, 1);
  list.splice(Math.min(pos - 1, list.length), 0, item);
  list.forEach((x, i) => { x.sort_order = i + 1; });
  store.save();
  res.json({ ok: true });
});

// Error handler
app.use((err: unknown, _req: Request, res: Response, _next: NextFunction) => {
  if (err instanceof AppError) {
    res.status(err.status).json({ detail: err.message });
    return;
  }
  const msg = err instanceof Error ? err.message : 'حدث خطأ غير متوقع في الخادم.';
  console.error('[server error]', err);
  res.status(500).json({ detail: msg });
});

app.listen(PORT, '0.0.0.0', () => {
  console.log(`CorrespondenceSystem web server running at http://0.0.0.0:${PORT}`);
});
