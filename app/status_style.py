"""قاعدة ألوان حالتي «الرد» و«الاطلاع» (دوال نقية بلا واجهة، سهلة الاختبار).
- الرد: أحمر حتى يتم الرد، ثم أخضر الإنجاز. «لا تحتاج رد» رمادي.
- الاطلاع: أحمر حتى يُؤكَّد الاطلاع، ثم أخضر الإنجاز. ينطبق على Seen by CO (الجديدة = أحمر) وعلى تأكيد اطلاع التوزيع الإلكتروني.
- حالتان منفصلتان: الرد ≠ الاطلاع، وفتح المرفق وحده ليس تأكيد اطلاع (يبقى أحمر).
- نصوص الحالات ومعانيها كما هي؛ اللون وحده يتبع القاعدة، ويُعرض النص بجانبه دائمًا (لا اعتماد على اللون وحده).
الألوان هي ألوان الواجهة الحالية: أحمر workflow.OVERDUE وأخضر الجداول وأزرق/رمادي القوائم."""
from __future__ import annotations

from . import dist_rules

RED, GREEN, GRAY = "#c62828", "#15803d", "#64748b"


def response_color(required: bool, done: bool) -> str:
    """لون حالة الرد: لا تحتاج رد = رمادي، تم الرد = أخضر، وغير ذلك (بانتظار، يقترب موعده، متأخر، بلا موعد) = أحمر حتى الرد."""
    if not required:
        return GRAY
    return GREEN if done else RED


def seen_color(seen: bool) -> str:
    """لون Seen by CO: أحمر لغير المشاهدة (الجديدة) حتى يشاهدها القائد، ثم أخضر."""
    return GREEN if seen else RED


def review_color(state: str) -> str:
    """لون حالة تأكيد اطلاع هدف توزيعة إلكترونية: أخضر عند تأكيد الاطلاع فقط؛ لم يُطّلع عليها وفُتح مرفقها ولم يُؤكَّد = أحمر."""
    return GREEN if state == dist_rules.CONFIRMED else RED


def review_summary(confirmed: int, total: int) -> tuple[str, str]:
    """نص ولون ملخص تأكيد الاطلاع على كل أهداف التوزيعة الإلكترونية لسجل: ("", رمادي) لو لا توزيع إلكتروني."""
    if total <= 0:
        return "", GRAY
    if confirmed >= total:
        return f"✔ تم تأكيد الاطلاع ({confirmed}/{total})", GREEN
    if confirmed == 0:
        return f"⏳ لم يُؤكَّد الاطلاع ({confirmed}/{total})", RED
    return f"⏳ تأكيد الاطلاع جزئي ({confirmed}/{total})", RED
