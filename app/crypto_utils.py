"""أدوات التشفير والتحقق الأمني (تشفير النسخ الاحتياطي AES-256-GCM، شهادات TLS المحلية، وسلسلة سلامة سجل العمليات)."""
from __future__ import annotations

import datetime as _dt
import hashlib
import hmac
import ipaddress
import os
import secrets
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.x509.oid import NameOID
from sqlalchemy import text

from . import database as db
from .security import AppError

BACKUP_MAGIC = b"CSBAK1\x00\x01"
_BACKUP_KDF_ITERS = 300_000
_MIN_BACKUP_PASS_LEN = 8


# ---------------------------------------------------------------- AES-256-GCM Backup Encryption
def is_encrypted_backup(data: bytes) -> bool:
    return isinstance(data, (bytes, bytearray)) and data[: len(BACKUP_MAGIC)] == BACKUP_MAGIC


def _derive_backup_key(password: str, salt: bytes) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _BACKUP_KDF_ITERS, dklen=32)


def encrypt_backup_bytes(plain_zip: bytes, password: str) -> bytes:
    pwd = (password or "").strip()
    if len(pwd) < _MIN_BACKUP_PASS_LEN:
        raise AppError(f"كلمة مرور تشفير النسخة الاحتياطية يجب ألا تقل عن {_MIN_BACKUP_PASS_LEN} أحرف.")
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(12)
    key = _derive_backup_key(pwd, salt)
    ct = AESGCM(key).encrypt(nonce, plain_zip, BACKUP_MAGIC)
    return BACKUP_MAGIC + salt + nonce + ct


def decrypt_backup_bytes(blob: bytes, password: str) -> bytes:
    if not is_encrypted_backup(blob):
        return blob
    if len(blob) < len(BACKUP_MAGIC) + 16 + 12 + 16:
        raise AppError("ملف النسخة الاحتياطية المشفّرة تالف أو غير مكتمل.")
    pwd = (password or "").strip()
    if not pwd:
        raise AppError("هذه النسخة الاحتياطية مشفّرة. أدخل كلمة مرور فك التشفير أولاً.")
    off = len(BACKUP_MAGIC)
    salt = blob[off : off + 16]
    nonce = blob[off + 16 : off + 28]
    ct = blob[off + 28 :]
    key = _derive_backup_key(pwd, salt)
    try:
        return AESGCM(key).decrypt(nonce, ct, BACKUP_MAGIC)
    except InvalidTag as exc:
        raise AppError("كلمة مرور النسخة الاحتياطية غير صحيحة أو الملف تعرّض للتعديل.") from exc


# ---------------------------------------------------------------- Local Self-Signed TLS Certificate
def ensure_local_tls_cert(
    cert_dir: Path | None = None,
    lan_ips: list[str] | None = None,
    hostname: str = "",
) -> tuple[Path, Path]:
    """إنشاء (أو إعادة استخدام) شهادة TLS محلية لتشفير اتصال HTTPS على الشبكة الداخلية."""
    target_dir = Path(cert_dir) if cert_dir else (db.DATA_DIR / "certs")
    target_dir.mkdir(parents=True, exist_ok=True)
    cert_path = target_dir / "server.crt"
    key_path = target_dir / "server.key"

    if cert_path.exists() and key_path.exists() and cert_path.stat().st_size > 0 and key_path.stat().st_size > 0:
        return cert_path, key_path

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, "CorrespondenceSystem Local"),
        x509.NameAttribute(NameOID.COMMON_NAME, hostname or "localhost"),
    ])

    sans: list[x509.GeneralName] = [
        x509.DNSName("localhost"),
        x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
        x509.IPAddress(ipaddress.ip_address("::1")),
    ]
    if hostname and hostname.lower() != "localhost":
        sans.append(x509.DNSName(hostname))
    for ip_str in (lan_ips or []):
        try:
            sans.append(x509.IPAddress(ipaddress.ip_address(ip_str)))
        except ValueError:
            pass

    now = _dt.datetime.now(_dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - _dt.timedelta(days=1))
        .not_valid_after(now + _dt.timedelta(days=825))
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(private_key, hashes.SHA256())
    )

    key_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)

    key_path.write_bytes(key_pem)
    cert_path.write_bytes(cert_pem)
    if os.name != "nt":
        try:
            os.chmod(key_path, 0o600)
        except OSError:
            pass
    return cert_path, key_path


# ---------------------------------------------------------------- Tamper-Evident Audit Chain
def _audit_key_path() -> Path:
    return db.DATA_DIR / ".audit_key"


def _get_or_create_audit_key() -> bytes:
    kp = _audit_key_path()
    kp.parent.mkdir(parents=True, exist_ok=True)
    if kp.exists():
        raw = kp.read_bytes()
        if len(raw) >= 32:
            return raw[:32]
    key = secrets.token_bytes(32)
    kp.write_bytes(key)
    if os.name != "nt":
        try:
            os.chmod(kp, 0o600)
        except OSError:
            pass
    return key


def ensure_audit_chain_table(session_or_conn=None) -> None:
    ddl = text(
        "CREATE TABLE IF NOT EXISTS audit_chain ("
        "  audit_id INTEGER PRIMARY KEY,"
        "  prev_hash TEXT NOT NULL,"
        "  row_hash TEXT NOT NULL"
        ")"
    )
    if session_or_conn is not None:
        session_or_conn.execute(ddl)
    else:
        with db.Session() as s:
            s.execute(ddl)
            s.commit()


def _compute_audit_row_hash(
    key: bytes,
    prev_hash: str,
    audit_id: int,
    timestamp: Any,
    user_id: int | None,
    username: str,
    action: str,
    entity: str,
    entity_id: int | None,
    details: str,
) -> str:
    ts_str = timestamp.strftime("%Y-%m-%d %H:%M:%S") if isinstance(timestamp, _dt.datetime) else str(timestamp or "")[:19]
    payload = "|".join([
        prev_hash,
        str(audit_id),
        ts_str,
        str(user_id if user_id is not None else ""),
        str(username or ""),
        str(action or ""),
        str(entity or ""),
        str(entity_id if entity_id is not None else ""),
        str(details or ""),
    ]).encode("utf-8")
    return hmac.new(key, payload, hashlib.sha256).hexdigest()


def sign_audit_row(session, row: db.AuditLog) -> None:
    """توقيع سطر سجل العمليات وربطه بالسلسلة داخل نفس المعاملة."""
    ensure_audit_chain_table(session)
    session.flush()
    prev = session.execute(
        text("SELECT row_hash FROM audit_chain ORDER BY audit_id DESC LIMIT 1")
    ).scalar()
    prev_hash = str(prev) if prev else "GENESIS"
    key = _get_or_create_audit_key()
    rh = _compute_audit_row_hash(
        key,
        prev_hash,
        int(row.id),
        row.timestamp,
        row.user_id,
        row.username or "",
        row.action or "",
        row.entity or "",
        row.entity_id,
        row.details or "",
    )
    session.execute(
        text("INSERT OR REPLACE INTO audit_chain (audit_id, prev_hash, row_hash) VALUES (:aid, :ph, :rh)"),
        {"aid": int(row.id), "ph": prev_hash, "rh": rh},
    )


def verify_audit_chain() -> dict[str, Any]:
    """التحقق من سلامة سلسلة سجل العمليات واكتشاف أي تعديل أو حذف مباشر في قاعدة البيانات."""
    ensure_audit_chain_table()
    key = _get_or_create_audit_key()
    issues: list[dict[str, Any]] = []
    with db.Session() as s:
        total_audit = int(s.execute(text("SELECT COUNT(*) FROM audit_log")).scalar() or 0)
        chain_rows = s.execute(
            text("SELECT audit_id, prev_hash, row_hash FROM audit_chain ORDER BY audit_id ASC")
        ).fetchall()
        expected_prev = "GENESIS"
        verified = 0
        for aid, prev_hash, stored_hash in chain_rows:
            if prev_hash != expected_prev:
                issues.append({"audit_id": aid, "reason": "انقطاع في تسلسل السلسلة (حذف أو إعادة ترتيب محتمل)."})
            row = s.get(db.AuditLog, int(aid))
            if row is None:
                issues.append({"audit_id": aid, "reason": "السطر محذوف من جدول audit_log رغم وجود توقيعه."})
                expected_prev = str(stored_hash)
                continue
            actual = _compute_audit_row_hash(
                key,
                str(prev_hash),
                int(row.id),
                row.timestamp,
                row.user_id,
                row.username or "",
                row.action or "",
                row.entity or "",
                row.entity_id,
                row.details or "",
            )
            if not hmac.compare_digest(actual, str(stored_hash)):
                issues.append({"audit_id": aid, "reason": "تم تعديل محتوى سجل العمليات بعد تسجيله."})
            else:
                verified += 1
            expected_prev = str(stored_hash)

    return {
        "ok": len(issues) == 0,
        "total_audit_rows": total_audit,
        "chained_rows": len(chain_rows),
        "verified_rows": verified,
        "issues_count": len(issues),
        "issues": issues[:50],
    }
