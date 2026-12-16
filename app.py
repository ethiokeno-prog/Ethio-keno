import os
import re
import json
import time
import sqlite3
import logging
import asyncio
import datetime
from typing import Optional, Dict, Any, List, Tuple
from urllib.parse import urlparse, urljoin

import httpx
from bs4 import BeautifulSoup
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

# ==============================================================================
# CONFIGURATION & ENVIRONMENT VARIABLES
# ==============================================================================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("ethio_bingo_complete")

BOT_TOKEN = os.getenv("BOT_TOKEN", "YOUR_TELEGRAM_BOT_TOKEN")
TELEGRAM_API_BASE = f"https://api.telegram.org/bot{BOT_TOKEN}"

DB_PATH = os.getenv("DB_PATH", "ethio_bingo.db")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")

# Expected receiver details for CBE / Telebirr verification (case-insensitive substring match)
EXPECTED_RECEIVER_NAME = os.getenv("EXPECTED_RECEIVER_NAME", "Enyachew Amerga Habite")
EXPECTED_RECEIVER_ACCOUNT = os.getenv("EXPECTED_RECEIVER_ACCOUNT", "")

# Deposit & bonus rules
MIN_DEPOSIT_ETB = float(os.getenv("MIN_DEPOSIT_ETB", "10.0"))
MIN_WITHDRAW_ETB = float(os.getenv("MIN_WITHDRAW_ETB", "100.0"))
REGISTRATION_BONUS_ETB = float(os.getenv("REGISTRATION_BONUS_ETB", "10.0"))
REFERRAL_BONUS_ETB = float(os.getenv("REFERRAL_BONUS_ETB", "10.0"))
HIGH_DEPOSIT_BONUS_THRESHOLD = float(os.getenv("HIGH_DEPOSIT_BONUS_THRESHOLD", "200.0"))
HIGH_DEPOSIT_BONUS_RATE = float(os.getenv("HIGH_DEPOSIT_BONUS_RATE", "0.10"))

# Receipt validity window (e.g., 24 hours)
RECEIPT_MAX_AGE_HOURS = float(os.getenv("RECEIPT_MAX_AGE_HOURS", "24.0"))

# Bingo timing rules (strictly no waiting on slow/disconnected players)
CALL_INTERVAL_SECONDS = float(os.getenv("CALL_INTERVAL_SECONDS", "3.2"))
MIN_CALL_DISPLAY_AGE_MS = int(os.getenv("MIN_CALL_DISPLAY_AGE_MS", "950"))

# Allowed receipt hostnames
ALLOWED_RECEIPT_HOSTS = (
    "mbreciept.cbe.com.et",
    "mbreceipt.cbe.com.et",
    "apps.cbe.com.et",
    "transactioninfo.ethiotelecom.et",
    "ethiotelecom.et",
)


# ==============================================================================
# PERSISTENT DATABASE LAYER (SQLITE WITH WAL)
# ==============================================================================
class Database:
    def __init__(self, path: str = DB_PATH):
        self.path = path
        parent = os.path.dirname(os.path.abspath(path))
        if parent and not os.path.exists(parent):
            os.makedirs(parent, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self):
        with self.conn:
            self.conn.execute("PRAGMA journal_mode=WAL;")
            self.conn.execute("PRAGMA foreign_keys=ON;")

            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS users (
                    telegram_id INTEGER PRIMARY KEY,
                    username TEXT,
                    full_name TEXT,
                    balance REAL NOT NULL DEFAULT 0.0,
                    referred_by INTEGER,
                    created_at TEXT NOT NULL
                )
            """)

            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS used_receipts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    reference_code TEXT NOT NULL UNIQUE,
                    receipt_url TEXT NOT NULL,
                    amount REAL NOT NULL,
                    receiver TEXT,
                    receipt_timestamp TEXT,
                    user_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(telegram_id)
                )
            """)

            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    entry_type TEXT NOT NULL,
                    amount REAL NOT NULL,
                    balance_after REAL NOT NULL,
                    reference_code TEXT,
                    meta_json TEXT,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (user_id) REFERENCES users(telegram_id)
                )
            """)

            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS bingo_games (
                    game_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL DEFAULT 'active',
                    ticket_price REAL NOT NULL DEFAULT 10.0,
                    prize_pool REAL NOT NULL DEFAULT 0.0,
                    called_numbers_json TEXT NOT NULL DEFAULT '[]',
                    current_call INTEGER,
                    current_call_text TEXT,
                    current_call_at_ms INTEGER NOT NULL DEFAULT 0,
                    winner_user_id INTEGER,
                    winning_call INTEGER,
                    prize_won REAL,
                    created_at TEXT NOT NULL,
                    finished_at TEXT
                )
            """)

            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS bingo_tickets (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    game_id TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    grid_json TEXT NOT NULL,
                    marked_json TEXT NOT NULL DEFAULT '[]',
                    is_winner INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (game_id) REFERENCES bingo_games(game_id),
                    FOREIGN KEY (user_id) REFERENCES users(telegram_id)
                )
            """)

            self.conn.execute("""
                CREATE TABLE IF NOT EXISTS referrals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    referrer_id INTEGER NOT NULL,
                    referred_user_id INTEGER NOT NULL UNIQUE,
                    bonus_amount REAL NOT NULL DEFAULT 0.0,
                    status TEXT NOT NULL DEFAULT 'registered',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (referrer_id) REFERENCES users(telegram_id),
                    FOREIGN KEY (referred_user_id) REFERENCES users(telegram_id)
                )
            """)

    @staticmethod
    def _now_iso() -> str:
        return datetime.datetime.now(datetime.timezone.utc).isoformat()

    def ensure_user(
        self,
        telegram_id: int,
        username: Optional[str] = None,
        full_name: Optional[str] = None,
        referrer_id: Optional[int] = None,
    ) -> Tuple[Dict[str, Any], bool]:
        with self.conn:
            row = self.conn.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
            ).fetchone()
            if row:
                self.conn.execute(
                    """
                    UPDATE users
                    SET username = COALESCE(?, username),
                        full_name = COALESCE(?, full_name)
                    WHERE telegram_id = ?
                    """,
                    (username, full_name, telegram_id),
                )
                updated = self.conn.execute(
                    "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
                ).fetchone()
                return dict(updated), False

            valid_ref = None
            if referrer_id and referrer_id != telegram_id:
                ref_row = self.conn.execute(
                    "SELECT telegram_id FROM users WHERE telegram_id = ?", (referrer_id,)
                ).fetchone()
                if ref_row:
                    valid_ref = referrer_id

            initial_balance = REGISTRATION_BONUS_ETB
            now_str = self._now_iso()
            self.conn.execute(
                """
                INSERT INTO users (telegram_id, username, full_name, balance, referred_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (telegram_id, username, full_name, initial_balance, valid_ref, now_str),
            )
            if initial_balance > 0:
                self.conn.execute(
                    """
                    INSERT INTO ledger (user_id, entry_type, amount, balance_after, reference_code, meta_json, created_at)
                    VALUES (?, 'registration_bonus', ?, ?, NULL, ?, ?)
                    """,
                    (
                        telegram_id,
                        initial_balance,
                        initial_balance,
                        json.dumps({"reason": "welcome_bonus"}),
                        now_str,
                    ),
                )

            if valid_ref:
                self.conn.execute(
                    """
                    INSERT OR IGNORE INTO referrals (referrer_id, referred_user_id, bonus_amount, status, created_at)
                    VALUES (?, ?, ?, 'active', ?)
                    """,
                    (valid_ref, telegram_id, REFERRAL_BONUS_ETB if REFERRAL_BONUS_ETB > 0 else 0.0, now_str),
                )
                if REFERRAL_BONUS_ETB > 0:
                    ref_user = self.conn.execute(
                        "SELECT balance FROM users WHERE telegram_id = ?", (valid_ref,)
                    ).fetchone()
                    new_ref_bal = round(float(ref_user["balance"]) + REFERRAL_BONUS_ETB, 2)
                    self.conn.execute(
                        "UPDATE users SET balance = ? WHERE telegram_id = ?",
                        (new_ref_bal, valid_ref),
                    )
                    self.conn.execute(
                        """
                        INSERT INTO ledger (user_id, entry_type, amount, balance_after, reference_code, meta_json, created_at)
                        VALUES (?, 'referral_bonus', ?, ?, NULL, ?, ?)
                        """,
                        (
                            valid_ref,
                            REFERRAL_BONUS_ETB,
                            new_ref_bal,
                            json.dumps({"referred_user": telegram_id}),
                            now_str,
                        ),
                    )

            created = self.conn.execute(
                "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
            ).fetchone()
            return dict(created), True

    def get_user(self, telegram_id: int) -> Optional[Dict[str, Any]]:
        row = self.conn.execute(
            "SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)
        ).fetchone()
        return dict(row) if row else None

    def auto_register_referral(self, user_id: int, referrer_id: Optional[int]) -> Optional[int]:
        if not referrer_id or referrer_id == user_id:
            return None
        now_str = self._now_iso()
        with self.conn:
            ref_row = self.conn.execute(
                "SELECT telegram_id, balance FROM users WHERE telegram_id = ?", (referrer_id,)
            ).fetchone()
            if not ref_row:
                return None
            existing_ref = self.conn.execute(
                "SELECT id FROM referrals WHERE referred_user_id = ?", (user_id,)
            ).fetchone()
            if existing_ref:
                return int(referrer_id)

            user_row = self.conn.execute(
                "SELECT referred_by FROM users WHERE telegram_id = ?", (user_id,)
            ).fetchone()
            if user_row and user_row["referred_by"] is None:
                self.conn.execute(
                    "UPDATE users SET referred_by = ? WHERE telegram_id = ?",
                    (referrer_id, user_id),
                )

            bonus_amt = REFERRAL_BONUS_ETB if REFERRAL_BONUS_ETB > 0 else 0.0
            self.conn.execute(
                """
                INSERT OR IGNORE INTO referrals (referrer_id, referred_user_id, bonus_amount, status, created_at)
                VALUES (?, ?, ?, 'active', ?)
                """,
                (referrer_id, user_id, bonus_amt, now_str),
            )
            if bonus_amt > 0:
                new_ref_bal = round(float(ref_row["balance"]) + bonus_amt, 2)
                self.conn.execute(
                    "UPDATE users SET balance = ? WHERE telegram_id = ?",
                    (new_ref_bal, referrer_id),
                )
                self.conn.execute(
                    """
                    INSERT INTO ledger (user_id, entry_type, amount, balance_after, reference_code, meta_json, created_at)
                    VALUES (?, 'referral_bonus', ?, ?, NULL, ?, ?)
                    """,
                    (
                        referrer_id,
                        bonus_amt,
                        new_ref_bal,
                        json.dumps({"referred_user": user_id, "auto_registered": True}),
                        now_str,
                    ),
                )
            return int(referrer_id)

    def is_reference_used(self, reference_code: str) -> bool:
        row = self.conn.execute(
            "SELECT id FROM used_receipts WHERE UPPER(reference_code) = UPPER(?)",
            (reference_code.strip(),),
        ).fetchone()
        return row is not None

    def record_deposit(
        self,
        user_id: int,
        reference_code: str,
        receipt_url: str,
        amount: float,
        receiver: Optional[str],
        receipt_timestamp: Optional[str],
    ) -> Dict[str, Any]:
        ref_clean = reference_code.strip().upper()
        bonus = 0.0
        if amount > HIGH_DEPOSIT_BONUS_THRESHOLD:
            bonus = round(amount * HIGH_DEPOSIT_BONUS_RATE, 2)
        total_credit = round(amount + bonus, 2)
        now_str = self._now_iso()

        with self.conn:
            existing = self.conn.execute(
                "SELECT id FROM used_receipts WHERE reference_code = ?", (ref_clean,)
            ).fetchone()
            if existing:
                raise ValueError(f"Duplicate reference code: {ref_clean}")

            user_row = self.conn.execute(
                "SELECT balance FROM users WHERE telegram_id = ?", (user_id,)
            ).fetchone()
            if not user_row:
                raise ValueError(f"User {user_id} not found")

            new_balance = round(float(user_row["balance"]) + total_credit, 2)
            self.conn.execute(
                "UPDATE users SET balance = ? WHERE telegram_id = ?",
                (new_balance, user_id),
            )
            self.conn.execute(
                """
                INSERT INTO used_receipts
                    (reference_code, receipt_url, amount, receiver, receipt_timestamp, user_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (ref_clean, receipt_url, amount, receiver, receipt_timestamp, user_id, now_str),
            )
            self.conn.execute(
                """
                INSERT INTO ledger (user_id, entry_type, amount, balance_after, reference_code, meta_json, created_at)
                VALUES (?, 'deposit', ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    amount,
                    round(float(user_row["balance"]) + amount, 2),
                    ref_clean,
                    json.dumps({"receipt_url": receipt_url, "receiver": receiver}),
                    now_str,
                ),
            )
            if bonus > 0:
                self.conn.execute(
                    """
                    INSERT INTO ledger (user_id, entry_type, amount, balance_after, reference_code, meta_json, created_at)
                    VALUES (?, 'deposit_bonus', ?, ?, ?, ?, ?)
                    """,
                    (
                        user_id,
                        bonus,
                        new_balance,
                        ref_clean,
                        json.dumps({"bonus_rate": HIGH_DEPOSIT_BONUS_RATE}),
                        now_str,
                    ),
                )

        return {
            "reference_code": ref_clean,
            "deposit_amount": amount,
            "bonus_amount": bonus,
            "total_credited": total_credit,
            "new_balance": new_balance,
        }

    def get_history(self, user_id: int, limit: int = 10) -> List[Dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT entry_type, amount, balance_after, reference_code, created_at
            FROM ledger
            WHERE user_id = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (user_id, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def get_or_create_active_game(self, ticket_price: float = 10.0) -> Dict[str, Any]:
        with self.conn:
            row = self.conn.execute(
                "SELECT * FROM bingo_games WHERE status = 'active' ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            if row:
                return dict(row)

            game_id = f"game_{int(time.time())}"
            now_str = self._now_iso()
            self.conn.execute(
                """
                INSERT INTO bingo_games
                    (game_id, status, ticket_price, prize_pool, called_numbers_json, current_call, current_call_text, current_call_at_ms, created_at)
                VALUES (?, 'active', ?, 0.0, '[]', NULL, NULL, 0, ?)
                """,
                (game_id, ticket_price, now_str),
            )
            created = self.conn.execute(
                "SELECT * FROM bingo_games WHERE game_id = ?", (game_id,)
            ).fetchone()
            return dict(created)

    def update_game_call(
        self,
        game_id: str,
        call_num: int,
        call_text: str,
        called_numbers: List[int],
        call_at_ms: int,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """
                UPDATE bingo_games
                SET current_call = ?,
                    current_call_text = ?,
                    called_numbers_json = ?,
                    current_call_at_ms = ?
                WHERE game_id = ?
                """,
                (call_num, call_text, json.dumps(called_numbers), call_at_ms, game_id),
            )

    def finish_game_with_winner(
        self,
        game_id: str,
        ticket_id: int,
        winner_user_id: int,
        winning_call: int,
        prize_won: float,
    ) -> float:
        now_str = self._now_iso()
        with self.conn:
            user_row = self.conn.execute(
                "SELECT balance FROM users WHERE telegram_id = ?", (winner_user_id,)
            ).fetchone()
            current_bal = float(user_row["balance"]) if user_row else 0.0
            new_bal = round(current_bal + float(prize_won), 2)

            self.conn.execute(
                "UPDATE users SET balance = ? WHERE telegram_id = ?",
                (new_bal, winner_user_id),
            )
            self.conn.execute(
                "UPDATE bingo_tickets SET is_winner = 1 WHERE id = ?",
                (ticket_id,),
            )
            self.conn.execute(
                """
                UPDATE bingo_games
                SET status = 'finished',
                    winner_user_id = ?,
                    winning_call = ?,
                    prize_won = ?,
                    finished_at = ?
                WHERE game_id = ?
                """,
                (winner_user_id, winning_call, prize_won, now_str, game_id),
            )
            self.conn.execute(
                """
                INSERT INTO ledger (user_id, entry_type, amount, balance_after, reference_code, meta_json, created_at)
                VALUES (?, 'bingo_win', ?, ?, NULL, ?, ?)
                """,
                (
                    winner_user_id,
                    prize_won,
                    new_bal,
                    json.dumps({"game_id": game_id, "winning_call": winning_call}),
                    now_str,
                ),
            )
        return new_bal


db = Database(DB_PATH)


# ==============================================================================
# RECEIPT LINK SCRAPER & VERIFIER (CBE FT... / TELEBIRR DL...)
# ==============================================================================
def extract_urls_from_text(text: str) -> List[str]:
    if not text:
        return []
    raw_urls = re.findall(r'https?://[^\s<>"\']+', text, flags=re.IGNORECASE)
    cleaned = []
    for u in raw_urls:
        u_clean = u.rstrip(".,);]}>")
        parsed = urlparse(u_clean)
        if parsed.scheme in ("http", "https") and parsed.netloc:
            cleaned.append(u_clean)
    return cleaned


def _parse_amount(text: str) -> Optional[float]:
    if not text:
        return None
    patterns = [
        r"(?:ETB|Birr|ብር)\s*[:\-]?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)",
        r"([0-9][0-9,]*(?:\.[0-9]{1,2})?)\s*(?:ETB|Birr|ብር)",
        r"(?:Amount|Transferred|Paid|Total)\s*[:\-]?\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)",
    ]
    for pat in patterns:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            num_str = m.group(1).replace(",", "")
            try:
                val = float(num_str)
                if val > 0:
                    return round(val, 2)
            except ValueError:
                continue
    return None


def _parse_reference_code(text: str, url_path: str = "", provider: str = "") -> Optional[str]:
    combined = f"{text or ''} {url_path or ''}"
    provider_clean = (provider or "").lower()

    if "telebirr" in provider_clean or "ethiotelecom" in provider_clean:
        dl_patterns = [
            r"\b(DL[A-Z0-9]{6,24})\b",
            r"(?:Invoice\s*(?:No\.?|Number)?|Receipt\s*(?:No\.?|Number)?|Transaction\s*(?:ID|No\.?)|Reference)\s*[:#\-]?\s*(DL[A-Z0-9]{6,24})",
        ]
        for pat in dl_patterns:
            m = re.search(pat, combined, flags=re.IGNORECASE)
            if m:
                val = m.group(1).strip().upper()
                if val.startswith("DL"):
                    return val
        path_slug = (url_path or "").strip("/").split("/")[-1].strip()
        if path_slug.upper().startswith("DL") and re.fullmatch(r"DL[A-Z0-9]{6,24}", path_slug.upper()):
            return path_slug.upper()
        return None

    if "cbe" in provider_clean:
        ft_patterns = [
            r"\b(FT[A-Z0-9]{6,24})\b",
            r"(?:Reference\s*(?:No\.?|Number|ID)?|Ref\.?\s*(?:No\.?)?|VAT\s*Receipt\s*No\.?)\\s*[:#\-]?\s*(FT[A-Z0-9]{6,24})",
        ]
        for pat in ft_patterns:
            m = re.search(pat, combined, flags=re.IGNORECASE)
            if m:
                val = m.group(1).strip().upper()
                if val.startswith("FT"):
                    return val
        path_slug = (url_path or "").strip("/").split("/")[-1].strip()
        if path_slug.upper().startswith("FT") and re.fullmatch(r"FT[A-Z0-9]{6,24}", path_slug.upper()):
            return path_slug.upper()
        return None

    generic_patterns = [
        r"\b(FT[A-Z0-9]{6,24})\b",
        r"\b(DL[A-Z0-9]{6,24})\b",
        r"(?:Reference\s*(?:No\.?|Number|ID)?|Ref\.?)\s*[:#\-]?\s*([A-Z0-9]{8,24})",
    ]
    for pat in generic_patterns:
        m = re.search(pat, combined, flags=re.IGNORECASE)
        if m:
            candidate = m.group(1).strip().upper()
            if candidate not in ("HTTP", "HTTPS", "HTML", "META", "SCRIPT"):
                return candidate
    return None


def _parse_timestamp(text: str) -> Optional[datetime.datetime]:
    if not text:
        return None
    dt_patterns = [
        r"(\d{4}-\d{2}-\d{2}[T\s]\d{2}:\d{2}(?::\d{2})?)",
        r"(\d{2}/\d{2}/\d{4}\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AP]M)?)",
        r"(\d{2}-[A-Za-z]{3}-\d{4}\s+\d{1,2}:\d{2}(?::\d{2})?)",
    ]
    formats = [
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y %H:%M",
        "%d/%m/%Y %I:%M:%S %p",
        "%d/%m/%Y %I:%M %p",
        "%d-%b-%Y %H:%M:%S",
        "%d-%b-%Y %H:%M",
    ]
    for pat in dt_patterns:
        m = re.search(pat, text)
        if m:
            raw_dt = m.group(1).strip()
            for fmt in formats:
                try:
                    dt = datetime.datetime.strptime(raw_dt, fmt)
                    return dt.replace(tzinfo=datetime.timezone.utc)
                except ValueError:
                    continue
    return None


def _extract_receiver(text: str) -> Optional[str]:
    if not text:
        return None
    patterns = [
        r"(?:Credited\s*To|Receiver|To\s*Account|Beneficiary|Paid\s*To)\s*[:\-]?\s*([A-Za-z0-9 ._()\-/]{3,80})",
    ]
    for pat in patterns:
        m = re.search(pat, text, flags=re.IGNORECASE)
        if m:
            val = re.sub(r"\s+", " ", m.group(1)).strip()
            if val:
                return val
    return None


async def fetch_and_verify_receipt(url: str) -> Dict[str, Any]:
    """
    Enters the CBE or Telebirr receipt URL directly, inspects page content (including
    embedded scripts/links/iframes if present), verifies:
      - CBE reference starting with 'FT'
      - Telebirr reference starting with 'DL'
      - Receiver name / account matches expected receiver (payment came to us)
      - Amount >= MIN_DEPOSIT_ETB
      - Timestamp within RECEIPT_MAX_AGE_HOURS
      - Reference code not previously used
    """
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if not any(host == allowed or host.endswith("." + allowed) for allowed in ALLOWED_RECEIPT_HOSTS):
        return {
            "ok": False,
            "reason": "unsupported_receipt_host",
            "message_am": "❌ የደረሰኝ ሊንኩ ትክክለኛ የባንክ ወይም የቴሌብር ሊንክ አይደለም።",
        }

    is_telebirr = "ethiotelecom.et" in host
    is_cbe = "cbe.com.et" in host
    provider = "telebirr" if is_telebirr else ("cbe" if is_cbe else "")
    required_prefix = "DL" if is_telebirr else ("FT" if is_cbe else "")
    final_url = url
    html_text = ""
    script_texts: List[str] = []

    try:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Linux; Android 13; Pixel 7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        }
        async with httpx.AsyncClient(verify=False, timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            html_text = resp.text
            final_url = str(resp.url)

            pre_soup = BeautifulSoup(html_text, "html.parser")
            for sc in pre_soup.find_all("script"):
                if sc.string:
                    script_texts.append(sc.string)

            sub_url = None
            for el in pre_soup.find_all(["iframe", "a"]):
                cand = el.get("src") or el.get("href") or ""
                if cand and any(k in cand.lower() for k in ("receipt", "cbe.com.et", "ethiotelecom.et", "advantage", "v2-")):
                    joined = urljoin(final_url, cand)
                    if joined != final_url and joined.startswith("http"):
                        sub_url = joined
                        break

            if sub_url:
                try:
                    sub_resp = await client.get(sub_url, headers=headers)
                    if sub_resp.status_code == 200 and sub_resp.text:
                        html_text = html_text + "\n" + sub_resp.text
                        final_url = str(sub_resp.url)
                        sub_soup = BeautifulSoup(sub_resp.text, "html.parser")
                        for sc in sub_soup.find_all("script"):
                            if sc.string:
                                script_texts.append(sc.string)
                except Exception as sub_exc:
                    logger.debug("Sub-receipt fetch skipped for %s: %s", sub_url, sub_exc)

    except Exception as exc:
        logger.warning("Failed fetching receipt %s: %s", url, exc)
        return {
            "ok": False,
            "reason": "fetch_failed",
            "message_am": "❌ የደረሰኝ ሊንኩን ከውስጥ ማንበብ አልተቻለም። እባክዎ ሊንኩ በትክክል መከፈቱን አረጋግጠው እንደገና ይሞክሩ።",
        }

    soup = BeautifulSoup(html_text, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    visible_text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    combined_search_text = f"{visible_text} {' '.join(script_texts)}".strip()

    final_path = urlparse(final_url).path or parsed.path
    reference_code = _parse_reference_code(combined_search_text, final_path, provider=provider)
    if not reference_code:
        prefix_hint = f" ({required_prefix}...)" if required_prefix else ""
        return {
            "ok": False,
            "reason": "missing_reference",
            "message_am": (
                f"❌ ትክክል አይደለም! ይህ ክፍያ አልጸደቀም::\n"
                f"📌 ምክንያት: በደረሰኙ ውስጥ የ{prefix_hint} Reference ቁጥር ማግኘት አልተቻለም::"
            ),
        }

    if required_prefix and not reference_code.upper().startswith(required_prefix):
        return {
            "ok": False,
            "reason": "invalid_reference_prefix",
            "reference_code": reference_code,
            "message_am": (
                f"❌ የReference ቁጥሩ ({reference_code}) ትክክለኛ አይደለም! "
                f"በ'{required_prefix}' መጀመር አለበት።"
            ),
        }

    if db.is_reference_used(reference_code):
        return {
            "ok": False,
            "reason": "duplicate_reference",
            "reference_code": reference_code,
            "message_am": f"❌ ይህ Reference ቁጥር ({reference_code}) ቀደም ሲል ጥቅም ላይ ውሏል።",
        }

    receiver = _extract_receiver(visible_text) or _extract_receiver(combined_search_text)
    full_blob_upper = (combined_search_text + " " + (receiver or "")).upper()
    expected_name_upper = EXPECTED_RECEIVER_NAME.strip().upper()
    expected_acc_upper = EXPECTED_RECEIVER_ACCOUNT.strip().upper()

    receiver_matched = False
    if expected_name_upper and expected_name_upper in full_blob_upper:
        receiver_matched = True
    if expected_acc_upper and expected_acc_upper in full_blob_upper:
        receiver_matched = True

    if not receiver_matched:
        return {
            "ok": False,
            "reason": "wrong_receiver",
            "reference_code": reference_code,
            "receiver": receiver,
            "message_am": "❌ ክፍያው ወደ እኛ (ወደ ትክክለኛው ተቀባይ ስም/አካውንት) አልገባም።",
        }

    amount = _parse_amount(visible_text) or _parse_amount(combined_search_text)
    if amount is None or amount < MIN_DEPOSIT_ETB:
        return {
            "ok": False,
            "reason": "invalid_amount",
            "reference_code": reference_code,
            "amount": amount,
            "message_am": f"❌ የገንዘቡ መጠን ትክክል አይደለም ወይም ከዝቅተኛው ({MIN_DEPOSIT_ETB:.0f} ብር) ያነሰ ነው።",
        }

    receipt_dt = _parse_timestamp(visible_text) or _parse_timestamp(combined_search_text)
    if receipt_dt is not None:
        age_hours = (datetime.datetime.now(datetime.timezone.utc) - receipt_dt).total_seconds() / 3600.0
        if age_hours > RECEIPT_MAX_AGE_HOURS:
            return {
                "ok": False,
                "reason": "expired_receipt",
                "reference_code": reference_code,
                "message_am": f"❌ የደረሰኙ ጊዜ አልፏል (ከ{RECEIPT_MAX_AGE_HOURS:.0f} ሰዓት በላይ የቆየ ደረሰኝ ተቀባይነት የለውም)።",
            }

    return {
        "ok": True,
        "provider": provider or "unknown",
        "reference_code": reference_code,
        "amount": amount,
        "receiver": receiver or EXPECTED_RECEIVER_NAME,
        "receipt_timestamp": receipt_dt.isoformat() if receipt_dt else None,
        "visible_excerpt": visible_text[:300],
    }


# ==============================================================================
# BINGO ENGINE (DISPLAY-FIRST CALLS, ZERO PLAYER WAITING, INSTANT WINNER DM)
# ==============================================================================
BINGO_LETTERS = ["B", "I", "N", "G", "O"]


def format_call_label(num: int) -> str:
    if 1 <= num <= 15:
        letter = "B"
    elif 16 <= num <= 30:
        letter = "I"
    elif 31 <= num <= 45:
        letter = "N"
    elif 46 <= num <= 60:
        letter = "G"
    else:
        letter = "O"
    return f"{letter}-{num}"


def _now_ms() -> int:
    return int(time.time() * 1000)


class BingoEngine:
    def __init__(self, database: Database):
        self.db = database
        self._lock = asyncio.Lock()

    async def draw_next_number_if_due(self, game_id: str) -> Dict[str, Any]:
        async with self._lock:
            row = self.db.conn.execute(
                "SELECT * FROM bingo_games WHERE game_id = ?", (game_id,)
            ).fetchone()
            if not row:
                raise ValueError("Game not found")
            game = dict(row)
            if game["status"] != "active":
                return game

            called: List[int] = json.loads(game["called_numbers_json"] or "[]")
            last_call_ms = int(game["current_call_at_ms"] or 0)
            now_ms = _now_ms()

            if last_call_ms == 0 or (now_ms - last_call_ms) >= int(CALL_INTERVAL_SECONDS * 1000):
                remaining = [n for n in range(1, 76) if n not in called]
                if not remaining:
                    return game
                import random

                next_num = random.choice(remaining)
                called.append(next_num)
                call_text = format_call_label(next_num)
                self.db.update_game_call(
                    game_id=game_id,
                    call_num=next_num,
                    call_text=call_text,
                    called_numbers=called,
                    call_at_ms=now_ms,
                )
                game["current_call"] = next_num
                game["current_call_text"] = call_text
                game["called_numbers_json"] = json.dumps(called)
                game["current_call_at_ms"] = now_ms

            return game

    @staticmethod
    def _has_winning_line(grid: List[List[Optional[int]]], called_set: set) -> bool:
        def cell_ok(r: int, c: int) -> bool:
            val = grid[r][c]
            return val is None or int(val) in called_set

        for i in range(5):
            if all(cell_ok(i, c) for c in range(5)):
                return True
            if all(cell_ok(r, i) for r in range(5)):
                return True

        if all(cell_ok(i, i) for i in range(5)):
            return True
        if all(cell_ok(i, 4 - i) for i in range(5)):
            return True
        return False

    async def claim_bingo(
        self,
        game_id: str,
        ticket_id: int,
        user_id: int,
        client_call_seen_at_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        async with self._lock:
            game_row = self.db.conn.execute(
                "SELECT * FROM bingo_games WHERE game_id = ?", (game_id,)
            ).fetchone()
            if not game_row:
                return {"ok": False, "error": "Game not found"}
            game = dict(game_row)
            if game["status"] != "active":
                return {"ok": False, "error": "Game already finished"}

            called: List[int] = json.loads(game["called_numbers_json"] or "[]")
            current_call = game["current_call"]
            current_call_at_ms = int(game["current_call_at_ms"] or 0)
            now_ms = _now_ms()

            if current_call is None or current_call_at_ms <= 0:
                return {
                    "ok": False,
                    "error": "No number has been called on screen yet.",
                    "message_am": "⏳ ገና ቁጥር ስክሪን ላይ አልተጠራም። መጀመሪያ ቁጥሩ ሲጠራ ይጠብቁ።",
                }

            display_age_ms = now_ms - current_call_at_ms
            if display_age_ms < MIN_CALL_DISPLAY_AGE_MS:
                return {
                    "ok": False,
                    "error": "Call still announcing on screen",
                    "display_age_ms": display_age_ms,
                    "required_ms": MIN_CALL_DISPLAY_AGE_MS,
                    "message_am": "📢 ቁጥሩ ስክሪን ላይ እየተጮኸ ነው! ሁሉም እንዲያዩት ከተጠራ በኋላ BINGO ይሁኑ።",
                }

            ticket_row = self.db.conn.execute(
                "SELECT * FROM bingo_tickets WHERE id = ? AND game_id = ? AND user_id = ?",
                (ticket_id, game_id, user_id),
            ).fetchone()
            if not ticket_row:
                return {"ok": False, "error": "Ticket not found"}

            grid = json.loads(ticket_row["grid_json"])
            called_set = set(int(x) for x in called)

            if int(current_call) not in called_set:
                return {"ok": False, "error": "Winning number not yet called"}

            if not self._has_winning_line(grid, called_set):
                return {
                    "ok": False,
                    "error": "Not a valid BINGO yet",
                    "message_am": "❌ ገና BINGO አልሆነም! የተጠሩትን ቁጥሮች በጥንቃቄ ያረጋግጡ።",
                }

            winning_call = int(current_call)
            prize_won = round(float(game["prize_pool"] or 0.0), 2)
            if prize_won <= 0:
                prize_won = round(float(game["ticket_price"] or 10.0) * 2.0, 2)

            new_balance = self.db.finish_game_with_winner(
                game_id=game_id,
                ticket_id=ticket_id,
                winner_user_id=user_id,
                winning_call=winning_call,
                prize_won=prize_won,
            )

        await send_winner_notification(
            user_id=user_id,
            winning_call=winning_call,
            prize_won=prize_won,
            wallet_balance=new_balance,
        )

        return {
            "ok": True,
            "winner_user_id": user_id,
            "winning_call": winning_call,
            "winning_call_label": format_call_label(winning_call),
            "prize_won": prize_won,
            "wallet_balance": new_balance,
        }


bingo_engine = BingoEngine(db)


# ==============================================================================
# TELEGRAM BOT MESSAGING & KEYBOARDS
# ==============================================================================
def main_menu_keyboard() -> Dict[str, Any]:
    return {
        "keyboard": [
            [{"text": "🎮 Play Bingo (Start)"}, {"text": "💰 Balance"}],
            [{"text": "💳 Deposit"}, {"text": "💸 Withdraw"}],
            [{"text": "⇄ Transfer"}, {"text": "📜 History"}],
            [{"text": "👥 Invite"}, {"text": "🌐 Language"}],
            [{"text": "🛡️ Supporter Team & Rule"}],
        ],
        "resize_keyboard": True,
    }


async def send_telegram_message(
    chat_id: int,
    text: str,
    reply_markup: Optional[Dict[str, Any]] = None,
    parse_mode: Optional[str] = None,
) -> None:
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_TELEGRAM_BOT_TOKEN":
        logger.warning("BOT_TOKEN not configured; skipping Telegram send to %s: %s", chat_id, text)
        return
    payload: Dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
    }
    if reply_markup:
        payload["reply_markup"] = json.dumps(reply_markup)
    if parse_mode:
        payload["parse_mode"] = parse_mode

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(f"{TELEGRAM_API_BASE}/sendMessage", json=payload)
            if resp.status_code != 200:
                logger.warning("Telegram sendMessage non-200 (%s): %s", resp.status_code, resp.text)
    except Exception as exc:
        logger.error("Telegram sendMessage failed for %s: %s", chat_id, exc)


async def send_winner_notification(
    user_id: int,
    winning_call: int,
    prize_won: float,
    wallet_balance: float,
) -> None:
    label = format_call_label(winning_call)
    msg = (
        f"🎉 እንኳን ደስ አለዎት! BINGO አሸንፈዋል!\n\n"
        f"🔢 ያሸነፉበት ቁጥር: {label} ({winning_call})\n"
        f"🏆 ያሸነፉት ብር: {prize_won:.2f} ብር\n"
        f"💰 አዲሱ ባላንስ (New Balance): {wallet_balance:.2f} ብር"
    )
    await send_telegram_message(chat_id=user_id, text=msg, reply_markup=main_menu_keyboard())


async def handle_telegram_update(update: Dict[str, Any]) -> None:
    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return

    chat = msg.get("chat") or {}
    from_user = msg.get("from") or {}
    chat_id = chat.get("id")
    user_id = from_user.get("id")
    if not chat_id or not user_id:
        return

    username = from_user.get("username")
    full_name = " ".join(
        part for part in [from_user.get("first_name"), from_user.get("last_name")] if part
    ) or None

    text = (msg.get("text") or msg.get("caption") or "").strip()

    referrer_id = None
    if text.startswith("/start"):
        parts = text.split(maxsplit=1)
        if len(parts) == 2 and parts[1].isdigit():
            referrer_id = int(parts[1])
    else:
        ref_match = re.search(r"\bref[_=:]?(\d{4,15})\b", text, flags=re.IGNORECASE)
        if ref_match and ref_match.group(1).isdigit():
            referrer_id = int(ref_match.group(1))

    user, is_new = db.ensure_user(
        telegram_id=int(user_id),
        username=username,
        full_name=full_name,
        referrer_id=referrer_id,
    )
    if referrer_id:
        db.auto_register_referral(user_id=int(user_id), referrer_id=referrer_id)

    urls = extract_urls_from_text(text)
    if urls:
        for url in urls:
            if any(h in url.lower() for h in ("cbe.com.et", "ethiotelecom.et")):
                result = await fetch_and_verify_receipt(url)
                if not result.get("ok"):
                    await send_telegram_message(
                        chat_id=chat_id,
                        text=result.get("message_am", "❌ የደረሰኝ ማረጋገጫ አልተሳካም።"),
                        reply_markup=main_menu_keyboard(),
                    )
                    return

                dep = db.record_deposit(
                    user_id=int(user_id),
                    reference_code=result["reference_code"],
                    receipt_url=url,
                    amount=result["amount"],
                    receiver=result.get("receiver"),
                    receipt_timestamp=result.get("receipt_timestamp"),
                )
                bonus_line = (
                    f"🎁 ቦነስ ({int(HIGH_DEPOSIT_BONUS_RATE * 100)}%): +{dep['bonus_amount']:.2f} ብር\n"
                    if dep["bonus_amount"] > 0
                    else ""
                )
                reply = (
                    f"✅ ክፍያው በትክክል ተረጋግጦ ገቢ ሆኗል!\n\n"
                    f"🧾 Reference / FT: {dep['reference_code']}\n"
                    f"💵 የገባ ብር: {dep['deposit_amount']:.2f} ብር\n"
                    f"{bonus_line}"
                    f"💰 አዲሱ ባላንስ: {dep['new_balance']:.2f} ብር"
                )
                await send_telegram_message(chat_id=chat_id, text=reply, reply_markup=main_menu_keyboard())
                return

    if text.startswith("/start"):
        welcome_prefix = (
            f"🎁 እንኳን ደህና መጡ! {REGISTRATION_BONUS_ETB:.0f} ብር የመመዝገቢያ ቦነስ ተሰጥቶዎታል።\n\n"
            if is_new
            else "👋 እንኳን ደህና መጡ!\n\n"
        )
        await send_telegram_message(
            chat_id=chat_id,
            text=f"{welcome_prefix}💰 የአሁኑ ባላንስ: {float(user['balance']):.2f} ብር",
            reply_markup=main_menu_keyboard(),
        )
    elif text in ("💰 Balance", "/balance"):
        fresh_user = db.get_user(int(user_id)) or user
        await send_telegram_message(
            chat_id=chat_id,
            text=f"💰 የአሁኑ ባላንስ: {float(fresh_user['balance']):.2f} ብር",
            reply_markup=main_menu_keyboard(),
        )
    elif text in ("💳 Deposit", "/deposit"):
        await send_telegram_message(
            chat_id=chat_id,
            text=(
                f"💳 ገንዘብ ለማስገባት (ዝቅተኛ {MIN_DEPOSIT_ETB:.0f} ብር):\n"
                f"ክፍያውን ከፈጸሙ በኋላ የደረሰኝ ሊንኩን (CBE FT... ወይም Telebirr DL...) እዚህ ይላኩ። "
                f"ሲስተሙ ሊንኩ ውስጥ ገብቶ Reference ቁጥሩን፣ ቀኑን እና ወደ እኛ መግባቱን በራሱ ያረጋግጣል።"
            ),
            reply_markup=main_menu_keyboard(),
        )
    elif text in ("💸 Withdraw", "/withdraw"):
        fresh_user = db.get_user(int(user_id)) or user
        await send_telegram_message(
            chat_id=chat_id,
            text=(
                f"💸 ዝቅተኛ የማውጣት መጠን: {MIN_WITHDRAW_ETB:.0f} ብር\n"
                f"💰 የአሁኑ ባላንስ: {float(fresh_user['balance']):.2f} ብር"
            ),
            reply_markup=main_menu_keyboard(),
        )
    elif text in ("📜 History", "/history"):
        entries = db.get_history(int(user_id), limit=8)
        if not entries:
            hist_text = "📜 እስካሁን የተመዘገበ እንቅስቃሴ የለም።"
        else:
            lines = ["📜 የቅርብ ጊዜ እንቅስቃሴዎች:"]
            for e in entries:
                ref_part = f" [{e['reference_code']}]" if e["reference_code"] else ""
                lines.append(
                    f"• {e['entry_type']}: {float(e['amount']):+.2f} ብር -> ባላንስ {float(e['balance_after']):.2f}{ref_part}"
                )
            hist_text = "\n".join(lines)
        await send_telegram_message(chat_id=chat_id, text=hist_text, reply_markup=main_menu_keyboard())
    elif text in ("👥 Invite", "/invite"):
        bot_info_username = os.getenv("BOT_USERNAME", "YourBingoBot")
        invite_link = f"https://t.me/{bot_info_username}?start={user_id}"
        await send_telegram_message(
            chat_id=chat_id,
            text=f"👥 የመጋበዣ ሊንክዎ (እያንዳንዱ ጓደኛ {REFERRAL_BONUS_ETB:.0f} ብር ቦነስ):\n{invite_link}",
            reply_markup=main_menu_keyboard(),
        )


# ==============================================================================
# FASTAPI APPLICATION & ENDPOINTS
# ==============================================================================
app = FastAPI(title="Ethio Bingo Complete Backend", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class VerifyReceiptRequest(BaseModel):
    user_id: int
    receipt_url: str


class ClaimBingoRequest(BaseModel):
    game_id: str
    ticket_id: int
    user_id: int
    client_call_seen_at_ms: Optional[int] = None


@app.get("/health")
async def health():
    return {"status": "ok", "db_path": DB_PATH, "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat()}


@app.post("/webhook/telegram")
async def telegram_webhook(request: Request):
    if WEBHOOK_SECRET:
        secret_header = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if secret_header != WEBHOOK_SECRET:
            raise HTTPException(status_code=403, detail="Invalid webhook secret")
    payload = await request.json()
    asyncio.create_task(handle_telegram_update(payload))
    return {"ok": True}


@app.post("/api/verify-receipt")
async def api_verify_receipt(req: VerifyReceiptRequest):
    db.ensure_user(telegram_id=req.user_id)
    result = await fetch_and_verify_receipt(req.receipt_url)
    if not result.get("ok"):
        return JSONResponse(status_code=400, content=result)
    try:
        dep = db.record_deposit(
            user_id=req.user_id,
            reference_code=result["reference_code"],
            receipt_url=req.receipt_url,
            amount=result["amount"],
            receiver=result.get("receiver"),
            receipt_timestamp=result.get("receipt_timestamp"),
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return {"ok": True, "deposit": dep}


@app.get("/api/game/{game_id}/state")
async def api_game_state(game_id: str):
    game = await bingo_engine.draw_next_number_if_due(game_id)
    return {
        "game_id": game["game_id"],
        "status": game["status"],
        "current_call": game["current_call"],
        "current_call_text": game["current_call_text"],
        "current_call_at_ms": game["current_call_at_ms"],
        "min_call_display_age_ms": MIN_CALL_DISPLAY_AGE_MS,
        "called_numbers": json.loads(game["called_numbers_json"] or "[]"),
        "prize_pool": game["prize_pool"],
        "winner_user_id": game["winner_user_id"],
        "winning_call": game["winning_call"],
        "prize_won": game["prize_won"],
    }


@app.post("/api/bingo/claim")
async def api_claim_bingo(req: ClaimBingoRequest):
    result = await bingo_engine.claim_bingo(
        game_id=req.game_id,
        ticket_id=req.ticket_id,
        user_id=req.user_id,
        client_call_seen_at_ms=req.client_call_seen_at_ms,
    )
    if not result.get("ok"):
        return JSONResponse(status_code=400, content=result)
    return result


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("app_complete:app", host="0.0.0.0", port=port, reload=False)
