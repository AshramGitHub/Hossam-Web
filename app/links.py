"""التحقق من روابط المرفقات (مسارات سيرفر/شبكة أو روابط إنترنت). بدون أي مكتبات خارجية."""
from __future__ import annotations

import os
import re
from pathlib import Path

from .security import AppError

MAX_LINK_LEN = 500
_URL = re.compile(r"^https?://\S+$", re.IGNORECASE)
_UNC = re.compile(r"^\\\\[^\\/:*?\"<>|\s][^\"<>|]*$")           # \\server\share\file.pdf
_DRIVE = re.compile(r"^[A-Za-z]:[\\/][^\"<>|]*$")                # Z:\folder\file.pdf
_POSIX = re.compile(r"^/[^\"<>|\x00]+$")                         # /path/to/file.pdf (Linux/macOS)

# امتدادات الملفات المسموح بحفظها وفتحها كمرفقات (منع التنفيذيات والسكربتات مثل exe/bat/ps1/vbs/lnk)
ALLOWED_EXTENSIONS: frozenset[str] = frozenset({
    ".pdf",
    ".doc", ".docx", ".rtf", ".odt",
    ".xls", ".xlsx", ".csv", ".ods",
    ".ppt", ".pptx", ".odp",
    ".txt", ".md",
    ".png", ".jpg", ".jpeg", ".bmp", ".gif", ".tif", ".tiff", ".webp",
    ".zip", ".rar", ".7z",
    ".msg", ".eml",
})


def clean_link(raw: str) -> str:
    """يشيل المسافات وعلامات الاقتباس المحيطة (ويندوز بيضيفها عند «نسخ كمسار»). لا يغيّر أي شيء آخر."""
    return (raw or "").strip().strip('"').strip()


def _check_extension(path_str: str, require_ext: bool = False) -> None:
    ext = os.path.splitext(path_str.rstrip("\\/"))[1].lower()
    if not ext:
        if require_ext:
            raise AppError("نوع الملف غير مسموح بفتحه لأسباب أمنية (ملف بدون امتداد معروف).")
        return
    if ext not in ALLOWED_EXTENSIONS:
        raise AppError(f"نوع الملف ({ext}) غير مسموح به لأسباب أمنية. الأنواع المسموحة: PDF، مستندات Office، صور، نصوص، وأرشيفات.")


def validate_link(raw: str) -> str:
    link = clean_link(raw)
    if not link:
        raise AppError("اكتب رابط المرفق.")
    if len(link) > MAX_LINK_LEN:
        raise AppError(f"الرابط أطول من {MAX_LINK_LEN} حرفًا.")
    if link.lower().startswith("file://"):
        raise AppError("روابط file:// غير مسموح بها لأسباب أمنية؛ استخدم المسار المباشر للملف.")
    is_posix_ok = os.name != "nt" and bool(_POSIX.match(link))
    is_rel_ok = link.startswith(("./", "../", ".\\", "..\\")) and not any(ch in link for ch in '"<>|')
    if not (_URL.match(link) or _UNC.match(link) or _DRIVE.match(link) or is_posix_ok or is_rel_ok):
        raise AppError("الرابط غير صحيح. أمثلة مقبولة:\n"
                       "\\\\server\\share\\ملف.pdf\nZ:\\المكاتبات\\ملف.pdf\n..\\المرفقات\\ملف.pdf\nhttps://server/ملف.pdf")
    if not _URL.match(link):
        _check_extension(link, require_ext=False)
    return link


def check_safe_launch(target: str) -> None:
    """فحص أمني قبل فتح أي مرفق أو رابط (حتى للروابط المخزّنة قديمًا في قاعدة البيانات)."""
    t = (target or "").strip()
    if not t:
        raise AppError("مسار المرفق فارغ.")
    if t.lower().startswith("file://"):
        raise AppError("فتح روابط file:// محظور لأسباب أمنية.")
    if _URL.match(t):
        return
    try:
        is_dir = Path(t).is_dir()
    except OSError:
        is_dir = False
    if not is_dir:
        _check_extension(t, require_ext=True)


def is_url(link: str) -> bool:
    return bool(_URL.match(link.strip()))
