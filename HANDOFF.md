# HANDOFF.md — حالة المشروع وملخص الاستلام المستمر

> **آخر تحديث:** 2026-12-25  
> **الفرع النشط:** `main` (`https://github.com/AshramGitHub/Hossam-Web`)  
> **آخر Commit قبل هذا التحديث:** `0fcd637`

---

## 1. نظرة عامة على المشروع
مستودع **نسخة الويب المستقلة** لـ **نظام إدارة ومتابعة المكاتبات والإشارات — سجم القدير** (مفصول بالكامل عن نسخة سطح المكتب الموجودة في `https://github.com/AshramGitHub/Hossam-Desktop`)، ويضم:
- **خادم الويب المحلي / الشبكة الداخلية (Python FastAPI + SQLite v29):** `web/server.py` و`run_web.py` (يدعم `--lan` و `--https`) مع طبقة البيانات والأمان والتقارير في `app/` (بدون أي اعتماد على `PySide6`)، ومشغلات الويندوز (`run_web.bat`, `update_and_run_lan_server.bat`, `update_and_run_lan_https_server.bat`).
- **خادم المعاينة (Node/Express + TypeScript لـ AI Studio):** `server.ts` + `src/server/store.ts` + `src/server/reports.ts` (تخزين JSON محلي في `.data/`).
- **الواجهة الأمامية الموحّدة (100% Offline):** `web/static/index.html`, `web/static/styles.css`, `web/static/app.js` + موارد `app/resources/` (الشعار `logo.png` إلخ).

---

## 2. ما تم إنجازه بالكامل (مرفوع على `main`)
1. **دمج المستودعين ومشغلات التشغيل المحلية ووضع LAN** (`0e09810`, `5e2d686`).
2. **تطابق وظيفي كامل (Phases 1–4 + 94/94 مسار API متطابق بين `web/server.py` و `server.ts`)**:
   - المكاتبات والإشارات (CRUD، جهات متعددة `directed_entity_ids` / `recipient_entity_ids`، القسم، `+` إضافة سريعة لجهة/قسم، المرفقات، الربط المتبادل، الربط بالزيارات والطلعات، سجل التعديلات، الرد الصادر، العروض ومهام الرد، شريط `SeenBar`، التحديد الجماعي "شاهدها القائد"، شرائح الفلاتر النشطة، تخصيص الأعمدة لكل مستخدم `⚙️ الأعمدة`).
   - لوحة المعلومات: مطابقة 100% للديسكتوب بـ **7 تبويبات** (`العرض العام | المكاتبات | الإشارات | الزيارات | طلعات الإبحار | الأفرع | الجهات`)، 4 بطاقات ملونة عريضة، 5 بطاقات «يحتاج انتباهك الآن»، `SeenBar`، فلاتر، وتصدير Excel (`GET /api/dashboard/export-excel`).
   - مركز المتابعة (`PendingPage`): 9 تبويبات بالأعداد (`الكل | الردود | ردود متأخرة | العرض | لم يُسند | التوزيعات | الزيارات | الطلعات | المكتملة`) + فلاتر + تقرير المتابعة PDF/Word.
   - التوزيع الإلكتروني: بطاقات إحصاء قابلة للنقر + بطاقات مجمّعة قابلة للطيّ لكل سجل + جدول + السجل الزمني + التوزيعات الثابتة + Excel.
   - الزيارات وطلعات الإبحار: شرائط التبويبات السريعة بالأعداد + فلاتر مطوية + عدادات دائرية SVG (Odometer Gauges) + اختيار الطاقم داخل النموذج + إحصاءات الطلعات + تقارير الطاقم PDF/Word.
   - الإشعارات: صفحة كاملة (`الكل | جديدة | ردود`).
   - فصل الإدارة إلى 3 صفحات مستقلة في القائمة الجانبية: **النسخ الاحتياطي** (سريعة/مشفرة/أسبوعية/فحص واستعادة/مسارات/جلسات)، **المستخدمون** (مع إعدادات الخط المدمجة)، **سجل التدقيق** (مع التحقق من السلامة وتصدير Excel).
   - استعادة نسخة احتياطية من شاشة أول تشغيل قبل إنشاء مستخدم.
   - الهوية البصرية للديسكتوب: الشريط الجانبي بشعار `logo.png` و«سجم القدير» وزر تسجيل الخروج الذهبي وتذييل الحقوق + الشريط العلوي من سطرين.
3. **التقوية الأمنية الحكومية (`2dde089`)**:
   - HTTPS/TLS محلي ذاتي التوقيع (`--https` + `update_and_run_lan_https_server.bat`).
   - تشفير النسخ الاحتياطية `AES-256-GCM` بامتداد `.csbak` (`PBKDF2 300k`).
   - قفل تسجيل الدخول بعد 5 محاولات فاشلة لمدة 15 دقيقة (HTTP 429).
   - سياسة كلمات مرور قوية (8 أحرف على الأقل: حروف + أرقام).
   - انتهاء الجلسة بالخمول (30 دقيقة) وبحد أقصى 8 ساعات + حظر `?token=` خارج iframe.
   - علامة مائية لردع التسريب (DLP Watermark) في تقارير الطباعة HTML/PDF.
   - سلسلة توقيع HMAC لسجل العمليات (`audit_chain` + `GET /api/audit/verify`).
   - ترويسات أمان صارمة (`CSP`, `Referrer-Policy`, `Permissions-Policy`, `HSTS`).
4. **إصلاح الإغلاق المفاجئ (Access Violation / SIGSEGV أثناء GC) في نسخة سطح المكتب (`a9f544b`)**:
   - فصل علاقة الأبوة الخاطئة بين `_AccountProxy` و`_AccountModel` في `app/ui_scope.py`، وتصحيح `database.LOG_DIR` في `main.py`، وربط `_backup_done` بـ `QueuedConnection` في `app/ui.py`.
5. **توحيد الأمان الحكومي في نسخة سطح المكتب + حماية CSRF على خادمي الويب (`65dfdd2`) + مزامنة AI Studio (`29e9865`)**:
   - قفل تسجيل الدخول (5 محاولات/15 دقيقة)، انتهاء الجلسة بالخمول (30 دقيقة)، النسخ والاستعادة المشفّرة (`.csbak`) في `BackupPage` و`FirstRunDialog`، زر التحقق من `audit_chain` في `AuditPage`، ختم DLP في تقارير المتابعة والطاقم، وحماية CSRF (`Origin`/`Referer`) في `web/server.py` و`server.ts`.
6. **تنظيف وتحديث حزمة الاختبارات القديمة لتوافق سياسة كلمة المرور الجديدة (8+ أحرف + حروف وأرقام)** (`3168be7`):
   - تحديث 11 ملف اختبار كانت تستخدم كلمات مرور قديمة من 7 أحرف (`secret1`/`secret2`/`secret3`) وإصلاح استيراد `Qt` في `tests/test_view_as_account.py`.
7. **فحص حي شامل لنسخة الويب (Step 3) وإصلاحات واجهة UX/RTL** (`93be9f7`):
   - اختبار حي في المتصفح لجميع الصفحات الـ 12 + تبويبات لوحة المعلومات الـ 7 + شاشة أول تشغيل + إنشاء مكاتبة + التحقق من `audit_chain` (صفر أخطاء JS وصفر أخطاء شبكة غير متوقعة).
   - إصلاح تسمية المرفق في نموذج إضافة السجل (`web/static/app.js`) لتوضيح أنه مطلوب عند الإنشاء واختياري عند التعديل فقط.
   - عزل اتجاه مسارات الملفات (`dir="ltr"`) في صفحة النسخ الاحتياطي (`web/static/app.js`) لمنع تشوّه المسار في واجهة RTL.
   - ضبط عرض حقل البحث في شريط الفلاتر (`web/static/styles.css`) لمنع نزول زر `مسح` لسطر منفرد على شاشات 1280px.
8. **تجهيز بناء نسخة الإنتاج المحمولة EXE (Step 4)** (`11caad8`):
   - تحديث `build_exe.bat` لمزامنة `requirements.txt` تلقائياً (`requirements.installed.txt`) وتضمين `--collect-all cryptography` و`--hidden-import app.crypto_utils` لضمان عمل النسخ الاحتياطي المشفر `.csbak` داخل الـ EXE.
   - تحديث `CorrespondenceSystem.spec` بنفس الإعدادات (`collect_all('cryptography')`).
   - إضافة اختبار حماية تلقائي (`test_exe_packaging_includes_cryptography_and_req_sync`) في `tests/test_desktop_gc_stability.py`.
9. **الموجة 1 من خطة التطابق الكامل (المكاتبات والإشارات)** (`7817da2`):
   - إضافة `GET /api/records/{kind}/check-duplicate` في `web/server.py` و`server.ts` + `store.ts`.
   - دعم `code`، `review` (تأكيد الاطلاع n/m)، `task_selection_present`/`response`، وفلتر `response_required` و`directed_entity_id` في كلا الخادمين.
   - استكمال `openRecordForm` في `web/static/app.js` بمهام العرض والرد (`pres_*` / `resp_*`)، الأقسام في التوزيعة (`target_department`)، الكود، تنبيه التكرار التلقائي، منع التاريخ المستقبلي (`max=today`)، سطر تأكيد الاطلاع، وزر `+ إضافة طلعة إبحار جديدة` في تفاصيل السجل، بالإضافة للفتح بالضغط المزدوج (`openRecordAttachments` / `RecordFilesDialog`) على صفوف الجدول.
10. **الموجة 2 من خطة التطابق الكامل (مركز المتابعة + ViewAsBanner + توحيد التوزيعات)** (`95f6fd3`):
    - إضافة `GET /api/followup/export-excel` في `web/server.py` و`server.ts`.
    - إرجاع `view_as` في `/api/followup` و`/api/distribution` وتعطيل التصدير والتقرير والتأكيد تلقائياً أثناء وضع «عرض حساب شخص» في كلا الخادمين.
    - إضافة شريط `ViewAsBanner` (`renderViewAsBannerHtml`) مع زر `إنهاء العرض` في مركز المتابعة والتوزيعات الإلكترونية، وتضمين `renderDistribution` الموحّد داخل تبويب التوزيعات بمركز المتابعة، وتفعيل الضغط المزدوج لفتح المرفق في صفوف المتابعة والمكتملة.
11. **الموجة 3 من خطة التطابق الكامل (الزيارات + طلعات الإبحار + القوائم والطاقم + مجلد النسخ الأسبوعي)** (`f57d42d`):
    - **الزيارات:** إضافة فلاتر `responsible_id` و`branch_id` و`department_id` و`scope` وإصلاح قيم فلتر التقرير (`with`/`without`)، وإضافة «الأقسام» كأهداف ومسؤول تقرير داخل نموذج الزيارة (`openVisitForm`).
    - **طلعات الإبحار:** إضافة فلاتر `person_id` و`report` و`crew` و`data_state` و`date_from`/`date_to`، وحساب وعرض تنبيهات البيانات (`data_warnings`) في بطاقات وتفاصيل الطلعات في كلا الخادمين والواجهة.
    - **إدارة القوائم والطاقم:** إضافة `crew_category` (ضباط/أفراد/درجات أخرى) وإصلاح قيمة `pool` (`main` بدلاً من `office`) ودعم `in_both` وإضافة مسار `GET /api/lookups/{kind}/{item_id}/usage` لعرض السجلات المرتبطة بالعنصر.
    - **النسخ الاحتياطي:** إضافة `auto_backup_dir` في `/api/backup/info` ومسار `PUT /api/backup/auto-dir` مع نموذج تعديل المسار في `renderBackupPage`.
12. **الموجة 4 من خطة التطابق الكامل (التطابق الأمني الكامل في خادم AI Studio `server.ts` و`src/server/*`)** (`ced6832`):
    - تنفيذ تشفير وفك تشفير `.csbak` بـ `AES-256-GCM` + `PBKDF2-SHA256 (300k)` (`CSBAK1`) في `src/server/store.ts` بـ `node:crypto` (متوافق بايت-ببايت مع `app/crypto_utils.py` وتم اختباره بالتشفير المتبادل Python ↔ Node.js).
    - تنفيذ سلسلة توقيع `HMAC-SHA256` حقيقية لسجل التدقيق (`audit_chain`) وربط `GET /api/audit/verify` بـ `store.verifyAuditChain()`.
    - إضافة العلامة المائية `.dlp-watermark` وختم `.dlp-stamp` لتقارير المتابعة والطاقم (HTML/PDF/Word) في `src/server/reports.ts`.
13. **الموجتان 5 و6 (الطباعة + تنبيه الخمول + التحديث الذكي + اختبارات الاعتماد النهائية)**:
    - إضافة أنماط الطباعة الشاملة `@media print` وتجاوب الشاشات الصغيرة (`max-width: 900px`) في `web/static/styles.css`.
    - إضافة نافذة تنبيه خمول الجلسة (عند 28 دقيقة مع زر متابعة الجلسة/تسجيل الخروج)، والتحديث التلقائي الذكي كل 45 ثانية مع حفظ موضع التمرير وإيقافه عند فتح النوافذ أو الكتابة، واختصارات لوحة المفاتيح (`Esc` لإغلاق النوافذ، `/` للتركيز في البحث) في `web/static/app.js`.
    - إضافة اختبار الاعتماد الشامل `test_13_waves_1_to_5_full_parity` في `tests/test_web_localhost.py`.

14. **فصل نسخة الويب بالكامل عن نسخة سطح المكتب**:
    - تم نقل نسخة سطح المكتب المستقلة (PySide6 + `main.py` + `app/ui*.py` + `build_exe.bat` + اختبارات الديسكتوب) إلى مستودعها المستقل `https://github.com/AshramGitHub/Hossam-Desktop`.
    - تم تنظيف هذا المستودع (`AshramGitHub/Hossam-Web`) ليكون **ويب فقط**: إزالة `main.py`, `run.bat`, `update_and_run_desktop.bat`, `build_exe.bat`, `CorrespondenceSystem.spec`, `create_shortcut.*`, `PORTABLE_README.txt`, `installer.iss`, `launch_silent.vbs`, `app/ui*.py`, `app/flowmath.py`، اختبارات الديسكتوب الـ 55، وإزالة `PySide6-Essentials` من `requirements.txt`.

---

## 3. حالة الاختبارات الحالية
- `node --check web/static/app.js` ✅
- `npm run lint` (`tsc --noEmit`) ✅
- تطابق مسارات API بين `web/server.py` و `server.ts`: **97 / 97** (`Diff: 0`) ✅
- اختبارات الويب والأمان (`tests.test_web_localhost`, `tests.test_security_hardening`): **22 / 22 ناجحة** ✅

---

## 4. الخطوة التالية (المرحلة القادمة)
- **المستودعان الآن مفصولان ونظيفان 100%:**
  - **الديسكتوب:** `AshramGitHub/Hossam-Desktop`
  - **الويب:** `AshramGitHub/Hossam-Web`
- على جهاز المستخدم: تشغيل `git pull` أو `update_and_run_lan_https_server.bat` داخل مجلد الويب لحذف ملفات الديسكتوب القديمة تلقائياً بدون المساس بمجلد `data/`.

---

## 5. ملاحظة للوكيل القادم
> **تذكّر تحديث هذا الملف (`HANDOFF.md`) في نهاية كل مهمة قبل عمل `git push`!**
