"""
Modul Pencatatan Budidaya Ikan Nila Bioflok (Cultivation Logbook System)
Terintegrasi langsung dua arah dengan Google Sheets:
- 01_CHECKLIST_HARIAN
- 02_PAKAN
- 03_SAMPLING
- 04_PERAWATAN_KOLAM
- 05_REKAP
"""

from datetime import datetime
import json
import os
import sqlite3
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from fastapi import APIRouter, HTTPException, Query
from google.oauth2.service_account import Credentials
import gspread
from pydantic import BaseModel

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(BASE_DIR, ".env")
if os.path.exists(ENV_PATH):
    load_dotenv(ENV_PATH)
else:
    load_dotenv()

CREDENTIALS_PATH = os.path.join(BASE_DIR, "credentials.json")
DB_PATH = os.path.join(BASE_DIR, "bioflok.db")
LOGBOOK_SPREADSHEET_ID = os.getenv("SPREADSHEET_ID", "1-5Twlt3EUlWii5_3bXzSlF7qPSkBSQ2_FRHkLLkGdEg")
WITA_TZ = ZoneInfo("Asia/Makassar")

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

router = APIRouter(prefix="/api/cultivation", tags=["Cultivation Logbook"])

CANONICAL_MODULES = {
    "checklist": "checklist",
    "feeding": "feeding",
    "pakan": "feeding",
    "sampling": "sampling",
    "maintenance": "maintenance",
    "perawatan": "maintenance",
    "recap": "recap",
    "rekap": "recap",
}

SHEET_NAMES = {
    "checklist": "01_CHECKLIST_HARIAN",
    "feeding": "02_PAKAN",
    "sampling": "03_SAMPLING",
    "maintenance": "04_PERAWATAN_KOLAM",
    "recap": "05_REKAP",
}

SHEET_HEADERS = {
    "checklist": [
        "No", "Tanggal", "Hari", "Pakan 09:00", "Pakan 15:30", "Bibis Pakan",
        "Puasa", "Sampling", "Pengurasan", "Kondisi Kolam", "Catatan",
    ],
    "feeding": [
        "No", "Tanggal", "Hari", "Waktu", "Biomassa Dasar (g)",
        "Persentase Pakan (%)", "Target Pakan (g)", "Pakan Aktual (g)",
        "Probiotik (ml)", "Molase (ml)", "Air (ml)", "Lama Bibis (menit)",
        "Status Pemberian", "Catatan",
    ],
    "sampling": [
        "No", "Tanggal", "Hari", "Jumlah Ikan Disampling",
        "Bobot Total Sampel (g)", "Bobot Rata-rata (g/ekor)",
        "Panjang Rata-rata (Cm/ekor)", "Jumlah Ikan Hidup (ekor)",
        "Estimasi Biomassa (g)", "Persentase Pakan (%)",
        "Target Pakan/Hari (g)", "Pemberian per sekali pakan (g)",
    ],
    "maintenance": [
        "No", "Tanggal", "Hari", "Kegiatan", "Tinggi Air Sebelum (cm)",
        "Tinggi Air Sesudah (cm)", "Selisih Tinggi Air (cm)",
        "Estimasi Air Diganti (L)", "Probiotik (ml)", "Molase (ml)",
        "Air (ml)", "Total Bibis (ml)",
    ],
}

ERROR_TOKENS = {"#DIV/0!", "#VALUE!", "#REF!", "#NAME?", "#N/A", "#NUM!", "#ERROR!"}

# Cache lokal dalam memori per modul kanonik (TTL 30 detik)
_cultivation_cache: Dict[str, Any] = {}
_change_callbacks: List[Callable[[], None]] = []


def now_wita() -> datetime:
    return datetime.now(WITA_TZ)


def register_change_callback(callback: Callable[[], None]) -> None:
    if callback not in _change_callbacks:
        _change_callbacks.append(callback)


def _notify_data_changed() -> None:
    for cb in _change_callbacks:
        try:
            cb()
        except Exception as exc:
            print(f"Warning callback change notification: {exc}")


def invalidate_cultivation_cache(module: Optional[str] = None) -> None:
    if module:
        canon = CANONICAL_MODULES.get(module.lower().strip(), module.lower().strip())
        _cultivation_cache.pop(f"{canon}_data", None)
    else:
        _cultivation_cache.clear()
    _cultivation_cache.pop("recap_data", None)
    _notify_data_changed()


def normalize_module(module: str) -> str:
    mod = (module or "").lower().strip()
    if mod not in CANONICAL_MODULES:
        raise HTTPException(status_code=404, detail=f"Modul '{module}' tidak ditemukan.")
    return CANONICAL_MODULES[mod]


def get_service_account_email() -> str:
    google_creds_json = os.getenv("GOOGLE_CREDENTIALS") or os.getenv("GCP_SERVICE_ACCOUNT_JSON")
    if google_creds_json:
        try:
            info = json.loads(google_creds_json)
            if info.get("client_email"):
                return info["client_email"]
        except Exception:
            pass
    for path in ("/etc/secrets/credentials.json", CREDENTIALS_PATH):
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    info = json.load(fh)
                    if info.get("client_email"):
                        return info["client_email"]
            except Exception:
                pass
    return "feeder-bot@smartfeeder-api.iam.gserviceaccount.com"


def get_gspread_client():
    google_creds_json = os.getenv("GOOGLE_CREDENTIALS") or os.getenv("GCP_SERVICE_ACCOUNT_JSON")
    if google_creds_json:
        try:
            creds_info = json.loads(google_creds_json)
            creds = Credentials.from_service_account_info(creds_info, scopes=SCOPES)
            return gspread.authorize(creds)
        except Exception as e:
            print(f"Cultivation gspread env error: {e}")

    secret_file_path = "/etc/secrets/credentials.json"
    target_creds_path = secret_file_path if os.path.exists(secret_file_path) else CREDENTIALS_PATH
    if not os.path.exists(target_creds_path):
        return None
    try:
        creds = Credentials.from_service_account_file(target_creds_path, scopes=SCOPES)
        return gspread.authorize(creds)
    except Exception as e:
        print(f"Cultivation gspread client error: {e}")
        return None


def get_db():
    conn = sqlite3.connect(DB_PATH, timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


def _table_columns(cursor: sqlite3.Cursor, table_name: str) -> set:
    cursor.execute(f"PRAGMA table_info({table_name})")
    return {row[1] for row in cursor.fetchall()}


def init_cultivation_db():
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS cultivation_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                module VARCHAR(50),
                row_idx INTEGER,
                record_data TEXT,
                synced_to_sheets BOOLEAN DEFAULT 0,
                operation VARCHAR(20) DEFAULT 'upsert',
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        cols = _table_columns(cursor, "cultivation_records")
        if "operation" not in cols:
            cursor.execute("ALTER TABLE cultivation_records ADD COLUMN operation VARCHAR(20) DEFAULT 'upsert'")

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS cultivation_sheet_cache (
                module VARCHAR(50) PRIMARY KEY,
                sheet_title VARCHAR(100),
                headers_json TEXT,
                rows_json TEXT,
                recap_json TEXT,
                updated_at TEXT
            )
        """)

        # Migrasi aman nama modul alias lama ke nama modul kanonik
        alias_map = {
            "pakan": "feeding",
            "perawatan": "maintenance",
            "rekap": "recap",
        }
        for old_mod, new_mod in alias_map.items():
            cursor.execute("UPDATE cultivation_records SET module = ? WHERE LOWER(module) = ?", (new_mod, old_mod))

        # Tangani potensi duplikasi row_idx pada record unsynced bawaan versi sebelumnya
        cursor.execute("""
            SELECT id, module, row_idx, record_data
            FROM cultivation_records
            WHERE synced_to_sheets = 0
            ORDER BY id ASC
        """)
        unsynced_rows = cursor.fetchall()
        seen_keys: Dict[Tuple[str, int], int] = {}
        max_row_by_mod: Dict[str, int] = {}
        for row in unsynced_rows:
            mod_name = row["module"]
            r_idx = row["row_idx"] or 0
            max_row_by_mod[mod_name] = max(max_row_by_mod.get(mod_name, 1), r_idx)

        for row in unsynced_rows:
            mod_name = row["module"]
            r_idx = row["row_idx"] or 0
            key = (mod_name, r_idx)
            if key in seen_keys or r_idx < 2:
                new_r_idx = max(max_row_by_mod.get(mod_name, 1) + 1, 2)
                max_row_by_mod[mod_name] = new_r_idx
                try:
                    data_obj = json.loads(row["record_data"])
                except Exception:
                    data_obj = {}
                data_obj["row_idx"] = new_r_idx
                if str(data_obj.get("No", "")).strip().isdigit():
                    data_obj["No"] = str(int(data_obj["No"]) + 1)
                cursor.execute("""
                    UPDATE cultivation_records
                    SET row_idx = ?, record_data = ?, operation = 'create'
                    WHERE id = ?
                """, (new_r_idx, json.dumps(data_obj), row["id"]))
            else:
                seen_keys[key] = row["id"]

        conn.commit()
    finally:
        conn.close()


init_cultivation_db()


def parse_logbook_date(date_str: Optional[str], default_today: bool = False) -> Tuple[datetime, str, str]:
    """
    Memvalidasi dan menormalkan tanggal logbook ke format M/D/YYYY (sesuai sheet)
    serta menghitung nama hari dalam bahasa Inggris.
    Mendukung input YYYY-MM-DD, M/D/YYYY, dan DD/MM/YYYY (bila tanggal > 12).
    """
    raw = str(date_str or "").strip()
    if not raw:
        if not default_today:
            raise ValueError("Tanggal wajib diisi.")
        dt = now_wita().replace(tzinfo=None)
        return dt, f"{dt.month}/{dt.day}/{dt.year}", dt.strftime("%A")

    dt = None
    if "-" in raw:
        for fmt in ("%Y-%m-%d", "%d-%m-%Y"):
            try:
                dt = datetime.strptime(raw, fmt)
                break
            except ValueError:
                continue
    elif "/" in raw:
        parts = raw.split("/")
        if len(parts) == 3 and all(p.strip().isdigit() for p in parts):
            p0, p1, p2 = int(parts[0]), int(parts[1]), int(parts[2])
            if len(parts[0]) == 4:
                # YYYY/MM/DD
                try:
                    dt = datetime(p0, p1, p2)
                except ValueError:
                    dt = None
            else:
                # Format sheet adalah M/D/YYYY. Bila bagian pertama > 12, perlakukan sebagai D/M/YYYY.
                if p0 > 12 and p1 <= 12:
                    try:
                        dt = datetime(p2, p1, p0)
                    except ValueError:
                        dt = None
                else:
                    try:
                        dt = datetime(p2, p0, p1)
                    except ValueError:
                        try:
                            dt = datetime(p2, p1, p0)
                        except ValueError:
                            dt = None

    if dt is None:
        raise ValueError(f"Format tanggal '{raw}' tidak valid. Gunakan format M/D/YYYY atau YYYY-MM-DD.")

    normalized = f"{dt.month}/{dt.day}/{dt.year}"
    return dt, normalized, dt.strftime("%A")


def parse_day_from_date(date_str: str) -> str:
    """Mengubah tanggal menjadi nama hari dalam bahasa Inggris (sesuai format sheet)."""
    try:
        _, _, day_name = parse_logbook_date(date_str, default_today=False)
        return day_name
    except Exception:
        return ""


def clean_num(val, default: Optional[float] = 0.0) -> Optional[float]:
    if val is None:
        return default
    s = str(val).strip()
    if s == "" or s in ERROR_TOKENS or s == "-":
        return default
    try:
        # Tangani pemisah desimal koma atau titik secara aman
        if "," in s and "." in s:
            if s.rfind(",") > s.rfind("."):
                s = s.replace(".", "").replace(",", ".")
            else:
                s = s.replace(",", "")
        elif "," in s:
            s = s.replace(",", ".")
        return float(s.replace("%", "").strip())
    except Exception:
        return default


def _extract_value(rec: Dict[str, Any], *keys: str) -> Any:
    for k in keys:
        if k in rec and rec[k] is not None and str(rec[k]).strip() != "":
            return rec[k]
    return None


def _parse_required_float(rec: Dict[str, Any], field_label: str, *keys: str, min_val: Optional[float] = None, max_val: Optional[float] = None, strict_gt: bool = False) -> float:
    raw = _extract_value(rec, *keys)
    if raw is None:
        raise HTTPException(status_code=400, detail=f"Field '{field_label}' wajib diisi dan tidak boleh kosong.")
    val = clean_num(raw, default=None)
    if val is None:
        raise HTTPException(status_code=400, detail=f"Field '{field_label}' harus berupa angka yang valid.")
    if strict_gt and min_val is not None and val <= min_val:
        raise HTTPException(status_code=400, detail=f"Field '{field_label}' harus lebih besar dari {min_val}.")
    if not strict_gt and min_val is not None and val < min_val:
        raise HTTPException(status_code=400, detail=f"Field '{field_label}' tidak boleh kurang dari {min_val}.")
    if max_val is not None and val > max_val:
        raise HTTPException(status_code=400, detail=f"Field '{field_label}' tidak boleh melebihi {max_val}.")
    return float(val)


def _parse_required_int(rec: Dict[str, Any], field_label: str, *keys: str, min_val: Optional[int] = None, strict_gt: bool = False) -> int:
    val = _parse_required_float(rec, field_label, *keys, min_val=float(min_val) if min_val is not None else None, strict_gt=strict_gt)
    return int(round(val))


def _sheet_num(val: float) -> Any:
    if float(val).is_integer():
        return int(val)
    return round(float(val), 4)


def _parse_optional_supplement(raw: Any, field_label: str) -> Any:
    if raw is None or str(raw).strip() == "":
        return "-"
    s = str(raw).strip()
    if s == "-":
        return "-"
    num = clean_num(s, default=None)
    if num is None or num < 0:
        raise HTTPException(status_code=400, detail=f"Field '{field_label}' harus berupa angka >= 0 atau '-'.")
    return _sheet_num(num)


def _is_footer_row(row: List[Any]) -> bool:
    if not row:
        return False
    first_cell = str(row[0]).strip()
    return first_cell.startswith("Petunjuk") or first_cell.startswith("Catatan")


def _row_is_empty(row: List[Any]) -> bool:
    return not row or not any(str(c).strip() != "" for c in row)


def _compute_row_formulas_for_display(mod: str, item: Dict[str, Any]) -> Dict[str, Any]:
    """Pastikan nilai turunan/formula terbaca bersih dan tidak menampilkan token error sheet."""
    for k, v in list(item.items()):
        if isinstance(v, str) and v.strip() in ERROR_TOKENS:
            item[k] = ""

    if mod == "feeding":
        biomass = clean_num(item.get("Biomassa Dasar (g)"), default=None)
        pct = clean_num(item.get("Persentase Pakan (%)"), default=None)
        target = clean_num(item.get("Target Pakan (g)"), default=None)
        if target is None and biomass is not None and pct is not None:
            item["Target Pakan (g)"] = round(biomass * pct / 100.0, 2)

    elif mod == "sampling":
        sample_count = clean_num(item.get("Jumlah Ikan Disampling"), default=None)
        sample_weight = clean_num(item.get("Bobot Total Sampel (g)"), default=None)
        live_count = clean_num(item.get("Jumlah Ikan Hidup (ekor)"), default=None)
        pct = clean_num(item.get("Persentase Pakan (%)"), default=None)

        avg_w = clean_num(item.get("Bobot Rata-rata (g/ekor)"), default=None)
        if (avg_w is None or avg_w == 0) and sample_count and sample_count > 0 and sample_weight is not None:
            avg_w = round(sample_weight / sample_count, 2)
            item["Bobot Rata-rata (g/ekor)"] = avg_w

        est_bio = clean_num(item.get("Estimasi Biomassa (g)"), default=None)
        if est_bio is None and avg_w is not None and live_count is not None:
            est_bio = round(avg_w * live_count, 2)
            item["Estimasi Biomassa (g)"] = est_bio

        target_day = clean_num(item.get("Target Pakan/Hari (g)"), default=None)
        if (target_day is None or target_day == 0) and est_bio is not None and pct is not None:
            target_day = round(est_bio * pct / 100.0, 2)
            item["Target Pakan/Hari (g)"] = target_day

        portion = clean_num(item.get("Pemberian per sekali pakan (g)"), default=None)
        if (portion is None or portion == 0) and target_day is not None:
            item["Pemberian per sekali pakan (g)"] = round(target_day / 2.0, 2)

    elif mod == "maintenance":
        before = clean_num(item.get("Tinggi Air Sebelum (cm)"), default=None)
        after = clean_num(item.get("Tinggi Air Sesudah (cm)"), default=None)
        diff = clean_num(item.get("Selisih Tinggi Air (cm)"), default=None)
        if diff is None and before is not None and after is not None:
            diff = round(before - after, 2)
            item["Selisih Tinggi Air (cm)"] = diff

        water_l = clean_num(item.get("Estimasi Air Diganti (L)"), default=None)
        if water_l is None and diff is not None:
            water_l = round(diff * 20.0, 2)
            item["Estimasi Air Diganti (L)"] = water_l

        if water_l is not None:
            if clean_num(item.get("Probiotik (ml)"), default=None) is None:
                item["Probiotik (ml)"] = round(water_l * 450.0 / 5000.0, 2)
            if clean_num(item.get("Molase (ml)"), default=None) is None:
                item["Molase (ml)"] = round(water_l * 250.0 / 5000.0, 2)
            if clean_num(item.get("Air (ml)"), default=None) is None:
                item["Air (ml)"] = round(water_l * 1000.0 / 5000.0, 2)
            prob = clean_num(item.get("Probiotik (ml)"), default=0.0) or 0.0
            mol = clean_num(item.get("Molase (ml)"), default=0.0) or 0.0
            air = clean_num(item.get("Air (ml)"), default=0.0) or 0.0
            if clean_num(item.get("Total Bibis (ml)"), default=None) is None:
                item["Total Bibis (ml)"] = round(prob + mol + air, 2)

    return item


def validate_and_build_record(
    mod: str,
    rec: Dict[str, Any],
    target_row: int,
    no_value: Any,
) -> Tuple[List[Any], Dict[str, Any]]:
    """
    Memvalidasi input budidaya, menghitung nilai turunan untuk penyimpanan lokal,
    dan membangun daftar nilai + formula Google Sheets.
    """
    if target_row < 2:
        raise HTTPException(status_code=400, detail="Nomor baris tidak valid (baris 1 adalah header).")

    raw_date = rec.get("Tanggal") or rec.get("date")
    try:
        _, date_str, day_str = parse_logbook_date(raw_date, default_today=False)
    except ValueError as err:
        raise HTTPException(status_code=400, detail=str(err))

    no_clean = str(no_value).strip()
    no_sheet_val: Any = int(no_clean) if no_clean.isdigit() else no_clean

    merged_item = dict(rec)
    merged_item["No"] = no_clean
    merged_item["Tanggal"] = date_str
    merged_item["Hari"] = day_str
    merged_item["row_idx"] = target_row

    if mod == "checklist":
        pakan_pagi = str(rec.get("Pakan 09:00") or "✓ Selesai").strip()
        pakan_sore = str(rec.get("Pakan 15:30") or "✓ Selesai").strip()
        bibis = str(rec.get("Bibis Pakan") or "✓ Selesai").strip()
        puasa = str(rec.get("Puasa") or "✗ Tidak").strip()
        sampling = str(rec.get("Sampling") or "✗ Tidak").strip()
        pengurasan = str(rec.get("Pengurasan") or "✗ Tidak").strip()
        kondisi = str(rec.get("Kondisi Kolam") or "Baik").strip()
        catatan = str(rec.get("Catatan") or "").strip()

        values_to_save = [
            no_sheet_val,
            date_str,
            day_str,
            pakan_pagi,
            pakan_sore,
            bibis,
            puasa,
            sampling,
            pengurasan,
            kondisi,
            catatan,
        ]
        merged_item.update({
            "Pakan 09:00": pakan_pagi,
            "Pakan 15:30": pakan_sore,
            "Bibis Pakan": bibis,
            "Puasa": puasa,
            "Sampling": sampling,
            "Pengurasan": pengurasan,
            "Kondisi Kolam": kondisi,
            "Catatan": catatan,
        })
        return values_to_save, merged_item

    if mod == "feeding":
        waktu = str(_extract_value(rec, "Waktu", "time") or "").strip()
        if not waktu:
            raise HTTPException(status_code=400, detail="Field 'Waktu' pemberian pakan wajib diisi.")

        status_pemberian = str(_extract_value(rec, "Status Pemberian") or "✓ Diberikan").strip()
        biomassa_dasar = _parse_required_float(rec, "Biomassa Dasar (g)", "Biomassa Dasar (g)", min_val=0.0, strict_gt=False)
        persentase_pakan = _parse_required_float(rec, "Persentase Pakan (%)", "Persentase Pakan (%)", min_val=0.0, max_val=100.0)

        raw_aktual = _extract_value(rec, "Pakan Aktual (g)")
        if raw_aktual is None:
            if "tidak" in status_pemberian.lower() or "tunda" in status_pemberian.lower():
                pakan_aktual = 0.0
            else:
                raise HTTPException(status_code=400, detail="Field 'Pakan Aktual (g)' wajib diisi.")
        else:
            pakan_aktual = _parse_required_float(rec, "Pakan Aktual (g)", "Pakan Aktual (g)", min_val=0.0)

        probiotik = _parse_optional_supplement(_extract_value(rec, "Probiotik (ml)"), "Probiotik (ml)")
        molase = _parse_optional_supplement(_extract_value(rec, "Molase (ml)"), "Molase (ml)")
        air_bibis = _parse_optional_supplement(_extract_value(rec, "Air (ml)"), "Air (ml)")
        lama_bibis = _parse_optional_supplement(_extract_value(rec, "Lama Bibis (menit)"), "Lama Bibis (menit)")
        catatan = str(rec.get("Catatan") or "").strip()

        target_pakan = round((biomassa_dasar * persentase_pakan) / 100.0, 2)
        formula_target = f'=IF(OR(E{target_row}="",F{target_row}=""),"",E{target_row}*F{target_row}/100)'

        values_to_save = [
            no_sheet_val,
            date_str,
            day_str,
            waktu,
            _sheet_num(biomassa_dasar),
            _sheet_num(persentase_pakan),
            formula_target,
            _sheet_num(pakan_aktual),
            probiotik,
            molase,
            air_bibis,
            lama_bibis,
            status_pemberian,
            catatan,
        ]
        merged_item.update({
            "Waktu": waktu,
            "Biomassa Dasar (g)": _sheet_num(biomassa_dasar),
            "Persentase Pakan (%)": _sheet_num(persentase_pakan),
            "Target Pakan (g)": target_pakan,
            "Pakan Aktual (g)": _sheet_num(pakan_aktual),
            "Probiotik (ml)": probiotik,
            "Molase (ml)": molase,
            "Air (ml)": air_bibis,
            "Lama Bibis (menit)": lama_bibis,
            "Status Pemberian": status_pemberian,
            "Catatan": catatan,
        })
        return values_to_save, merged_item

    if mod == "sampling":
        sample_count = _parse_required_int(rec, "Jumlah Ikan Disampling", "Jumlah Ikan Disampling", min_val=0, strict_gt=True)
        sample_weight = _parse_required_float(rec, "Bobot Total Sampel (g)", "Bobot Total Sampel (g)", min_val=0.0, strict_gt=True)
        avg_length = _parse_required_float(rec, "Panjang Rata-rata (Cm/ekor)", "Panjang Rata-rata (Cm/ekor)", min_val=0.0, strict_gt=True)
        live_count = _parse_required_int(rec, "Jumlah Ikan Hidup (ekor)", "Jumlah Ikan Hidup (ekor)", min_val=0, strict_gt=False)
        feed_pct = _parse_required_float(rec, "Persentase Pakan (%)", "Persentase Pakan (%)", min_val=0.0, max_val=100.0)

        avg_weight = round(sample_weight / sample_count, 2)
        est_biomass = round(avg_weight * live_count, 2)
        target_daily = round((est_biomass * feed_pct) / 100.0, 2)
        portion_feed = round(target_daily / 2.0, 2)

        formula_avg_w = f'=E{target_row}/D{target_row}'
        formula_biomass = f'=IF(OR(F{target_row}="",H{target_row}=""),"",F{target_row}*H{target_row})'
        formula_target_daily = f'=IF(OR(I{target_row}="",J{target_row}=""),"",I{target_row}*J{target_row}/100)'
        formula_portion = f'=K{target_row}/2'

        values_to_save = [
            no_sheet_val,
            date_str,
            day_str,
            sample_count,
            _sheet_num(sample_weight),
            formula_avg_w,
            _sheet_num(avg_length),
            live_count,
            formula_biomass,
            _sheet_num(feed_pct),
            formula_target_daily,
            formula_portion,
        ]
        merged_item.update({
            "Jumlah Ikan Disampling": sample_count,
            "Bobot Total Sampel (g)": _sheet_num(sample_weight),
            "Bobot Rata-rata (g/ekor)": avg_weight,
            "Panjang Rata-rata (Cm/ekor)": _sheet_num(avg_length),
            "Jumlah Ikan Hidup (ekor)": live_count,
            "Estimasi Biomassa (g)": est_biomass,
            "Persentase Pakan (%)": _sheet_num(feed_pct),
            "Target Pakan/Hari (g)": target_daily,
            "Pemberian per sekali pakan (g)": portion_feed,
        })
        return values_to_save, merged_item

    if mod == "maintenance":
        kegiatan = str(_extract_value(rec, "Kegiatan") or "").strip()
        if not kegiatan:
            raise HTTPException(status_code=400, detail="Field 'Kegiatan' perawatan wajib diisi.")
        before_cm = _parse_required_float(rec, "Tinggi Air Sebelum (cm)", "Tinggi Air Sebelum (cm)", min_val=0.0)
        after_cm = _parse_required_float(rec, "Tinggi Air Sesudah (cm)", "Tinggi Air Sesudah (cm)", min_val=0.0)
        if "pengurasan" in kegiatan.lower() and before_cm < after_cm:
            raise HTTPException(
                status_code=400,
                detail="Untuk pengurasan kolam, tinggi air sebelum harus lebih besar atau sama dengan tinggi air sesudah.",
            )

        diff_cm = round(before_cm - after_cm, 2)
        water_l = round(diff_cm * 20.0, 2)
        probiotic_ml = round(water_l * 450.0 / 5000.0, 2)
        molasses_ml = round(water_l * 250.0 / 5000.0, 2)
        air_ml = round(water_l * 1000.0 / 5000.0, 2)
        total_bibis_ml = round(probiotic_ml + molasses_ml + air_ml, 2)

        formula_diff = f'=IF(OR(E{target_row}="",F{target_row}=""),"",E{target_row}-F{target_row})'
        formula_water = f'=IF(G{target_row}="","", G{target_row}*20)'
        formula_probiotic = f'=IF(H{target_row}="","",H{target_row}*450/5000)'
        formula_molasses = f'=IF(H{target_row}="","",H{target_row}*250/5000)'
        formula_air = f'=IF(H{target_row}="","",H{target_row}*1000/5000)'
        formula_total = f'=I{target_row}+J{target_row}+K{target_row}'

        values_to_save = [
            no_sheet_val,
            date_str,
            day_str,
            kegiatan,
            _sheet_num(before_cm),
            _sheet_num(after_cm),
            formula_diff,
            formula_water,
            formula_probiotic,
            formula_molasses,
            formula_air,
            formula_total,
        ]
        merged_item.update({
            "Kegiatan": kegiatan,
            "Tinggi Air Sebelum (cm)": _sheet_num(before_cm),
            "Tinggi Air Sesudah (cm)": _sheet_num(after_cm),
            "Selisih Tinggi Air (cm)": diff_cm,
            "Estimasi Air Diganti (L)": water_l,
            "Probiotik (ml)": probiotic_ml,
            "Molase (ml)": molasses_ml,
            "Air (ml)": air_ml,
            "Total Bibis (ml)": total_bibis_ml,
        })
        return values_to_save, merged_item

    raise HTTPException(status_code=400, detail="Modul tidak valid.")


def _save_sheet_cache(
    mod: str,
    sheet_title: str,
    headers: Optional[List[str]] = None,
    rows: Optional[List[Dict[str, Any]]] = None,
    recap_data: Optional[Dict[str, Any]] = None,
) -> None:
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO cultivation_sheet_cache (module, sheet_title, headers_json, rows_json, recap_json, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(module) DO UPDATE SET
                sheet_title = excluded.sheet_title,
                headers_json = COALESCE(excluded.headers_json, cultivation_sheet_cache.headers_json),
                rows_json = COALESCE(excluded.rows_json, cultivation_sheet_cache.rows_json),
                recap_json = COALESCE(excluded.recap_json, cultivation_sheet_cache.recap_json),
                updated_at = excluded.updated_at
        """, (
            mod,
            sheet_title,
            json.dumps(headers) if headers is not None else None,
            json.dumps(rows) if rows is not None else None,
            json.dumps(recap_data) if recap_data is not None else None,
            now_wita().isoformat(),
        ))
        conn.commit()
    except Exception as exc:
        print(f"Warning saving sheet cache ({mod}): {exc}")
    finally:
        conn.close()


def _load_sheet_cache(mod: str) -> Optional[Dict[str, Any]]:
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT sheet_title, headers_json, rows_json, recap_json, updated_at FROM cultivation_sheet_cache WHERE module = ?",
            (mod,),
        )
        row = cursor.fetchone()
        if not row:
            return None
        return {
            "sheet_title": row["sheet_title"],
            "headers": json.loads(row["headers_json"]) if row["headers_json"] else SHEET_HEADERS.get(mod, []),
            "rows": json.loads(row["rows_json"]) if row["rows_json"] else [],
            "recap": json.loads(row["recap_json"]) if row["recap_json"] else None,
            "updated_at": row["updated_at"],
        }
    finally:
        conn.close()


def _parse_sheet_table_rows(mod: str, all_vals: List[List[Any]]) -> Tuple[List[str], List[Dict[str, Any]]]:
    if not all_vals:
        return SHEET_HEADERS.get(mod, []), []

    raw_headers = [str(h).strip() for h in all_vals[0]]
    headers = [h for h in raw_headers if h]
    data_rows: List[Dict[str, Any]] = []

    for idx, row in enumerate(all_vals[1:], start=2):
        if _row_is_empty(row):
            continue
        if _is_footer_row(row):
            break

        item: Dict[str, Any] = {"row_idx": idx}
        for col_idx, col_name in enumerate(raw_headers):
            if not col_name:
                continue
            item[col_name] = row[col_idx] if col_idx < len(row) else ""

        data_rows.append(_compute_row_formulas_for_display(mod, item))

    return headers, data_rows


def _merge_local_records(
    mod: str,
    base_rows: List[Dict[str, Any]],
    include_synced_newer_than: Optional[str] = None,
) -> List[Dict[str, Any]]:
    """
    Menggabungkan baris dari Google Sheets (atau cache SQLite) dengan perubahan lokal di cultivation_records.
    Saat membaca langsung dari Google Sheets yang hidup, hanya record unsynced (synced_to_sheets = 0)
    yang menimpa atau ditambahkan agar data Google Sheets yang sudah tersinkron tetap menjadi sumber utama.
    """
    rows = [dict(r) for r in base_rows]
    conn = get_db()
    try:
        cursor = conn.cursor()
        if include_synced_newer_than is not None:
            cursor.execute("""
                SELECT id, row_idx, record_data, synced_to_sheets, operation, updated_at
                FROM cultivation_records
                WHERE module = ? AND (synced_to_sheets = 0 OR updated_at >= ?)
                ORDER BY id ASC
            """, (mod, include_synced_newer_than))
        else:
            cursor.execute("""
                SELECT id, row_idx, record_data, synced_to_sheets, operation, updated_at
                FROM cultivation_records
                WHERE module = ? AND synced_to_sheets = 0
                ORDER BY id ASC
            """, (mod,))
        local_edits = cursor.fetchall()
    finally:
        conn.close()

    by_row_idx = {r["row_idx"]: idx for idx, r in enumerate(rows) if "row_idx" in r}
    for le in local_edits:
        r_idx = le["row_idx"]
        op = (le["operation"] or "").lower()
        if op == "delete" and not le["synced_to_sheets"]:
            rows = [r for r in rows if r.get("row_idx") != r_idx]
            by_row_idx = {r["row_idx"]: idx for idx, r in enumerate(rows) if "row_idx" in r}
            continue

        try:
            local_item = json.loads(le["record_data"])
        except Exception:
            continue
        local_item["row_idx"] = r_idx
        local_item["_is_local"] = True
        local_item["_synced_to_sheets"] = bool(le["synced_to_sheets"])
        local_item = _compute_row_formulas_for_display(mod, local_item)

        if r_idx in by_row_idx:
            pos = by_row_idx[r_idx]
            rows[pos].update(local_item)
        else:
            by_row_idx[r_idx] = len(rows)
            rows.append(local_item)

    rows.sort(key=lambda r: (int(r.get("row_idx") or 0), int(clean_num(r.get("No"), 0) or 0)))
    return rows


def _find_next_available_row(
    all_vals: List[List[Any]],
    claimed_row_indices: set,
) -> Tuple[int, bool]:
    """
    Menentukan nomor baris target berikutnya (>= 2) secara aman.
    Mengembalikan (target_row, needs_insert_before_footer).
    Tidak pernah menimpa header (baris 1), data yang sudah terisi, atau baris Petunjuk/Catatan.
    """
    if not all_vals:
        candidate = 2
        while candidate in claimed_row_indices:
            candidate += 1
        return candidate, False

    for idx, row in enumerate(all_vals[1:], start=2):
        if _is_footer_row(row):
            # Jika mencapai baris Petunjuk/Catatan dan belum menemukan baris kosong,
            # sisipkan baris baru tepat di atas footer agar footer tidak tertimpa.
            return idx, True
        if _row_is_empty(row) and idx not in claimed_row_indices:
            return idx, False

    candidate = max(len(all_vals) + 1, 2)
    while candidate in claimed_row_indices:
        candidate += 1
    return candidate, False


def _get_claimed_pending_rows_and_max_no(mod: str) -> Tuple[set, int, int]:
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT row_idx, record_data FROM cultivation_records WHERE module = ? AND synced_to_sheets = 0",
            (mod,),
        )
        claimed = set()
        max_no = 0
        max_row = 1
        for r in cursor.fetchall():
            if r["row_idx"]:
                claimed.add(int(r["row_idx"]))
                max_row = max(max_row, int(r["row_idx"]))
            try:
                obj = json.loads(r["record_data"])
                no_val = str(obj.get("No", "")).strip()
                if no_val.isdigit():
                    max_no = max(max_no, int(no_val))
            except Exception:
                pass
        return claimed, max_no, max_row
    finally:
        conn.close()


def _sync_biomass_from_sampling(cursor: sqlite3.Cursor, merged_item: Dict[str, Any]) -> None:
    try:
        fish_count = int(clean_num(merged_item.get("Jumlah Ikan Hidup (ekor)"), 0) or 0)
        avg_w = float(clean_num(merged_item.get("Bobot Rata-rata (g/ekor)"), 0.0) or 0.0)
        feed_pct = float(clean_num(merged_item.get("Persentase Pakan (%)"), 3.0) or 3.0)
        if fish_count <= 0 or avg_w <= 0:
            return
        total_kg = round((fish_count * avg_w) / 1000.0, 2)
        cols = _table_columns(cursor, "biomass_settings")
        if "is_manual_override" in cols and "source" in cols:
            cursor.execute("""
                INSERT INTO biomass_settings (id, fish_count, avg_weight_gram, total_biomass_kg, daily_feed_rate_percent, is_manual_override, source, updated_at)
                VALUES (1, ?, ?, ?, ?, 0, 'sampling_sync', CURRENT_TIMESTAMP)
                ON CONFLICT(id) DO UPDATE SET
                    fish_count = excluded.fish_count,
                    avg_weight_gram = excluded.avg_weight_gram,
                    total_biomass_kg = excluded.total_biomass_kg,
                    daily_feed_rate_percent = excluded.daily_feed_rate_percent,
                    is_manual_override = 0,
                    source = 'sampling_sync',
                    updated_at = CURRENT_TIMESTAMP
            """, (fish_count, avg_w, total_kg, feed_pct))
        else:
            cursor.execute("""
                INSERT INTO biomass_settings (id, fish_count, avg_weight_gram, total_biomass_kg, daily_feed_rate_percent, updated_at)
                VALUES (1, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(id) DO UPDATE SET
                    fish_count = excluded.fish_count,
                    avg_weight_gram = excluded.avg_weight_gram,
                    total_biomass_kg = excluded.total_biomass_kg,
                    daily_feed_rate_percent = excluded.daily_feed_rate_percent,
                    updated_at = CURRENT_TIMESTAMP
            """, (fish_count, avg_w, total_kg, feed_pct))
    except Exception as exc:
        print(f"Warning sync biomass_settings: {exc}")


def _write_row_to_worksheet(worksheet, target_row: int, values_to_save: List[Any], needs_insert: bool = False) -> None:
    if target_row < 2:
        raise ValueError("Nomor baris target harus >= 2 agar tidak menimpa header.")
    if needs_insert:
        worksheet.insert_row(values_to_save, index=target_row, value_input_option="USER_ENTERED")
    else:
        end_col_letter = chr(ord("A") + len(values_to_save) - 1)
        update_range = f"A{target_row}:{end_col_letter}{target_row}"
        worksheet.update(range_name=update_range, values=[values_to_save], value_input_option="USER_ENTERED")


def _shift_local_rows_after_delete(cursor: sqlite3.Cursor, mod: str, deleted_row_idx: int) -> None:
    cursor.execute(
        "SELECT id, row_idx, record_data FROM cultivation_records WHERE module = ? AND row_idx > ? ORDER BY row_idx ASC",
        (mod, deleted_row_idx),
    )
    for row in cursor.fetchall():
        new_r_idx = int(row["row_idx"]) - 1
        try:
            obj = json.loads(row["record_data"])
        except Exception:
            obj = {}
        obj["row_idx"] = new_r_idx
        cursor.execute(
            "UPDATE cultivation_records SET row_idx = ?, record_data = ? WHERE id = ?",
            (new_r_idx, json.dumps(obj), row["id"]),
        )


def _build_recap_payload(
    summary_dict: Dict[str, str],
    sampling_recap: List[Dict[str, Any]],
    sampling_rows: List[Dict[str, Any]],
    feeding_rows: List[Dict[str, Any]],
    offline_mode: bool = False,
) -> Dict[str, Any]:
    start_date_str = str(summary_dict.get("Tanggal mulai") or "").strip()
    end_date_str = str(summary_dict.get("Tanggal akhir") or "").strip()

    duration_days = clean_num(summary_dict.get("Lama pemeliharaan (hari)"), default=None)
    if duration_days is None and start_date_str and end_date_str:
        try:
            start_dt, _, _ = parse_logbook_date(start_date_str)
            end_dt, _, _ = parse_logbook_date(end_date_str)
            duration_days = max(1, (end_dt.date() - start_dt.date()).days + 1)
        except Exception:
            duration_days = 0

    initial_pop = clean_num(summary_dict.get("Populasi awal (ekor)"), default=None)
    initial_weight = clean_num(summary_dict.get("Bobot awal/ekor (g)"), default=None)
    initial_biomass = clean_num(summary_dict.get("Biomassa awal (g)"), default=None)
    if initial_biomass is None and initial_pop is not None and initial_weight is not None:
        initial_biomass = round(initial_pop * initial_weight, 2)

    # Cari sampling terisi terakhir dari 03_SAMPLING (termasuk edit/create lokal)
    filled_samplings = [
        r for r in sampling_rows
        if clean_num(r.get("Bobot Total Sampel (g)"), default=None) not in (None, 0.0)
        and clean_num(r.get("Estimasi Biomassa (g)"), default=None) not in (None, 0.0)
    ]
    latest_sampling = filled_samplings[-1] if filled_samplings else {}

    # Pastikan sampling_recap juga sinkron dengan sampling_rows bila ada perubahan lokal/offline
    if filled_samplings and not sampling_recap:
        sampling_recap = [
            {
                "date": str(r.get("Tanggal", "")).strip(),
                "avg_weight": clean_num(r.get("Bobot Rata-rata (g/ekor)"), 0.0) or 0.0,
                "biomass": clean_num(r.get("Estimasi Biomassa (g)"), 0.0) or 0.0,
            }
            for r in filled_samplings
        ]
    elif filled_samplings:
        recap_by_date = {item["date"]: item for item in sampling_recap}
        for r in filled_samplings:
            d = str(r.get("Tanggal", "")).strip()
            if not d:
                continue
            avg_w = clean_num(r.get("Bobot Rata-rata (g/ekor)"), 0.0) or 0.0
            bio = clean_num(r.get("Estimasi Biomassa (g)"), 0.0) or 0.0
            if d in recap_by_date:
                recap_by_date[d]["avg_weight"] = avg_w
                recap_by_date[d]["biomass"] = bio
            else:
                new_entry = {"date": d, "avg_weight": avg_w, "biomass": bio}
                sampling_recap.append(new_entry)
                recap_by_date[d] = new_entry

    latest_recap = sampling_recap[-1] if sampling_recap else {}

    curr_pop = clean_num(summary_dict.get("Populasi akhir (ekor)"), default=None)
    if curr_pop is None:
        curr_pop = clean_num(latest_sampling.get("Jumlah Ikan Hidup (ekor)"), default=None)

    curr_weight = clean_num(summary_dict.get("Bobot rata-rata akhir (g/ekor)"), default=None)
    if curr_weight is None:
        curr_weight = clean_num(latest_sampling.get("Bobot Rata-rata (g/ekor)"), default=None)
    if curr_weight is None:
        curr_weight = clean_num(latest_recap.get("avg_weight"), default=None)

    curr_biomass = clean_num(summary_dict.get("Biomassa akhir (g)"), default=None)
    if curr_biomass is None:
        curr_biomass = clean_num(latest_sampling.get("Estimasi Biomassa (g)"), default=None)
    if curr_biomass is None:
        curr_biomass = clean_num(latest_recap.get("biomass"), default=None)
    if curr_biomass is None and curr_pop is not None and curr_weight is not None:
        curr_biomass = round(curr_pop * curr_weight, 2)

    total_feed = clean_num(summary_dict.get("Total pakan aktual (g)"), default=None)
    if total_feed is None and feeding_rows:
        total_feed = round(sum(clean_num(r.get("Pakan Aktual (g)"), 0.0) or 0.0 for r in feeding_rows), 2)
    else:
        # Tambahkan pakan lokal yang belum tersinkron ke Sheets bila offline/pending
        conn = get_db()
        try:
            cursor = conn.cursor()
            cursor.execute("SELECT record_data FROM cultivation_records WHERE module = 'feeding' AND synced_to_sheets = 0 AND operation = 'create'")
            for row in cursor.fetchall():
                try:
                    obj = json.loads(row["record_data"])
                    total_feed = (total_feed or 0.0) + (clean_num(obj.get("Pakan Aktual (g)"), 0.0) or 0.0)
                except Exception:
                    pass
        finally:
            conn.close()

    biomass_gain = None
    if curr_biomass is not None and initial_biomass is not None:
        biomass_gain = round(curr_biomass - initial_biomass, 2)

    fcr = clean_num(summary_dict.get("FCR"), default=None)
    if fcr is None:
        if biomass_gain is not None and biomass_gain > 0 and total_feed is not None:
            fcr = round(total_feed / biomass_gain, 2)
        else:
            fcr = 0.0

    mortality_count = 0
    mortality_percent = 0.0
    if initial_pop is not None and curr_pop is not None and initial_pop > curr_pop:
        mortality_count = int(initial_pop - curr_pop)
        if initial_pop > 0:
            mortality_percent = round((mortality_count / initial_pop) * 100.0, 2)

    return {
        "status": "success",
        "module": "recap",
        "sheet_title": SHEET_NAMES["recap"],
        "offline_mode": offline_mode,
        "summary": {
            "start_date": start_date_str,
            "end_date": end_date_str,
            "duration_days": int(duration_days or 0),
            "initial_population": int(initial_pop or 0),
            "initial_weight_gram": round(initial_weight or 0.0, 2),
            "initial_biomass_gram": round(initial_biomass or 0.0, 2),
            "current_population": int(curr_pop or 0),
            "current_weight_gram": round(curr_weight or 0.0, 2),
            "current_biomass_gram": round(curr_biomass or 0.0, 2),
            "total_feed_gram": round(total_feed or 0.0, 2),
            "biomass_gain_gram": round(biomass_gain or 0.0, 1),
            "fcr": fcr,
            "mortality_count": mortality_count,
            "mortality_percent": mortality_percent,
        },
        "sampling_recap": sampling_recap,
        "last_sync": now_wita().strftime("%H:%M:%S WITA"),
    }


# ====================================================================
# 1. GET ALL SHEETS OVERVIEW
# ====================================================================
@router.get("/sheets")
def get_sheets_overview():
    return {
        "status": "success",
        "spreadsheet_id": LOGBOOK_SPREADSHEET_ID,
        "service_account_email": get_service_account_email(),
        "modules": [
            {"id": "checklist", "title": "Checklist Harian", "sheet": "01_CHECKLIST_HARIAN", "desc": "Checklist aktivitas pemeliharaan & monitoring kolam harian"},
            {"id": "feeding", "title": "Pemberian Pakan", "sheet": "02_PAKAN", "desc": "Log pemberian pakan presisi, porsi, suplemen bibis & molase"},
            {"id": "sampling", "title": "Sampling Ikan", "sheet": "03_SAMPLING", "desc": "Pencatatan sampling bobot, panjang, estimasi biomassa & populasi"},
            {"id": "maintenance", "title": "Perawatan Kolam", "sheet": "04_PERAWATAN_KOLAM", "desc": "Logbook pengurasan, pergantian air & pemberian probiotik"},
            {"id": "recap", "title": "Rekapitulasi Budidaya", "sheet": "05_REKAP", "desc": "Rangkuman biomassa gain, total pakan, FCR, mortalitas & riwayat pertumbuhan"},
        ],
    }


# ====================================================================
# 2. GET MODULE DATA
# ====================================================================
@router.get("/{module}")
def get_cultivation_module_data(module: str, force_refresh: bool = Query(False)):
    mod = normalize_module(module)
    sheet_title = SHEET_NAMES[mod]
    now = time.time()

    cache_key = f"{mod}_data"
    if not force_refresh and cache_key in _cultivation_cache:
        cached = _cultivation_cache[cache_key]
        if (now - cached["timestamp"]) < 30:
            return cached["data"]

    client = get_gspread_client()
    if client:
        try:
            sh = client.open_by_key(LOGBOOK_SPREADSHEET_ID)
            w = sh.worksheet(sheet_title)
            all_vals = w.get_all_values()

            if mod == "recap":
                summary_dict: Dict[str, str] = {}
                for r in all_vals[1:17]:
                    if len(r) >= 2 and str(r[0]).strip():
                        summary_dict[str(r[0]).strip()] = str(r[1]).strip()

                sampling_recap = []
                for r in all_vals[19:]:
                    if len(r) >= 3 and str(r[0]).strip() and str(r[1]).strip() not in ("", "0"):
                        avg_w = clean_num(r[1], default=None)
                        bio = clean_num(r[2], default=None)
                        if avg_w is not None and avg_w > 0:
                            sampling_recap.append({
                                "date": str(r[0]).strip(),
                                "avg_weight": avg_w,
                                "biomass": bio if bio is not None else 0.0,
                            })

                # Ambil juga data 03_SAMPLING agar populasi & metrik akhir tidak memakai angka dummy
                sampling_rows: List[Dict[str, Any]] = []
                try:
                    sw = sh.worksheet(SHEET_NAMES["sampling"])
                    _, parsed_s_rows = _parse_sheet_table_rows("sampling", sw.get_all_values())
                    _save_sheet_cache("sampling", SHEET_NAMES["sampling"], SHEET_HEADERS["sampling"], parsed_s_rows)
                    sampling_rows = _merge_local_records("sampling", parsed_s_rows)
                except Exception:
                    cached_s = _load_sheet_cache("sampling")
                    if cached_s:
                        sampling_rows = _merge_local_records("sampling", cached_s["rows"], include_synced_newer_than=cached_s["updated_at"])

                feeding_rows: List[Dict[str, Any]] = []
                cached_f = _load_sheet_cache("feeding")
                if cached_f:
                    feeding_rows = _merge_local_records("feeding", cached_f["rows"], include_synced_newer_than=cached_f["updated_at"])

                _save_sheet_cache(
                    "recap",
                    sheet_title,
                    recap_data={"summary_dict": summary_dict, "sampling_recap": sampling_recap},
                )
                result = _build_recap_payload(summary_dict, sampling_recap, sampling_rows, feeding_rows, offline_mode=False)
                _cultivation_cache[cache_key] = {"data": result, "timestamp": now}
                return result

            if not all_vals:
                empty_res = {
                    "status": "success",
                    "module": mod,
                    "sheet_title": sheet_title,
                    "headers": SHEET_HEADERS.get(mod, []),
                    "rows": [],
                    "total": 0,
                    "total_rows": 0,
                    "offline_mode": False,
                    "last_sync": now_wita().strftime("%H:%M:%S WITA"),
                }
                return empty_res

            headers, sheet_rows = _parse_sheet_table_rows(mod, all_vals)
            _save_sheet_cache(mod, sheet_title, headers=headers, rows=sheet_rows)

            merged_rows = _merge_local_records(mod, sheet_rows)
            result = {
                "status": "success",
                "module": mod,
                "sheet_title": sheet_title,
                "headers": headers,
                "rows": merged_rows,
                "total_rows": len(merged_rows),
                "offline_mode": False,
                "last_sync": now_wita().strftime("%H:%M:%S WITA"),
            }
            _cultivation_cache[cache_key] = {"data": result, "timestamp": now}
            return result

        except Exception as e:
            print(f"Warning reading Google Sheets module {mod}: {e}")

    # Fallback ke SQLite bila Google Sheets tidak tersedia / gagal diakses
    if mod == "recap":
        cached_recap = _load_sheet_cache("recap")
        cached_s = _load_sheet_cache("sampling")
        cached_f = _load_sheet_cache("feeding")

        sampling_rows = _merge_local_records(
            "sampling",
            cached_s["rows"] if cached_s else [],
            include_synced_newer_than=cached_s["updated_at"] if cached_s else None,
        )
        feeding_rows = _merge_local_records(
            "feeding",
            cached_f["rows"] if cached_f else [],
            include_synced_newer_than=cached_f["updated_at"] if cached_f else None,
        )

        recap_raw = (cached_recap or {}).get("recap") or {}
        if recap_raw or sampling_rows or feeding_rows:
            result = _build_recap_payload(
                recap_raw.get("summary_dict", {}),
                recap_raw.get("sampling_recap", []),
                sampling_rows,
                feeding_rows,
                offline_mode=True,
            )
            _cultivation_cache[cache_key] = {"data": result, "timestamp": now}
            return result
        raise HTTPException(
            status_code=503,
            detail="Google Sheets sedang tidak tersedia dan belum ada cache lokal rekapitulasi di SQLite.",
        )

    cached_sheet = _load_sheet_cache(mod)
    base_rows = cached_sheet["rows"] if cached_sheet else []
    headers = cached_sheet["headers"] if cached_sheet else SHEET_HEADERS.get(mod, [])
    merged_rows = _merge_local_records(
        mod,
        base_rows,
        include_synced_newer_than=cached_sheet["updated_at"] if cached_sheet else None,
    )

    if not cached_sheet and not merged_rows:
        raise HTTPException(
            status_code=503,
            detail="Google Sheets sedang tidak tersedia dan belum ada data lokal tersimpan di SQLite.",
        )

    result = {
        "status": "success",
        "module": mod,
        "sheet_title": sheet_title,
        "headers": headers,
        "rows": merged_rows,
        "total_rows": len(merged_rows),
        "offline_mode": True,
        "source": "sqlite_cache",
        "last_sync": now_wita().strftime("%H:%M:%S WITA"),
    }
    _cultivation_cache[cache_key] = {"data": result, "timestamp": now}
    return result


# ====================================================================
# 3. POST / CREATE RECORD
# ====================================================================
class CultivationRecordPayload(BaseModel):
    data: Dict[str, Any]
    row_idx: Optional[int] = None


@router.post("/{module}")
def create_cultivation_record(module: str, payload: CultivationRecordPayload):
    mod = normalize_module(module)
    if mod == "recap":
        raise HTTPException(status_code=400, detail="Modul rekap bersifat ringkasan otomatis dan tidak dapat ditambah manual.")

    sheet_title = SHEET_NAMES[mod]
    rec = dict(payload.data or {})
    client = get_gspread_client()

    claimed_rows, pending_max_no, pending_max_row = _get_claimed_pending_rows_and_max_no(mod)

    w = None
    all_vals: List[List[Any]] = []
    sheets_read_ok = False
    if client:
        try:
            sh = client.open_by_key(LOGBOOK_SPREADSHEET_ID)
            w = sh.worksheet(sheet_title)
            all_vals = w.get_all_values()
            sheets_read_ok = True
        except Exception as sheet_read_err:
            print(f"Warning saat membaca sheet {sheet_title}: {sheet_read_err}")
            w = None

    # Jika Google Sheets tidak bisa dibaca, gunakan snapshot SQLite cache untuk menghitung row_idx & No yang aman
    cached_sheet = _load_sheet_cache(mod) if not sheets_read_ok else None
    max_no = pending_max_no

    if sheets_read_ok:
        for r in all_vals[1:]:
            if _is_footer_row(r):
                break
            if r and str(r[0]).strip().isdigit():
                max_no = max(max_no, int(str(r[0]).strip()))
        target_row, needs_insert = _find_next_available_row(all_vals, claimed_rows)
    else:
        max_cached_row = 1
        if cached_sheet and cached_sheet.get("rows"):
            for r in cached_sheet["rows"]:
                r_idx = int(r.get("row_idx") or 1)
                max_cached_row = max(max_cached_row, r_idx)
                no_s = str(r.get("No", "")).strip()
                if no_s.isdigit():
                    max_no = max(max_no, int(no_s))
        target_row = max(max_cached_row, pending_max_row, 1) + 1
        while target_row in claimed_rows or target_row < 2:
            target_row += 1
        needs_insert = False

    next_no = str(rec.get("No") or (max_no + 1)).strip()
    values_to_save, merged_item = validate_and_build_record(mod, rec, target_row, next_no)

    sheets_synced = False
    warning_msg = None
    if w is not None and sheets_read_ok:
        try:
            _write_row_to_worksheet(w, target_row, values_to_save, needs_insert=needs_insert)
            sheets_synced = True
        except Exception as sheet_err:
            print(f"Warning saat menulis ke Google Sheets: {sheet_err}")
            sheets_synced = False
            warning_msg = (
                "Data disimpan di database lokal dan masuk antrean sinkronisasi. "
                f"Pastikan {get_service_account_email()} memiliki hak Editor pada Google Sheets."
            )
    else:
        warning_msg = "Koneksi Google Sheets tidak tersedia. Data disimpan di database lokal dan akan disinkronkan saat koneksi kembali."

    conn = get_db()
    try:
        cursor = conn.cursor()
        ts_str = now_wita().strftime("%Y-%m-%d %H:%M:%S")
        cursor.execute("""
            INSERT INTO cultivation_records (module, row_idx, record_data, synced_to_sheets, operation, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'create', ?, ?)
        """, (mod, target_row, json.dumps(merged_item), 1 if sheets_synced else 0, ts_str, ts_str))
        record_id = cursor.lastrowid

        if mod == "sampling":
            _sync_biomass_from_sampling(cursor, merged_item)

        conn.commit()
    except Exception as db_err:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Gagal menyimpan data ke SQLite: {str(db_err)}")
    finally:
        conn.close()

    invalidate_cultivation_cache(mod)

    return {
        "status": "success",
        "message": f"Data {sheet_title} berhasil disimpan!" if sheets_synced else f"Data {sheet_title} disimpan ke antrean lokal (menunggu sinkronisasi Google Sheets).",
        "id": record_id,
        "row_idx": target_row,
        "synced_to_sheets": sheets_synced,
        "warning": warning_msg,
        "data": merged_item,
    }


# ====================================================================
# 4. PUT / UPDATE RECORD
# ====================================================================
@router.put("/{module}/{row_idx}")
def update_cultivation_record(module: str, row_idx: int, payload: CultivationRecordPayload):
    mod = normalize_module(module)
    if mod == "recap":
        raise HTTPException(status_code=400, detail="Modul rekap bersifat ringkasan otomatis dan tidak dapat diubah manual.")
    if row_idx < 2:
        raise HTTPException(status_code=400, detail="Nomor baris (row_idx) tidak valid. Baris 1 adalah header.")

    sheet_title = SHEET_NAMES[mod]
    rec = dict(payload.data or {})
    client = get_gspread_client()

    w = None
    existing_sheet_row: Optional[List[Any]] = None
    sheets_read_ok = False
    if client:
        try:
            sh = client.open_by_key(LOGBOOK_SPREADSHEET_ID)
            w = sh.worksheet(sheet_title)
            all_vals = w.get_all_values()
            sheets_read_ok = True
            if row_idx - 1 < len(all_vals):
                existing_sheet_row = all_vals[row_idx - 1]
                if _is_footer_row(existing_sheet_row):
                    raise HTTPException(status_code=400, detail="Tidak dapat mengubah baris Petunjuk/Catatan pada Google Sheets.")
        except HTTPException:
            raise
        except Exception as err:
            print(f"Warning membaca baris {row_idx} di {sheet_title}: {err}")
            w = None

    # Ambil No yang sudah ada bila tidak dikirim ulang oleh payload
    conn = get_db()
    existing_local = None
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, record_data, operation FROM cultivation_records WHERE module = ? AND row_idx = ? ORDER BY id DESC LIMIT 1",
            (mod, row_idx),
        )
        existing_local = cursor.fetchone()
    finally:
        conn.close()

    existing_no = rec.get("No")
    if not existing_no and existing_local:
        try:
            existing_no = json.loads(existing_local["record_data"]).get("No")
        except Exception:
            pass
    if not existing_no and existing_sheet_row and len(existing_sheet_row) > 0:
        existing_no = str(existing_sheet_row[0]).strip()
    if not existing_no:
        cached_sheet = _load_sheet_cache(mod)
        if cached_sheet:
            for cr in cached_sheet.get("rows", []):
                if cr.get("row_idx") == row_idx and cr.get("No"):
                    existing_no = cr.get("No")
                    break
    if not existing_no:
        existing_no = str(row_idx - 1)

    values_to_save, merged_item = validate_and_build_record(mod, rec, row_idx, existing_no)

    sheets_synced = False
    warning_msg = None
    if w is not None and sheets_read_ok:
        try:
            _write_row_to_worksheet(w, row_idx, values_to_save, needs_insert=False)
            sheets_synced = True
        except Exception as sheet_err:
            print(f"Warning saat memperbarui Google Sheets baris {row_idx}: {sheet_err}")
            sheets_synced = False
            warning_msg = (
                "Perubahan disimpan di database lokal dan masuk antrean sinkronisasi. "
                f"Pastikan {get_service_account_email()} memiliki hak Editor pada Google Sheets."
            )
    else:
        warning_msg = "Koneksi Google Sheets tidak tersedia. Perubahan disimpan di database lokal dan akan disinkronkan saat koneksi kembali."

    conn = get_db()
    try:
        cursor = conn.cursor()
        ts_str = now_wita().strftime("%Y-%m-%d %H:%M:%S")
        # Pertahankan operation='create' bila record awal belum pernah tersinkron ke Sheets
        new_op = "create" if (existing_local and existing_local["operation"] == "create" and not sheets_synced) else "update"

        if existing_local:
            cursor.execute("""
                UPDATE cultivation_records
                SET record_data = ?, synced_to_sheets = ?, operation = ?, updated_at = ?
                WHERE id = ?
            """, (json.dumps(merged_item), 1 if sheets_synced else 0, new_op, ts_str, existing_local["id"]))
            # Hapus duplikasi lama untuk pasangan (module, row_idx) yang sama agar tetap 1 record tunggal
            cursor.execute(
                "DELETE FROM cultivation_records WHERE module = ? AND row_idx = ? AND id != ?",
                (mod, row_idx, existing_local["id"]),
            )
            record_id = existing_local["id"]
        else:
            cursor.execute("""
                INSERT INTO cultivation_records (module, row_idx, record_data, synced_to_sheets, operation, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (mod, row_idx, json.dumps(merged_item), 1 if sheets_synced else 0, new_op, ts_str, ts_str))
            record_id = cursor.lastrowid

        if mod == "sampling":
            _sync_biomass_from_sampling(cursor, merged_item)

        conn.commit()
    except Exception as db_err:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Gagal memperbarui data di SQLite: {str(db_err)}")
    finally:
        conn.close()

    invalidate_cultivation_cache(mod)

    return {
        "status": "success",
        "message": f"Data {sheet_title} baris #{row_idx} berhasil diperbarui!" if sheets_synced else f"Perubahan {sheet_title} baris #{row_idx} disimpan di database lokal.",
        "id": record_id,
        "row_idx": row_idx,
        "synced_to_sheets": sheets_synced,
        "warning": warning_msg,
        "data": merged_item,
    }


# ====================================================================
# 4B. DELETE RECORD
# ====================================================================
@router.delete("/{module}/{row_idx}")
def delete_cultivation_record(module: str, row_idx: int):
    mod = normalize_module(module)
    if mod == "recap":
        raise HTTPException(status_code=400, detail="Modul rekap bersifat ringkasan otomatis dan tidak dapat dihapus manual.")
    if row_idx < 2:
        raise HTTPException(status_code=400, detail="Nomor baris (row_idx) tidak valid. Baris 1 adalah header.")

    sheet_title = SHEET_NAMES[mod]

    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT id, operation, synced_to_sheets, record_data FROM cultivation_records WHERE module = ? AND row_idx = ? ORDER BY id DESC LIMIT 1",
            (mod, row_idx),
        )
        existing_local = cursor.fetchone()
    finally:
        conn.close()

    # Jika record baru dibuat secara offline dan belum pernah disinkronkan ke Google Sheets, cukup hapus dari SQLite
    if existing_local and existing_local["operation"] == "create" and not existing_local["synced_to_sheets"]:
        conn = get_db()
        try:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM cultivation_records WHERE module = ? AND row_idx = ?", (mod, row_idx))
            _shift_local_rows_after_delete(cursor, mod, row_idx)
            conn.commit()
        except Exception as db_err:
            conn.rollback()
            raise HTTPException(status_code=500, detail=f"Gagal menghapus data lokal: {str(db_err)}")
        finally:
            conn.close()

        invalidate_cultivation_cache(mod)
        return {
            "status": "success",
            "message": f"Data lokal {sheet_title} baris #{row_idx} berhasil dihapus!",
            "row_idx": row_idx,
            "synced_to_sheets": True,
        }

    client = get_gspread_client()
    sheets_deleted = False
    warning_msg = None
    updated_sampling_rows = None

    if client:
        try:
            sh = client.open_by_key(LOGBOOK_SPREADSHEET_ID)
            w = sh.worksheet(sheet_title)
            all_vals = w.get_all_values()
            if row_idx - 1 >= len(all_vals):
                raise HTTPException(status_code=404, detail=f"Baris #{row_idx} tidak ditemukan pada sheet {sheet_title}.")
            target_cells = all_vals[row_idx - 1]
            if _is_footer_row(target_cells):
                raise HTTPException(status_code=400, detail="Tidak dapat menghapus baris Petunjuk/Catatan pada Google Sheets.")

            w.delete_rows(row_idx)
            sheets_deleted = True

            if mod == "sampling":
                _, updated_sampling_rows = _parse_sheet_table_rows("sampling", w.get_all_values())
        except HTTPException:
            raise
        except Exception as sheet_err:
            print(f"Warning saat menghapus baris {row_idx} di Google Sheets {sheet_title}: {sheet_err}")
            sheets_deleted = False
            warning_msg = (
                "Penghapusan disimpan ke antrean lokal. "
                f"Pastikan {get_service_account_email()} memiliki hak Editor pada Google Sheets."
            )
    else:
        warning_msg = "Koneksi Google Sheets tidak tersedia. Penghapusan dicatat di antrean lokal dan akan disinkronkan saat koneksi kembali."

    conn = get_db()
    try:
        cursor = conn.cursor()
        ts_str = now_wita().strftime("%Y-%m-%d %H:%M:%S")
        if sheets_deleted:
            cursor.execute("DELETE FROM cultivation_records WHERE module = ? AND row_idx = ?", (mod, row_idx))
            _shift_local_rows_after_delete(cursor, mod, row_idx)
            cursor.execute("DELETE FROM cultivation_sheet_cache WHERE module = ?", (mod,))
            if mod == "sampling" and updated_sampling_rows:
                filled_s = [
                    r for r in updated_sampling_rows
                    if clean_num(r.get("Bobot Total Sampel (g)"), default=None) not in (None, 0.0)
                    and clean_num(r.get("Estimasi Biomassa (g)"), default=None) not in (None, 0.0)
                ]
                if filled_s:
                    _sync_biomass_from_sampling(cursor, filled_s[-1])
        else:
            delete_payload = json.dumps({"row_idx": row_idx, "_deleted": True})
            if existing_local:
                cursor.execute("""
                    UPDATE cultivation_records
                    SET record_data = ?, synced_to_sheets = 0, operation = 'delete', updated_at = ?
                    WHERE id = ?
                """, (delete_payload, ts_str, existing_local["id"]))
                cursor.execute(
                    "DELETE FROM cultivation_records WHERE module = ? AND row_idx = ? AND id != ?",
                    (mod, row_idx, existing_local["id"]),
                )
            else:
                cursor.execute("""
                    INSERT INTO cultivation_records (module, row_idx, record_data, synced_to_sheets, operation, created_at, updated_at)
                    VALUES (?, ?, ?, 0, 'delete', ?, ?)
                """, (mod, row_idx, delete_payload, ts_str, ts_str))
        conn.commit()
    except HTTPException:
        raise
    except Exception as db_err:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Gagal memproses penghapusan di SQLite: {str(db_err)}")
    finally:
        conn.close()

    invalidate_cultivation_cache(mod)

    return {
        "status": "success",
        "message": f"Data {sheet_title} baris #{row_idx} berhasil dihapus!" if sheets_deleted else f"Penghapusan {sheet_title} baris #{row_idx} dimasukkan ke antrean sinkronisasi lokal.",
        "row_idx": row_idx,
        "synced_to_sheets": sheets_deleted,
        "warning": warning_msg,
    }


# ====================================================================
# 5. SYNC PENDING LOCAL RECORDS TO GOOGLE SHEETS
# ====================================================================
@router.post("/sync/pending")
def sync_pending_records():
    client = get_gspread_client()
    if not client:
        raise HTTPException(status_code=503, detail="Koneksi Google Sheets belum siap.")

    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT id, module, row_idx, record_data, operation
            FROM cultivation_records
            WHERE synced_to_sheets = 0
            ORDER BY CASE WHEN LOWER(COALESCE(operation, '')) = 'delete' THEN 1 ELSE 0 END ASC,
                     CASE WHEN LOWER(COALESCE(operation, '')) = 'delete' THEN -row_idx ELSE id END ASC
        """)
        pending = cursor.fetchall()
        if not pending:
            return {
                "status": "success",
                "message": "Semua data lokal sudah tersinkron ke Google Sheets.",
                "synced_count": 0,
                "total_pending": 0,
                "errors": [],
            }

        sh = client.open_by_key(LOGBOOK_SPREADSHEET_ID)
        synced_count = 0
        errors: List[str] = []
        worksheet_cache: Dict[str, Any] = {}
        sheet_vals_cache: Dict[str, List[List[Any]]] = {}

        for p in pending:
            rec_id = p["id"]
            raw_mod = p["module"]
            try:
                mod = normalize_module(raw_mod)
            except HTTPException:
                errors.append(f"Record {rec_id}: Modul '{raw_mod}' tidak dikenal.")
                continue

            if mod == "recap":
                continue

            sheet_title = SHEET_NAMES[mod]
            operation = (p["operation"] or "upsert").lower()
            target_row = int(p["row_idx"] or 0)

            try:
                if sheet_title not in worksheet_cache:
                    w = sh.worksheet(sheet_title)
                    worksheet_cache[sheet_title] = w
                    sheet_vals_cache[sheet_title] = w.get_all_values()
                else:
                    w = worksheet_cache[sheet_title]

                all_vals = sheet_vals_cache[sheet_title]

                if operation == "delete":
                    if target_row < 2 or target_row - 1 >= len(all_vals):
                        cursor.execute("DELETE FROM cultivation_records WHERE id = ?", (rec_id,))
                        conn.commit()
                        synced_count += 1
                        continue
                    if _is_footer_row(all_vals[target_row - 1]):
                        raise ValueError(f"Baris #{target_row} berisi Petunjuk/Catatan dan tidak boleh dihapus.")
                    w.delete_rows(target_row)
                    sheet_vals_cache[sheet_title] = w.get_all_values()
                    cursor.execute("DELETE FROM cultivation_records WHERE id = ?", (rec_id,))
                    _shift_local_rows_after_delete(cursor, mod, target_row)
                    conn.commit()
                    synced_count += 1
                    continue

                rec = json.loads(p["record_data"])

                # Tentukan posisi baris yang aman agar tidak menimpa header, footer, atau data existing
                needs_insert = False
                no_val = rec.get("No")

                if operation == "create" or target_row < 2:
                    row_is_safe_blank = (
                        target_row >= 2
                        and (
                            target_row - 1 >= len(all_vals)
                            or (_row_is_empty(all_vals[target_row - 1]) and not _is_footer_row(all_vals[target_row - 1]))
                        )
                    )
                    if not row_is_safe_blank:
                        target_row, needs_insert = _find_next_available_row(all_vals, set())
                        max_no = 0
                        for r in all_vals[1:]:
                            if _is_footer_row(r):
                                break
                            if r and str(r[0]).strip().isdigit():
                                max_no = max(max_no, int(str(r[0]).strip()))
                        no_val = str(max_no + 1)
                else:
                    if target_row - 1 < len(all_vals) and _is_footer_row(all_vals[target_row - 1]):
                        raise ValueError(f"Baris #{target_row} berisi Petunjuk/Catatan dan tidak boleh ditimpa.")
                    if not no_val:
                        no_val = str(target_row - 1)

                values_to_save, merged_item = validate_and_build_record(mod, rec, target_row, no_val)
                _write_row_to_worksheet(w, target_row, values_to_save, needs_insert=needs_insert)

                # Perbarui snapshot in-memory worksheet untuk record pending berikutnya di batch yang sama
                sheet_vals_cache[sheet_title] = w.get_all_values()

                ts_str = now_wita().strftime("%Y-%m-%d %H:%M:%S")
                cursor.execute("""
                    UPDATE cultivation_records
                    SET module = ?, row_idx = ?, record_data = ?, synced_to_sheets = 1, updated_at = ?
                    WHERE id = ?
                """, (mod, target_row, json.dumps(merged_item), ts_str, rec_id))
                conn.commit()
                synced_count += 1

            except Exception as item_err:
                errors.append(f"Record {rec_id} ({sheet_title}): {str(item_err)}")

        invalidate_cultivation_cache()

        if errors and synced_count == 0:
            return {
                "status": "error",
                "message": "Gagal menyinkronkan data lokal ke Google Sheets.",
                "synced_count": 0,
                "total_pending": len(pending),
                "errors": errors,
            }
        if errors:
            return {
                "status": "partial",
                "message": f"{synced_count} dari {len(pending)} catatan tersinkron, sebagian gagal.",
                "synced_count": synced_count,
                "total_pending": len(pending),
                "errors": errors,
            }

        return {
            "status": "success",
            "message": f"{synced_count} catatan berhasil disinkronkan ke Google Sheets.",
            "synced_count": synced_count,
            "total_pending": len(pending),
            "errors": [],
        }
    finally:
        conn.close()
