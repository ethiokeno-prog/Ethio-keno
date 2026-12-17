import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bingo_app.db")
DB_PATH = os.environ.get("BINGO_DB_PATH") or DEFAULT_DB_PATH
_DB_LOCK = threading.RLock()

def get_conn(db_path: Optional[str] = None) -> sqlite3.Connection:
    path = db_path or DB_PATH
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=30000;")
    except sqlite3.Error:
        pass
    return conn

def init_db(db_path: Optional[str] = None) -> None:
    with _DB_LOCK:
        conn = get_conn(db_path)
        try:
            conn.execute("""CREATE TABLE IF NOT EXISTS users (user_id TEXT PRIMARY KEY, name TEXT NOT NULL DEFAULT '', username TEXT NOT NULL DEFAULT '', phone TEXT NOT NULL DEFAULT '', wallet_balance REAL NOT NULL DEFAULT 0.0, registered INTEGER NOT NULL DEFAULT 0, started INTEGER NOT NULL DEFAULT 0, welcome_bonus_claimed INTEGER NOT NULL DEFAULT 0, referral_bonus_given INTEGER NOT NULL DEFAULT 0, invited_by TEXT, invited_users_json TEXT NOT NULL DEFAULT '[]', history_json TEXT NOT NULL DEFAULT '[]', updated_at REAL NOT NULL DEFAULT 0.0)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS deposits (id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL, method TEXT NOT NULL DEFAULT '', tx_id TEXT NOT NULL DEFAULT '', amount REAL NOT NULL DEFAULT 0.0, status TEXT NOT NULL DEFAULT 'pending', raw_text TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL DEFAULT 0.0, updated_at REAL NOT NULL DEFAULT 0.0)""")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_deposits_tx_id ON deposits (UPPER(tx_id));")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_deposits_user_id ON deposits (user_id);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_deposits_status ON deposits (status);")
            conn.execute("""CREATE TABLE IF NOT EXISTS used_transactions (tx_key TEXT PRIMARY KEY, user_id TEXT NOT NULL DEFAULT '', method TEXT NOT NULL DEFAULT '', amount REAL NOT NULL DEFAULT 0.0, note TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL DEFAULT 0.0)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS pending_username_transfers (username_clean TEXT PRIMARY KEY, amount REAL NOT NULL DEFAULT 0.0, updated_at REAL NOT NULL DEFAULT 0.0)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS app_state (state_key TEXT PRIMARY KEY, state_json TEXT NOT NULL DEFAULT '{}', updated_at REAL NOT NULL DEFAULT 0.0)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS user_flows (user_id TEXT PRIMARY KEY, flow_json TEXT NOT NULL DEFAULT '{}', updated_at REAL NOT NULL DEFAULT 0.0)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS fraud_strikes (user_id TEXT PRIMARY KEY, strike_count INTEGER NOT NULL DEFAULT 0, banned INTEGER NOT NULL DEFAULT 0, last_reason TEXT NOT NULL DEFAULT '', updated_at REAL NOT NULL DEFAULT 0.0)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS verified_deposits_log (proof_key TEXT PRIMARY KEY, user_id TEXT NOT NULL DEFAULT '', bank TEXT NOT NULL DEFAULT '', amount REAL NOT NULL DEFAULT 0.0, receipt_date TEXT NOT NULL DEFAULT '', raw_ref TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL DEFAULT 0.0)""")
            conn.commit()
        finally:
            conn.close()

def _normalize_tx_key(tx_id: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", (tx_id or "").strip().upper())

def extract_receipt_url(text: str) -> str:
    if not text:
        return ""
    no_nl = re.sub(r"[\r\n]+", "", text.strip())
    no_nl = re.sub(r"(?i)([A-Za-z0-9_\-./=]+?)(for\s*feedback\s*:)", r"\1 \2", no_nl)
    m_cbe = re.search(r"https?://(?:mbreciept\.cbe\.com\.et|mbreceipt\.cbe\.com\.et|apps\.cbe\.com\.et|mb\.cbe\.com\.et)/[A-Za-z0-9_\-./=?&%]+", no_nl, re.IGNORECASE)
    if m_cbe:
        url = re.sub(r"\s+", "", m_cbe.group(0))
        url = re.split(r"(?i)forfeedback", url)[0]
        return url.rstrip(".,!?)]\"\x27:")
    m_tb = re.search(r"https?://transactioninfo\.ethiotelecom\.et/[A-Za-z0-9_\-./=?&%]+", no_nl, re.IGNORECASE)
    if m_tb:
        url = re.sub(r"\s+", "", m_tb.group(0))
        return url.rstrip(".,!?)]\"\x27:")
    for m_any in re.finditer(r"https?://[^\s\"\x27<>)\]]+", no_nl, re.IGNORECASE):
        cand = m_any.group(0).rstrip(".,!?)]\"\x27:")
        low = cand.lower()
        if "forms.gle" not in low and "docs.google.com" not in low:
            return cand
    return ""

def parse_receipt_proof(text: str) -> Tuple[str, str]:
    raw = text or ""
    url = extract_receipt_url(raw)
    tx_id = ""
    for pat in (r"\b(EFT[A-Z0-9]{4,24})\b", r"\b(FT[A-Z0-9]{6,24})\b", r"\b(DLG[A-Z0-9]{5,24}|CG[A-Z0-9]{6,24}|AP[A-Z0-9]{6,24})\b"):
        m = re.search(pat, raw, re.IGNORECASE)
        if m:
            tx_id = m.group(1).strip().upper()
            break
    if not tx_id:
        kw_m = re.search(r"(?:transaction\s*(?:id|number|no|ref)?\s*[:#\-]?\s*|ref\s*[:#\-]?\s*|ቁጥር\s*[:#\-]?\s*)([A-Z0-9]{6,24})\b", raw, re.IGNORECASE)
        if kw_m:
            tx_id = kw_m.group(1).strip().upper()
    if not tx_id and url:
        parsed = urllib.parse.urlparse(url)
        q_vals = urllib.parse.parse_qs(parsed.query or "")
        for key in ("id", "tx", "txid", "ref", "reference", "receipt", "transactionId"):
            if q_vals.get(key):
                cand_q = re.sub(r"[^A-Za-z0-9]", "", str(q_vals[key][0])).upper()
                if len(cand_q) >= 6:
                    tx_id = cand_q
                    break
        if not tx_id:
            segs = [re.sub(r"[^A-Za-z0-9]", "", p).upper() for p in (parsed.path or "").split("/") if p.strip()]
            for seg in reversed(segs):
                if seg.lower() not in ("receipt", "cbe", "telebirr", "api", "verify", "v2") and len(seg) >= 8:
                    if not seg.startswith("V2") or len(seg) >= 12:
                        tx_id = seg
                        break
    return url, tx_id

def is_tx_already_used(candidates: List[str], db_path: Optional[str] = None) -> bool:
    if not candidates:
        return False
    norm_keys = set()
    raw_upper = set()
    for c in candidates:
        if not c:
            continue
        up = str(c).strip().upper()
        if up:
            raw_upper.add(up)
        nk = _normalize_tx_key(up)
        if nk and len(nk) >= 4:
            norm_keys.add(nk)
    if not raw_upper and not norm_keys:
        return False
    init_db(db_path)
    with _DB_LOCK:
        conn = get_conn(db_path)
        try:
            for nk in norm_keys:
                if conn.execute("SELECT 1 FROM used_transactions WHERE tx_key = ? LIMIT 1", (nk,)).fetchone():
                    return True
            for up in raw_upper:
                if conn.execute("SELECT 1 FROM deposits WHERE UPPER(tx_id) = ? AND LOWER(COALESCE(status, '')) NOT IN ('rejected', 'failed', 'cancelled') LIMIT 1", (up,)).fetchone():
                    return True
            for nk in norm_keys:
                rows = conn.execute("SELECT tx_id FROM deposits WHERE tx_id != '' AND LOWER(COALESCE(status, '')) NOT IN ('rejected', 'failed', 'cancelled')").fetchall()
                for r in rows:
                    if _normalize_tx_key(r["tx_id"]) == nk:
                        return True
            return False
        finally:
            conn.close()

def mark_tx_used(tx_id: str, user_id: str = "", method: str = "", amount: float = 0.0, note: str = "", db_path: Optional[str] = None) -> None:
    nk = _normalize_tx_key(tx_id)
    if not nk:
        return
    init_db(db_path)
    with _DB_LOCK:
        conn = get_conn(db_path)
        try:
            conn.execute("INSERT OR IGNORE INTO used_transactions (tx_key, user_id, method, amount, note, created_at) VALUES (?, ?, ?, ?, ?, ?)", (nk, str(user_id or ""), str(method or ""), float(amount or 0.0), str(note or ""), time.time()))
            conn.commit()
        finally:
            conn.close()

def auto_approve_verified_deposit(user_id: int, method: str, tx_id: str, amount: float, raw_text: str = "", verification_note: str = "", db_path: Optional[str] = None) -> Dict[str, Any]:
    init_db(db_path)
    uid_str = str(user_id)
    clean_tx = (tx_id or "").strip().upper()
    norm_tx = _normalize_tx_key(clean_tx)
    amt_val = round(float(amount or 0.0), 2)
    now_ts = time.time()
    with _DB_LOCK:
        conn = get_conn(db_path)
        try:
            conn.execute("BEGIN IMMEDIATE")
            if norm_tx:
                dup_used = conn.execute("SELECT 1 FROM used_transactions WHERE tx_key = ? LIMIT 1", (norm_tx,)).fetchone()
                dup_dep = conn.execute("SELECT id FROM deposits WHERE UPPER(tx_id) = ? AND LOWER(COALESCE(status, '')) NOT IN ('rejected', 'failed', 'cancelled') LIMIT 1", (clean_tx,)).fetchone()
                if dup_used or dup_dep:
                    conn.rollback()
                    return {"ok": False, "status": "duplicate", "tx_id": clean_tx, "message": f"Transaction {clean_tx} already used."}
            cur = conn.execute("INSERT INTO deposits (user_id, method, tx_id, amount, status, raw_text, note, created_at, updated_at) VALUES (?, ?, ?, ?, 'approved', ?, ?, ?, ?)", (uid_str, str(method or ""), clean_tx, amt_val, str(raw_text or "")[:4000], str(verification_note or "auto-approved"), now_ts, now_ts))
            deposit_id = cur.lastrowid
            if norm_tx:
                conn.execute("INSERT OR IGNORE INTO used_transactions (tx_key, user_id, method, amount, note, created_at) VALUES (?, ?, ?, ?, ?, ?)", (norm_tx, uid_str, str(method or ""), amt_val, f"deposit_id={deposit_id}", now_ts))
            conn.commit()
            return {"ok": True, "status": "approved", "deposit_id": deposit_id, "tx_id": clean_tx, "amount": amt_val}
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            conn.close()

def upsert_user_record(uid: str, u: Dict[str, Any], db_path: Optional[str] = None) -> None:
    init_db(db_path)
    uid_s = str(uid or u.get("user_id") or "").strip()
    if not uid_s:
        return
    with _DB_LOCK:
        conn = get_conn(db_path)
        try:
            conn.execute("""INSERT INTO users (user_id, name, username, phone, wallet_balance, registered, started, welcome_bonus_claimed, referral_bonus_given, invited_by, invited_users_json, history_json, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(user_id) DO UPDATE SET name = CASE WHEN excluded.name != '' THEN excluded.name ELSE users.name END, username = CASE WHEN excluded.username != '' THEN excluded.username ELSE users.username END, phone = CASE WHEN excluded.phone != '' THEN excluded.phone ELSE users.phone END, wallet_balance = excluded.wallet_balance, registered = CASE WHEN excluded.registered != 0 OR users.registered != 0 THEN 1 ELSE 0 END, started = CASE WHEN excluded.started != 0 OR users.started != 0 THEN 1 ELSE 0 END, welcome_bonus_claimed = CASE WHEN excluded.welcome_bonus_claimed != 0 OR users.welcome_bonus_claimed != 0 THEN 1 ELSE 0 END, referral_bonus_given = CASE WHEN excluded.referral_bonus_given != 0 OR users.referral_bonus_given != 0 THEN 1 ELSE 0 END, invited_by = COALESCE(excluded.invited_by, users.invited_by), invited_users_json = excluded.invited_users_json, history_json = excluded.history_json, updated_at = excluded.updated_at""", (uid_s, str(u.get("name") or ""), str(u.get("username") or ""), str(u.get("phone") or ""), round(float(u.get("wallet_balance") or 0.0), 2), 1 if u.get("registered") else 0, 1 if u.get("started") else 0, 1 if u.get("welcome_bonus_claimed") else 0, 1 if u.get("referral_bonus_given") else 0, u.get("invited_by"), json.dumps(u.get("invited_users") or [], ensure_ascii=False), json.dumps(u.get("history") or [], ensure_ascii=False), time.time()))
            conn.commit()
        finally:
            conn.close()

def load_all_users(db_path: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    init_db(db_path)
    out: Dict[str, Dict[str, Any]] = {}
    with _DB_LOCK:
        conn = get_conn(db_path)
        try:
            rows = conn.execute("SELECT * FROM users").fetchall()
            for r in rows:
                uid_s = str(r["user_id"])
                try:
                    inv_users = json.loads(r["invited_users_json"] or "[]")
                    if not isinstance(inv_users, list):
                        inv_users = []
                except Exception:
                    inv_users = []
                try:
                    hist = json.loads(r["history_json"] or "[]")
                    if not isinstance(hist, list):
                        hist = []
                except Exception:
                    hist = []
                out[uid_s] = {"user_id": uid_s, "name": r["name"] or uid_s, "username": r["username"] or "", "phone": r["phone"] or "", "wallet_balance": round(float(r["wallet_balance"] or 0.0), 2), "registered": bool(r["registered"]), "started": bool(r["started"]), "welcome_bonus_claimed": bool(r["welcome_bonus_claimed"]), "referral_bonus_given": bool(r["referral_bonus_given"]), "invited_by": r["invited_by"], "invited_users": inv_users, "history": hist}
            return out
        finally:
            conn.close()

def save_pending_username_transfers(pending_map: Dict[str, float], db_path: Optional[str] = None) -> None:
    init_db(db_path)
    with _DB_LOCK:
        conn = get_conn(db_path)
        try:
            conn.execute("DELETE FROM pending_username_transfers")
            now_ts = time.time()
            for k, v in (pending_map or {}).items():
                ck = str(k or "").lstrip("@").strip().lower()
                amt = round(float(v or 0.0), 2)
                if ck and amt > 0:
                    conn.execute("INSERT INTO pending_username_transfers (username_clean, amount, updated_at) VALUES (?, ?, ?)", (ck, amt, now_ts))
            conn.commit()
        finally:
            conn.close()

def load_pending_username_transfers(db_path: Optional[str] = None) -> Dict[str, float]:
    init_db(db_path)
    out: Dict[str, float] = {}
    with _DB_LOCK:
        conn = get_conn(db_path)
        try:
            rows = conn.execute("SELECT username_clean, amount FROM pending_username_transfers WHERE amount > 0").fetchall()
            for r in rows:
                out[str(r["username_clean"])] = round(float(r["amount"] or 0.0), 2)
            return out
        finally:
            conn.close()

def save_app_state(key: str, data: Dict[str, Any], db_path: Optional[str] = None) -> None:
    init_db(db_path)
    with _DB_LOCK:
        conn = get_conn(db_path)
        try:
            conn.execute("INSERT INTO app_state (state_key, state_json, updated_at) VALUES (?, ?, ?) ON CONFLICT(state_key) DO UPDATE SET state_json = excluded.state_json, updated_at = excluded.updated_at", (str(key), json.dumps(data or {}, ensure_ascii=False), time.time()))
            conn.commit()
        finally:
            conn.close()

def load_app_state(key: str, db_path: Optional[str] = None) -> Optional[Dict[str, Any]]:
    init_db(db_path)
    with _DB_LOCK:
        conn = get_conn(db_path)
        try:
            row = conn.execute("SELECT state_json FROM app_state WHERE state_key = ?", (str(key),)).fetchone()
            if not row or not row["state_json"]:
                return None
            parsed = json.loads(row["state_json"])
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None
        finally:
            conn.close()

def fetch_receipt_content(url: str, timeout: int = 8) -> Tuple[bool, str, str]:
    clean_url = (url or "").strip()
    if not clean_url:
        return False, "No URL provided", ""
    try:
        req = urllib.request.Request(clean_url, headers={"User-Agent": "Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36", "Accept": "text/html,application/xhtml+xml,application/json,*/*;q=0.8"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_bytes = resp.read()
            html_str = raw_bytes.decode("utf-8", errors="replace")
            txt_only = re.sub(r"<script[^>]*>.*?</script>", " ", html_str, flags=re.DOTALL | re.IGNORECASE)
            txt_only = re.sub(r"<style[^>]*>.*?</style>", " ", txt_only, flags=re.DOTALL | re.IGNORECASE)
            txt_only = re.sub(r"<[^>]+>", " ", txt_only)
            txt_only = re.sub(r"\s+", " ", txt_only).strip()
            return True, html_str, txt_only
    except Exception as exc:
        return False, str(exc), ""

init_db()
