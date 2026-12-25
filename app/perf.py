"""قياس البطء: أي عملية تأخذ أكثر من نصف ثانية تُسجَّل في ملف السجل (logs/application_<المستخدم>.log) باسم «بطء:»
لنعرف على السيرفر أي صفحة أو عملية هي البطيئة بدل التخمين."""
from __future__ import annotations

import logging
import time
from contextlib import contextmanager

log = logging.getLogger("perf")
SLOW_SECONDS = 0.5


@contextmanager
def measure(label: str, threshold: float = SLOW_SECONDS):
    start = time.perf_counter()
    try:
        yield
    finally:
        took = time.perf_counter() - start
        if took >= threshold:
            log.warning("بطء: %s أخذ %.2f ثانية", label, took)
