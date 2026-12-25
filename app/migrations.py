"""ترحيل قاعدة البيانات بأمان: نسخة احتياطية موثّقة قبل أي تعديل، وتراجع كامل عند الفشل.
تعتمد على sqlite3 فقط، وتعمل قبل استخدام SQLAlchemy."""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime
from pathlib import Path

from .security import AppError

log = logging.getLogger(__name__)

LATEST = 30

# رقم النسخة -> أوامر الترحيل (كلها IF NOT EXISTS حتى لا تضر لو تكررت)
# سجل أحداث التوزيع الإلكتروني للإضافة فقط: يمنع تعديل أي حدث بعد تسجيله (لا تزوير لمن أكد أو متى). يُنشأ هنا وعند إنشاء الجدول لأول مرة.
DIST_EVENTS_NO_UPDATE_SQL = ("CREATE TRIGGER trg_distribution_events_no_update BEFORE UPDATE ON distribution_events "
                             "BEGIN SELECT RAISE(ABORT, 'سجل التوزيعات الإلكترونية للإضافة فقط ولا يُعدَّل'); END")
LOG_NO_UPDATE_SQL = ("CREATE TRIGGER trg_record_target_log_no_update BEFORE UPDATE ON record_target_log "
                     "BEGIN SELECT RAISE(ABORT, 'سجل تعديلات التوزيعة للإضافة فقط ولا يُعدَّل'); END")


STEPS: dict[int, list[str]] = {
    1: [],  # النسخة الأولى = الشكل الأصلي للبرنامج (بدون تغيير)
    2: [
        """CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username VARCHAR(60) NOT NULL,
            full_name VARCHAR(120) NOT NULL DEFAULT '',
            password_hash VARCHAR(300) NOT NULL,
            role VARCHAR(20) NOT NULL,
            is_active BOOLEAN NOT NULL DEFAULT 1,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            last_login DATETIME)""",
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_users_username ON users (username)",
        """CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
            user_id INTEGER,
            username VARCHAR(60) NOT NULL DEFAULT '',
            action VARCHAR(40) NOT NULL,
            entity VARCHAR(40) NOT NULL DEFAULT '',
            entity_id INTEGER,
            details TEXT NOT NULL DEFAULT '')""",
        "CREATE INDEX IF NOT EXISTS ix_audit_log_timestamp ON audit_log (timestamp)",
        "CREATE INDEX IF NOT EXISTS ix_audit_log_action ON audit_log (action)",
    ],
    3: [
        # قوائم الجهات والأفرع والأقسام والأشخاص (تعطيل بدل الحذف)
        """CREATE TABLE IF NOT EXISTS entities (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name VARCHAR(200) NOT NULL,
            is_active BOOLEAN NOT NULL DEFAULT 1, created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_entities_name ON entities (name)",
        """CREATE TABLE IF NOT EXISTS branches (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name VARCHAR(200) NOT NULL,
            is_active BOOLEAN NOT NULL DEFAULT 1, created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_branches_name ON branches (name)",
        """CREATE TABLE IF NOT EXISTS departments (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name VARCHAR(200) NOT NULL,
            is_active BOOLEAN NOT NULL DEFAULT 1, created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_departments_name ON departments (name)",
        """CREATE TABLE IF NOT EXISTS persons (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name VARCHAR(200) NOT NULL,
            branch_id INTEGER, department_id INTEGER,
            is_active BOOLEAN NOT NULL DEFAULT 1, created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_persons_name ON persons (name)",
        # حقول جديدة في المكاتبات
        "ALTER TABLE correspondence ADD COLUMN department_id INTEGER",
        "ALTER TABLE correspondence ADD COLUMN origin_entity_id INTEGER",
        "ALTER TABLE correspondence ADD COLUMN recipient_entity_id INTEGER",
        "ALTER TABLE correspondence ADD COLUMN receiving_entity_id INTEGER",
        "ALTER TABLE correspondence ADD COLUMN is_copy BOOLEAN NOT NULL DEFAULT 0",
        "ALTER TABLE correspondence ADD COLUMN received_at DATETIME",
        "CREATE INDEX IF NOT EXISTS ix_correspondence_department_id ON correspondence (department_id)",
        "CREATE INDEX IF NOT EXISTS ix_correspondence_origin_entity_id ON correspondence (origin_entity_id)",
        "CREATE INDEX IF NOT EXISTS ix_correspondence_recipient_entity_id ON correspondence (recipient_entity_id)",
        # المرفقات: file = ملف منسوخ قديم (يبقى كما هو)، link = رابط خارجي
        "ALTER TABLE attachments ADD COLUMN kind VARCHAR(10) NOT NULL DEFAULT 'file'",
        "ALTER TABLE attachments ADD COLUMN description VARCHAR(500) NOT NULL DEFAULT ''",
        # تعبئة القوائم من البيانات القديمة (القيم النصية القديمة تبقى كما هي دون تغيير)
        "INSERT OR IGNORE INTO departments (name) SELECT DISTINCT TRIM(value) FROM options WHERE kind='department' AND TRIM(value) <> ''",
        "INSERT OR IGNORE INTO departments (name) SELECT DISTINCT TRIM(department) FROM correspondence WHERE department IS NOT NULL AND TRIM(department) <> ''",
        "INSERT OR IGNORE INTO entities (name) SELECT DISTINCT TRIM(value) FROM options WHERE kind='party' AND TRIM(value) <> ''",
        "INSERT OR IGNORE INTO entities (name) SELECT DISTINCT TRIM(party) FROM correspondence WHERE party IS NOT NULL AND TRIM(party) <> ''",
        "UPDATE correspondence SET department_id = (SELECT id FROM departments WHERE name = TRIM(correspondence.department)) WHERE department IS NOT NULL AND TRIM(department) <> ''",
        "UPDATE correspondence SET origin_entity_id = (SELECT id FROM entities WHERE name = TRIM(correspondence.party)) WHERE type = 'وارد' AND party IS NOT NULL AND TRIM(party) <> ''",
        "UPDATE correspondence SET recipient_entity_id = (SELECT id FROM entities WHERE name = TRIM(correspondence.party)) WHERE type = 'صادر' AND party IS NOT NULL AND TRIM(party) <> ''",
    ],
    4: [
        # وحدة الإشارات (جداول منفصلة عن المكاتبات)
        """CREATE TABLE IF NOT EXISTS signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT, type VARCHAR(10) NOT NULL, number VARCHAR(50) NOT NULL,
            code VARCHAR(50) NOT NULL DEFAULT '', date DATE NOT NULL, title VARCHAR(300) NOT NULL,
            subject TEXT NOT NULL DEFAULT '', department VARCHAR(120) NOT NULL DEFAULT '',
            party VARCHAR(200) NOT NULL DEFAULT '', status VARCHAR(30) NOT NULL DEFAULT 'جديدة',
            importance VARCHAR(30) NOT NULL DEFAULT 'عادية', confidentiality VARCHAR(30) NOT NULL DEFAULT 'عادية',
            employee VARCHAR(120) NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
            department_id INTEGER, origin_entity_id INTEGER, recipient_entity_id INTEGER, receiving_entity_id INTEGER,
            is_copy BOOLEAN NOT NULL DEFAULT 0, received_at DATETIME, is_deleted BOOLEAN NOT NULL DEFAULT 0,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
        "CREATE INDEX IF NOT EXISTS ix_signals_type ON signals (type)",
        "CREATE INDEX IF NOT EXISTS ix_signals_number ON signals (number)",
        "CREATE INDEX IF NOT EXISTS ix_signals_date ON signals (date)",
        "CREATE INDEX IF NOT EXISTS ix_signals_status ON signals (status)",
        "CREATE INDEX IF NOT EXISTS ix_signals_is_deleted ON signals (is_deleted)",
        "CREATE INDEX IF NOT EXISTS ix_signals_department_id ON signals (department_id)",
        """CREATE TABLE IF NOT EXISTS signal_attachments (
            id INTEGER PRIMARY KEY AUTOINCREMENT, signal_id INTEGER NOT NULL REFERENCES signals (id),
            file_name VARCHAR(300) NOT NULL, file_path VARCHAR(500) NOT NULL,
            kind VARCHAR(10) NOT NULL DEFAULT 'link', description VARCHAR(500) NOT NULL DEFAULT '',
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)""",
        "CREATE INDEX IF NOT EXISTS ix_signal_attachments_signal_id ON signal_attachments (signal_id)",
        # ربط الوارد بالصادر (يشمل المكاتبات والإشارات)
        """CREATE TABLE IF NOT EXISTS record_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT, kind VARCHAR(20) NOT NULL,
            incoming_id INTEGER NOT NULL, outgoing_id INTEGER NOT NULL,
            created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, created_by VARCHAR(60) NOT NULL DEFAULT '',
            UNIQUE (kind, incoming_id, outgoing_id))""",
        "CREATE INDEX IF NOT EXISTS ix_record_links_kind ON record_links (kind)",
        "CREATE INDEX IF NOT EXISTS ix_record_links_incoming_id ON record_links (incoming_id)",
        "CREATE INDEX IF NOT EXISTS ix_record_links_outgoing_id ON record_links (outgoing_id)",
    ],
    5: [
        # المرحلة 4: مهام العرض على الأفرع والأشخاص (مهمة مستقلة لكل فرع/شخص في كل سجل وارد)
        """CREATE TABLE IF NOT EXISTS presentations (
            id INTEGER PRIMARY KEY AUTOINCREMENT, kind VARCHAR(20) NOT NULL,
            record_id INTEGER NOT NULL, target_type VARCHAR(10) NOT NULL, target_id INTEGER NOT NULL,
            status VARCHAR(12) NOT NULL DEFAULT 'pending',
            assigned_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP, assigned_by VARCHAR(60) NOT NULL DEFAULT '',
            deadline DATETIME, completed_at DATETIME, completed_by VARCHAR(60) NOT NULL DEFAULT '',
            notes TEXT NOT NULL DEFAULT '',
            UNIQUE (kind, record_id, target_type, target_id))""",
        "CREATE INDEX IF NOT EXISTS ix_presentations_kind ON presentations (kind)",
        "CREATE INDEX IF NOT EXISTS ix_presentations_record_id ON presentations (record_id)",
        "CREATE INDEX IF NOT EXISTS ix_presentations_status ON presentations (status)",
    ],
    6: [
        # المرحلة 5: الرد والمواعيد. كل الأعمدة اختيارية بقيم افتراضية آمنة (لا رد مطلوب، لا مواعيد) فلا يتأثر أي سجل قديم.
        *[stmt for table in ("correspondence", "signals") for stmt in (
            f"ALTER TABLE {table} ADD COLUMN response_required BOOLEAN NOT NULL DEFAULT 0",
            f"ALTER TABLE {table} ADD COLUMN response_status VARCHAR(12) NOT NULL DEFAULT 'pending'",
            f"ALTER TABLE {table} ADD COLUMN response_immediate BOOLEAN NOT NULL DEFAULT 0",
            f"ALTER TABLE {table} ADD COLUMN response_deadline DATETIME",
            f"ALTER TABLE {table} ADD COLUMN response_completed_at DATETIME",
            f"ALTER TABLE {table} ADD COLUMN response_completed_by VARCHAR(60) NOT NULL DEFAULT ''",
            f"ALTER TABLE {table} ADD COLUMN presentation_required BOOLEAN NOT NULL DEFAULT 0",
            f"ALTER TABLE {table} ADD COLUMN presentation_immediate BOOLEAN NOT NULL DEFAULT 0",
            f"ALTER TABLE {table} ADD COLUMN presentation_deadline DATETIME",
            f"CREATE INDEX IF NOT EXISTS ix_{table}_response_required ON {table} (response_required)",
            f"CREATE INDEX IF NOT EXISTS ix_{table}_response_deadline ON {table} (response_deadline)")],
        # السجلات التي لها مهام عرض قائمة بالفعل تُعتبر «العرض مطلوب»
        "UPDATE correspondence SET presentation_required = 1 WHERE id IN (SELECT record_id FROM presentations WHERE kind = 'correspondence')",
        "UPDATE signals SET presentation_required = 1 WHERE id IN (SELECT record_id FROM presentations WHERE kind = 'signal')",
        "CREATE INDEX IF NOT EXISTS ix_presentations_target ON presentations (kind, target_type, target_id)",
    ],
    7: [
        # المرحلة 6: الأقسام تتبع الأفرع، أفرع/أقسام/ضباط لكل سجل، ومهام الرد (purpose) بجانب مهام العرض.
        "ALTER TABLE departments ADD COLUMN branch_id INTEGER",
        """CREATE TABLE record_targets (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, kind VARCHAR(20) NOT NULL, record_id INTEGER NOT NULL,
            target_type VARCHAR(12) NOT NULL, target_id INTEGER NOT NULL,
            UNIQUE (kind, record_id, target_type, target_id))""",
        "CREATE INDEX ix_record_targets_kind ON record_targets (kind)",
        "CREATE INDEX ix_record_targets_record_id ON record_targets (record_id)",
        # القسم القديم المسجّل على السجل يصبح أول قسم من أقسامه (لا يضيع شيء)
        "INSERT INTO record_targets (kind, record_id, target_type, target_id) "
        "SELECT 'correspondence', id, 'department', department_id FROM correspondence WHERE department_id IS NOT NULL",
        "INSERT INTO record_targets (kind, record_id, target_type, target_id) "
        "SELECT 'signal', id, 'department', department_id FROM signals WHERE department_id IS NOT NULL",
        # إعادة بناء جدول المهام بعمود purpose وقيد تفرد جديد (SQLite لا يعدّل القيود)
        "ALTER TABLE presentations RENAME TO presentations_old",
        """CREATE TABLE presentations (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, kind VARCHAR(20) NOT NULL, record_id INTEGER NOT NULL,
            purpose VARCHAR(10) NOT NULL DEFAULT 'present', target_type VARCHAR(12) NOT NULL, target_id INTEGER NOT NULL,
            status VARCHAR(12) NOT NULL DEFAULT 'pending', assigned_at DATETIME NOT NULL, assigned_by VARCHAR(60) NOT NULL DEFAULT '',
            deadline DATETIME, completed_at DATETIME, completed_by VARCHAR(60) NOT NULL DEFAULT '', notes TEXT NOT NULL DEFAULT '',
            UNIQUE (kind, record_id, purpose, target_type, target_id))""",
        "INSERT INTO presentations (id, kind, record_id, purpose, target_type, target_id, status, assigned_at, assigned_by, "
        "deadline, completed_at, completed_by, notes) SELECT id, kind, record_id, 'present', target_type, target_id, status, "
        "assigned_at, assigned_by, deadline, completed_at, completed_by, notes FROM presentations_old",
        "DROP TABLE presentations_old",
        "CREATE INDEX ix_presentations_kind ON presentations (kind)",
        "CREATE INDEX ix_presentations_record_id ON presentations (record_id)",
        "CREATE INDEX ix_presentations_status ON presentations (status)",
        "CREATE INDEX ix_presentations_purpose ON presentations (purpose)",
        "CREATE INDEX ix_presentations_target ON presentations (kind, target_type, target_id)",
    ],
    8: [
        # المرحلة 7: ربط «تم الرد» بالكتاب الصادر الذي تم الرد به
        "ALTER TABLE presentations ADD COLUMN reply_id INTEGER",
    ],
    9: [
        # المرحلة 8: الجلسات المفتوحة (تعدد المستخدمين على جهاز/سيرفر واحد)
        """CREATE TABLE app_sessions (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, token VARCHAR(40) NOT NULL UNIQUE,
            username VARCHAR(60) NOT NULL DEFAULT '', host VARCHAR(120) NOT NULL DEFAULT '', pid INTEGER NOT NULL DEFAULT 0,
            started_at DATETIME NOT NULL, last_seen DATETIME NOT NULL)""",
        "CREATE INDEX ix_app_sessions_token ON app_sessions (token)",
    ],
    10: [
        # المرحلة 10: «Seen by CO» + من فتح المرفقات + مؤشر قراءة الإشعارات.
        # السجلات الموجودة قبل التحديث تُعتبر «مشاهدة» حتى لا يظهر الأرشيف القديم كله كأنه جديد.
        *[stmt for table in ("correspondence", "signals") for stmt in (
            f"ALTER TABLE {table} ADD COLUMN seen_by_co BOOLEAN NOT NULL DEFAULT 0",
            f"ALTER TABLE {table} ADD COLUMN seen_at DATETIME",
            f"ALTER TABLE {table} ADD COLUMN seen_by VARCHAR(60) NOT NULL DEFAULT ''",
            f"CREATE INDEX IF NOT EXISTS ix_{table}_seen_by_co ON {table} (seen_by_co)",
            f"UPDATE {table} SET seen_by_co = 1, seen_at = datetime('now', 'localtime'), seen_by = '(قبل التحديث)'")],
        """CREATE TABLE record_opens (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, kind VARCHAR(20) NOT NULL, record_id INTEGER NOT NULL,
            username VARCHAR(60) NOT NULL, opened_at DATETIME NOT NULL, UNIQUE (kind, record_id, username))""",
        "CREATE INDEX ix_record_opens_kind ON record_opens (kind)",
        "CREATE INDEX ix_record_opens_record_id ON record_opens (record_id)",
        "ALTER TABLE users ADD COLUMN notif_read_id INTEGER NOT NULL DEFAULT 0",
        "UPDATE users SET notif_read_id = (SELECT COALESCE(MAX(id), 0) FROM audit_log)",
    ],
    11: [
        # حقل «الجهة الموجه إليها» المستقل (للمكاتبات والإشارات). لا يلمس أي عمود قديم.
        # السجلات الواردة القديمة كانت تحفظ «الموجهة إليها» في recipient_entity_id، فنُنسخ قيمتها (نسخ فقط، الأصل باقٍ) للحقل الجديد.
        *[stmt for table in ("correspondence", "signals") for stmt in (
            f"ALTER TABLE {table} ADD COLUMN directed_entity_id INTEGER",
            f"UPDATE {table} SET directed_entity_id = recipient_entity_id WHERE type = 'وارد' AND recipient_entity_id IS NOT NULL")],
    ],
    12: [
        # تعليم إشعار واحد كمقروء لكل مستخدم (إضافة جدول جديد فقط، لا يلمس أي بيانات قديمة).
        """CREATE TABLE notification_reads (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, audit_id INTEGER NOT NULL,
            read_at DATETIME NOT NULL, UNIQUE (user_id, audit_id))""",
        "CREATE INDEX ix_notification_reads_user_id ON notification_reads (user_id)",
        "CREATE INDEX ix_notification_reads_audit_id ON notification_reads (audit_id)",
    ],
    13: [
        # نظام الزيارات: جداول جديدة فقط (شركات، توصيفات، زيارات، أفرع/أقسام/ضباط الزيارة، روابطها بالسجلات).
        # لا يلمس جداول المكاتبات والإشارات ولا أي بيانات قديمة. الحذف ناعم (visits.is_deleted).
        """CREATE TABLE companies (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, name VARCHAR(200) NOT NULL UNIQUE,
            is_active BOOLEAN NOT NULL DEFAULT 1, created_at DATETIME NOT NULL)""",
        "CREATE INDEX ix_companies_name ON companies (name)",
        """CREATE TABLE visit_types (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, name VARCHAR(200) NOT NULL UNIQUE,
            is_active BOOLEAN NOT NULL DEFAULT 1, created_at DATETIME NOT NULL)""",
        "CREATE INDEX ix_visit_types_name ON visit_types (name)",
        """CREATE TABLE visits (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, company_id INTEGER NOT NULL, visit_type_id INTEGER,
            subject TEXT NOT NULL DEFAULT '', start_date DATE NOT NULL, end_date DATE NOT NULL,
            is_general BOOLEAN NOT NULL DEFAULT 0, responsible_person_id INTEGER, notes TEXT NOT NULL DEFAULT '',
            is_deleted BOOLEAN NOT NULL DEFAULT 0, created_at DATETIME NOT NULL, created_by VARCHAR(60) NOT NULL DEFAULT '',
            deleted_at DATETIME, deleted_by VARCHAR(60) NOT NULL DEFAULT '')""",
        "CREATE INDEX ix_visits_company_id ON visits (company_id)",
        "CREATE INDEX ix_visits_visit_type_id ON visits (visit_type_id)",
        "CREATE INDEX ix_visits_start_date ON visits (start_date)",
        "CREATE INDEX ix_visits_responsible_person_id ON visits (responsible_person_id)",
        "CREATE INDEX ix_visits_is_deleted ON visits (is_deleted)",
        """CREATE TABLE visit_targets (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, visit_id INTEGER NOT NULL,
            target_type VARCHAR(12) NOT NULL, target_id INTEGER NOT NULL, UNIQUE (visit_id, target_type, target_id))""",
        "CREATE INDEX ix_visit_targets_visit_id ON visit_targets (visit_id)",
        """CREATE TABLE visit_records (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, visit_id INTEGER NOT NULL, kind VARCHAR(20) NOT NULL,
            record_id INTEGER NOT NULL, role VARCHAR(16) NOT NULL DEFAULT 'related', linked_at DATETIME NOT NULL,
            linked_by VARCHAR(60) NOT NULL DEFAULT '', UNIQUE (visit_id, kind, record_id, role))""",
        "CREATE INDEX ix_visit_records_visit_id ON visit_records (visit_id)",
        "CREATE INDEX ix_visit_records_kind ON visit_records (kind)",
        "CREATE INDEX ix_visit_records_record_id ON visit_records (record_id)",
    ],
    14: [
        # طلعات الإبحار: جداول جديدة فقط (بنود، طلعات، ربط بالمكاتبات والإشارات). لا يلمس أي جدول أو بيانات قديمة.
        # sea_hours / nautical_miles تقبل NULL (لم تُدخَل) وتختلف عن 0 (أُدخلت صفرًا). الحذف ناعم (voyages.is_deleted).
        """CREATE TABLE voyage_categories (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, name VARCHAR(200) NOT NULL UNIQUE,
            is_active BOOLEAN NOT NULL DEFAULT 1, created_at DATETIME NOT NULL)""",
        "CREATE INDEX ix_voyage_categories_name ON voyage_categories (name)",
        """CREATE TABLE voyages (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, name VARCHAR(200) NOT NULL, category_id INTEGER NOT NULL,
            topic TEXT NOT NULL DEFAULT '', start_at DATETIME NOT NULL, end_at DATETIME NOT NULL,
            sea_hours FLOAT, nautical_miles FLOAT, notes TEXT NOT NULL DEFAULT '',
            crew_list_link VARCHAR(1000) NOT NULL DEFAULT '', success_report_id INTEGER,
            is_deleted BOOLEAN NOT NULL DEFAULT 0, created_at DATETIME NOT NULL, created_by VARCHAR(60) NOT NULL DEFAULT '',
            deleted_at DATETIME, deleted_by VARCHAR(60) NOT NULL DEFAULT '')""",
        "CREATE INDEX ix_voyages_name ON voyages (name)",
        "CREATE INDEX ix_voyages_category_id ON voyages (category_id)",
        "CREATE INDEX ix_voyages_start_at ON voyages (start_at)",
        "CREATE INDEX ix_voyages_success_report_id ON voyages (success_report_id)",
        "CREATE INDEX ix_voyages_is_deleted ON voyages (is_deleted)",
        """CREATE TABLE voyage_records (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, voyage_id INTEGER NOT NULL, kind VARCHAR(20) NOT NULL,
            record_id INTEGER NOT NULL, linked_at DATETIME NOT NULL, linked_by VARCHAR(60) NOT NULL DEFAULT '',
            UNIQUE (voyage_id, kind, record_id))""",
        "CREATE INDEX ix_voyage_records_voyage_id ON voyage_records (voyage_id)",
        "CREATE INDEX ix_voyage_records_kind ON voyage_records (kind)",
        "CREATE INDEX ix_voyage_records_record_id ON voyage_records (record_id)",
    ],
    15: [
        # (1) وقت الاستلام المسجَّل صراحةً (يقبل NULL: السجلات القديمة بلا وقت معلوم ولا يُضاف لها وقت افتراضي).
        "ALTER TABLE correspondence ADD COLUMN received_time TIME",
        "ALTER TABLE signals ADD COLUMN received_time TIME",
        # (2) تعدد الجهات (الوارد إليها / الصادر إليها) بعلاقة صحيحة بدل عمود واحد. الأعمدة القديمة تبقى كما هي.
        """CREATE TABLE record_entities (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, kind VARCHAR(20) NOT NULL, record_id INTEGER NOT NULL,
            role VARCHAR(12) NOT NULL, entity_id INTEGER NOT NULL, UNIQUE (kind, record_id, role, entity_id))""",
        "CREATE INDEX ix_record_entities_kind ON record_entities (kind)",
        "CREATE INDEX ix_record_entities_record_id ON record_entities (record_id)",
        "CREATE INDEX ix_record_entities_entity_id ON record_entities (entity_id)",
        # ترحيل القيم الحالية (جهة واحدة لكل سجل): الوارد إليها للوارد فقط، والصادر إليها للصادر فقط
        "INSERT INTO record_entities (kind, record_id, role, entity_id) SELECT 'correspondence', id, 'directed', directed_entity_id "
        "FROM correspondence WHERE type = 'وارد' AND directed_entity_id IS NOT NULL",
        "INSERT INTO record_entities (kind, record_id, role, entity_id) SELECT 'correspondence', id, 'recipient', recipient_entity_id "
        "FROM correspondence WHERE type = 'صادر' AND recipient_entity_id IS NOT NULL",
        "INSERT INTO record_entities (kind, record_id, role, entity_id) SELECT 'signal', id, 'directed', directed_entity_id "
        "FROM signals WHERE type = 'وارد' AND directed_entity_id IS NOT NULL",
        "INSERT INTO record_entities (kind, record_id, role, entity_id) SELECT 'signal', id, 'recipient', recipient_entity_id "
        "FROM signals WHERE type = 'صادر' AND recipient_entity_id IS NOT NULL",
    ],
    16: [
        # مخزن المرفق: "" = file_path كما هو (كل القيم الحالية)، correspondence/signals = مسار نسبي داخل المجلد المحدد في storage.json.
        # إضافة عمود فقط بقيمة افتراضية فارغة: لا تتغير أي بيانات قديمة. تحويل المسارات القديمة يتم بأداة منفصلة صريحة (relink_attachments).
        "ALTER TABLE attachments ADD COLUMN store VARCHAR(20) NOT NULL DEFAULT ''",
        "ALTER TABLE signal_attachments ADD COLUMN store VARCHAR(20) NOT NULL DEFAULT ''",
    ],
    17: [
        # أفراد الطاقم: رتبة واختصاص اختياريان للشخص (قيمة فارغة للموجودين)، وجدول ربط الأفراد بالطلعات (كثير ← كثير، بلا تكرار).
        # إضافة فقط: لا يُحذف ولا يتغير أي شيء قديم، وكشف الطاقم الخارجي (crew_list_link) كما هو.
        "ALTER TABLE persons ADD COLUMN rank VARCHAR(80) NOT NULL DEFAULT ''",
        "ALTER TABLE persons ADD COLUMN specialty VARCHAR(120) NOT NULL DEFAULT ''",
        """CREATE TABLE voyage_members (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, voyage_id INTEGER NOT NULL, person_id INTEGER NOT NULL,
            added_at DATETIME NOT NULL, added_by VARCHAR(60) NOT NULL DEFAULT '', UNIQUE (voyage_id, person_id))""",
        "CREATE INDEX ix_voyage_members_voyage_id ON voyage_members (voyage_id)",
        "CREATE INDEX ix_voyage_members_person_id ON voyage_members (person_id)",
    ],
    18: [
        # التوزيع الإلكتروني (أساس): نوع هدف جديد «عمل إضافي» في record_targets، وعلامة electronic لكل هدف (القديم = ورقي)،
        # وجدولا الأعمال الإضافية وتعيين الأفراد المصرّح لهم بها (بتاريخ: التغيير يغلق التعيين ولا يحذفه).
        # إضافة فقط: لا يتغير أي صف قديم، والتوزيعات الحالية تبقى ورقية كما هي.
        "ALTER TABLE record_targets ADD COLUMN electronic BOOLEAN NOT NULL DEFAULT 0",
        "ALTER TABLE record_targets ADD COLUMN electronic_at DATETIME",
        "ALTER TABLE record_targets ADD COLUMN electronic_by VARCHAR(60) NOT NULL DEFAULT ''",
        """CREATE TABLE positions (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, name VARCHAR(200) NOT NULL UNIQUE,
            is_active BOOLEAN NOT NULL DEFAULT 1, created_at DATETIME NOT NULL)""",
        "CREATE INDEX ix_positions_name ON positions (name)",
        """CREATE TABLE position_persons (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, position_id INTEGER NOT NULL, person_id INTEGER NOT NULL,
            valid_from DATETIME NOT NULL, valid_to DATETIME, assigned_by VARCHAR(60) NOT NULL DEFAULT '',
            ended_by VARCHAR(60) NOT NULL DEFAULT '')""",
        "CREATE INDEX ix_position_persons_position_id ON position_persons (position_id)",
        "CREATE INDEX ix_position_persons_person_id ON position_persons (person_id)",
        "CREATE UNIQUE INDEX ux_position_person_open ON position_persons (position_id, person_id) WHERE valid_to IS NULL",
    ],
    19: [
        # حسابات الأفراد والأفرع (ربط اختياري للمستخدم)، ورمز لكل توزيعة إلكترونية (dist_token)، وسجل أحداث التوزيع (إضافة فقط):
        # فتح المرفق وتأكيد الاطلاع بالشخص الفعلي ووقته. إضافة فقط: لا يتغير أي صف قديم (الأهداف الإلكترونية من المرحلة 4 تأخذ رمزًا).
        "ALTER TABLE users ADD COLUMN person_id INTEGER",
        "ALTER TABLE users ADD COLUMN branch_id INTEGER",
        "ALTER TABLE record_targets ADD COLUMN dist_token VARCHAR(32) NOT NULL DEFAULT ''",
        "UPDATE record_targets SET dist_token = lower(hex(randomblob(16))) WHERE electronic = 1",
        """CREATE TABLE distribution_events (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, token VARCHAR(32) NOT NULL, kind VARCHAR(20) NOT NULL,
            record_id INTEGER NOT NULL, target_type VARCHAR(12) NOT NULL, target_id INTEGER NOT NULL, event VARCHAR(12) NOT NULL,
            user_id INTEGER NOT NULL, username VARCHAR(60) NOT NULL, actor_name VARCHAR(120) NOT NULL DEFAULT '',
            person_id INTEGER, branch_id INTEGER, attachment_name VARCHAR(300) NOT NULL DEFAULT '', at DATETIME NOT NULL)""",
        "CREATE INDEX ix_distribution_events_token ON distribution_events (token)",
        "CREATE INDEX ix_distribution_events_record ON distribution_events (kind, record_id)",
        "CREATE UNIQUE INDEX ux_dist_open_once ON distribution_events (token, user_id) WHERE event = 'opened'",
        "CREATE UNIQUE INDEX ux_dist_confirm_once ON distribution_events (token) WHERE event = 'confirmed'",
        DIST_EVENTS_NO_UPDATE_SQL,
    ],
    20: [
        # سجل تعديلات التوزيعة (إضافة مستلم / حذفه) للإضافة فقط: يحفظ تاريخ دخول كل مستلم وتاريخ إزالته (ورمزه لربط أحداثه) حتى بعد
        # حذفه من التوزيعة الحالية. كل مستلم جديد يدخل التوزيع الإلكتروني تلقائيًا. إضافة فقط: لا يتغير أي صف قديم.
        """CREATE TABLE record_target_log (
            id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, kind VARCHAR(20) NOT NULL, record_id INTEGER NOT NULL,
            target_type VARCHAR(12) NOT NULL, target_id INTEGER NOT NULL, token VARCHAR(32) NOT NULL DEFAULT '',
            action VARCHAR(10) NOT NULL, electronic BOOLEAN NOT NULL DEFAULT 0, at DATETIME NOT NULL, by_user VARCHAR(60) NOT NULL DEFAULT '')""",
        "CREATE INDEX ix_record_target_log_record ON record_target_log (kind, record_id)",
        "CREATE INDEX ix_record_target_log_token ON record_target_log (token)",
        # الأهداف الإلكترونية الموجودة (المرحلتان السابقتان): سجل «إضافة» بتاريخ دخولها
        """INSERT INTO record_target_log (kind, record_id, target_type, target_id, token, action, electronic, at, by_user)
           SELECT kind, record_id, target_type, target_id, dist_token, 'added', 1, COALESCE(electronic_at, '1970-01-01 00:00:00'), electronic_by
           FROM record_targets WHERE electronic = 1""",
        LOG_NO_UPDATE_SQL,
    ],
    21: [
        # حُذف دور «مستلم توزيعات»: نطاق الرؤية صار يعتمد على ربط الحساب (فرد و/أو فرع) بغض النظر عن الدور. أي حساب قديم بهذا الدور يتحول إلى
        # «مشاهد» **ومعطَّل** حتى يراجعه المدير ويفعّله (لا يحصل أحد على صلاحية عرض أوسع بلا قرار من المدير). الربط يبقى كما هو.
        "UPDATE users SET role = 'viewer', is_active = 0 WHERE role = 'recipient'",
    ],
    22: [
        # المرحلة 4: «طاقم السفينة» = تصنيف الشخص (officer ضباط / enlisted أفراد / other درجات أخرى). الأشخاص الحاليون كانوا قائمة «الضباط»
        # فيُصنَّفون ضباطًا (والمدير يعدّل ما يلزم). لا يُحذف أي شخص أو ربط.
        "ALTER TABLE persons ADD COLUMN crew_category VARCHAR(10) NOT NULL DEFAULT 'other'",
        "UPDATE persons SET crew_category = 'officer'",
    ],
    23: [
        # نطاق العرض الموحّد (مركز المتابعة/التوزيعات الإلكترونية/الإشعارات): آخر اختيار لكل حساب. mine = ما يخص حسابي فقط (الافتراضي)، all = كل البيانات.
        # لا يغيّر الصلاحيات؛ يخص الرؤية فقط.
        "ALTER TABLE users ADD COLUMN view_mode VARCHAR(5) NOT NULL DEFAULT 'mine'",
    ],
    24: [
        # فصل «طاقم السفينة أثناء طلعات الإبحار» عن «طاقم السفينة» على جدول الأشخاص نفسه (بلا جدول جديد): main / voyage / both.
        # كل الأشخاص الحاليين main (قائمة التوزيعات كما هي)، ومن شارك في أي طلعة يصبح both فتبقى طلعاته واختياراته كما كانت.
        "ALTER TABLE persons ADD COLUMN pool VARCHAR(6) NOT NULL DEFAULT 'main'",
        "UPDATE persons SET pool = 'both' WHERE id IN (SELECT DISTINCT person_id FROM voyage_members)",
    ],
    25: [
        # المرحلة 8: مسؤول تقرير نجاح الزيارة = أحد جهات الزيارة (branch / department / person / position) أو المسؤول عنها. إضافة أعمدة فقط:
        # الزيارات القديمة تبقى بلا مسؤول (NULL) فتعمل كما كانت. ومعها يقبل visit_targets النوع position (العمل الإضافي) بلا تغيير في هيكله.
        "ALTER TABLE visits ADD COLUMN report_owner_type VARCHAR(12)",
        "ALTER TABLE visits ADD COLUMN report_owner_id INTEGER",
    ],
    26: [
        # المرحلة 3 (المفضلة): علامة «حساب القائد» على المستخدم (الافتراضي 0 = لا أحد). جدول record_favorites الجديد يُنشأ تلقائيًا (create_all) ولا يمس أي بيانات قائمة.
        "ALTER TABLE users ADD COLUMN is_commander BOOLEAN NOT NULL DEFAULT 0",
    ],
    27: [
        # المرحلة 7: «رقم البند» للطلعة (نص؛ الفارغ = بلا رقم). الطلعات القديمة تبقى كما هي.
        "ALTER TABLE voyages ADD COLUMN item_number VARCHAR(60) NOT NULL DEFAULT ''",
    ],
    28: [
        # المرحلة 8: الترتيب اليدوي للأفرع والأعمال الإضافية (0 للكل = الترتيب الأبجدي الحالي حتى يحدّد المدير الترتيب؛ لا تغيير في أي بيانات).
        "ALTER TABLE branches ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE positions ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0",
    ],
    29: [
        # المرحلة 10 / الأداء: فهارس مفقودة على التوزيعات والأهداف والأقسام والأشخاص والجلسات والتدقيق والإشارات (إضافة فهارس فقط، بلا تغيير بيانات).
        "CREATE INDEX IF NOT EXISTS ix_record_targets_target ON record_targets (target_type, target_id)",
        "CREATE INDEX IF NOT EXISTS ix_record_targets_dist_token ON record_targets (dist_token)",
        "CREATE INDEX IF NOT EXISTS ix_visit_targets_target ON visit_targets (target_type, target_id)",
        "CREATE INDEX IF NOT EXISTS ix_departments_branch_id ON departments (branch_id)",
        "CREATE INDEX IF NOT EXISTS ix_persons_branch_id ON persons (branch_id)",
        "CREATE INDEX IF NOT EXISTS ix_persons_department_id ON persons (department_id)",
        "CREATE INDEX IF NOT EXISTS ix_persons_pool ON persons (pool)",
        "CREATE INDEX IF NOT EXISTS ix_app_sessions_last_seen ON app_sessions (last_seen)",
        "CREATE INDEX IF NOT EXISTS ix_audit_log_user_id ON audit_log (user_id)",
        "CREATE INDEX IF NOT EXISTS ix_audit_log_entity ON audit_log (entity, entity_id)",
        "CREATE INDEX IF NOT EXISTS ix_signals_code ON signals (code)",
        "CREATE INDEX IF NOT EXISTS ix_signals_department ON signals (department)",
        "CREATE INDEX IF NOT EXISTS ix_signals_party ON signals (party)",
        "CREATE INDEX IF NOT EXISTS ix_signals_origin_entity_id ON signals (origin_entity_id)",
        "CREATE INDEX IF NOT EXISTS ix_signals_recipient_entity_id ON signals (recipient_entity_id)",
        "CREATE INDEX IF NOT EXISTS ix_correspondence_list ON correspondence (is_deleted, type, date)",
        "CREATE INDEX IF NOT EXISTS ix_signals_list ON signals (is_deleted, type, date)",
    ],
    30: [
        # الترتيب اليدوي للجهات (مثل الأفرع والأعمال الإضافية؛ 0 = أبجدي حتى يحدّد المدير الترتيب).
        "ALTER TABLE entities ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0",
    ],
}


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    names = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    return {n: conn.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0] for n in names}


def unique_dir(base: Path, label: str) -> Path:
    """مسار مجلد جديد باسم يحتوي التاريخ والوقت (لا يستبدل مجلدًا موجودًا)."""
    stamp = f"{datetime.now():%Y-%m-%d_%H%M%S}"
    target, counter = base / f"{label}_{stamp}", 1
    while target.exists():
        target = base / f"{label}_{stamp}_{counter}"
        counter += 1
    return target


def verify_copy(original: Path, copy: Path) -> None:
    """يتأكد أن النسخة سليمة وفيها نفس عدد صفوف كل جدول."""
    a, b = sqlite3.connect(original, timeout=30), sqlite3.connect(copy, timeout=30)
    try:
        if b.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise AppError("النسخة الاحتياطية غير سليمة، تم إيقاف العملية ولم يتغير شيء.")
        if _table_counts(a) != _table_counts(b):
            raise AppError("النسخة الاحتياطية لا تطابق الأصل، تم إيقاف العملية ولم يتغير شيء.")
    finally:
        a.close()
        b.close()


def backup_database(db_path: Path, target_dir: Path) -> Path:
    """نسخة متسقة من قاعدة البيانات (واجهة sqlite المخصصة للنسخ) مع تحقق من سلامتها."""
    target_dir.mkdir(parents=True, exist_ok=True)
    dest = target_dir / "correspondence.db"
    src, dst = sqlite3.connect(db_path, timeout=30), sqlite3.connect(dest, timeout=30)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    verify_copy(db_path, dest)
    return dest


def check_database(path: Path) -> None:
    """يتأكد أن الملف قاعدة بيانات سليمة تخص البرنامج (قبل استعادتها)."""
    bad = AppError("المجلد المحدد ليس نسخة احتياطية صحيحة.")
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or not _has_table(conn, "correspondence"):
                raise bad
        finally:
            conn.close()
    except sqlite3.DatabaseError:
        raise bad from None


def run(db_path: Path, backup_dir: Path) -> Path | None:
    """يرحّل قاعدة قديمة إلى آخر نسخة. يرجع مسار النسخة الاحتياطية لو تم ترحيل، وإلا None."""
    if not db_path.exists():
        return None
    conn = sqlite3.connect(db_path, isolation_level=None, timeout=30)
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version >= LATEST or not _has_table(conn, "correspondence"):
            return None
        backup = unique_dir(backup_dir, f"pre_migration_v{version}_to_v{LATEST}")
        backup_database(db_path, backup)
        try:
            conn.execute("BEGIN")
            for step in range(version + 1, LATEST + 1):
                for statement in STEPS.get(step, []):
                    conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {LATEST}")
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            log.exception("فشل ترحيل قاعدة البيانات، تم التراجع. النسخة الاحتياطية: %s", backup)
            raise
        log.info("تم ترحيل قاعدة البيانات من %s إلى %s. النسخة الاحتياطية: %s", version, LATEST, backup)
        return backup
    finally:
        conn.close()


def stamp(db_path: Path) -> None:
    """بعد إنشاء الجداول لأول مرة: تسجيل رقم النسخة الحالية."""
    conn = sqlite3.connect(db_path, isolation_level=None, timeout=30)
    try:
        if _has_table(conn, "correspondence") and conn.execute("PRAGMA user_version").fetchone()[0] < LATEST:
            conn.execute(f"PRAGMA user_version = {LATEST}")
    finally:
        conn.close()
