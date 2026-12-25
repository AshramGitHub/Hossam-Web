"""ربط paths.py بالمشروع: يقرأ storage.json (مخزَّنًا مؤقتًا حتى يتغير الملف) ويحوّل مسارات المرفقات المخزنة
إلى مسارات كاملة وقت التشغيل للفتح والعرض والتصدير. بلا واجهة، ولا يلمس أي ملف مرفق."""
from __future__ import annotations

import logging
import os

from . import database, paths
from .security import AppError

log = logging.getLogger(__name__)
_cache: dict = {"key": None, "cfg": None, "error": None}


def _file_key(path) -> tuple:
    try:
        st = os.stat(path)
        return (str(path), st.st_mtime_ns, st.st_size)
    except OSError:
        return (str(path), None, None)


def storage_config() -> paths.StorageConfig:
    """إعداد المخازن من storage.json (يُنشأ بالقيم المثال لو غير موجود). يرفع AppError برسالة عربية لو الملف غير صالح."""
    path = database.STORAGE_CONFIG_PATH             # يُقرأ وقت الاستدعاء (الاختبارات تبدّله)
    key = _file_key(path)
    if _cache["key"] == key:
        if _cache["error"] is not None:
            raise AppError(str(_cache["error"]))
        if _cache["cfg"] is not None:
            return _cache["cfg"]
    try:
        cfg = paths.load_config(path, create_if_missing=True)
    except AppError as e:
        _cache.update(key=key, cfg=None, error=e)
        log.warning("storage.json غير صالح: %s", e)
        raise
    _cache.update(key=_file_key(path), cfg=cfg, error=None)
    return cfg


def try_config() -> paths.StorageConfig | None:
    """نفس storage_config لكن يرجع None بدل رفع الخطأ (يُستعمل عند الإضافة حتى لا يتعطل حفظ الروابط الخارجية)."""
    try:
        return storage_config()
    except AppError:
        return None


STORE_RELATIVE = "relative"


def _norm_case_path(p: str) -> str:
    """تطبيع مسار للمقارنة (بدون حساسية لحالة الأحرف أو / و \\ على ويندوز)."""
    s = (p or "").strip()
    if os.name == "nt" or (len(s) >= 2 and s[1] == ":") or s.startswith("\\\\"):
        return s.replace("/", "\\").rstrip("\\").lower()
    return s.rstrip("/")


def _is_unc(p: str) -> bool:
    return (p or "").startswith("\\\\")


def to_relative_to_app(link: str, base_dir=None) -> str | None:
    """إن كان المسار الكامل داخل مجلد البرنامج (BASE_DIR) أو داخل المجلد الأب المشترك له (بجانبه، مثل مجلد المرفقات فوق/بجانب البرنامج،
    بما في ذلك جذر مشاركة الشبكة \\\\SERVER\\Share)، يرجع المسار النسبي بصيغة POSIX (مثل ../المرفقات/2026/a.pdf)؛ وإلا None."""
    s = (link or "").strip()
    if not s or not paths.is_absolute_path(s):
        return None
    raw_base = str(base_dir) if base_dir is not None else str(database.BASE_DIR.resolve())
    is_win = os.name == "nt" or (len(s) >= 2 and s[1] == ":") or _is_unc(s) or _is_unc(raw_base)
    if is_win:
        import ntpath
        s_norm = ntpath.normpath(s.replace("/", "\\"))
        b_norm = ntpath.normpath(raw_base.replace("/", "\\"))
        p_norm = ntpath.dirname(b_norm)
        # في UNC (\\SERVER\Share) جذر المشاركة نفسه مجلد عمل مشترك مسموح؛ أما القرص المحلي فنمنع C:\ فقط
        p_drive, p_rest = ntpath.splitdrive(p_norm)
        allow_parent = bool(p_norm and p_norm.lower() != b_norm.lower() and (_is_unc(p_norm) or bool(p_rest.strip("\\"))))
        s_low = s_norm.lower()
        b_pref = b_norm.rstrip("\\").lower() + "\\"
        p_pref = p_norm.rstrip("\\").lower() + "\\"
        if s_low.startswith(b_pref):
            return s_norm[len(b_pref):].replace("\\", "/")
        if allow_parent and s_low.startswith(p_pref):
            return "../" + s_norm[len(p_pref):].replace("\\", "/")
        return None
    try:
        from pathlib import Path
        base = Path(raw_base).resolve()
        parent = base.parent
        allow_parent = parent != parent.parent and str(parent) not in ("/", "\\")
        target = Path(s).resolve()
        if target.is_relative_to(base):
            return target.relative_to(base).as_posix()
        if allow_parent and target.is_relative_to(parent):
            return "../" + target.relative_to(parent).as_posix()
    except (OSError, ValueError):
        return None
    return None


def resolve_relative(rel_path: str, base_dir=None) -> str:
    """يحوّل المسار النسبي (مثل ../المرفقات/2026/a.pdf) إلى مسار كامل بالنسبة لمجلد البرنامج الحالي (BASE_DIR أو UNC)."""
    rel = (rel_path or "").strip().replace("\\", "/")
    if not rel:
        raise AppError("المسار النسبي للمرفق فارغ.")
    raw_base = str(base_dir) if base_dir is not None else str(database.BASE_DIR.resolve())
    if os.name == "nt" or _is_unc(raw_base) or (len(raw_base) >= 2 and raw_base[1] == ":"):
        import ntpath
        return ntpath.normpath(ntpath.join(raw_base.replace("/", "\\"), rel.replace("/", "\\")))
    return os.path.normpath(os.path.join(raw_base, rel))


def _runtime_fallback(raw_path: str) -> str | None:
    """خط دفاع أخير عند فتح مرفق بمسار قديم لم يُعد موجودًا: يجرّب آخر 4/3/2 أجزاء من المسار بجانب مجلد البرنامج (BASE_DIR.parent)."""
    s = (raw_path or "").strip()
    if not s or not paths.is_absolute_path(s):
        return None
    from pathlib import Path
    try:
        if Path(s).exists():
            return None
    except OSError:
        pass
    parts = [p for p in s.replace("\\", "/").split("/") if p and not p.endswith(":")]
    if len(parts) < 2:
        return None
    base = database.BASE_DIR.resolve()
    parent = base.parent
    for depth in (4, 3, 2):
        if len(parts) < depth:
            continue
        tail = parts[-depth:]
        for root in (parent, base):
            try:
                cand = root.joinpath(*tail)
                if cand.is_file():
                    return str(cand)
            except OSError:
                continue
    return None


def classify_link(link) -> tuple[str, str] | None:
    """(المخزن, المسار النسبي) لو الرابط داخل أحد مجلدي storage.json أو بجانب/داخل مجلد البرنامج، وإلا None."""
    s = (link or "").strip()
    if s.startswith(("./", "../", ".\\", "..\\")):
        return (STORE_RELATIVE, s.replace("\\", "/"))
    cfg = try_config()
    hit = paths.classify(cfg, s) if cfg is not None else None
    if hit is not None:
        return hit
    rel = to_relative_to_app(s)
    if rel is not None:
        return (STORE_RELATIVE, rel)
    return None


def target_for(kind: str, store: str, file_path: str, *, allow_fallback: bool = True) -> str:
    """المسار/الرابط الفعلي للفتح. يرفع AppError لو المسار المخزّن أو الإعداد غير صالح."""
    if kind != "link":                                   # مرفق قديم منسوخ داخل data
        parts = paths.validate_relative(file_path)
        base = database.DATA_DIR.resolve()
        full = base.joinpath(*parts).resolve()
        if not full.is_relative_to(base):
            raise AppError("مسار المرفق المخزّن غير صالح (يخرج عن مجلد البيانات).")
        return str(full)
    if store == STORE_RELATIVE:
        return resolve_relative(file_path)
    if not store:                                        # رابط/مسار خارجي كما أُدخل (أو نسبي مباشر)
        if (file_path or "").strip().startswith(("./", "../", ".\\", "..\\")):
            return resolve_relative(file_path)
        if allow_fallback:
            fb = _runtime_fallback(file_path)
            if fb is not None:
                return fb
        return file_path
    return str(paths.resolve(storage_config(), store, file_path))


def display_for(kind: str, store: str, file_path: str) -> str:
    """للعرض والتصدير: نفس target_for لكن لا يرفع خطأ (عند تعذر الحساب يعرض المسار النسبي مع اسم المخزن)."""
    try:
        return target_for(kind, store, file_path)
    except AppError:
        label = "نسبي للبرنامج" if store == STORE_RELATIVE else paths.STORE_LABELS.get(store, store)
        return f"[{label}] {file_path}"


def target(att) -> str:
    return target_for(getattr(att, "kind", "link") or "link", getattr(att, "store", "") or "", att.file_path)


def display(att) -> str:
    return display_for(getattr(att, "kind", "link") or "link", getattr(att, "store", "") or "", att.file_path)
