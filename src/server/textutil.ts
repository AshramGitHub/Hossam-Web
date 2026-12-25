import path from 'node:path';

const DIACRITICS_RE = /[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640]/g;

const ARABIC_CHAR_MAP: Record<string, string> = {
  أ: 'ا',
  إ: 'ا',
  آ: 'ا',
  ٱ: 'ا',
  ى: 'ي',
  ئ: 'ي',
  ة: 'ه',
  ؤ: 'و',
  '٠': '0',
  '١': '1',
  '٢': '2',
  '٣': '3',
  '٤': '4',
  '٥': '5',
  '٦': '6',
  '٧': '7',
  '٨': '8',
  '٩': '9',
  '۰': '0',
  '۱': '1',
  '۲': '2',
  '۳': '3',
  '۴': '4',
  '۵': '5',
  '۶': '6',
  '۷': '7',
  '۸': '8',
  '۹': '9',
};

export function normalizeArabic(text: unknown): string {
  if (text === null || text === undefined) return '';
  return String(text)
    .replace(DIACRITICS_RE, '')
    .replace(/[أإآٱىئةؤ٠-٩۰-۹]/g, (ch) => ARABIC_CHAR_MAP[ch] ?? ch)
    .toLowerCase();
}

export function natKey(text: unknown): string {
  return normalizeArabic(text).replace(/\d+/g, (m) => m.padStart(12, '0'));
}

export function personLabel(rank?: string | null, name?: string | null): string {
  return [rank?.trim(), name?.trim()].filter(Boolean).join(' / ');
}

const FORMULA_LEAD = new Set(['=', '+', '-', '@', '\t', '\r']);

export function sanitizeSpreadsheetCell(value: unknown): unknown {
  if (typeof value !== 'string' || !value) return value;
  const trimmed = value.replace(/^[ \t\r\n]+/, '');
  if (FORMULA_LEAD.has(value[0]) || (trimmed.length > 0 && ['=', '+', '-', '@'].includes(trimmed[0]))) {
    return `'${value}`;
  }
  return value;
}

export function escapeHtml(value: unknown): string {
  return String(value ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

export function isUrl(value: string): boolean {
  const s = (value || '').trim().toLowerCase();
  return s.startsWith('http://') || s.startsWith('https://');
}

const ALLOWED_EXTENSIONS = new Set([
  '.pdf', '.doc', '.docx', '.xls', '.xlsx', '.csv', '.ppt', '.pptx',
  '.txt', '.rtf', '.odt', '.ods',
  '.png', '.jpg', '.jpeg', '.gif', '.webp', '.bmp', '.tif', '.tiff',
  '.zip', '.rar', '.7z',
]);

export function safeFilename(name: string): string {
  const base = path.basename(name || 'attachment');
  const cleaned = base.replace(/[<>:"/\\|?*\x00-\x1f]+/g, '_').replace(/^[ .]+|[ .]+$/g, '');
  return cleaned || 'attachment';
}

export function checkSafeAttachment(target: string): void {
  const raw = (target || '').trim();
  if (!raw) throw new Error('المرفق فارغ.');
  if (raw.toLowerCase().startsWith('file://')) {
    throw new Error('روابط file:// غير مسموح بها لأسباب أمنية.');
  }
  if (isUrl(raw)) return;
  const ext = path.extname(raw).toLowerCase();
  if (ext && !ALLOWED_EXTENSIONS.has(ext)) {
    throw new Error(`نوع الملف غير مسموح به (${ext}).`);
  }
}

export function todayIso(): string {
  return new Date().toISOString().slice(0, 10);
}

export function nowIso(): string {
  return new Date().toISOString().replace('T', ' ').slice(0, 19);
}
