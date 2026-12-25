# PROJECT_HANDOFF — CorrespondenceSystem
**المشروع:** برنامج عربي RTL لإدارة المكاتبات والإشارات (Python/PySide6/SQLAlchemy/SQLite). التفاصيل الكاملة في `CLAUDE.md`.
**المنفّذ:** المراحل 1–8 (انظر CLAUDE.md) + **المرحلة 9 ✔ (الإشعارات + النسخة السريعة ZIP والاستعادة الآمنة) + المرحلة 10 ✔ (النظام الموحّد للجداول + مراجعة الترتيب + فهارس v29) + حزمة إصلاحات الأمان والاستقرار والتغليف ✔**. **LATEST = 29** (أي ترحيل جديد = 30).
**الحالية:** اكتملت خطة التطوير والإصلاح الكاملة (الخطوات 1–4):
- **الأمان:** قائمة امتدادات مسموحة وحظر `file://` (`links.py`/`services.py`/`voyages.py`)، تعقيم `Formula Injection` في Excel/CSV (`textutil.py`/`reports.py`/`services.py`)، حماية `Path Traversal` للمرفقات القديمة (`attachment_store.py`)، وتقييد `export_audit` بـ `view_audit`.
- **المرحلة 9 (الإشعارات والنسخة السريعة والاستعادة):** تصفير عدادات غير المقروء بدقة لكل حساب وإزالة «Seen by CO / شاهدها القائد» من الإشعارات (`services.py`/`ui_dashboard.py`)؛ تحويل النسخة السريعة إلى `ZIP` موثّق (`quick_backup`) مع `storage.json` وكتابة ذرّية وتشديد `inspect_backup_archive`؛ تأمين `restore_from_archive` و`restore_backup` بـ `db_lock()` وحذف `-wal`/`-shm` وفحص الجلسات؛ إصلاح تسريب إشارات `BUS.changed` وذاكرة النوافذ الحوارية (`exec_dialog`) ونقل النسخ التلقائي وقت التشغيل لخيط خلفي؛ تثبيت `requirements.txt`.
- **المرحلة 10 (الجداول والترتيب والفهارس):** وحدة موحّدة `app/ui_table.py` (عرض/ترتيب/فرز حسب النوع/حفظ لكل مستخدم) مطبّقة على الجداول الرئيسية مع ترقية `ListPage` لحفظ ترتيب الأعمدة والفرز؛ ترتيب الأقسام في الفلاتر حسب `Branch.sort_order`؛ ترحيل `v29` بـ 17 فهرس أداء ومطابقة `ix_presentations_target`؛ جعل `LoginDialog`/`FirstRunDialog` متجاوبين؛ وتخفيف `PendingPage.refresh()` و`MainWindow.refresh_all()`.
- **التنظيف والتغليف:** توحيد `viewscope` في `follow_report.collect` و`confirm_distribution` و`services.logout`؛ إصلاح `tests/ui_smoke_check.py` و`build_exe.bat` (`QtPrintSupport` وعدم نسخ `*.md` الداخلية) و`installer.iss` (`AppId` و`CloseApplications=yes`).
- **اختبارات جديدة:** `tests/test_security_hardening.py`، `tests/test_phase9_notifications_backup.py`، `tests/test_phase10_tables_ordering.py`.
**الخطوة التالية:** تشغيل حزمة الاختبارات الكاملة على جهاز يحتوي على `pip install -r requirements.txt` (`py -m unittest discover -s tests -v`) ثم بناء نسخة الإنتاج عبر `build_exe.bat`.
**الملفات المهمة:** `app/services.py` (save/_check_not_future)، `app/ui.py` (FilterPanel، ListPage، CorrespondenceDialog)، `app/ui_visits.py`، `app/ui_voyages.py`، `app/ui_distribution.py`، `app/voyages.py`، `app/visits.py`.
**قرارات:** منع المستقبل للمكاتبات والإشارات فقط (تأكيد المالك)؛ الزيارات والطلعات القادمة مسموحة؛ فحص التاريخ للقيمة الجديدة/المتغيّرة فقط؛ سجلات قديمة بتواريخ مستقبلية (4 مكاتبات + 3 إشارات) تُترك.
**الاختبارات:** `tests.test_stage6_filters_dates` 10/10؛ 199 اختبارًا مرتبطًا: الفاشل واحد قديم (`test_stage3_account` يفشل على الأصل). الاختبارات الكاملة وuiالمرئية لم تُشغَّل بعد (المرحلة 9).
**المرحلة 7:** بطاقة الطلعة بلا أسماء (ملخص أعداد فقط)، عدّادات الصفحة (عدد/ساعات/أميال) للنتائج المفلترة (`voyages.summarize`)، حذف الرسوم الشهرية من الإحصائيات. اختبارات: `tests.test_stage7_voyage_cards` 6/6؛ أخطاء قديمة في `test_phase3_services` (5) تفشل على الأصل.
**المرحلة 8:** ترحيل 25 (عمودان NULL على visits)، العمل الإضافي هدفًا للزيارة، مسؤول تقرير النجاح من جهات الزيارة، تنبيه «انتهت بلا تقرير» لحسابات الجهة ضمن نطاق العرض ويختفي بعد التقرير، تفاصيل في CLAUDE.md. اختبارات: `tests.test_stage8_visit_reports` 7/7.
**أخطاء قديمة تفشل على الأصل أيضًا:** `test_stage3_account` (1)، `test_phase3_services` (5)، `test_phase6_followup` (1).
**تنبيه بيانات:** 4 مكاتبات و3 إشارات قديمة بتواريخ مستقبلية (حتى 2041) لم تُعدَّل.
**تعديل الشريط العلوي (واجهة فقط، بعد المرحلة 8):** `app/ui_account_bar.py` + `MainWindow` (انظر CLAUDE.md)؛ `tests.test_topbar_design` 7/7. بانتظار مراجعة المستخدم للشكل.
**المرحلة 9 ✔:** 614 اختبارًا، لا فشل جديد مقارنة بالأصل (24 فشلًا قديمًا فقط، مفصّلة في CLAUDE.md)؛ جُرّبت نسخة من القاعدة الفعلية (24→25) وكل الصفحات تعمل.
**إضافة «عرض حساب شخص 👤» (للمدير، قراءة فقط):** `viewscope` (`_VIEW_AS` في الذاكرة) + `honor_view_as` في مركز المتابعة والتوزيعات + `ui_scope.py`؛ بلا ترحيل. اختبارات: `tests.test_view_as_account` 15/15.
**الخطوة التالية:** لا شيء معلّق؛ انتظار ملاحظات المستخدم أو مهام جديدة (ترحيل جديد = 30).

---

## المستودع الموحّد (Single Source of Truth — `Hossam-app-web`)

- **المصدر الوحيد للعمل (`https://github.com/AshramGitHub/Hossam-app-web`، فرع `main`):**
  تم دمج مستودعي `Hossam-app` و`Hossam-app-web` في مستودع واحد يضم النسخ الثلاث بدون تكرار في ملفات الواجهة أو الموارد:
  1. **نسخة سطح المكتب (`main.py` + `app/` + `run.bat` + `build_exe.bat`):** Python + PySide6 + SQLAlchemy + SQLite (`LATEST = 29`) — المصدر الرسمي للبيانات، التريجرز (`LOG_NO_UPDATE_SQL` / `DIST_EVENTS_NO_UPDATE_SQL`)، البحث العربي (`ar_norm`/`ar_nat`)، وتشفير كلمات المرور (`pbkdf2_sha256`).
  2. **نسخة الويب المحلية بدون إنترنت (`web/server.py` + `run_web.py` + `run_web.bat`):** FastAPI + Uvicorn حصراً على `http://127.0.0.1:8000` بدون إنترنت 100%، تعيد استخدام طبقة المنطق وقاعدة البيانات SQLite v29 في `app/` مباشرةً، وتدعم كلاً من الكوكيز و`X-Session-Token`.
  3. **نسخة Node / AI Studio (`server.ts` + `src/server/` + `package.json`):** تعمل بـ `npm run dev` / `node server.ts` وتقرأ نفس ملفات الواجهة الموحّدة (`web/static/`) ونفس الموارد (`app/resources/`) مباشرةً (بدون نسخ مكررة في `public/`).
- **مصدر الواجهة والموارد الموحّد:**
  - الواجهة الأمامية: `web/static/` (`index.html`, `app.js`, `styles.css`) — مشتركة بين FastAPI وExpress، وخالية 100% من أي روابط CDN خارجية.
  - الموارد والخطوط: `app/resources/` (بما فيها `fonts/Cairo.ttf`).
- **قبل أي تعديل جديد:**
  - اختبارات Python: `python -m unittest tests.test_web_localhost tests.test_security_hardening tests.test_phase9_notifications_backup tests.test_phase10_tables_ordering -v`
  - فحص Node/TypeScript: `npm run lint` وتشغيل `node server.ts`
  - التأكد من عدم إضافة `data/` أو `.data/` أو `logs/` أو `storage.json` إلى Git.
