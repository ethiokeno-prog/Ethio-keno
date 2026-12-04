import hashlib
import io
import json
import math
import os
import random
import re
import sqlite3
import threading
import time
import urllib.parse
import urllib.request
from typing import Dict, List, Optional, Tuple

from flask import Flask, Response, jsonify, render_template_string, request

app = Flask(__name__)

# ==============================================================================
# FIXED GLOBAL CLOCK & ROUND SCHEDULE
# ==============================================================================
SELECT_DURATION_SEC = 45
DRAW_INTERVAL_SEC = 2.0
FINISHED_HOLD_SEC = 7.0
WINNER_DISPLAY_SEC = 6.0
MAX_CARTELAS = 200
BINGO_STAKES = [10.0, 20.0, 30.0, 50.0, 100.0]
COMMISSION_RATE = 0.20
WELCOME_BONUS_ETB = 10.0
REFERRAL_BONUS_ETB = 10.0
MIN_DEPOSIT_ETB = 10.0
MIN_WITHDRAW_ETB = 100.0
ADMIN_USERNAME = "@ethio_keno_play_26"
BOT_USERNAME = "ethio_keno_play_26_bot"
DB_PATH = os.environ.get("SECURITY_DB_PATH", "ethio_bingo_security.db")

# ==============================================================================
# PERSISTENT SQLITE SECURITY LEDGER
# ==============================================================================
DB_LOCK = threading.Lock()


def _init_security_db():
    with DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS used_receipts (
                    proof_key TEXT PRIMARY KEY,
                    user_id TEXT,
                    bank TEXT,
                    amount REAL,
                    receipt_date TEXT,
                    raw_ref TEXT,
                    created_at REAL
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
            conn.commit()
        finally:
            conn.close()


_init_security_db()


def next_deposit_number() -> int:
    with DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        try:
            row = conn.execute("SELECT last_num FROM deposit_counter WHERE id = 1").fetchone()
            nxt = (int(row[0]) if row else 0) + 1
            conn.execute("UPDATE deposit_counter SET last_num = ? WHERE id = 1", (nxt,))
            conn.commit()
            return nxt
        finally:
            conn.close()


def _db_is_receipt_used(proof_key: str) -> bool:
    if not proof_key:
        return False
    with DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        try:
            row = conn.execute(
                "SELECT 1 FROM used_receipts WHERE proof_key = ? LIMIT 1",
                (proof_key.upper(),),
            ).fetchone()
            return row is not None
        finally:
            conn.close()


def _db_find_similar_image(sha_hex: str, phash_hex: str, max_hamming: int = 6) -> Optional[str]:
    with DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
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


def db_record_verified_deposit(
    proof_key: str,
    user_id: str,
    bank: str,
    amount: float,
    receipt_date: str,
    raw_ref: str,
    sha_hex: str = "",
    phash_hex: str = "",
):
    with DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        try:
            conn.execute(
                """
                INSERT OR IGNORE INTO used_receipts
                (proof_key, user_id, bank, amount, receipt_date, raw_ref, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (proof_key.upper(), str(user_id), bank, float(amount), receipt_date, raw_ref[:300], time.time()),
            )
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
        finally:
            conn.close()




def _db_get_fraud_status(user_id: str) -> Tuple[int, bool]:
    with DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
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


def _db_record_fraud_strike(user_id: str, reason: str) -> Tuple[int, bool]:
    uid = str(user_id)
    now = time.time()
    with DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
        try:
            row = conn.execute(
                "SELECT strike_count, banned FROM fraud_strikes WHERE user_id = ?",
                (uid,),
            ).fetchone()
            prev_cnt = int(row[0] or 0) if row else 0
            new_cnt = prev_cnt + 1
            # Exceeding 3 times (i.e. > 3 -> 4th strike) automatically bans/blocks the user from the bot
            is_banned = 1 if new_cnt > 3 else 0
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
            return new_cnt, bool(is_banned)
        finally:
            conn.close()


def _is_admin_user(tg_uid: str = "", username: str = "") -> bool:
    clean_admin = (ADMIN_USERNAME or "@ethio_keno_play_26").strip().lstrip("@").lower()
    clean_u = (username or "").strip().lstrip("@").lower()
    if clean_u and clean_u == clean_admin:
        return True
    if tg_uid:
        u_obj = USERS.get(str(tg_uid))
        if u_obj and (u_obj.get("username") or "").strip().lstrip("@").lower() == clean_admin:
            return True
    return False


ADMIN_CHAT_IDS: set = set()


def _record_admin_chat_if_match(chat_id, tg_uid: str = "", username: str = ""):
    if chat_id and _is_admin_user(tg_uid, username):
        ADMIN_CHAT_IDS.add(chat_id)


def _get_admin_targets() -> list:
    targets = []
    for cid in list(ADMIN_CHAT_IDS):
        if cid not in targets:
            targets.append(cid)
    raw_admin = (ADMIN_USERNAME or "@ethio_keno_play_26").strip()
    handle_target = raw_admin if raw_admin.startswith("@") else f"@{raw_admin}"
    if handle_target not in targets:
        targets.append(handle_target)
    return targets


STAKE_SELECT_DURATIONS: Dict[float, int] = {
    10.0: 45,
    20.0: 50,
    30.0: 55,
    50.0: 60,
    100.0: 70,
}


def get_select_duration_for_stake(bet_amount: float) -> int:
    return STAKE_SELECT_DURATIONS.get(float(bet_amount), SELECT_DURATION_SEC)


# ==============================================================================
# 75-BALL CARTELA GENERATOR (1-200)
# ==============================================================================
def generate_cartela_board(cartela_id: int) -> List[List[Optional[int]]]:
    rng = random.Random(cartela_id * 1009 + 77)
    cols = [
        rng.sample(range(1, 16), 5),
        rng.sample(range(16, 31), 5),
        rng.sample(range(31, 46), 5),
        rng.sample(range(46, 61), 5),
        rng.sample(range(61, 76), 5),
    ]
    cols[2][2] = None
    return [[cols[c][r] for c in range(5)] for r in range(5)]


CARTELAS: Dict[int, List[List[Optional[int]]]] = {
    cid: generate_cartela_board(cid) for cid in range(1, MAX_CARTELAS + 1)
}


def check_bingo_win(board: List[List[Optional[int]]], marked_set: set) -> Tuple[bool, List[Tuple[int, int]]]:
    def is_marked(r: int, c: int) -> bool:
        val = board[r][c]
        return val is None or val in marked_set

    for r in range(5):
        if all(is_marked(r, c) for c in range(5)):
            return True, [(r, c) for c in range(5)]
    for c in range(5):
        if all(is_marked(r, c) for r in range(5)):
            return True, [(r, c) for r in range(5)]
    if all(is_marked(i, i) for i in range(5)):
        return True, [(i, i) for i in range(5)]
    if all(is_marked(i, 4 - i) for i in range(5)):
        return True, [(i, 4 - i) for i in range(5)]
    corners = [(0, 0), (0, 4), (4, 0), (4, 4)]
    if all(is_marked(r, c) for r, c in corners):
        return True, corners
    cross = [(2, 0), (2, 1), (2, 2), (2, 3), (2, 4), (0, 2), (1, 2), (3, 2), (4, 2)]
    if all(is_marked(r, c) for r, c in cross):
        return True, cross
    return False, []


def format_call(num: int) -> str:
    if 1 <= num <= 15:
        return f"B-{num}"
    elif 16 <= num <= 30:
        return f"I-{num}"
    elif 31 <= num <= 45:
        return f"N-{num}"
    elif 46 <= num <= 60:
        return f"G-{num}"
    else:
        return f"O-{num}"


# ==============================================================================
# ACCOUNTS, REGISTRATION, REFERRALS, STRICT RECEIPT & QR CHECK
# ==============================================================================
PAYMENT_ACCOUNTS = {
    "CBE": {
        "bank": "CBE",
        "account_number": "1000682528641",
        "account_name": "Enyachew Amerga",
    },
    "Telebirr": {
        "bank": "Telebirr",
        "account_number": "0944123180",
        "account_name": "Enyachew",
    },
}

USERS: Dict[str, dict] = {
    "user_demo": {
        "user_id": "user_demo",
        "name": "Enyachew Amerga",
        "phone": "0944123180",
        "wallet_balance": 100.0,
        "started": True,
        "registered": True,
        "welcome_bonus_claimed": True,
        "invited_by": None,
        "referral_bonus_given": False,
        "invited_users": [],
        "history": [],
    },
}

VERIFIED_RECEIPTS: Dict[str, dict] = {}
USED_IMAGE_HASHES: Dict[str, dict] = {}
PENDING_DEPOSITS: List[dict] = []
WITHDRAW_REQUESTS: List[dict] = []
USER_DEPOSIT_ATTEMPTS: Dict[str, List[float]] = {}


def record_history(user_id: str, title: str, amount_delta: float, note: str = ""):
    u = USERS.get(user_id)
    if not u:
        return
    u.setdefault("history", []).append(
        {
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "title": title,
            "amount_delta": amount_delta,
            "note": note,
        }
    )


def make_bingo_room(bet_amount: float, round_index: int = 0) -> dict:
    rng = random.Random(int(bet_amount * 100) + round_index * 9973 + 13)
    pool = list(range(1, 76))
    rng.shuffle(pool)
    return {
        "bet_amount": bet_amount,
        "round_index": round_index,
        "mode": "automatic",
        "phase": "selecting",
        "taken_cartelas": {},
        "called_numbers": [],
        "remaining_pool": pool,
        "winners": [],
        "winners_paid": False,
        "total_pot": 0.0,
        "net_prize_pool": 0.0,
        "phase_started_at": time.time(),
        "draw_pool": pool,
    }


BINGO_ROOMS: Dict[float, dict] = {
    stake: make_bingo_room(stake, 0) for stake in BINGO_STAKES
}
BINGO_ACTIVE_BET = {"bet": 10.0}
CURRENT_LANG = {"code": "am"}


def get_current_bingo_room() -> dict:
    bet = BINGO_ACTIVE_BET["bet"]
    if bet not in BINGO_ROOMS:
        BINGO_ROOMS[bet] = make_bingo_room(bet, 0)
    return BINGO_ROOMS[bet]


def get_user(user_id: str, name: Optional[str] = None, username: Optional[str] = None) -> dict:
    if user_id not in USERS:
        USERS[user_id] = {
            "user_id": user_id,
            "name": name or "",
            "username": (username or "").lstrip("@").lower(),
            "phone": "",
            "wallet_balance": 0.0,
            "started": False,
            "registered": False,
            "welcome_bonus_claimed": False,
            "invited_by": None,
            "referral_bonus_given": False,
            "invited_users": [],
            "history": [],
        }
    else:
        if name:
            USERS[user_id]["name"] = name
        if username:
            USERS[user_id]["username"] = username.lstrip("@").lower()
    return USERS[user_id]


def find_user_by_phone_or_username(target: str) -> Optional[dict]:
    clean = (target or "").strip()
    if not clean:
        return None
    norm = clean.replace(" ", "").replace("-", "").lstrip("+")
    if norm.startswith("251") and len(norm) >= 12:
        local_09 = "0" + norm[3:]
    else:
        local_09 = norm
    uname_target = clean.lstrip("@").lower()
    if uname_target and not uname_target.isdigit():
        for u in USERS.values():
            u_uname = (u.get("username") or "").lstrip("@").lower()
            if u_uname and u_uname == uname_target:
                return u
    for u in USERS.values():
        uphone = (u.get("phone") or "").replace(" ", "").replace("-", "").lstrip("+")
        u_local = ("0" + uphone[3:]) if (uphone.startswith("251") and len(uphone) >= 12) else uphone
        if uphone and (uphone == norm or uphone == local_09 or u_local == norm or u_local == local_09):
            return u
    return None


def calculate_room_prize(room: dict) -> Tuple[float, float, int]:
    cartela_count = len(room["taken_cartelas"])
    bet = room["bet_amount"]
    gross_pool = round(cartela_count * bet, 2)
    if cartela_count == 0:
        return 0.0, 0.0, 0
    net_pool = round(gross_pool * (1.0 - COMMISSION_RATE), 2)
    return gross_pool, net_pool, cartela_count


def reset_room_for_round(room: dict, round_index: int):
    rng = random.Random(int(room["bet_amount"] * 100) + round_index * 9973 + 13)
    pool = list(range(1, 76))
    rng.shuffle(pool)
    room["round_index"] = round_index
    room["phase"] = "selecting"
    room["taken_cartelas"] = {}
    room["called_numbers"] = []
    room["remaining_pool"] = pool
    room["winners"] = []
    room["winners_paid"] = False
    room["total_pot"] = 0.0
    room["net_prize_pool"] = 0.0
    room["phase_started_at"] = time.time()
    room["draw_pool"] = pool


def _finalize_winners(room: dict, winning_entries: List[dict]):
    gross_pool, net_pool, _ = calculate_room_prize(room)
    room["total_pot"] = gross_pool
    room["net_prize_pool"] = net_pool
    if winning_entries and not room["winners_paid"]:
        share = round(net_pool / len(winning_entries), 2)
        win_call = format_call(room["called_numbers"][-1]) if room["called_numbers"] else "-"
        for entry in winning_entries:
            entry["prize_won"] = share
            entry["bet_amount"] = room["bet_amount"]
            entry["winning_call"] = win_call
            u = get_user(entry["user_id"], entry["user_name"])
            u["wallet_balance"] = round(u["wallet_balance"] + share, 2)
            record_history(
                entry["user_id"],
                f"ቢንጎ Win (#{entry['cartela_id']})",
                share,
                f"{room['bet_amount']} ETB",
            )
        room["winners"] = winning_entries
        room["winners_paid"] = True
    elif not winning_entries and not room["winners_paid"] and room["taken_cartelas"]:
        for cid, holder in room["taken_cartelas"].items():
            paid_bet = float(holder.get("paid_bet", room["bet_amount"]))
            u = get_user(holder["user_id"], holder["user_name"])
            u["wallet_balance"] = round(u["wallet_balance"] + paid_bet, 2)
            record_history(holder["user_id"], f"Refund (#{cid})", paid_bet, "No winner in 75 balls")
        room["winners_paid"] = True
    room["phase"] = "finished"
    room["finished_at"] = time.time()
    room["remaining_pool"] = []


def evaluate_auto_bingo(room: dict):
    called_set = set(room["called_numbers"])
    winning_entries = []
    for cid, holder in room["taken_cartelas"].items():
        won, line_coords = check_bingo_win(CARTELAS[cid], called_set)
        if won:
            winning_entries.append(
                {
                    "cartela_id": cid,
                    "user_id": holder["user_id"],
                    "user_name": holder["user_name"],
                    "line_coords": line_coords,
                    "board": CARTELAS[cid],
                }
            )
    if winning_entries or not room["remaining_pool"]:
        _finalize_winners(room, winning_entries)


ROOM_LOCK = threading.RLock()


def start_fresh_selection_round(room: dict, stake_amt: float, round_idx: Optional[int] = None):
    with ROOM_LOCK:
        sel_dur = get_select_duration_for_stake(stake_amt)
        next_idx = int(room.get("round_index", 0)) + 1 if round_idx is None else int(round_idx)
        reset_room_for_round(room, next_idx)
        room["phase"] = "selecting"
        room["select_duration"] = sel_dur
        room["seconds_left"] = int(sel_dur)
        room["phase_started_at"] = time.time()
        room["finished_at"] = None


def sync_all_rooms_to_clock() -> int:
    with ROOM_LOCK:
        now = time.time()
        active_bet = BINGO_ACTIVE_BET.get("bet", 10.0)
        active_seconds_left = 0
        for stake_amt, room in BINGO_ROOMS.items():
            sel_dur = int(get_select_duration_for_stake(stake_amt))
            room["select_duration"] = sel_dur
            if not room.get("phase_started_at"):
                room["phase_started_at"] = now
                room["phase"] = "selecting"
                room["seconds_left"] = sel_dur

            phase = room.get("phase", "selecting")
            elapsed = max(0.0, now - float(room["phase_started_at"]))

            if phase == "selecting":
                if elapsed >= float(sel_dur):
                    # Transition immediately from selecting -> drawing
                    room["phase"] = "drawing"
                    room["phase_started_at"] = now
                    room["seconds_left"] = 0
                    room["called_numbers"] = []
                    room["winners"] = []
                    room["winners_paid"] = False
                    cartela_sig = tuple(sorted(int(k) for k in room.get("taken_cartelas", {}).keys()))
                    seed_val = (
                        int(round(stake_amt * 1000))
                        + int(room.get("round_index", 1)) * 100003
                        + sum(c * 131 for c in cartela_sig)
                        + len(cartela_sig) * 7919
                        + int(now) % 997
                    )
                    rng = random.Random(seed_val)
                    pool = list(range(1, 76))
                    rng.shuffle(pool)
                    room["draw_pool"] = pool
                    # Draw ball #1 immediately on transition and check instant bingo
                    first_num = pool[0]
                    room["called_numbers"] = [first_num]
                    room["remaining_pool"] = pool[1:]
                    evaluate_auto_bingo(room)
                    if room.get("phase") == "finished":
                        room["phase_started_at"] = now
                else:
                    room["seconds_left"] = max(1, int(math.ceil(float(sel_dur) - elapsed)))

            elif phase == "drawing":
                room["seconds_left"] = 0
                pool = room.get("draw_pool")
                if not pool or len(pool) != 75:
                    cartela_sig = tuple(sorted(int(k) for k in room.get("taken_cartelas", {}).keys()))
                    seed_val = (
                        int(round(stake_amt * 1000))
                        + int(room.get("round_index", 1)) * 100003
                        + sum(c * 131 for c in cartela_sig)
                        + len(cartela_sig) * 7919
                    )
                    rng = random.Random(seed_val)
                    pool = list(range(1, 76))
                    rng.shuffle(pool)
                    room["draw_pool"] = pool

                target_draws = min(75, int(elapsed // DRAW_INTERVAL_SEC) + 1)
                current_count = len(room.get("called_numbers") or [])
                if target_draws > current_count:
                    called = list(room.get("called_numbers") or [])
                    for idx_ball in range(current_count, target_draws):
                        num = pool[idx_ball]
                        called.append(num)
                        called_set = set(called)
                        winning_entries = []
                        for cid, holder in room["taken_cartelas"].items():
                            won, line_coords = check_bingo_win(CARTELAS[cid], called_set)
                            if won:
                                winning_entries.append(
                                    {
                                        "cartela_id": cid,
                                        "user_id": holder["user_id"],
                                        "user_name": holder["user_name"],
                                        "line_coords": line_coords,
                                        "board": CARTELAS[cid],
                                    }
                                )
                        if winning_entries:
                            # STOP IMMEDIATELY ON THIS EXACT BALL! Do not draw any further balls.
                            room["called_numbers"] = called
                            room["remaining_pool"] = pool[idx_ball + 1 :]
                            _finalize_winners(room, winning_entries)
                            room["phase"] = "finished"
                            room["phase_started_at"] = now
                            room["finished_at"] = now
                            break
                    if room.get("phase") == "drawing":
                        room["called_numbers"] = called
                        room["remaining_pool"] = pool[target_draws:]
                        if target_draws >= 75:
                            _finalize_winners(room, [])
                            room["phase"] = "finished"
                            room["phase_started_at"] = now
                            room["finished_at"] = now

            else:
                # phase == "finished": show winner spotlight for WINNER_DISPLAY_SEC (6s), then immediately return to selecting
                room["seconds_left"] = 0
                if not room.get("winners_paid"):
                    _finalize_winners(room, room.get("winners") or [])
                if elapsed >= float(WINNER_DISPLAY_SEC):
                    next_idx = int(room.get("round_index", 0)) + 1
                    reset_room_for_round(room, next_idx)
                    room["phase"] = "selecting"
                    room["seconds_left"] = int(sel_dur)
                    room["phase_started_at"] = now
                    room["finished_at"] = None

            gross_pool, net_pool, _ = calculate_room_prize(room)
            room["total_pot"] = gross_pool
            room["net_prize_pool"] = net_pool
            if float(stake_amt) == float(active_bet):
                active_seconds_left = int(room.get("seconds_left") or 0)
        return active_seconds_left


# ==============================================================================
# STRICT ANTI-FRAUD DEPOSIT VERIFICATION ENGINE (CBE + TELEBIRR + DUPLICATE + ADMIN ALERT)
# ==============================================================================
BOT_TOKEN = os.environ.get("BOT_TOKEN", "9035872179:AAFgRGORn5ghA5iI6OfmvgjtN2YCYUZ45-g").strip()
WEBAPP_URL = (
    os.environ.get("WEBAPP_URL", "").strip()
    or os.environ.get("RENDER_EXTERNAL_URL", "").strip()
    or "https://ethio-keno-exlm.onrender.com"
).rstrip("/")


def _download_telegram_file_bytes(file_id: str, timeout_sec: float = 2.5) -> bytes:
    if not BOT_TOKEN or not file_id:
        return b""
    for _ in range(2):
        try:
            info_url = f"https://api.telegram.org/bot{BOT_TOKEN}/getFile?file_id={urllib.parse.quote(file_id)}"
            with urllib.request.urlopen(info_url, timeout=timeout_sec) as resp:
                info_data = json.loads(resp.read().decode("utf-8"))
            if not (isinstance(info_data, dict) and info_data.get("ok")):
                continue
            file_path = ((info_data.get("result") or {}).get("file_path") or "").strip()
            if not file_path:
                continue
            dl_url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}"
            with urllib.request.urlopen(dl_url, timeout=timeout_sec) as fresp:
                data = fresp.read() or b""
                if len(data) > 100:
                    return data
        except Exception:
            time.sleep(0.1)
    return b""


def _compute_perceptual_hash(img_bytes: bytes) -> str:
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


def _scan_qr_from_image_bytes(img_bytes: bytes) -> str:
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


def _inspect_screenshot_authenticity(img_bytes: bytes) -> Tuple[bool, str, str]:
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
        # Even if PIL raises an error on unusual encoding, allow QR/live check or admin review instead of false fraud strike
        return True, "PARTIAL", ""


def _is_valid_real_tx_id(tx_id: str, bank: str) -> Tuple[bool, str]:
    tok = re.sub(r"[^A-Z0-9]", "", (tx_id or "").upper())
    if not tok:
        return False, "የTransaction ID / FT ቁጥር አልተገኘም።"
    # Reject 18-digit or all-numeric fake numbers (e.g. 18 random digits)
    if tok.isdigit():
        return False, "ቁጥር ብቻ (ለምሳሌ 18 አሃዝ ቁጥር) ትክክለኛ የFT / Transaction ID አይደለም።"
    if len(tok) > 16:
        return False, "የTransaction ID ርዝመት ከመጠን በላይ ነው (የተሳሳተ/የውሸት ቁጥር)።"
    if bank == "CBE":
        # Real CBE reference numbers start with FT followed by 8 to 14 alphanumeric characters (mixed letters & digits)
        if not re.fullmatch(r"FT[A-Z0-9]{8,14}", tok):
            return False, "የCBE ትክክለኛ FT ቁጥር 'FT' ብሎ ይጀምራል (ከ10 እስከ 16 ፊደልና ቁጥር ያለው)።"
        has_letter = any(ch.isalpha() for ch in tok[2:])
        has_digit = any(ch.isdigit() for ch in tok[2:])
        if not (has_letter and has_digit):
            return False, "የFT ቁጥር ፊደል እና ቁጥር የተቀላቀለበት ትክክለኛ መለያ መሆን አለበት።"
        # Reject repeated or sequential fake patterns like FT1111111111 or FT1234567890
        body = tok[2:]
        if len(set(body)) <= 2 or body in ("1234567890", "0123456789", "ABCDEFGH1234", "12345678"):
            return False, "የውሸት ወይም ተደጋጋሚ የFT ቁጥር ተቀባይነት የለውም።"
        return True, tok
    # Telebirr transaction IDs are alphanumeric (typically 10-14 chars with letters and digits)
    if not re.fullmatch(r"[A-Z0-9]{8,16}", tok):
        return False, "የቴሌብር Transaction ID ቅርጸት ትክክል አይደለም።"
    has_letter = any(ch.isalpha() for ch in tok)
    has_digit = any(ch.isdigit() for ch in tok)
    if not (has_letter and has_digit):
        return False, "የቴሌብር Transaction ID ፊደልና ቁጥር ያለው መሆን አለበት።"
    if len(set(tok)) <= 2 or tok in ("1234567890", "0123456789"):
        return False, "የውሸት ወይም ተደጋጋሚ Transaction ID ተቀባይነት የለውም።"
    return True, tok


def _extract_transaction_id(raw_text: str, bank: str) -> str:
    txt = (raw_text or "").strip()
    if not txt:
        return ""
    up = txt.upper()
    # If user typed a standalone 17-18+ digit fake number, return it so strict validator rejects it cleanly
    standalone_long_digits = re.findall(r"\b\d{17,22}\b", up)
    if standalone_long_digits:
        return standalone_long_digits[0]
    ft_matches = re.findall(r"\bFT[A-Z0-9]{8,14}\b", up)
    if ft_matches:
        return ft_matches[0]
    ft_loose = re.findall(r"FT[\s:_-]*([A-Z0-9]{8,14})", up)
    if ft_loose:
        clean_ft = "FT" + re.sub(r"[^A-Z0-9]", "", ft_loose[0])
        if 10 <= len(clean_ft) <= 16:
            return clean_ft
    url_id = re.search(r"(?:receipt|id|trx|txnid|ref)[=/:\s]+([A-Z0-9]{8,16})", txt, re.IGNORECASE)
    if url_id:
        return url_id.group(1).upper()
    tb_matches = re.findall(r"\b[A-Z0-9]{8,16}\b", up)
    for tok in tb_matches:
        if any(c.isalpha() for c in tok) and any(c.isdigit() for c in tok):
            if not tok.startswith("1000") and not tok.startswith("09"):
                return tok
    # If user sent a single token like FT... or fake code
    stripped_tok = re.sub(r"[^A-Z0-9]", "", up)
    if 8 <= len(stripped_tok) <= 22:
        return stripped_tok
    return ""


def _extract_receipt_url(raw_text: str) -> str:
    m = re.search(r"https?://\S+", raw_text or "")
    if not m:
        return ""
    return m.group(0).strip().rstrip('.,;"\'<>')


def _notify_admin_fraud_attempt(
    user_id: str,
    bank: str,
    amount: float,
    reason: str,
    raw_text: str = "",
    tx_id: str = "",
    receipt_url: str = "",
    tg_photo_fid: str = "",
    strike_count: int = 0,
    banned: bool = False,
):
    u = get_user(user_id)
    uname = f"@{u['username']}" if u.get("username") else "N/A"
    phone = u.get("phone") or "N/A"
    status_line = "🚫 REMOVED / BANNED FROM BOT (>3 strikes)" if banned else f"⚠️ Fraud Strike: {strike_count}/3 (Max 3 allowed)"
    alert_text = (
        f"🚨 FRAUD / DUPLICATE / REJECTED DEPOSIT ALERT\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 Player: {u.get('name') or user_id} ({uname})\n"
        f"🆔 User ID: {user_id}\n"
        f"📞 Phone: {phone}\n"
        f"🛡️ Status: {status_line}\n"
        f"🏦 Bank: {bank} | 💰 Amount: {amount:.2f} ETB\n"
        f"🧾 TX ID: {tx_id or 'N/A'}\n"
        f"🔗 Link: {receipt_url or 'N/A'}\n"
        f"📝 Details: {(raw_text or 'Text / Invalid Proof')[:220]}\n"
        f"⚠️ Reason: {reason}\n"
        f"🕒 Time: {time.strftime('%Y-%m-%d %H:%M:%S')}"
    )
    _notify_admins_message(alert_text, photo_file_id=tg_photo_fid)


def _check_amount_and_owner_in_text(text_blob: str, bank: str, expected_amount: float) -> Tuple[bool, str]:
    acct_info = PAYMENT_ACCOUNTS[bank]
    expected_acct = acct_info["account_number"]
    owner_tokens = [t.lower() for t in acct_info["account_name"].split() if len(t) >= 3]
    low = (text_blob or "").lower()
    acct_or_name_ok = (expected_acct in text_blob) or (
        expected_acct[-4:] in text_blob and any(tok in low for tok in owner_tokens)
    ) or any(tok in low for tok in owner_tokens)
    if not acct_or_name_ok:
        return False, f"የተቀባዩ ስም ወይም አካውንት ({acct_info['account_name']} / {expected_acct}) በደረሰኙ ላይ አልተረጋገጠም።"
    amt_candidates = [
        f"{expected_amount:.2f}",
        f"{expected_amount:,.2f}",
        f"{int(expected_amount)}.00" if expected_amount.is_integer() else "",
        f"{int(expected_amount)} etb" if expected_amount.is_integer() else "",
        f"etb {expected_amount:.2f}",
        f"etb {int(expected_amount)}" if expected_amount.is_integer() else "",
        f"{expected_amount:g} etb",
    ]
    if not any(a and a in low for a in amt_candidates):
        return False, f"የክፍያ መጠኑ ከ{expected_amount:.2f} ETB ጋር አይመሳሰልም።"
    return True, "OK"


def _query_bank_receipt_endpoints(bank: str, tx_valid: str, receipt_url: str = "") -> Tuple[bool, str, str]:
    import ssl

    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    urls_to_try = []
    if receipt_url:
        urls_to_try.append(receipt_url)
    if bank == "CBE" and tx_valid:
        urls_to_try.extend([
            f"https://apps.cbe.com.et:100/?id={urllib.parse.quote(tx_valid)}",
            f"https://apps.cbe.com.et/?id={urllib.parse.quote(tx_valid)}",
            f"https://www.cbe.com.et/?id={urllib.parse.quote(tx_valid)}",
        ])
    elif bank == "Telebirr" and tx_valid:
        urls_to_try.extend([
            f"https://transactioninfo.ethiotelecom.et/receipt/{urllib.parse.quote(tx_valid)}",
            f"https://transactioninfo.ethiotelecom.et/receipt/{urllib.parse.quote(tx_valid)}/",
        ])

    headers_list = [
        {
            "User-Agent": "Mozilla/5.0 (Linux; Android 13; SM-G998B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,am;q=0.8",
        },
        {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept": "*/*",
        },
    ]

    last_err = "No response from bank portal"
    for u in urls_to_try:
        for hdrs in headers_list:
            for _ in range(2):
                try:
                    req = urllib.request.Request(u, headers=hdrs)
                    with urllib.request.urlopen(req, timeout=8.0, context=ctx) as resp:
                        raw_bytes = resp.read(262144)
                        content_type = (resp.headers.get("Content-Type") or "").lower()
                        # If PDF is returned by CBE receipt endpoint, extract text cleanly
                        if b"%PDF" in raw_bytes[:16] or "pdf" in content_type:
                            pdf_txt = _extract_text_from_pdf_bytes(raw_bytes)
                            if len(pdf_txt.strip()) >= 25:
                                return True, pdf_txt, u
                        html_body = raw_bytes.decode("utf-8", errors="ignore")
                        clean_page = re.sub(r"<script[^>]*>.*?</script>", " ", html_body, flags=re.DOTALL | re.IGNORECASE)
                        clean_page = re.sub(r"<style[^>]*>.*?</style>", " ", clean_page, flags=re.DOTALL | re.IGNORECASE)
                        clean_page = re.sub(r"<[^>]+>", " ", clean_page)
                        clean_page = re.sub(r"\s+", " ", clean_page).strip()
                        if len(clean_page) >= 35:
                            return True, clean_page, u
                except Exception as exc:
                    last_err = str(exc)
                    time.sleep(0.35)
    return False, "", last_err


def _extract_text_from_pdf_bytes(pdf_bytes: bytes) -> str:
    if not pdf_bytes:
        return ""
    try:
        import pypdf

        reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
        pages = [p.extract_text() or "" for p in reader.pages]
        joined = " ".join(pages)
        if len(joined.strip()) >= 20:
            return joined
    except Exception:
        pass
    # Fallback regex text extraction from PDF content streams
    streams = re.findall(rb"\(([^()\\]{2,120})\)", pdf_bytes)
    parts = []
    for s in streams:
        try:
            parts.append(s.decode("latin-1", errors="ignore"))
        except Exception:
            pass
    return " ".join(parts)


def _fetch_and_verify_bank_receipt_live(
    bank: str,
    receipt_url: str,
    tx_id: str,
    expected_amount: float,
    combined_context: str = "",
) -> Tuple[str, str]:
    acct_info = PAYMENT_ACCOUNTS[bank]
    expected_acct = acct_info["account_number"]
    expected_owner_tokens = [t.lower() for t in acct_info["account_name"].split() if len(t) >= 3]
    today_iso = time.strftime("%Y-%m-%d")
    today_slash = time.strftime("%d/%m/%Y")
    today_alt = time.strftime("%d-%m-%Y")
    today_mon = time.strftime("%b %d, %Y").lower()

    tx_valid, tx_reason = _is_valid_real_tx_id(tx_id, bank)
    if tx_id and not tx_valid:
        return "REJECTED", tx_reason

    target_url = receipt_url
    if not target_url and bank == "CBE" and tx_valid:
        target_url = f"https://apps.cbe.com.et:100/?id={urllib.parse.quote(tx_valid)}"
    elif not target_url and bank == "Telebirr" and tx_valid:
        target_url = f"https://transactioninfo.ethiotelecom.et/receipt/{urllib.parse.quote(tx_valid)}"
    if not target_url:
        return "REJECTED", "ትክክለኛ የFT / Transaction ID ወይም የባንክ ደረሰኝ ሊንክ አልተገኘም።"

    url_low = target_url.lower()
    if bank == "CBE" and ("ethiotelecom" in url_low or "telebirr" in url_low):
        return "REJECTED", "የንግድ ባንክ (CBE) መርጠው የቴሌብር ደረሰኝ መላክ አይቻልም።"
    if bank == "Telebirr" and ("cbe.com.et" in url_low or "combanketh" in url_low):
        return "REJECTED", "ቴሌብር መርጠው የንግድ ባንክ (CBE) ደረሰኝ መላክ አይቻልም።"

    # Strict pre-check if user pasted SMS text: if SMS explicitly shows another recipient or wrong amount, reject immediately
    if combined_context and len(combined_context.strip()) > len(tx_valid or "") + 10:
        ctx_ok, ctx_err = _check_amount_and_owner_in_text(combined_context, bank, expected_amount)
        if not ctx_ok:
            return "REJECTED", f"ደረሰኙ የእርስዎ አካውንት ({acct_info['account_name']} / {expected_acct}) ወይም የ{expected_amount:.2f} ETB ክፍያ አይደለም ({ctx_err})።"

    # Give live bank lookup enough time (up to ~35s) to query CBE / Telebirr transaction check directly
    ok_fetch, clean_page, fetch_detail = _query_bank_receipt_endpoints(bank, tx_valid, receipt_url)
    if not ok_fetch:
        return "REJECTED", f"በ{bank} Transaction Check ሲስተም ላይ '{tx_valid}' የተባለ ደረሰኝ ማረጋገጥ አልተቻለም ({fetch_detail})።"

    page_low = clean_page.lower()
    if len(clean_page) < 35 or "not found" in page_low or "invalid" in page_low or "no record" in page_low or "failed" in page_low:
        return "REJECTED", f"በ{bank} ሲስተም ላይ '{tx_valid}' የተባለ ትክክለኛ የክፍያ ደረሰኝ አልተገኘም።"

    # Must match YOUR account number or account holder name on the official bank receipt
    acct_ok = (expected_acct in clean_page) or (
        expected_acct[-4:] in clean_page and any(tok in page_low for tok in expected_owner_tokens)
    )
    if not acct_ok:
        return "REJECTED", f"ይህ የFT / Transaction ID ({tx_valid}) የተላከው ወደ {acct_info['account_name']} ({expected_acct}) አይደለም (ለሌላ ሰው የተላከ ወይም የማይመለከት ቁጥር ነው)።"

    date_ok = any(d in page_low for d in (today_iso, today_slash, today_alt, today_mon))
    if not date_ok:
        return "REJECTED", f"የደረሰኙ ቀን የዛሬ ({today_iso}) አይደለም። የቆየ ደረሰኝ አይሰራም።"

    amt_candidates = [
        f"{expected_amount:.2f}",
        f"{expected_amount:,.2f}",
        f"{int(expected_amount)} ETB".lower() if expected_amount.is_integer() else "",
        f"ETB {expected_amount:.2f}".lower(),
        f"ETB {int(expected_amount)}".lower() if expected_amount.is_integer() else "",
    ]
    amt_ok = any(a and a in page_low for a in amt_candidates)
    if not amt_ok:
        return "REJECTED", f"በባንክ ደረሰኙ ላይ ያለው የብር መጠን ከ{expected_amount:.2f} ETB ጋር አይመሳሰልም።"

    page_tx = _extract_transaction_id(clean_page, bank) or tx_valid
    page_ok, _ = _is_valid_real_tx_id(page_tx, bank)
    if not page_ok:
        return "REJECTED", "የተገኘው Transaction ID ትክክለኛ አይደለም።"
    return "VERIFIED", page_tx


def _flag_fraud(
    user_id: str,
    bank: str,
    amount: float,
    customer_msg: str,
    admin_reason: str,
    raw_text: str = "",
    tx_id: str = "",
    receipt_url: str = "",
    tg_photo_fid: str = "",
) -> Tuple[str, str, dict]:
    strikes, banned = _db_record_fraud_strike(user_id, admin_reason or customer_msg)
    if banned:
        _notify_admin_fraud_attempt(
            user_id=user_id,
            bank=bank,
            amount=amount,
            reason=admin_reason or customer_msg,
            raw_text=raw_text,
            tx_id=tx_id,
            receipt_url=receipt_url,
            tg_photo_fid=tg_photo_fid,
            strike_count=strikes,
            banned=banned,
        )
        return (
            "REJECTED",
            f"🚫 በተደጋጋሚ የተሳሳተ ደረሰኝ በማቅረብዎ ከቦቱ ተወግደዋል። ድጋፍ ለማግኘት {ADMIN_USERNAME} ያነጋግሩ።",
            {"banned": True, "strikes": strikes},
        )
    return (
        "REJECTED",
        f"❌ {customer_msg} (ትክክል ካልሆነ ወይም ችግር ካለ {ADMIN_USERNAME} ያነጋግሩ)",
        {"banned": False, "strikes": strikes},
    )


def verify_deposit_strict(
    user_id: str,
    bank: str,
    receipt_text: str,
    raw_img_bytes: bytes,
    screenshot_name: str,
    amount: float,
    tg_photo_fid: str = "",
) -> Tuple[str, str, dict]:
    _, already_banned = _db_get_fraud_status(user_id)
    if already_banned:
        return (
            "REJECTED",
            f"🚫 በተደጋጋሚ ማጭበርበር/ስህተት ሙከራ ስላደረጉ ከቦቱ ተወግደዋል። {ADMIN_USERNAME} ያነጋግሩ።",
            {"banned": True},
        )

    now = time.time()
    attempts = [t for t in USER_DEPOSIT_ATTEMPTS.get(user_id, []) if (now - t) < 300]
    if len(attempts) >= 6:
        return _flag_fraud(
            user_id, bank, amount,
            "በአጭር ጊዜ ውስጥ ብዙ ሙከራ አድርገዋል፤ እባክዎ ትንሽ ቆይተው ይሞክሩ።",
            "Rate limit exceeded (>6 attempts in 5 min)",
            receipt_text, tg_photo_fid=tg_photo_fid,
        )
    attempts.append(now)
    USER_DEPOSIT_ATTEMPTS[user_id] = attempts

    if bank not in PAYMENT_ACCOUNTS:
        return _flag_fraud(user_id, bank, amount, "የተሳሳተ የባንክ ምርጫ።", "Invalid bank selection", receipt_text, tg_photo_fid=tg_photo_fid)

    if amount < MIN_DEPOSIT_ETB:
        return ("REJECTED", f"ዝቅተኛው የተቀማጭ ገንዘብ {int(MIN_DEPOSIT_ETB)} ETB ነው።", {})

    raw_text = (receipt_text or "").strip()
    raw_lower = raw_text.lower()
    has_image = bool(raw_img_bytes)

    if not raw_text and not has_image:
        return _flag_fraud(
            user_id, bank, amount,
            "ባዶ ወይም ያልተሟላ የክፍያ መረጃ ተልኳል። የCBE ወይም የቴሌብር ሊንክ/Transaction ID ወይም ስክሪንሾት ይላኩ።",
            "Empty deposit submission",
            raw_text, tg_photo_fid=tg_photo_fid,
        )

    # Cross-bank mismatch check (CBE vs Telebirr)
    if bank == "CBE":
        if any(k in raw_lower for k in ("telebirr", "ethiotelecom", "0944123180")):
            return _flag_fraud(
                user_id, bank, amount,
                "CBE መርጠው የቴሌብር ደረሰኝ/ሊንክ ልከዋል። እባክዎ የCBE ደረሰኝ ወይም Transaction ID (FT...) ይላኩ።",
                "Cross-bank mismatch: CBE selected with Telebirr proof",
                raw_text, receipt_url=_extract_receipt_url(raw_text), tg_photo_fid=tg_photo_fid,
            )
    elif bank == "Telebirr":
        if any(k in raw_lower for k in ("cbe", "commercial bank", "1000682528641", "combanketh")):
            return _flag_fraud(
                user_id, bank, amount,
                "ቴሌብር መርጠው የCBE ደረሰኝ/ሊንክ ልከዋል። እባክዎ የቴሌብር ደረሰኝ ወይም Transaction ID ይላኩ።",
                "Cross-bank mismatch: Telebirr selected with CBE proof",
                raw_text, receipt_url=_extract_receipt_url(raw_text), tg_photo_fid=tg_photo_fid,
            )

    if any(w in raw_lower for w in ("yesterday", "ትላንት", "ትናንት", "fake", "photoshop", "edited")):
        return _flag_fraud(
            user_id, bank, amount,
            "የቆየ ወይም የተቀየረ/ፎቶሾፕ ደረሰኝ ተቀባይነት የለውም። የዛሬውን ትክክለኛ ደረሰኝ ይላኩ።",
            "Suspicious/edited/old receipt keyword detected",
            raw_text, receipt_url=_extract_receipt_url(raw_text), tg_photo_fid=tg_photo_fid,
        )

    sha_hex = ""
    phash_hex = ""
    decoded_qr = ""
    ocr_text = ""
    if has_image:
        img_ok, img_reason, ocr_text = _inspect_screenshot_authenticity(raw_img_bytes)
        if not img_ok:
            return _flag_fraud(
                user_id, bank, amount,
                img_reason,
                f"Screenshot check failed: {img_reason}",
                raw_text, tg_photo_fid=tg_photo_fid,
            )
        sha_hex = hashlib.sha256(raw_img_bytes).hexdigest()
        phash_hex = _compute_perceptual_hash(raw_img_bytes)
        dup_proof = _db_find_similar_image(sha_hex, phash_hex, max_hamming=6)
        if dup_proof or sha_hex in USED_IMAGE_HASHES:
            dup_ref = dup_proof or "USED"
            return _flag_fraud(
                user_id, bank, amount,
                f"ይህ ስክሪንሾት ቀደም ሲል ጥቅም ላይ ውሏል (Duplicate — Ref: {dup_ref})። በድጋሚ መጠቀም አይቻልም።",
                f"Duplicate screenshot in DB (Ref: {dup_ref})",
                raw_text, tx_id=dup_ref, tg_photo_fid=tg_photo_fid,
            )
        decoded_qr = _scan_qr_from_image_bytes(raw_img_bytes)
        if decoded_qr:
            qr_low = decoded_qr.lower()
            if bank == "CBE" and ("telebirr" in qr_low or "ethiotelecom" in qr_low):
                return _flag_fraud(
                    user_id, bank, amount,
                    "ስክሪንሾቱ ላይ ያለው QR ኮድ የቴሌብር ነው፤ የመረጡት ግን CBE ነው።",
                    "QR code bank mismatch (Telebirr QR under CBE)",
                    raw_text, receipt_url=_extract_receipt_url(decoded_qr), tg_photo_fid=tg_photo_fid,
                )
            if bank == "Telebirr" and ("cbe" in qr_low or "combanketh" in qr_low):
                return _flag_fraud(
                    user_id, bank, amount,
                    "ስክሪንሾቱ ላይ ያለው QR ኮድ የCBE ነው፤ የመረጡት ግን ቴሌብር ነው።",
                    "QR code bank mismatch (CBE QR under Telebirr)",
                    raw_text, receipt_url=_extract_receipt_url(decoded_qr), tg_photo_fid=tg_photo_fid,
                )

    combined_text = " | ".join(x for x in [decoded_qr, ocr_text, raw_text] if x)
    receipt_url = _extract_receipt_url(combined_text)
    tx_id = _extract_transaction_id(combined_text, bank)

    # Check Database & in-memory ledger for already-used Transaction ID / link
    if tx_id:
        if _db_is_receipt_used(tx_id) or tx_id in VERIFIED_RECEIPTS:
            return _flag_fraud(
                user_id, bank, amount,
                f"ይህ Transaction ID ({tx_id}) ቀደም ሲል በዳታቤዝ ተመዝግቦ ጥቅም ላይ ውሏል (Duplicate)።",
                f"Duplicate Transaction ID in DB: {tx_id}",
                raw_text, tx_id=tx_id, receipt_url=receipt_url, tg_photo_fid=tg_photo_fid,
            )
    if receipt_url:
        url_key = hashlib.sha256(receipt_url.encode("utf-8")).hexdigest()[:20].upper()
        url_proof_key = f"URL_{url_key}"
        if _db_is_receipt_used(url_proof_key) or _db_is_receipt_used(receipt_url):
            return _flag_fraud(
                user_id, bank, amount,
                "ይህ የደረሰኝ ሊንክ ቀደም ሲል በዳታቤዝ ተመዝግቦ ጥቅም ላይ ውሏል (Duplicate Link)።",
                f"Duplicate receipt link in DB: {receipt_url}",
                raw_text, tx_id=tx_id, receipt_url=receipt_url, tg_photo_fid=tg_photo_fid,
            )

    meta = {
        "tx_id": tx_id,
        "qr_data": decoded_qr,
        "receipt_url": receipt_url,
        "sha_hex": sha_hex,
        "phash_hex": phash_hex,
    }

    if tx_id or receipt_url:
        status, info = _fetch_and_verify_bank_receipt_live(bank, receipt_url, tx_id, amount, combined_context=combined_text)
        if status == "REJECTED":
            return _flag_fraud(
                user_id, bank, amount,
                info,
                f"Bank/TX verification rejected: {info}",
                raw_text, tx_id=tx_id, receipt_url=receipt_url, tg_photo_fid=tg_photo_fid,
            )
        if status == "VERIFIED":
            final_tx = info.upper()
            if _db_is_receipt_used(final_tx) or final_tx in VERIFIED_RECEIPTS:
                return _flag_fraud(
                    user_id, bank, amount,
                    f"ይህ Transaction ID ({final_tx}) ቀደም ሲል በዳታቤዝ ተመዝግቧል (Duplicate)።",
                    f"Duplicate verified Transaction ID: {final_tx}",
                    raw_text, tx_id=final_tx, receipt_url=receipt_url, tg_photo_fid=tg_photo_fid,
                )
            meta["tx_id"] = final_tx
            return "VERIFIED", final_tx, meta
        return "PENDING", info, meta

    return _flag_fraud(
        user_id, bank, amount,
        "የደረሰዎትን የባንክ SMS ጽሁፍ ሙሉውን Copy አድርገው ይላኩ ወይም ትክክለኛ የFT / Transaction ID ያስገቡ።",
        "Missing valid SMS / FT / Transaction ID",
        raw_text, tg_photo_fid=tg_photo_fid,
    )


# ==============================================================================
# MINI-APP HTML / CSS / JS TEMPLATE
# ==============================================================================
HTML_TEMPLATE = """
<!DOCTYPE html>
<html lang="am">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Ethio-bingo Mini App</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root {
--bg: #d9e6dc;
--chat-bg: #c8decb;
--white: #ffffff;
--soft: #f4f7f5;
--border: #cbd5e1;
--ink: #0f172a;
--muted: #475569;
--green: #0f766e;
--green-dark: #115e59;
--blue: #2481cc;
--bingo-red: #ff002b;
--bingo-purple: #9333ea;
}
* { box-sizing: border-box; font-family: "Noto Sans Ethiopic", system-ui, -apple-system, sans-serif; }
body { margin: 0; background: var(--bg); color: var(--ink); min-height: 100vh; }
.top-sel { background: var(--soft); color: var(--ink); border: 1px solid var(--border); border-radius: 8px; padding: 4px 7px; font-size: 12px; font-weight: 800; }
.stats-grid { display: grid; grid-template-columns: repeat(4, 1fr); gap: 6px; margin-bottom: 8px; }
.stat-card { background: var(--white); border: 1px solid var(--border); border-radius: 10px; padding: 7px 4px; text-align: center; }
.stat-lbl { font-size: 10px; color: var(--muted); font-weight: 800; }
.stat-val { font-size: 12px; color: var(--ink); font-weight: 900; margin-top: 2px; }
.stat-sel { width: 100%; margin-top: 2px; background: var(--soft); color: var(--ink); border: 1px solid var(--border); border-radius: 6px; font-size: 11px; font-weight: 900; padding: 2px; }
.card-box { background: var(--white); border: 1px solid var(--border); border-radius: 12px; padding: 10px; margin-bottom: 10px; }
.card-hdr { display: flex; justify-content: space-between; align-items: center; font-size: 13px; font-weight: 900; margin-bottom: 8px; gap: 6px; }
.jump-input { width: 82px; background: var(--soft); color: var(--ink); border: 1px solid var(--border); border-radius: 7px; padding: 3px 6px; font-size: 11px; font-weight: 800; }
.cartela-grid { display: grid; grid-template-columns: repeat(5, 1fr); gap: 6px; max-height: 620px; overflow-y: auto; padding-right: 2px; }
.c-btn { background: var(--soft); color: var(--ink); border: 1px solid var(--border); border-radius: 999px; padding: 8px 2px; font-size: 12px; font-weight: 800; cursor: pointer; }
.c-btn.mine { background: var(--green); color: #ffffff; border-color: var(--green); }
.c-btn.taken { background: #e2e8f0; color: #94a3b8; border-color: #cbd5e1; text-decoration: line-through; cursor: not-allowed; }
.sec-title { font-size: 13px; font-weight: 900; margin: 0 0 6px 0; color: var(--ink); }
.live-split { display: grid; grid-template-columns: 1.12fr 1fr; gap: 6px; align-items: start; margin-bottom: 10px; }
.master-card, .board-card { background: var(--white); border: 1px solid var(--border); border-radius: 10px; padding: 6px; }
.master-5col { display: grid; grid-template-columns: repeat(5, 1fr); gap: 2px; }
.m-hdr { text-align: center; font-weight: 900; font-size: 10px; padding: 2px 0; border-radius: 4px; color: #ffffff; }
.m-hdr.b { background: #2563eb; } .m-hdr.i { background: #dc2626; } .m-hdr.n { background: #475569; } .m-hdr.g { background: #16a34a; } .m-hdr.o { background: #d97706; }
.master-card { opacity: 1; }
.m-cell { text-align: center; font-size: 10px; font-weight: 800; padding: 3px 1px; border-radius: 4px; background: #ffffff; border: 1px solid #cbd5e1; color: #0f172a; opacity: 1; transition: all 0.15s ease; }
.m-cell.called { background: #16a34a; border-color: #15803d; color: #ffffff; font-weight: 900; opacity: 1; }
.m-cell.latest { background: #15803d; border: 2px solid #facc15; color: #ffffff; font-weight: 900; opacity: 1; box-shadow: 0 0 8px rgba(22, 163, 74, 0.7); }
.board-label { font-size: 11px; font-weight: 900; margin-bottom: 4px; color: var(--ink); display: flex; justify-content: space-between; align-items: center; }
.board-5x5 { display: grid; grid-template-columns: repeat(5, 1fr); gap: 2px; width: 100%; }
.b-hdr { text-align: center; font-weight: 900; font-size: 9px; padding: 2px 0; border-radius: 4px; color: #ffffff; }
.b-hdr.b { background: #2563eb; } .b-hdr.i { background: #dc2626; } .b-hdr.n { background: #475569; } .b-hdr.g { background: #16a34a; } .b-hdr.o { background: #d97706; }
.b-cell { background: #f8fafc; border: 1px solid #cbd5e1; border-radius: 4px; aspect-ratio: 1 / 1; display: flex; align-items: center; justify-content: center; font-size: 10px; font-weight: 700; color: #64748b; opacity: 0.55; line-height: 1; padding: 0; overflow: hidden; transition: all 0.2s ease; }
.b-cell.free, .b-cell.marked { background: #16a34a; border-color: #052e16; color: #ffffff; font-weight: 900; opacity: 1; box-shadow: 0 0 8px rgba(22, 163, 74, 0.55); }
.b-cell.bingo-hot { background: linear-gradient(135deg, #ff002b, #9333ea) !important; border: 2px solid #450a0a !important; color: #ffffff !important; font-weight: 900 !important; opacity: 1 !important; animation: bingoPulseVivid 0.9s infinite; z-index: 2; }
@keyframes bingoPulseVivid {
0%, 100% { transform: scale(1.06); box-shadow: 0 0 14px rgba(255, 0, 43, 0.98), 0 0 24px rgba(147, 51, 234, 0.85); }
50% { transform: scale(1.13); box-shadow: 0 0 20px rgba(255, 0, 43, 1), 0 0 32px rgba(147, 51, 234, 1); }
}
.b-cell.win-line { background: linear-gradient(135deg, #ff002b, #9333ea) !important; border: 2px solid #450a0a !important; color: #ffffff !important; font-weight: 900 !important; opacity: 1 !important; animation: bingoPulseVivid 0.9s infinite; z-index: 2; }
.winner-item-box .b-cell { border-radius: 50%; border: 1.5px solid #cbd5e1; background: #f8fafc; color: #94a3b8; opacity: 0.28; }
.winner-item-box .b-cell.marked { background: #bbf7d0; border-color: #86efac; color: #166534; opacity: 0.34; font-weight: 700; }
.winner-item-box { background: #fdf2f8; border: 3px solid #16a34a; border-radius: 12px; padding: 7px; text-align: center; box-shadow: 0 0 18px rgba(22, 163, 74, 0.35); }
.winner-item-box .b-cell.win-line { background: linear-gradient(135deg, #22c55e, #15803d) !important; border: 2px solid #052e16 !important; color: #ffffff !important; font-weight: 900 !important; opacity: 1 !important; animation: bingoPulseVivid 0.9s infinite; box-shadow: 0 0 14px rgba(22, 163, 74, 0.95) !important; }
.winner-item-box .b-cell.free { background: linear-gradient(135deg, #fde047, #f59e0b) !important; border: 2px solid #b45309 !important; color: #451a03 !important; font-weight: 900 !important; opacity: 1 !important; box-shadow: 0 0 14px rgba(245, 158, 11, 0.95) !important; }
.winner-cartela-foot { margin-top: 6px; font-size: 12px; font-weight: 900; color: #ffffff; background: linear-gradient(135deg, #ff002b, #9333ea); padding: 4px 10px; border-radius: 999px; display: inline-block; box-shadow: 0 0 12px rgba(255, 0, 43, 0.7); }
.call-banner { display: flex; align-items: center; justify-content: space-between; background: var(--white); border: 1px solid var(--border); border-radius: 9px; padding: 7px 10px; margin-bottom: 8px; }
.current-call { font-size: 20px; font-weight: 900; color: var(--blue); }
.voice-btn { background: var(--soft); color: var(--ink); border: 1px solid var(--border); border-radius: 8px; padding: 5px 9px; font-size: 11px; font-weight: 800; cursor: pointer; }
.voice-btn.on { background: #ecfdf5; border-color: var(--green); color: var(--green-dark); }
.winner-spotlight-overlay { position: fixed; inset: 0; background: rgba(15, 23, 42, 0.9); display: none; align-items: center; justify-content: center; padding: 12px; z-index: 95; }
.winner-spotlight-overlay.open { display: flex; }
.winner-spotlight-card { background: #ffffff; border: 3px solid #ff002b; border-radius: 18px; padding: 12px; width: 100%; max-width: 420px; max-height: 92vh; overflow-y: auto; text-align: center; box-shadow: 0 0 32px rgba(255, 0, 43, 0.65), 0 0 50px rgba(147, 51, 234, 0.45); }
.bingo-banner { background: linear-gradient(135deg, #ff002b, #9333ea); color: #ffffff; border-radius: 14px; padding: 10px 8px; margin-bottom: 10px; box-shadow: 0 0 18px rgba(255, 0, 43, 0.65); }
.bingo-banner-title { font-size: 25px; font-weight: 900; letter-spacing: 1.5px; margin-bottom: 3px; text-shadow: 0 2px 6px rgba(0, 0, 0, 0.35); }
.bingo-banner-names { font-size: 13px; font-weight: 800; line-height: 1.3; }
.win-ball-wrap { display: flex; flex-direction: column; align-items: center; margin: 6px 0 10px 0; }
.win-ball-circle { width: 68px; height: 68px; border-radius: 50%; background: radial-gradient(circle at 30% 30%, #ff4d6d, #ff002b 62%, #7e22ce); border: 3px solid #3b0764; box-shadow: 0 0 22px rgba(255, 0, 43, 0.95), 0 0 34px rgba(147, 51, 234, 0.85); display: flex; align-items: center; justify-content: center; font-size: 18px; font-weight: 900; color: #ffffff; animation: bingoPulseVivid 0.9s infinite; }
.win-ball-pill { margin-top: 8px; background: #ffe4e6; border: 1.5px solid #ff002b; color: #7e22ce; font-size: 11px; font-weight: 900; padding: 3px 12px; border-radius: 999px; }
.winners-cards-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 8px; margin-top: 6px; }
.winner-item-hdr { display: flex; justify-content: space-between; align-items: flex-start; font-size: 10.5px; font-weight: 900; color: var(--ink); margin-bottom: 6px; text-align: left; gap: 4px; }
.winner-item-won { color: #ff002b; text-align: right; font-weight: 900; }
.back-lobby-bar { display: flex; justify-content: space-between; align-items: center; background: var(--white); border: 1px solid var(--border); border-radius: 10px; padding: 7px 10px; margin-bottom: 8px; }
.modal-bg { position: fixed; inset: 0; background: rgba(15, 23, 42, 0.55); display: none; align-items: center; justify-content: center; padding: 16px; z-index: 70; }
.modal-bg.open { display: flex; }
.modal-box { background: var(--white); color: var(--ink); border: 1px solid var(--border); border-radius: 12px; padding: 16px; width: 100%; max-width: 400px; max-height: 88vh; overflow-y: auto; }
.b-btn { background: var(--soft); color: var(--ink); border: 1px solid var(--border); border-radius: 8px; padding: 7px 12px; font-size: 12px; font-weight: 800; cursor: pointer; }
.b-btn.primary { background: var(--green); color: #ffffff; border: none; }
.hidden { display: none !important; }
</style>
</head>
<body>
<div id="gameSection" class="modal-bg open" style="position:relative; inset:auto; background:transparent; padding:8px; display:flex;">
<div class="modal-box" style="max-width:440px; width:100%; max-height:none; background:var(--chat-bg);">
<div class="back-lobby-bar">
<span id="liveBingoTitle" style="font-size:12px; font-weight:900;">🎮 Ethio-Bingo</span>
<span id="walletBadge" style="font-size:11px; font-weight:900; color:var(--green-dark);">0.00 ETB</span>
<select id="gameLangSelect" class="top-sel" onchange="onGameLangChange()">
<option value="am">አማርኛ</option>
<option value="sid">Sidaama (ሲዳምኛ)</option>
<option value="ti">ትግርኛ</option>
<option value="en">English</option>
<option value="om">Oromoo</option>
</select>
</div>
<div class="stats-grid">
<div class="stat-card"><div class="stat-lbl" id="lblPlayers">Players</div><div class="stat-val" id="playersVal">0</div></div>
<div class="stat-card"><div class="stat-lbl" id="lblPrize">Prize</div><div class="stat-val" id="prizeVal">0.00 ETB</div></div>
<div class="stat-card">
<div class="stat-lbl" id="lblBet">Stake</div>
<select id="betSelect" class="stat-sel" onchange="onBetChange()">
<option value="10">10 ETB</option><option value="20">20 ETB</option><option value="30">30 ETB</option><option value="50">50 ETB</option><option value="100">100 ETB</option>
</select>
</div>
<div class="stat-card"><div class="stat-lbl" id="lblTimer">Timer</div><div class="stat-val" id="timerVal">45s</div></div>
</div>
<div id="selectPanel" class="card-box" style="margin-top:12px;">
<div class="card-hdr">
<span id="lblCartela">Cartela (1–200)</span>
<input type="text" id="jumpCartelaInput" class="jump-input" placeholder="🔍 Search #" oninput="renderCartelaGrid()" />
</div>
<div id="cartelaGrid" class="cartela-grid"></div>
</div>
<div id="activeBoardPanel" class="hidden">
<div class="call-banner">
<div>
<div style="font-size:10px; font-weight:800; color:var(--muted);" id="lblCurrentCall">CURRENT CALL</div>
<div class="current-call" id="currentCallText">-</div>
</div>
<div style="text-align:center;">
<div style="font-size:10px; font-weight:800; color:var(--muted);" id="lblCalledCount">የወጡ ቁጥሮች</div>
<div style="font-size:16px; font-weight:900; color:var(--ink);" id="calledCountVal">0</div>
</div>
<button type="button" id="voiceToggleBtn" class="voice-btn on" onclick="toggleVoice()">🔊 ድምፅ ON</button>
</div>
<div class="live-split">
<div class="master-card">
<div class="sec-title" style="margin-top:0;" id="lblMasterGrid">1–75</div>
<div id="master75Grid" class="master-5col"></div>
</div>
<div>
<div class="sec-title" style="margin-top:0;" id="lblBoardTitle">Cartela Board</div>
<div id="myBoardsList"></div>
</div>
</div>
</div>
</div>
</div>
<div id="winnerSpotlight" class="winner-spotlight-overlay">
<div class="winner-spotlight-card" id="winnerSpotlightCard"></div>
</div>
<div id="alertModal" class="modal-bg">
<div class="modal-box" style="text-align:center;">
<div id="alertMsg" style="font-size:13px; font-weight:800; line-height:1.5; margin-bottom:12px;"></div>
<button class="b-btn primary" style="padding:7px 20px;" onclick="closeModal('alertModal')">OK</button>
</div>
</div>
<script>
const tgWebApp = (window.Telegram && window.Telegram.WebApp) ? window.Telegram.WebApp : null;
if (tgWebApp) { try { tgWebApp.ready(); tgWebApp.expand(); } catch (e) {} }
const tgInitUser = (tgWebApp && tgWebApp.initDataUnsafe && tgWebApp.initDataUnsafe.user) ? tgWebApp.initDataUnsafe.user : null;
const urlUid = new URLSearchParams(window.location.search).get("uid");
const currentUserId = tgInitUser ? String(tgInitUser.id) : (urlUid || "user_demo");
let currentLang = "am";
let latestState = null;
let voiceEnabled = true;
let lastSpokenCall = "";
let shownWinnerRoundKey = "";
let winnerHideTimer = null;
const I18N = {
am: { players: "ተጫዋቾች", prize: "ሽልማት", bet: "መደብ", timer: "ሰዓት", cartela: "ካርቴላ (1–200)", boardTitle: "የካርቴላ ቦርድ", currentCall: "የአሁኑ ጥሪ", liveBingo: "🎮 Ethio-Bingo", wonGame: "ጨዋታውን አሸንፈዋል!", winNumLbl: "🏆 የማሸነፊያ ቁጥር (WINNING NUMBER!)" },
ti: { players: "ተጻወትቲ", prize: "ሽልማት", bet: "መደብ", timer: "ሰዓት", cartela: "ካርቴላ (1–200)", boardTitle: "ቦርድ ካርቴላ", currentCall: "ሕጂ ዝተጸውዐ", liveBingo: "🎮 Ethio-Bingo", wonGame: "ጸወታ ተዓዊቶም!", winNumLbl: "🏆 ናይ ምዕዋት ቁጽሪ (WINNING NUMBER!)" },
en: { players: "Players", prize: "Prize", bet: "Stake", timer: "Timer", cartela: "Cartela (1–200)", boardTitle: "Cartela Board", currentCall: "CURRENT CALL", liveBingo: "🎮 Ethio-Bingo", wonGame: "has won the game!", winNumLbl: "🏆 WINNING NUMBER!" },
om: { players: "Taphattoota", prize: "Badhaasa", bet: "Qooda", timer: "Yeroo", cartela: "Kaartelaa (1–200)", boardTitle: "Gabatee Kaartelaa", currentCall: "WAAMICHA AMMAA", liveBingo: "🎮 Ethio-Bingo", wonGame: "tapha mo'ataniiru!", winNumLbl: "🏆 LAKKOOFSAA MO'ICHAA (WINNING NUMBER!)" },
sid: { players: "Taphattoota", prize: "Badhaasa", bet: "Qooda", timer: "Yanna", cartela: "Kaartela Board", boardTitle: "Kaartela Board", currentCall: "XA'MINO", liveBingo: "🎮 Ethio-Bingo", wonGame: "qooxeessite!", winNumLbl: "🏆 KIROO KIIRO!" }
};
function numberToAmharicSpoken(n) {
const ones = ["", "አንድ", "ሁለት", "ሶስት", "አራት", "አምስት", "ስድስት", "ሰባት", "ስምንት", "ዘጠኝ"];
const tens = { 10: "አስር", 20: "ሃያ", 30: "ሰላሳ", 40: "አርባ", 50: "ሃምሳ", 60: "ስልሳ", 70: "ሰባ" };
if (n < 10) return ones[n] || String(n);
if (n === 10) return "አስር";
if (n > 10 && n < 20) return `አስራ ${ones[n - 10]}`;
const t = Math.floor(n / 10) * 10;
const r = n % 10;
const tWord = tens[t] || "";
return r === 0 ? tWord : `${tWord} ${ones[r]}`;
}
function formatAmharicCall(callCode) {
if (!callCode || !callCode.includes("-")) return callCode;
const parts = callCode.split("-");
const letterMap = { B: "ቢ", I: "አይ", N: "ኤን", G: "ጂ", O: "ኦ" };
const prefix = letterMap[parts[0]] || parts[0];
const numVal = parseInt(parts[1], 10);
const numSpoken = isNaN(numVal) ? parts[1] : numberToAmharicSpoken(numVal);
return `${prefix} ${numSpoken}`;
}
let activeVoiceAudio = null;
let voiceQueue = [];
let isPlayingVoice = false;
let voiceStuckWatchdog = null;
let currentVoiceToken = 0;

function formatEnglishCall(callCode) {
if (!callCode || !callCode.includes("-")) return callCode || "";
const parts = callCode.split("-");
const letterMap = { B: "B", I: "I", N: "N", G: "G", O: "O" };
return `${letterMap[parts[0]] || parts[0]} ${parts[1]}`;
}

function _isDeepMaleVoice(voice) {
if (!voice) return false;
const n = (voice.name || "").toLowerCase();
const forbidden = ["female", "woman", "girl", "zira", "samantha", "victoria", "karen", "moira", "tessa", "fiona", "siri", "google uk english female", "microsoft zira"];
if (forbidden.some(bad => n.includes(bad))) return false;
const maleHints = ["male", "man", "david", "mark", "daniel", "arthur", "george", "ryan", "alex", "fred", "jorge", "diego", "luca", "matteo", "google uk english male", "microsoft david", "microsoft mark"];
return maleHints.some(good => n.includes(good));
}

function _stopCurrentVoiceImmediately() {
currentVoiceToken += 1;
voiceQueue = [];
isPlayingVoice = false;
if (voiceStuckWatchdog) { clearTimeout(voiceStuckWatchdog); voiceStuckWatchdog = null; }
if (activeVoiceAudio) {
try { activeVoiceAudio.pause(); activeVoiceAudio.src = ""; } catch (e) {}
activeVoiceAudio = null;
}
try { if ("speechSynthesis" in window) window.speechSynthesis.cancel(); } catch (e) {}
}

function _playAudioInstant(phrase, langCode, token) {
try {
const tl = (langCode === "en") ? "en" : "am";
const audio = new Audio(`/api/tts?tl=${tl}&text=${encodeURIComponent(phrase)}`);
audio.preload = "auto";
audio.volume = 1.0;
try { audio.playbackRate = 1.08; } catch (e) {}
activeVoiceAudio = audio;
const done = () => {
if (token === currentVoiceToken) {
isPlayingVoice = false;
if (voiceStuckWatchdog) { clearTimeout(voiceStuckWatchdog); voiceStuckWatchdog = null; }
}
};
audio.onended = done;
audio.onerror = done;
const p = audio.play();
if (p && typeof p.catch === "function") p.catch(() => done());
} catch (e2) {
isPlayingVoice = false;
}
}

function enqueueMaleVoice(phrase, langTag = "am-ET") {
if (!voiceEnabled || !phrase) return;
// Cancel any previous speaking call immediately so voice never lags behind the current ball
_stopCurrentVoiceImmediately();
const token = currentVoiceToken;
isPlayingVoice = true;
voiceStuckWatchdog = setTimeout(() => {
if (token === currentVoiceToken) isPlayingVoice = false;
}, 1850);

const langPrefix = (langTag || "am-ET").slice(0, 2).toLowerCase();
if (langPrefix === "am") {
_playAudioInstant(phrase, "am", token);
return;
}

try {
if ("speechSynthesis" in window) {
window.speechSynthesis.resume();
const voices = window.speechSynthesis.getVoices() || [];
const maleV = voices.find(_isDeepMaleVoice);
const langVoice = voices.find(v => (v.lang || "").toLowerCase().startsWith(langPrefix));
const chosenV = maleV || langVoice || null;
const utter = new SpeechSynthesisUtterance(phrase);
utter.lang = langTag || "en-US";
utter.pitch = 0.78;
utter.rate = 1.08;
utter.volume = 1.0;
if (chosenV) utter.voice = chosenV;
utter.onend = () => { if (token === currentVoiceToken) isPlayingVoice = false; };
utter.onerror = () => { if (token === currentVoiceToken) _playAudioInstant(phrase, langPrefix, token); };
window.speechSynthesis.speak(utter);
setTimeout(() => {
if (token === currentVoiceToken && (!voices || voices.length === 0)) {
_playAudioInstant(phrase, langPrefix, token);
}
}, 300);
return;
}
} catch (e) {}
_playAudioInstant(phrase, langPrefix, token);
}

function speakAnnouncement(enText, amText) {
if (!voiceEnabled) return;
const isEn = (currentLang === "en");
const phrase = isEn ? (enText || amText) : (amText || enText);
if (!phrase) return;
enqueueMaleVoice(phrase, isEn ? "en-US" : "am-ET");
}

function speakCall(callCode) {
if (!voiceEnabled || !callCode || callCode === "-" || callCode === lastSpokenCall) return;
lastSpokenCall = callCode;
if (currentLang === "en") {
enqueueMaleVoice(formatEnglishCall(callCode), "en-US");
} else {
enqueueMaleVoice(formatAmharicCall(callCode), "am-ET");
}
}
function toggleVoice() {
voiceEnabled = !voiceEnabled;
const btn = document.getElementById("voiceToggleBtn");
btn.textContent = voiceEnabled ? "🔊 ድምፅ ON" : "🔇 ድምፅ OFF";
btn.classList.toggle("on", voiceEnabled);
if (!voiceEnabled) {
voiceQueue = [];
isPlayingVoice = false;
if (activeVoiceAudio) { try { activeVoiceAudio.pause(); } catch (e) {} }
try { if ("speechSynthesis" in window) window.speechSynthesis.cancel(); } catch (e) {}
} else if (latestState && latestState.bingo) {
const calls = latestState.bingo.called_formatted || [];
if (calls.length) {
lastSpokenCall = "";
speakCall(calls[calls.length - 1]);
}
}
}
function applyLang(lang) {
currentLang = lang || "am";
const t = I18N[currentLang] || I18N.am;
const setText = (id, val) => { const el = document.getElementById(id); if (el && val !== undefined) el.textContent = val; };
const gSel = document.getElementById("gameLangSelect");
if (gSel) gSel.value = currentLang;
setText("lblPlayers", t.players); setText("lblPrize", t.prize); setText("lblBet", t.bet); setText("lblTimer", t.timer);
setText("lblCartela", t.cartela); setText("lblBoardTitle", t.boardTitle); setText("lblCurrentCall", t.currentCall); setText("liveBingoTitle", t.liveBingo);
if (latestState) render(latestState);
}
function onGameLangChange() {
const lang = document.getElementById("gameLangSelect").value;
fetch("/api/set_language", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({ lang }) }).then(() => applyLang(lang));
}
function showAlert(msg) { document.getElementById("alertMsg").textContent = msg; document.getElementById("alertModal").classList.add("open"); }
function closeModal(id) { document.getElementById(id).classList.remove("open"); }
function onBetChange() {
const bet = parseFloat(document.getElementById("betSelect").value);
fetch("/api/bingo/set_bet", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({ user_id: currentUserId, bet }) }).then(() => pollState());
}
function pickCartela(cid) {
fetch("/api/bingo/pick_cartela", { method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify({ user_id: currentUserId, cartela_id: cid }) })
.then(r => r.json()).then(res => { if (!res.ok) showAlert(res.message); pollState(); });
}
function getBingoHotCoords(board, calledSet) {
const hot = new Set();
const isM = (r, c) => board[r][c] === null || calledSet.has(board[r][c]);
const lines = [];
for (let r = 0; r < 5; r++) lines.push([[r,0],[r,1],[r,2],[r,3],[r,4]]);
for (let c = 0; c < 5; c++) lines.push([[0,c],[1,c],[2,c],[3,c],[4,c]]);
lines.push([[0,0],[1,1],[2,2],[3,3],[4,4]]);
lines.push([[0,4],[1,3],[2,2],[3,1],[4,0]]);
lines.forEach(line => {
const unmarked = line.filter(([r, c]) => !isM(r, c));
if (unmarked.length === 1) {
const [ur, uc] = unmarked[0];
if (board[ur][uc] !== null) hot.add(`${ur},${uc}`);
}
});
return hot;
}
function build5x5BoardElement(board, calledSet, winCoordsSet) {
const g = document.createElement("div");
g.className = "board-5x5";
const hotSet = (!winCoordsSet && calledSet) ? getBingoHotCoords(board, calledSet) : new Set();
[{ l: "B", c: "b" }, { l: "I", c: "i" }, { l: "N", c: "n" }, { l: "G", c: "g" }, { l: "O", c: "o" }].forEach(item => {
const h = document.createElement("div"); h.className = `b-hdr ${item.c}`; h.textContent = item.l; g.appendChild(h);
});
for (let r = 0; r < 5; r++) {
for (let c = 0; c < 5; c++) {
const val = board[r][c];
const cell = document.createElement("div"); cell.className = "b-cell";
if (val === null) { cell.textContent = "★"; cell.classList.add("free"); }
else { cell.textContent = val; if (calledSet.has(val)) cell.classList.add("marked"); }
if (hotSet.has(`${r},${c}`)) cell.classList.add("bingo-hot");
if (winCoordsSet && winCoordsSet.has(`${r},${c}`)) cell.classList.add("win-line");
g.appendChild(cell);
}
}
return g;
}
function renderCartelaGrid() {
if (!latestState || !latestState.bingo) return;
const b = latestState.bingo;
const maxC = b.max_cartelas || 200;
const grid = document.getElementById("cartelaGrid");
grid.innerHTML = "";
const queryStr = (document.getElementById("jumpCartelaInput")?.value || "").trim();
for (let cid = 1; cid <= maxC; cid++) {
if (queryStr && !String(cid).includes(queryStr)) continue;
const holder = b.taken_cartelas[String(cid)];
const btn = document.createElement("button"); btn.className = "c-btn"; btn.textContent = cid;
if (holder) { btn.classList.add(holder.user_id === currentUserId ? "mine" : "taken"); }
btn.onclick = () => pickCartela(cid);
grid.appendChild(btn);
}
}
function showMultiWinnerSpotlight(winners, calledSet, betAmount, latestCall) {
const overlay = document.getElementById("winnerSpotlight");
const card = document.getElementById("winnerSpotlightCard");
if (!overlay || !card || !winners || !winners.length) return;
const t = I18N[currentLang] || I18N.am;
card.innerHTML = "";
const banner = document.createElement("div"); banner.className = "bingo-banner";
banner.innerHTML = `<div class="bingo-banner-title">BINGO!</div><div class="bingo-banner-names">🎉 ${winners.map(w => w.user_name).join(" & ")} ${t.wonGame} 🎉</div>`;
card.appendChild(banner);
const winNum = (winners[0] && winners[0].winning_call) || latestCall || "-";
const ballWrap = document.createElement("div"); ballWrap.className = "win-ball-wrap";
ballWrap.innerHTML = `<div class="win-ball-circle">${winNum}</div><div class="win-ball-pill">${t.winNumLbl}</div>`;
card.appendChild(ballWrap);
const cardsGrid = document.createElement("div"); cardsGrid.className = "winners-cards-grid";
winners.forEach((w, idx) => {
const item = document.createElement("div"); item.className = "winner-item-box";
item.innerHTML = `<div class="winner-item-hdr"><div>#${idx + 1} 👤<br>Name: ${w.user_name}</div><div class="winner-item-won">Bet ${Number(w.bet_amount || betAmount || 10).toFixed(0)} ·<br>Won ${Number(w.prize_won || 0).toFixed(0)} ETB</div></div>`;
const winSet = new Set((w.line_coords || []).map(pt => `${pt[0]},${pt[1]}`));
if (w.board) item.appendChild(build5x5BoardElement(w.board, calledSet, winSet));
const foot = document.createElement("div"); foot.className = "winner-cartela-foot"; foot.textContent = `Cartela #: ${w.cartela_id}`;
item.appendChild(foot);
cardsGrid.appendChild(item);
});
card.appendChild(cardsGrid);
overlay.classList.add("open");
if (winnerHideTimer) clearTimeout(winnerHideTimer);
winnerHideTimer = setTimeout(() => {
overlay.classList.remove("open");
const selP = document.getElementById("selectPanel");
const actP = document.getElementById("activeBoardPanel");
if (selP) selP.classList.remove("hidden");
if (actP) actP.classList.add("hidden");
}, 6000);
}
function render(state) {
latestState = state;
const u = state.users ? state.users[currentUserId] : null;
const wb = document.getElementById("walletBadge");
if (wb && u) wb.textContent = `${Number(u.wallet_balance || 0).toFixed(2)} ETB`;
const b = state.bingo;
const maxC = b.max_cartelas || 200;
document.getElementById("playersVal").textContent = String(b.cartela_count);
document.getElementById("prizeVal").textContent = `${b.net_prize_pool.toFixed(2)} ETB`;
document.getElementById("betSelect").value = String(Math.round(b.bet_amount));
const hasWinners = (b.phase === "finished" && b.winners && b.winners.length > 0);
document.getElementById("timerVal").textContent = b.phase === "selecting" ? `${b.seconds_left}s` : (hasWinners ? "BINGO!" : "LIVE");
const selPanel = document.getElementById("selectPanel");
const activeBoardPanel = document.getElementById("activeBoardPanel");
const calledArr = b.called_numbers || [];
const calledSet = new Set(calledArr);
const calls = b.called_formatted || [];
const latestCall = calls.length ? calls[calls.length - 1] : "-";
document.getElementById("calledCountVal").textContent = String(calledArr.length);
if (hasWinners) {
_stopCurrentVoiceImmediately();
const roundKey = `${b.bet_amount}_${b.round_index}_${b.winners.map(w => w.cartela_id).join(",")}`;
if (roundKey !== shownWinnerRoundKey) {
shownWinnerRoundKey = roundKey;
showMultiWinnerSpotlight(b.winners, calledSet, b.bet_amount, latestCall);
}
} else if (b.phase === "selecting") {
shownWinnerRoundKey = "";
document.getElementById("winnerSpotlight")?.classList.remove("open");
}
if (b.phase === "selecting" || (b.phase === "finished" && !hasWinners)) {
selPanel.classList.remove("hidden");
activeBoardPanel.classList.add("hidden");
lastSpokenCall = "";
} else if (hasWinners) {
selPanel.classList.add("hidden");
activeBoardPanel.classList.add("hidden");
} else {
selPanel.classList.add("hidden");
activeBoardPanel.classList.remove("hidden");
}
renderCartelaGrid();
const latestNum = calledArr.length ? calledArr[calledArr.length - 1] : null;
document.getElementById("currentCallText").textContent = latestCall;
if (b.phase === "drawing" && latestCall !== "-") speakCall(latestCall);
const masterGrid = document.getElementById("master75Grid");
masterGrid.innerHTML = "";
[{ letter: "B", cls: "b", start: 1 }, { letter: "I", cls: "i", start: 16 }, { letter: "N", cls: "n", start: 31 }, { letter: "G", cls: "g", start: 46 }, { letter: "O", cls: "o", start: 61 }].forEach(cm => {
const h = document.createElement("div"); h.className = `m-hdr ${cm.cls}`; h.textContent = cm.letter; masterGrid.appendChild(h);
});
for (let row = 0; row < 15; row++) {
[1, 16, 31, 46, 61].forEach(st => {
const num = st + row;
const cell = document.createElement("div"); cell.className = "m-cell"; cell.textContent = num;
if (calledSet.has(num)) { cell.classList.add("called"); if (num === latestNum) cell.classList.add("latest"); }
masterGrid.appendChild(cell);
});
}
const boardsList = document.getElementById("myBoardsList");
boardsList.innerHTML = "";
for (let cid = 1; cid <= maxC; cid++) {
const holder = b.taken_cartelas[String(cid)];
if (holder && holder.user_id === currentUserId) {
const card = document.createElement("div"); card.className = "board-card"; card.style.marginBottom = "8px";
card.innerHTML = `<div class="board-label">Cartela #${cid}</div>`;
card.appendChild(build5x5BoardElement(b.cartela_boards[String(cid)], calledSet, null));
boardsList.appendChild(card);
}
}
}
function pollState() {
fetch(`/api/state?user_id=${encodeURIComponent(currentUserId)}`).then(r => r.json()).then(data => {
if (data.lang && data.lang !== currentLang) applyLang(data.lang); else render(data);
}).catch(() => {});
}
pollState();
setInterval(pollState, 400);
</script>
</body>
</html>
"""


# ==============================================================================
# CONVERSATIONAL BOT FLOW & ADMIN APPROVALS
# ==============================================================================
def _clean_tg_handle(raw: str) -> str:
    s = (raw or "").strip()
    if "t.me/" in s:
        s = s.split("t.me/", 1)[1]
    if "?" in s:
        s = s.split("?", 1)[0]
    return s.strip("/").lstrip("@").strip()


def _get_bot_handle() -> str:
    env_handle = _clean_tg_handle(os.environ.get("BOT_USERNAME", ""))
    if env_handle and env_handle.upper() != "BOT_USERNAME":
        return env_handle
    code_handle = _clean_tg_handle(BOT_USERNAME)
    if code_handle and code_handle.upper() != "BOT_USERNAME":
        return code_handle
    return "ethio_keno_play_26_bot"


USER_BOT_FLOW: Dict[str, dict] = {}


def _load_flow_db(tg_uid: str) -> dict:
    uid = str(tg_uid)
    with DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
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


def _save_flow_db(tg_uid: str, flow: dict):
    uid = str(tg_uid)
    with DB_LOCK:
        conn = sqlite3.connect(DB_PATH)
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


def _get_flow(tg_uid: str) -> dict:
    uid = str(tg_uid)
    if uid not in USER_BOT_FLOW or not USER_BOT_FLOW[uid].get("step"):
        USER_BOT_FLOW[uid] = _load_flow_db(uid)
    return USER_BOT_FLOW[uid]


def _user_webapp_url(tg_uid: str) -> str:
    base = WEBAPP_URL or "https://ethio-keno-exlm.onrender.com"
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}uid={urllib.parse.quote(str(tg_uid))}"


def _menu_labels(lang: str) -> dict:
    return {
        "play": "🎮 Play Bingo (Start)",
        "bal": "💰 Balance",
        "dep": "💳 Deposit",
        "wd": "💸 Withdraw",
        "tr": "⇄ Transfer",
        "hist": "📜 History",
        "inv": "👥 Invite",
        "lang": "🌐 Language",
        "rules": "🛡️ Supporter Team & Rule",
    }


def build_tg_reply_keyboard(lang: str = "am", web_app_url: str = "") -> dict:
    L = _menu_labels(lang)
    play_btn = {"text": L["play"], "web_app": {"url": web_app_url}} if web_app_url else {"text": L["play"]}
    return {
        "keyboard": [
            [play_btn, {"text": L["bal"]}],
            [{"text": L["dep"]}, {"text": L["wd"]}],
            [{"text": L["tr"]}, {"text": L["hist"]}],
            [{"text": L["inv"]}, {"text": L["lang"]}],
            [{"text": L["rules"]}],
        ],
        "resize_keyboard": True,
        "is_persistent": True,
    }


def build_tg_contact_keyboard() -> dict:
    return {
        "keyboard": [[{"text": "📱 Share Contact", "request_contact": True}]],
        "resize_keyboard": True,
        "one_time_keyboard": True,
    }


def build_deposit_method_inline() -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "📱 Telebirr", "callback_data": "dep_bank:Telebirr"},
                {"text": "🏦 CBE (Bank)", "callback_data": "dep_bank:CBE"},
            ],
            [{"text": "❌ Cancel", "callback_data": "cancel_action"}],
        ]
    }


def build_amount_presets_inline(prefix: str) -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "50 ETB", "callback_data": f"{prefix}:50"},
                {"text": "100 ETB", "callback_data": f"{prefix}:100"},
                {"text": "200 ETB", "callback_data": f"{prefix}:200"},
            ],
            [
                {"text": "500 ETB", "callback_data": f"{prefix}:500"},
                {"text": "1,000 ETB", "callback_data": f"{prefix}:1000"},
                {"text": "✍️ Other Amount", "callback_data": f"{prefix}:other"},
            ],
            [{"text": "❌ Cancel", "callback_data": "cancel_action"}],
        ]
    }


def build_withdraw_method_inline() -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "📱 Telebirr", "callback_data": "wd_bank:Telebirr"},
                {"text": "🏦 CBE", "callback_data": "wd_bank:CBE"},
            ],
            [{"text": "❌ Cancel", "callback_data": "cancel_action"}],
        ]
    }


def build_cancel_inline() -> dict:
    return {"inline_keyboard": [[{"text": "❌ Cancel", "callback_data": "cancel_action"}]]}


def build_main_menu_inline() -> dict:
    return {"inline_keyboard": [[{"text": "🏠 Main Menu", "callback_data": "main_menu"}]]}


def build_language_inline(current_code: str = "am") -> dict:
    def mark(code: str, label: str) -> str:
        return f"✅ {label}" if current_code == code else label

    return {
        "inline_keyboard": [
            [
                {"text": mark("am", "🇪🇹 አማርኛ"), "callback_data": "set_lang:am"},
                {"text": mark("en", "🇬🇧 English"), "callback_data": "set_lang:en"},
            ],
            [
                {"text": mark("om", "🇪🇹 Afaan Oromoo"), "callback_data": "set_lang:om"},
                {"text": mark("ti", "🇪🇹 ትግርኛ"), "callback_data": "set_lang:ti"},
            ],
            [{"text": mark("sid", "🇪🇹 Sidaama (ሲዳምኛ)"), "callback_data": "set_lang:sid"}],
            [{"text": "🏠 Main Menu", "callback_data": "main_menu"}],
        ]
    }


def tg_api_call(method: str, payload: dict, timeout_sec: float = 3.5):
    if not BOT_TOKEN:
        print(f"[TG WARN] BOT_TOKEN missing when calling {method}")
        return {"ok": False, "error": "BOT_TOKEN not set"}
    clean_payload = dict(payload)
    clean_payload.pop("parse_mode", None)
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    body_bytes = json.dumps(clean_payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
    }
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                parsed = json.loads(raw)
                if not parsed.get("ok"):
                    print(f"[TG API ERR] {method}: {parsed}")
                return parsed
        except Exception as exc:
            print(f"[TG EXC] {method} attempt={attempt+1}: {exc}")
            if attempt == 1:
                return {"ok": False, "error": str(exc)}
    return {"ok": False, "error": "unknown"}


def _notify_admins_message(text: str, reply_markup: Optional[dict] = None, photo_file_id: str = ""):
    delivered = False
    for adm_target in _get_admin_targets():
        if photo_file_id:
            res = tg_api_call(
                "sendPhoto",
                {
                    "chat_id": adm_target,
                    "photo": photo_file_id,
                    "caption": text,
                    "reply_markup": reply_markup,
                },
            )
        else:
            res = tg_api_call(
                "sendMessage",
                {
                    "chat_id": adm_target,
                    "text": text,
                    "reply_markup": reply_markup,
                },
            )
        if isinstance(res, dict) and res.get("ok"):
            delivered = True
    if not delivered and ADMIN_USERNAME:
        info_chat = tg_api_call("getChat", {"chat_id": ADMIN_USERNAME})
        if isinstance(info_chat, dict) and info_chat.get("ok"):
            resolved_id = (info_chat.get("result") or {}).get("id")
            if resolved_id:
                ADMIN_CHAT_IDS.add(resolved_id)
                if photo_file_id:
                    tg_api_call(
                        "sendPhoto",
                        {
                            "chat_id": resolved_id,
                            "photo": photo_file_id,
                            "caption": text,
                            "reply_markup": reply_markup,
                        },
                    )
                else:
                    tg_api_call(
                        "sendMessage",
                        {
                            "chat_id": resolved_id,
                            "text": text,
                            "reply_markup": reply_markup,
                        },
                    )


def _send_deposit_bank_details(chat_id, flow: dict, bank: str):
    acct = PAYMENT_ACCOUNTS[bank]
    flow["data"] = {"bank": bank}
    flow["step"] = "deposit_enter_amount"
    _save_flow_db(str(chat_id), flow)
    icon = "🏦" if bank == "CBE" else "📱"
    tg_api_call(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": (
                f"{icon} {acct['bank']}\n"
                f"Transfer to:\n"
                f"👆 {acct['account_number']} (tap to copy)\n"
                f"👤 Account Name: {acct['account_name']}\n\n"
                f"After sending, select or enter the exact amount you transferred (min {int(MIN_DEPOSIT_ETB)} ETB):"
            ),
            "parse_mode": "Markdown",
            "reply_markup": build_amount_presets_inline("dep_amt"),
        },
    )


def send_deposit_amount_confirmed(chat_id, flow: dict, amt: float):
    bank = flow["data"].get("bank", "Telebirr")
    flow["data"]["amount"] = amt
    flow["step"] = "deposit_await_proof"
    _save_flow_db(str(chat_id), flow)
    tg_api_call(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": (
                f"✅ {amt:.2f} ETB ({bank})\n"
                f"የባንክ SMS ጽሁፍ ሙሉውን ወይም FT / Transaction ID / ሊንክ ያስገቡ፦"
            ),
            "reply_markup": build_cancel_inline(),
        },
    )


def _dispatch_withdraw_to_admin_and_user(chat_id, tg_uid: str, user: dict, flow: dict, amt: float, lang: str, user_app_url: str):
    method = flow["data"].get("method", "Telebirr")
    raw_acct = (flow["data"].get("account") or "").strip()
    flow["step"] = None
    flow["data"] = {}
    if amt < MIN_WITHDRAW_ETB:
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": f"❌ ዝቅተኛው የማውጣት መጠን {int(MIN_WITHDRAW_ETB)} ETB ነው።",
                "reply_markup": build_cancel_inline(),
            },
        )
        return
    if user["wallet_balance"] < amt:
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "❌ በቂ ባላንስ የለህም",
                "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
            },
        )
        return
    user["wallet_balance"] = round(user["wallet_balance"] - amt, 2)
    req_id = f"wd_{len(WITHDRAW_REQUESTS) + 1}_{int(time.time())}"
    record_history(tg_uid, f"WITHDRAW — {method}", -amt, f"Pending ({req_id})")
    WITHDRAW_REQUESTS.append(
        {
            "id": req_id,
            "user_id": tg_uid,
            "user_name": user["name"] or tg_uid,
            "method": method,
            "amount": amt,
            "account_number": raw_acct,
            "full_name": user["name"] or tg_uid,
            "status": "pending",
        }
    )
    tg_api_call(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": (
                f"⏳ Pending\n"
                f"• Method: {method}\n"
                f"• Amount: {amt:.2f} ETB\n"
                f"• Account: {raw_acct}\n"
                f"• User ID: {tg_uid}"
            ),
            "parse_mode": "Markdown",
            "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
        },
    )
    admin_payload_text = (
        f"💸 Withdraw ({method})\n"
        f"• Amount: {amt:.2f} ETB\n"
        f"• Account & Name: {raw_acct}\n"
        f"• User: {user['name'] or tg_uid} (ID: {tg_uid})"
    )
    admin_markup = {
        "inline_keyboard": [
            [
                {"text": "✅ Approve", "callback_data": f"adm_wd_ok:{req_id}"},
                {"text": "❌ Reject", "callback_data": f"adm_wd_no:{req_id}"},
            ]
        ]
    }
    _notify_admins_message(admin_payload_text, admin_markup)


def _send_withdraw_bank_selected(chat_id, user: dict, flow: dict, method: str):
    flow["data"] = {"method": method}
    flow["step"] = "withdraw_enter_account"
    acct_prompt = (
        "📱 የቴሌብር ስልክ ቁጥር (09...) እና ሙሉ ስም ያስገቡ (ለምሳሌ: 0944123180 - ሙሉ ስም):"
        if method == "Telebirr"
        else "🏦 የንግድ ባንክ (CBE) አካውንት ቁጥር (1000...) እና ሙሉ ስም ያስገቡ (ለምሳሌ: 1000... - ሙሉ ስም):"
    )
    tg_api_call(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": f"✅ የተመረጠው አማራጭ: {method}\n\n{acct_prompt}",
            "parse_mode": "Markdown",
            "reply_markup": build_cancel_inline(),
        },
    )


def _send_withdraw_amount_selected(chat_id, tg_uid: str, user: dict, flow: dict, amt: float, lang: str, user_app_url: str):
    _dispatch_withdraw_to_admin_and_user(chat_id, tg_uid, user, flow, amt, lang, user_app_url)


def _send_invite_card(chat_id, tg_uid: str, user: dict):
    bot_handle = _get_bot_handle()
    safe_uid = "".join(ch for ch in str(tg_uid) if ch.isalnum() or ch == "_")
    clean_bot = _clean_tg_handle(bot_handle)
    if not clean_bot or clean_bot.upper() == "BOT_USERNAME":
        clean_bot = "ethio_keno_play_26_bot"
    link = f"https://t.me/{clean_bot}?start=inv_{safe_uid}"
    share_url = f"https://t.me/share/url?url={urllib.parse.quote(link)}&text={urllib.parse.quote('🎮 Ethio-Bingo ይጫወቱ እና ቦነስ ያግኙ!')}"
    invited_list = user.get("invited_users") or []
    total_invited = len(invited_list)
    earned_etb = total_invited * REFERRAL_BONUS_ETB
    guide_msg = (
        f"👥 Invite Friend (ጓደኛ ይጋብዙ)\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎁 ጓደኛዎ በሊንክዎ ገብቶ ሲመዘገብ +{int(REFERRAL_BONUS_ETB)} ETB ቦነስ ያገኛሉ!\n"
        f"👥 የተጋበዙ: {total_invited} | 💰 የተገኘ ቦነስ: {earned_etb:.2f} ETB\n\n"
        f"🔗 የእርስዎ ኢንቫይት ሊንክ (Copy & Share):\n{link}"
    )
    res = tg_api_call(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": guide_msg,
            "disable_web_page_preview": True,
            "reply_markup": {
                "inline_keyboard": [
                    [{"text": "📤 Share Invite Link", "url": share_url}],
                    [{"text": "🔗 Open Invite Link", "url": link}],
                    [{"text": "🏠 Main Menu", "callback_data": "main_menu"}],
                ]
            },
        },
    )
    if not (isinstance(res, dict) and res.get("ok")):
        tg_api_call("sendMessage", {"chat_id": chat_id, "text": guide_msg})


def _send_supporter_team_and_rule(chat_id):
    raw_admin = (ADMIN_USERNAME or "@ethio_keno_play_26").strip()
    supporter_handle = raw_admin if raw_admin.startswith("@") else f"@{raw_admin}"
    clean_handle = supporter_handle.lstrip("@")
    supporter_msg = (
        f"🛡️ Supporter Team & Rule\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"👤 Supporter Team Account: {supporter_handle}\n"
        f"📩 የድጋፍ ቡድን (Supporter Team) ለማነጋገር {supporter_handle} ይጠቀሙ።\n\n"
        f"📜 የጨዋታ ህጎች (Rules):\n"
        f"1️⃣ መመዝገብ: በ /start ገብተው ስልክ ቁጥር ያረጋግጡ (አንድ ጊዜ +{int(WELCOME_BONUS_ETB)} ETB ቦነስ)።\n"
        f"2️⃣ ዲፖዚት: ዝቅተኛ {int(MIN_DEPOSIT_ETB)} ETB በቴሌብር ወይም በንግድ ባንክ (CBE) ያስገቡ (አንድ ደረሰኝ/ስክሪንሾት አንድ ጊዜ ብቻ ይሰራል)።\n"
        f"3️⃣ ካርቴላ: በመረጡት መደብ (10, 20, 30, 50, ወይም 100 ETB) ከ1–200 እስከ 2 ካርቴላ መምረጥ ይችላሉ።\n"
        f"4️⃣ ማሸነፊያ ቅርጾች (6 አይነት): አግድም መስመር፣ ቋሚ መስመር፣ ሰያፍ (ሁለቱም)፣ አራቱ ማዕዘኖች፣ መሃል መስቀል (+)።\n"
        f"5️⃣ ሽልማት: ከ10 በላይ ካርቴላ 80% ለአሸናፊ / 20% አገልግሎት ክፍያ፤ ከ10 እና በታች ከሆነ አነስተኛ የካርቴላ ክፍያ ተቀንሶ ቀሪው ለአሸናፊ ይሰጣል።\n"
        f"6️⃣ ዊዝድሮ: ከ{int(MIN_WITHDRAW_ETB)} ETB ጀምሮ።"
    )
    res = tg_api_call(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": supporter_msg,
            "reply_markup": {
                "inline_keyboard": [
                    [{"text": f"💬 Contact {supporter_handle}", "url": f"https://t.me/{clean_handle}"}],
                    [{"text": "🏠 Main Menu", "callback_data": "main_menu"}],
                ]
            },
        },
    )
    if not (isinstance(res, dict) and res.get("ok")):
        tg_api_call("sendMessage", {"chat_id": chat_id, "text": supporter_msg})


def handle_telegram_update(update: dict):
    # Enforce automatic removal/ban for users who exceeded 3 fraud/duplicate attempts
    _actor_uid = ""
    if update.get("callback_query"):
        _actor_uid = str(((update["callback_query"].get("from") or {}).get("id")) or "")
    elif update.get("message") or update.get("edited_message"):
        _m = update.get("message") or update.get("edited_message") or {}
        _actor_uid = str(((_m.get("from") or {}).get("id")) or "")
    if _actor_uid:
        _, _is_ban = _db_get_fraud_status(_actor_uid)
        if _is_ban:
            return
    cb = update.get("callback_query")
    if cb:
        cb_id = cb.get("id")
        cb_data = str(cb.get("data") or "")
        cb_msg = cb.get("message") or {}
        chat_id = (cb_msg.get("chat") or {}).get("id")
        from_user = cb.get("from") or {}
        tg_uid = str(from_user.get("id") or chat_id or "tg_user")
        tg_username = (from_user.get("username") or "").strip()
        full_name = (
            " ".join([p for p in [from_user.get("first_name"), from_user.get("last_name")] if p])
            or tg_username
            or "Telegram User"
        )
        _record_admin_chat_if_match(chat_id, tg_uid, tg_username)
        user = get_user(tg_uid, full_name, tg_username)
        lang = CURRENT_LANG.get("code", "am")
        user_app_url = _user_webapp_url(tg_uid)
        flow = _get_flow(tg_uid)
        if cb_id:
            threading.Thread(target=tg_api_call, args=("answerCallbackQuery", {"callback_query_id": cb_id}, 1.2), daemon=True).start()
        if cb_data == "cancel_action":
            flow["step"] = None
            flow["data"] = {}
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": "🛑 Action cancelled. Returned to main menu.",
                    "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
                },
            )
            return
        if cb_data == "main_menu":
            flow["step"] = None
            flow["data"] = {}
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": f"🏠 Main Menu — Balance: {user['wallet_balance']:.2f} ETB",
                    "parse_mode": "Markdown",
                    "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
                },
            )
            return
        if cb_data.startswith("dep_bank:"):
            bank = cb_data.split(":", 1)[1]
            if bank in PAYMENT_ACCOUNTS:
                _send_deposit_bank_details(chat_id, flow, bank)
            return
        if cb_data.startswith("dep_amt:"):
            val = cb_data.split(":", 1)[1]
            if val == "other":
                flow["step"] = "deposit_enter_amount"
                tg_api_call(
                    "sendMessage",
                    {
                        "chat_id": chat_id,
                        "text": f"✍️ Enter the exact deposit amount in ETB (min {int(MIN_DEPOSIT_ETB)} ETB):",
                        "reply_markup": build_cancel_inline(),
                    },
                )
            else:
                send_deposit_amount_confirmed(chat_id, flow, float(val))
            return
        if cb_data.startswith("adm_dep_ok:"):
            if not _is_admin_user(tg_uid, tg_username):
                tg_api_call("sendMessage", {"chat_id": chat_id, "text": f"⛔ ይህንን ማጽደቅ የሚችለው {ADMIN_USERNAME} ብቻ ነው።"})
                return
            dep_id = cb_data.split(":", 1)[1]
            target_dep = next((d for d in PENDING_DEPOSITS if d["id"] == dep_id), None)
            if not target_dep:
                tg_api_call("sendMessage", {"chat_id": chat_id, "text": "⚠️ Deposit request not found."})
                return
            if target_dep["status"] != "pending":
                tg_api_call(
                    "sendMessage",
                    {"chat_id": chat_id, "text": f"ℹ️ Deposit {dep_id} already {target_dep['status'].upper()}."},
                )
                return
            proof_key = target_dep.get("tx_id") or f"ADM_{dep_id.upper()}"
            if _db_is_receipt_used(proof_key) or proof_key in VERIFIED_RECEIPTS:
                target_dep["status"] = "rejected"
                tg_api_call("sendMessage", {"chat_id": chat_id, "text": f"⛔ Duplicate! ይህ ደረሰኝ ({proof_key}) ቀድሞ ጥቅም ላይ ውሏል።"})
                return
            target_dep["status"] = "approved"
            VERIFIED_RECEIPTS[proof_key] = {
                "user_id": target_dep["user_id"],
                "bank": target_dep["bank"],
                "amount": target_dep["amount"],
                "date": time.strftime("%Y-%m-%d"),
                "verified_at": time.time(),
            }
            if target_dep.get("sha_hex"):
                USED_IMAGE_HASHES[target_dep["sha_hex"]] = {"proof_key": proof_key, "verified_at": time.time()}
            db_record_verified_deposit(
                proof_key=proof_key,
                user_id=target_dep["user_id"],
                bank=target_dep["bank"],
                amount=target_dep["amount"],
                receipt_date=time.strftime("%Y-%m-%d"),
                raw_ref=target_dep.get("raw_text", ""),
                sha_hex=target_dep.get("sha_hex", ""),
                phash_hex=target_dep.get("phash_hex", ""),
            )
            cust_u = get_user(target_dep["user_id"])
            cust_u["wallet_balance"] = round(cust_u["wallet_balance"] + target_dep["amount"], 2)
            record_history(target_dep["user_id"], f"DEPOSIT — {target_dep['bank']}", target_dep["amount"], proof_key)
            dep_num = target_dep.get("dep_num", 1)
            ref_disp = target_dep.get("tx_id") or f"DEP-{dep_num}"
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": f"✅ Deposit #{dep_num} Approved: +{target_dep['amount']:.2f} ETB ({target_dep['bank']}) for {target_dep['user_name']}.",
                },
            )
            cust_uid = str(target_dep["user_id"])
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": int(cust_uid) if cust_uid.isdigit() else cust_uid,
                    "text": (
                        f"✅ Deposit #{dep_num} Successful (Complete)\n"
                        f"💰 Amount: +{target_dep['amount']:.2f} ETB\n"
                        f"🏦 Method: {target_dep['bank']}\n"
                        f"🧾 Ref: {ref_disp}\n"
                        f"💵 New Balance: {cust_u['wallet_balance']:.2f} ETB"
                    ),
                },
            )
            return
        if cb_data.startswith("adm_dep_no:"):
            if not _is_admin_user(tg_uid, tg_username):
                tg_api_call("sendMessage", {"chat_id": chat_id, "text": f"⛔ ይህንን ማስተዳደር የሚችለው {ADMIN_USERNAME} ብቻ ነው።"})
                return
            dep_id = cb_data.split(":", 1)[1]
            target_dep = next((d for d in PENDING_DEPOSITS if d["id"] == dep_id), None)
            if not target_dep or target_dep["status"] != "pending":
                return
            target_dep["status"] = "rejected"
            dep_num = target_dep.get("dep_num", 1)
            raw_admin = (ADMIN_USERNAME or "@ethio_keno_play_26").strip()
            supporter_handle = raw_admin if raw_admin.startswith("@") else f"@{raw_admin}"
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": f"❌ Deposit #{dep_num} Rejected ({dep_id}) for {target_dep['user_name']}.",
                },
            )
            cust_uid = str(target_dep["user_id"])
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": int(cust_uid) if cust_uid.isdigit() else cust_uid,
                    "text": (
                        f"❌ Deposit (#{dep_num}) was rejected. Please verify your receipt or contact Support.\n"
                        f"📩 Support: {supporter_handle}"
                    ),
                },
            )
            return
        if cb_data.startswith("wd_bank:"):
            method = cb_data.split(":", 1)[1]
            if method in ("Telebirr", "CBE"):
                _send_withdraw_bank_selected(chat_id, user, flow, method)
            return
        if cb_data.startswith("wd_amt:"):
            val = cb_data.split(":", 1)[1]
            if val == "other":
                flow["step"] = "withdraw_enter_amount"
                tg_api_call(
                    "sendMessage",
                    {
                        "chat_id": chat_id,
                        "text": f"✍️ Enter withdrawal amount in ETB (min {int(MIN_WITHDRAW_ETB)} ETB):",
                        "reply_markup": build_cancel_inline(),
                    },
                )
            else:
                _send_withdraw_amount_selected(chat_id, tg_uid, user, flow, float(val), lang, user_app_url)
            return
        if cb_data.startswith("set_lang:"):
            chosen = cb_data.split(":", 1)[1]
            if chosen in ("am", "sid", "en", "om", "ti"):
                CURRENT_LANG["code"] = chosen
                flow["step"] = None
                lang_names = {
                    "am": "አማርኛ",
                    "sid": "Sidaama (ሲዳምኛ)",
                    "en": "English",
                    "om": "Afaan Oromoo",
                    "ti": "ትግርኛ",
                }
                tg_api_call(
                    "sendMessage",
                    {
                        "chat_id": chat_id,
                        "text": f"🌐 Language updated: {lang_names[chosen]}",
                        "parse_mode": "Markdown",
                        "reply_markup": build_tg_reply_keyboard(chosen, _user_webapp_url(tg_uid)),
                    },
                )
            return
        if cb_data.startswith("adm_wd_ok:"):
            if not _is_admin_user(tg_uid, tg_username):
                tg_api_call("sendMessage", {"chat_id": chat_id, "text": f"⛔ ይህንን ማጽደቅ የሚችለው {ADMIN_USERNAME} ብቻ ነው።"})
                return
            req_id = cb_data.split(":", 1)[1]
            target_req = next((r for r in WITHDRAW_REQUESTS if r["id"] == req_id), None)
            if not target_req:
                tg_api_call(
                    "editMessageText",
                    {
                        "chat_id": chat_id,
                        "message_id": cb_msg.get("message_id"),
                        "text": "⚠️ Withdrawal request not found or server restarted.",
                    },
                )
                return
            if target_req["status"] != "pending":
                tg_api_call(
                    "editMessageText",
                    {
                        "chat_id": chat_id,
                        "message_id": cb_msg.get("message_id"),
                        "text": f"ℹ️ Request {req_id} already {target_req['status'].upper()}.",
                        "parse_mode": "Markdown",
                    },
                )
                return
            target_req["status"] = "approved"
            record_history(
                target_req["user_id"],
                f"WITHDRAW — {target_req['method']} (Complete)",
                0.0,
                f"{target_req['amount']:.2f} ETB Complete",
            )
            tg_api_call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": cb_msg.get("message_id"),
                    "text": (
                        f"✅ COMPLETED & APPROVED\n"
                        f"• Amount: {target_req['amount']:.2f} ETB\n"
                        f"• Method: {target_req['method']}\n"
                        f"• Account: {target_req['account_number']}\n"
                        f"• Player: {target_req['user_name']}"
                    ),
                    "parse_mode": "Markdown",
                },
            )
            cust_uid = str(target_req["user_id"])
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": int(cust_uid) if cust_uid.isdigit() else cust_uid,
                    "text": (
                        f"✅ Complete\n"
                        f"• Method: {target_req['method']}\n"
                        f"• Amount: {target_req['amount']:.2f} ETB\n"
                        f"• Account: {target_req['account_number']}\n"
                        f"• User ID: {cust_uid}"
                    ),
                    "parse_mode": "Markdown",
                },
            )
            return
        if cb_data.startswith("adm_wd_no:"):
            if not _is_admin_user(tg_uid, tg_username):
                tg_api_call("sendMessage", {"chat_id": chat_id, "text": f"⛔ ይህንን ማስተዳደር የሚችለው {ADMIN_USERNAME} ብቻ ነው።"})
                return
            req_id = cb_data.split(":", 1)[1]
            target_req = next((r for r in WITHDRAW_REQUESTS if r["id"] == req_id), None)
            if not target_req or target_req["status"] != "pending":
                return
            target_req["status"] = "rejected"
            u = get_user(target_req["user_id"])
            u["wallet_balance"] = round(u["wallet_balance"] + target_req["amount"], 2)
            record_history(
                target_req["user_id"],
                f"WITHDRAW — {target_req['method']} (Rejected)",
                target_req["amount"],
                "Rejected (Refunded)",
            )
            tg_api_call(
                "editMessageText",
                {
                    "chat_id": chat_id,
                    "message_id": cb_msg.get("message_id"),
                    "text": f"❌ REJECTED & REFUNDED ({req_id}) — {target_req['amount']:.2f} ETB returned to {target_req['user_name']}.",
                    "parse_mode": "Markdown",
                },
            )
            cust_uid = str(target_req["user_id"])
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": int(cust_uid) if cust_uid.isdigit() else cust_uid,
                    "text": (
                        f"❌ Withdrawal Rejected\n"
                        f"• Amount: {target_req['amount']:.2f} ETB ({target_req['method']})\n"
                        f"ገንዘብዎ ({target_req['amount']:.2f} ETB) ወደ ባላንስዎ ተመልሷል።"
                    ),
                    "parse_mode": "Markdown",
                },
            )
            return

    msg = update.get("message") or update.get("edited_message")
    if not msg:
        return
    chat = msg.get("chat") or {}
    chat_id = chat.get("id")
    from_user = msg.get("from") or {}
    tg_uid = str(from_user.get("id") or chat_id or "tg_user")
    tg_username = (from_user.get("username") or "").strip()
    full_name = (
        " ".join([p for p in [from_user.get("first_name"), from_user.get("last_name")] if p])
        or tg_username
        or "Telegram User"
    )
    _record_admin_chat_if_match(chat_id, tg_uid, tg_username)
    user = get_user(tg_uid, full_name, tg_username)
    lang = CURRENT_LANG.get("code", "am")
    user_app_url = _user_webapp_url(tg_uid)
    flow = _get_flow(tg_uid)

    if msg.get("contact"):
        contact = msg.get("contact") or {}
        phone = str(contact.get("phone_number") or "").strip()
        c_name = " ".join([p for p in [contact.get("first_name"), contact.get("last_name")] if p]) or full_name
        user["started"] = True
        if user.get("registered"):
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": f"ቀደም ብለው ተመዝግበዋል {user['name'] or c_name}። ባላንስ: {user['wallet_balance']:.2f} ETB",
                    "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
                },
            )
            return
        user["registered"] = True
        user["name"] = c_name
        if phone:
            user["phone"] = phone
        bonus_msg = ""
        already_had_welcome_hist = any(
            (h.get("title") or "").lower().startswith("welcome bonus")
            for h in (user.get("history") or [])
        )
        if not user.get("welcome_bonus_claimed") and not already_had_welcome_hist:
            user["welcome_bonus_claimed"] = True
            user["wallet_balance"] = round(user["wallet_balance"] + WELCOME_BONUS_ETB, 2)
            record_history(tg_uid, "Welcome Bonus (+10 ETB)", WELCOME_BONUS_ETB, "One-time welcome bonus on registration")
            bonus_msg = f"\n🎁 +{WELCOME_BONUS_ETB:.0f} ETB Welcome Bonus!"
        else:
            user["welcome_bonus_claimed"] = True
        inviter_id = user.get("invited_by")
        if inviter_id and inviter_id != tg_uid and not user.get("referral_bonus_given"):
            inviter = get_user(inviter_id)
            already_invited = any(
                str(item.get("user_id")) == str(tg_uid)
                for item in (inviter.get("invited_users") or [])
            )
            user["referral_bonus_given"] = True
            if not already_invited:
                inviter["wallet_balance"] = round(inviter["wallet_balance"] + REFERRAL_BONUS_ETB, 2)
                inviter.setdefault("invited_users", []).append(
                    {"user_id": tg_uid, "name": c_name, "time": time.strftime("%Y-%m-%d %H:%M")}
                )
                record_history(inviter_id, f"Invite Bonus ({c_name})", REFERRAL_BONUS_ETB, f"Verified friend {tg_uid}")
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": int(inviter_id) if inviter_id.isdigit() else inviter_id,
                    "text": f"🎉 ጓደኛዎ {c_name} በኢንቫይት ሊንክዎ ተመዝግቧል! +{REFERRAL_BONUS_ETB:.0f} ETB ቦነስ ተጨምሮልዎታል።",
                },
            )
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": f"እንኳን ደህና መጡ {c_name}! ተመዝግበዋል!{bonus_msg}\nከታች ባሉት አዝራሮች ይጠቀሙ፦",
                "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
            },
        )
        return

    text = (msg.get("text") or "").strip()
    low = text.lower()

    if text.startswith("/post") or low.startswith("post:") or text.startswith("ፖስት:"):
        if not _is_admin_user(tg_uid, tg_username):
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": f"⛔ ፖስት ማድረግ የሚችለው የአድሚኑ አካውንት ({ADMIN_USERNAME}) ብቻ ነው።",
                    "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
                },
            )
            return
        if ":" in text:
            post_body = text.split(":", 1)[1].strip()
        elif text.startswith("/post"):
            post_body = text[5:].strip()
        else:
            post_body = ""
        if not post_body:
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": "⚠️ እባክዎ የሚላከውን ፖስት ጽሁፍ አብረው ያስገቡ (ለምሳሌ: /post ሰላም ለሁሉም)።",
                    "parse_mode": "Markdown",
                    "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
                },
            )
            return
        sent_count = 0
        for uid, u in list(USERS.items()):
            if not str(uid).isdigit():
                continue
            res_p = tg_api_call(
                "sendMessage",
                {
                    "chat_id": int(uid),
                    "text": post_body,
                    "reply_markup": build_tg_reply_keyboard(lang, _user_webapp_url(str(uid))),
                },
            )
            if isinstance(res_p, dict) and res_p.get("ok"):
                sent_count += 1
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": f"✅ ፖስቱ በ {ADMIN_USERNAME} በቀጥታ ተልኳል ({sent_count} ተጠቃሚዎች ደርሷቸዋል)።",
                "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
            },
        )
        return

    if text.startswith("/start") or low == "start":
        user["started"] = True
        flow["step"] = None
        flow["data"] = {}
        parts = text.split(maxsplit=1)
        if len(parts) > 1 and (parts[1].startswith("inv_") or parts[1].startswith("ref_")) and not user.get("registered"):
            inviter_id = parts[1][4:].strip()
            if inviter_id and inviter_id != tg_uid and not user.get("invited_by"):
                get_user(inviter_id)
                user["invited_by"] = inviter_id
        if not user.get("registered"):
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": (
                        "🟢 ቦቱ አየር ላይ ነው (LIVE & ONLINE)!\n"
                        "🎉 እንኳን ደህና መጡ ወደ Ethio-Bingo! (Welcome!)\n"
                        "━━━━━━━━━━━━━━━━━━━━\n"
                        f"✨ በፍጥነት ይጫወቱ፣ ያሸንፉ እና ሽልማት ያግኙ!\n"
                        f"🎁 ሲመዘገቡ አንድ ጊዜ +{int(WELCOME_BONUS_ETB)} ETB ቦነስ ያገኛሉ።\n\n"
                        "ለመመዝገብ ከታች ያለውን 📱 Share Contact አዝራር ይንኩ፦"
                    ),
                    "reply_markup": build_tg_contact_keyboard(),
                },
            )
        else:
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": (
                        f"🟢 ቦቱ አየር ላይ ነው (LIVE & ONLINE)!\n"
                        f"🎉 እንኳን ደህና መጡ {user['name']}! (Welcome!)\n"
                        f"💰 ባላንስ: {user['wallet_balance']:.2f} ETB\n\n"
                        "ከታች ባሉት አዝራሮች ይቀጥሉ፦"
                    ),
                    "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
                },
            )
        return

    if not user.get("registered"):
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "መጀመሪያ 📱 Share Contact በመንካት ይመዝገቡ።",
                "reply_markup": build_tg_contact_keyboard(),
            },
        )
        return

    if text == "❌ Cancel":
        flow["step"] = None
        flow["data"] = {}
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "🛑 Action cancelled. Returned to main menu.",
                "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
            },
        )
        return

    if "balance" in low or "ባላንስ" in low:
        flow["step"] = None
        flow["data"] = {}
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": f"💰 Available Balance: {user['wallet_balance']:.2f} ETB",
                "parse_mode": "Markdown",
                "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
            },
        )
        return
    elif "deposit" in low or "ዲፖዚት" in low:
        flow["step"] = "deposit_choose_bank"
        flow["data"] = {}
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "💳 Deposit Funds\nSelect a payment method:",
                "parse_mode": "Markdown",
                "reply_markup": build_deposit_method_inline(),
            },
        )
        return
    elif "withdraw" in low or "ዊዝድሮ" in low:
        flow["step"] = "withdraw_choose_bank"
        flow["data"] = {}
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "💸 Withdraw Funds\nChoose your payout method:",
                "parse_mode": "Markdown",
                "reply_markup": build_withdraw_method_inline(),
            },
        )
        return
    elif "transfer" in low or "ትራንስፈር" in low:
        flow["step"] = "transfer_enter_recipient"
        flow["data"] = {}
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "🔁 P2P Transfer\nEnter recipient phone number or @username:",
                "parse_mode": "Markdown",
                "reply_markup": build_cancel_inline(),
            },
        )
        return
    elif "history" in low or "ታሪክ" in low:
        flow["step"] = None
        flow["data"] = {}
        hist = user.get("history") or []
        if not hist:
            htxt = "📜 Recent 10 Transactions\nNo transactions yet."
        else:
            lines = []
            for h in reversed(hist[-10:]):
                sign = "+" if h["amount_delta"] >= 0 else ""
                status_icon = "❌" if "reject" in (h.get("note") or "").lower() else "✅"
                dt_short = (h.get("time") or "")[:10]
                lines.append(f"• {h['title'].upper()} — {sign}{h['amount_delta']:.2f} ETB {status_icon} ({dt_short})")
            htxt = "📜 Recent 10 Transactions\n" + "\n".join(lines)
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": htxt,
                "parse_mode": "Markdown",
                "reply_markup": build_main_menu_inline(),
            },
        )
        return
    elif any(k in low for k in ("invite", "ጋብዝ", "👥", "/invite")):
        flow["step"] = None
        flow["data"] = {}
        print(f"[TG] Handling Invite for uid={tg_uid} chat={chat_id}")
        _send_invite_card(chat_id, tg_uid, user)
        return
    elif any(k in low for k in ("language", "ቋንቋ", "🌐", "/language")):
        flow["step"] = "choose_language"
        flow["data"] = {}
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": "🌐 Choose Language / ቋንቋ ይምረጡ\nPlease select your preferred language below:",
                "parse_mode": "Markdown",
                "reply_markup": build_language_inline(lang),
            },
        )
        return
    elif any(k in low for k in ("help", "rules", "rule", "supporter", "ህግ", "🆘", "🛡️", "/help", "/rules")):
        flow["step"] = None
        flow["data"] = {}
        _send_supporter_team_and_rule(chat_id)
        return

    step = flow.get("step")
    if step == "deposit_choose_bank":
        low_b = text.lower()
        if "telebirr" in low_b or "ቴሌብር" in low_b:
            _send_deposit_bank_details(chat_id, flow, "Telebirr")
        elif "cbe" in low_b or "ንግድ" in low_b or "ባንክ" in low_b:
            _send_deposit_bank_details(chat_id, flow, "CBE")
        else:
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": "Please select Telebirr or CBE (Bank):",
                    "parse_mode": "Markdown",
                    "reply_markup": build_deposit_method_inline(),
                },
            )
        return

    if step == "deposit_enter_amount":
        cleaned_num_txt = text.replace(",", "").replace("etb", "").replace("ETB", "").replace("ብር", "").strip()
        try:
            amt = float(cleaned_num_txt)
        except Exception:
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": f"Please select or enter a valid deposit amount (min {int(MIN_DEPOSIT_ETB)} ETB):",
                    "reply_markup": build_amount_presets_inline("dep_amt"),
                },
            )
            return
        if amt < MIN_DEPOSIT_ETB:
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": f"❌ Minimum deposit is {int(MIN_DEPOSIT_ETB)} ETB. Please enter {int(MIN_DEPOSIT_ETB)} ETB or more:",
                    "reply_markup": build_cancel_inline(),
                },
            )
            return
        send_deposit_amount_confirmed(chat_id, flow, amt)
        return

    is_media_proof = bool(msg.get("photo") or msg.get("document"))
    if step == "deposit_await_proof" or (is_media_proof and step in ("deposit_enter_amount", "deposit_choose_bank")):
        bank = flow["data"].get("bank", "Telebirr")
        amt = float(flow["data"].get("amount") or MIN_DEPOSIT_ETB)
        photos = msg.get("photo") or []
        doc = msg.get("document") or {}
        screenshot_name = ""
        tg_photo_fid = ""
        if photos:
            best_photo = photos[-2] if len(photos) >= 2 else photos[-1]
            tg_photo_fid = str(best_photo.get("file_id") or "")
            uid_part = str(best_photo.get("file_unique_id") or tg_photo_fid)
            screenshot_name = f"photo_{uid_part}.jpg"
        elif doc:
            fname = str(doc.get("file_name") or "receipt.jpg")
            tg_photo_fid = str(doc.get("file_id") or "")
            uid_part = str(doc.get("file_unique_id") or tg_photo_fid or fname)
            screenshot_name = f"doc_{uid_part}_{fname}"
        receipt_text = (text or msg.get("caption") or "").strip()
        dep_num = next_deposit_number()

        flow["step"] = None
        flow["data"] = {}
        _save_flow_db(tg_uid, flow)

        raw_img_bytes = b""
        if tg_photo_fid:
            raw_img_bytes = _download_telegram_file_bytes(tg_photo_fid, timeout_sec=5.0)

        raw_admin = (ADMIN_USERNAME or "@ethio_keno_play_26").strip()
        supporter_handle = raw_admin if raw_admin.startswith("@") else f"@{raw_admin}"
        extracted_tx = _extract_transaction_id(receipt_text, bank)
        extracted_url = _extract_receipt_url(receipt_text)

        try:
            status, info, meta = verify_deposit_strict(
                user_id=tg_uid,
                bank=bank,
                receipt_text=receipt_text,
                raw_img_bytes=raw_img_bytes,
                screenshot_name=screenshot_name,
                amount=amt,
                tg_photo_fid=tg_photo_fid,
            )
        except Exception as ver_err:
            print(f"[DEP VERIFY EXC] dep_num={dep_num}: {ver_err}")
            status, info, meta = "REJECTED", f"ማረጋገጥ አልተቻለም። ችግር ካለ {supporter_handle} ያነጋግሩ።", {}

        if status == "VERIFIED":
            proof_key = info
            VERIFIED_RECEIPTS[proof_key] = {
                "user_id": tg_uid,
                "bank": bank,
                "amount": amt,
                "qr_data": meta.get("qr_data", ""),
                "date": time.strftime("%Y-%m-%d"),
                "verified_at": time.time(),
            }
            if meta.get("sha_hex"):
                USED_IMAGE_HASHES[meta["sha_hex"]] = {"proof_key": proof_key, "verified_at": time.time()}
            db_record_verified_deposit(
                proof_key=proof_key,
                user_id=tg_uid,
                bank=bank,
                amount=amt,
                receipt_date=time.strftime("%Y-%m-%d"),
                raw_ref=receipt_text,
                sha_hex=meta.get("sha_hex", ""),
                phash_hex=meta.get("phash_hex", ""),
            )
            user["wallet_balance"] = round(user["wallet_balance"] + amt, 2)
            record_history(tg_uid, f"DEPOSIT #{dep_num} — {bank}", amt, proof_key)
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": (
                        f"✅ +{amt:.2f} ETB ተጨምሯል ({bank})\n"
                        f"Ref: {proof_key}\n"
                        f"Balance: {user['wallet_balance']:.2f} ETB"
                    ),
                    "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
                },
            )
            return

        # For FT / TX / link or invalid/unverified proof: tell user directly without sending to admin or stalling
        if extracted_tx or extracted_url:
            msg_out = (
                f"❌ {info}\n"
                f"ትክክል መሆኑን ካረጋገጡ ወይም ችግር ካለ {supporter_handle} ያነጋግሩ።"
            )
        else:
            msg_out = f"❌ {info}\n📩 Support: {supporter_handle}"

        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": msg_out,
                "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
            },
        )
        return

    if step == "withdraw_choose_bank":
        low_b = text.lower()
        if "telebirr" in low_b or "ቴሌብር" in low_b:
            _send_withdraw_bank_selected(chat_id, user, flow, "Telebirr")
        elif "cbe" in low_b or "ንግድ" in low_b or "ባንክ" in low_b:
            _send_withdraw_bank_selected(chat_id, user, flow, "CBE")
        else:
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": "Please choose Telebirr or CBE:",
                    "parse_mode": "Markdown",
                    "reply_markup": build_withdraw_method_inline(),
                },
            )
        return

    if step == "withdraw_enter_account":
        raw_acct = text.strip()
        if not raw_acct:
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": "እባክዎ የአካውንት ቁጥር እና ሙሉ ስም ያስገቡ:",
                    "reply_markup": build_cancel_inline(),
                },
            )
            return
        flow["data"]["account"] = raw_acct
        flow["step"] = "withdraw_enter_amount"
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": (
                    f"✅ አካውንት ተመዝግቧል: {raw_acct}\n"
                    f"💰 ያለዎት ባላንስ: {user['wallet_balance']:.2f} ETB\n\n"
                    f"ማውጣት የሚፈልጉትን ባላንስ (መጠን) ይምረጡ ወይም ይጻፉ (ዝቅተኛ {int(MIN_WITHDRAW_ETB)} ETB):"
                ),
                "parse_mode": "Markdown",
                "reply_markup": build_amount_presets_inline("wd_amt"),
            },
        )
        return

    if step == "withdraw_enter_amount":
        cleaned_num_txt = text.replace(",", "").replace("etb", "").replace("ETB", "").replace("ብር", "").strip()
        try:
            amt = float(cleaned_num_txt)
        except Exception:
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": "እባክዎ ትክክለኛ የገንዘብ መጠን ያስገቡ:",
                    "reply_markup": build_cancel_inline(),
                },
            )
            return
        _send_withdraw_amount_selected(chat_id, tg_uid, user, flow, amt, lang, user_app_url)
        return

    if step == "transfer_enter_recipient":
        target_raw = text.strip()
        clean_num = target_raw.replace(" ", "").replace("-", "").lstrip("+")
        is_valid_phone = clean_num.isdigit() and len(clean_num) >= 9
        is_valid_username = (
            target_raw.startswith("@")
            and len(target_raw) >= 2
            and all(ch.isalnum() or ch == "_" for ch in target_raw[1:])
        )
        if not (is_valid_phone or is_valid_username):
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": "❌ Transfer is only allowed via phone number (e.g. 09...) or @username. Please enter a valid recipient:",
                    "parse_mode": "Markdown",
                    "reply_markup": build_cancel_inline(),
                },
            )
            return
        flow["data"] = {"recipient": target_raw}
        flow["step"] = "transfer_enter_amount"
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": f"Recipient: {target_raw}\n💰 Available: {user['wallet_balance']:.2f} ETB\nEnter amount to transfer:",
                "parse_mode": "Markdown",
                "reply_markup": build_cancel_inline(),
            },
        )
        return

    if step == "transfer_enter_amount":
        try:
            amt = float(text.replace(",", "").strip())
        except Exception:
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": "Please enter a valid amount in ETB:",
                    "reply_markup": build_cancel_inline(),
                },
            )
            return
        target_raw = flow["data"].get("recipient", "")
        flow["step"] = None
        flow["data"] = {}
        if amt <= 0 or user["wallet_balance"] < amt:
            tg_api_call(
                "sendMessage",
                {
                    "chat_id": chat_id,
                    "text": f"❌ Insufficient balance! Available: {user['wallet_balance']:.2f} ETB (በቂ ባላንስ የለህም)",
                    "parse_mode": "Markdown",
                    "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
                },
            )
            return
        receiver = find_user_by_phone_or_username(target_raw)
        if not receiver:
            clean_p = target_raw.replace(" ", "").replace("-", "")
            if clean_p.lstrip("+").isdigit():
                rec_id = f"u_{clean_p[-6:]}"
                receiver = get_user(rec_id, clean_p)
                receiver["phone"] = clean_p
            else:
                clean_u = target_raw.lstrip("@").lower()
                rec_id = f"u_{clean_u}"
                receiver = get_user(rec_id, f"@{clean_u}", clean_u)
        user["wallet_balance"] = round(user["wallet_balance"] - amt, 2)
        receiver["wallet_balance"] = round(receiver["wallet_balance"] + amt, 2)
        record_history(tg_uid, f"TRANSFER → {target_raw}", -amt)
        record_history(receiver["user_id"], f"TRANSFER ← {user['name'] or tg_uid}", amt)
        tg_api_call(
            "sendMessage",
            {
                "chat_id": chat_id,
                "text": f"✅ Transferred {amt:.2f} ETB to {target_raw}.\n💰 New Balance: {user['wallet_balance']:.2f} ETB",
                "parse_mode": "Markdown",
                "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
            },
        )
        return

    tg_api_call(
        "sendMessage",
        {
            "chat_id": chat_id,
            "text": "Select an option from the menu below:",
            "reply_markup": build_tg_reply_keyboard(lang, user_app_url),
        },
    )


@app.route("/api/tts")
def api_tts():
    text = (request.args.get("text") or "").strip()
    tl = (request.args.get("tl") or "am").strip().lower()
    if tl not in ("am", "en"):
        tl = "am"
    if not text:
        return ("", 400)
    text = text[:160]
    cache_key = f"{tl}:{text}"
    if cache_key in TTS_CACHE:
        return Response(TTS_CACHE[cache_key], mimetype="audio/mpeg", headers={"Cache-Control": "public, max-age=86400"})
    q = urllib.parse.quote(text)
    tts_urls = [
        f"https://translate.google.com/translate_tts?ie=UTF-8&client=tw-ob&tl={tl}&q={q}",
        f"https://translate.googleapis.com/translate_tts?client=gtx&ie=UTF-8&tl={tl}&q={q}",
    ]
    for u in tts_urls:
        req = urllib.request.Request(
            u,
            headers={
                "User-Agent": "Mozilla/5.0 (Linux; Android 13; Mobile) AppleWebKit/537.36",
                "Referer": "https://translate.google.com/",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=4) as resp:
                audio_bytes = resp.read()
                if audio_bytes and len(audio_bytes) > 200:
                    TTS_CACHE[cache_key] = audio_bytes
                    return Response(audio_bytes, mimetype="audio/mpeg", headers={"Cache-Control": "public, max-age=86400"})
        except Exception:
            continue
    return ("TTS unavailable", 503)


def _safe_handle_update(payload: dict):
    try:
        handle_telegram_update(payload)
    except Exception as exc:
        print("Webhook error:", exc)


PROCESSED_UPDATE_IDS: set = set()


@app.route("/webhook/telegram", methods=["POST"])
def webhook_telegram():
    payload = request.get_json(silent=True) or {}
    upd_id = payload.get("update_id")
    if upd_id is not None:
        if upd_id in PROCESSED_UPDATE_IDS:
            return jsonify({"ok": True})
        PROCESSED_UPDATE_IDS.add(upd_id)
        if len(PROCESSED_UPDATE_IDS) > 5000:
            PROCESSED_UPDATE_IDS.clear()
    threading.Thread(target=_safe_handle_update, args=(payload,), daemon=True).start()
    return jsonify({"ok": True})


@app.route("/set_webhook", methods=["GET", "POST"])
def set_webhook():
    if not BOT_TOKEN:
        return jsonify({"ok": False, "error": "BOT_TOKEN environment variable is not set on Render."}), 400
    base_url = (WEBAPP_URL or request.url_root.rstrip("/")).replace("http://", "https://")
    webhook_url = f"{base_url}/webhook/telegram"
    res = tg_api_call("setWebhook", {"url": webhook_url, "drop_pending_updates": False})
    return jsonify({"ok": bool(res and res.get("ok")), "webhook_url": webhook_url, "telegram_response": res})


@app.route("/bot_status", methods=["GET"])
def bot_status():
    info = tg_api_call("getWebhookInfo", {}) if BOT_TOKEN else None
    me = tg_api_call("getMe", {}) if BOT_TOKEN else None
    return jsonify({"ok": True, "bot_token_set": bool(BOT_TOKEN), "webapp_url": WEBAPP_URL, "bot_info": me, "webhook_info": info})


@app.route("/")
def index():
    return render_template_string(HTML_TEMPLATE)


@app.route("/api/set_language", methods=["POST"])
def api_set_language():
    data = request.get_json(force=True)
    lang = data.get("lang", "am")
    if lang in ("am", "sid", "ti", "en", "om"):
        CURRENT_LANG["code"] = lang
    return jsonify({"ok": True, "lang": CURRENT_LANG["code"]})


@app.route("/api/state")
def api_state():
    seconds_left = sync_all_rooms_to_clock()
    room = get_current_bingo_room()
    gross_pool, net_pool, cartela_count = calculate_room_prize(room)
    room["total_pot"] = gross_pool
    room["net_prize_pool"] = net_pool
    taken_boards = {str(cid): CARTELAS[int(cid)] for cid in room["taken_cartelas"].keys()}
    return jsonify(
        {
            "lang": CURRENT_LANG["code"],
            "admin_username": ADMIN_USERNAME,
            "bot_username": BOT_USERNAME,
            "payment_accounts": PAYMENT_ACCOUNTS,
            "users": USERS,
            "bingo": {
                "mode": room["mode"],
                "bet_amount": room["bet_amount"],
                "round_index": room["round_index"],
                "phase": room["phase"],
                "seconds_left": seconds_left,
                "max_cartelas": MAX_CARTELAS,
                "cartela_count": cartela_count,
                "total_pot": room["total_pot"],
                "net_prize_pool": room["net_prize_pool"],
                "taken_cartelas": {str(k): v for k, v in room["taken_cartelas"].items()},
                "cartela_boards": taken_boards,
                "called_numbers": room["called_numbers"],
                "called_formatted": [format_call(n) for n in room["called_numbers"]],
                "winners": room["winners"],
            },
        }
    )


@app.route("/api/bingo/set_bet", methods=["POST"])
def api_bingo_set_bet():
    data = request.get_json(force=True)
    bet = float(data.get("bet", 10.0))
    if bet not in BINGO_ROOMS:
        BINGO_ROOMS[bet] = make_bingo_room(bet, 0)
    BINGO_ACTIVE_BET["bet"] = bet
    sync_all_rooms_to_clock()
    return jsonify({"ok": True})


@app.route("/api/bingo/pick_cartela", methods=["POST"])
def api_bingo_pick_cartela():
    with ROOM_LOCK:
        return _handle_pick_cartela_locked()


def _handle_pick_cartela_locked():
    sync_all_rooms_to_clock()
    room = get_current_bingo_room()
    data = request.get_json(force=True)
    user_id = data.get("user_id", "user_demo")
    cid = int(data.get("cartela_id", 0))
    user = get_user(user_id)
    if room["phase"] != "selecting":
        return jsonify({"ok": False, "message": "45s"})
    if cid < 1 or cid > MAX_CARTELAS:
        return jsonify({"ok": False, "message": f"1–{MAX_CARTELAS}"})
    bet = room["bet_amount"]
    existing_holder = room["taken_cartelas"].get(cid)
    if existing_holder:
        if existing_holder["user_id"] == user_id:
            refund_amt = float(existing_holder.get("paid_bet", bet))
            del room["taken_cartelas"][cid]
            user["wallet_balance"] = round(user["wallet_balance"] + refund_amt, 2)
            record_history(user_id, f"Refund #{cid}", refund_amt, "100% refund")
            return jsonify({"ok": True, "message": f"+{refund_amt:.2f} ETB"})
        return jsonify({"ok": False, "message": "Taken"})
    user_cartelas = [k for k, v in room["taken_cartelas"].items() if v["user_id"] == user_id]
    if len(user_cartelas) >= 2:
        return jsonify({"ok": False, "message": "Max 2"})
    if user["wallet_balance"] < bet:
        return jsonify({"ok": False, "message": "በቂ ባላንስ የለህም"})
    user["wallet_balance"] = round(user["wallet_balance"] - bet, 2)
    room["taken_cartelas"][cid] = {
        "user_id": user["user_id"],
        "user_name": user["name"] or user_id,
        "paid_bet": bet,
    }
    record_history(user_id, f"#{cid}", -bet, f"{bet} ETB")
    return jsonify({"ok": True})


@app.route("/api/deposit", methods=["POST"])
def api_deposit():
    data = request.get_json(force=True)
    user_id = str(data.get("user_id", "user_demo"))
    user = get_user(user_id)
    bank = data.get("bank", "Telebirr")
    amount = float(data.get("amount", 0))
    receipt_ref = str(data.get("receipt_ref", "")).strip()
    status, info, meta = verify_deposit_strict(
        user_id=user_id,
        bank=bank,
        receipt_text=receipt_ref,
        raw_img_bytes=b"",
        screenshot_name="",
        amount=amount,
    )
    if status == "REJECTED":
        return jsonify({"ok": False, "message": info})
    if status == "PENDING":
        return jsonify({"ok": True, "pending": True, "message": f"Pending: {info}"})
    db_record_verified_deposit(
        proof_key=info,
        user_id=user_id,
        bank=bank,
        amount=amount,
        receipt_date=time.strftime("%Y-%m-%d"),
        raw_ref=receipt_ref,
    )
    user["wallet_balance"] = round(user["wallet_balance"] + amount, 2)
    record_history(user_id, f"+ {bank}", amount, info)
    return jsonify(
        {
            "ok": True,
            "wallet_balance": user["wallet_balance"],
            "message": f"ደረሰኙ ተረጋግጧል! +{amount:.2f} ETB ተጨምሯል።",
        }
    )


LAST_ANNOUNCE_ROUND = {"round": -1, "last_ts": 0.0}
AUTO_NUDGE_INTERVAL_SEC = 1800.0


def _broadcast_game_started_nudge():
    if not BOT_TOKEN:
        return
    now_ts = time.time()
    if (now_ts - LAST_ANNOUNCE_ROUND["last_ts"]) < AUTO_NUDGE_INTERVAL_SEC:
        return
    LAST_ANNOUNCE_ROUND["last_ts"] = now_ts
    nudge_text = "🎮 The game has started!\n\nCome let's play together! 🎱✨"
    for uid, u in list(USERS.items()):
        if not str(uid).isdigit() or not u.get("started"):
            continue
        u_app_url = _user_webapp_url(str(uid))
        tg_api_call(
            "sendMessage",
            {
                "chat_id": int(uid),
                "text": nudge_text,
                "reply_markup": {
                    "inline_keyboard": [[{"text": "🎮 Play Together", "web_app": {"url": u_app_url}}]]
                },
            },
        )


def _ensure_webhook_once():
    base_url = (WEBAPP_URL or "https://ethio-keno-exlm.onrender.com").replace("http://", "https://")
    if BOT_TOKEN:
        tg_api_call("setWebhook", {"url": f"{base_url}/webhook/telegram", "drop_pending_updates": False})


threading.Thread(target=_ensure_webhook_once, daemon=True).start()

TTS_CACHE: Dict[str, bytes] = {}



def _keep_alive_and_webhook_loop():
    base_url = (WEBAPP_URL or "https://ethio-keno-exlm.onrender.com").replace("http://", "https://")
    while True:
        time.sleep(45)
        try:
            sync_all_rooms_to_clock()
            _broadcast_game_started_nudge()
            req = urllib.request.Request(f"{base_url}/api/state", method="GET")
            with urllib.request.urlopen(req, timeout=8) as resp:
                resp.read()
        except Exception:
            pass


threading.Thread(target=_keep_alive_and_webhook_loop, daemon=True).start()

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
