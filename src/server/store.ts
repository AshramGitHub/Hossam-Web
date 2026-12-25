import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import AdmZip from 'adm-zip';
import {
  checkSafeAttachment,
  isUrl,
  normalizeArabic,
  nowIso,
  personLabel,
  safeFilename,
  todayIso,
} from './textutil.ts';

export class AppError extends Error {
  status: number;
  constructor(message: string, status = 400) {
    super(message);
    this.status = status;
  }
}

export class PermissionDenied extends AppError {
  constructor(message = 'ليس لديك صلاحية لتنفيذ هذا الإجراء.', status = 403) {
    super(message, status);
  }
}

export const ROLES: Record<string, string> = {
  admin: 'مدير النظام',
  editor: 'محرر',
  viewer: 'مشاهد',
};

export const STATUSES = ['قيد المتابعة', 'مغلق', 'مؤرشف'];

export const VIEW_MODE_LABELS: Record<string, string> = {
  mine: 'ما يخص حسابي فقط',
  all: 'عرض جميع البيانات',
};

export const PERMISSIONS: Record<string, string[]> = {
  view: ['admin', 'editor', 'viewer'],
  create: ['admin', 'editor'],
  edit: ['admin', 'editor'],
  add_list_item: ['admin', 'editor'],
  export: ['admin', 'editor'],
  delete: ['admin'],
  manage_lists: ['admin', 'editor'],
  manage_users: ['admin'],
  view_audit: ['admin'],
  backup: ['admin'],
  restore: ['admin'],
  mark_seen: ['admin'],
  complete_workflow: ['admin'],
  complete_response: ['admin', 'editor'],
  distribution_receive: ['admin', 'editor', 'viewer'],
  visits_manage: ['admin', 'editor', 'viewer'],
  voyages_manage: ['admin', 'editor', 'viewer'],
  self_service: ['admin', 'editor', 'viewer'],
};

export type RecordKind = 'correspondence' | 'signal';
export type LookupKind =
  | 'entity'
  | 'branch'
  | 'department'
  | 'person'
  | 'position'
  | 'company'
  | 'visit_type'
  | 'voyage_category'
  | 'voyage_crew';

export const LOOKUP_KINDS: LookupKind[] = [
  'entity',
  'branch',
  'department',
  'person',
  'position',
  'company',
  'visit_type',
  'voyage_category',
  'voyage_crew',
];

export interface User {
  id: number;
  username: string;
  full_name: string;
  password_hash: string;
  role: string;
  is_active: boolean;
  person_id: number | null;
  branch_id: number | null;
  view_mode: 'mine' | 'all';
}

export interface LookupItem {
  id: number;
  kind: LookupKind;
  name: string;
  is_active: boolean;
  sort_order: number;
  rank?: string;
  crew_category?: string;
  branch_id?: number | null;
  department_id?: number | null;
  pool?: string;
}

export interface Attachment {
  id: number;
  kind: RecordKind;
  record_id: number;
  file_name: string;
  description: string;
  storage_path: string;
  att_kind: 'file' | 'link';
}

export interface Presentation {
  id: number;
  kind: RecordKind;
  record_id: number;
  purpose: 'present' | 'response';
  target_type: string;
  target_id: number;
  target_name: string;
  deadline: string | null;
  immediate: boolean;
  completed_at: string | null;
  completed_by: string | null;
  reply_id: number | null;
  no_outgoing_note: string;
  created_at: string;
}

export interface DistributionItem {
  id: number;
  kind: RecordKind;
  record_id: number;
  target_type: string;
  target_id: number;
  target_name: string;
  distributed_at: string;
  opened_at: string | null;
  confirmed_at: string | null;
  confirmed_by: string | null;
}

export interface RecordItem {
  id: number;
  kind: RecordKind;
  type: 'وارد' | 'صادر';
  number: string;
  code?: string;
  title: string;
  date: string | null;
  received_at: string | null;
  received_time: string | null;
  party: string;
  department: string;
  status: string;
  notes: string;
  is_copy: boolean;
  seen_by_co: boolean;
  seen_at: string | null;
  origin_entity_id: number | null;
  recipient_entity_id: number | null;
  directed_entity_ids?: number[];
  recipient_entity_ids?: number[];
  receiving_entity_id: number | null;
  intended_entity_id: number | null;
  department_id: number | null;
  response_required: boolean;
  response_immediate: boolean;
  response_deadline: string | null;
  response_status: string;
  presentation_required: boolean;
  presentation_immediate: boolean;
  presentation_deadline: string | null;
  created_by: string;
  created_at: string;
  updated_at: string;
  is_deleted: boolean;
  targets: Record<string, number[]>;
}

export interface VisitItem {
  id: number;
  company_id: number;
  visit_type_id: number | null;
  subject: string;
  start_date: string;
  end_date: string;
  responsible_person_id: number | null;
  report_owner_type: string | null;
  report_owner_id: number | null;
  is_general: boolean;
  targets: Record<string, number[]>;
  has_success_report: boolean;
  notes: string;
  created_by: string;
  created_at: string;
  is_deleted: boolean;
}

export interface VoyageItem {
  id: number;
  name: string;
  topic: string;
  item_number: string;
  category_id: number;
  start_at: string;
  end_at: string;
  sea_hours: number | null;
  nautical_miles: number | null;
  crew_list_link: string;
  success_report_id: number | null;
  member_ids: number[];
  notes: string;
  created_by: string;
  created_at: string;
  is_deleted: boolean;
}

export interface AuditEntry {
  id: number;
  timestamp: string;
  username: string;
  action: string;
  entity: string;
  entity_id: number | null;
  details: string;
  read_by: number[];
  prev_hash?: string;
  sig?: string;
}

export interface FavoriteMark {
  user_id: number;
  kind: RecordKind;
  record_id: number;
}

export interface StoreData {
  seq: number;
  commander_user_id: number | null;
  users: User[];
  lookups: LookupItem[];
  records: RecordItem[];
  attachments: Attachment[];
  presentations: Presentation[];
  distributions: DistributionItem[];
  visits: VisitItem[];
  voyages: VoyageItem[];
  audit: AuditEntry[];
  favorites: FavoriteMark[];
  related_links: Array<{ kind: RecordKind; a: number; b: number }>;
  fixed_targets: Record<string, number[]>;
  visit_links: Array<{ id: number; visit_id: number; kind: RecordKind; record_id: number; role: string }>;
  voyage_links: Array<{ id: number; voyage_id: number; kind: RecordKind; record_id: number }>;
  position_holders: Record<string, number[]>;
}

export const DATA_DIR = path.resolve(process.cwd(), '.data');
export const STORE_PATH = path.join(DATA_DIR, 'store.json');
export const ATTACH_DIR = path.join(DATA_DIR, 'attachments');

const PBKDF2_ITERS = 100_000;
const BACKUP_MAGIC = Buffer.from([0x43, 0x53, 0x42, 0x41, 0x4b, 0x31, 0x00, 0x01]); // "CSBAK1\x00\x01"
const BACKUP_KDF_ITERS = 300_000;
const MIN_BACKUP_PASS_LEN = 8;

export function isEncryptedBackup(buf: Buffer): boolean {
  return Buffer.isBuffer(buf) && buf.length >= BACKUP_MAGIC.length && buf.subarray(0, BACKUP_MAGIC.length).equals(BACKUP_MAGIC);
}

export function encryptBackupBytes(plainZip: Buffer, password: string): Buffer {
  const pwd = (password || '').trim();
  if (pwd.length < MIN_BACKUP_PASS_LEN) {
    throw new AppError(`كلمة مرور تشفير النسخة الاحتياطية يجب ألا تقل عن ${MIN_BACKUP_PASS_LEN} أحرف.`);
  }
  const salt = crypto.randomBytes(16);
  const nonce = crypto.randomBytes(12);
  const key = crypto.pbkdf2Sync(pwd, salt, BACKUP_KDF_ITERS, 32, 'sha256');
  const cipher = crypto.createCipheriv('aes-256-gcm', key, nonce);
  cipher.setAAD(BACKUP_MAGIC);
  const enc = Buffer.concat([cipher.update(plainZip), cipher.final()]);
  const tag = cipher.getAuthTag();
  return Buffer.concat([BACKUP_MAGIC, salt, nonce, enc, tag]);
}

export function decryptBackupBytes(blob: Buffer, password: string): Buffer {
  if (!isEncryptedBackup(blob)) return blob;
  if (blob.length < BACKUP_MAGIC.length + 16 + 12 + 16) {
    throw new AppError('ملف النسخة الاحتياطية المشفّرة تالف أو غير مكتمل.');
  }
  const pwd = (password || '').trim();
  if (!pwd) {
    throw new AppError('هذه النسخة الاحتياطية مشفّرة. أدخل كلمة مرور فك التشفير أولاً.');
  }
  const off = BACKUP_MAGIC.length;
  const salt = blob.subarray(off, off + 16);
  const nonce = blob.subarray(off + 16, off + 28);
  const ctAndTag = blob.subarray(off + 28);
  const ct = ctAndTag.subarray(0, ctAndTag.length - 16);
  const tag = ctAndTag.subarray(ctAndTag.length - 16);
  const key = crypto.pbkdf2Sync(pwd, salt, BACKUP_KDF_ITERS, 32, 'sha256');
  try {
    const decipher = crypto.createDecipheriv('aes-256-gcm', key, nonce);
    decipher.setAAD(BACKUP_MAGIC);
    decipher.setAuthTag(tag);
    return Buffer.concat([decipher.update(ct), decipher.final()]);
  } catch {
    throw new AppError('كلمة مرور النسخة الاحتياطية غير صحيحة أو الملف تعرّض للتعديل.');
  }
}

export function hashPassword(password: string): string {
  const salt = crypto.randomBytes(16);
  const digest = crypto.pbkdf2Sync(password, salt, PBKDF2_ITERS, 32, 'sha256');
  return `pbkdf2_sha256$${PBKDF2_ITERS}$${salt.toString('hex')}$${digest.toString('hex')}`;
}

export function verifyPassword(password: string, stored: string): boolean {
  try {
    const [scheme, itersStr, saltHex, hashHex] = stored.split('$');
    if (scheme !== 'pbkdf2_sha256') return false;
    const iters = Number(itersStr);
    const salt = Buffer.from(saltHex, 'hex');
    const expected = Buffer.from(hashHex, 'hex');
    const actual = crypto.pbkdf2Sync(password, salt, iters, expected.length, 'sha256');
    return crypto.timingSafeEqual(actual, expected);
  } catch {
    return false;
  }
}

export function validatePassword(password: string): void {
  if (!password || password.length < 8) {
    throw new AppError('كلمة المرور يجب ألا تقل عن 8 أحرف.');
  }
  if (password !== password.trim()) {
    throw new AppError('كلمة المرور يجب ألا تبدأ أو تنتهي بمسافة.');
  }
  if (!/\p{L}/u.test(password) || !/\d/.test(password)) {
    throw new AppError('كلمة المرور يجب أن تحتوي على حروف وأرقام معاً.');
  }
}

function createEmptyStore(): StoreData {
  return {
    seq: 1,
    commander_user_id: null,
    users: [],
    lookups: [
      { id: 1, kind: 'visit_type', name: 'إتمام بنود معلقة', is_active: true, sort_order: 1 },
      { id: 2, kind: 'visit_type', name: 'زيارة عامة', is_active: true, sort_order: 2 },
    ],
    records: [],
    attachments: [],
    presentations: [],
    distributions: [],
    visits: [],
    voyages: [],
    audit: [],
    favorites: [],
    related_links: [],
    fixed_targets: { branch: [], person: [], position: [] },
    visit_links: [],
    voyage_links: [],
    position_holders: {},
  };
}

class DataStore {
  data: StoreData;

  constructor() {
    fs.mkdirSync(DATA_DIR, { recursive: true });
    fs.mkdirSync(ATTACH_DIR, { recursive: true });
    this.data = this.load();
  }

  private load(): StoreData {
    if (fs.existsSync(STORE_PATH)) {
      try {
        const parsed = JSON.parse(fs.readFileSync(STORE_PATH, 'utf-8')) as Partial<StoreData>;
        const base = createEmptyStore();
        return {
          ...base,
          ...parsed,
          related_links: parsed.related_links || [],
          fixed_targets: parsed.fixed_targets || { branch: [], person: [], position: [] },
          visit_links: parsed.visit_links || [],
          voyage_links: parsed.voyage_links || [],
          position_holders: parsed.position_holders || {},
          seq: Math.max(parsed.seq || 10, 10),
        };
      } catch {
        // fall through to clean store
      }
    }
    const fresh = createEmptyStore();
    fresh.seq = 10;
    this.saveData(fresh);
    return fresh;
  }

  private saveData(d: StoreData): void {
    fs.mkdirSync(DATA_DIR, { recursive: true });
    const tmp = `${STORE_PATH}.tmp`;
    fs.writeFileSync(tmp, JSON.stringify(d, null, 2), 'utf-8');
    fs.renameSync(tmp, STORE_PATH);
  }

  save(): void {
    this.saveData(this.data);
  }

  nextId(): number {
    this.data.seq += 1;
    return this.data.seq;
  }

  can(user: User | null, perm: string): boolean {
    if (!user || !user.is_active) return false;
    return (PERMISSIONS[perm] || []).includes(user.role);
  }

  require(user: User | null, perm: string): User {
    if (!user) throw new PermissionDenied('يجب تسجيل الدخول أولًا.', 401);
    if (!this.can(user, perm)) throw new PermissionDenied();
    return user;
  }

  private auditHmacKey(): Buffer {
    const keyPath = path.join(DATA_DIR, 'audit_hmac.key');
    fs.mkdirSync(DATA_DIR, { recursive: true });
    if (fs.existsSync(keyPath)) {
      const existing = fs.readFileSync(keyPath);
      if (existing.length >= 32) return existing.subarray(0, 32);
    }
    const fresh = crypto.randomBytes(32);
    fs.writeFileSync(keyPath, fresh, { mode: 0o600 });
    return fresh;
  }

  private signAuditRow(entry: AuditEntry, prevHash: string): string {
    const payload = `${entry.id}|${entry.timestamp}|${entry.username}|${entry.action}|${entry.entity}|${entry.entity_id ?? ''}|${entry.details}|${prevHash}`;
    return crypto.createHmac('sha256', this.auditHmacKey()).update(payload, 'utf8').digest('hex');
  }

  audit(user: User | null, action: string, entity: string, entityId: number | null, details: string): void {
    const latestSigned = this.data.audit.find((a) => Boolean(a.sig));
    const prevHash = latestSigned?.sig || 'GENESIS';
    const entry: AuditEntry = {
      id: this.nextId(),
      timestamp: nowIso(),
      username: user?.username || 'النظام',
      action,
      entity,
      entity_id: entityId,
      details,
      read_by: user ? [user.id] : [],
      prev_hash: prevHash,
    };
    entry.sig = this.signAuditRow(entry, prevHash);
    this.data.audit.unshift(entry);
    if (this.data.audit.length > 2000) {
      this.data.audit.length = 2000;
    }
  }

  verifyAuditChain(): {
    ok: boolean;
    total_audit_rows: number;
    chained_rows: number;
    verified_rows: number;
    issues_count: number;
    issues: Array<{ audit_id: number; reason: string }>;
  } {
    const total = this.data.audit.length;
    // Audit array is stored newest-first; verify oldest-to-newest
    const chronological = [...this.data.audit].reverse();
    const signed = chronological.filter((a) => Boolean(a.sig));
    const issues: Array<{ audit_id: number; reason: string }> = [];
    let verified = 0;
    let expectedPrev = 'GENESIS';
    for (const row of signed) {
      const prev = row.prev_hash || 'GENESIS';
      if (verified > 0 && prev !== expectedPrev) {
        issues.push({ audit_id: row.id, reason: 'انقطاع سلسلة التوقيع (prev_hash غير مطابق)' });
      }
      const expectedSig = this.signAuditRow(row, prev);
      if (row.sig !== expectedSig) {
        issues.push({ audit_id: row.id, reason: 'توقيع HMAC غير مطابق (تعديل محتمل)' });
      } else {
        verified++;
      }
      expectedPrev = row.sig || expectedPrev;
    }
    return {
      ok: issues.length === 0,
      total_audit_rows: total,
      chained_rows: signed.length,
      verified_rows: verified,
      issues_count: issues.length,
      issues,
    };
  }

  getLookupName(kind: LookupKind, id: number | null | undefined): string {
    if (!id) return '';
    const item = this.data.lookups.find((l) => l.kind === kind && l.id === id);
    if (!item) return '';
    if (kind === 'person') return personLabel(item.rank, item.name);
    return item.name;
  }

  lookupRow(item: LookupItem): Record<string, unknown> {
    const out: Record<string, unknown> = {
      id: item.id,
      name: item.name,
      is_active: item.is_active,
      sort_order: item.sort_order,
    };
    if (item.kind === 'person') {
      out.rank = item.rank || '';
      out.crew_category = item.crew_category || 'other';
      out.branch_id = item.branch_id ?? null;
      out.department_id = item.department_id ?? null;
      out.label = personLabel(item.rank, item.name);
    } else if (item.kind === 'department') {
      out.branch_id = item.branch_id ?? null;
    } else if (item.kind === 'entity') {
      out.pool = item.pool || '';
    }
    return out;
  }

  accountInfo(user: User): Record<string, unknown> {
    const person = user.person_id
      ? this.data.lookups.find((l) => l.kind === 'person' && l.id === user.person_id) || null
      : null;
    const branch = user.branch_id
      ? this.data.lookups.find((l) => l.kind === 'branch' && l.id === user.branch_id) || null
      : null;
    const warnings: string[] = [];
    if (!person && !branch) {
      warnings.push(
        'حسابك غير مرتبط بشخص ولا بفرع، فلن يظهر لك شيء في وضع «ما يخص حسابي فقط». راجع المسؤول لربط حسابك أو اختر «جميع البيانات».'
      );
    }
    if (person && !person.is_active) {
      warnings.push('الشخص المرتبط بحسابك معطّل، فلا تدخل أعماله الإضافية في نطاقك. راجع المسؤول.');
    }
    if (branch && !branch.is_active) {
      warnings.push('الفرع المرتبط بحسابك معطّل. راجع المسؤول.');
    }
    return {
      username: user.username,
      full_name: user.full_name,
      role: user.role,
      person: person ? personLabel(person.rank, person.name) : '',
      branch: branch ? branch.name : '',
      positions: [],
      warnings,
    };
  }

  accountRow(u: User): Record<string, unknown> {
    const info = this.accountInfo(u);
    return {
      id: u.id,
      username: u.username,
      full_name: u.full_name,
      role: u.role,
      role_label: ROLES[u.role] || u.role,
      person: info.person,
      branch: info.branch,
      positions: info.positions,
      label: u.full_name || u.username,
    };
  }

  effectiveTargetUser(me: User, viewAsId: number | null, honorViewAs: boolean): User | null {
    if (honorViewAs && viewAsId && this.can(me, 'manage_users')) {
      const t = this.data.users.find((u) => u.id === viewAsId && u.is_active);
      if (t) return t;
    }
    if (me.view_mode === 'all') return null;
    return me;
  }

  userMatchesTarget(user: User, targetType: string, targetId: number): boolean {
    if (targetType === 'person' && user.person_id === targetId) return true;
    if (targetType === 'branch' && user.branch_id === targetId) return true;
    if (targetType === 'department' && user.branch_id) {
      const dept = this.data.lookups.find((l) => l.kind === 'department' && l.id === targetId);
      if (dept && dept.branch_id === user.branch_id) return true;
    }
    return false;
  }

  recordMatchesScope(rec: RecordItem, scopeUser: User | null): boolean {
    if (!scopeUser) return true;
    if (rec.created_by === scopeUser.username) return true;
    for (const [ttype, ids] of Object.entries(rec.targets || {})) {
      for (const tid of ids || []) {
        if (this.userMatchesTarget(scopeUser, ttype, tid)) return true;
      }
    }
    const pres = this.data.presentations.filter((p) => p.kind === rec.kind && p.record_id === rec.id);
    if (pres.some((p) => this.userMatchesTarget(scopeUser, p.target_type, p.target_id))) return true;
    return false;
  }

  visitState(v: VisitItem): { key: string; label: string; days: number | null } {
    const today = todayIso();
    if (v.has_success_report) return { key: 'completed', label: 'مكتملة', days: null };
    const dToday = new Date(`${today}T00:00:00Z`).getTime();
    const dStart = new Date(`${v.start_date}T00:00:00Z`).getTime();
    const dEnd = new Date(`${v.end_date}T00:00:00Z`).getTime();
    const dayMs = 86_400_000;
    if (today < v.start_date) {
      return { key: 'upcoming', label: 'قادمة', days: Math.round((dStart - dToday) / dayMs) };
    }
    if (today === v.start_date) {
      return { key: 'today', label: 'موعدها اليوم', days: 0 };
    }
    if (today <= v.end_date) {
      return { key: 'ongoing', label: 'جارية', days: Math.round((dEnd - dToday) / dayMs) };
    }
    return { key: 'needs_report', label: 'انتهت — تحتاج تقريرًا', days: Math.round((dToday - dEnd) / dayMs) };
  }

  visitMatchesScope(v: VisitItem, scopeUser: User | null): boolean {
    if (!scopeUser) return true;
    if (v.is_general || v.created_by === scopeUser.username) return true;
    if (scopeUser.person_id && v.responsible_person_id === scopeUser.person_id) return true;
    if (v.report_owner_type && v.report_owner_id && this.userMatchesTarget(scopeUser, v.report_owner_type, v.report_owner_id)) {
      return true;
    }
    for (const [ttype, ids] of Object.entries(v.targets || {})) {
      for (const tid of ids || []) {
        if (this.userMatchesTarget(scopeUser, ttype, tid)) return true;
      }
    }
    return false;
  }

  voyageRequirements(v: VoyageItem): Record<string, boolean> {
    return {
      success_report: Boolean(v.success_report_id),
      crew_list: Boolean(v.crew_list_link && v.crew_list_link.trim()),
      sea_hours: v.sea_hours !== null && v.sea_hours !== undefined,
      nautical_miles: v.nautical_miles !== null && v.nautical_miles !== undefined,
    };
  }

  voyageState(v: VoyageItem): { key: string; label: string } {
    const now = nowIso().slice(0, 16);
    const start = (v.start_at || '').replace('T', ' ').slice(0, 16);
    const end = (v.end_at || '').replace('T', ' ').slice(0, 16);
    if (now < start) return { key: 'upcoming', label: 'قادمة' };
    if (now <= end) return { key: 'ongoing', label: 'جارية' };
    const reqs = this.voyageRequirements(v);
    const allDone = Object.values(reqs).every(Boolean);
    return allDone
      ? { key: 'completed', label: 'مكتملة' }
      : { key: 'needs_completion', label: 'تحتاج استكمال' };
  }

  voyageMatchesScope(v: VoyageItem, scopeUser: User | null): boolean {
    if (!scopeUser) return true;
    if (v.created_by === scopeUser.username) return true;
    if (scopeUser.person_id && (v.member_ids || []).includes(scopeUser.person_id)) return true;
    return false;
  }

  recordDict(rec: RecordItem, currentUser: User | null): Record<string, unknown> {
    const atts = this.data.attachments
      .filter((a) => a.kind === rec.kind && a.record_id === rec.id)
      .map((a) => ({
        id: a.id,
        file_name: a.file_name,
        description: a.description,
        kind: a.att_kind,
        store: a.att_kind === 'file' ? 'local' : 'link',
        display_path: a.att_kind === 'link' ? a.storage_path : a.file_name,
        is_url: isUrl(a.storage_path),
      }));

    const favs = currentUser
      ? this.data.favorites
          .filter((f) => f.user_id === currentUser.id && f.kind === rec.kind && f.record_id === rec.id)
          .map((f) => ({ user_id: f.user_id }))
      : [];

    const pres = this.data.presentations.filter((p) => p.kind === rec.kind && p.record_id === rec.id);
    const respNames = pres.map((p) => p.target_name).filter(Boolean);

    return {
      id: rec.id,
      type: rec.type,
      number: rec.number,
      code: rec.code || '',
      title: rec.title,
      date: rec.date,
      correspondence_date: rec.date,
      received_at: rec.received_at,
      received_time: rec.received_time,
      party: rec.party,
      department: rec.department,
      status: rec.status,
      notes: rec.notes,
      is_copy: rec.is_copy,
      seen_by_co: rec.seen_by_co,
      seen_by_co_at: rec.seen_at,
      origin_entity_id: rec.origin_entity_id,
      recipient_entity_id: rec.recipient_entity_id,
      receiving_entity_id: rec.receiving_entity_id,
      intended_entity_id: rec.intended_entity_id,
      department_id: rec.department_id,
      response_required: rec.response_required,
      response_immediate: rec.response_immediate,
      response_deadline: rec.response_deadline,
      response_status: rec.response_status,
      presentation_required: rec.presentation_required,
      presentation_immediate: rec.presentation_immediate,
      presentation_deadline: rec.presentation_deadline,
      created_by: rec.created_by,
      updated_at: rec.updated_at,
      attachments: atts,
      wf: {
        response: rec.response_required
          ? { deadline: rec.response_deadline, immediate: rec.response_immediate, status: rec.response_status }
          : null,
        tasks: pres,
        resp_tasks: pres.filter((p) => p.purpose === 'response'),
        responsible: respNames.join('، '),
        responsible_with_replies: respNames.join('، '),
        targets: rec.targets || {},
        intended: this.getLookupName('entity', rec.intended_entity_id),
        directed: '',
        recipients: '',
        links: '',
        link_items: [],
      },
      favorites: favs,
      target_ids: rec.targets || {},
      entity_ids: {
        origin_entity_id: rec.origin_entity_id,
        recipient_entity_id: rec.recipient_entity_id,
      },
    };
  }

  isRecordOverdue(rec: RecordItem): boolean {
    if (rec.status === 'مغلق' || rec.status === 'مؤرشف') return false;
    const now = nowIso();
    if (rec.response_required && rec.response_status !== 'done') {
      if (rec.response_immediate) return true;
      if (rec.response_deadline && rec.response_deadline < now) return true;
    }
    if (rec.presentation_required) {
      const openPres = this.data.presentations.filter(
        (p) => p.kind === rec.kind && p.record_id === rec.id && !p.completed_at
      );
      if (openPres.some((p) => p.immediate || (p.deadline && p.deadline < now))) return true;
      if (rec.presentation_immediate && openPres.length > 0) return true;
      if (rec.presentation_deadline && rec.presentation_deadline < now && openPres.length > 0) return true;
    }
    return false;
  }

  listRecords(
    user: User,
    kind: RecordKind,
    filters: {
      text?: string;
      ctype?: string;
      status?: string;
      seen?: string;
      overdue?: boolean;
      favorites_only?: boolean;
      origin_entity_id?: number;
      recipient_entity_id?: number;
      intended_entity_id?: number;
      directed_entity_id?: number;
      branch_id?: number;
      department_id?: number;
      person_id?: number;
      position_id?: number;
      is_copy?: boolean | null;
      response_required?: boolean | null;
      response_status?: string;
      presentation_state?: string;
      date_from?: string;
      date_to?: string;
      sort?: string;
      limit?: number;
      offset?: number;
    }
  ): { total: number; approx: boolean; rows: Record<string, unknown>[] } {
    this.require(user, 'view');
    const scopeUser = this.effectiveTargetUser(user, null, false);
    const favIds = new Set(
      this.data.favorites.filter((f) => f.user_id === user.id && f.kind === kind).map((f) => f.record_id)
    );
    const words = normalizeArabic(filters.text || '')
      .split(/\s+/)
      .filter(Boolean);

    let rows = this.data.records.filter((r) => !r.is_deleted && r.kind === kind);
    rows = rows.filter((r) => this.recordMatchesScope(r, scopeUser));

    if (filters.ctype) rows = rows.filter((r) => r.type === filters.ctype);
    if (filters.status) rows = rows.filter((r) => r.status === filters.status);
    if (filters.seen === 'seen') rows = rows.filter((r) => r.seen_by_co);
    if (filters.seen === 'unseen') rows = rows.filter((r) => !r.seen_by_co);
    if (filters.overdue) rows = rows.filter((r) => this.isRecordOverdue(r));
    if (filters.favorites_only) rows = rows.filter((r) => favIds.has(r.id));
    if (filters.origin_entity_id) rows = rows.filter((r) => r.origin_entity_id === filters.origin_entity_id);
    if (filters.recipient_entity_id) {
      rows = rows.filter(
        (r) =>
          r.recipient_entity_id === filters.recipient_entity_id ||
          (r.recipient_entity_ids || []).includes(filters.recipient_entity_id!)
      );
    }
    const effDirected = filters.intended_entity_id || filters.directed_entity_id;
    if (effDirected) {
      rows = rows.filter(
        (r) => r.intended_entity_id === effDirected || (r.directed_entity_ids || []).includes(effDirected)
      );
    }
    if (filters.branch_id) {
      rows = rows.filter(
        (r) =>
          (r.targets?.branch || []).includes(filters.branch_id!) ||
          this.data.presentations.some(
            (p) => p.kind === kind && p.record_id === r.id && p.target_type === 'branch' && p.target_id === filters.branch_id
          )
      );
    }
    if (filters.department_id) {
      rows = rows.filter(
        (r) =>
          r.department_id === filters.department_id ||
          (r.targets?.department || []).includes(filters.department_id!) ||
          this.data.presentations.some(
            (p) =>
              p.kind === kind &&
              p.record_id === r.id &&
              p.target_type === 'department' &&
              p.target_id === filters.department_id
          )
      );
    }
    if (filters.person_id) {
      rows = rows.filter(
        (r) =>
          (r.targets?.person || []).includes(filters.person_id!) ||
          this.data.presentations.some(
            (p) => p.kind === kind && p.record_id === r.id && p.target_type === 'person' && p.target_id === filters.person_id
          )
      );
    }
    if (filters.position_id) {
      rows = rows.filter(
        (r) =>
          (r.targets?.position || []).includes(filters.position_id!) ||
          this.data.presentations.some(
            (p) => p.kind === kind && p.record_id === r.id && p.target_type === 'position' && p.target_id === filters.position_id
          )
      );
    }
    if (filters.is_copy !== null && filters.is_copy !== undefined) {
      rows = rows.filter((r) => Boolean(r.is_copy) === filters.is_copy);
    }
    if (filters.response_required !== null && filters.response_required !== undefined) {
      rows = rows.filter((r) => Boolean(r.response_required) === filters.response_required);
    }
    if (filters.response_status) {
      rows = rows.filter((r) => {
        if (!r.response_required) return false;
        const tasks = this.data.presentations.filter(
          (p) => p.kind === kind && p.record_id === r.id && p.purpose === 'response'
        );
        const allDone = tasks.length > 0 && tasks.every((t) => Boolean(t.completed_at));
        if (filters.response_status === 'completed' || filters.response_status === 'issued') return allDone;
        if (filters.response_status === 'pending') return !allDone;
        if (filters.response_status === 'overdue') return !allDone && this.isRecordOverdue(r);
        return true;
      });
    }
    if (filters.presentation_state) {
      rows = rows.filter((r) => {
        const tasks = this.data.presentations.filter(
          (p) => p.kind === kind && p.record_id === r.id && p.purpose !== 'response'
        );
        if (filters.presentation_state === 'none') return !r.presentation_required && tasks.length === 0;
        if (filters.presentation_state === 'pending') return (r.presentation_required || tasks.length > 0) && tasks.some((t) => !t.completed_at);
        if (filters.presentation_state === 'completed') return tasks.length > 0 && tasks.every((t) => Boolean(t.completed_at));
        if (filters.presentation_state === 'overdue') return this.isRecordOverdue(r);
        return true;
      });
    }
    if (filters.date_from) rows = rows.filter((r) => (r.date || '') >= filters.date_from!);
    if (filters.date_to) rows = rows.filter((r) => (r.date || '') <= filters.date_to!);
    if (words.length > 0) {
      rows = rows.filter((r) => {
        const blob = normalizeArabic(`${r.number} ${r.code || ''} ${r.title} ${r.party} ${r.department} ${r.notes}`);
        return words.every((w) => blob.includes(w));
      });
    }

    rows.sort((a, b) => {
      if (filters.sort === 'date_asc') return (a.date || '').localeCompare(b.date || '') || a.id - b.id;
      if (filters.sort === 'number_desc') return (b.number || '').localeCompare(a.number || '');
      if (filters.sort === 'number_asc') return (a.number || '').localeCompare(b.number || '');
      if (filters.sort === 'updated_desc') return (b.updated_at || '').localeCompare(a.updated_at || '');
      const da = a.date || '';
      const db = b.date || '';
      if (da !== db) return db.localeCompare(da);
      return b.id - a.id;
    });

    const total = rows.length;
    const offset = Math.max(0, filters.offset || 0);
    const limit = filters.limit && filters.limit > 0 ? filters.limit : rows.length;
    const sliced = rows.slice(offset, offset + limit);

    return {
      total,
      approx: false,
      rows: sliced.map((r) => this.recordDict(r, user)),
    };
  }

  findDuplicates(
    user: User,
    kind: RecordKind,
    ctype: string,
    number: string,
    excludeId?: number | null,
    recDate?: string | null,
    partyId?: number | null,
    title?: string
  ): Array<{ id: number; type: string; number: string; title: string; date: string | null; status: string }> {
    this.require(user, 'view');
    const normNum = normalizeArabic((number || '').trim());
    if (!normNum) return [];
    const normTitle = normalizeArabic((title || '').trim());
    const matches = this.data.records.filter((r) => {
      if (r.is_deleted || r.kind !== kind || r.type !== ctype) return false;
      if (excludeId && r.id === excludeId) return false;
      if (normalizeArabic(r.number || '') === normNum) return true;
      if (recDate && partyId && normTitle) {
        const pId = ctype === 'وارد' ? r.origin_entity_id : r.recipient_entity_id;
        if (r.date === recDate && pId === partyId && normalizeArabic(r.title || '') === normTitle) return true;
      }
      return false;
    });
    return matches.slice(0, 5).map((r) => ({
      id: r.id,
      type: r.type,
      number: r.number,
      title: r.title,
      date: r.date,
      status: r.status,
    }));
  }

  saveRecord(
    user: User,
    kind: RecordKind,
    cid: number | null,
    payload: Record<string, unknown>
  ): number {
    this.require(user, cid ? 'edit' : 'create');
    const ctype = (payload.type === 'صادر' ? 'صادر' : 'وارد') as 'وارد' | 'صادر';
    const number = String(payload.number || '').trim();
    const title = String(payload.title || '').trim();
    const recDate = String(payload.date || payload.correspondence_date || '').trim() || null;
    if (!number) throw new AppError('أدخل رقم السجل.');
    if (!title) throw new AppError('أدخل عنوان / موضوع السجل.');

    const existing = cid ? this.data.records.find((r) => r.id === cid && r.kind === kind && !r.is_deleted) : null;
    if (cid && !existing) throw new AppError('السجل غير موجود.', 404);

    // Prevent future dates on new/changed correspondence & signal dates
    const today = todayIso();
    if (recDate && (!existing || existing.date !== recDate) && recDate > today) {
      throw new AppError('تاريخ المكاتبة أو الإشارة لا يمكن أن يكون في المستقبل.');
    }

    const originEntityId = payload.origin_entity_id ? Number(payload.origin_entity_id) : null;
    const recipientEntityId = payload.recipient_entity_id ? Number(payload.recipient_entity_id) : null;
    const directedEntityIds = Array.isArray(payload.directed_entity_ids)
      ? payload.directed_entity_ids.map(Number).filter(Boolean)
      : undefined;
    const recipientEntityIds = Array.isArray(payload.recipient_entity_ids)
      ? payload.recipient_entity_ids.map(Number).filter(Boolean)
      : undefined;
    const effRecipientId = recipientEntityId || (recipientEntityIds && recipientEntityIds[0]) || null;
    const deptId = payload.department_id ? Number(payload.department_id) : null;
    const deptName = this.getLookupName('department', deptId) || '';
    const partyEntityId = ctype === 'وارد' ? originEntityId : effRecipientId;
    const party = this.getLookupName('entity', partyEntityId) || String(payload.party || '').trim();

    const now = nowIso();
    let rec: RecordItem;
    if (existing) {
      rec = existing;
      rec.type = ctype;
      rec.number = number;
      rec.code = String(payload.code || '').trim();
      rec.title = title;
      rec.date = recDate;
      rec.received_at = payload.received_at ? String(payload.received_at).slice(0, 10) : null;
      rec.received_time = payload.received_time ? String(payload.received_time).slice(0, 5) : null;
      rec.party = party;
      rec.department_id = deptId;
      rec.department = deptName;
      rec.status = String(payload.status || rec.status || 'قيد المتابعة');
      rec.notes = String(payload.notes || '').trim();
      rec.is_copy = Boolean(payload.is_copy);
      rec.origin_entity_id = originEntityId;
      rec.recipient_entity_id = effRecipientId;
      if (directedEntityIds !== undefined) rec.directed_entity_ids = directedEntityIds;
      if (recipientEntityIds !== undefined) rec.recipient_entity_ids = recipientEntityIds;
      rec.response_required = Boolean(payload.response_required);
      rec.response_immediate = Boolean(payload.response_immediate);
      rec.response_deadline = payload.response_deadline ? String(payload.response_deadline) : null;
      rec.presentation_required = Boolean(payload.presentation_required);
      rec.presentation_immediate = Boolean(payload.presentation_immediate);
      rec.presentation_deadline = payload.presentation_deadline ? String(payload.presentation_deadline) : null;
      if (payload.targets && typeof payload.targets === 'object') {
        rec.targets = payload.targets as Record<string, number[]>;
      }
      rec.updated_at = now;
      this.audit(user, 'update', kind, rec.id, `تعديل ${kind === 'signal' ? 'إشارة' : 'مكاتبة'} رقم ${number}: ${title}`);
    } else {
      rec = {
        id: this.nextId(),
        kind,
        type: ctype,
        number,
        code: String(payload.code || '').trim(),
        title,
        date: recDate,
        received_at: payload.received_at ? String(payload.received_at).slice(0, 10) : null,
        received_time: payload.received_time ? String(payload.received_time).slice(0, 5) : null,
        party,
        department: deptName,
        status: String(payload.status || 'قيد المتابعة'),
        notes: String(payload.notes || '').trim(),
        is_copy: Boolean(payload.is_copy),
        seen_by_co: false,
        seen_at: null,
        origin_entity_id: originEntityId,
        recipient_entity_id: effRecipientId,
        directed_entity_ids: directedEntityIds || [],
        recipient_entity_ids: recipientEntityIds || (effRecipientId ? [effRecipientId] : []),
        receiving_entity_id: payload.receiving_entity_id ? Number(payload.receiving_entity_id) : null,
        intended_entity_id: payload.intended_entity_id ? Number(payload.intended_entity_id) : null,
        department_id: deptId,
        response_required: Boolean(payload.response_required),
        response_immediate: Boolean(payload.response_immediate),
        response_deadline: payload.response_deadline ? String(payload.response_deadline) : null,
        response_status: 'pending',
        presentation_required: Boolean(payload.presentation_required),
        presentation_immediate: Boolean(payload.presentation_immediate),
        presentation_deadline: payload.presentation_deadline ? String(payload.presentation_deadline) : null,
        created_by: user.username,
        created_at: now,
        updated_at: now,
        is_deleted: false,
        targets: (payload.targets && typeof payload.targets === 'object' ? payload.targets : {}) as Record<string, number[]>,
      };
      this.data.records.push(rec);
      this.audit(user, 'create', kind, rec.id, `إضافة ${kind === 'signal' ? 'إشارة' : 'مكاتبة'} رقم ${number}: ${title}`);
    }

    // Attachments removal
    const removedIds = Array.isArray(payload.removed_ids) ? payload.removed_ids.map(Number) : [];
    if (removedIds.length > 0) {
      this.data.attachments = this.data.attachments.filter(
        (a) => !(a.kind === kind && a.record_id === rec.id && removedIds.includes(a.id))
      );
    }

    // New links / uploaded files
    const newLinks = Array.isArray(payload.new_links) ? payload.new_links : [];
    for (const item of newLinks as Array<{ name?: string; link?: string; description?: string }>) {
      const linkVal = String(item.link || '').trim();
      if (!linkVal) continue;
      checkSafeAttachment(linkVal);
      const isLocalStored = path.resolve(linkVal).startsWith(ATTACH_DIR);
      const fname = String(item.name || '').trim() || safeFilename(linkVal);
      this.data.attachments.push({
        id: this.nextId(),
        kind,
        record_id: rec.id,
        file_name: fname,
        description: String(item.description || '').trim(),
        storage_path: linkVal,
        att_kind: isLocalStored ? 'file' : 'link',
      });
    }

    // Sync distribution targets if provided
    if (payload.targets && typeof payload.targets === 'object') {
      for (const [ttype, ids] of Object.entries(rec.targets)) {
        for (const tid of ids || []) {
          const existsDist = this.data.distributions.some(
            (d) => d.kind === kind && d.record_id === rec.id && d.target_type === ttype && d.target_id === tid
          );
          if (!existsDist) {
            const lkKind = ttype as LookupKind;
            const tName = LOOKUP_KINDS.includes(lkKind) ? this.getLookupName(lkKind, tid) : `#${tid}`;
            this.data.distributions.push({
              id: this.nextId(),
              kind,
              record_id: rec.id,
              target_type: ttype,
              target_id: tid,
              target_name: tName || `#${tid}`,
              distributed_at: now,
              opened_at: null,
              confirmed_at: null,
              confirmed_by: null,
            });
          }
        }
      }
    }

    // Sync explicit presentation/response task targets if provided
    if (payload.tasks && typeof payload.tasks === 'object') {
      const tasksObj = payload.tasks as Record<string, Record<string, number[]> | null | undefined>;
      for (const purpose of ['present', 'response'] as const) {
        const group = tasksObj[purpose];
        if (!group || typeof group !== 'object') continue;
        const desired = new Set<string>();
        for (const [ttype, ids] of Object.entries(group)) {
          for (const rawId of ids || []) {
            const tid = Number(rawId);
            if (!tid) continue;
            desired.add(`${ttype}:${tid}`);
            const existsTask = this.data.presentations.some(
              (p) =>
                p.kind === kind &&
                p.record_id === rec.id &&
                p.purpose === purpose &&
                p.target_type === ttype &&
                p.target_id === tid
            );
            if (!existsTask) {
              const lkKind = ttype as LookupKind;
              const tName = LOOKUP_KINDS.includes(lkKind) ? this.getLookupName(lkKind, tid) : `#${tid}`;
              this.data.presentations.push({
                id: this.nextId(),
                kind,
                record_id: rec.id,
                purpose,
                target_type: ttype,
                target_id: tid,
                target_name: tName || `#${tid}`,
                deadline: purpose === 'response' ? rec.response_deadline : rec.presentation_deadline,
                immediate: purpose === 'response' ? rec.response_immediate : rec.presentation_immediate,
                completed_at: null,
                completed_by: null,
                reply_id: null,
                no_outgoing_note: '',
                created_at: now,
              });
            }
          }
        }
        // Remove uncompleted tasks no longer selected
        this.data.presentations = this.data.presentations.filter((p) => {
          if (p.kind !== kind || p.record_id !== rec.id || p.purpose !== purpose || p.completed_at) return true;
          if (!['branch', 'department', 'person', 'position'].includes(p.target_type)) return true;
          return desired.has(`${p.target_type}:${p.target_id}`);
        });
      }
    }

    // Sync response/presentation follow-up tasks if enabled (fallback when no explicit tasks given)
    if (rec.response_required) {
      const hasTask = this.data.presentations.some(
        (p) => p.kind === kind && p.record_id === rec.id && p.purpose === 'response' && !p.completed_at
      );
      if (!hasTask) {
        this.data.presentations.push({
          id: this.nextId(),
          kind,
          record_id: rec.id,
          purpose: 'response',
          target_type: 'entity',
          target_id: partyEntityId || 0,
          target_name: party || 'الجهة المعنية',
          deadline: rec.response_deadline,
          immediate: rec.response_immediate,
          completed_at: null,
          completed_by: null,
          reply_id: null,
          no_outgoing_note: '',
          created_at: now,
        });
      }
    }

    this.save();
    return rec.id;
  }

  notificationItems(user: User, limit = 100): { items: Record<string, unknown>[]; unread: number } {
    this.require(user, 'view');
    const iconFor = (action: string): string => {
      if (action.includes('delete')) return '🗑️';
      if (action.includes('visit')) return '🏢';
      if (action.includes('voyage')) return '⚓';
      if (action.includes('confirm')) return '📬';
      if (action.includes('complete')) return '✅';
      if (action.includes('create') || action.includes('add')) return '📄';
      return '🔔';
    };
    const filtered = this.data.audit.filter((a) => a.action !== 'mark_seen');
    const unread = filtered.filter((a) => !a.read_by.includes(user.id)).length;
    const items = filtered.slice(0, limit).map((a) => ({
      id: a.id,
      icon: iconFor(a.action),
      text: a.details || `${a.action} (${a.entity})`,
      who: a.username,
      when: a.timestamp,
      unread: !a.read_by.includes(user.id),
    }));
    return { items, unread };
  }

  notificationCount(user: User): number {
    return this.data.audit.filter((a) => a.action !== 'mark_seen' && !a.read_by.includes(user.id)).length;
  }

  markNotificationRead(user: User, auditId: number): number {
    this.require(user, 'view');
    const a = this.data.audit.find((x) => x.id === auditId);
    if (a && !a.read_by.includes(user.id)) {
      a.read_by.push(user.id);
      this.save();
    }
    return this.notificationCount(user);
  }

  markAllNotificationsRead(user: User): void {
    this.require(user, 'view');
    for (const a of this.data.audit) {
      if (!a.read_by.includes(user.id)) a.read_by.push(user.id);
    }
    this.save();
  }

  createQuickBackupZip(user: User, includeFiles = true): Buffer {
    this.require(user, 'backup');
    const zip = new AdmZip();
    zip.addFile('store.json', Buffer.from(JSON.stringify(this.data, null, 2), 'utf-8'));
    zip.addFile(
      'manifest.json',
      Buffer.from(
        JSON.stringify({ app: 'CorrespondenceSystem', version: 29, created_at: nowIso(), created_by: user.username }, null, 2),
        'utf-8'
      )
    );
    if (includeFiles && fs.existsSync(ATTACH_DIR)) {
      const walk = (dir: string, rel = '') => {
        for (const ent of fs.readdirSync(dir, { withFileTypes: true })) {
          const full = path.join(dir, ent.name);
          const relPath = rel ? `${rel}/${ent.name}` : ent.name;
          if (ent.isDirectory()) walk(full, relPath);
          else zip.addFile(`attachments/${relPath}`, fs.readFileSync(full));
        }
      };
      walk(ATTACH_DIR);
    }
    this.audit(user, 'backup', 'system', null, 'إنشاء نسخة احتياطية سريعة (ZIP)');
    this.save();
    return zip.toBuffer();
  }

  restoreFromBackupZip(user: User, zipBuffer: Buffer): Record<string, unknown> {
    this.require(user, 'restore');
    const zip = new AdmZip(zipBuffer);
    const storeEntry = zip.getEntry('store.json');
    if (!storeEntry) {
      throw new AppError('ملف النسخة الاحتياطية غير صالح (لا يحتوي على store.json).');
    }
    let parsed: StoreData;
    try {
      parsed = JSON.parse(storeEntry.getData().toString('utf-8')) as StoreData;
    } catch {
      throw new AppError('تعذّر قراءة بيانات النسخة الاحتياطية.');
    }
    if (!Array.isArray(parsed.users) || !Array.isArray(parsed.records)) {
      throw new AppError('بنية ملف النسخة الاحتياطية غير صحيحة.');
    }

    // Restore attachments safely (prevent Zip Slip)
    for (const entry of zip.getEntries()) {
      if (entry.isDirectory || !entry.entryName.startsWith('attachments/')) continue;
      const rel = entry.entryName.slice('attachments/'.length);
      const dest = path.resolve(ATTACH_DIR, rel);
      if (!dest.startsWith(ATTACH_DIR)) continue;
      fs.mkdirSync(path.dirname(dest), { recursive: true });
      fs.writeFileSync(dest, entry.getData());
    }

    this.data = {
      ...createEmptyStore(),
      ...parsed,
      related_links: parsed.related_links || [],
      fixed_targets: parsed.fixed_targets || { branch: [], person: [], position: [] },
      visit_links: parsed.visit_links || [],
      voyage_links: parsed.voyage_links || [],
      position_holders: parsed.position_holders || {},
    };
    this.audit(user, 'restore', 'system', null, 'استعادة نسخة احتياطية كاملة (ZIP)');
    this.save();
    return {
      users: this.data.users.length,
      records: this.data.records.length,
      visits: this.data.visits.length,
      voyages: this.data.voyages.length,
    };
  }

  inspectBackupZip(zipBuffer: Buffer): Record<string, unknown> {
    let zip: AdmZip;
    try {
      zip = new AdmZip(zipBuffer);
    } catch {
      throw new AppError('ملف النسخة الاحتياطية غير صالح (ليس أرشيف ZIP سليم).');
    }
    const storeEntry = zip.getEntry('store.json');
    if (!storeEntry) {
      throw new AppError('ملف النسخة الاحتياطية غير صالح (لا يحتوي على store.json).');
    }
    let parsed: StoreData;
    try {
      parsed = JSON.parse(storeEntry.getData().toString('utf-8')) as StoreData;
    } catch {
      throw new AppError('تعذّر قراءة بيانات النسخة الاحتياطية.');
    }
    if (!Array.isArray(parsed.users) || !Array.isArray(parsed.records)) {
      throw new AppError('بنية ملف النسخة الاحتياطية غير صحيحة.');
    }
    const attFiles = zip.getEntries().filter((e) => !e.isDirectory && e.entryName.startsWith('attachments/'));
    return {
      format: 1,
      app: 'CorrespondenceSystem',
      schema_version: 29,
      includes_files: attFiles.length > 0,
      files_count: attFiles.length,
      records: {
        correspondence: parsed.records.filter((r) => r.kind === 'correspondence' && !r.is_deleted).length,
        signals: parsed.records.filter((r) => r.kind === 'signal' && !r.is_deleted).length,
        attachments_links: (parsed.attachments || []).length,
        users: parsed.users.length,
        audit_log: (parsed.audit || []).length,
      },
    };
  }
}

export const store = new DataStore();
