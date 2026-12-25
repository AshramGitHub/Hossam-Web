"""الوقت الحالي بالتوقيت المحلي المضبوط (الافتراضي: القاهرة). كل الأوقات تُخزَّن بدون منطقة زمنية (توقيت محلي موحّد).
يمكن تغيير المنطقة من ملف data/settings.json  مثال: {"timezone": "Africa/Cairo"}"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path

DEFAULT_TZ = "Africa/Cairo"
_tz = None
_loaded = False


def configure(settings_path: Path) -> None:
    """يقرأ المنطقة الزمنية من ملف الإعدادات (لو غير موجود يُنشأ بالقيمة الافتراضية). يتجاهل أي خطأ ويستعمل توقيت الجهاز."""
    global _tz, _loaded
    _loaded = True
    name = DEFAULT_TZ
    try:
        if settings_path.exists():
            name = json.loads(settings_path.read_text(encoding="utf-8")).get("timezone", DEFAULT_TZ)
        else:
            settings_path.write_text(json.dumps({"timezone": DEFAULT_TZ}, ensure_ascii=False, indent=2), encoding="utf-8")
        from zoneinfo import ZoneInfo
        _tz = ZoneInfo(name)
    except Exception:
        logging.getLogger(__name__).warning("تعذّر ضبط المنطقة الزمنية %s، سيُستخدم توقيت الجهاز.", name)
        _tz = None


def now() -> datetime:
    """الوقت الآن (بدون tzinfo) بتوقيت المنطقة المضبوطة."""
    if _tz is None:
        return datetime.now()
    return datetime.now(_tz).replace(tzinfo=None)
