"""توحيد النص العربي للبحث: يتجاهل التشكيل والتطويل، ويوحّد الألف والياء والتاء المربوطة والأرقام الهندية."""
from __future__ import annotations

import re

_DIACRITICS = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640]")
_TABLE = str.maketrans({
    "أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ئ": "ي", "ة": "ه", "ؤ": "و",
    **{chr(0x0660 + i): str(i) for i in range(10)},       # ٠١٢٣...
    **{chr(0x06F0 + i): str(i) for i in range(10)},       # ۰۱۲...
})


def normalize(text) -> str:
    if text is None:
        return ""
    return _DIACRITICS.sub("", str(text)).translate(_TABLE).lower()


_DIGITS = re.compile(r"\d+")
_WORDS = re.compile(r"[^\W_]+", re.UNICODE)


def nat_key(text) -> str:
    """مفتاح ترتيب طبيعي: 2 قبل 10، و9/2025 قبل 10/2025 (الأرقام تُحشى بأصفار)."""
    return _DIGITS.sub(lambda m: m.group().zfill(12), normalize(text))


def words(text) -> list[str]:
    return _WORDS.findall(normalize(text))


def _distance_le(a: str, b: str, limit: int) -> bool:
    """هل المسافة بين الكلمتين (حذف/إضافة/استبدال/تبديل حرفين متجاورين) <= limit؟ (limit صغير: 1 أو 2)."""
    if abs(len(a) - len(b)) > limit:
        return False
    prev2, prev = None, list(range(len(b) + 1))
    for i in range(1, len(a) + 1):
        cur = [i] + [0] * len(b)
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if prev2 is not None and i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        if min(cur) > limit:
            return False
        prev2, prev = prev, cur
    return prev[-1] <= limit


def fuzzy_token_in(token: str, blob_words: list[str]) -> bool:
    """تطابق تقريبي لكلمة بحث داخل كلمات سجل: الأرقام تُطابَق حرفيًا فقط، والنصوص تتحمل خطأ/خطأين في الكتابة،
    وتُقارَن أيضًا ببداية الكلمة (لمن لم يكمل الكتابة)."""
    if token.isdigit() or len(token) < 4:
        return False
    limit = 1 if len(token) <= 6 else 2
    for w in blob_words:
        if w.isdigit() or abs(len(w) - len(token)) > limit + max(len(w) - len(token), 0) and len(w) <= len(token):
            continue
        if _distance_le(token, w, limit) or (len(w) > len(token) and _distance_le(token, w[:len(token)], limit)):
            return True
    return False


# ---------------------------------------------------------------- طاقم السفينة (المرحلة 4)
CREW_CATEGORIES = {"officer": "الضباط", "enlisted": "الأفراد", "other": "الدرجات الأخرى"}
CREW_DEFAULT = "other"


def account_line(info: dict) -> str:
    """سطر بيانات الحساب المعروض في الشريط العلوي من نتيجة viewscope.account_info(): الشخص | الفرع | الأعمال الإضافية (بلا ترتيب مفاجئ)."""
    none = "غير مرتبط"
    positions = "، ".join(info.get("positions") or []) or "لا يوجد"
    return f"الشخص: {info.get('person') or none}  |  الفرع: {info.get('branch') or none}  |  الأعمال الإضافية: {positions}"


def person_label(rank: str | None, name: str | None) -> str:
    """الرتبة قبل الاسم مباشرة بفاصل « / » (إن وُجدت الرتبة): «رائد / محمد أحمد». يُستعمل لعرض الشخص في كل مكان؛ الرتبة والاسم حقلان منفصلان في القاعدة."""
    return " / ".join(x for x in ((rank or "").strip(), (name or "").strip()) if x)


# ---------------------------------------------------------------- تعقيم خلايا Excel/CSV
_FORMULA_CHARS = ("=", "+", "-", "@", "\t", "\r")
_FORMULA_LEAD = ("=", "+", "-", "@")


def sanitize_spreadsheet_cell(value):
    """يمنع حقن صيغ الجداول (Formula Injection) عند التصدير إلى Excel/CSV دون المساس بالأرقام أو القيم الفارغة."""
    if not isinstance(value, str) or not value:
        return value
    if value[0] in _FORMULA_CHARS or value.lstrip(" \t\r\n").startswith(_FORMULA_LEAD):
        return "'" + value
    return value
