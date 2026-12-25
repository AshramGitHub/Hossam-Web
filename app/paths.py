"""مسارات التخزين القابلة للنقل: تحويل مسار مرفق محلي إلى (مخزن + مسار نسبي) والعكس، اعتمادًا على storage.json.

دوال نقية: لا قاعدة بيانات ولا واجهة ولا اعتماد على مجلد العمل الحالي، ولا تنسخ ولا تنقل ولا تحذف أي ملف.
- المسارات المخزّنة نسبية دائمًا بشرطة مائلة «/» (مثل 2026/05/ملف.pdf) وتُحوَّل لمسار كامل وقت التشغيل.
- مقارنة المسارات ذكية بحسب النوع: ويندوز (حرف قرص أو UNC) لا يفرّق بين الأحرف الكبيرة والصغيرة ولا بين / و\\،
  ولينكس/ماك يفرّق. المقارنة فقط على المسارات الكاملة؛ لا تخمين بالاسم.
- أي مسار خارج مجلدي التخزين (أو رابط إنترنت) يرجع None أي «خارجي» ويبقى كما أُدخل."""
from __future__ import annotations

import json
import logging
import ntpath
import os
import posixpath
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .security import AppError

log = logging.getLogger(__name__)

CONFIG_NAME = "storage.json"
STORE_CORRESPONDENCE, STORE_SIGNALS = "correspondence", "signals"
STORES = (STORE_CORRESPONDENCE, STORE_SIGNALS)
STORE_LABELS = {STORE_CORRESPONDENCE: "مرفقات المكاتبات", STORE_SIGNALS: "مرفقات الإشارات"}
# اسم الحقل في storage.json لكل مخزن
STORE_KEYS = {STORE_CORRESPONDENCE: "correspondence_attachments", STORE_SIGNALS: "signal_attachments"}

_WIN_ABS = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\)")      # Z:\... أو Z:/... أو \\server\share
_URL = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")
_NT_BAD = set('<>:"|?*') | {chr(i) for i in range(32)}   # رموز غير مسموحة في أسماء ويندوز

_Parsed = tuple[str, str, list[str]]                      # (النوع nt/posix, المرساة, الأجزاء)


# ---------------------------------------------------------------- تحليل ومقارنة المسارات (نصوص فقط)
def _parse(path) -> _Parsed | None:
    """يحلّل مسارًا كاملًا إلى (نوع, مرساة, أجزاء). يرجع None للمسار النسبي أو رابط الإنترنت أو الفارغ."""
    s = str(path or "").strip()
    if not s:
        return None
    if _WIN_ABS.match(s):
        drive, rest = ntpath.splitdrive(ntpath.normpath(s))
        if not drive:
            return None
        return ("nt", drive, [p for p in rest.split("\\") if p])
    if _URL.match(s):
        return None
    if s.startswith("/"):
        return ("posix", "/", [p for p in posixpath.normpath(s).split("/") if p])
    return None


def _key(parsed: _Parsed) -> tuple[str, list[str]]:
    """مفتاح المقارنة: توحيد يونيكود، وفي ويندوز تجاهل حالة الأحرف. (لا يُستعمل لتغيير ما يُخزَّن.)"""
    flavor, anchor, parts = parsed
    norm = (lambda t: unicodedata.normalize("NFC", t).casefold()) if flavor == "nt" else (lambda t: unicodedata.normalize("NFC", t))
    return norm(anchor), [norm(p) for p in parts]


def is_absolute_path(path) -> bool:
    """هل القيمة مسار محلي كامل (UNC أو حرف قرص أو مطلق)؟ روابط الإنترنت والمسارات النسبية = False."""
    return _parse(path) is not None


def relative_under(root, path) -> list[str] | None:
    """أجزاء المسار بعد الجذر لو كان path داخل root فعلًا (أعمق منه بجزء على الأقل)، وإلا None.
    يُعاد الجزء الأصلي كما كُتب في path (دون تغيير حالة الأحرف)."""
    r, p = _parse(root), _parse(path)
    if r is None or p is None or r[0] != p[0]:
        return None
    (ra, rparts), (pa, pparts) = _key(r), _key(p)
    n = len(rparts)
    if ra != pa or len(pparts) <= n or pparts[:n] != rparts:
        return None
    rest = p[2][n:]
    if p[0] == "nt" and any(ch in _NT_BAD for part in rest for ch in part):
        return None
    return rest


def validate_relative(rel) -> list[str]:
    """يتحقق من مسار نسبي مخزّن ويرجع أجزاءه، أو يرفع AppError لو غير صالح (فارغ، مطلق، يحتوي .. ، رموز تحكم)."""
    bad = AppError("مسار المرفق المخزّن غير صالح (فارغ أو مطلق أو يخرج عن مجلد المرفقات).")
    s = str(rel or "").replace("\\", "/")
    if not s.strip() or s.startswith("/") or re.match(r"^[A-Za-z]:", s) or "\x00" in s:
        raise bad
    parts = s.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise bad
    return parts


# ---------------------------------------------------------------- الإعدادات (storage.json)
@dataclass(frozen=True)
class StorageConfig:
    config_dir: str                                # مجلد ملف storage.json (بجانب البرنامج)
    distribution_root: str                         # مجلد التوزيع الرئيسي (مسار كامل محسوب)
    stores: dict[str, str]                         # المخزن -> مسار مجلده الكامل المحسوب
    legacy_roots: dict[str, tuple[str, ...]]       # المخزن -> الصيغ القديمة لمساره (للترحيل فقط)


def default_document() -> dict:
    """محتوى storage.json عند إنشائه لأول مرة. القيم أمثلة تُعدَّل لتطابق أسماء مجلداتك الفعلية."""
    return {
        "_help": [
            "distribution_root: مجلد التوزيع الرئيسي، نسبةً إلى مكان هذا الملف (.. = المجلد الأعلى من مجلد البرنامج).",
            "correspondence_attachments و signal_attachments: مجلدا المرفقات، نسبةً إلى distribution_root (بدون حرف قرص).",
            "الأسماء قد تكون عربية أو بها مسافات. استعمل / بين المجلدات (مثال: مجلد أب/مجلد ابن).",
            "legacy_roots: اختياري، يُستعمل في أداة ترحيل المرفقات القديمة فقط. ضع الصيغ القديمة الكاملة لمساري المخزنين،",
            "مثل \\\\server\\share\\folder أو Z:/folder (داخل JSON تُكتب كل \\ مرتين كما في المثال؛ ويمكن أكثر من صيغة للمخزن).",
            "عند نقل المجلدات الثلاثة معًا بنفس ترتيبها النسبي لا تحتاج تعديل أي شيء.",
        ],
        "distribution_root": "..",
        STORE_KEYS[STORE_CORRESPONDENCE]: STORE_KEYS[STORE_CORRESPONDENCE],
        STORE_KEYS[STORE_SIGNALS]: STORE_KEYS[STORE_SIGNALS],
        "legacy_roots": {STORE_CORRESPONDENCE: [], STORE_SIGNALS: []},
    }


def _rel_value(value, key: str) -> str:
    if not isinstance(value, str):
        raise AppError(f"الحقل «{key}» في {CONFIG_NAME} يجب أن يكون نصًا.")
    v = value.strip().strip('"').strip().replace("\\", "/")
    if _WIN_ABS.match(v) or v.startswith("/") or re.match(r"^[A-Za-z]:", v):
        raise AppError(f"الحقل «{key}» في {CONFIG_NAME} يجب أن يكون مسارًا نسبيًا (بدون حرف قرص أو \\\\ أو / في البداية).")
    return v


def build_config(config_dir, distribution_root, store_dirs: dict, legacy_roots=None) -> StorageConfig:
    """يحسب المسارات الكاملة من مكان ملف الإعدادات (config_dir مسار كامل). لا يعتمد على مجلد العمل ولا يلمس القرص."""
    config_dir = str(config_dir)
    if not os.path.isabs(config_dir):
        raise AppError("مكان ملف الإعدادات يجب أن يكون مسارًا كاملًا.")
    dist_rel = _rel_value(distribution_root, "distribution_root") or "."
    root = os.path.normpath(os.path.join(config_dir, *dist_rel.split("/")))

    stores: dict[str, str] = {}
    for store in STORES:
        key = STORE_KEYS[store]
        if key not in store_dirs:
            raise AppError(f"الحقل «{key}» غير موجود في {CONFIG_NAME}.")
        rel = _rel_value(store_dirs[key], key)
        norm = posixpath.normpath(rel) if rel else "."
        if norm in (".", "..") or norm.startswith("../"):
            raise AppError(f"الحقل «{key}» يجب أن يشير إلى مجلد داخل مجلد التوزيع (لا فارغ ولا يبدأ بـ ..).")
        stores[store] = os.path.normpath(os.path.join(root, *norm.split("/")))

    keys = {}
    for store, path in stores.items():
        parsed = _parse(path)
        if parsed is None:
            raise AppError("تعذّر حساب مسار مجلد المرفقات. تأكد أن ملف الإعدادات في مكان صالح.")
        k = (_key(parsed)[0], tuple(_key(parsed)[1]))
        if k in keys:
            raise AppError("مجلدا مرفقات المكاتبات والإشارات يجب أن يكونا مختلفين.")
        keys[k] = store

    return StorageConfig(config_dir, root, stores, _legacy(legacy_roots))


def _legacy(value) -> dict[str, tuple[str, ...]]:
    out: dict[str, tuple[str, ...]] = {s: () for s in STORES}
    if value in (None, {}):
        return out
    if not isinstance(value, dict):
        raise AppError("الحقل «legacy_roots» يجب أن يكون كائنًا فيه correspondence و signals.")
    for store in STORES:
        items = value.get(store) or []
        if not isinstance(items, list) or not all(isinstance(i, str) for i in items):
            raise AppError(f"الحقل «legacy_roots.{store}» يجب أن يكون قائمة نصوص.")
        cleaned = []
        for item in items:
            item = item.strip().strip('"').strip()
            if item and _parse(item) is None:
                raise AppError(f"«legacy_roots.{store}» يجب أن يحتوي مسارات كاملة (UNC أو حرف قرص). القيمة غير صالحة: {item}")
            if item:
                cleaned.append(item)
        out[store] = tuple(cleaned)
    return out


def load_config(path, create_if_missing: bool = False) -> StorageConfig:
    """يقرأ storage.json. لو غير موجود: يُنشأ بالقيم المثال عند create_if_missing وإلا يرفع AppError."""
    path = Path(path)
    config_dir = str(path.parent)
    if not path.exists():
        if not create_if_missing:
            raise AppError(f"ملف الإعدادات {CONFIG_NAME} غير موجود.")
        data = default_document()
        try:
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            log.warning("تعذّر إنشاء %s (مكان للقراءة فقط؟). ستُستعمل القيم الافتراضية دون حفظها.", path)
    else:
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as e:
            raise AppError(f"تعذّر قراءة {CONFIG_NAME}: تأكد أنه بصيغة JSON صحيحة.\n{e}") from None
        if not isinstance(data, dict):
            raise AppError(f"محتوى {CONFIG_NAME} غير صحيح (يجب أن يكون كائن JSON).")
    if "distribution_root" not in data:
        raise AppError(f"الحقل «distribution_root» غير موجود في {CONFIG_NAME}.")
    return build_config(config_dir, data["distribution_root"], data, data.get("legacy_roots"))


# ---------------------------------------------------------------- التحويل بين المسار الكامل والنسبي
def classify(cfg: StorageConfig, link) -> tuple[str, str] | None:
    """لو المسار الكامل داخل أحد مجلدي التخزين: (المخزن, المسار النسبي بشرطة /). وإلا None (خارجي: يبقى كما أُدخل).
    عند تداخل المجلدين يُختار الأعمق (الفعلي)."""
    best = None
    for store, root in cfg.stores.items():
        rest = relative_under(root, link)
        if rest is None:
            continue
        depth = len(_parse(root)[2])
        if best is None or depth > best[0]:
            best = (depth, store, rest)
    return None if best is None else (best[1], "/".join(best[2]))


def resolve(cfg: StorageConfig, store: str, rel) -> Path:
    """المسار الكامل لمرفق محلي (مخزن + مسار نسبي). يرفع AppError لو غير صالح. لا يفحص وجود الملف."""
    root = cfg.stores.get(store)
    if root is None:
        raise AppError("مخزن المرفق غير معروف.")
    parts = validate_relative(rel)
    if os.name == "nt" and any(ch in _NT_BAD for part in parts for ch in part):
        raise AppError("مسار المرفق المخزّن يحتوي رموزًا غير مسموحة.")
    full = os.path.normpath(os.path.join(root, *parts))
    prefix = os.path.normpath(root).rstrip("\\/") + os.sep
    if not os.path.normcase(full).startswith(os.path.normcase(prefix)):
        raise AppError("مسار المرفق المخزّن يخرج عن مجلد المرفقات.")
    return Path(full)


def classify_legacy(cfg: StorageConfig, link) -> tuple[str, str] | None:
    """للترحيل فقط: لو المسار يبدأ بجذر قديم مُصرَّح به في legacy_roots: (المخزن, المسار النسبي). وإلا None.
    لو طابق مخزنين مختلفين (التباس) يرجع None ولا يُرحَّل."""
    matches: dict[str, tuple[int, str]] = {}
    for store, roots in cfg.legacy_roots.items():
        for root in roots:
            rest = relative_under(root, link)
            if rest is None:
                continue
            depth = len(_parse(root)[2])
            if store not in matches or depth > matches[store][0]:
                matches[store] = (depth, "/".join(rest))
    if len(matches) != 1:
        return None
    store, (_, rel) = next(iter(matches.items()))
    return store, rel
