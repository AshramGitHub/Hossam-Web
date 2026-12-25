"""اختبارات نسخة الويب المحلية (Localhost 127.0.0.1 — Offline)."""
from __future__ import annotations

import os
import re
import tempfile
import unittest
from pathlib import Path

# عزل قاعدة البيانات قبل استيراد التطبيق
_TMP_DIR = tempfile.TemporaryDirectory()
os.environ["CORRESPONDENCE_DATA_DIR"] = str(Path(_TMP_DIR.name) / "data")

from fastapi.testclient import TestClient  # noqa: E402

from app import database as db, security  # noqa: E402
from web.server import STATIC_DIR, app  # noqa: E402


class TestLocalhostWeb(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(app, base_url="http://127.0.0.1:8000")
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.__exit__(None, None, None)
        db.engine.dispose()
        try:
            _TMP_DIR.cleanup()
        except OSError:
            pass

    def test_01_offline_assets_and_localhost_guard(self) -> None:
        # 1) رفض أي Host غير محلي
        bad = self.client.get("/api/health", headers={"Host": "evil.example.com"})
        self.assertEqual(bad.status_code, 403)

        # 2) قبول 127.0.0.1 وتقديم الملفات المحلية
        ok = self.client.get("/api/health")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["mode"], "localhost-offline")

        idx = self.client.get("/")
        self.assertEqual(idx.status_code, 200)
        self.assertIn("dir=\"rtl\"", idx.text)

        # 3) التأكد من عدم وجود أي روابط CDN أو إنترنت في HTML/CSS
        html_txt = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        css_txt = (STATIC_DIR / "styles.css").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"https?://", html_txt))
        self.assertIsNone(re.search(r"https?://", css_txt))

        # 4) خط Cairo المحلي متاح
        font = self.client.get("/resources/fonts/Cairo.ttf")
        self.assertEqual(font.status_code, 200)

    def test_02_first_run_auth_and_session_isolation(self) -> None:
        boot = self.client.get("/api/bootstrap").json()
        self.assertFalse(boot["has_users"])
        self.assertFalse(boot["authenticated"])

        r = self.client.post("/api/auth/first-run", json={
            "username": "admin",
            "full_name": "مدير النظام",
            "password": "password123",
        })
        self.assertEqual(r.status_code, 200, r.text)

        boot2 = self.client.get("/api/bootstrap").json()
        self.assertTrue(boot2["authenticated"])
        self.assertEqual(boot2["user"]["username"], "admin")

        # إنشاء مستخدم مشاهد واختبار عزل الجلسات بين متصفحين مختلفين
        r_u = self.client.post("/api/users", json={
            "username": "viewer1",
            "full_name": "مشاهد 1",
            "password": "password123",
            "role": "viewer",
        })
        self.assertEqual(r_u.status_code, 200, r_u.text)

        with TestClient(app, base_url="http://127.0.0.1:8000") as c2:
            self.assertFalse(c2.get("/api/bootstrap").json()["authenticated"])
            r_login = c2.post("/api/auth/login", json={"username": "viewer1", "password": "password123"})
            self.assertEqual(r_login.status_code, 200)
            self.assertEqual(c2.get("/api/bootstrap").json()["user"]["username"], "viewer1")
            # المشاهد ممنوع من إدارة المستخدمين بينما المدير ما زال مسجلاً في الجلسة الأولى
            self.assertEqual(c2.get("/api/users").status_code, 403)
            self.assertEqual(self.client.get("/api/users").status_code, 200)

    def test_03_correspondence_crud_upload_and_exports(self) -> None:
        # تغيير نطاق العرض إلى جميع البيانات
        self.assertEqual(self.client.post("/api/scope/mode", json={"mode": "all"}).status_code, 200)

        # إضافة جهة
        ent = self.client.post("/api/lookups/entity", json={"name": "هيئة العمليات"})
        self.assertEqual(ent.status_code, 200, ent.text)
        ent_id = ent.json()["id"]

        # رفع مرفق محلي
        up = self.client.post(
            "/api/attachments/upload?kind=correspondence",
            files={"file": ("memo.pdf", b"%PDF-1.4\n%test\n", "application/pdf")},
        )
        self.assertEqual(up.status_code, 200, up.text)
        att_info = up.json()

        # إنشاء مكاتبة
        rec = self.client.post("/api/records/correspondence", json={
            "type": "وارد",
            "number": "101/2026",
            "title": "مكاتبة تجريبية للويب المحلي",
            "correspondence_date": "2026-12-20",
            "status": "قيد المتابعة",
            "origin_entity_id": ent_id,
            "new_links": [{"name": att_info["name"], "link": att_info["link"], "description": ""}],
            "removed_ids": [],
        })
        self.assertEqual(rec.status_code, 200, rec.text)
        cid = rec.json()["id"]

        # البحث والقراءة
        lst = self.client.get("/api/records/correspondence?text=101").json()
        self.assertEqual(lst["total"], 1)
        detail = self.client.get(f"/api/records/correspondence/{cid}").json()
        self.assertEqual(len(detail["attachments"]), 1)

        # معاينة المرفق عبر المتصفح
        att_id = detail["attachments"][0]["id"]
        f_resp = self.client.get(f"/api/attachments/correspondence/{att_id}/file")
        self.assertEqual(f_resp.status_code, 200)
        self.assertTrue(f_resp.content.startswith(b"%PDF-1.4"))

        # تصدير Excel
        xl = self.client.get("/api/records/correspondence/export-excel")
        self.assertEqual(xl.status_code, 200)
        self.assertGreater(len(xl.content), 100)

        # لوحة المؤشرات وتقارير الطباعة
        self.assertEqual(self.client.get("/api/dashboard").status_code, 200)
        self.assertEqual(self.client.get("/api/followup").status_code, 200)
        self.assertEqual(self.client.get("/api/followup/report-html").status_code, 200)
        self.assertEqual(self.client.get("/api/crew-report/html?kind=totals").status_code, 200)

        # نسخة احتياطية سريعة ZIP
        bak = self.client.post("/api/backup/quick")
        self.assertEqual(bak.status_code, 200)
        self.assertEqual(bak.content[:2], b"PK")

    def test_04_desktop_security_context_backward_compat(self) -> None:
        # خارج طلب HTTP يعمل security.login / current كالمعتاد لنسخة سطح المكتب
        u = security.CurrentUser(99, "desk", "Desktop", "admin")
        security.login(u)
        self.assertEqual(security.current(), u)
        security.logout()
        self.assertIsNone(security.current())

    def test_05_lan_mode_host_guard(self) -> None:
        # في الوضع الافتراضي (محلي فقط): رفض عناوين LAN الخاصة
        self.assertEqual(self.client.get("/api/health", headers={"Host": "192.168.1.50:8000"}).status_code, 403)

        # عند تفعيل وضع الشبكة المحلية (LAN): قبول العناوين الخاصة وأسماء الأجهزة المحلية ورفض العناوين العامة
        old_val = os.environ.get("CORRESPONDENCE_ALLOW_LAN")
        os.environ["CORRESPONDENCE_ALLOW_LAN"] = "1"
        try:
            for ok_host in ("192.168.1.50:8000", "10.0.0.5:8000", "172.16.0.12:8000", "office-server:8000", "srv.local:8000"):
                resp = self.client.get("/api/health", headers={"Host": ok_host})
                self.assertEqual(resp.status_code, 200, ok_host)
                self.assertEqual(resp.json()["mode"], "lan-offline")
            for bad_host in ("evil.example.com", "8.8.8.8:8000", "1.1.1.1"):
                resp = self.client.get("/api/health", headers={"Host": bad_host})
                self.assertEqual(resp.status_code, 403, bad_host)
        finally:
            if old_val is None:
                os.environ.pop("CORRESPONDENCE_ALLOW_LAN", None)
            else:
                os.environ["CORRESPONDENCE_ALLOW_LAN"] = old_val

    def test_06_phase1_parity_workflows_related_attachments_history(self) -> None:
        # تجهيز فرع وشخص وسجلين
        br = self.client.post("/api/lookups/branch", json={"name": "فرع العمليات"})
        self.assertEqual(br.status_code, 200, br.text)
        per = self.client.post("/api/lookups/person", json={"name": "رائد أحمد"})
        self.assertEqual(per.status_code, 200, per.text)
        per_id = per.json()["id"]

        up1 = self.client.post("/api/attachments/upload?kind=correspondence", files={"file": ("a.pdf", b"%PDF-1.4\na", "application/pdf")}).json()
        r1 = self.client.post("/api/records/correspondence", json={
            "type": "وارد",
            "number": "P1-001",
            "title": "مكاتبة المرحلة الأولى",
            "correspondence_date": "2026-12-20",
            "status": "قيد المتابعة",
            "is_copy": True,
            "response_required": True,
            "new_links": [{"name": up1["name"], "link": up1["link"], "description": "أول مرفق"}],
            "removed_ids": [],
        })
        self.assertEqual(r1.status_code, 200, r1.text)
        cid = r1.json()["id"]

        # الفلاتر المتقدمة (is_copy + has_attachments)
        f_res = self.client.get("/api/records/correspondence?is_copy=true&has_attachments=true&sort=number_asc")
        self.assertEqual(f_res.status_code, 200, f_res.text)
        self.assertTrue(any(row["id"] == cid for row in f_res.json()["rows"]))

        # إسناد عرض -> تحديد موعد -> إتمام -> إعادة فتح -> حذف
        asg = self.client.post(f"/api/records/correspondence/{cid}/presentations", json={
            "purpose": "present",
            "target_type": "person",
            "target_ids": [per_id],
        })
        self.assertEqual(asg.status_code, 200, asg.text)
        det = self.client.get(f"/api/records/correspondence/{cid}").json()
        self.assertGreaterEqual(len(det["presentations"]), 1)
        pid = det["presentations"][0]["id"]

        self.assertEqual(self.client.put(f"/api/presentations/{pid}/deadline", json={"deadline": "2026-12-30"}).status_code, 200)
        self.assertEqual(self.client.post(f"/api/presentations/{pid}/complete", json={"no_outgoing_note": "تم العرض"}).status_code, 200)
        self.assertEqual(self.client.post(f"/api/presentations/{pid}/reopen", json={"reason": "مراجعة"}).status_code, 200)
        self.assertEqual(self.client.delete(f"/api/presentations/{pid}").status_code, 200)

        # إنشاء رد صادر وربطه تلقائياً
        up_rep = self.client.post("/api/attachments/upload?kind=correspondence", files={"file": ("rep.pdf", b"%PDF-1.4\nrep", "application/pdf")}).json()
        rep = self.client.post(f"/api/records/correspondence/{cid}/reply", json={
            "number": "P1-REP-1",
            "attachments": [{"name": up_rep["name"], "link": up_rep["link"], "description": ""}],
        })
        self.assertEqual(rep.status_code, 200, rep.text)
        rep_id = rep.json()["id"]
        rel = self.client.get(f"/api/records/correspondence/{cid}/related").json()["items"]
        self.assertTrue(any(x["id"] == rep_id for x in rel))

        # فك الربط وإعادة الربط
        self.assertEqual(self.client.delete(f"/api/records/correspondence/{cid}/related/{rep_id}").status_code, 200)
        self.assertEqual(self.client.post(f"/api/records/correspondence/{cid}/related", json={"other_id": rep_id}).status_code, 200)

        # إدارة المرفقات (إضافة + تعديل + حذف)
        up2 = self.client.post("/api/attachments/upload?kind=correspondence", files={"file": ("b.pdf", b"%PDF-1.4\nb", "application/pdf")}).json()
        add_att = self.client.post(f"/api/records/correspondence/{cid}/attachments", json={"name": up2["name"], "link": up2["link"], "description": "وصف"})
        self.assertEqual(add_att.status_code, 200, add_att.text)
        att_id = add_att.json()["id"]
        self.assertEqual(self.client.put(f"/api/attachments/correspondence/{att_id}", json={"name": "مرفق معدل.pdf", "description": "وصف جديد"}).status_code, 200)
        self.assertEqual(self.client.delete(f"/api/attachments/correspondence/{att_id}").status_code, 200)

        # تعليم وإلغاء شاهدها القائد + سجل التعديلات
        self.assertEqual(self.client.post("/api/records/correspondence/mark-seen", json={"ids": [cid]}).status_code, 200)
        self.assertEqual(self.client.post(f"/api/records/correspondence/{cid}/unmark-seen").status_code, 200)
        hist = self.client.get(f"/api/records/correspondence/{cid}/history")
        self.assertEqual(hist.status_code, 200, hist.text)
        self.assertGreaterEqual(len(hist.json()["items"]), 1)

    def test_07_phase2_dashboard_distribution_timeline_fixed_targets(self) -> None:
        # 1) Dashboard indicators & charts structure
        dash = self.client.get("/api/dashboard")
        self.assertEqual(dash.status_code, 200, dash.text)
        body = dash.json()["dashboard"]
        self.assertIn("indicators", body)
        self.assertIn("charts", body)

        # 2) Fixed targets GET/PUT
        br = self.client.post("/api/lookups/branch", json={"name": "فرع التوزيع الثابت"}).json()
        br_id = br["id"]
        put_ft = self.client.put("/api/distribution/fixed-targets", json={"branch": [br_id], "person": [], "position": []})
        self.assertEqual(put_ft.status_code, 200, put_ft.text)
        get_ft = self.client.get("/api/distribution/fixed-targets")
        self.assertEqual(get_ft.status_code, 200, get_ft.text)
        self.assertIn(br_id, get_ft.json().get("branch", []))

        # 3) Distribution timeline + export Excel
        up = self.client.post("/api/attachments/upload?kind=correspondence", files={"file": ("d.pdf", b"%PDF-1.4\nd", "application/pdf")}).json()
        rec = self.client.post("/api/records/correspondence", json={
            "type": "وارد",
            "number": "P2-DIST-1",
            "title": "مكاتبة توزيع إلكتروني",
            "correspondence_date": "2026-12-20",
            "status": "قيد المتابعة",
            "targets": {"branch": [br_id], "person": [], "position": []},
            "new_links": [{"name": up["name"], "link": up["link"], "description": ""}],
            "removed_ids": [],
        })
        self.assertEqual(rec.status_code, 200, rec.text)
        cid = rec.json()["id"]

        tl = self.client.get(f"/api/distribution/timeline?kind=correspondence&record_id={cid}&target_type=branch&target_id={br_id}")
        self.assertEqual(tl.status_code, 200, tl.text)
        self.assertIn("events", tl.json())

        exp = self.client.get("/api/distribution/export-excel?status=all")
        self.assertEqual(exp.status_code, 200)
        self.assertGreater(len(exp.content), 100)

        # 4) Custom follow-up report parameters
        rep = self.client.get("/api/followup/report-html?types=correspondence,signal")
        self.assertEqual(rep.status_code, 200)

    def test_08_phase3_visits_voyages_crew_stats(self) -> None:
        # 1) تجهيز بيانات الزيارة والطلعة
        comp = self.client.post("/api/lookups/company", json={"name": "شركة بحرية"}).json()
        vt = self.client.post("/api/lookups/visit_type", json={"name": "صيانة دورية"}).json()
        vcat = self.client.post("/api/lookups/voyage_category", json={"name": "تدريب بحري"}).json()
        crew = self.client.post("/api/lookups/voyage_crew", json={"name": "ملازم بحري سامي"}).json()

        up = self.client.post("/api/attachments/upload?kind=correspondence", files={"file": ("rep3.pdf", b"%PDF-1.4\nr3", "application/pdf")}).json()
        rec = self.client.post("/api/records/correspondence", json={
            "type": "صادر",
            "number": "P3-REP-1",
            "title": "تقرير نجاح تجريبي",
            "correspondence_date": "2026-12-20",
            "status": "مغلق",
            "new_links": [{"name": up["name"], "link": up["link"], "description": ""}],
            "removed_ids": [],
        }).json()
        rec_id = rec["id"]

        # 2) الزيارات: إنشاء + تعديل + ربط تقرير نجاح + ربط مكاتبة + فلترة
        v_add = self.client.post("/api/visits", json={
            "company_id": comp["id"],
            "visit_type_id": vt["id"],
            "subject": "زيارة صيانة دورية",
            "is_general": True,
            "start_date": "2026-12-10",
            "end_date": "2026-12-12",
            "notes": "زيارة اختبارية",
        })
        self.assertEqual(v_add.status_code, 200, v_add.text)
        vid = v_add.json()["id"]

        self.assertEqual(self.client.put(f"/api/visits/{vid}", json={
            "company_id": comp["id"],
            "visit_type_id": vt["id"],
            "subject": "زيارة صيانة معدلة",
            "is_general": True,
            "start_date": "2026-12-10",
            "end_date": "2026-12-12",
            "notes": "زيارة معدلة",
        }).status_code, 200)
        self.assertEqual(self.client.post(f"/api/visits/{vid}/links", json={"kind": "correspondence", "record_id": rec_id, "role": "success_report"}).status_code, 200)
        self.assertEqual(self.client.get(f"/api/visits?company_id={comp['id']}&report=has").status_code, 200)
        self.assertEqual(self.client.delete(f"/api/visits/{vid}/links?kind=correspondence&record_id={rec_id}&role=success_report").status_code, 200)

        # 3) الطلعات: إنشاء + بيانات الإبحار + المشاركون + كشف الطاقم + تقرير النجاح + الربط + الإحصاءات + Excel
        voy_add = self.client.post("/api/voyages", json={
            "name": "طلعة اختبارية 1",
            "topic": "مناورة تدريبية",
            "category_id": vcat["id"],
            "start_at": "2026-12-15 08:00:00",
            "end_at": "2026-12-15 16:00:00",
        })
        self.assertEqual(voy_add.status_code, 200, voy_add.text)
        voy_id = voy_add.json()["id"]

        self.assertEqual(self.client.put(f"/api/voyages/{voy_id}/sea-data", json={"sea_hours": 8.0, "nautical_miles": 45.5}).status_code, 200)
        self.assertEqual(self.client.put(f"/api/voyages/{voy_id}/members", json={"person_ids": [crew["id"]]}).status_code, 200)
        self.assertEqual(self.client.put(f"/api/voyages/{voy_id}/crew-list", json={"link": up["link"]}).status_code, 200)
        self.assertEqual(self.client.put(f"/api/voyages/{voy_id}/report", json={"record_id": rec_id}).status_code, 200)
        self.assertEqual(self.client.post(f"/api/voyages/{voy_id}/links", json={"kind": "correspondence", "record_id": rec_id}).status_code, 200)

        det = self.client.get(f"/api/voyages/{voy_id}")
        self.assertEqual(det.status_code, 200, det.text)
        self.assertEqual(len(det.json()["members"]), 1)

        st = self.client.get("/api/voyages/stats?period=all&sort_by=hours")
        self.assertEqual(st.status_code, 200, st.text)
        self.assertIn("ship", st.json())
        self.assertIn("persons", st.json())

        exp = self.client.get("/api/voyages/stats/export-excel?period=all")
        self.assertEqual(exp.status_code, 200)
        self.assertGreater(len(exp.content), 100)

        self.assertEqual(self.client.get(f"/api/crew-report/html?kind=voyage&voyage_id={voy_id}").status_code, 200)
        self.assertEqual(self.client.delete(f"/api/voyages/{voy_id}/links?kind=correspondence&record_id={rec_id}").status_code, 200)

    def test_09_phase4_lookups_positions_audit_export_backup_info(self) -> None:
        # 1) ترتيب القوائم (move) + الأعمال الإضافية والمصرّح لهم
        b1 = self.client.post("/api/lookups/branch", json={"name": "فرع أ"}).json()["id"]
        b2 = self.client.post("/api/lookups/branch", json={"name": "فرع ب"}).json()["id"]
        self.assertEqual(self.client.post(f"/api/lookups/branch/{b2}/move", json={"direction": -1}).status_code, 200)

        p1 = self.client.post("/api/lookups/person", json={"name": "نقيب محمود", "branch_id": b1}).json()["id"]
        pos1 = self.client.post("/api/lookups/position", json={"name": "ضابط أمن"}).json()["id"]

        self.assertEqual(self.client.put(f"/api/lookups/position/{pos1}/holders", json={"person_ids": [p1]}).status_code, 200)
        holders = self.client.get(f"/api/lookups/position/{pos1}/holders")
        self.assertEqual(holders.status_code, 200, holders.text)
        self.assertGreaterEqual(len(holders.json()["holders"]), 1)

        self.assertEqual(self.client.put(f"/api/lookups/person/{p1}/positions", json={"position_ids": [pos1]}).status_code, 200)
        ppos = self.client.get(f"/api/lookups/person/{p1}/positions")
        self.assertEqual(ppos.status_code, 200, ppos.text)
        self.assertIn(pos1, ppos.json()["position_ids"])

        # 2) فلاتر سجل التدقيق + تصدير Excel
        aud = self.client.get("/api/audit?date_from=2026-01-01&limit=50")
        self.assertEqual(aud.status_code, 200, aud.text)
        aexp = self.client.get("/api/audit/export-excel?limit=100")
        self.assertEqual(aexp.status_code, 200)
        self.assertGreater(len(aexp.content), 100)

        # 3) معلومات التخزين والنسخ الاحتياطي + فحص ملف ZIP قبل الاستعادة
        binfo = self.client.get("/api/backup/info")
        self.assertEqual(binfo.status_code, 200, binfo.text)
        self.assertIn("paths", binfo.json())
        self.assertIn("active_web_sessions", binfo.json())

        bak = self.client.post("/api/backup/quick?include_files=false")
        self.assertEqual(bak.status_code, 200)
        insp = self.client.post("/api/backup/inspect", files={"file": ("bak.zip", bak.content, "application/zip")})
        self.assertEqual(insp.status_code, 200, insp.text)

    def test_10_gov_security_hardening(self) -> None:
        from app import crypto_utils, database as db
        from web import server as web_server
        from fastapi.testclient import TestClient
        from sqlalchemy import text

        # 1) ترويسات الأمان الصارمة
        h = self.client.get("/api/health")
        self.assertEqual(h.status_code, 200)
        self.assertIn("Content-Security-Policy", h.headers)
        self.assertEqual(h.headers.get("Referrer-Policy"), "no-referrer")
        self.assertEqual(h.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertIn("no-store", h.headers.get("Cache-Control", ""))

        # 2) سياسة كلمة المرور القوية (8+ أحرف مع حروف وأرقام)
        for bad_pw in ("123456", "abcdefgh", "12345678"):
            r_bad = self.client.post("/api/users", json={
                "username": "weakuser", "full_name": "ضعيف", "password": bad_pw, "role": "editor",
            })
            self.assertEqual(r_bad.status_code, 400, f"Expected 400 for weak password {bad_pw!r}")

        # إنشاء محرر بكلمة مرور قوية والتحقق من منعه من سحب نسخة احتياطية
        r_ed = self.client.post("/api/users", json={
            "username": "editor_sec", "full_name": "محرر اختبار", "password": "EditorPass1", "role": "editor",
        })
        self.assertEqual(r_ed.status_code, 200, r_ed.text)
        c_ed = TestClient(web_server.app, base_url="http://127.0.0.1:8000")
        login_ed = c_ed.post("/api/auth/login", json={"username": "editor_sec", "password": "EditorPass1"})
        self.assertEqual(login_ed.status_code, 200)
        tok_ed = login_ed.json()["token"]
        self.assertEqual(c_ed.post("/api/backup/quick").status_code, 403)

        # 3) منع تمرير توكن الجلسة في رابط URL افتراضياً
        c_anon = TestClient(web_server.app, base_url="http://127.0.0.1:8000")
        b_qtok = c_anon.get(f"/api/bootstrap?token={tok_ed}")
        self.assertFalse(b_qtok.json()["authenticated"])

        # 4) قفل الحساب مؤقتاً بعد 5 محاولات دخول خاطئة
        for i in range(4):
            rf = c_anon.post("/api/auth/login", json={"username": "editor_sec", "password": f"WrongPass{i}"})
            self.assertEqual(rf.status_code, 401)
        rf5 = c_anon.post("/api/auth/login", json={"username": "editor_sec", "password": "WrongPass9"})
        self.assertEqual(rf5.status_code, 429)
        # حتى كلمة المرور الصحيحة تُرفض أثناء القفل
        rf6 = c_anon.post("/api/auth/login", json={"username": "editor_sec", "password": "EditorPass1"})
        self.assertEqual(rf6.status_code, 429)
        with web_server._LOGIN_LOCK:
            web_server._LOGIN_FAILS.clear()
            web_server._LOGIN_LOCKED_UNTIL.clear()

        # 5) انتهاء الجلسة تلقائياً عند الخمول
        with web_server._SESSIONS_LOCK:
            web_server._SESSIONS[tok_ed]["last_seen"] -= (web_server._session_idle_seconds() + 10)
        self.assertFalse(c_ed.get("/api/bootstrap").json()["authenticated"])

        # 6) النسخ الاحتياطي المشفّر بـ AES-256-GCM (إنشاء + فحص + رفض كلمة خطأ + استعادة)
        enc_bak = self.client.post(
            "/api/backup/quick?include_files=false",
            headers={"X-Backup-Password": "VaultPass2026"},
        )
        self.assertEqual(enc_bak.status_code, 200, enc_bak.text)
        self.assertTrue(crypto_utils.is_encrypted_backup(enc_bak.content))

        insp_no_pw = self.client.post(
            "/api/backup/inspect",
            files={"file": ("bak.csbak", enc_bak.content, "application/octet-stream")},
        )
        self.assertEqual(insp_no_pw.status_code, 200)
        self.assertTrue(insp_no_pw.json().get("requires_password"))

        insp_bad_pw = self.client.post(
            "/api/backup/inspect",
            files={"file": ("bak.csbak", enc_bak.content, "application/octet-stream")},
            data={"password": "WrongPassword99"},
        )
        self.assertEqual(insp_bad_pw.status_code, 400)

        insp_ok = self.client.post(
            "/api/backup/inspect",
            files={"file": ("bak.csbak", enc_bak.content, "application/octet-stream")},
            data={"password": "VaultPass2026"},
        )
        self.assertEqual(insp_ok.status_code, 200, insp_ok.text)
        self.assertTrue(insp_ok.json().get("encrypted"))

        # 7) توليد شهادة TLS محلية لـ HTTPS
        cert_p, key_p = crypto_utils.ensure_local_tls_cert(cert_dir=db.DATA_DIR / "certs", lan_ips=["192.168.1.50"], hostname="gov-srv")
        self.assertTrue(cert_p.exists() and b"BEGIN CERTIFICATE" in cert_p.read_bytes())
        self.assertTrue(key_p.exists() and b"BEGIN PRIVATE KEY" in key_p.read_bytes())

        # 8) العلامة المائية (DLP Watermark) في تقارير الطباعة
        rep_html = self.client.get("/api/followup/report-html")
        self.assertEqual(rep_html.status_code, 200)
        self.assertIn("dlp-watermark", rep_html.text)
        self.assertIn("admin", rep_html.text)

        # 9) التحقق من سلامة سجل العمليات واكتشاف التلاعب المباشر في SQLite
        v_ok = self.client.get("/api/audit/verify")
        self.assertEqual(v_ok.status_code, 200, v_ok.text)
        self.assertTrue(v_ok.json()["ok"])
        self.assertGreater(v_ok.json()["verified_rows"], 0)

        # محاكاة تلاعب مباشر بسطر في جدول audit_log
        with db.Session() as s:
            aid = s.execute(text("SELECT audit_id FROM audit_chain ORDER BY audit_id DESC LIMIT 1")).scalar()
            s.execute(text("UPDATE audit_log SET details = 'TAMPERED' WHERE id = :aid"), {"aid": aid})
            s.commit()
        v_bad = self.client.get("/api/audit/verify")
        self.assertEqual(v_bad.status_code, 200)
        self.assertFalse(v_bad.json()["ok"])
        self.assertGreaterEqual(v_bad.json()["issues_count"], 1)

    def test_11_desktop_parity_extras(self) -> None:
        # 1) جهات متعددة (directed_entity_ids / recipient_entity_ids) + فلترة الجهة الموجه إليها والصادر إليها
        e1 = self.client.post("/api/lookups/entity", json={"name": "قيادة الأسطول"}).json()["id"]
        e2 = self.client.post("/api/lookups/entity", json={"name": "إدارة الإمداد"}).json()["id"]
        dep = self.client.post("/api/lookups/department", json={"name": "قسم الملاحة"}).json()["id"]

        r_in = self.client.post("/api/records/correspondence", json={
            "type": "وارد",
            "number": "PAR-101",
            "title": "مكاتبة متعددة الجهات",
            "date": "2026-12-20",
            "origin_entity_id": e1,
            "directed_entity_ids": [e1, e2],
            "department_id": dep,
            "new_links": [{"name": "in.pdf", "link": "https://example.local/in.pdf"}],
        })
        self.assertEqual(r_in.status_code, 200, r_in.text)
        cid_in = r_in.json()["id"]
        det = self.client.get(f"/api/records/correspondence/{cid_in}").json()
        self.assertEqual(set(det["entity_ids"]["directed"]), {e1, e2})
        self.assertEqual(det["department_id"], dep)

        r_out = self.client.post("/api/records/correspondence", json={
            "type": "صادر",
            "number": "PAR-102",
            "title": "صادر لعدة جهات",
            "date": "2026-12-20",
            "recipient_entity_ids": [e1, e2],
            "new_links": [{"name": "out.pdf", "link": "https://example.local/out.pdf"}],
        })
        self.assertEqual(r_out.status_code, 200, r_out.text)
        cid_out = r_out.json()["id"]
        flt = self.client.get(f"/api/records/correspondence?recipient_entity_id={e2}")
        self.assertEqual(flt.status_code, 200, flt.text)
        self.assertTrue(any(row["id"] == cid_out for row in flt.json()["rows"]))

        # 2) استعلام الزيارات والطلعات المرتبطة بسجل
        vv = self.client.get(f"/api/records/correspondence/{cid_in}/visits-voyages")
        self.assertEqual(vv.status_code, 200, vv.text)
        self.assertIn("visits", vv.json())
        self.assertIn("voyages", vv.json())

        # 3) سجل التعيينات السابقة للعمل الإضافي
        pos = self.client.post("/api/lookups/position", json={"name": "ضابط مناوب"}).json()["id"]
        per = self.client.post("/api/lookups/person", json={"name": "ملازم كريم"}).json()["id"]
        self.assertEqual(self.client.put(f"/api/lookups/position/{pos}/holders", json={"person_ids": [per]}).status_code, 200)
        hist = self.client.get(f"/api/lookups/position/{pos}/history")
        self.assertEqual(hist.status_code, 200, hist.text)
        self.assertGreaterEqual(len(hist.json()["history"]), 1)

        # 4) أخذ نسخة أسبوعية الآن يدوياً
        wk = self.client.post("/api/backup/weekly-now")
        self.assertEqual(wk.status_code, 200, wk.text)
        self.assertTrue(wk.json()["ok"])
        self.assertTrue(wk.json()["filename"])

    def test_12_csrf_origin_guard_and_desktop_security_parity(self):
        # 1) حماية CSRF: رفض Origin خارجي أو null بدون X-Session-Token
        bad_origin = self.client.post(
            "/api/lookups/entity",
            json={"name": "جهة CSRF"},
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(bad_origin.status_code, 403, bad_origin.text)

        null_origin = self.client.post(
            "/api/lookups/entity",
            json={"name": "جهة Null"},
            headers={"Origin": "null"},
        )
        self.assertEqual(null_origin.status_code, 403, null_origin.text)

        # نفس الأصل (Origin يطابق Host) يُقبل
        same_origin = self.client.post(
            "/api/lookups/entity",
            json={"name": "جهة نفس الأصل"},
            headers={"Origin": "http://127.0.0.1:8000"},
        )
        self.assertEqual(same_origin.status_code, 200, same_origin.text)

        # 2) قفل تسجيل الدخول في طبقة الخدمات لنسخة الديسكتوب (5 محاولات)
        from app import crew_report, follow_report, security as app_sec, services as app_sv
        app_sv.reset_login_lockout("admin")
        for _ in range(5):
            ok, _msg = app_sv.authenticate("admin", "WrongPass99", enforce_lockout=True)
            self.assertFalse(ok)
        ok_locked, msg_locked = app_sv.authenticate("admin", "password123", enforce_lockout=True)
        self.assertFalse(ok_locked)
        self.assertIn("قفل", msg_locked)
        app_sv.reset_login_lockout("admin")
        ok_after, _ = app_sv.authenticate("admin", "password123", enforce_lockout=True)
        self.assertTrue(ok_after)

        # 3) تصدير وفحص واستعادة نسخة احتياطية مشفّرة (.csbak) لنسخة الديسكتوب
        with tempfile.TemporaryDirectory(prefix="corr_csbak_") as td:
            csbak_path = Path(td) / "desktop_test.csbak"
            out = app_sv.export_encrypted_backup_archive(csbak_path, "StrongBak123!", include_files=False)
            self.assertTrue(out.is_file())
            self.assertTrue(app_sv.is_encrypted_backup_file(out))
            with self.assertRaises(app_sec.AppError):
                app_sv.inspect_backup_archive(out, password="")
            with self.assertRaises(app_sec.AppError):
                app_sv.inspect_backup_archive(out, password="WrongPassword1!")
            manifest = app_sv.inspect_backup_archive(out, password="StrongBak123!")
            self.assertEqual(manifest.get("app"), "CorrespondenceSystem")

        # 4) ختم ردع التسريب (DLP) في تقارير الديسكتوب (المتابعة والطاقم)
        from datetime import datetime
        f_html = follow_report.build_html(
            {k: [] for k in follow_report.TYPES},
            {"title": "تقرير", "generated_at": datetime(2026, 12, 24, 10, 0), "by": "المدير",
             "filters": "الكل", "types": set(follow_report.TYPES)},
        )
        self.assertIn("سري — للاستخدام الداخلي فقط", f_html)
        c_html = crew_report.build_html(
            {"title": "تقرير طاقم", "meta": {"generated_at": datetime(2026, 12, 24, 10, 0), "by": "المدير", "filters": ""},
             "sections": [{"heading": "قسم", "columns": ["م"], "rows": [["1"]]}]},
        )
        self.assertIn("سري — للاستخدام الداخلي فقط", c_html)

    def test_13_waves_1_to_5_full_parity(self):
        # Wave 1: duplicate check + code + response_required filter + review summary
        e1 = self.client.post("/api/lookups/entity", json={"name": "جهة موجة 1"}).json()["id"]
        c_res = self.client.post("/api/records/correspondence", json={
            "type": "وارد",
            "number": "W1-900",
            "code": "COD-900",
            "title": "مكاتبة فحص الموجة الأولى",
            "date": "2026-12-20",
            "origin_entity_id": e1,
            "response_required": True,
            "new_links": [{"name": "w1.pdf", "link": "https://example.local/w1.pdf"}],
        })
        self.assertEqual(c_res.status_code, 200, c_res.text)
        cid = c_res.json()["id"]

        det = self.client.get(f"/api/records/correspondence/{cid}")
        self.assertEqual(det.status_code, 200, det.text)
        self.assertEqual(det.json()["code"], "COD-900")
        self.assertIn("review", det.json())

        dup = self.client.get("/api/records/correspondence/check-duplicate?ctype=وارد&number=W1-900")
        self.assertEqual(dup.status_code, 200, dup.text)
        self.assertTrue(any(d["id"] == cid for d in dup.json()["duplicates"]))

        req_flt = self.client.get("/api/records/correspondence?response_required=true")
        self.assertEqual(req_flt.status_code, 200, req_flt.text)
        self.assertTrue(any(r["id"] == cid for r in req_flt.json()["rows"]))

        # Wave 2: followup Excel export + view_as field in /api/followup
        fu = self.client.get("/api/followup")
        self.assertEqual(fu.status_code, 200, fu.text)
        self.assertIn("view_as", fu.json())

        fu_xl = self.client.get("/api/followup/export-excel?tab=all")
        self.assertEqual(fu_xl.status_code, 200, fu_xl.text)
        self.assertIn("spreadsheetml", fu_xl.headers.get("content-type", ""))

        # Wave 3: visits extended filters, voyages warnings/filters, lookup usage, auto_backup_dir
        vis = self.client.get("/api/visits?scope=general")
        self.assertEqual(vis.status_code, 200, vis.text)

        voy = self.client.get("/api/voyages?date_from=2026-01-01&date_to=2026-12-31")
        self.assertEqual(voy.status_code, 200, voy.text)
        for vrow in voy.json()["rows"]:
            self.assertIn("warnings", vrow)

        usg = self.client.get(f"/api/lookups/entity/{e1}/usage")
        self.assertEqual(usg.status_code, 200, usg.text)
        self.assertIn("usage", usg.json())

        binfo = self.client.get("/api/backup/info")
        self.assertEqual(binfo.status_code, 200, binfo.text)
        self.assertIn("auto_backup_dir", binfo.json()["paths"])

        with tempfile.TemporaryDirectory(prefix="corr_autobak_") as td:
            adir = self.client.put("/api/backup/auto-dir", json={"path": td})
            self.assertEqual(adir.status_code, 200, adir.text)
            self.assertTrue(adir.json()["ok"])

        # Wave 4 & 5 static guards: TS AES-256-GCM + audit_chain + DLP + @media print + UX helpers
        root = Path(__file__).resolve().parent.parent
        ts_store = (root / "src" / "server" / "store.ts").read_text(encoding="utf-8")
        ts_rep = (root / "src" / "server" / "reports.ts").read_text(encoding="utf-8")
        css_src = (root / "web" / "static" / "styles.css").read_text(encoding="utf-8")
        js_src = (root / "web" / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn("export function encryptBackupBytes", ts_store)
        self.assertIn("verifyAuditChain()", ts_store)
        self.assertIn("dlp-watermark", ts_rep)
        self.assertIn("@media print", css_src)
        self.assertIn("function openRecordAttachments", js_src)
        self.assertIn("function renderViewAsBannerHtml", js_src)
        self.assertIn("تنبيه خمول الجلسة", js_src)


if __name__ == "__main__":
    unittest.main()
