"""أداة ترحيل مسارات المرفقات القديمة إلى (مخزن + مسار نسبي) داخل قاعدة البيانات. لا تعمل تلقائيًا أبدًا.

التشغيل (أغلق البرنامج أولًا وشغّل البرنامج مرة واحدة قبلها ليُرحَّل المخطط إلى 16):
    python -m app.relink_attachments            # تجريبي: تقرير فقط، لا يغيّر شيئًا
    python -m app.relink_attachments --apply    # ينفّذ بعد نسخة احتياطية للقاعدة، في معاملة واحدة

القواعد:
- لا تنقل ولا تحذف ولا تعدّل أي ملف. تغيّر فقط عمودي store وfile_path في صفوف kind='link' التي store فيها فارغ.
- يُرحَّل الصف فقط بدليل موثوق: (أ) مساره الكامل داخل مجلد تخزين حالي في storage.json، أو
  (ب) يبدأ بجذر قديم مصرَّح به في legacy_roots **و** الملف موجود فعلًا في المكان الجديد. لا مطابقة باسم الملف.
- الباقي (روابط إنترنت، مسارات خارجية، جذر غير مصرَّح، ملف غير موجود، التباس) يُترك كما هو ويُكتب سببه في التقرير.
- آمنة عند إعادة التشغيل: الصفوف المرحَّلة (store غير فارغ) لا تُمَس مرة أخرى.
- التقرير ملف CSV محلي فيه المسارات المخزنة (لا تشاركه خارجيًا بدون حذف عمود المسار)."""
from __future__ import annotations

import argparse
import csv
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from . import migrations, paths
from .security import AppError

TABLES = (("attachments", "correspondence_id", "مكاتبة"), ("signal_attachments", "signal_id", "إشارة"))
REPORT_COLUMNS = ["الوحدة", "رقم المرفق", "رقم السجل", "الحالة", "السبب", "المسار المخزّن", "المخزن الجديد", "المسار النسبي الجديد"]


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}


def _exists(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def _decide(cfg: paths.StorageConfig, link: str) -> tuple[tuple[str, str] | None, str]:
    """(المخزن, النسبي) أو None مع السبب."""
    link = (link or "").strip()
    if not paths.is_absolute_path(link):
        return None, "رابط إنترنت أو مسار غير كامل (يبقى كما هو)"
    hit = paths.classify(cfg, link)
    if hit:
        return hit, "المسار داخل مجلد التخزين الحالي"
    hit = paths.classify_legacy(cfg, link)
    if hit:
        try:
            target = paths.resolve(cfg, *hit)
        except AppError:
            return None, "المسار النسبي الناتج غير صالح"
        if _exists(target):
            return hit, "يبدأ بجذر قديم مصرَّح به والملف موجود في المكان الجديد"
        return None, "الملف غير موجود في المكان الجديد (لم يُرحَّل)"
    return None, "خارج مجلدي التخزين والجذور القديمة المصرَّح بها، أو التباس بين المخزنين (لم يُغيَّر)"


def run(db_path, cfg: paths.StorageConfig, apply: bool = False, backup_dir=None, report_path=None) -> dict:
    """يحلّل مرفقات القاعدة ويرحّل الموثوق منها لو apply. يرجع ملخصًا: changed / skipped / backup / report / rows."""
    db_path = Path(db_path)
    if not db_path.exists():
        raise AppError("ملف قاعدة البيانات غير موجود.")
    if apply and backup_dir is None:
        raise AppError("حدّد مجلد النسخة الاحتياطية قبل التنفيذ.")
    if apply:
        conn = sqlite3.connect(db_path, isolation_level=None, timeout=30)
    else:
        conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    rows: list[dict] = []
    changes: list[tuple[str, int, str, str, str]] = []        # (الجدول, id, المسار القديم, المخزن, النسبي)
    backup = None
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version != migrations.LATEST:
            raise AppError(f"إصدار القاعدة {version} وليس {migrations.LATEST}. شغّل البرنامج مرة واحدة ليُرحَّل المخطط ثم أعد المحاولة.")
        for table, fk, label in TABLES:
            if "store" not in _columns(conn, table):
                raise AppError(f"الجدول {table} بلا عمود store. شغّل البرنامج مرة واحدة ليُرحَّل المخطط.")
            for att_id, rec_id, file_path in conn.execute(
                    f'SELECT id, {fk}, file_path FROM "{table}" WHERE kind = \'link\' AND store = \'\' ORDER BY id').fetchall():
                hit, reason = _decide(cfg, file_path)
                row = {"الوحدة": label, "رقم المرفق": att_id, "رقم السجل": rec_id, "الحالة": "لم يُرحَّل", "السبب": reason,
                       "المسار المخزّن": file_path, "المخزن الجديد": "", "المسار النسبي الجديد": ""}
                if hit:
                    row.update({"الحالة": "تم" if apply else "سيتم", "المخزن الجديد": hit[0], "المسار النسبي الجديد": hit[1]})
                    changes.append((table, att_id, file_path, hit[0], hit[1]))
                rows.append(row)
        if apply and changes:
            backup = migrations.unique_dir(Path(backup_dir), "pre_relink_attachments")
            migrations.backup_database(db_path, backup)                  # نسخة متسقة مع فحص سلامة، قبل أي تغيير
            try:
                conn.execute("BEGIN")
                for table, att_id, old_path, store, rel in changes:
                    cur = conn.execute(f'UPDATE "{table}" SET store = ?, file_path = ? WHERE id = ? AND store = \'\' AND file_path = ?',
                                       (store, rel, att_id, old_path))
                    if cur.rowcount != 1:
                        raise AppError("تغيّر أحد المرفقات أثناء الترحيل. لم يتغير شيء، أغلق البرنامج وأعد المحاولة.")
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
    finally:
        conn.close()
    report = None
    if report_path:
        report = Path(report_path)
        report.parent.mkdir(parents=True, exist_ok=True)
        with open(report, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=REPORT_COLUMNS)
            w.writeheader()
            w.writerows(rows)
    return {"applied": apply, "changed": len(changes), "skipped": len(rows) - len(changes), "backup": backup,
            "report": report, "rows": rows}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="ترحيل مسارات المرفقات القديمة إلى مسارات نسبية (تجريبي افتراضيًا).")
    ap.add_argument("--apply", action="store_true", help="نفّذ التغييرات (الافتراضي: تقرير فقط)")
    ap.add_argument("--db", help="مسار قاعدة البيانات (الافتراضي: data/correspondence.db)")
    ap.add_argument("--config", help="مسار storage.json (الافتراضي: بجانب البرنامج)")
    ap.add_argument("--report", help="مسار تقرير CSV (الافتراضي: data/exports)")
    args = ap.parse_args(argv)
    from .database import BACKUP_DIR, DB_PATH, EXPORT_DIR, STORAGE_CONFIG_PATH      # استيراد متأخر حتى تعمل run بدون SQLAlchemy
    try:
        cfg = paths.load_config(args.config or STORAGE_CONFIG_PATH)
        report = args.report or (EXPORT_DIR / f"relink_attachments_{datetime.now():%Y%m%d_%H%M%S}.csv")
        result = run(args.db or DB_PATH, cfg, apply=args.apply, backup_dir=BACKUP_DIR, report_path=report)
    except AppError as e:
        print(f"توقّفت الأداة ولم يتغير شيء: {e}")
        return 1
    print(("تم التنفيذ" if result["applied"] else "تجريبي (لم يتغير شيء)") + f": مرحَّل {result['changed']} ، متروك {result['skipped']}.")
    if result["backup"]:
        print(f"نسخة القاعدة قبل التغيير: {result['backup']}")
    print(f"التقرير: {result['report']}")
    if not result["applied"] and result["changed"]:
        print("للتنفيذ أعد التشغيل مع --apply (بعد إغلاق البرنامج).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
