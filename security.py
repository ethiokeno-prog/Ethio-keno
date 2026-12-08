import hashlib
import hmac
import io
import json
import re
import sqlite3
import threading
import time
from typing import Dict, List, Optional, Tuple

from config import (
    ADMIN_USERNAME,
    API_RATE_LIMIT_COUNT,
    API_RATE_LIMIT_WINDOW_SEC,
    DB_PATH,
    DEPOSIT_RATE_LIMIT_COUNT,
    DEPOSIT_RATE_LIMIT_WINDOW_SEC,
    MAX_FRAUD_STRIKES,
    WEBHOOK_SECRET_TOKEN,
)

DB_LOCK = threading.RLock()
_API_RATE_BUCKETS: Dict[str, List[float]] = {}
_DEPOSIT_RATE_BUCKETS: Dict[str, List[float]] = {}


def get_db_connection() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    return conn


def init_security_db():
    with DB_LOCK:
        conn = get_db_connection()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS used_receipts (
                    proof_key TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    bank TEXT NOT NULL,
                    amount REAL NOT NULL,
                    receipt_date TEXT,
                    raw_ref TEXT,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS used_images (
                    img_hash TEXT PRIMARY KEY,
                    phash TEXT,
                    proof_key TEXT,
                    user_id TEXT,
                    created_at REAL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS fraud_strikes (
                    user_id TEXT PRIMARY KEY,
                    strike_count INTEGER NOT NULL DEFAULT 0,
                    banned INTEGER NOT NULL DEFAULT 0,
                    last_reason TEXT,
                    updated_at REAL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS deposit_counter (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    last_num INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            conn.execute("INSERT OR IGNORE INTO deposit_counter (id, last_num) VALUES (1, 0)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS user_flows (
                    user_id TEXT PRIMARY KEY,
                    step TEXT,
                    data_json TEXT,
                    updated_at REAL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS security_audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    user_id TEXT,
                    ip_or_source TEXT,
                    details TEXT,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.commit()
        finally:
            conn.close()


init_security_db()


def log_security_event(event_type: str, user_id: str = "", source: str = "", details: str = ""):
    with DB_LOCK:
        conn = get_db_connection()
        try:
            conn.execute(
                """
                INSERT INTO security_audit_log (event_type, user_id, ip_or_source, details, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (event_type[:64], str(user_id)[:64], str(source)[:120], str(details)[:500], time.time()),
            )
            conn.commit()
        finally:
            conn.close()


def check_api_rate_limit(client_key: str) -> bool:
    now = time.time()
    with DB_LOCK:
        bucket = [t for t in _API_RATE_BUCKETS.get(client_key, []) if (now - t) < API_RATE_LIMIT_WINDOW_SEC]
        if len(bucket) >= API_RATE_LIMIT_COUNT:
            _API_RATE_BUCKETS[client_key] = bucket
            return False
        bucket.append(now)
        _API_RATE_BUCKETS[client_key] = bucket
        return True


def check_deposit_rate_limit(user_id: str) -> bool:
    now = time.time()
    uid = str(user_id)
    with DB_LOCK:
        bucket = [t for t in _DEPOSIT_RATE_BUCKETS.get(uid, []) if (now - t) < DEPOSIT_RATE_LIMIT_WINDOW_SEC]
        if len(bucket) >= DEPOSIT_RATE_LIMIT_COUNT:
            _DEPOSIT_RATE_BUCKETS[uid] = bucket
            return False
        bucket.append(now)
        _DEPOSIT_RATE_BUCKETS[uid] = bucket
        return True


def verify_telegram_webhook_secret(header_secret: str) -> bool:
    if not WEBHOOK_SECRET_TOKEN:
        return True
    if not header_secret:
        return False
    return hmac.compare_digest(header_secret.encode("utf-8"), WEBHOOK_SECRET_TOKEN.encode("utf-8"))


def sanitize_user_id(raw_uid: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "", str(raw_uid or "").strip())
    return cleaned[:64] if cleaned else "user_demo"


def is_admin_user(tg_uid: str = "", username: str = "", users_map: Optional[dict] = None) -> bool:
    clean_admin = (ADMIN_USERNAME or "@ethio_keno_play_26").strip().lstrip("@").lower()
    clean_u = (username or "").strip().lstrip("@").lower()
    if clean_u and clean_u == clean_admin:
        return True
    if tg_uid and users_map:
        u_obj = users_map.get(str(tg_uid))
        if u_obj and (u_obj.get("username") or "").strip().lstrip("@").lower() == clean_admin:
            return True
    return False


def next_deposit_number() -> int:
    with DB_LOCK:
        conn = get_db_connection()
        try:
            row = conn.execute("SELECT last_num FROM deposit_counter WHERE id = 1").fetchone()
            nxt = (int(row[0]) if row else 0) + 1
            conn.execute("UPDATE deposit_counter SET last_num = ? WHERE id = 1", (nxt,))
            conn.commit()
            return nxt
        finally:
            conn.close()


def is_receipt_used_db(proof_key: str) -> bool:
    if not proof_key:
        return False
    with DB_LOCK:
        conn = get_db_connection()
        try:
            row = conn.execute(
                "SELECT 1 FROM used_receipts WHERE proof_key = ? LIMIT 1",
                (proof_key.strip().upper(),),
            ).fetchone()
            return row is not None
        finally:
            conn.close()


def find_similar_image_db(sha_hex: str, phash_hex: str, max_hamming: int = 6) -> Optional[str]:
    with DB_LOCK:
        conn = get_db_connection()
        try:
            if sha_hex:
                row = conn.execute(
                    "SELECT proof_key FROM used_images WHERE img_hash = ? LIMIT 1",
                    (sha_hex,),
                ).fetchone()
                if row:
                    return row[0]
            if phash_hex and len(phash_hex) == 16:
                target_int = int(phash_hex, 16)
                rows = conn.execute("SELECT phash, proof_key FROM used_images WHERE phash != ''").fetchall()
                for stored_phash, p_key in rows:
                    if len(stored_phash) == 16:
                        dist = bin(target_int ^ int(stored_phash, 16)).count("1")
                        if dist <= max_hamming:
                            return p_key
            return None
        finally:
            conn.close()


def record_verified_deposit_db(
    proof_key: str,
    user_id: str,
    bank: str,
    amount: float,
    receipt_date: str,
    raw_ref: str,
    sha_hex: str = "",
    phash_hex: str = "",
) -> bool:
    with DB_LOCK:
        conn = get_db_connection()
        try:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO used_receipts
                (proof_key, user_id, bank, amount, receipt_date, raw_ref, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (proof_key.upper(), str(user_id), bank, float(amount), receipt_date, raw_ref[:300], time.time()),
            )
            inserted = cur.rowcount > 0
            if sha_hex or phash_hex:
                key_hash = sha_hex or f"PH{phash_hex}_{int(time.time()*1000)}"
                conn.execute(
                    """
                    INSERT OR IGNORE INTO used_images
                    (img_hash, phash, proof_key, user_id, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (key_hash, phash_hex, proof_key.upper(), str(user_id), time.time()),
                )
            conn.commit()
            return inserted
        finally:
            conn.close()


def get_fraud_status_db(user_id: str) -> Tuple[int, bool]:
    with DB_LOCK:
        conn = get_db_connection()
        try:
            row = conn.execute(
                "SELECT strike_count, banned FROM fraud_strikes WHERE user_id = ?",
                (str(user_id),),
            ).fetchone()
            if not row:
                return 0, False
            return int(row[0] or 0), bool(row[1])
        finally:
            conn.close()


def record_fraud_strike_db(user_id: str, reason: str) -> Tuple[int, bool]:
    uid = str(user_id)
    now = time.time()
    max_strikes = 4  # 3 strikes recorded; 4th strike triggers automatic ban
    with DB_LOCK:
        conn = get_db_connection()
        try:
            row = conn.execute(
                "SELECT strike_count, banned FROM fraud_strikes WHERE user_id = ?",
                (uid,),
            ).fetchone()
            prev_cnt = int(row[0] or 0) if row else 0
            new_cnt = prev_cnt + 1
            is_banned = 1 if new_cnt >= max_strikes else 0
            conn.execute(
                """
                INSERT INTO fraud_strikes (user_id, strike_count, banned, last_reason, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    strike_count = excluded.strike_count,
                    banned = excluded.banned,
                    last_reason = excluded.last_reason,
                    updated_at = excluded.updated_at
                """,
                (uid, new_cnt, is_banned, reason[:300], now),
            )
            conn.commit()
            log_security_event(
                "FRAUD_BAN" if is_banned else "FRAUD_STRIKE",
                user_id=uid,
                details=f"Strike {new_cnt}/{max_strikes}: {reason}",
            )
            return new_cnt, bool(is_banned)
        finally:
            conn.close()


def compute_perceptual_hash(img_bytes: bytes) -> str:
    if not img_bytes:
        return ""
    try:
        from PIL import Image

        im = Image.open(io.BytesIO(img_bytes)).convert("L").resize((9, 8), Image.Resampling.LANCZOS)
        pixels = list(im.getdata())
        bits = []
        for row in range(8):
            row_start = row * 9
            for col in range(8):
                bits.append("1" if pixels[row_start + col] > pixels[row_start + col + 1] else "0")
        return f"{int(''.join(bits), 2):016x}"
    except Exception:
        return ""


def scan_qr_from_image_bytes(img_bytes: bytes) -> str:
    if not img_bytes:
        return ""
    try:
        import cv2
        import numpy as np

        arr = np.frombuffer(img_bytes, dtype=np.uint8)
        img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if img is None:
            return ""
        detector = cv2.QRCodeDetector()
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        h, w = gray.shape[:2]
        candidates = [
            img,
            gray,
            cv2.threshold(gray, 128, 255, cv2.THRESH_BINARY)[1],
            cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C, cv2.THRESH_BINARY, 31, 5),
        ]
        if max(h, w) < 1800:
            candidates.append(cv2.resize(img, (w * 2, h * 2), interpolation=cv2.INTER_CUBIC))
        candidates.append(img[0 : int(h * 0.55), int(w * 0.4) : w])
        candidates.append(img[int(h * 0.45) : h, 0:w])
        for cand in candidates:
            if cand is None or cand.size == 0:
                continue
            try:
                data_val, _, _ = detector.detectAndDecode(cand)
                if data_val and data_val.strip():
                    return data_val.strip()
            except Exception:
                continue
        return ""
    except Exception:
        return ""


def inspect_screenshot_authenticity(img_bytes: bytes) -> Tuple[bool, str, str]:
    if not img_bytes:
        return True, "NEEDS_REVIEW", ""
    if len(img_bytes) < 1200:
        return False, "የስክሪንሾት ፋይል በጣም ትንሽ ወይም የተበላሸ ነው።", ""
    try:
        from PIL import Image

        im = Image.open(io.BytesIO(img_bytes))
        im.load()
        w, h = im.size
        if w < 120 or h < 120:
            return False, "የስክሪንሾት ፎቶ መጠን በጣም ትንሽ ነው።", ""
        info_str = " ".join(f"{k}:{v}" for k, v in (im.info or {}).items()).lower()
        for tool_tag in ("photoshop", "gimp", "picsart", "pixellab", "snapseed", "canva", "lightroom"):
            if tool_tag in info_str:
                return False, f"በፎቶ ኤዲተር ({tool_tag}) የተቀየረ ስክሪንሾት አይቀበልም።", ""
        ocr_txt = ""
        try:
            import pytesseract  # type: ignore
            ocr_txt = (pytesseract.image_to_string(im) or "").strip()
        except Exception:
            ocr_txt = ""
        return True, "OK", ocr_txt
    except Exception:
        return True, "PARTIAL", ""


def load_flow_db(tg_uid: str) -> dict:
    uid = str(tg_uid)
    with DB_LOCK:
        conn = get_db_connection()
        try:
            row = conn.execute(
                "SELECT step, data_json, updated_at FROM user_flows WHERE user_id = ?",
                (uid,),
            ).fetchone()
            if not row:
                return {"step": None, "data": {}}
            step, data_json, updated_at = row
            if updated_at and (time.time() - float(updated_at)) > 3600:
                return {"step": None, "data": {}}
            try:
                data = json.loads(data_json) if data_json else {}
            except Exception:
                data = {}
            return {"step": step, "data": data if isinstance(data, dict) else {}}
        finally:
            conn.close()


def save_flow_db(tg_uid: str, flow: dict):
    uid = str(tg_uid)
    with DB_LOCK:
        conn = get_db_connection()
        try:
            conn.execute(
                """
                INSERT INTO user_flows (user_id, step, data_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    step = excluded.step,
                    data_json = excluded.data_json,
                    updated_at = excluded.updated_at
                """,
                (uid, flow.get("step"), json.dumps(flow.get("data") or {}), time.time()),
            )
            conn.commit()
        finally:
            conn.close()
