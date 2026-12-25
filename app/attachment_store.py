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


def classify_link(link) -> tuple[str, str] | None:
    """(المخزن, المسار النسبي) لو الرابط الكامل داخل أحد مجلدي التخزين، وإلا None (يبقى كما أُدخل)."""
    cfg = try_config()
    return paths.classify(cfg, link) if cfg is not None else None


def target_for(kind: str, store: str, file_path: str) -> str:
    """المسار/الرابط الفعلي للفتح. يرفع AppError لو المسار المخزّن أو الإعداد غير صالح."""
    if kind != "link":                                   # مرفق قديم منسوخ داخل data
        parts = paths.validate_relative(file_path)
        base = database.DATA_DIR.resolve()
        full = base.joinpath(*parts).resolve()
        if not full.is_relative_to(base):
            raise AppError("مسار المرفق المخزّن غير صالح (يخرج عن مجلد البيانات).")
        return str(full)
    if not store:                                        # رابط/مسار خارجي كما أُدخل
        return file_path
    return str(paths.resolve(storage_config(), store, file_path))


def display_for(kind: str, store: str, file_path: str) -> str:
    """للعرض والتصدير: نفس target_for لكن لا يرفع خطأ (عند تعذر الحساب يعرض المسار النسبي مع اسم المخزن)."""
    try:
        return target_for(kind, store, file_path)
    except AppError:
        return f"[{paths.STORE_LABELS.get(store, store)}] {file_path}"


def target(att) -> str:
    return target_for(getattr(att, "kind", "link") or "link", getattr(att, "store", "") or "", att.file_path)


def display(att) -> str:
    return display_for(getattr(att, "kind", "link") or "link", getattr(att, "store", "") or "", att.file_path)
