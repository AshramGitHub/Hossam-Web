"""اختبارات المرحلة 1 (تأمين الأساسيات): منع التنفيذيات وfile://، تعقيم صيغ Excel/CSV، حماية المسار القديم، وصلاحية تصدير سجل التدقيق."""
from __future__ import annotations

import ast
import inspect
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app import links, textutil
from app.security import AppError


class TestLinksSecurity(unittest.TestCase):
    def test_blocks_file_urls(self):
        for bad in ("file:///C:/test.pdf", "FILE://server/share/a.pdf"):
            with self.assertRaises(AppError):
                links.validate_link(bad)
            with self.assertRaises(AppError):
                links.check_safe_launch(bad)
            self.assertFalse(links.is_url(bad))

    def test_blocks_dangerous_extensions(self):
        for ext in (".exe", ".bat", ".cmd", ".ps1", ".vbs", ".lnk", ".hta", ".scr", ".msi", ".js"):
            for path in (rf"C:\docs\evil{ext}", rf"\\server\share\evil{ext}"):
                with self.assertRaises(AppError, msg=path):
                    links.validate_link(path)
                with self.assertRaises(AppError, msg=path):
                    links.check_safe_launch(path)

    def test_allows_safe_extensions_and_http_urls(self):
        for ok in (
            r"Z:\المكاتبات\خطاب.pdf",
            r"\\server\share\كشف.xlsx",
            r"C:\scans\img.PNG",
            r"C:\docs\report.docx",
            "https://intranet.local/doc/123",
            "http://server/file.pdf",
        ):
            self.assertEqual(links.validate_link(ok), ok)
            links.check_safe_launch(ok)

    def test_directory_allowed_but_extensionless_file_blocked_at_launch(self):
        with tempfile.TemporaryDirectory() as td:
            links.check_safe_launch(td)
            noext = Path(td) / "README"
            noext.write_text("hi", encoding="utf-8")
            with self.assertRaises(AppError):
                links.check_safe_launch(str(noext))


class TestSpreadsheetSanitization(unittest.TestCase):
    def test_neutralizes_formula_prefixes(self):
        for payload in ("=CMD|' /C calc'!A0", "+1+1", "-2+3", "@SUM(1+1)", "\t=1+1", "\r=1+1", "  =HYPERLINK()"):
            cleaned = textutil.sanitize_spreadsheet_cell(payload)
            self.assertTrue(cleaned.startswith("'"), f"Expected leading quote for {payload!r}, got {cleaned!r}")
            self.assertEqual(cleaned[1:], payload)

    def test_preserves_safe_values(self):
        for safe_val in ("مكاتبة عاجلة", "123/2026", "—", "", None, 42, -5, 3.14):
            self.assertEqual(textutil.sanitize_spreadsheet_cell(safe_val), safe_val)


class TestLegacyAttachmentTraversal(unittest.TestCase):
    def test_blocks_traversal_and_absolute_paths(self):
        try:
            from app import attachment_store as astore, database
        except ImportError:
            self.skipTest("SQLAlchemy not installed in this environment")
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            with mock.patch.object(database, "DATA_DIR", base):
                for bad in ("../secret.txt", r"..\..\Windows\win.ini", r"C:\Windows\win.ini", "/etc/passwd", ""):
                    with self.assertRaises(AppError, msg=bad):
                        astore.target_for("file", "", bad)
                good = astore.target_for("file", "", "attachments/doc.pdf")
                self.assertTrue(Path(good).is_relative_to(base.resolve()))


class TestStaticSecurityGuards(unittest.TestCase):
    def _parse(self, rel_path: str) -> ast.Module:
        p = Path(__file__).resolve().parent.parent / rel_path
        return ast.parse(p.read_text(encoding="utf-8"))

    def test_export_audit_requires_view_audit(self):
        tree = self._parse("app/reports.py")
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "export_audit")
        src = ast.unparse(fn)
        self.assertIn("require('view_audit')", src)

    def test_open_target_and_open_crew_list_call_check_safe_launch(self):
        for rel, fname in (("app/services.py", "_open_target"), ("app/voyages.py", "open_crew_list")):
            tree = self._parse(rel)
            fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == fname)
            src = ast.unparse(fn)
            self.assertIn("links.check_safe_launch(target)", src)


if __name__ == "__main__":
    unittest.main()
