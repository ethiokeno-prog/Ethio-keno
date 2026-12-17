import re
import sqlite3
import threading
import time

DB_PATH = "ethio_bingo.db"
_lock = threading.Lock()


def get_conn():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with _lock:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                name TEXT DEFAULT 'Player',
                lang TEXT DEFAULT 'en',
                balance REAL DEFAULT 0.0,
                games_played INTEGER DEFAULT 0,
                referred_by INTEGER DEFAULT 0,
                referral_count INTEGER DEFAULT 0,
                referral_earned REAL DEFAULT 0.0
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS deposits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tx_id TEXT UNIQUE NOT NULL,
                method TEXT NOT NULL,
                user_id INTEGER,
                amount REAL DEFAULT 0.0,
                raw_text TEXT DEFAULT '',
                photo_file_id TEXT DEFAULT '',
                status TEXT DEFAULT 'pending',
                created_at INTEGER NOT NULL
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS withdrawals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                method TEXT NOT NULL,
                account TEXT NOT NULL,
                amount REAL NOT NULL,
                status TEXT DEFAULT 'pending',
                created_at INTEGER NOT NULL
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                amount REAL NOT NULL,
                note TEXT DEFAULT '',
                created_at INTEGER NOT NULL
            )
        """)
        conn.commit()
        conn.close()


def _log_ledger(cur, user_id: int, kind: str, amount: float, note: str = ""):
    cur.execute(
        "INSERT INTO ledger (user_id, kind, amount, note, created_at) VALUES (?, ?, ?, ?, ?)",
        (user_id, kind, round(amount, 2), note, int(time.time())),
    )


def ensure_user(user_id: int, name: str = "Player", lang: str = "en", referrer_id: int = 0, referral_bonus: float = 10.0):
    with _lock:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        row = cur.fetchone()
        is_new = False
        if not row:
            is_new = True
            valid_ref = referrer_id if (referrer_id and referrer_id != user_id) else 0
            cur.execute(
                "INSERT INTO users (user_id, name, lang, balance, games_played, referred_by) VALUES (?, ?, ?, 0.0, 0, ?)",
                (user_id, name or "Player", lang or "en", valid_ref),
            )
            if valid_ref:
                cur.execute("SELECT * FROM users WHERE user_id = ?", (valid_ref,))
                ref_row = cur.fetchone()
                if ref_row:
                    cur.execute(
                        "UPDATE users SET balance = round(balance + ?, 2), referral_count = referral_count + 1, referral_earned = round(referral_earned + ?, 2) WHERE user_id = ?",
                        (referral_bonus, referral_bonus, valid_ref),
                    )
                    _log_ledger(cur, valid_ref, "Referral Bonus", referral_bonus, f"Invited user {user_id}")
            conn.commit()
            cur.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
            row = cur.fetchone()
        else:
            if name and name != "Player" and row["name"] != name:
                cur.execute("UPDATE users SET name = ? WHERE user_id = ?", (name, user_id))
                conn.commit()
                cur.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
                row = cur.fetchone()
        conn.close()
        data = dict(row)
        data["is_new"] = is_new
        return data


def get_user(user_id: int):
    return ensure_user(user_id)


def get_balance(user_id: int) -> float:
    return float(ensure_user(user_id)["balance"])


def update_balance(user_id: int, delta: float, kind: str = "", note: str = "") -> float:
    with _lock:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,))
        row = cur.fetchone()
        current = float(row["balance"]) if row else 0.0
        new_bal = max(0.0, round(current + delta, 2))
        if row:
            cur.execute("UPDATE users SET balance = ? WHERE user_id = ?", (new_bal, user_id))
        else:
            cur.execute(
                "INSERT INTO users (user_id, name, lang, balance, games_played) VALUES (?, 'Player', 'en', ?, 0)",
                (user_id, new_bal),
            )
        if kind:
            _log_ledger(cur, user_id, kind, delta, note)
        conn.commit()
        conn.close()
        return new_bal


def transfer_balance(sender_id: int, recipient_id: int, amount: float):
    amount = round(amount, 2)
    with _lock:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT balance, name FROM users WHERE user_id = ?", (sender_id,))
        sender = cur.fetchone()
        cur.execute("SELECT balance, name FROM users WHERE user_id = ?", (recipient_id,))
        recipient = cur.fetchone()
        if not sender or not recipient:
            conn.close()
            return {"ok": False, "error": "Recipient user ID not found. They must start the bot first."}
        s_bal = float(sender["balance"])
        if s_bal < amount:
            conn.close()
            return {"ok": False, "error": "Insufficient balance."}
        new_s_bal = round(s_bal - amount, 2)
        new_r_bal = round(float(recipient["balance"]) + amount, 2)
        cur.execute("UPDATE users SET balance = ? WHERE user_id = ?", (new_s_bal, sender_id))
        cur.execute("UPDATE users SET balance = ? WHERE user_id = ?", (new_r_bal, recipient_id))
        _log_ledger(cur, sender_id, "Transfer Out", -amount, f"To {recipient['name']} ({recipient_id})")
        _log_ledger(cur, recipient_id, "Transfer In", amount, f"From {sender['name']} ({sender_id})")
        conn.commit()
        conn.close()
        return {
            "ok": True,
            "sender_balance": new_s_bal,
            "recipient_balance": new_r_bal,
            "recipient_name": recipient["name"],
            "sender_name": sender["name"],
        }


def get_history(user_id: int, limit: int = 12):
    with _lock:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute(
            "SELECT kind, amount, note, created_at FROM ledger WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (user_id, limit),
        )
        rows = [dict(r) for r in cur.fetchall()]
        conn.close()
        return rows


def increment_games_played(user_id: int):
    ensure_user(user_id)
    with _lock:
        conn = get_conn()
        conn.execute("UPDATE users SET games_played = games_played + 1 WHERE user_id = ?", (user_id,))
        conn.commit()
        conn.close()


def set_language(user_id: int, lang: str):
    ensure_user(user_id)
    with _lock:
        conn = get_conn()
        conn.execute("UPDATE users SET lang = ? WHERE user_id = ?", (lang, user_id))
        conn.commit()
        conn.close()


def extract_receipt_url(raw_text: str) -> str:
    match = re.search(r"https?://[^\s<>\"']+", (raw_text or "").strip(), re.IGNORECASE)
    return match.group(0).rstrip(".,);]") if match else ""


def _canonical_tx(tx_id: str) -> str:
    clean = re.sub(r"[^A-Z0-9]", "", (tx_id or "").strip().upper())
    if clean.startswith("FT") and len(clean) >= 18:
        return clean[:12]
    return clean


def parse_receipt_proof(raw_text: str):
    """
    FIXED:
    - Supports both FT and EFT transaction IDs for CBE.
    - Extracts real transaction IDs from SMS/text BEFORE falling back to URL hash.
    - Includes Amharic keywords (ብር, ቴሌብር, ንግድ ባንክ, ቁጥር).
    """
    cleaned = (raw_text or "").strip()
    url = extract_receipt_url(cleaned)
    ft_match = re.search(r"\b((?:E?FT)[A-Z0-9]{6,22})\b", cleaned, re.IGNORECASE)
    tb_match = re.search(
        r"(?:transaction\s*(?:id|number|no|ref)?\s*[:#-]?\s*|ref\s*[:#-]?\s*|ቁጥር\s*[:#-]?\s*)([A-Z0-9]{8,20})\b",
        cleaned,
        re.IGNORECASE,
    )

    tx_id = ""
    if ft_match:
        tx_id = ft_match.group(1).upper()
    elif tb_match:
        cand = tb_match.group(1).upper()
        if any(ch.isdigit() for ch in cand) and any(ch.isalpha() for ch in cand):
            tx_id = cand
    elif url:
        id_in_url = re.search(r"(?:receipt/|transaction-detail/|id=)([A-Za-z0-9_-]{6,40})", url, re.IGNORECASE)
        if id_in_url:
            tx_id = id_in_url.group(1).upper()
        else:
            tail = re.sub(r"[^A-Za-z0-9]", "", url)[-18:].upper()
            if len(tail) >= 6:
                tx_id = f"URL_{tail}"

    has_sms_keywords = any(
        kw in cleaned.lower()
        for kw in (
            "etb", "birr", "ብር", "transferred", "credited", "debited",
            "transaction", "telebirr", "ቴሌብር", "cbe", "ንግድ ባንክ",
            "http://", "https://"
        )
    )
    is_valid_proof = bool(url or (tx_id and has_sms_keywords) or ft_match)
    return is_valid_proof, tx_id


def is_tx_already_used(tx_ids: list[str]) -> bool:
    expanded = set()
    for t in tx_ids:
        if t and t.strip():
            up = t.strip().upper()
            expanded.add(up)
            canon = _canonical_tx(up)
            if canon:
                expanded.add(canon)
    clean_ids = list(expanded)
    if not clean_ids:
        return False
    with _lock:
        conn = get_conn()
        cur = conn.cursor()
        placeholders = ",".join("?" for _ in clean_ids)
        cur.execute(
            f"SELECT id, status FROM deposits WHERE UPPER(tx_id) IN ({placeholders}) AND status IN ('approved', 'pending')",
            clean_ids,
        )
        row = cur.fetchone()
        conn.close()
        return row is not None


def auto_approve_verified_deposit(
    user_id: int,
    method: str,
    tx_id: str,
    amount: float,
    raw_text: str,
    verification_note: str = "",
):
    tx_id = _canonical_tx(tx_id) or tx_id.strip().upper()
    amount = round(float(amount), 2)
    now = int(time.time())
    with _lock:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT id, status FROM deposits WHERE UPPER(tx_id) = ?", (tx_id,))
        existing = cur.fetchone()
        if existing and existing["status"] in ("approved", "pending"):
            conn.close()
            return {"status": "duplicate"}

        note_text = f"{raw_text}\n[{verification_note}]"
        if existing:
            cur.execute(
                "UPDATE deposits SET user_id = ?, method = ?, amount = ?, raw_text = ?, status = 'approved' WHERE id = ?",
                (user_id, method, amount, note_text, existing["id"]),
            )
            dep_id = existing["id"]
        else:
            cur.execute(
                "INSERT INTO deposits (tx_id, method, user_id, amount, raw_text, status, created_at) VALUES (?, ?, ?, ?, ?, 'approved', ?)",
                (tx_id, method, user_id, amount, note_text, now),
            )
            dep_id = cur.lastrowid

        cur.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,))
        u = cur.fetchone()
        new_bal = round((float(u["balance"]) if u else 0.0) + amount, 2)
        if u:
            cur.execute("UPDATE users SET balance = ? WHERE user_id = ?", (new_bal, user_id))
        else:
            cur.execute(
                "INSERT INTO users (user_id, name, lang, balance, games_played) VALUES (?, 'Player', 'en', ?, 0)",
                (user_id, new_bal),
            )
        _log_ledger(cur, user_id, f"{method} Auto-Deposit", amount, f"Ref {tx_id}")
        conn.commit()
        conn.close()
        return {"status": "auto_approved", "deposit_id": dep_id, "amount": amount, "balance": new_bal, "tx_id": tx_id}


def submit_user_deposit(user_id: int, method: str, tx_id: str, amount: float, raw_text: str, photo_file_id: str = ""):
    tx_id = _canonical_tx(tx_id) or tx_id.strip().upper()
    now = int(time.time())
    with _lock:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT * FROM deposits WHERE UPPER(tx_id) = ?", (tx_id,))
        existing = cur.fetchone()

        if existing:
            if existing["status"] == "sms_received" and not existing["user_id"]:
                credited_amt = float(existing["amount"]) if float(existing["amount"]) > 0 else amount
                cur.execute(
                    "UPDATE deposits SET user_id = ?, amount = ?, status = 'approved' WHERE id = ?",
                    (user_id, credited_amt, existing["id"]),
                )
                cur.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,))
                u = cur.fetchone()
                new_bal = round((float(u["balance"]) if u else 0.0) + credited_amt, 2)
                cur.execute("UPDATE users SET balance = ? WHERE user_id = ?", (new_bal, user_id))
                _log_ledger(cur, user_id, f"{method} Deposit", credited_amt, f"Ref {tx_id}")
                conn.commit()
                conn.close()
                return {"status": "auto_approved", "amount": credited_amt, "balance": new_bal, "deposit_id": existing["id"]}

            conn.close()
            return {"status": "duplicate"}

        cur.execute(
            "INSERT INTO deposits (tx_id, method, user_id, amount, raw_text, photo_file_id, status, created_at) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)",
            (tx_id, method, user_id, round(amount, 2), raw_text, photo_file_id, now),
        )
        dep_id = cur.lastrowid
        conn.commit()
        conn.close()
        return {"status": "pending", "deposit_id": dep_id}


def record_incoming_sms(method: str, tx_id: str, amount: float, raw_text: str):
    tx_id = _canonical_tx(tx_id) or tx_id.strip().upper()
    now = int(time.time())
    with _lock:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT * FROM deposits WHERE UPPER(tx_id) = ?", (tx_id,))
        existing = cur.fetchone()
        if existing:
            if existing["status"] == "pending" and existing["user_id"]:
                uid = int(existing["user_id"])
                final_amt = amount if amount > 0 else float(existing["amount"])
                cur.execute(
                    "UPDATE deposits SET amount = ?, status = 'approved' WHERE id = ?",
                    (final_amt, existing["id"]),
                )
                cur.execute("SELECT balance FROM users WHERE user_id = ?", (uid,))
                u = cur.fetchone()
                new_bal = round((float(u["balance"]) if u else 0.0) + final_amt, 2)
                cur.execute("UPDATE users SET balance = ? WHERE user_id = ?", (new_bal, uid))
                _log_ledger(cur, uid, f"{method} Deposit", final_amt, f"Ref {tx_id}")
                conn.commit()
                conn.close()
                return {"status": "matched_user", "user_id": uid, "amount": final_amt, "balance": new_bal}
            conn.close()
            return {"status": "already_exists"}

        cur.execute(
            "INSERT INTO deposits (tx_id, method, user_id, amount, raw_text, status, created_at) VALUES (?, ?, NULL, ?, ?, 'sms_received', ?)",
            (tx_id, method, amount, raw_text, now),
        )
        conn.commit()
        conn.close()
        return {"status": "stored_sms"}


def admin_approve_deposit(deposit_id: int, override_amount: float = 0.0):
    with _lock:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT * FROM deposits WHERE id = ?", (deposit_id,))
        dep = cur.fetchone()
        if not dep or dep["status"] != "pending" or not dep["user_id"]:
            conn.close()
            return None
        uid = int(dep["user_id"])
        amt = override_amount if override_amount > 0 else float(dep["amount"])
        if amt <= 0:
            conn.close()
            return {"error": "Amount is 0. Use /approve <deposit_id> <amount>"}
        cur.execute("UPDATE deposits SET amount = ?, status = 'approved' WHERE id = ?", (amt, deposit_id))
        cur.execute("SELECT balance FROM users WHERE user_id = ?", (uid,))
        u = cur.fetchone()
        new_bal = round((float(u["balance"]) if u else 0.0) + amt, 2)
        cur.execute("UPDATE users SET balance = ? WHERE user_id = ?", (new_bal, uid))
        _log_ledger(cur, uid, f"{dep['method']} Deposit", amt, f"Approved #{deposit_id}")
        conn.commit()
        conn.close()
        return {"user_id": uid, "amount": amt, "balance": new_bal, "tx_id": dep["tx_id"]}


def admin_reject_deposit(deposit_id: int):
    with _lock:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT * FROM deposits WHERE id = ?", (deposit_id,))
        dep = cur.fetchone()
        if not dep or dep["status"] != "pending":
            conn.close()
            return None
        cur.execute("UPDATE deposits SET status = 'rejected' WHERE id = ?", (deposit_id,))
        conn.commit()
        conn.close()
        return {"user_id": dep["user_id"], "tx_id": dep["tx_id"]}


def create_withdrawal(user_id: int, method: str, account: str, amount: float):
    now = int(time.time())
    with _lock:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT balance FROM users WHERE user_id = ?", (user_id,))
        u = cur.fetchone()
        bal = float(u["balance"]) if u else 0.0
        if bal < amount:
            conn.close()
            return None
        new_bal = round(bal - amount, 2)
        cur.execute("UPDATE users SET balance = ? WHERE user_id = ?", (new_bal, user_id))
        cur.execute(
            "INSERT INTO withdrawals (user_id, method, account, amount, status, created_at) VALUES (?, ?, ?, ?, 'pending', ?)",
            (user_id, method, account, amount, now),
        )
        wd_id = cur.lastrowid
        _log_ledger(cur, user_id, f"{method} Withdraw", -amount, f"To {account}")
        conn.commit()
        conn.close()
        return {"withdrawal_id": wd_id, "balance": new_bal}


def admin_resolve_withdrawal(wd_id: int, paid: bool):
    with _lock:
        conn = get_conn()
        cur = conn.cursor()
        cur.execute("SELECT * FROM withdrawals WHERE id = ?", (wd_id,))
        wd = cur.fetchone()
        if not wd or wd["status"] != "pending":
            conn.close()
            return None
        uid = int(wd["user_id"])
        amt = float(wd["amount"])
        if paid:
            cur.execute("UPDATE withdrawals SET status = 'paid' WHERE id = ?", (wd_id,))
            cur.execute("SELECT balance FROM users WHERE user_id = ?", (uid,))
            u = cur.fetchone()
            new_bal = float(u["balance"]) if u else 0.0
        else:
            cur.execute("UPDATE withdrawals SET status = 'rejected' WHERE id = ?", (wd_id,))
            cur.execute("SELECT balance FROM users WHERE user_id = ?", (uid,))
            u = cur.fetchone()
            new_bal = round((float(u["balance"]) if u else 0.0) + amt, 2)
            cur.execute("UPDATE users SET balance = ? WHERE user_id = ?", (new_bal, uid))
            _log_ledger(cur, uid, "Withdraw Refund", amt, f"Withdrawal #{wd_id} refunded")
        conn.commit()
        conn.close()
        return {"user_id": uid, "amount": amt, "balance": new_bal, "paid": paid}
