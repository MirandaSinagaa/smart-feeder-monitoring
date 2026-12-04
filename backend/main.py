import base64
import csv
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import smtplib
import sqlite3
import time
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token
from google.oauth2.service_account import Credentials
import gspread
import httpx
from pydantic import BaseModel

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# Memuat environment variables sebelum mengimpor modul internal lainnya
env_file = os.path.join(BASE_DIR, ".env")
if os.path.exists(env_file):
    load_dotenv(env_file)
else:
    load_dotenv()

from cultivation import (  # noqa: E402
    _load_sheet_cache,
    _merge_local_records,
    _parse_sheet_table_rows,
    clean_num,
    parse_logbook_date,
    register_change_callback,
    router as cultivation_router,
)

WITA_TZ = ZoneInfo("Asia/Makassar")


def now_wita() -> datetime:
    return datetime.now(WITA_TZ)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


app = FastAPI(
    title="Smart Feeder Bioflok Monitoring API",
    description="Backend FastAPI untuk monitoring kualitas air kolam bioflok, IoT ESP32 Dev V4, dan Google Sheets",
    version="1.3.0",
)

# CORS: Izinkan akses dari frontend Vite React lokal maupun domain deployment cloud
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:4173",
        "http://127.0.0.1:4173",
    ],
    allow_origin_regex=r"https?://.*",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(cultivation_router)

CREDENTIALS_PATH = os.path.join(BASE_DIR, "credentials.json")
DB_PATH = os.path.join(BASE_DIR, "bioflok.db")
SENSOR_SPREADSHEET_ID = os.getenv("SENSOR_SPREADSHEET_ID", "1hrqOnqM0PQONt02FyOPd74pusY-AvX_NsOvLNye2qcw")
LOGBOOK_SPREADSHEET_ID = os.getenv("SPREADSHEET_ID", "1-5Twlt3EUlWii5_3bXzSlF7qPSkBSQ2_FRHkLLkGdEg")
SPREADSHEET_ID = SENSOR_SPREADSHEET_ID

GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "").strip()
ESP32_GATEWAY_URL = os.getenv("ESP32_GATEWAY_URL", "").strip()
ESP32_API_KEY = os.getenv("ESP32_API_KEY", "").strip()

# Scope Read & Write untuk Google Sheets
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

# Inisialisasi Google Sheets Client (Dukungan file credentials.json lokal & ENV GOOGLE_CREDENTIALS cloud)
gspread_client = None
try:
    google_creds_json = os.getenv("GOOGLE_CREDENTIALS") or os.getenv("GCP_SERVICE_ACCOUNT_JSON")
    if google_creds_json:
        creds_info = json.loads(google_creds_json)
        creds = Credentials.from_service_account_info(creds_info, scopes=SCOPES)
        gspread_client = gspread.authorize(creds)
    elif os.path.exists("/etc/secrets/credentials.json"):
        creds = Credentials.from_service_account_file("/etc/secrets/credentials.json", scopes=SCOPES)
        gspread_client = gspread.authorize(creds)
    elif os.path.exists(CREDENTIALS_PATH):
        creds = Credentials.from_service_account_file(CREDENTIALS_PATH, scopes=SCOPES)
        gspread_client = gspread.authorize(creds)
except Exception as e:
    print(f"Warning: Gagal menginisialisasi kredensial Google Sheets: {e}")

# Konfigurasi Pengiriman Email SMTP (hanya dari environment variables, tanpa fallback secret di source code)
SMTP_SERVER = os.getenv("SMTP_SERVER", "smtp.gmail.com").strip()
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_EMAIL = os.getenv("SMTP_EMAIL", "").strip()
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "").strip()

PBKDF2_PREFIX = "pbkdf2_sha256"
PBKDF2_ITERATIONS = 200_000
OTP_EXPIRY_MINUTES = 10
OTP_MAX_ATTEMPTS = 5
TOKEN_EXPIRY_SECONDS = 24 * 3600


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS)
    return f"{PBKDF2_PREFIX}${PBKDF2_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored_hash: Optional[str]) -> bool:
    if not stored_hash or not password or stored_hash.startswith("!"):
        return False
    parts = stored_hash.split("$")
    if len(parts) != 4 or parts[0] != PBKDF2_PREFIX:
        return False
    try:
        iterations = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected_digest = bytes.fromhex(parts[3])
    except Exception:
        return False
    computed = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)
    return hmac.compare_digest(computed, expected_digest)


def _get_auth_secret() -> bytes:
    env_secret = os.getenv("AUTH_SECRET_KEY", "").strip()
    if env_secret:
        return env_secret.encode("utf-8")

    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM app_config WHERE key = 'auth_secret_key'")
        row = cursor.fetchone()
        if row and row["value"]:
            return row["value"].encode("utf-8")
        generated = secrets.token_hex(32)
        cursor.execute(
            "INSERT OR REPLACE INTO app_config (key, value) VALUES ('auth_secret_key', ?)",
            (generated,),
        )
        conn.commit()
        return generated.encode("utf-8")
    finally:
        conn.close()


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode(data + padding)


def create_access_token(user_id: int, email: str, auth_method: str = "password") -> str:
    header = _b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    now_ts = int(now_utc().timestamp())
    payload = _b64url_encode(
        json.dumps(
            {
                "sub": str(user_id),
                "email": email,
                "auth_method": auth_method,
                "iat": now_ts,
                "exp": now_ts + TOKEN_EXPIRY_SECONDS,
            },
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing_input = f"{header}.{payload}".encode("ascii")
    sig = hmac.new(_get_auth_secret(), signing_input, hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64url_encode(sig)}"


def verify_access_token(token: str) -> Dict[str, Any]:
    try:
        parts = (token or "").strip().split(".")
        if len(parts) != 3:
            raise ValueError("Format token tidak valid")
        signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
        expected_sig = hmac.new(_get_auth_secret(), signing_input, hashlib.sha256).digest()
        provided_sig = _b64url_decode(parts[2])
        if not hmac.compare_digest(expected_sig, provided_sig):
            raise ValueError("Signature token tidak valid")
        payload = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(now_utc().timestamp()):
            raise ValueError("Token telah kedaluwarsa")
        return payload
    except Exception as exc:
        raise HTTPException(status_code=401, detail=f"Token autentikasi tidak valid: {str(exc)}")


def _extract_optional_bearer_payload(request: Optional[Request]) -> Optional[Dict[str, Any]]:
    if request is None:
        return None
    auth_header = request.headers.get("Authorization")
    if not auth_header:
        return None
    if not auth_header.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="Format header Authorization harus 'Bearer <token>'.")
    token = auth_header[7:].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Token autentikasi kosong.")
    return verify_access_token(token)


def send_otp_email(recipient_email: str, recipient_name: str, otp_code: str):
    if not SMTP_EMAIL or not SMTP_PASSWORD:
        raise RuntimeError(
            "Konfigurasi SMTP belum diatur. Pastikan environment variables SMTP_EMAIL dan SMTP_PASSWORD tersedia."
        )

    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"[Smart Feeder Bioflok] Kode Verifikasi: {otp_code}"
    msg["From"] = f"Smart Feeder Bioflok <{SMTP_EMAIL}>"
    msg["To"] = recipient_email

    text_content = f"""Halo {recipient_name},

Kami menerima permintaan pengaturan ulang kata sandi untuk akun portal monitoring kolam bioflok Anda.

Kode Verifikasi (OTP) Anda adalah: {otp_code}

Kode verifikasi ini berlaku selama {OTP_EXPIRY_MINUTES} menit. Jangan berikan kode ini kepada siapa pun.
Jika Anda tidak meminta pengaturan ulang ini, abaikan email ini.

Salam,
Tim IoT Smart Feeder Kolam C
Living Lab - Universitas Pendidikan Ganesha & Dago Engineering
"""

    html_content = f"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8">
</head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; background-color: #f1f5f9; margin: 0; padding: 24px;">
  <div style="max-width: 520px; margin: 0 auto; background: #ffffff; border-radius: 16px; overflow: hidden; box-shadow: 0 4px 12px rgba(0,0,0,0.06); border: 1px solid #e2e8f0;">
    <div style="background: linear-gradient(135deg, #0f172a 0%, #1e3a8a 100%); padding: 28px; text-align: center;">
      <h2 style="color: #ffffff; margin: 0 0 6px 0; font-size: 20px; font-weight: 800; letter-spacing: 0.5px;">SMART FEEDER KOLAM C</h2>
      <p style="color: #93c5fd; margin: 0; font-size: 13px;">Sistem Monitoring Bioflok &amp; Kualitas Air Realtime</p>
    </div>
    <div style="padding: 32px 28px;">
      <h3 style="color: #1e293b; margin-top: 0; font-size: 18px;">Permintaan Pengaturan Ulang Kata Sandi</h3>
      <p style="color: #475569; font-size: 14px; line-height: 1.6;">
        Halo <strong>{recipient_name}</strong>,<br>
        Kami menerima permintaan untuk mengatur ulang kata sandi akun pengelola kolam bioflok Anda. Gunakan kode verifikasi di bawah ini:
      </p>
      <div style="background: #eff6ff; border: 2px dashed #3b82f6; border-radius: 12px; padding: 20px; text-align: center; margin: 24px 0;">
        <span style="display: block; color: #1e40af; font-size: 12px; font-weight: 700; text-transform: uppercase; margin-bottom: 6px; letter-spacing: 1px;">Kode Verifikasi (OTP)</span>
        <span style="font-family: 'Courier New', Courier, monospace; font-size: 34px; font-weight: 800; color: #1e3a8a; letter-spacing: 8px;">{otp_code}</span>
      </div>
      <p style="color: #64748b; font-size: 13px; line-height: 1.5;">
        Kode verifikasi ini berlaku selama <strong>{OTP_EXPIRY_MINUTES} menit</strong>.<br>
        Jika Anda tidak merasa melakukan permintaan ini, abaikan email ini dan kata sandi Anda akan tetap aman.
      </p>
    </div>
    <div style="background: #f8fafc; border-top: 1px solid #e2e8f0; padding: 18px; text-align: center;">
      <p style="color: #94a3b8; font-size: 11px; margin: 0;">
        Living Lab &bull; Universitas Pendidikan Ganesha &amp; Dago Engineering<br>
        IoT Smart Feeder Bioflok System
      </p>
    </div>
  </div>
</body>
</html>"""

    msg.attach(MIMEText(text_content, "plain", "utf-8"))
    msg.attach(MIMEText(html_content, "html", "utf-8"))

    if SMTP_PORT == 465:
        with smtplib.SMTP_SSL(SMTP_SERVER, SMTP_PORT, timeout=15) as server:
            server.login(SMTP_EMAIL, SMTP_PASSWORD)
            server.sendmail(SMTP_EMAIL, [recipient_email], msg.as_string())
    else:
        with smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=15) as server:
            server.starttls()
            server.login(SMTP_EMAIL, SMTP_PASSWORD)
            server.sendmail(SMTP_EMAIL, [recipient_email], msg.as_string())


def is_sensor_worksheet(worksheet) -> bool:
    try:
        headers = [str(h).strip().lower() for h in worksheet.row_values(1)]
        has_do = any(h == "do" or h.startswith("do ") or "dissolved oxygen" in h for h in headers)
        has_ph = any(h == "ph" or h.startswith("ph ") or "ph" in h.split() for h in headers)
        has_temp = any("suhu" in h or "temp" in h for h in headers)
        return has_do and (has_ph or has_temp)
    except Exception:
        return False


_active_sheet_cache = {
    "sheet": None,
    "timestamp": 0,
}


def get_active_sheet():
    if gspread_client is None:
        return None

    now = time.time()
    if _active_sheet_cache["sheet"] is not None and (now - _active_sheet_cache["timestamp"]) < 120:
        return _active_sheet_cache["sheet"]

    candidate_ids = [
        SENSOR_SPREADSHEET_ID,
        "1hrqOnqM0PQONt02FyOPd74pusY-AvX_NsOvLNye2qcw",
        LOGBOOK_SPREADSHEET_ID,
    ]
    seen = set()
    unique_ids = [x for x in candidate_ids if x and not (x in seen or seen.add(x))]

    for s_id in unique_ids:
        try:
            sh = gspread_client.open_by_key(s_id)
            try:
                if is_sensor_worksheet(sh.sheet1):
                    _active_sheet_cache["sheet"] = sh.sheet1
                    _active_sheet_cache["timestamp"] = now
                    return sh.sheet1
            except Exception:
                pass

            for w in sh.worksheets():
                if is_sensor_worksheet(w):
                    _active_sheet_cache["sheet"] = w
                    _active_sheet_cache["timestamp"] = now
                    return w
        except Exception as e:
            print(f"Warning: Gagal memeriksa spreadsheet {s_id}: {e}")
            continue

    try:
        fallback = gspread_client.open_by_key(SENSOR_SPREADSHEET_ID).sheet1
        _active_sheet_cache["sheet"] = fallback
        _active_sheet_cache["timestamp"] = now
        return fallback
    except Exception:
        return None


def _table_columns(cursor: sqlite3.Cursor, table_name: str) -> set:
    cursor.execute(f"PRAGMA table_info({table_name})")
    return {row[1] for row in cursor.fetchall()}


def init_db():
    conn = get_db()
    try:
        cursor = conn.cursor()

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS app_config (
                key VARCHAR(100) PRIMARY KEY,
                value TEXT
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS sensor_cache (
                id INTEGER PRIMARY KEY,
                records_json TEXT,
                updated_at TEXT
            )
        """)

        # Tabel Jadwal Pakan
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS feed_schedules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pool_id INTEGER DEFAULT 1,
                time_of_day VARCHAR(50),
                scheduled_time VARCHAR(20),
                target_amount_gram FLOAT,
                pellet_type VARCHAR(50) DEFAULT 'Hi-Pro-Vite 781-2',
                is_active BOOLEAN DEFAULT 1
            )
        """)

        # Tabel Log Pakan Manual
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS manual_feed_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pool_id INTEGER DEFAULT 1,
                amount_gram FLOAT,
                dispensed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                status VARCHAR(50) DEFAULT 'PENDING_DEVICE',
                notes TEXT,
                device_confirmed BOOLEAN DEFAULT 0,
                device_response TEXT
            )
        """)
        mfl_cols = _table_columns(cursor, "manual_feed_logs")
        if "device_confirmed" not in mfl_cols:
            cursor.execute("ALTER TABLE manual_feed_logs ADD COLUMN device_confirmed BOOLEAN DEFAULT 0")
        if "device_response" not in mfl_cols:
            cursor.execute("ALTER TABLE manual_feed_logs ADD COLUMN device_response TEXT")

        # Tabel Estimasi Bobot Biomassa Ikan
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS biomass_settings (
                id INTEGER PRIMARY KEY,
                fish_count INTEGER DEFAULT 86,
                avg_weight_gram FLOAT DEFAULT 150.0,
                total_biomass_kg FLOAT DEFAULT 12.9,
                daily_feed_rate_percent FLOAT DEFAULT 3.0,
                is_manual_override BOOLEAN DEFAULT 0,
                source VARCHAR(50) DEFAULT 'seed',
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        bio_cols = _table_columns(cursor, "biomass_settings")
        if "is_manual_override" not in bio_cols:
            cursor.execute("ALTER TABLE biomass_settings ADD COLUMN is_manual_override BOOLEAN DEFAULT 0")
        if "source" not in bio_cols:
            cursor.execute("ALTER TABLE biomass_settings ADD COLUMN source VARCHAR(50) DEFAULT 'seed'")

        # Tabel Status Sensor Hopper JSN-SR04T
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS hopper_status (
                id INTEGER PRIMARY KEY,
                hopper_level_percent FLOAT DEFAULT 64.0,
                distance_cm FLOAT DEFAULT 14.5,
                is_low_alert BOOLEAN DEFAULT 0,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Tabel Password Resets & OTP
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS password_resets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email VARCHAR(120),
                otp_code VARCHAR(10),
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at TEXT,
                attempts INTEGER DEFAULT 0,
                is_used BOOLEAN DEFAULT 0
            )
        """)
        pr_cols = _table_columns(cursor, "password_resets")
        if "expires_at" not in pr_cols:
            cursor.execute("ALTER TABLE password_resets ADD COLUMN expires_at TEXT")
        if "attempts" not in pr_cols:
            cursor.execute("ALTER TABLE password_resets ADD COLUMN attempts INTEGER DEFAULT 0")

        # Tabel Users / Admin Kredensial
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS admin_users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                email VARCHAR(120) UNIQUE,
                password VARCHAR(255),
                name VARCHAR(100),
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Migrasi aman kata sandi plaintext yang sudah ada di SQLite menjadi hash PBKDF2-SHA256
        cursor.execute("SELECT id, password FROM admin_users")
        for u in cursor.fetchall():
            pwd = u["password"] or ""
            if pwd == "google_oauth_auth" or pwd == "":
                cursor.execute("UPDATE admin_users SET password = '!google_oauth_only' WHERE id = ?", (u["id"],))
            elif not pwd.startswith(f"{PBKDF2_PREFIX}$") and not pwd.startswith("!"):
                cursor.execute("UPDATE admin_users SET password = ? WHERE id = ?", (hash_password(pwd), u["id"]))

        # Seed akun admin awal hanya bila tabel kosong DAN kredensial disediakan melalui environment variables
        cursor.execute("SELECT COUNT(*) FROM admin_users")
        if cursor.fetchone()[0] == 0:
            seed_email = os.getenv("DEFAULT_ADMIN_EMAIL", "").strip().lower()
            seed_password = os.getenv("DEFAULT_ADMIN_PASSWORD", "")
            seed_name = os.getenv("DEFAULT_ADMIN_NAME", "Administrator").strip()
            if seed_email and len(seed_password) >= 6:
                cursor.execute(
                    "INSERT INTO admin_users (email, password, name) VALUES (?, ?, ?)",
                    (seed_email, hash_password(seed_password), seed_name),
                )

        cursor.execute("SELECT COUNT(*) FROM feed_schedules")
        if cursor.fetchone()[0] == 0:
            default_schedules = [
                (1, "Pagi", "07:30", 750, "Hi-Pro-Vite 781-2", 1),
                (1, "Siang", "12:00", 400, "Hi-Pro-Vite 781-2", 0),
                (1, "Sore", "16:30", 650, "Hi-Pro-Vite 781-2", 1),
                (1, "Malam", "21:00", 300, "Hi-Pro-Vite 781-2", 0),
            ]
            cursor.executemany("""
                INSERT INTO feed_schedules (pool_id, time_of_day, scheduled_time, target_amount_gram, pellet_type, is_active)
                VALUES (?, ?, ?, ?, ?, ?)
            """, default_schedules)

        cursor.execute("SELECT COUNT(*) FROM biomass_settings")
        if cursor.fetchone()[0] == 0:
            cursor.execute("""
                INSERT INTO biomass_settings (id, fish_count, avg_weight_gram, total_biomass_kg, daily_feed_rate_percent, is_manual_override, source)
                VALUES (1, 0, 0.0, 0.0, 3.0, 0, 'empty')
            """)

        cursor.execute("SELECT COUNT(*) FROM hopper_status")
        if cursor.fetchone()[0] == 0:
            cursor.execute("""
                INSERT INTO hopper_status (id, hopper_level_percent, distance_cm, is_low_alert)
                VALUES (1, 64.0, 14.5, 0)
            """)

        conn.commit()
    finally:
        conn.close()


init_db()

# In-Memory Caching (TTL 20 detik) untuk Google Sheets API
CACHE_TTL_SECONDS = 20
_cache = {
    "timestamp": 0,
    "data": None,
}
_logbook_cache = {
    "data": None,
    "timestamp": 0,
}


def invalidate_main_caches() -> None:
    _logbook_cache["data"] = None
    _logbook_cache["timestamp"] = 0
    _cache["data"] = None
    _cache["timestamp"] = 0


register_change_callback(invalidate_main_caches)


def parse_float(val, default=0.0):
    res = clean_num(val, default=default)
    return float(res) if res is not None else default


def _extract_hhmm(waktu_str: str) -> str:
    time_part = waktu_str.split(" ")[-1].strip() if " " in waktu_str else waktu_str.strip()
    parts = time_part.split(":")
    if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
        return f"{int(parts[0]):02d}:{int(parts[1]):02d}"
    return time_part[:5] if len(time_part) >= 5 else time_part


def get_db_hopper_level():
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT hopper_level_percent FROM hopper_status WHERE id = 1")
        row = cursor.fetchone()
        return float(row[0]) if row and row[0] is not None else 0.0
    except Exception as e:
        print(f"Warning: Gagal membaca level hopper dari DB: {e}")
        return 0.0
    finally:
        conn.close()


def _get_db_biomass_row() -> Optional[Dict[str, Any]]:
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM biomass_settings WHERE id = 1")
        row = cursor.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _overlay_manual_biomass(overview: Optional[Dict[str, Any]], db_biomass: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not db_biomass:
        return overview

    is_manual = bool(db_biomass.get("is_manual_override"))
    if overview is None:
        fish_count = int(db_biomass.get("fish_count") or 0)
        avg_weight_g = float(db_biomass.get("avg_weight_gram") or 0.0)
        total_kg = float(db_biomass.get("total_biomass_kg") or 0.0)
        total_g = round(total_kg * 1000.0, 2)
        rate = float(db_biomass.get("daily_feed_rate_percent") or 0.0)
        target_day = round((total_g * rate) / 100.0, 2)
        return {
            "source": db_biomass.get("source") or "sqlite_biomass",
            "pool_name": "Kolam Bioflok C",
            "fish_type": "Nila Hitam",
            "fish_count": fish_count,
            "sample_count": 0,
            "avg_weight_gram": avg_weight_g,
            "avg_length_cm": 0.0,
            "total_sample_weight_gram": 0.0,
            "total_biomass_gram": total_g,
            "total_biomass_kg": total_kg,
            "daily_feed_rate_percent": rate,
            "target_daily_feed_gram": target_day,
            "feed_per_portion_gram": round(target_day / 2.0, 2),
            "total_actual_feed_gram": 0.0,
            "sampling_date": "",
            "sampling_day_name": "",
            "start_date": "",
            "cycle_day": 0,
            "sampling_history_count": 0,
            "updated_at": db_biomass.get("updated_at"),
        }

    if is_manual:
        merged = dict(overview)
        fish_count = int(db_biomass.get("fish_count") or merged.get("fish_count") or 0)
        avg_weight_g = float(db_biomass.get("avg_weight_gram") or merged.get("avg_weight_gram") or 0.0)
        total_kg = float(db_biomass.get("total_biomass_kg") or round((fish_count * avg_weight_g) / 1000.0, 2))
        total_g = round(total_kg * 1000.0, 2)
        rate = float(db_biomass.get("daily_feed_rate_percent") or merged.get("daily_feed_rate_percent") or 0.0)
        target_day = round((total_g * rate) / 100.0, 2)

        merged.update({
            "source": "sqlite_manual_override",
            "fish_count": fish_count,
            "avg_weight_gram": avg_weight_g,
            "total_biomass_kg": total_kg,
            "total_biomass_gram": total_g,
            "daily_feed_rate_percent": rate,
            "target_daily_feed_gram": target_day,
            "feed_per_portion_gram": round(target_day / 2.0, 2),
            "updated_at": db_biomass.get("updated_at"),
        })
        return merged

    return overview


def get_logbook_overview(force_refresh: bool = False) -> Optional[Dict[str, Any]]:
    now = time.time()
    db_biomass = _get_db_biomass_row()

    if not force_refresh and _logbook_cache["data"] is not None and (now - _logbook_cache["timestamp"]) < 60:
        return _overlay_manual_biomass(_logbook_cache["data"], db_biomass)

    sampling_rows: List[Dict[str, Any]] = []
    start_date_str = ""
    total_pakan_aktual = 0.0
    source_name = "sqlite_cache"

    if gspread_client:
        try:
            sh = gspread_client.open_by_key(LOGBOOK_SPREADSHEET_ID)
            source_name = "logbook_sheets"

            try:
                sampling_sheet = sh.worksheet("03_SAMPLING")
                _, parsed_rows = _parse_sheet_table_rows("sampling", sampling_sheet.get_all_values())
                sampling_rows = _merge_local_records("sampling", parsed_rows)
            except Exception as e:
                print(f"Warning baca 03_SAMPLING: {e}")

            try:
                rekap_sheet = sh.worksheet("05_REKAP")
                rekap_rows = rekap_sheet.get_all_values()
                for row in rekap_rows:
                    if len(row) >= 2:
                        k = str(row[0]).lower().strip()
                        if "tanggal mulai" in k and str(row[1]).strip():
                            start_date_str = str(row[1]).strip()
                        elif "total pakan aktual" in k and str(row[1]).strip():
                            parsed_feed = clean_num(row[1], default=None)
                            if parsed_feed is not None:
                                total_pakan_aktual = parsed_feed
            except Exception as e:
                print(f"Warning baca 05_REKAP: {e}")
        except Exception as e:
            print(f"Error fetching logbook overview from sheets: {e}")

    # Fallback ke cache SQLite jika Google Sheets tidak tersedia
    if not sampling_rows:
        cached_s = _load_sheet_cache("sampling")
        if cached_s:
            sampling_rows = _merge_local_records(
                "sampling",
                cached_s.get("rows", []),
                include_synced_newer_than=cached_s.get("updated_at"),
            )
        else:
            sampling_rows = _merge_local_records("sampling", [])

    if not start_date_str or total_pakan_aktual == 0.0:
        cached_r = _load_sheet_cache("recap")
        recap_dict = ((cached_r or {}).get("recap") or {}).get("summary_dict", {})
        if not start_date_str and recap_dict.get("Tanggal mulai"):
            start_date_str = str(recap_dict.get("Tanggal mulai")).strip()
        if total_pakan_aktual == 0.0 and recap_dict.get("Total pakan aktual (g)"):
            total_pakan_aktual = parse_float(recap_dict.get("Total pakan aktual (g)"), 0.0)

    filled = [
        r for r in sampling_rows
        if clean_num(r.get("Bobot Total Sampel (g)"), default=None) not in (None, 0.0)
        and clean_num(r.get("Estimasi Biomassa (g)"), default=None) not in (None, 0.0)
    ]

    if not filled and not start_date_str:
        return _overlay_manual_biomass(_logbook_cache["data"], db_biomass)

    latest_sampling = filled[-1] if filled else {}

    cycle_day = 0
    if start_date_str:
        try:
            start_dt, _, _ = parse_logbook_date(start_date_str)
            cycle_day = max(1, (now_wita().date() - start_dt.date()).days + 1)
        except Exception:
            cycle_day = 0

    fish_count = int(parse_float(latest_sampling.get("Jumlah Ikan Hidup (ekor)"), 0))
    sample_count = int(parse_float(latest_sampling.get("Jumlah Ikan Disampling"), 0))
    avg_weight_g = parse_float(latest_sampling.get("Bobot Rata-rata (g/ekor)"), 0.0)
    avg_length_cm = parse_float(latest_sampling.get("Panjang Rata-rata (Cm/ekor)"), 0.0)
    total_sample_weight_g = parse_float(latest_sampling.get("Bobot Total Sampel (g)"), 0.0)
    biomass_g = parse_float(latest_sampling.get("Estimasi Biomassa (g)"), 0.0)
    biomass_kg = round(biomass_g / 1000.0, 2)
    feed_rate_pct = parse_float(latest_sampling.get("Persentase Pakan (%)"), 0.0)
    target_feed_day_g = parse_float(latest_sampling.get("Target Pakan/Hari (g)"), 0.0)
    feed_per_portion_g = parse_float(latest_sampling.get("Pemberian per sekali pakan (g)"), 0.0)
    sampling_date = str(latest_sampling.get("Tanggal", "")).strip()
    sampling_day_name = str(latest_sampling.get("Hari", "")).strip()

    res = {
        "source": source_name,
        "pool_name": "Kolam Bioflok C",
        "fish_type": "Nila Hitam",
        "fish_count": fish_count,
        "sample_count": sample_count,
        "avg_weight_gram": avg_weight_g,
        "avg_length_cm": avg_length_cm,
        "total_sample_weight_gram": total_sample_weight_g,
        "total_biomass_gram": biomass_g,
        "total_biomass_kg": biomass_kg,
        "daily_feed_rate_percent": feed_rate_pct,
        "target_daily_feed_gram": target_feed_day_g,
        "feed_per_portion_gram": feed_per_portion_g,
        "total_actual_feed_gram": total_pakan_aktual,
        "sampling_date": sampling_date,
        "sampling_day_name": sampling_day_name,
        "start_date": start_date_str,
        "cycle_day": cycle_day,
        "sampling_history_count": len(filled),
    }

    _logbook_cache["data"] = res
    _logbook_cache["timestamp"] = now
    return _overlay_manual_biomass(res, db_biomass)


def _save_sensor_cache(records: List[Dict[str, Any]]) -> None:
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO sensor_cache (id, records_json, updated_at)
            VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                records_json = excluded.records_json,
                updated_at = excluded.updated_at
        """, (json.dumps(records), now_wita().isoformat()))
        conn.commit()
    except Exception as exc:
        print(f"Warning menyimpan sensor_cache ke SQLite: {exc}")
    finally:
        conn.close()


def _load_sensor_cache() -> Optional[List[Dict[str, Any]]]:
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT records_json FROM sensor_cache WHERE id = 1")
        row = cursor.fetchone()
        if not row or not row["records_json"]:
            return None
        return json.loads(row["records_json"])
    except Exception:
        return None
    finally:
        conn.close()


def _read_sensor_records_from_sheet(sheet) -> List[Dict[str, Any]]:
    all_vals = sheet.get_all_values()
    if not all_vals:
        return []
    raw_headers = [str(h).strip() for h in all_vals[0]]
    records: List[Dict[str, Any]] = []
    for row in all_vals[1:]:
        if not row or not any(str(c).strip() != "" for c in row):
            continue
        item: Dict[str, Any] = {}
        for col_idx, col_name in enumerate(raw_headers):
            if not col_name:
                continue
            item[col_name] = row[col_idx] if col_idx < len(row) else ""
        records.append(item)
    return records


def process_sheet_records(records: List[dict]):
    lb = get_logbook_overview() or {}
    hopper_level = get_db_hopper_level()
    is_hopper_low = hopper_level < 20.0

    default_kpi = {
        "do": {"value": 0.0, "unit": "mg/L", "delta": 0.0, "status": "BAHAYA", "voltage": 0},
        "ph": {"value": 0.0, "unit": "pH", "delta": 0.0, "status": "WASPADA", "voltage": 0},
        "temp": {"value": 0.0, "unit": "°C", "delta": 0.0, "status": "FLUKTUATIF"},
        "nh3": {"value": 0.0, "unit": "mg/L", "status": "AMAN"},
    }

    if not records:
        return {
            "latest": {},
            "logs": [],
            "chart_data": [],
            "kpi": default_kpi,
            "status_overview": {
                "pool_name": lb.get("pool_name", "Kolam Bioflok C"),
                "fish_type": lb.get("fish_type", "Nila Hitam"),
                "fish_count": lb.get("fish_count", 0),
                "sample_count": lb.get("sample_count", 0),
                "cycle_day": lb.get("cycle_day", 0),
                "stability_index": 0,
                "condition": "MENUNGGU DATA",
                "raw_interpretation": "Data Kosong",
                "sampling_date": lb.get("sampling_date", ""),
                "avg_weight_gram": lb.get("avg_weight_gram", 0.0),
                "avg_length_cm": lb.get("avg_length_cm", 0.0),
                "total_biomass_kg": lb.get("total_biomass_kg", 0.0),
                "total_biomass_gram": lb.get("total_biomass_gram", 0.0),
                "daily_feed_rate_percent": lb.get("daily_feed_rate_percent", 0.0),
                "target_daily_feed_gram": lb.get("target_daily_feed_gram", 0.0),
                "feed_per_portion_gram": lb.get("feed_per_portion_gram", 0.0),
                "total_actual_feed_gram": lb.get("total_actual_feed_gram", 0.0),
                "sampling_history_count": lb.get("sampling_history_count", 0),
                "lora_signal": "- dBm",
                "hopper_sensor": "Ultrasonik JSN-SR04T",
                "hopper_remaining_percent": hopper_level,
                "is_hopper_low": is_hopper_low,
                "logbook_synced": lb.get("source") == "logbook_sheets",
            },
            "total_records": 0,
            "last_sync_wita": now_wita().strftime("%d/%m/%Y %H:%M:%S WITA"),
        }

    chart_data = []
    for r in records:
        waktu_str = str(r.get("Waktu", ""))
        chart_data.append({
            "id": r.get("Id", 0),
            "waktu_full": waktu_str,
            "time": _extract_hhmm(waktu_str),
            "do": parse_float(r.get("DO", 0)),
            "ph": parse_float(r.get("pH", 0)),
            "temp": parse_float(r.get("Suhu", 0)),
            "v_do": parse_float(r.get("Voltage DO", 0)),
            "v_ph": parse_float(r.get("Voltage pH", 0)),
            "nh3": parse_float(r.get("% NH3 (Beracun)", 0)),
            "interpretasi": r.get("Interpretasi", "Normal"),
        })

    latest_raw = records[-1]
    prev_raw = records[-2] if len(records) >= 2 else latest_raw

    latest_do = parse_float(latest_raw.get("DO", 0))
    prev_raw_do = parse_float(prev_raw.get("DO", 0))
    delta_do = round(latest_do - prev_raw_do, 2)

    latest_ph = parse_float(latest_raw.get("pH", 0))
    prev_raw_ph = parse_float(prev_raw.get("pH", 0))
    delta_ph = round(latest_ph - prev_raw_ph, 2)

    latest_temp = parse_float(latest_raw.get("Suhu", 0))
    prev_raw_temp = parse_float(prev_raw.get("Suhu", 0))
    delta_temp = round(latest_temp - prev_raw_temp, 2)

    latest_nh3 = parse_float(latest_raw.get("% NH3 (Beracun)", 0))

    is_do_safe = latest_do >= 4.0
    is_ph_safe = 6.8 <= latest_ph <= 8.2
    is_temp_safe = 26.0 <= latest_temp <= 30.5

    raw_interp = str(latest_raw.get("Interpretasi", "Normal"))
    is_nh3_danger = raw_interp in ("Bahaya/Mematikan", "Sangat Rendah") or latest_nh3 > 0.05

    kpi = {
        "do": {
            "value": latest_do,
            "unit": "mg/L",
            "delta": delta_do,
            "status": "AMAN" if is_do_safe else "BAHAYA",
            "voltage": latest_raw.get("Voltage DO", 0),
        },
        "ph": {
            "value": latest_ph,
            "unit": "pH",
            "delta": delta_ph,
            "status": "OPTIMAL" if is_ph_safe else "WASPADA",
            "voltage": latest_raw.get("Voltage pH", 0),
        },
        "temp": {
            "value": latest_temp,
            "unit": "°C",
            "delta": delta_temp,
            "status": "STABIL" if is_temp_safe else "FLUKTUATIF",
        },
        "nh3": {
            "value": latest_nh3,
            "unit": "mg/L",
            "status": "BAHAYA" if is_nh3_danger else "AMAN",
        },
    }

    logs = list(reversed(records))

    status_overview = {
        "pool_name": lb.get("pool_name", "Kolam Bioflok C"),
        "fish_type": lb.get("fish_type", "Nila Hitam"),
        "fish_count": lb.get("fish_count", 0),
        "sample_count": lb.get("sample_count", 0),
        "cycle_day": lb.get("cycle_day", 0),
        "condition": raw_interp,
        "raw_interpretation": raw_interp,
        "sampling_date": lb.get("sampling_date", ""),
        "avg_weight_gram": lb.get("avg_weight_gram", 0.0),
        "avg_length_cm": lb.get("avg_length_cm", 0.0),
        "total_biomass_kg": lb.get("total_biomass_kg", 0.0),
        "total_biomass_gram": lb.get("total_biomass_gram", 0.0),
        "daily_feed_rate_percent": lb.get("daily_feed_rate_percent", 0.0),
        "target_daily_feed_gram": lb.get("target_daily_feed_gram", 0.0),
        "feed_per_portion_gram": lb.get("feed_per_portion_gram", 0.0),
        "total_actual_feed_gram": lb.get("total_actual_feed_gram", 0.0),
        "sampling_history_count": lb.get("sampling_history_count", 0),
        "hopper_remaining_percent": hopper_level,
        "is_hopper_low": is_hopper_low,
        "logbook_synced": lb.get("source") == "logbook_sheets",
    }

    return {
        "latest": latest_raw,
        "logs": logs,
        "chart_data": chart_data,
        "kpi": kpi,
        "status_overview": status_overview,
        "total_records": len(records),
        "last_sync_wita": now_wita().strftime("%d/%m/%Y %H:%M:%S WITA"),
    }


# ==================== ENDPOINTS UTAMA ====================

@app.get("/api/health")
def health_check():
    return {
        "status": "online",
        "service": "Smart Feeder Bioflok FastAPI + ESP32 Gateway",
        "spreadsheet_id": SPREADSHEET_ID,
        "esp32_gateway_configured": bool(ESP32_GATEWAY_URL),
        "time": now_wita().isoformat(),
    }


@app.get("/api/sensors")
def get_sensor_data(refresh: bool = Query(False, description="Paksa refresh langsung dari Google Sheets")):
    now = time.time()
    if not refresh and _cache["data"] is not None and (now - _cache["timestamp"]) < CACHE_TTL_SECONDS:
        return {
            "status": "success",
            "cached": True,
            **_cache["data"],
        }

    if gspread_client:
        try:
            sheet = get_active_sheet()
            if not sheet:
                raise RuntimeError("Gagal menginisialisasi lembar kerja Google Sheets.")
            records = _read_sensor_records_from_sheet(sheet)
            _save_sensor_cache(records)
            processed = process_sheet_records(records)

            _cache["timestamp"] = now
            _cache["data"] = processed

            return {
                "status": "success",
                "cached": False,
                **processed,
            }
        except Exception as e:
            if _cache["data"] is not None:
                return {
                    "status": "warning",
                    "message": f"Koneksi Google Sheets bermasalah, menampilkan data cache terakhir: {str(e)}",
                    "cached": True,
                    **_cache["data"],
                }
            sqlite_records = _load_sensor_cache()
            if sqlite_records is not None:
                processed = process_sheet_records(sqlite_records)
                return {
                    "status": "warning",
                    "message": f"Koneksi Google Sheets bermasalah, menampilkan data tersimpan SQLite: {str(e)}",
                    "cached": True,
                    "offline_mode": True,
                    **processed,
                }
            raise HTTPException(
                status_code=503,
                detail=f"Gagal mengambil data dari Google Sheets dan belum ada cache lokal: {str(e)}",
            )

    if _cache["data"] is not None:
        return {
            "status": "warning",
            "message": "Kredensial Google Sheets belum tersedia, menampilkan data cache terakhir.",
            "cached": True,
            **_cache["data"],
        }

    sqlite_records = _load_sensor_cache()
    if sqlite_records is not None:
        processed = process_sheet_records(sqlite_records)
        return {
            "status": "warning",
            "message": "Kredensial Google Sheets belum tersedia, menampilkan data tersimpan SQLite.",
            "cached": True,
            "offline_mode": True,
            **processed,
        }

    raise HTTPException(
        status_code=503,
        detail="Kredensial Google Sheets tidak ditemukan dan belum ada data sensor tersimpan di SQLite.",
    )


# ==================== ENDPOINT JADWAL & HOPPER ====================

@app.get("/api/schedules")
def get_schedules():
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM feed_schedules ORDER BY scheduled_time ASC")
        rows = cursor.fetchall()
        schedules = [dict(row) for row in rows]
        return {
            "status": "success",
            "data": schedules,
        }
    finally:
        conn.close()


class ScheduleCreate(BaseModel):
    pool_id: Optional[int] = 1
    time_of_day: str
    scheduled_time: str
    target_amount_gram: float
    pellet_type: Optional[str] = "Hi-Pro-Vite 781-2"
    is_active: Optional[bool] = True


class ScheduleToggle(BaseModel):
    is_active: bool


@app.post("/api/schedules")
def create_schedule(schedule: ScheduleCreate):
    time_of_day_clean = (schedule.time_of_day or "").strip()
    scheduled_time_clean = (schedule.scheduled_time or "").strip()
    pellet_clean = (schedule.pellet_type or "Hi-Pro-Vite 781-2").strip() or "Hi-Pro-Vite 781-2"

    if not time_of_day_clean:
        raise HTTPException(status_code=400, detail="Kategori waktu pakan wajib diisi.")
    if not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", scheduled_time_clean):
        raise HTTPException(status_code=400, detail="Format jam jadwal harus HH:MM (00:00 - 23:59).")
    if schedule.target_amount_gram <= 0 or schedule.target_amount_gram > 10000:
        raise HTTPException(status_code=400, detail="Dosis pakan harus berada pada rentang > 0 hingga 10.000 gram.")
    if schedule.pool_id is not None and schedule.pool_id <= 0:
        raise HTTPException(status_code=400, detail="pool_id harus bernilai positif.")

    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO feed_schedules (pool_id, time_of_day, scheduled_time, target_amount_gram, pellet_type, is_active)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (
            schedule.pool_id or 1,
            time_of_day_clean,
            scheduled_time_clean,
            round(float(schedule.target_amount_gram), 2),
            pellet_clean,
            1 if schedule.is_active else 0,
        ))
        new_id = cursor.lastrowid
        conn.commit()
        cursor.execute("SELECT * FROM feed_schedules WHERE id = ?", (new_id,))
        created = dict(cursor.fetchone())
        return {
            "status": "success",
            "message": "Jadwal pakan berhasil ditambahkan",
            "id": new_id,
            "data": created,
        }
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Gagal menyimpan jadwal pakan: {str(e)}")
    finally:
        conn.close()


@app.patch("/api/schedules/{schedule_id}/toggle")
def toggle_schedule(schedule_id: int, toggle: ScheduleToggle):
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE feed_schedules SET is_active = ? WHERE id = ?",
            (1 if toggle.is_active else 0, schedule_id),
        )
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail=f"Jadwal ID {schedule_id} tidak ditemukan.")
        conn.commit()
        return {
            "status": "success",
            "message": f"Status jadwal ID {schedule_id} berhasil diubah",
            "is_active": toggle.is_active,
        }
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Gagal mengubah status jadwal: {str(e)}")
    finally:
        conn.close()


@app.delete("/api/schedules/{schedule_id}")
def delete_schedule(schedule_id: int):
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM feed_schedules WHERE id = ?", (schedule_id,))
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail=f"Jadwal ID {schedule_id} tidak ditemukan.")
        conn.commit()
        return {
            "status": "success",
            "message": f"Jadwal ID {schedule_id} berhasil dihapus",
        }
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Gagal menghapus jadwal: {str(e)}")
    finally:
        conn.close()


class ManualFeedRequest(BaseModel):
    amount_gram: float = 50.0
    pool_id: Optional[int] = 1
    notes: Optional[str] = "Beri pakan manual via Dashboard Web"


class ManualFeedAckRequest(BaseModel):
    confirmed: bool = True
    device_response: Optional[str] = "Dispense acknowledged by ESP32"


@app.post("/api/feed/manual")
def trigger_manual_feed(req: ManualFeedRequest):
    if req.amount_gram <= 0 or req.amount_gram > 5000:
        raise HTTPException(status_code=400, detail="Dosis pakan manual harus lebih besar dari 0 dan maksimal 5000 gram.")
    if req.pool_id is not None and req.pool_id <= 0:
        raise HTTPException(status_code=400, detail="pool_id harus bernilai positif.")

    pool_id = req.pool_id or 1
    amount_clean = round(float(req.amount_gram), 2)
    notes_clean = (req.notes or "Beri pakan manual via Dashboard Web").strip()
    ts_wita = now_wita().strftime("%Y-%m-%d %H:%M:%S")

    # Pastikan perintah benar-benar dikirim & dikonfirmasi oleh gateway ESP32 bila dikonfigurasi
    if not ESP32_GATEWAY_URL:
        conn = get_db()
        try:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO manual_feed_logs (pool_id, amount_gram, dispensed_at, status, notes, device_confirmed, device_response)
                VALUES (?, ?, ?, 'PENDING_DEVICE', ?, 0, ?)
            """, (pool_id, amount_clean, ts_wita, notes_clean, "ESP32_GATEWAY_URL belum dikonfigurasi"))
            log_id = cursor.lastrowid
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

        raise HTTPException(
            status_code=503,
            detail=(
                f"Perintah pakan manual ({amount_clean}g) dicatat dengan status PENDING_DEVICE (ID #{log_id}), "
                "namun perangkat ESP32 belum terhubung karena ESP32_GATEWAY_URL belum dikonfigurasi dan belum memberikan konfirmasi."
            ),
        )

    headers = {"Content-Type": "application/json"}
    if ESP32_API_KEY:
        headers["X-API-Key"] = ESP32_API_KEY

    device_confirmed = False
    device_resp_text = ""
    try:
        with httpx.Client(timeout=5.0) as client:
            resp = client.post(
                ESP32_GATEWAY_URL,
                json={"pool_id": pool_id, "amount_gram": amount_clean, "notes": notes_clean},
                headers=headers,
            )
        device_resp_text = resp.text[:500]
        if resp.status_code < 200 or resp.status_code >= 300:
            raise RuntimeError(f"ESP32 gateway mengembalikan HTTP {resp.status_code}: {device_resp_text}")

        try:
            resp_json = resp.json()
            if isinstance(resp_json, dict):
                status_val = str(resp_json.get("status", "")).lower()
                ack_val = resp_json.get("confirmed")
                if ack_val is False or status_val in ("error", "failed", "rejected"):
                    raise RuntimeError(f"Perangkat ESP32 menolak perintah: {device_resp_text}")
                device_confirmed = bool(
                    ack_val is True
                    or resp_json.get("acknowledged") is True
                    or status_val in ("ok", "success", "confirmed", "dispensed")
                )
            else:
                device_confirmed = True
        except ValueError:
            device_confirmed = True

        if not device_confirmed:
            raise RuntimeError(f"Respons perangkat ESP32 tidak memuat konfirmasi eksekusi: {device_resp_text}")

    except Exception as exc:
        conn = get_db()
        try:
            cursor = conn.cursor()
            cursor.execute("""
                INSERT INTO manual_feed_logs (pool_id, amount_gram, dispensed_at, status, notes, device_confirmed, device_response)
                VALUES (?, ?, ?, 'FAILED', ?, 0, ?)
            """, (pool_id, amount_clean, ts_wita, notes_clean, str(exc)[:500]))
            conn.commit()
        except Exception:
            conn.rollback()
        finally:
            conn.close()

        raise HTTPException(
            status_code=502,
            detail=f"Gagal mengirim atau mendapat konfirmasi dari perangkat ESP32: {str(exc)}",
        )

    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO manual_feed_logs (pool_id, amount_gram, dispensed_at, status, notes, device_confirmed, device_response)
            VALUES (?, ?, ?, 'CONFIRMED', ?, 1, ?)
        """, (pool_id, amount_clean, ts_wita, notes_clean, device_resp_text))
        log_id = cursor.lastrowid
        conn.commit()

        return {
            "status": "success",
            "message": f"Instruksi pakan manual ({amount_clean}g) telah diterima dan dikonfirmasi oleh Smart Feeder Kolam C!",
            "log_id": log_id,
            "device_confirmed": True,
            "amount_gram": amount_clean,
            "timestamp": now_wita().strftime("%H:%M:%S WITA"),
        }
    except Exception as db_err:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Gagal menyimpan log pakan manual: {str(db_err)}")
    finally:
        conn.close()


@app.get("/api/feed/manual/logs")
def get_manual_feed_logs(limit: int = Query(50, ge=1, le=500)):
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM manual_feed_logs ORDER BY id DESC LIMIT ?", (limit,))
        return {"status": "success", "data": [dict(r) for r in cursor.fetchall()]}
    finally:
        conn.close()


@app.get("/api/feed/manual/pending")
def get_pending_manual_feeds():
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM manual_feed_logs WHERE status = 'PENDING_DEVICE' ORDER BY id ASC")
        return {"status": "success", "data": [dict(r) for r in cursor.fetchall()]}
    finally:
        conn.close()


@app.post("/api/feed/manual/{log_id}/ack")
def acknowledge_manual_feed(log_id: int, ack: ManualFeedAckRequest):
    conn = get_db()
    try:
        cursor = conn.cursor()
        new_status = "CONFIRMED" if ack.confirmed else "FAILED"
        cursor.execute("""
            UPDATE manual_feed_logs
            SET status = ?, device_confirmed = ?, device_response = ?
            WHERE id = ?
        """, (new_status, 1 if ack.confirmed else 0, ack.device_response or new_status, log_id))
        if cursor.rowcount == 0:
            raise HTTPException(status_code=404, detail=f"Log pakan manual ID {log_id} tidak ditemukan.")
        conn.commit()
        return {"status": "success", "log_id": log_id, "feed_status": new_status}
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Gagal memperbarui status konfirmasi perangkat: {str(e)}")
    finally:
        conn.close()


@app.get("/api/export-csv")
def export_csv():
    logs = None
    if _cache["data"] and _cache["data"].get("logs"):
        logs = _cache["data"]["logs"]
    elif gspread_client:
        try:
            sheet = get_active_sheet()
            if not sheet:
                raise RuntimeError("Gagal menginisialisasi lembar kerja Google Sheets.")
            logs = _read_sensor_records_from_sheet(sheet)
            _save_sensor_cache(logs)
            logs.reverse()
        except Exception as e:
            sqlite_records = _load_sensor_cache()
            if sqlite_records:
                logs = list(reversed(sqlite_records))
            else:
                raise HTTPException(status_code=500, detail=f"Gagal memuat data untuk ekspor: {str(e)}")
    else:
        sqlite_records = _load_sensor_cache()
        if sqlite_records:
            logs = list(reversed(sqlite_records))

    if not logs:
        raise HTTPException(status_code=404, detail="Tidak ada data untuk diekspor")

    output = io.StringIO()
    fieldnames = list(dict.fromkeys([k for row in logs for k in row.keys()]))
    writer = csv.DictWriter(output, fieldnames=fieldnames, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(logs)

    csv_content = output.getvalue()
    filename = f"sensor_bioflok_kolam_c_{now_wita().strftime('%Y%m%d_%H%M%S')}.csv"

    return Response(
        content=csv_content,
        media_type="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


# ==================== BIOMASS ENDPOINTS ====================

@app.get("/api/biomass")
def get_biomass():
    lb = get_logbook_overview()
    if lb:
        return {"status": "success", "data": lb}
    db_row = _get_db_biomass_row()
    if not db_row:
        return {
            "status": "success",
            "data": {
                "fish_count": 0,
                "avg_weight_gram": 0.0,
                "total_biomass_kg": 0.0,
                "daily_feed_rate_percent": 0.0,
            },
        }
    return {"status": "success", "data": db_row}


class BiomassUpdate(BaseModel):
    fish_count: Optional[int] = None
    avg_weight_gram: Optional[float] = None
    total_biomass_kg: Optional[float] = None
    daily_feed_rate_percent: Optional[float] = None


@app.post("/api/biomass")
def update_biomass(req: BiomassUpdate):
    if req.fish_count is not None and req.fish_count < 0:
        raise HTTPException(status_code=400, detail="Jumlah ikan tidak boleh negatif.")
    if req.avg_weight_gram is not None and req.avg_weight_gram < 0:
        raise HTTPException(status_code=400, detail="Bobot rata-rata ikan tidak boleh negatif.")
    if req.total_biomass_kg is not None and req.total_biomass_kg < 0:
        raise HTTPException(status_code=400, detail="Total biomassa tidak boleh negatif.")
    if req.daily_feed_rate_percent is not None and (req.daily_feed_rate_percent < 0 or req.daily_feed_rate_percent > 100):
        raise HTTPException(status_code=400, detail="Persentase pakan harian harus antara 0 dan 100.")

    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT fish_count, avg_weight_gram, total_biomass_kg, daily_feed_rate_percent FROM biomass_settings WHERE id = 1"
        )
        curr = cursor.fetchone()

        # Jika seed DB masih kosong (0), coba baca nilai dasar dari logbook agar field opsional tidak hilang
        base_lb = None
        if not curr or (curr["fish_count"] == 0 and curr["avg_weight_gram"] == 0):
            base_lb = get_logbook_overview()

        fish_count = (
            req.fish_count
            if req.fish_count is not None
            else (curr["fish_count"] if curr and curr["fish_count"] else int((base_lb or {}).get("fish_count", 0)))
        )
        avg_weight = (
            float(req.avg_weight_gram)
            if req.avg_weight_gram is not None
            else (float(curr["avg_weight_gram"]) if curr and curr["avg_weight_gram"] else float((base_lb or {}).get("avg_weight_gram", 0.0)))
        )
        total_kg = (
            round(float(req.total_biomass_kg), 2)
            if req.total_biomass_kg is not None
            else round((fish_count * avg_weight) / 1000.0, 2)
        )
        rate = (
            float(req.daily_feed_rate_percent)
            if req.daily_feed_rate_percent is not None
            else (float(curr["daily_feed_rate_percent"]) if curr else float((base_lb or {}).get("daily_feed_rate_percent", 3.0)))
        )

        ts_wita = now_wita().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute("""
            INSERT INTO biomass_settings (id, fish_count, avg_weight_gram, total_biomass_kg, daily_feed_rate_percent, is_manual_override, source, updated_at)
            VALUES (1, ?, ?, ?, ?, 1, 'manual_update', ?)
            ON CONFLICT(id) DO UPDATE SET
                fish_count = excluded.fish_count,
                avg_weight_gram = excluded.avg_weight_gram,
                total_biomass_kg = excluded.total_biomass_kg,
                daily_feed_rate_percent = excluded.daily_feed_rate_percent,
                is_manual_override = 1,
                source = 'manual_update',
                updated_at = excluded.updated_at
        """, (fish_count, avg_weight, total_kg, rate, ts_wita))
        conn.commit()
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Gagal memperbarui estimasi biomassa: {str(e)}")
    finally:
        conn.close()

    invalidate_main_caches()
    updated_overview = get_logbook_overview(force_refresh=True)

    return {
        "status": "success",
        "message": "Data estimasi biomassa berhasil diperbarui",
        "data": updated_overview or {
            "fish_count": fish_count,
            "avg_weight_gram": avg_weight,
            "total_biomass_kg": total_kg,
            "daily_feed_rate_percent": rate,
        },
    }


# ==========================================
# AUTHENTICATION & PASSWORD RESET ENDPOINTS
# ==========================================

def _is_valid_email(email: str) -> bool:
    return bool(re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email or ""))


class LoginRequest(BaseModel):
    email: str
    password: str


@app.post("/api/auth/login")
def auth_login(req: LoginRequest):
    email_clean = (req.email or "").strip().lower()
    if not _is_valid_email(email_clean) or not req.password:
        raise HTTPException(status_code=401, detail="Email atau kata sandi tidak cocok.")

    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM admin_users WHERE LOWER(email) = ?", (email_clean,))
        user = cursor.fetchone()

        if not user:
            raise HTTPException(status_code=401, detail="Email atau kata sandi tidak cocok.")

        stored_pwd = user["password"] or ""
        if stored_pwd == "!google_oauth_only":
            raise HTTPException(
                status_code=401,
                detail="Akun ini terdaftar menggunakan Google Sign-In. Gunakan Masuk dengan Google atau atur kata sandi via Lupa Kata Sandi.",
            )

        if not verify_password(req.password, stored_pwd):
            raise HTTPException(status_code=401, detail="Email atau kata sandi tidak cocok.")

        token = create_access_token(user["id"], user["email"], auth_method="password")
        return {
            "status": "success",
            "user": {
                "name": user["name"] or "Pengelola Bioflok",
                "email": user["email"],
                "role": "Pengelola Kolam Utama",
                "pond": "Living Lab Bioflok, Kolam C",
                "phone": "+62 812-3456-7890",
                "loginTime": now_wita().strftime("%H:%M WITA"),
            },
            "token": token,
        }
    finally:
        conn.close()


class RegisterRequest(BaseModel):
    name: Optional[str] = "Pengelola Bioflok"
    email: str
    password: str


@app.post("/api/auth/register")
def auth_register(req: RegisterRequest):
    email_clean = (req.email or "").strip().lower()
    name_clean = req.name.strip() if req.name and req.name.strip() else "Pengelola Bioflok"

    if not _is_valid_email(email_clean):
        raise HTTPException(status_code=400, detail="Alamat email tidak valid.")

    if len(req.password or "") < 6:
        raise HTTPException(status_code=400, detail="Kata sandi minimal harus 6 karakter.")

    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM admin_users WHERE LOWER(email) = ?", (email_clean,))
        existing = cursor.fetchone()
        if existing:
            raise HTTPException(
                status_code=409,
                detail="Alamat email sudah terdaftar. Silakan masuk dengan kata sandi Anda.",
            )

        pwd_hash = hash_password(req.password)
        ts_wita = now_wita().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute("""
            INSERT INTO admin_users (email, password, name, updated_at)
            VALUES (?, ?, ?, ?)
        """, (email_clean, pwd_hash, name_clean, ts_wita))
        new_id = cursor.lastrowid
        conn.commit()

        token = create_access_token(new_id, email_clean, auth_method="password")
        return {
            "status": "success",
            "message": "Pendaftaran akun berhasil! Selamat datang.",
            "user": {
                "name": name_clean,
                "email": email_clean,
                "role": "Pengelola Kolam Utama",
                "pond": "Living Lab Bioflok, Kolam C",
                "phone": "+62 812-3456-7890",
                "loginTime": now_wita().strftime("%H:%M WITA"),
            },
            "token": token,
        }
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Gagal mendaftarkan akun: {str(e)}")
    finally:
        conn.close()


class GoogleAuthRequest(BaseModel):
    credential: Optional[str] = None
    id_token: Optional[str] = None
    email: Optional[str] = None
    name: Optional[str] = None
    avatar: Optional[str] = None


@app.post("/api/auth/google")
def auth_google(req: GoogleAuthRequest):
    raw_token = (req.credential or req.id_token or "").strip()
    if not raw_token:
        raise HTTPException(
            status_code=401,
            detail="Token identitas Google (credential atau id_token) wajib disertakan untuk verifikasi.",
        )

    try:
        audience = GOOGLE_CLIENT_ID if GOOGLE_CLIENT_ID else None
        idinfo = google_id_token.verify_oauth2_token(raw_token, google_requests.Request(), audience=audience)
    except Exception as exc:
        raise HTTPException(status_code=401, detail=f"Token Google tidak valid atau kedaluwarsa: {str(exc)}")

    if idinfo.get("iss") not in ("accounts.google.com", "https://accounts.google.com"):
        raise HTTPException(status_code=401, detail="Issuer token Google tidak valid.")

    if not idinfo.get("email_verified"):
        raise HTTPException(status_code=401, detail="Email akun Google belum terverifikasi.")

    email_clean = str(idinfo.get("email", "")).strip().lower()
    if not _is_valid_email(email_clean):
        raise HTTPException(status_code=401, detail="Email pada token Google tidak valid.")

    if req.email and req.email.strip().lower() != email_clean:
        raise HTTPException(status_code=401, detail="Email tidak cocok dengan token identitas Google.")

    verified_name = str(idinfo.get("name") or "").strip()
    fallback_name = email_clean.split("@")[0].replace(".", " ").title()
    name_clean = verified_name or (req.name.strip() if req.name and req.name.strip() else fallback_name)
    avatar_url = idinfo.get("picture") or req.avatar

    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM admin_users WHERE LOWER(email) = ?", (email_clean,))
        user = cursor.fetchone()

        if not user:
            ts_wita = now_wita().strftime("%Y-%m-%d %H:%M:%S")
            cursor.execute("""
                INSERT INTO admin_users (email, password, name, updated_at)
                VALUES (?, '!google_oauth_only', ?, ?)
            """, (email_clean, name_clean, ts_wita))
            user_id = cursor.lastrowid
            conn.commit()
            user_name = name_clean
        else:
            user_id = user["id"]
            user_name = user["name"] or name_clean

        token = create_access_token(user_id, email_clean, auth_method="google")
        return {
            "status": "success",
            "message": "Autentikasi Google terverifikasi berhasil!",
            "user": {
                "name": user_name,
                "email": email_clean,
                "role": "Pengelola Kolam",
                "pond": "Living Lab Bioflok, Kolam C",
                "phone": "+62 812-3456-7890",
                "avatar": avatar_url,
                "loginTime": now_wita().strftime("%H:%M WITA"),
            },
            "token": token,
        }
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Gagal memproses autentikasi Google: {str(e)}")
    finally:
        conn.close()


@app.get("/api/auth/verify")
def auth_verify(request: Request):
    payload = _extract_optional_bearer_payload(request)
    if not payload:
        raise HTTPException(status_code=401, detail="Header Authorization Bearer wajib disertakan.")

    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT id, email, name FROM admin_users WHERE LOWER(email) = ?", (str(payload["email"]).lower(),))
        user = cursor.fetchone()
        if not user:
            raise HTTPException(status_code=401, detail="Akun pengguna tidak ditemukan.")
        return {
            "status": "success",
            "valid": True,
            "user": {"id": user["id"], "email": user["email"], "name": user["name"]},
            "auth_method": payload.get("auth_method"),
        }
    finally:
        conn.close()


class ForgotPasswordRequest(BaseModel):
    email: str


@app.post("/api/auth/forgot-password")
@app.post("/api/auth/forgot-password/request-otp")
def auth_forgot_password(req: ForgotPasswordRequest):
    email_clean = (req.email or "").strip().lower()
    if not _is_valid_email(email_clean):
        raise HTTPException(status_code=400, detail="Alamat email tidak valid.")

    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM admin_users WHERE LOWER(email) = ?", (email_clean,))
        user = cursor.fetchone()

        if not user:
            raise HTTPException(
                status_code=404,
                detail="Alamat email tidak terdaftar sebagai pengelola sistem bioflok.",
            )

        otp_code = f"{secrets.randbelow(900000) + 100000}"
        created_utc = now_utc()
        expires_utc = created_utc + timedelta(minutes=OTP_EXPIRY_MINUTES)

        # Nonaktifkan OTP lama yang belum dipakai untuk email yang sama
        cursor.execute(
            "UPDATE password_resets SET is_used = 1 WHERE LOWER(email) = ? AND is_used = 0",
            (email_clean,),
        )
        cursor.execute("""
            INSERT INTO password_resets (email, otp_code, created_at, expires_at, attempts, is_used)
            VALUES (?, ?, ?, ?, 0, 0)
        """, (
            email_clean,
            otp_code,
            created_utc.strftime("%Y-%m-%d %H:%M:%S"),
            expires_utc.isoformat(),
        ))

        try:
            send_otp_email(email_clean, user["name"] or "Pengelola", otp_code)
        except Exception as e:
            conn.rollback()
            print(f"Error saat mengirim email OTP: {e}")
            raise HTTPException(
                status_code=500,
                detail=f"Gagal mengirimkan email verifikasi: {str(e)}",
            )

        conn.commit()
        return {
            "status": "success",
            "success": True,
            "message": f"Kode verifikasi telah berhasil dikirim ke {email_clean}. Berlaku selama {OTP_EXPIRY_MINUTES} menit.",
        }
    finally:
        conn.close()


def _parse_otp_expiry(reset_entry: sqlite3.Row) -> datetime:
    expires_raw = reset_entry["expires_at"]
    if expires_raw:
        dt = datetime.fromisoformat(expires_raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt

    created_raw = str(reset_entry["created_at"] or "").strip()
    dt = datetime.strptime(created_raw, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return dt + timedelta(minutes=OTP_EXPIRY_MINUTES)


class ResetPasswordRequest(BaseModel):
    email: str
    otp: str
    new_password: str


@app.post("/api/auth/reset-password")
@app.post("/api/auth/forgot-password/reset-with-otp")
def auth_reset_password(req: ResetPasswordRequest):
    email_clean = (req.email or "").strip().lower()
    otp_clean = (req.otp or "").strip()

    if not _is_valid_email(email_clean):
        raise HTTPException(status_code=400, detail="Alamat email tidak valid.")
    if not otp_clean:
        raise HTTPException(status_code=400, detail="Kode verifikasi (OTP) wajib diisi.")
    if len(req.new_password or "") < 6:
        raise HTTPException(status_code=400, detail="Kata sandi baru minimal harus 6 karakter.")

    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT * FROM password_resets
            WHERE LOWER(email) = ? AND is_used = 0
            ORDER BY id DESC LIMIT 1
        """, (email_clean,))
        reset_entry = cursor.fetchone()

        if not reset_entry:
            raise HTTPException(status_code=400, detail="Kode verifikasi (OTP) salah atau sudah tidak berlaku.")

        try:
            expires_at = _parse_otp_expiry(reset_entry)
        except Exception:
            expires_at = now_utc() - timedelta(seconds=1)

        if now_utc() > expires_at:
            cursor.execute("UPDATE password_resets SET is_used = 1 WHERE id = ?", (reset_entry["id"],))
            conn.commit()
            raise HTTPException(status_code=400, detail="Kode verifikasi (OTP) telah kadaluarsa. Silakan minta kode baru.")

        attempts = int(reset_entry["attempts"] or 0)
        if attempts >= OTP_MAX_ATTEMPTS:
            cursor.execute("UPDATE password_resets SET is_used = 1 WHERE id = ?", (reset_entry["id"],))
            conn.commit()
            raise HTTPException(status_code=400, detail="Batas percobaan OTP terlampaui. Silakan minta kode baru.")

        if not hmac.compare_digest(otp_clean, str(reset_entry["otp_code"] or "")):
            new_attempts = attempts + 1
            invalidate = 1 if new_attempts >= OTP_MAX_ATTEMPTS else 0
            cursor.execute(
                "UPDATE password_resets SET attempts = ?, is_used = ? WHERE id = ?",
                (new_attempts, invalidate, reset_entry["id"]),
            )
            conn.commit()
            raise HTTPException(status_code=400, detail="Kode verifikasi (OTP) salah.")

        ts_wita = now_wita().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute("""
            UPDATE admin_users
            SET password = ?, updated_at = ?
            WHERE LOWER(email) = ?
        """, (hash_password(req.new_password), ts_wita, email_clean))

        if cursor.rowcount == 0:
            conn.rollback()
            raise HTTPException(status_code=404, detail="Akun pengguna tidak ditemukan.")

        cursor.execute("UPDATE password_resets SET is_used = 1 WHERE id = ?", (reset_entry["id"],))
        conn.commit()

        return {
            "status": "success",
            "success": True,
            "message": "Kata sandi berhasil diperbarui! Silakan masuk dengan kata sandi baru Anda.",
        }
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Gagal mereset kata sandi: {str(e)}")
    finally:
        conn.close()


class ChangePasswordRequest(BaseModel):
    email: str
    current_password: str
    new_password: str


@app.post("/api/auth/change-password")
def auth_change_password(req: ChangePasswordRequest, request: Request):
    email_clean = (req.email or "").strip().lower()
    bearer_payload = _extract_optional_bearer_payload(request)
    if bearer_payload and str(bearer_payload.get("email", "")).lower() != email_clean:
        raise HTTPException(status_code=403, detail="Token autentikasi tidak sesuai dengan akun yang diminta.")

    if len(req.new_password or "") < 6:
        raise HTTPException(status_code=400, detail="Kata sandi baru minimal harus 6 karakter.")

    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM admin_users WHERE LOWER(email) = ?", (email_clean,))
        user = cursor.fetchone()

        if not user:
            raise HTTPException(status_code=404, detail="Pengguna tidak ditemukan.")

        if not verify_password(req.current_password, user["password"]):
            raise HTTPException(status_code=401, detail="Kata sandi saat ini tidak cocok.")

        ts_wita = now_wita().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute(
            "UPDATE admin_users SET password = ?, updated_at = ? WHERE id = ?",
            (hash_password(req.new_password), ts_wita, user["id"]),
        )
        conn.commit()

        return {
            "status": "success",
            "success": True,
            "message": "Kata sandi berhasil diperbarui!",
        }
    except HTTPException:
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Gagal memperbarui kata sandi: {str(e)}")
    finally:
        conn.close()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=int(os.getenv("PORT", "8000")), reload=True)
